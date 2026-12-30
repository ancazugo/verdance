"""Satellite indices for grid cells, measured from the saved 10 m raster."""

import json
import sys

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import rasterio
from affine import Affine
from shapely.geometry import box
from typer.testing import CliRunner

from verdance.optional import spectral
from verdance.optional.spectral_raster import NODATA, PARAMS_TAG, RASTER_NAME, aggregate_to_cells
from verdance.utils.manifest import read_module_status
from viz_fixtures import make_config, make_outputs

UTM = "EPSG:32630"
LEFT, TOP = 699000, 5711000  # near the viz fixture's study area
PARAMS = {"windows": [["2024-01-01", "2024-12-31"]], "imagery_ee_path": "COPERNICUS/S2_HARMONIZED",
          "composite": "max", "spectral_indexes": ["NDVI", "NDWI"], "min_observations": 1}


def _write(path, ndvi, clear=None, ndwi=None, left=LEFT, top=TOP):
    ndvi = np.asarray(ndvi, dtype="float32")
    clear = np.full_like(ndvi, 5) if clear is None else np.asarray(clear, dtype="float32")
    ndwi = -ndvi if ndwi is None else ndwi
    with rasterio.open(path, "w", driver="GTiff", width=ndvi.shape[1], height=ndvi.shape[0], count=3,
                       dtype="float32", crs=UTM, transform=Affine(10, 0, left, 0, -10, top), nodata=NODATA) as dst:
        dst.write(np.stack([ndvi, np.where(ndvi == NODATA, NODATA, ndwi), clear]))
        dst.descriptions = ("NDVI", "NDWI", "clear_observations")
        dst.update_tags(**{PARAMS_TAG: json.dumps(PARAMS)})
    return path


def _cells(**boxes):
    """Cells given in pixels from the raster's top-left corner: (col0, row0, col1, row1)."""
    geoms = [box(LEFT + 10 * a, TOP - 10 * d, LEFT + 10 * c, TOP - 10 * b) for a, b, c, d in boxes.values()]
    return gpd.GeoDataFrame({"h3_9": list(boxes)}, geometry=geoms, crs=UTM)


def _values(raster, cells, **kw):
    return aggregate_to_cells(raster, cells, "h3_9", **kw).set_index("h3_9")


def test_cell_value_is_the_median_of_its_pixels(tmp_path):
    ndvi = np.zeros((10, 10))
    ndvi[0:2, 0:2] = [[0.1, 0.2], [0.3, 0.9]]
    ndvi[5:, 5:] = 0.6
    out = _values(_write(tmp_path / "r.tif", ndvi), _cells(a=(0, 0, 2, 2), b=(5, 5, 10, 10)))
    assert out.loc["a", "NDVI"] == pytest.approx(0.25) and out.loc["a", "NDWI"] == pytest.approx(-0.25)
    assert out.loc["b", "NDVI"] == pytest.approx(0.6) and out.loc["b", "clear_observations"] == 5
    assert list(out.columns) == ["NDVI", "NDWI", "clear_observations"]


def test_cells_in_another_projection_are_measured_in_the_right_place(tmp_path):
    ndvi = np.zeros((40, 40))
    ndvi[20:30, 10:20] = 0.8
    cells = _cells(a=(10, 20, 20, 30)).to_crs(27700)
    assert _values(_write(tmp_path / "r.tif", ndvi), cells).loc["a", "NDVI"] == pytest.approx(0.8)


def test_cell_smaller_than_a_pixel_takes_the_pixel_under_it(tmp_path):
    ndvi = np.arange(100).reshape(10, 10) / 100
    out = _values(_write(tmp_path / "r.tif", ndvi), _cells(a=(3.05, 4.05, 3.15, 4.15)))
    assert out.loc["a", "NDVI"] == pytest.approx(0.43)


def test_cell_on_the_study_edge_uses_the_ground_outside_too(tmp_path):
    """The raster goes 1 km past the study area, and a cell is the whole cell."""
    ndvi = np.full((10, 10), 0.2)
    ndvi[:, 4:] = 0.8  # outside the study area, most of the cell
    assert _values(_write(tmp_path / "r.tif", ndvi), _cells(a=(2, 2, 10, 8))).loc["a", "NDVI"] == pytest.approx(0.8)


