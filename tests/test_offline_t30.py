"""Plan item 6's first acceptance: neighbourhood canopy from a boundary and a raster.

A study measuring the rule's 30 needs census units and a canopy layer. It needs
no footprints, no park polygons, no entrances, no pedestrian network and no
provider credentials — and until now the config loader demanded four of those
anyway, so such a study had to name files it would never open, and a typo in any
of them failed a run that did not read it.

The second half is what the raster holds. A canopy height model, a 0/1 mask and
a fractional-cover product cannot be told apart from the numbers, and reading
one as another is silent: measured on the fixtures below, a fully wooded mask
read as a height model reports 0 % cover, and a 0/50/80/100 % fractional tile
whose true canopy is 57.5 % reports 25 %.
"""

import numpy as np
import pytest
import rioxarray  # noqa: F401  (registers the .rio accessor)
import xarray as xr

gpd = pytest.importorskip("geopandas")
from shapely.geometry import box

from verdance import load_config
from verdance.config.requirements import missing_inputs, needs_buildings
from verdance.t30 import canopy_fraction_tiles, get_canopy_cover_raster

CRS = "EPSG:27700"


def _raster(path, values, *, crs=CRS, nodata=np.nan, origin=(0.0, 20.0), pixel=10.0):
    """A small north-up raster of `values`, one band, `pixel` metres square."""
    arr = np.array(values, dtype="float32")
    rows, cols = arr.shape
    x0, y0 = origin
    da = xr.DataArray(
        arr[None, :, :], dims=("band", "y", "x"),
        coords={
            "band": [1],
            "y": y0 - pixel / 2 - np.arange(rows, dtype=float) * pixel,
            "x": x0 + pixel / 2 + np.arange(cols, dtype=float) * pixel,
        },
    )
    da = da.rio.write_crs(crs).rio.write_nodata(nodata)
    da.rio.to_raster(path)
    return path


def _units():
    """Two 20 x 20 m units side by side, covering the four pixels each."""
    return gpd.GeoDataFrame(
        {"unit": ["A", "B"], "geometry": [box(0, 0, 20, 20), box(20, 0, 40, 20)]}, crs=CRS,
    )


def _cover(tmp_path, values, **kwargs):
    path = _raster(tmp_path / "canopy.tif", values)
    fraction = canopy_fraction_tiles([path], 3, 60, target_crs=CRS, **kwargs)
    return get_canopy_cover_raster(_units(), fraction)


# ------------------------------------------------- what the raster holds

def test_a_canopy_mask_read_as_a_mask_is_the_canopy_it_shows(tmp_path):
    """Every pixel of unit A is canopy, none of unit B."""
    out = _cover(tmp_path, [[1, 1, 0, 0], [1, 1, 0, 0]], product="mask")
    assert out["canopy_cover"].tolist() == [100.0, 0.0]
    assert out["canopy_area_m2"].tolist() == [400.0, 0.0]


def test_a_canopy_mask_read_as_a_height_model_reports_no_canopy_at_all(tmp_path):
    """The defect this declaration exists to stop, kept as the contrast."""
    out = _cover(tmp_path, [[1, 1, 0, 0], [1, 1, 0, 0]], product="height")
    assert out["canopy_cover"].tolist() == [0.0, 0.0], "1 m of 'height' is below a 3 m floor"


def test_fractional_cover_is_averaged_not_thresholded(tmp_path):
    """0, 50, 80 and 100 % cover over four pixels is 57.5 % of the unit."""
    out = _cover(tmp_path, [[0, 50, 0, 0], [80, 100, 0, 0]], product="fraction")
    assert out["canopy_cover"].iloc[0] == pytest.approx(57.5)
    assert out["canopy_area_m2"].iloc[0] == pytest.approx(230.0)


def test_a_fractional_product_on_a_zero_to_one_scale(tmp_path):
    out = _cover(tmp_path, [[0, 0.5, 0, 0], [0.8, 1.0, 0, 0]], product="fraction", fraction_max=1.0)
    assert out["canopy_cover"].iloc[0] == pytest.approx(57.5)


def test_a_percentage_declared_as_a_share_is_refused(tmp_path):
    """Scaling 100 % by 1.0 would publish a hundredfold canopy."""
    with pytest.raises(ValueError, match="outside 0..1"):
        _cover(tmp_path, [[0, 50, 0, 0], [80, 100, 0, 0]], product="fraction", fraction_max=1.0)


def test_a_height_model_declared_as_a_mask_is_refused(tmp_path):
    with pytest.raises(ValueError, match="not 0 and 1"):
        _cover(tmp_path, [[0, 12, 0, 0], [8, 20, 0, 0]], product="mask")


def test_a_height_model_is_still_binarised_by_the_band(tmp_path):
    """The default path is unchanged: 12 m and 20 m count, 1 m and 0 do not."""
    out = _cover(tmp_path, [[0, 12, 0, 0], [1, 20, 0, 0]], product="height")
    assert out["canopy_cover"].iloc[0] == pytest.approx(50.0)


# ------------------------------------------------------- the nodata convention

def test_an_undeclared_nodata_value_can_be_declared(tmp_path):
    """255 read as data is canopy; read as nothing it leaves the denominator."""
    path = _raster(tmp_path / "canopy.tif", [[1, 255, 0, 0], [1, 1, 0, 0]], nodata=None)
    fraction = canopy_fraction_tiles([path], 3, 60, target_crs=CRS, product="mask", nodata=255)
    out = get_canopy_cover_raster(_units(), fraction)

    assert out["observed_area_m2"].iloc[0] == 300.0, "the nodata pixel was not observed"
    assert out["canopy_cover"].iloc[0] == pytest.approx(100.0)
    assert out["canopy_cover_max"].iloc[0] == pytest.approx(100.0)
    assert out["canopy_cover_min"].iloc[0] == pytest.approx(75.0), "the unobserved quarter is unknown"


