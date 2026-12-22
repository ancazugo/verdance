"""Regression tests for all 29 high-severity fixes (H1-H29) before 0.5.0."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import rasterio
import shapely
from affine import Affine
from shapely.geometry import LineString, MultiPolygon, Point, Polygon, box

CRS = "EPSG:27700"


def _write_tif(
    path: Path,
    arr: np.ndarray,
    *,
    x0: float = 0.0,
    y1: float = 10.0,
    res: float = 1.0,
    crs: str = CRS,
    nodata=None,
) -> Path:
    h, w = arr.shape
    profile = dict(
        driver="GTiff", width=w, height=h, count=1, dtype=str(arr.dtype),
        crs=crs, transform=Affine(res, 0, x0, 0, -res, y1),
    )
    if nodata is not None:
        profile["nodata"] = nodata
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(arr, 1)
    return path


# ---------------------------------------------------------------------------
# H1: Numeric float64 / int64 geo_code normalisation across modules, Trees & Spectral
# ---------------------------------------------------------------------------

def test_h1_numeric_geo_codes_filenames_trees_and_spectral(tmp_path, monkeypatch):
    from verdance.config.loader import load_config
    from verdance.optional import spectral, tree_segmentation
    from verdance.utils.run_status import region_output_path

    # 1. Trees --geo_code "1001" against int64 boundaries writes trees_1001.parquet
    chm_dir = tmp_path / "chm"
    chm_dir.mkdir()
    _write_tif(chm_dir / "t.tif", np.zeros((20, 20), dtype=np.float32), x0=0, y1=20)
    bounds = gpd.GeoDataFrame({"d": pd.Series([1001], dtype="int64")}, geometry=[box(2, 2, 18, 18)], crs=CRS)
    bpath = tmp_path / "bounds.parquet"
    bounds.to_parquet(bpath)
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"""
study_area_name: "Test"
crs: "{CRS}"
data:
  census_boundaries: "{bpath}"
  chm_tiles_dir: "{chm_dir}"
  trees_dir: "{tmp_path / 'trees'}"
columns:
  geo_levels: ["d"]
output:
  base_dir: "{tmp_path}"
""")
    cfg = load_config(cfg_path)
    out_trees = tree_segmentation.process_geo_code("d", "1001", cfg, bounds, n_workers=1)
    assert out_trees == tmp_path / "trees" / "trees_1001.parquet"
    assert out_trees.exists()

    # 2. Spectral with np.int64(1001) unwraps scalar for GEE, writes Spectral_1001.csv, and uses str keys in dates_out
    seen_eq = []

    class _FakeEE:
        class Filter:
            @staticmethod
            def eq(prop, val):
                seen_eq.append((prop, val, type(val)))
                return ("eq", prop, val)

        class Feature:
            def __init__(self, g):
                self.g = g

            def set(self, k, v):
                return self

        class FeatureCollection:
            def __init__(self, x):
                self.x = x

            def filter(self, f):
                return self

            def aggregate_array(self, col):
                return SimpleNamespace(distinct=lambda: SimpleNamespace(map=lambda fn: ["1001"]))

            def union(self):
                return SimpleNamespace(geometry=lambda: "g")

    monkeypatch.setitem(sys.modules, "ee", _FakeEE)
    monkeypatch.setattr(spectral, "build_collection", lambda *a, **kw: "col")
    monkeypatch.setattr(spectral, "composite_indices", lambda *a, **kw: "img")
    monkeypatch.setattr(spectral, "observation_dates", lambda col: {"scenes": 3})
    monkeypatch.setattr(
        spectral,
        "calculate_median_index",
        lambda img, fc: SimpleNamespace(
            getInfo=lambda: {"features": [{"properties": {"d": 1001, "NDVI": 0.4, "clear_observations": 3}}]}
        ),
    )
    sp_dir = tmp_path / "Spectral"
    sp_dir.mkdir()
    dates_out = {}
    res = spectral.process_geo_code(
        np.int64(1001), "d", "d", "S2", [("2023-06-01", "2023-07-01")], 20.0, ["NDVI"],
        sp_dir, "projects/x/bounds", dates_out=dates_out,
    )
    assert res is not None
    assert seen_eq == [("d", 1001, int)]
    assert region_output_path(sp_dir, "Spectral", 1001.0).exists()
    assert dates_out == {"1001": {"scenes": 3}}
    json.dumps(dates_out)  # must be JSON-serialisable without TypeError


# ---------------------------------------------------------------------------
# H2: local_target supports Spectral NDVI and respects canopy bounds & failed status
# ---------------------------------------------------------------------------

def test_h2_local_target_spectral_and_canopy_bounds(sedona, tmp_path):
    from verdance.config.loader import load_config
    from verdance.merge import attach_local_target, compute_compliance

    db = tmp_path / "database"
    db.mkdir()
    census = tmp_path / "census.parquet"
    gpd.GeoDataFrame({"d": ["D1"], "w": ["W1"]}, geometry=[box(0, 0, 100, 100)], crs=CRS).to_parquet(census)
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"""
study_area_name: "Arid"
crs: "{CRS}"
data:
  census_boundaries: "{census}"
columns:
  geo_levels: ["d", "w"]
local_target:
  name: "Desert Green"
  column: "NDVI"
  threshold: 0.3
  adopted_by: "City Council"
output:
  base_dir: "{tmp_path}"