def test_cell_never_seen_clear_is_unknown_not_zero(tmp_path):
    out = _values(_write(tmp_path / "r.tif", np.full((10, 10), NODATA), clear=np.zeros((10, 10))), _cells(a=(0, 0, 5, 5)))
    assert np.isnan(out.loc["a", "NDVI"]) and out.loc["a", "clear_observations"] == 0


def test_ground_not_downloaded_is_left_out_of_a_cell(tmp_path):
    ndvi, clear = np.full((10, 10), 0.5), np.full((10, 10), 4.0)
    ndvi[:, 5:], clear[:, 5:] = NODATA, NODATA
    out = _values(_write(tmp_path / "r.tif", ndvi, clear), _cells(a=(3, 0, 10, 10), b=(6, 0, 9, 9), c=(200, 200, 210, 210)))
    assert out.loc["a", "NDVI"] == pytest.approx(0.5) and out.loc["a", "clear_observations"] == 4
    assert np.isnan(out.loc["b", "NDVI"]) and np.isnan(out.loc["c", "NDVI"])


def test_cells_with_too_few_clear_views_are_unknown(tmp_path):
    raster = _write(tmp_path / "r.tif", np.full((10, 10), 0.5), clear=np.full((10, 10), 2))
    assert np.isnan(_values(raster, _cells(a=(0, 0, 5, 5)), min_observations=3).loc["a", "NDVI"])


# --------------------------------------------------------------------------
# The command
# --------------------------------------------------------------------------
@pytest.fixture
def study(tmp_path, monkeypatch):
    """The viz fixture with an H3 grid of two cells, and Earth Engine's census half replaced."""
    make_outputs(tmp_path, merged=True)
    db = tmp_path / "database"
    tracts = gpd.read_parquet(db / "census_boundaries.parquet")
    tracts.assign(h3_9=["c0", "c1"], area=1.0)[["DIST", "TRACT", "h3_9", "area", "geometry"]].to_parquet(
        db / "h3_boundaries_res9.parquet", index=False)
    pd.DataFrame({"building_id": ["0", "1", "2"], "DIST": "D0", "TRACT": ["T0", "T0", "T1"], "h3_9": ["c0", "c0", "c1"]}) \
        .to_parquet(db / "h3_buildings_overlay_res9.parquet", index=False)

    regions = []

    def fake_region(code, *a, output_dir, **kw):
        regions.append(code)
        df = pd.DataFrame({"DIST": [code] * 2, "TRACT": ["T0", "T1"], "NDVI": [0.4, 0.5]})
        df.to_csv(output_dir / f"Spectral_{code}.csv", index=False)
        return df

    monkeypatch.setattr(spectral, "setup_gee", lambda project=None: None)
    monkeypatch.setattr(spectral, "process_geo_code", fake_region)
    monkeypatch.setattr("verdance.optional.spectral_raster.download_spectral_raster", lambda b, path, params, **k: _raster(path))
    return tmp_path, regions


def _raster(path):
    x, y = gpd.GeoSeries.from_xy([530000], [180000], crs=27700).to_crs(UTM).get_coordinates().iloc[0]
    left, top = x // 10 * 10 - 500, y // 10 * 10 + 500
    return _write(path, np.full((100, 100), 0.7), left=left, top=top)


def _run(base, *args, extra="", census=None):
    from loguru import logger

    from verdance import cli

    cfg = base / "cfg.yaml"
    cfg.write_text(
        f"study_area_name: T\ncrs: EPSG:27700\ngee_boundaries_asset: a/b\nspectral: {{source: earth_engine}}\n"
        f"data: {{census_boundaries: {census or base / 'database' / 'census_boundaries.parquet'}}}\n"
        f"columns: {{geo_levels: [DIST, TRACT]}}\noutput: {{base_dir: {base}}}\n{extra}"
    )
    try:
        return CliRunner().invoke(cli.app, ["run", "-c", str(cfg), "-p", "Spectral", *args])
    finally:
        logger.remove()
        logger.add(sys.stderr)


def test_grid_spectral_reads_the_raster_and_calls_no_earth_engine(study):
    base, regions = study
    _raster(base / "database" / RASTER_NAME)
    res = _run(base, "--dggs", "h3", "--dggs_resolution", "9")
    assert res.exit_code == 0, res.output
    assert regions == []
    out = pd.read_csv(base / "Spectral_h3_9" / "Spectral_D0.csv")
    assert list(out["h3_9"]) == ["c0", "c1"] and out["NDVI"].round(3).tolist() == [0.7, 0.7]
    status = read_module_status(base / "Spectral_h3_9")
    assert status.succeeded == {"D0"} and status.params == {**PARAMS, "source": "earth_engine"}
    assert not (base / "Spectral").exists() or not list((base / "Spectral").glob("*.csv"))