def test_a_tile_that_declares_a_different_nodata_is_refused(tmp_path):
    path = _raster(tmp_path / "canopy.tif", [[1, 1, 0, 0], [1, 1, 0, 0]], nodata=-9999)
    with pytest.raises(ValueError, match="declares nodata"):
        canopy_fraction_tiles([path], 3, 60, target_crs=CRS, product="mask", nodata=255)


def test_a_declared_nodata_matching_the_file_is_accepted(tmp_path):
    path = _raster(tmp_path / "canopy.tif", [[1, 1, 0, 0], [1, 1, 0, 0]], nodata=255)
    assert canopy_fraction_tiles([path], 3, 60, target_crs=CRS, product="mask", nodata=255) is not None


# --------------------------------------------- what a canopy-only study needs

def _offline_config(tmp_path, extra_data="") -> str:
    boundary = tmp_path / "units.gpkg"
    _units().to_file(boundary, driver="GPKG", layer="units")
    chm = tmp_path / "chm"
    chm.mkdir(exist_ok=True)
    _raster(chm / "tile.tif", [[1, 1, 0, 0], [1, 1, 0, 0]])
    path = tmp_path / "offline.yaml"
    path.write_text(
        "study_area_name: offline\ncrs: EPSG:27700\n"
        f"data:\n  census_boundaries: {boundary}\n  chm_tiles_dir: {chm}\n"
        "  canopy_product: mask\n" + extra_data +
        "columns:\n  geo_levels: [unit]\n"
        f"output:\n  base_dir: {tmp_path / 'out'}\n"
    )
    return str(path)


def test_a_canopy_only_config_loads_without_buildings_parks_or_roads(tmp_path):
    cfg = load_config(_offline_config(tmp_path))

    assert cfg.data.buildings is None and cfg.data.roads is None
    assert cfg.data.parks_sites is None and cfg.data.parks_access is None
    assert cfg.data.canopy_product == "mask"
    assert missing_inputs(cfg, "T30") == []


def test_each_process_asks_only_for_what_it_reads(tmp_path):
    cfg = load_config(_offline_config(tmp_path))

    assert missing_inputs(cfg, "T30") == []
    assert any("gee_boundaries_asset" in m for m in missing_inputs(cfg, "Spectral"))
    assert [m for m in missing_inputs(cfg, "T3") if "buildings" in m]
    assert [m for m in missing_inputs(cfg, "T300") if "parks_access" in m]
    assert any("trees_dir" in m for m in missing_inputs(cfg, "Tree_count"))
    assert not needs_buildings("T30") and needs_buildings("T300")


def test_the_missing_input_names_the_process_that_wants_it(tmp_path):
    from verdance.config.requirements import require_inputs

    cfg = load_config(_offline_config(tmp_path))
    with pytest.raises(ValueError, match="T300 cannot run"):
        require_inputs(cfg, "T300")


def test_a_config_that_names_an_empty_layer_is_still_refused(tmp_path):
    with pytest.raises(ValueError, match="must be a non-empty string or left out"):
        load_config(_offline_config(tmp_path, extra_data="  buildings: ''\n"))


@pytest.mark.spark
def test_the_offline_run_finishes_with_no_buildings_roads_parks_or_credentials(spark, tmp_path):
    """The acceptance run: T30 end to end on a boundary file and a canopy raster."""
    import verdance

    cfg = load_config(_offline_config(tmp_path))
    result = verdance.run(cfg, "T30", sedona=spark, geo_level="unit", sub_geo_level="unit")

    import pandas as pd

    frames = [df for df in result.values() if df is not None]
    assert frames, f"no T30 output: {result}"
    out = pd.concat(frames, ignore_index=True).set_index("unit")
    assert out.loc["A", "canopy_cover"] == pytest.approx(100.0)
    assert out.loc["B", "canopy_cover"] == pytest.approx(0.0)

    db_dir = tmp_path / "out" / "database"
    assert (db_dir / "census_boundaries.parquet").exists()
    for absent in ("buildings.parquet", "road_edges.parquet", "parks_sites.parquet", "parks_access.parquet"):
        assert not (db_dir / absent).exists(), f"{absent} was written for a study that configures none"


@pytest.mark.spark
def test_a_footprint_free_cache_is_reused_rather_than_rebuilt(spark, tmp_path, monkeypatch):
    """Without this the cache is never complete, so every run rebuilds it.

    `load_tables` decides the cache exists by looking for the files it needs.
    Asking for `buildings.parquet` in a study that configures no footprints asks
    for a file nothing will ever write, so the check fails forever: each run
    re-reads and rewrites every input, and the provenance stamp that guards
    against mixing two runs' observations is rewritten with it.
    """
    from verdance import pipeline

    cfg = load_config(_offline_config(tmp_path))
    builds = []
    real_setup = pipeline._setup_parquet_files
    monkeypatch.setattr(
        pipeline, "_setup_parquet_files",
        lambda cfg, db_dir: (builds.append(db_dir), real_setup(cfg, db_dir))[1],
    )

    for _ in range(2):
        pipeline.load_tables(spark, cfg, load_roads_parks=False, load_buildings=False)

    assert len(builds) == 1, f"the cache was rebuilt on every call ({len(builds)} builds)"