""")
    cfg = load_config(cfg_path)

    sedona.createDataFrame(pd.DataFrame({"building_id": ["b1", "b2"], "d": ["D1", "D1"], "w": ["W1", "W2"]})) \
        .createOrReplaceTempView("boundaries_buildings_overlay")
    sedona.createDataFrame(pd.DataFrame({
        "building_id": ["b1", "b2"], "d": ["D1", "D1"], "w": ["W1", "W2"],
        "tree_count_50m": [4, 4], "distance_euclidean": [100.0, 100.0],
    })).createOrReplaceTempView("t3_300")
    sedona.createDataFrame(pd.DataFrame({"d": ["D1", "D1"], "w": ["W1", "W2"], "canopy_cover": [10.0, 10.0]})) \
        .createOrReplaceTempView("t30")
    sedona.createDataFrame(pd.DataFrame({"d": ["D1", "D1"], "w": ["W1", "W2"], "NDVI": [0.45, 0.15]})) \
        .createOrReplaceTempView("spectral")

    comp = compute_compliance(sedona, cfg, "d", "w", [50], [], rule_t3_buffer=50).toPandas()
    bld = pd.read_parquet(db / "T3_30_300_buildings.parquet").set_index("building_id")
    assert bool(bld.loc["b1", "meets_local_target"]) is True
    assert bool(bld.loc["b2", "meets_local_target"]) is False
    assert comp.loc[0, "pct_meets_local_target"] == pytest.approx(50.0)

    # Canopy local_target respects straddling bounds and failed t30_status
    cfg.local_target.column = "canopy_cover"
    cfg.local_target.threshold = 15.0
    frame = pd.DataFrame({
        "canopy_cover": [20.0, 20.0, 20.0],
        "canopy_cover_min": [10.0, 18.0, 18.0],
        "canopy_cover_max": [30.0, 22.0, 22.0],
        "t30_status": ["incomplete", "measured", "failed"],
    })
    out = attach_local_target(frame, cfg)
    assert pd.isna(out.loc[0, "meets_local_target"])  # straddles 15%
    assert bool(out.loc[1, "meets_local_target"]) is True
    assert pd.isna(out.loc[2, "meets_local_target"])  # failed t30_status


# ---------------------------------------------------------------------------
# H3 & H4: run_outcome weighted separation + DGGS merge_outcome naming
# ---------------------------------------------------------------------------

def test_h3_h4_run_outcome_weighted_separation_and_dggs_outcome_name():
    from verdance.merge import PARTIAL, run_outcome
    from verdance.pipeline import unit_output_name

    df = pd.DataFrame({
        "district": ["D1"],
        "eligible_buildings": [50],
        "unknown_meets_3": [1],
        "unknown_dwellings_meets_3": [200.4],
    })
    out = run_outcome(df)
    assert out["outcome"] == PARTIAL
    assert out["unknown"] == {"meets_3": 1}
    assert out["weighted_unknown"] == {"dwellings_meets_3": 200.4}

    # Fractional weighted unknown (0.4) must not be truncated to 0
    df_frac = pd.DataFrame({
        "district": ["D1"],
        "eligible_buildings": [10],
        "unknown_meets_3": [0],
        "unknown_residents_meets_3": [0.4],
    })
    out_frac = run_outcome(df_frac)
    assert out_frac["outcome"] == PARTIAL
    assert out_frac["weighted_unknown"]["residents_meets_3"] == pytest.approx(0.4)

    # H4: merge_outcome is grid-suffixed in DGGS mode
    assert unit_output_name("merge_outcome", "h3", 9) == "merge_outcome_h3_9"
    assert unit_output_name("merge_outcome") == "merge_outcome"


# ---------------------------------------------------------------------------
# H5 & H6: Cache check in Heights, manifest-less provenance, weights/params provenance
# ---------------------------------------------------------------------------

def test_h5_h6_provenance_weights_params_manifestless_and_heights_cache(tmp_path):
    from verdance.cli import _run_heights
    from verdance.config.schema import ColumnMapping, DataPaths, OutputPaths, VerdanceConfig, WeightsConfig
    from verdance.merge import module_provenance_report
    from verdance.pipeline import _setup_parquet_files
    from verdance.utils import provenance as prov

    cpath = tmp_path / "census.parquet"
    bpath = tmp_path / "buildings.parquet"
    gpd.GeoDataFrame({"d": ["D1"]}, geometry=[box(0, 0, 100, 100)], crs=CRS).to_parquet(cpath)
    gpd.GeoDataFrame({"id": ["b1"], "dw": [2]}, geometry=[box(10, 10, 20, 20)], crs=CRS).to_parquet(bpath)

    cfg = VerdanceConfig(
        study_area_name="t", crs=CRS,
        data=DataPaths(census_boundaries=str(cpath), buildings=str(bpath), meta_chm="v2"),
        columns=ColumnMapping(geo_levels=["d"], building_id="id", park_function_col="fn", park_function_value="park"),
        output=OutputPaths(base_dir=str(tmp_path / "out")),
        weights=WeightsConfig(column="dw", unit="dwellings"),
        context_buffer=0,
    )
    db = tmp_path / "out" / "database"
    _setup_parquet_files(cfg, db)

    # H6: weights changes invalidate input_provenance; T300 & T30 module_params capture config settings
    cfg2 = VerdanceConfig(
        study_area_name="t", crs=CRS,
        data=cfg.data, columns=cfg.columns, output=cfg.output,
        weights=WeightsConfig(column="other_col", unit="dwellings"),
        context_buffer=0,
    )
    assert prov.describe_differences(prov.input_provenance(cfg), prov.input_provenance(cfg2))
    t300_p = prov.module_params(cfg, "T300", {"max_snap_distance": 100})
    assert {"fetch_buffer", "park_min_area_ha", "park_function_col", "park_function_value"} <= set(t300_p)
    t30_p = prov.module_params(cfg, "T30", {"low_threshold": 3, "high_threshold": 60, "gee_scale": 1.0})
    assert t30_p["canopy_source"] == "meta_chm:v2" and t30_p["canopy_product"] == "height"

    # H5: _run_heights refuses changed inputs unless rebuild_cache=True
    with pytest.raises(prov.IncompatibleCacheError):
        _run_heights(cfg2, overwrite=True, rebuild_cache=False)

    # H5: directory with CSVs and no manifest is unverifiable and consistent=False
    (tmp_path / "out" / "T30").mkdir(parents=True, exist_ok=True)
    (tmp_path / "out" / "T30" / "T30_D1.csv").write_text("d,canopy_cover\nD1,30.0\n")
    rep = module_provenance_report(tmp_path / "out", cfg)
    assert "T30" in rep["unverifiable"]
    assert rep["consistent"] is False


# ---------------------------------------------------------------------------
# H7, H8, H9, H10: Building-free DGGS, geom name, park_id==ref, park filtering
# ---------------------------------------------------------------------------

def test_h7_building_free_dggs_load_tables(sedona, tmp_path):
    from verdance.config.schema import ColumnMapping, DataPaths, OutputPaths, VerdanceConfig
    from verdance.pipeline import load_tables

    cpath = tmp_path / "census.parquet"
    gpd.GeoDataFrame({"d": ["D1"]}, geometry=[box(540_000, 258_000, 540_500, 258_500)], crs=CRS).to_parquet(cpath)
    cfg = VerdanceConfig(
        study_area_name="t", crs=CRS,
        data=DataPaths(census_boundaries=str(cpath)),
        columns=ColumnMapping(geo_levels=["d"]),
        output=OutputPaths(base_dir=str(tmp_path / "out")),
        context_buffer=0,
    )
    tables = load_tables(sedona, cfg, dggs="geohash", dggs_resolution=6, load_roads_parks=False, load_buildings=False)
    assert not tables["census_boundaries_gdf"].empty
    assert (tmp_path / "out" / "database" / "geohash_boundaries_res6.parquet").exists()


def test_h8_h9_h10_vector_geom_name_renames_and_park_filters(tmp_path):
    from verdance.config.schema import ColumnMapping, DataPaths, OutputPaths, VerdanceConfig
    from verdance.pipeline import (
        _filter_park_access,
        _filter_parks,
        _read_vector,
        _rename_columns,
        _setup_parquet_files,
    )

    # H8: non-"geometry" GeoParquet column is normalised to "geometry"
    p = tmp_path / "custom_geom.parquet"
    g = gpd.GeoDataFrame({"id": [1]}, geometry=gpd.GeoSeries([box(0, 0, 10, 10)], name="geom"), crs=CRS)
    g.to_parquet(p)
    read = _read_vector(str(p))
    assert read.geometry.name == "geometry"

    # H9: swapped renames keep both columns; park_id == park_access_ref_col keeps both
    swapped = _rename_columns(
        gpd.GeoDataFrame({"a": [1], "b": [2]}, geometry=[Point(0, 0)], crs=CRS),
        {"a": "b", "b": "a"},
    )
    assert swapped["a"].iloc[0] == 2 and swapped["b"].iloc[0] == 1

    cpath = tmp_path / "census.parquet"
    pkpath = tmp_path / "parks.parquet"
    gpd.GeoDataFrame({"d": ["D1"]}, geometry=[box(0, 0, 200, 200)], crs=CRS).to_parquet(cpath)
    gpd.GeoDataFrame({"gid": [101], "fn": [0], "park_area_m2": [999_999.0]}, geometry=[box(0, 0, 10, 10)], crs=CRS).to_parquet(pkpath)
    cfg = VerdanceConfig(
        study_area_name="t", crs=CRS,
        data=DataPaths(census_boundaries=str(cpath), parks_sites=str(pkpath), parks_access=str(pkpath)),
        columns=ColumnMapping(geo_levels=["d"], park_id="gid", park_access_ref_col="gid",
                              park_function_col="fn", park_function_value=0),
        output=OutputPaths(base_dir=str(tmp_path / "out")),
        park_min_area_ha=0.0,
        context_buffer=0,
    )
    db = tmp_path / "out" / "database"
    _setup_parquet_files(cfg, db)
    pa_df = gpd.read_parquet(db / "parks_access.parquet")
    assert {"park_id", "park_access_ref"} <= set(pa_df.columns)

    # H10: park_function_value=0 filters cleanly, recomputes area from geometry (100 m², not fake 999999),
    # and _filter_park_access matches int park_id against str park_access_ref
    sites = gpd.GeoDataFrame(
        {"park_id": [101, 102], "fn": [0, 1], "park_area_m2": [999_999.0, 999_999.0]},
        geometry=[box(0, 0, 10, 10), box(0, 0, 100, 100)], crs=CRS,
    )
    filtered = _filter_parks(sites, cfg)
    assert list(filtered["park_id"]) == [101]
    assert filtered.loc[0, "park_area_m2"] == pytest.approx(100.0)

    access = gpd.GeoDataFrame({"park_id": [1], "park_access_ref": ["101"]}, geometry=[Point(0, 0)], crs=CRS)
    linked = _filter_park_access(access, filtered, cfg)
    assert len(linked) == 1


# ---------------------------------------------------------------------------
# H11, H12, H13: validation GeoParquet/multi-tile/antimeridian, find_overlapping_files, requirements
# ---------------------------------------------------------------------------

def test_h11_h12_h13_validation_file_discovery_and_requirements(tmp_path):
    from verdance.config.requirements import missing_inputs
    from verdance.config.schema import ColumnMapping, DataPaths, OutputPaths, TreeSegmentationConfig, VerdanceConfig
    from verdance.utils.data_processing import (
        find_overlapping_files, load_trees_gdf, rename_tree_columns, stamp_searched_area,
    )
    from verdance.validation import check_park_access_references, check_projection, check_tree_inventory

    # H11: GeoParquet census + 2-tile trees dir (tile 2 overlaps) + 2500-park access ref at end
    census = tmp_path / "census.parquet"
    gpd.GeoDataFrame({"d": ["D1"]}, geometry=[box(0, 0, 100, 100)], crs=CRS).to_parquet(census)
    tdir = tmp_path / "trees"
    tdir.mkdir()
    gpd.GeoDataFrame({"treeID": [1], "height": [10.0], "area": [20.0]}, geometry=[box(5000, 5000, 5010, 5010)], crs=CRS).to_parquet(tdir / "01_far.parquet")
    gpd.GeoDataFrame({"treeID": [2], "height": [10.0], "area": [20.0]}, geometry=[box(10, 10, 20, 20)], crs=CRS).to_parquet(tdir / "02_near.parquet")
    parks = tmp_path / "parks.parquet"
    gpd.GeoDataFrame({"id": [f"P{i}" for i in range(2500)]}, geometry=[box(0, 0, 10, 10)] * 2500, crs=CRS).to_parquet(parks)
    access = tmp_path / "access.parquet"
    gpd.GeoDataFrame({"park_ref": ["P2499"]}, geometry=[Point(0, 0)], crs=CRS).to_parquet(access)

    cfg = VerdanceConfig(
        study_area_name="t", crs=CRS,
        data=DataPaths(census_boundaries=str(census), trees_dir=str(tdir), parks_sites=str(parks), parks_access=str(access)),
        columns=ColumnMapping(geo_levels=["d"], park_id="id", park_access_ref_col="park_ref"),
        output=OutputPaths(base_dir=str(tmp_path / "out")),
    )
    assert [m for lvl, m in check_tree_inventory(cfg) if lvl == "error"] == []
    assert check_park_access_references(cfg) == []

    # H11: antimeridian boundary in UTM 60S (EPSG:32760) passes check_projection cleanly
    fiji = tmp_path / "fiji.parquet"
    gpd.GeoDataFrame(
        {"d": ["F1"]},
        geometry=[MultiPolygon([box(179.5, -18.0, 179.9, -17.5), box(-179.9, -18.0, -179.5, -17.5)])],
        crs="EPSG:4326",
    ).to_parquet(fiji)
    cfg_fiji = VerdanceConfig(
        study_area_name="Fiji", crs="EPSG:32760",
        data=DataPaths(census_boundaries=str(fiji)),
        columns=ColumnMapping(geo_levels=["d"]),
        output=OutputPaths(base_dir=str(tmp_path / "out_fiji")),
    )
    assert check_projection(cfg_fiji) == []

    # H12: multi-layer gpkg honours layer, null-CRS parquet honours fallback_crs, 0-row parquet doesn't fail,
    # and rename_tree_columns drops colliding pre-existing columns
    gpkg = tmp_path / "multi.gpkg"
    gpd.GeoDataFrame({"a": [1]}, geometry=[box(9000, 9000, 9010, 9010)], crs=CRS).to_file(gpkg, driver="GPKG", layer="junk")
    gpd.GeoDataFrame({"treeID": [1], "height": [10.0], "area": [20.0]}, geometry=[box(10, 10, 20, 20)], crs=CRS).to_file(gpkg, driver="GPKG", layer="crowns")
    bound = gpd.GeoDataFrame({"d": ["D1"]}, geometry=[box(0, 0, 100, 100)], crs=CRS)
    assert find_overlapping_files(bound, tmp_path, "*.gpkg", layer="crowns") == [gpkg]

    null_dir = tmp_path / "null_crs"
    null_dir.mkdir()
    gpd.GeoDataFrame({"treeID": [1], "height": [10.0], "area": [20.0]}, geometry=[box(10, 10, 20, 20)], crs=None).to_parquet(null_dir / "t.parquet")
    assert find_overlapping_files(bound, null_dir, "*.parquet", fallback_crs=CRS) == [null_dir / "t.parquet"]

    empty_dir = tmp_path / "empty_trees"
    empty_dir.mkdir()
    gpd.GeoDataFrame({"treeID": pd.Series(dtype="int64"), "height": pd.Series(dtype="float64"), "area": pd.Series(dtype="float64")},
                     geometry=gpd.GeoSeries([], crs=CRS), crs=CRS).to_parquet(empty_dir / "trees_D1.parquet")
    stamp_searched_area(empty_dir / "trees_D1.parquet", box(0, 0, 100, 100), CRS)
    loaded_empty = load_trees_gdf(empty_dir, bound, cfg)
    assert loaded_empty.empty

    dup_df = gpd.GeoDataFrame({"height": [10.0], "tree_height": [99.0], "area": [20.0]}, geometry=[Point(0, 0)], crs=CRS)
    renamed = rename_tree_columns(dup_df, cfg)
    assert list(renamed.columns).count("tree_height") == 1
    assert renamed["tree_height"].iloc[0] == 10.0

    # H13: Trees and Spectral requirements
    cfg_meta_trees = VerdanceConfig(
        study_area_name="t", crs=CRS,
        data=DataPaths(census_boundaries=str(census), trees_dir=str(tdir)),
        columns=ColumnMapping(geo_levels=["d"]),
        output=OutputPaths(base_dir=str(tmp_path / "out")),
        tree_segmentation=TreeSegmentationConfig(source="meta"),
    )
    assert missing_inputs(cfg_meta_trees, "Trees") == []
    assert any("gee_boundaries_asset" in m for m in missing_inputs(cfg_meta_trees, "Spectral"))
    cfg_meta_trees.gee_boundaries_asset = "projects/x/bounds"
    assert missing_inputs(cfg_meta_trees, "Spectral") == []
    cfg_chm_trees = VerdanceConfig(
        study_area_name="t", crs=CRS,
        data=DataPaths(census_boundaries=str(census), canopy_height_ee_path="ee/asset"),
        columns=ColumnMapping(geo_levels=["d"]),
        output=OutputPaths(base_dir=str(tmp_path / "out")),
        tree_segmentation=TreeSegmentationConfig(source="chm_tiles"),
    )
    miss_t = missing_inputs(cfg_chm_trees, "Trees")
    assert any("trees_dir" in m for m in miss_t) and any("chm_tiles_dir" in m for m in miss_t)


# ---------------------------------------------------------------------------
# H14: Vector canopy crowns clipped to survey_extent
# ---------------------------------------------------------------------------

def test_h14_vector_canopy_overhanging_survey_extent_never_exceeds_100_or_double_counts(sedona):
    from verdance.t30 import get_canopy_cover_vector
    from verdance.t30_buildings import get_canopy_cover_buildings_vector
    from verdance.utils.data_processing import view_suffix

    unit = gpd.GeoDataFrame({"u": ["U1"]}, geometry=[box(0, 0, 10, 10)], crs=CRS)  # 100 m²
    corridor = gpd.GeoDataFrame(geometry=[box(0, 0, 2, 10)], crs=CRS)  # 20 m² surveyed
    # 40 m² crown: 20 m² inside corridor, 20 m² overhanging outside.
    # Observed ground is corridor ∪ crown = 40 m² (never 20 m² -> 200% cover,
    # and never double-counted with 80 m² unobserved -> 120% max).
    trees = gpd.GeoDataFrame({"tree_height": [10.0]}, geometry=[box(0, 0, 4, 10)], crs=CRS)

    out_u = get_canopy_cover_vector(unit, trees, survey_extent=corridor)
    assert out_u.loc[0, "observed_area_m2"] == pytest.approx(40.0)
    assert out_u.loc[0, "canopy_area_m2"] == pytest.approx(40.0)
    assert out_u.loc[0, "canopy_cover"] == pytest.approx(100.0)
    assert out_u.loc[0, "canopy_cover_min"] == pytest.approx(40.0)
    assert out_u.loc[0, "canopy_cover_max"] == pytest.approx(100.0)

    sfx = view_suffix("H14")
    sedona.createDataFrame(gpd.GeoDataFrame({"building_id": ["b1"]}, geometry=[box(0, 0, 10, 10)], crs=CRS)) \
        .createOrReplaceTempView(f"buildings_buffers_{sfx}")
    out_b = get_canopy_cover_buildings_vector(sedona, "H14", trees, survey_extent=corridor)
    assert out_b.loc[0, "observed_area_m2"] == pytest.approx(40.0)
    assert out_b.loc[0, "canopy_area_m2"] == pytest.approx(40.0)
    assert out_b.loc[0, "canopy_cover"] == pytest.approx(100.0)
    assert out_b.loc[0, "canopy_cover_max"] == pytest.approx(100.0)


# ---------------------------------------------------------------------------
# H15: T300 reversed edge, parallel opposite streets, null/empty building geom
# ---------------------------------------------------------------------------

def test_h15_t300_reversed_edge_parallel_streets_and_empty_geom():
    from verdance.t300 import get_closest_park_manhattan, get_road_graph_distances

    # 1. Reversed edge (1, 2) digitised (500,0) -> (0,0)
    nodes = gpd.GeoDataFrame(
        {"x": [0.0, 500.0, 500.0], "y": [0.0, 0.0, 100.0]},
        geometry=[Point(0, 0), Point(500, 0), Point(500, 100)],
        index=pd.Index([1, 2, 3], name="osmid"), crs=CRS,
    )
    edges = gpd.GeoDataFrame(
        {"road_edge_length": [500.0, 100.0]},
        geometry=[LineString([(500, 0), (0, 0)]), LineString([(500, 0), (500, 100)])],
        index=pd.MultiIndex.from_tuples([(1, 2, 0), (2, 3, 0)], names=["u", "v", "key"]), crs=CRS,
    )
    blds = gpd.GeoDataFrame({"building_id": ["b1", "b_empty"]}, geometry=[Point(450, 0), None], crs=CRS)
    access = gpd.GeoDataFrame({"park_id": ["p1"]}, geometry=[Point(500, 100)], crs=CRS)
    graph, s_acc, s_bld = get_road_graph_distances(nodes, edges, access, blds)
    dist = get_closest_park_manhattan(graph, s_bld, s_acc).set_index("building_id")
    assert dist.loc["b1", "distance_manhattan"] == pytest.approx(150.0)
    assert dist.loc["b_empty", "route_status"] == "building_off_network"

    # 2. Parallel opposite-direction streets (1->2 via y=+200, 2->1 via y=-200) must not teleport
    nodes2 = gpd.GeoDataFrame(
        {"x": [0.0, 500.0], "y": [0.0, 0.0]},
        geometry=[Point(0, 0), Point(500, 0)],
        index=pd.Index([1, 2], name="osmid"), crs=CRS,
    )
    edges2 = gpd.GeoDataFrame(
        {"road_edge_length": [900.0, 900.0]},
        geometry=[
            LineString([(0, 0), (0, 200), (500, 200), (500, 0)]),
            LineString([(500, 0), (500, -200), (0, -200), (0, 0)]),
        ],
        index=pd.MultiIndex.from_tuples([(1, 2, 0), (2, 1, 0)], names=["u", "v", "key"]), crs=CRS,
    )
    blds2 = gpd.GeoDataFrame({"building_id": ["b1"]}, geometry=[Point(250, 200)], crs=CRS)
    acc2 = gpd.GeoDataFrame({"park_id": ["p1"]}, geometry=[Point(250, -200)], crs=CRS)
    g2, sa2, sb2 = get_road_graph_distances(nodes2, edges2, acc2, blds2)
    d2 = get_closest_park_manhattan(g2, sb2, sa2)
    assert d2.loc[0, "distance_manhattan"] == pytest.approx(900.0)


# ---------------------------------------------------------------------------
# H16 & H17: Geohash/A5 antimeridian & narrow strip + utils/geo.py
# ---------------------------------------------------------------------------

def test_h16_h17_dggs_geohash_a5_and_antimeridian_geo():
    from verdance.dggs import get_system
    from verdance.utils.geo import antimeridian_bboxes, antimeridian_total_bounds

    am = MultiPolygon([box(179.9, -18.0, 179.99, -17.9), box(-179.99, -18.0, -179.9, -17.9)])

    # H17: dissolved single-row MultiPolygon still splits across ±180°
    gdf_am = gpd.GeoDataFrame({"d": ["F1"]}, geometry=[am], crs="EPSG:4326")
    w, s, e, n = antimeridian_total_bounds(gdf_am)
    assert w == pytest.approx(179.9) and e == pytest.approx(-179.9)

    # H17: mixed boundary with a part whose own vertices cross 180° is not truncated
    crossing = Polygon([(179.8, -18.0), (-179.8, -18.0), (-179.8, -17.9), (179.8, -17.9)])
    mixed = MultiPolygon([box(179.9, -18.0, 179.95, -17.9), box(-179.95, -18.0, -179.9, -17.9), crossing])
    bboxes = antimeridian_bboxes(mixed)
    assert len(bboxes) == 2
    assert bboxes[0][0] == pytest.approx(179.8) and bboxes[1][2] == pytest.approx(-179.8)

    # H16: Geohash antimeridian enumerates only the local cells (not global 360°)
    gh_cells = list(get_system("geohash").cells_covering(am, 6))
    assert len(gh_cells) < 2000
    gh_union = shapely.union_all([p for _, p in gh_cells])
    assert 1.0 - am.intersection(gh_union).area / am.area < 1e-6

    # H16: A5 covers narrow strip and antimeridian MultiPolygon completely
    narrow = box(0.0, 52.0, 0.001, 52.05)
    for geom, res in [(narrow, 12), (am, 10)]:
        a5_cells = list(get_system("a5").cells_covering(geom, res))
        assert len(a5_cells) > 0
        a5_union = shapely.union_all([p for _, p in a5_cells])
        assert 1.0 - geom.intersection(a5_union).area / geom.area < 1e-6


# ---------------------------------------------------------------------------
# H18, H19, H20: viz scoped/float zero-fill, park function filter, tree layer/CRS/units
# ---------------------------------------------------------------------------

def test_h18_h19_h20_viz_zero_fill_parks_and_trees(tmp_path):
    from verdance.config.loader import load_config
    from verdance.utils.manifest import write_run_manifest
    from verdance.viz.catalog import build_catalog
    from verdance.viz.store import connect, ensure_store

    db = tmp_path / "database"
    db.mkdir()
    # Two districts ("01" succeeded, "02" failed) + numeric float64 ward 1001.0;
    # Ward "01" sits inside failed District "02" and must NOT be zero-filled!
    gpd.GeoDataFrame(
        {"district": ["01", "02"], "ward": ["02", "01"]},
        geometry=[box(0, 0, 100, 100), box(100, 0, 200, 100)],
        crs=CRS,
    ).to_parquet(db / "census_boundaries.parquet")
    gpd.GeoDataFrame(
        {"building_id": ["b1", "b2", "b3"]},
        geometry=[box(10, 10, 20, 20), box(30, 10, 40, 20), box(110, 10, 120, 20)],
        crs=CRS,
    ).to_parquet(db / "buildings.parquet")
    pd.DataFrame({
        "building_id": ["b1", "b2", "b3"],
        "district": ["01", "01", "02"],
        "ward": ["02", "02", "01"],
    }).to_parquet(db / "census_buildings_overlay.parquet")

    t3_dir = tmp_path / "T3"
    t3_dir.mkdir()
    pd.DataFrame({"building_id": ["b1"], "tree_count_50m": [5]}).to_csv(t3_dir / "T3_01_50m.csv", index=False)
    write_run_manifest(
        t3_dir, "T3", ["01", "02"], ["01"], ["02"],
        extra={"geo_level": "district", "buffer": 50, "query_method": "rdd"},
    )

    # H20: parks with function filter (golf course >= 1 ha must have used=False)
    gpd.GeoDataFrame(
        {"park_id": ["p1", "p2"], "name": ["Park", "Golf"], "fn": ["Public Park", "Golf Course"]},
        geometry=[box(0, 0, 200, 200), box(200, 0, 400, 200)],
        crs=CRS,
    ).to_parquet(db / "parks_sites.parquet")

    # H20: multi-layer gpkg trees in feet with non-numeric height string
    trees_gpkg = tmp_path / "trees.gpkg"
    gpd.GeoDataFrame({"id": [1]}, geometry=[Point(0, 0)], crs=CRS).to_file(trees_gpkg, driver="GPKG", layer="junk")
    gpd.GeoDataFrame(
        {"treeID": [1, 2], "height": ["60", "unknown"], "area": ["100", "bad"]},
        geometry=[Point(15, 15), Point(25, 25)],
        crs=CRS,
    ).to_file(trees_gpkg, driver="GPKG", layer="crowns")

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"""
study_area_name: "VizTest"
crs: "{CRS}"
park_min_area_ha: 0.5
data:
  census_boundaries: "{db / 'census_boundaries.parquet'}"
  trees_dir: "{trees_gpkg}"
  tree_units: "ft"