def test_grid_spectral_without_a_raster_says_to_run_spectral_first(study):
    base, _ = study
    res = _run(base, "--dggs", "h3", "--dggs_resolution", "9")
    assert res.exit_code == 1
    assert "Spectral" in res.output and "without --dggs" in res.output


def test_grid_spectral_prepares_the_boundaries_itself(study, monkeypatch):
    """A study with satellite images and nothing else has no other step to prepare them."""
    base, _ = study
    _raster(base / "database" / RASTER_NAME)
    census = base / "tracts.parquet"
    (base / "database" / "census_boundaries.parquet").rename(census)
    for cells in (base / "database").glob("h3_boundaries_res*.parquet"):
        cells.rename(base / cells.name)
    built = []

    def grid(spark, db, *_, **__):
        built.append((db / "census_boundaries.parquet").exists())
        return (base / "h3_boundaries_res9.parquet"), None

    monkeypatch.setattr("verdance.pipeline.ensure_dggs_files", grid)
    monkeypatch.setattr("verdance.utils.sedona_config.get_spark", lambda: None)
    res = _run(base, "--dggs", "h3", "--dggs_resolution", "9", census=census)
    assert res.exit_code == 0, res.output
    assert built == [True] and (base / "Spectral_h3_9" / "Spectral_D0.csv").exists()


def test_config_dggs_runs_census_then_cells(study):
    base, regions = study
    res = _run(base, extra="dggs: h3\ndggs_resolution: 9\n")
    assert res.exit_code == 0, res.output
    assert regions == ["D0"] and (base / "Spectral" / "Spectral_D0.csv").exists()
    assert (base / "Spectral_h3_9" / "Spectral_D0.csv").exists()


def test_config_dggs_with_no_raster_still_gives_the_census_result(study):
    base, _ = study
    res = _run(base, "--no-spectral_raster", extra="dggs: h3\ndggs_resolution: 9\n")
    assert res.exit_code == 0, res.output
    assert (base / "Spectral" / "Spectral_D0.csv").exists() and not (base / "Spectral_h3_9").exists()


# --------------------------------------------------------------------------
# What reads it
# --------------------------------------------------------------------------
def _grid_outputs(base):
    for module, cols in (
        ("T30", {"canopy_cover": [5.0, 60.0], "total_pixels": [100, 100]}), ("Tree_count", {"tree_count": [1, 7]}),
        ("Spectral", {"NDVI": [0.31, 0.62], "clear_observations": [9, 9]}),
    ):
        (base / f"{module}_h3_9").mkdir(exist_ok=True)
        pd.DataFrame({"DIST": "D0", "h3_9": ["c0", "c1"], **cols}).to_csv(base / f"{module}_h3_9" / f"{module}_D0.csv", index=False)


def test_the_map_offers_ndvi_on_a_grid(study):
    from verdance.viz.catalog import build_catalog

    base, _ = study
    _grid_outputs(base)
    grid = next(u for u in build_catalog(make_config(base)).unit_layers if u.name == "h3_9")
    source = next(s for s in grid.sources if s.module == "Spectral")
    assert source.key == "h3_9" and set(source.metrics) == {"NDVI", "clear_observations"}


@pytest.mark.parametrize("with_spectral", [True, False])
def test_grid_merge_table_carries_ndvi(sedona, study, with_spectral):
    from verdance.merge import merge_output_csv, process_data

    base, _ = study
    _grid_outputs(base)
    if not with_spectral:
        (base / "Spectral_h3_9" / "Spectral_D0.csv").unlink()
    cfg = make_config(base)
    merge_output_csv(sedona, cfg, [50], dggs="h3", dggs_resolution=9)
    out = process_data(sedona, cfg, "h3_9", "h3_9", [50], dggs="h3", dggs_resolution=9).set_index("h3_9")
    if with_spectral:
        assert out["NDVI"].to_dict() == {"c0": 0.31, "c1": 0.62}
    else:
        assert "NDVI" not in out.columns and len(out) == 2