columns:
  geo_levels: ["district", "ward"]
  park_function_col: "fn"
  park_function_value: "Public Park"
  tree_layer: "crowns"
output:
  base_dir: "{tmp_path}"
""")
    cfg = load_config(cfg_path)
    cat = build_catalog(cfg)
    store = ensure_store(cat, rebuild=True)
    con = connect(store, read_only=True)
    try:
        b = dict(con.execute("SELECT id, tree_count_50m FROM buildings").fetchall())
        assert b["b1"] == 5
        assert b["b2"] == 0, "absent building in succeeded rdd district 01 gets 0"
        assert b["b3"] is None, "ward 01 in failed district 02 must NOT collide with district 01"

        parks = dict(con.execute("SELECT id, used FROM parks").fetchall())
        assert parks == {"p1": True, "p2": False}

        tree_h = [r[0] for r in con.execute("SELECT height FROM trees ORDER BY height NULLS LAST").fetchall()]
        assert len(tree_h) == 2
        assert tree_h[0] == pytest.approx(60 * 0.3048, abs=0.01)
        assert tree_h[1] is None
    finally:
        con.close()


# ---------------------------------------------------------------------------
# H21, H22, H23, H24: Assessment suite
# ---------------------------------------------------------------------------

def test_h21_h22_h23_h24_assessment_fixes(tmp_path):
    from verdance.assess.components import assess_detection
    from verdance.assess.report import assess_run
    from verdance.assess.sampling import SampleDesign, allocate, draw_sample, split_holdout
    from verdance.assess.sensitivity import flag_under, sensitivity
    from verdance.cli import _assessment_value_columns, _enrich_assessment_settings
    from verdance.merge import write_parquet_with_metadata
    from verdance.optional.tree_eval import match_points

    # H21: capped stratum redistributes surplus; Neyman uses per-stratum spread
    d_eq = SampleDesign(strata=["s"], size=200, allocation="equal", min_per_stratum=30)
    assert allocate({"A": 10, "B": 1000}, d_eq) == {"A": 10, "B": 190}

    n_frame = pd.DataFrame({
        "building_id": [f"b{i}" for i in range(400)],
        "stratum_col": ["S_mid"] * 200 + ["S_rare"] * 200,
        "meets_3_30_300": ([True] * 100 + [False] * 100) + ([True] * 2 + [False] * 198),
    })
    d_ney = SampleDesign(strata=["stratum_col"], size=100, allocation="neyman", min_per_stratum=10, seed=1)
    s_ney = draw_sample(n_frame, d_ney, "building_id")
    counts_ney = s_ney["stratum_col"].value_counts()
    assert counts_ney["S_mid"] > counts_ney["S_rare"] + 20

    # H22: single NaN crown spread / radius does not collapse recall to 0
    det = pd.DataFrame({"x": [0.0, 10.0], "y": [0.0, 0.0]})
    ref = pd.DataFrame({"x": [0.0, 10.0], "y": [0.0, 0.0], "ref_crown_spread": [6.0, np.nan]})
    sc = assess_detection(det, ref)
    assert sc["matched"] == 2 and sc["recall"] == pytest.approx(1.0)
    di, ri, _ = match_points(np.array([[0.0, 0.0], [10.0, 0.0]]), np.array([[0.0, 0.0], [10.0, 0.0]]), np.array([3.0, np.nan]))
    assert len(di) == 1

    # H23: _assessment_value_columns consults verdance_rule metadata over alphabetical sort
    pq_path = tmp_path / "T3_30_300_buildings.parquet"
    df_rule = pd.DataFrame({
        "building_id": ["b1"],
        "tree_count_50m": [4],
        "visible_trees_50m": [2],
        "visible_trees_ground_50m": [1],
        "canopy_cover": [35.0],
        "distance_euclidean": [100.0],
    })
    write_parquet_with_metadata(df_rule, pq_path, {
        "verdance_rule": {"t3_col": "tree_count_50m", "t30_col": "canopy_cover", "distance_col": "distance_euclidean"}
    })
    vcols = _assessment_value_columns(df_rule.columns, pq_path)
    assert vcols["meets_3"] == "tree_count_50m"

    # H24: enrich settings from sibling T300.parquet
    db = tmp_path / "db"
    db.mkdir()
    pd.DataFrame({"building_id": ["b1"], "distance_euclidean": [100.0], "distance_manhattan": [450.0]}).to_parquet(db / "T300.parquet")
    enriched = _enrich_assessment_settings(df_rule, db)
    assert "distance_manhattan" in enriched.columns

    # H24: flag_under respects unreachable & straddling bounds; sensitivity publishes weighted span
    sf = pd.DataFrame({
        "tree_count_50m": [5, 5, 5],
        "canopy_cover": [40.0, 40.0, 40.0],
        "canopy_cover_min": [35.0, 20.0, 35.0],
        "canopy_cover_max": [45.0, 50.0, 45.0],
        "distance_euclidean": [100.0, 100.0, np.nan],
        "t300_status": ["measured", "measured", "unreachable"],
        "building_weight": [10.0, 1.0, 1.0],
    })
    assert bool(flag_under(sf, "300", "distance_euclidean").iloc[2]) is False
    assert pd.isna(flag_under(sf, "30", "canopy_cover").iloc[1])
    sens = sensitivity(sf, weight_col="building_weight")
    assert sens["per_criterion"]["300"][0]["weighted_pass_rate"] is not None
    assert "weighted_points" in sens["span"]

    # H24: assess_run weights holdout sample back to holdout population (not tuning+holdout)
    h_frame = pd.DataFrame({
        "building_id": [f"t{i}" for i in range(100)] + [f"e{i}" for i in range(100)],
        "city": ["Tune"] * 100 + ["Hold"] * 100,
        "meets_3": [False] * 100 + [True] * 100,
    })
    design_h = SampleDesign(strata=["city"], size=40, holdout=["Hold"], city_column="city", min_per_stratum=10, seed=0)
    _, eval_df = split_holdout(h_frame, design_h)
    samp_h = draw_sample(eval_df, design_h, "building_id").assign(ref_trees=5.0)
    rep_h = assess_run(h_frame, samp_h, design=design_h, city_column="city")
    assert rep_h["criteria"]["meets_3"]["population"] == {"pass": 100, "fail": 0, "unknown": 0}
    assert rep_h["criteria"]["meets_3"]["corrected_pass_rate"]["value"] == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# H25, H26, H27, H28, H29: Data sources, Heights, Terrain, covering windows
# ---------------------------------------------------------------------------

def test_h25_canopy_gee_writes_transform_and_filters_bounds(tmp_path, monkeypatch):
    import xarray as xr
    from verdance.config.schema import ColumnMapping, DataPaths, OutputPaths, VerdanceConfig
    from verdance.optional import canopy_gee

    filtered_called = []

    class _Proj:
        def nominalScale(self):
            return SimpleNamespace(getInfo=lambda: 1.0)

    class _Img:
        def setDefaultProjection(self, p): return self
        def gte(self, v): return self
        def And(self, o): return self
        def lte(self, v): return self
        def toFloat(self): return self
        def rename(self, n): return self
        def projection(self): return _Proj()

    class _Col:
        def __init__(self, filtered=False):
            self.filtered = filtered

        def filterBounds(self, r):
            filtered_called.append(True)
            return _Col(filtered=True)

        def first(self):
            assert self.filtered, "projection must be read after filterBounds(region)"
            return _Img()

        def mosaic(self):
            return _Img()

    class _FakeEE:
        class Geometry:
            @staticmethod
            def Rectangle(b, **kw): return ("rect", b)

        @staticmethod
        def ImageCollection(x): return _Col()

    monkeypatch.setitem(sys.modules, "ee", _FakeEE)
    monkeypatch.setattr(canopy_gee, "ensure_gee", lambda p=None: None)
    monkeypatch.setattr(
        xr,
        "open_dataset",
        lambda *a, **kw: xr.Dataset(
            {"canopy": (("X", "Y"), np.array([[1.0]], dtype=np.float32))},
            coords={"X": [540_000.5], "Y": [258_000.0]},
        ),
    )
    cfg = VerdanceConfig(
        study_area_name="t", crs=CRS,
        data=DataPaths(census_boundaries="c.parquet", canopy_height_ee_path="ee/meta"),
        columns=ColumnMapping(geo_levels=["d"]),
        output=OutputPaths(base_dir=str(tmp_path)),
    )
    # Tiny 0.5m box -> 1x1 output pixel! Transform must NOT collapse to Affine.identity()
    geom = gpd.GeoDataFrame(geometry=[box(540_000.0, 258_000.0, 540_000.5, 258_000.5)], crs=CRS)
    da = canopy_gee.download_binary_canopy(geom, cfg, 3, 60, scale=1.0)
    assert filtered_called == [True]
    assert da.rio.transform() == Affine(1.0, 0.0, 540_000.0, 0.0, -1.0, 258_000.5)


def test_h26_open_buildings_chunking_and_overture_empty_half_dedup(monkeypatch):
    import pyarrow as pa
    from verdance import open_buildings, overture

    # 1. Open Buildings quarters on payload cap and deduplicates full_plus_code
    calls = []

    class _FakeEE:
        class Geometry:
            def __init__(self, g): self.g = g

        class Filter:
            @staticmethod
            def gte(k, v): return (k, v)

        class FeatureCollection:
            def __init__(self, asset): self.region = None
            def filterBounds(self, r):
                self.region = r
                return self
            def filter(self, f): return self
            def select(self, cols): return self

        class data:
            @staticmethod
            def computeFeatures(req):
                g = shapely.geometry.shape(req["expression"].region.g)
                calls.append(g.area)
                if g.area > 0.5:
                    raise RuntimeError("Payload size exceeds limit")
                # Return a shared building on the split seam so dedup is exercised
                return gpd.GeoDataFrame(
                    {"full_plus_code": ["SHARED", f"B_{round(g.centroid.x, 2)}_{round(g.centroid.y, 2)}"],
                     "confidence": [0.9, 0.9]},
                    geometry=[Point(0.5, 0.5), g.centroid],
                    crs="EPSG:4326",
                )

    monkeypatch.setitem(sys.modules, "ee", _FakeEE)
    monkeypatch.setattr(open_buildings, "ensure_gee", lambda p=None: None)
    ob = open_buildings.fetch_open_buildings(box(0, 0, 1, 1), 0.75, "EPSG:3857", None)
    assert len(calls) == 5  # 1 failed + 4 quadrants
    assert list(ob["building_id"]).count("SHARED") == 1

    # 2. Overture skips None STAC half and deduplicates id across split bboxes
    class _FakeReader:
        def __init__(self, tbl): self._t = tbl
        def read_all(self): return self._t

    t_shared = pa.table({
        "id": ["b1", "b2"],
        "geometry": [shapely.to_wkb(box(179.92, -17.98, 179.95, -17.95)),
                     shapely.to_wkb(box(-179.95, -17.98, -179.92, -17.95))],
    })
    seen_bboxes = []

    class _FakeCore:
        @staticmethod
        def record_batch_reader(otype, bbox):
            seen_bboxes.append(bbox)
            if len(seen_bboxes) == 1:
                return _FakeReader(t_shared)
            return None  # empty ocean half under overturemaps>=2.1.2

    monkeypatch.setitem(sys.modules, "overturemaps", SimpleNamespace(core=_FakeCore))
    am = MultiPolygon([box(179.9, -18.0, 179.99, -17.9), box(-179.99, -18.0, -179.9, -17.9)])
    ov = overture._read_overture("building", am)
    assert len(seen_bboxes) == 2
    assert len(ov) == 2

    # Both halves returning overlapping id -> deduplicated
    monkeypatch.setattr(_FakeCore, "record_batch_reader", staticmethod(lambda ot, bb: _FakeReader(t_shared)))
    ov2 = overture._read_overture("building", am)
    assert len(ov2) == 2 and sorted(ov2["id"]) == ["b1", "b2"]


def test_h27_h28_h29_heights_terrain_and_covering_windows(tmp_path):
    from verdance.config.schema import (
        ColumnMapping, DataPaths, HeightsConfig, HeightSourceSpec, OutputPaths, TerrainConfig, VerdanceConfig,
    )
    from verdance.heights.enrich import buildings_fingerprint
    from verdance.heights.gee import tiles_with_footprints
    from verdance.heights.match import zonal_heights
    from verdance.heights.native import NativeHeights
    from verdance.optional.chm_sources import resolve_overlap
    from verdance.optional.tree_segmentation import segment_raster
    from verdance.terrain import dem_layers

    # H27.1: float32 nodata -9999.9 excluded cleanly
    tif = _write_tif(
        tmp_path / "h.tif",
        np.array([[10.0, -9999.9], [10.0, -9999.9]], dtype=np.float32),
        x0=0, y1=2, nodata=-9999.9,
    )
    fps = gpd.GeoDataFrame({"building_id": ["b1"]}, geometry=[box(0, 0, 2, 2)], crs=CRS)
    zh = zonal_heights(fps, [tif], stat="mean")
    assert zh.loc[0, "height"] == pytest.approx(10.0)

    # H27.2: buildings_fingerprint includes excluded_buildings.parquet
    db = tmp_path / "out" / "database"
    db.mkdir(parents=True)
    fps.to_parquet(db / "buildings.parquet")
    cfg = VerdanceConfig(
        study_area_name="t", crs=CRS,
        data=DataPaths(census_boundaries="c.parquet"),
        columns=ColumnMapping(geo_levels=["d"]),
        output=OutputPaths(base_dir=str(tmp_path / "out")),
        context_buffer=0,
    )
    fp1 = buildings_fingerprint(cfg)
    fps.to_parquet(db / "excluded_buildings.parquet")
    fp2 = buildings_fingerprint(cfg)
    assert fp1 != fp2

    # H27.3: NativeHeights.cache_key includes min_height / max_height
    cfg_a = VerdanceConfig(
        study_area_name="t", crs=CRS, data=cfg.data, columns=cfg.columns, output=cfg.output,
        heights=HeightsConfig(min_height=2.0, max_height=300.0),
    )
    cfg_b = VerdanceConfig(
        study_area_name="t", crs=CRS, data=cfg.data, columns=cfg.columns, output=cfg.output,
        heights=HeightsConfig(min_height=5.0, max_height=300.0),
    )
    assert NativeHeights(HeightSourceSpec("native"), cfg_a).cache_key() != \
           NativeHeights(HeightSourceSpec("native"), cfg_b).cache_key()

    # H27.4: tiles_with_footprints ignores None and empty geometries
    fps_null = gpd.GeoDataFrame(
        {"building_id": ["b1", "b2", "b3"]},
        geometry=[box(10, 10, 20, 20), None, Polygon()],
        crs=CRS,
    )
    tiles = tiles_with_footprints(fps_null, res=10.0)
    assert tiles == [(0, 0)]

    # H28: terrain raises FileNotFoundError instead of silently falling back to flat ground
    dem_dir = tmp_path / "dems"
    dem_dir.mkdir()
    _write_tif(dem_dir / "far.tif", np.ones((4, 4), dtype=np.float32), x0=5000, y1=5004)
    cfg_t = VerdanceConfig(
        study_area_name="t", crs=CRS, data=cfg.data, columns=cfg.columns, output=cfg.output,
        terrain=TerrainConfig(source=str(dem_dir)),
    )
    with pytest.raises(FileNotFoundError, match="refusing to fall back silently"):
        dem_layers(cfg_t, (0, 0, 100, 100))

    # H29: covering pixel windows via floor/ceil do not clip fractional bounds (0.6..3.4 -> full 0..4)
    t1 = _write_tif(tmp_path / "ov1.tif", np.full((4, 4), 10.0, dtype=np.float32), x0=0, y1=4)
    t2 = _write_tif(tmp_path / "ov2.tif", np.full((4, 4), 10.0, dtype=np.float32), x0=0, y1=4)
    chunks = resolve_overlap([t1, t2], "latest", tmp_path / "comp", bounds=(0.6, 0.6, 3.4, 3.4))
    with rasterio.open(chunks[0]) as src:
        assert (src.width, src.height) == (4, 4)
    # segment_raster with fractional bounds covering a treetop in pixel (0, 0) must not clip it
    chm_peak = np.zeros((10, 10), dtype=np.float32)
    chm_peak[1, 1] = 15.0  # pixel x in [1,2], y in [8,9]
    peak_tif = _write_tif(tmp_path / "peak.tif", chm_peak, x0=0, y1=10)
    seg = segment_raster([peak_tif], bounds=(1.6, 8.1, 2.4, 8.4), n_workers=1)
    assert len(seg) == 1
