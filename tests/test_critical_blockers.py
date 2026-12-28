"""Regression tests for all 17 critical blockers (C1-C17) fixed before 0.5.0.

Each test exercises the real module path (Sedona, DuckDB, Click/Typer CLI,
rioxarray, Numba LOS, rHEALPix) on inputs that reproduced the defect before
the fix.
"""

import json
import math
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
from shapely.geometry import LineString, MultiPoint, Point, box
from typer.testing import CliRunner

CRS = "EPSG:27700"


def _reset_verdance_log_sinks() -> None:
    """Remove loguru sinks bound to Click's temporary stderr inside CliRunner."""
    from loguru import logger

    from verdance.utils import logging_config

    for sink_id in list(logging_config._SINK_IDS):
        try:
            logger.remove(sink_id)
        except ValueError:
            pass
    logging_config._SINK_IDS = []


def _write_tif(path: Path, arr: np.ndarray, *, x0: float = 0.0, y1: float = 10.0, res: float = 1.0,
               crs: str = CRS, nodata=None) -> Path:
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
# C1, C2, C3: Merge route_status, canopy rollup & Spectral parent col, unmeasured districts
# ---------------------------------------------------------------------------

def test_c1_c2_c3_merge_end_to_end_preserves_route_status_canopy_bounds_and_unmeasured_districts(sedona, tmp_path):
    """End-to-end Merge through merge_output_csv + process_data:
    - C1: building_off_network stays `incomplete` / NA (not `unreachable` / False) and ROUTE_COLUMNS are published.
    - C2: all 6 canopy area/bound columns reach T3_30_300_spectral.parquet, and 3-level Spectral parent col is not averaged.
    - C3: an entirely unmeasured district with buildings stays in T3_30_300_spectral.parquet and marks merge_outcome partial.
    """
    from verdance.config.loader import load_config
    from verdance.merge import merge_output_csv, process_data
    from verdance.utils.manifest import INCOMPLETE, write_run_manifest
    from verdance.utils.run_status import ROUTE_COLUMNS

    db = tmp_path / "database"
    db.mkdir()
    gpd.GeoDataFrame(
        {"region": ["R1", "R1"], "district": ["D1", "D2"], "ward": ["W1", "W2"]},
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
        "region": ["R1", "R1", "R1"],
        "district": ["D1", "D1", "D2"],
        "ward": ["W1", "W1", "W2"],
    }).to_parquet(db / "census_buildings_overlay.parquet")

    # T3: D1 succeeded
    (tmp_path / "T3").mkdir()
    pd.DataFrame({"building_id": ["b1", "b2"], "tree_count_50m": [4, 4]}).to_csv(
        tmp_path / "T3" / "T3_D1_50m.csv", index=False
    )
    write_run_manifest(tmp_path / "T3", "T3", ["D1"], ["D1"], [],
                       extra={"geo_level": "district", "buffer": 50, "query_method": "sql"})

    # T300: D1 succeeded; b1 routed at 100 m, b2 building_off_network (null distance)
    (tmp_path / "T300").mkdir()
    pd.DataFrame({
        "building_id": ["b1", "b2"],
        "distance_euclidean": [80.0, 80.0],
        "distance_manhattan": [100.0, float("nan")],
        "route_status": ["routed", "building_off_network"],
        "building_snap_distance": [10.0, 150.0],
        "park_access_snap_distance": [5.0, float("nan")],
        "park_access_evidence": ["mapped_entrance", None],
    }).to_csv(tmp_path / "T300" / "T300_D1.csv", index=False)
    write_run_manifest(tmp_path / "T300", "T300", ["D1"], ["D1"], [], extra={"geo_level": "district"})

    # T30: D1 succeeded with full area + bound columns
    (tmp_path / "T30").mkdir()
    pd.DataFrame({
        "district": ["D1"], "ward": ["W1"],
        "canopy_cover": [40.0], "canopy_area_m2": [4000.0], "canopy_modelled_m2": [0.0],
        "observed_area_m2": [10000.0], "eligible_area_m2": [10000.0],
        "canopy_cover_min": [40.0], "canopy_cover_max": [40.0],
    }).to_csv(tmp_path / "T30" / "T30_D1.csv", index=False)
    write_run_manifest(tmp_path / "T30", "T30", ["D1"], ["D1"], [], extra={"geo_level": "district"})

    # Tree_count: D1 succeeded
    (tmp_path / "Tree_count").mkdir()
    pd.DataFrame({"district": ["D1"], "ward": ["W1"], "tree_count": [12]}).to_csv(
        tmp_path / "Tree_count" / "Tree_count_D1.csv", index=False
    )
    write_run_manifest(tmp_path / "Tree_count", "Tree_count", ["D1"], ["D1"], [], extra={"geo_level": "district"})

    # Spectral: ran at coarser `region` level, carrying `region` via with_parent_code
    (tmp_path / "Spectral").mkdir()
    pd.DataFrame({"region": ["R1"], "ward": ["W1"], "NDVI": [0.45], "clear_observations": [5]}).to_csv(
        tmp_path / "Spectral" / "Spectral_R1.csv", index=False
    )
    write_run_manifest(tmp_path / "Spectral", "Spectral", ["R1"], ["R1"], [], extra={"geo_level": "region"})

    sedona.read.format("geoparquet").load(str(db / "census_boundaries.parquet")).createOrReplaceTempView("boundaries")
    sedona.read.format("geoparquet").load(str(db / "buildings.parquet")).createOrReplaceTempView("buildings")
    sedona.read.parquet(str(db / "census_buildings_overlay.parquet")).createOrReplaceTempView("boundaries_buildings_overlay")

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"""
study_area_name: "Test"
crs: "{CRS}"
data:
  census_boundaries: "{db / 'census_boundaries.parquet'}"
  buildings: "{db / 'buildings.parquet'}"
columns:
  geo_levels: ["region", "district", "ward"]
  building_id: "building_id"
output:
  base_dir: "{tmp_path}"
""")
    cfg = load_config(cfg_path)
    merge_output_csv(sedona, cfg, t3_buffer_lst=[50])
    process_data(sedona, cfg, geo_level="district", sub_geo_level="ward", t3_buffer_lst=[50], rule_distance="network")

    bld_out = pd.read_parquet(db / "T3_30_300_buildings.parquet").set_index("building_id")
    unit_out = pd.read_parquet(db / "T3_30_300_spectral.parquet").set_index("district")
    outcome = json.loads((db / "merge_outcome.json").read_text())

    # C1 assertions
    for col in ROUTE_COLUMNS:
        assert col in bld_out.columns, f"{col} dropped from T3_30_300_buildings.parquet"
    assert bld_out.loc["b2", "t300_status"] == INCOMPLETE
    assert pd.isna(bld_out.loc["b2", "meets_300"])
    assert bld_out.loc["b1", "park_access_evidence"] == "mapped_entrance"

    # C2 assertions
    for col in ("canopy_area_m2", "canopy_modelled_m2", "observed_area_m2", "eligible_area_m2",
                "canopy_cover_min", "canopy_cover_max"):
        assert col in unit_out.columns, f"{col} dropped from T3_30_300_spectral.parquet"
    assert unit_out.loc["D1", "observed_area_m2"] == 10000.0
    assert "region" not in unit_out.columns, "coarser Spectral parent column must not be averaged as an index"
    assert unit_out.loc["D1", "NDVI"] == pytest.approx(0.45)

    # C3 assertions
    assert sorted(unit_out.index) == ["D1", "D2"]
    assert unit_out.loc["D2", "eligible_buildings"] == 1
    assert unit_out.loc["D2", "unknown_meets_3"] == 1
    assert outcome["outcome"] == "partial"
    assert outcome["eligible_buildings"] == 3
    assert outcome["unknown"]["meets_300"] == 2  # b2 (off network) + b3 (unmeasured D2)


def test_c2_merge_t30_and_spectral_keeps_spectral_when_t30_failed_on_district(spark):
    from verdance.merge import merge_t30_and_spectral

    spark.createDataFrame(pd.DataFrame({"district": ["D1", "D2"], "ward": ["W1", "W2"]})).createOrReplaceTempView("boundaries")
    spark.createDataFrame(pd.DataFrame({
        "district": ["D1"], "canopy_cover": [40.0],
        "canopy_area_m2": [400.0], "observed_area_m2": [1000.0], "eligible_area_m2": [1000.0],
        "canopy_cover_min": [40.0], "canopy_cover_max": [40.0],
    })).createOrReplaceTempView("t30_agg")
    spark.createDataFrame(pd.DataFrame({
        "district": ["D1", "D2"], "ward": ["W1", "W2"], "NDVI": [0.4, 0.6], "clear_observations": [5, 7],
    })).createOrReplaceTempView("spectral")

    out = merge_t30_and_spectral(spark, "district", "ward", has_spectral=True).toPandas().set_index("district")
    assert sorted(out.index) == ["D1", "D2"]
    assert out.loc["D2", "NDVI"] == pytest.approx(0.6)
    assert pd.isna(out.loc["D2", "canopy_cover"])
    assert out.loc["D1", "canopy_cover_max"] == 40.0


# ---------------------------------------------------------------------------
# C4: viz with_parent_code multi-level, alphabetical Spectral, and DGGS
# ---------------------------------------------------------------------------

def test_c4_viz_handles_with_parent_code_multilevel_dggs_and_observed_area_canopy(tmp_path):
    from verdance.config.loader import load_config
    from verdance.utils.data_processing import with_parent_code
    from verdance.viz.catalog import build_catalog
    from verdance.viz.store import ensure_store

    db = tmp_path / "database"
    db.mkdir()
    gpd.GeoDataFrame(
        {"district": ["D1", "D1"], "ward": ["W01", "W02"]},
        geometry=[box(0, 0, 100, 100), box(100, 0, 200, 100)],
        crs=CRS,
    ).to_parquet(db / "census_boundaries.parquet")
    gpd.GeoDataFrame(
        {"building_id": ["b1", "b2"]},
        geometry=[box(10, 10, 20, 20), box(110, 10, 120, 20)],
        crs=CRS,
    ).to_parquet(db / "buildings.parquet")
    pd.DataFrame({"building_id": ["b1", "b2"], "district": ["D1", "D1"], "ward": ["W01", "W02"]}).to_parquet(
        db / "census_buildings_overlay.parquet"
    )

    # T30 with parent column + string sub-codes + partial survey observed_area_m2
    (tmp_path / "T30").mkdir()
    df_t30 = with_parent_code(
        pd.DataFrame({
            "ward": ["W01", "W02"],
            "canopy_cover": [50.0, 10.0],
            "observed_area_m2": [100.0, 10000.0],
            "total_pixels": [10000.0, 10000.0],
        }),
        "district", "D1", "ward",
    )
    df_t30.to_csv(tmp_path / "T30" / "T30_D1.csv", index=False)

    # Spectral with alphabetical GEE keys before geo codes
    (tmp_path / "Spectral").mkdir()
    pd.DataFrame({
        "NDBI": [-0.1, 0.2], "NDVI": [0.5, 0.2], "district": ["D1", "D1"], "ward": ["W01", "W02"],
    }).to_csv(tmp_path / "Spectral" / "Spectral_D1.csv", index=False)

    # DGGS T30 with parent column
    gpd.GeoDataFrame(
        {"h3_9": ["89194e699abffff"], "district": ["D1"], "ward": ["W01"]},
        geometry=[box(0, 0, 100, 100)],
        crs=CRS,
    ).to_parquet(db / "h3_boundaries_res9.parquet")
    (tmp_path / "T30_h3_9").mkdir()
    with_parent_code(
        pd.DataFrame({"h3_9": ["89194e699abffff"], "canopy_cover": [33.0], "total_pixels": [100.0]}),
        "district", "D1", "h3_9",
    ).to_csv(tmp_path / "T30_h3_9" / "T30_D1.csv", index=False)

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"""
study_area_name: "Test"
crs: "{CRS}"
data:
  census_boundaries: "{db / 'census_boundaries.parquet'}"
columns:
  geo_levels: ["district", "ward"]
output:
  base_dir: "{tmp_path}"
""")
    cfg = load_config(cfg_path)
    cat = build_catalog(cfg)
    by_name = {u.name: u for u in cat.unit_layers}
    assert by_name["district"].sources == []
    ward_metrics = {m for s in by_name["ward"].sources for m in s.columns.values()}
    assert {"canopy_cover", "NDVI", "NDBI"} <= ward_metrics
    assert "ward" not in ward_metrics and "district" not in ward_metrics
    h3_metrics = {m for s in by_name["h3_9"].sources for m in s.columns.values()}
    assert "canopy_cover" in h3_metrics and "h3_9" not in h3_metrics and "district" not in h3_metrics

    from verdance.viz.store import connect, read_meta

    store_path = ensure_store(cat, rebuild=True)
    assert store_path.exists()
    con = connect(store_path, read_only=True)
    try:
        meta = read_meta(con)
    finally:
        con.close()
    # Study canopy must weight by observed_area_m2 (100*50 + 10000*10)/10100 = 10.396%, not 30.0%
    assert meta["summary"]["canopy_cover"]["value"] == pytest.approx(10.396, abs=0.05)


# ---------------------------------------------------------------------------
# C5 & C9: CLI Spectral parquet read & sample/assess logging
# ---------------------------------------------------------------------------

def test_c5_cli_spectral_reads_existing_census_parquet_without_geometry(tmp_path, monkeypatch):
    from verdance import cli
    from verdance.optional import spectral as sp_mod

    db = tmp_path / "database"
    db.mkdir()
    gpd.GeoDataFrame(
        {"LSOA": ["A", "B"]}, geometry=[box(0, 0, 10, 10), box(10, 0, 20, 10)], crs=CRS
    ).to_parquet(db / "census_boundaries.parquet")

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"""
study_area_name: "Test"
crs: "{CRS}"
gee_boundaries_asset: "projects/test/assets/bounds"
spectral: {{source: earth_engine}}
data:
  census_boundaries: "{db / 'census_boundaries.parquet'}"
columns:
  geo_levels: ["LSOA"]
output:
  base_dir: "{tmp_path}"
""")

    seen_codes = []
    monkeypatch.setattr(sp_mod, "setup_gee", lambda project=None: None)
    monkeypatch.setattr(
        sp_mod, "process_geo_code",
        lambda code, *a, **kw: (seen_codes.append(code), pd.DataFrame({"LSOA": [code], "NDVI": [0.4]}))[1],
    )

    try:
        res = CliRunner().invoke(cli.app, ["run", "-c", str(cfg_path), "-p", "Spectral", "--no-spectral_raster"])
    finally:
        _reset_verdance_log_sinks()
    assert res.exit_code == 0, res.output
    assert seen_codes == ["A", "B"]


def test_c9_cli_sample_and_assess_do_not_create_stray_log_file_in_cwd(tmp_path, monkeypatch):
    from verdance import cli

    out_dir = tmp_path / "study_out"
    db = out_dir / "database"
    db.mkdir(parents=True)
    pd.DataFrame({
        "building_id": [f"b{i}" for i in range(40)],
        "district": ["D1"] * 20 + ["D2"] * 20,
        "tree_count_50m": [4] * 40,
        "canopy_cover": [35.0] * 40,
        "distance_euclidean": [100.0] * 40,
        "meets_3": [True] * 40,
        "meets_30": [True] * 40,
        "meets_300": [True] * 40,
        "meets_3_30_300": [True] * 40,
    }).to_parquet(db / "T3_30_300_buildings.parquet")

    census_path = db / "census_boundaries.parquet"
    gpd.GeoDataFrame(
        {"district": ["D1", "D2"]}, geometry=[box(0, 0, 10, 10), box(10, 0, 20, 10)], crs=CRS
    ).to_parquet(census_path)
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"""
study_area_name: "Test"
crs: "{CRS}"
data:
  census_boundaries: "{census_path}"
columns:
  geo_levels: ["district"]
output:
  base_dir: "{out_dir}"
""")

    cwd = tmp_path / "clean_cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    runner = CliRunner()

    try:
        r1 = runner.invoke(cli.app, ["sample", "-c", str(cfg_path), "--size", "10", "--strata", "district", "--min_per_stratum", "2"])
        r2 = runner.invoke(cli.app, ["assess", "-c", str(cfg_path), "--log_level", "DEBUG"])
    finally:
        _reset_verdance_log_sinks()
    assert r1.exit_code == 0, r1.output
    assert r2.exit_code == 0, r2.output

    assert list(cwd.iterdir()) == [], f"Stray files created in CWD: {list(cwd.iterdir())}"
    assert (out_dir / "logs" / "sample.log").exists()
    assert (out_dir / "logs" / "assess.log").exists()


# ---------------------------------------------------------------------------
# C6: t30_buildings honours canopy_product (mask / fraction) and canopy_nodata
# ---------------------------------------------------------------------------

def test_c6_t30_buildings_honours_mask_fraction_and_nodata(sedona, tmp_path):
    from verdance.optional.chm_sources import resolve_overlap
    from verdance.t30_buildings import get_canopy_cover_buildings_raster
    from verdance.utils.data_processing import view_suffix

    sfx = view_suffix("G1")
    buf_gdf = gpd.GeoDataFrame({"building_id": ["b1"]}, geometry=[box(0, 0, 2, 2)], crs=CRS)
    sedona.createDataFrame(buf_gdf).createOrReplaceTempView(f"buildings_buffers_{sfx}")

    # 1. Binary mask (0/1) — previously thresholded by [3, 60] -> 0%
    mask_tif = _write_tif(tmp_path / "mask.tif", np.array([[1, 1], [0, 1]], dtype=np.uint8), x0=0, y1=2)
    res_mask = get_canopy_cover_buildings_raster(sedona, [mask_tif], "G1", 27700, product="mask")
    assert res_mask.loc[0, "canopy_cover"] == pytest.approx(75.0, abs=0.01)

    # 2. Fractional tile (0..100%) — previously thresholded by [3, 60] -> 25%
    frac_tif = _write_tif(tmp_path / "frac.tif", np.array([[0, 50], [80, 100]], dtype=np.uint8), x0=0, y1=2)
    res_frac = get_canopy_cover_buildings_raster(sedona, [frac_tif], "G1", 27700, product="fraction", fraction_max=100.0)
    assert res_frac.loc[0, "canopy_cover"] == pytest.approx(57.5, abs=0.01)

    # 3. Undeclared nodata=255 in uint8 height tile
    nd_tif = _write_tif(tmp_path / "nd.tif", np.array([[10, 255], [10, 0]], dtype=np.uint8), x0=0, y1=2)
    res_nd = get_canopy_cover_buildings_raster(sedona, [nd_tif], "G1", 27700, product="height", nodata=255)
    assert res_nd.loc[0, "total_pixels"] == pytest.approx(3.0)
    assert res_nd.loc[0, "tree_pixels"] == pytest.approx(2.0)
    assert res_nd.loc[0, "canopy_cover"] == pytest.approx(66.667, abs=0.01)

    # 4. Overlapping uint8 tiles with declared nodata=255 through resolve_overlap
    # (pixel [0,1] is 255 in both tiles -> NaN in the float32 composite chunk, must stay excluded)
    t1 = _write_tif(tmp_path / "a_early.tif", np.array([[10, 255], [10, 10]], dtype=np.uint8), x0=0, y1=2)
    t2 = _write_tif(tmp_path / "b_late.tif", np.array([[255, 255], [255, 255]], dtype=np.uint8), x0=0, y1=2)
    chunks = resolve_overlap([t1, t2], "latest", tmp_path / "comp", bounds=(0, 0, 2, 2), nodata=255)
    res_ov = get_canopy_cover_buildings_raster(sedona, chunks, "G1", 27700, product="height", nodata=255)
    assert res_ov.loc[0, "total_pixels"] == pytest.approx(3.0)
    assert res_ov.loc[0, "tree_pixels"] == pytest.approx(3.0)
    assert res_ov.loc[0, "canopy_cover"] == pytest.approx(100.0, abs=0.01)

    # 5. File-declared finite nodata (-9999.0) must not pollute tree_pixels with NaN
    fnd_tif = _write_tif(tmp_path / "fnd.tif", np.array([[10.0, -9999.0], [10.0, 0.0]], dtype=np.float32), x0=0, y1=2, nodata=-9999.0)
    res_fnd = get_canopy_cover_buildings_raster(sedona, [fnd_tif], "G1", 27700, product="height")
    assert res_fnd.loc[0, "total_pixels"] == pytest.approx(3.0)
    assert res_fnd.loc[0, "tree_pixels"] == pytest.approx(2.0)
    assert res_fnd.loc[0, "canopy_cover"] == pytest.approx(66.667, abs=0.01)

    # 6. Contradicting product values are refused
    with pytest.raises(ValueError, match="canopy_product is 'mask'"):
        get_canopy_cover_buildings_raster(sedona, [frac_tif], "G1", 27700, product="mask")


# ---------------------------------------------------------------------------
# C7: t30.py canopy_fraction_tiles preserves NaN in inter-tile gaps & overlaps
# ---------------------------------------------------------------------------

def test_c7_t30_canopy_fraction_tiles_preserves_nan_gaps_and_overlapping_valid_pixels(tmp_path):
    from verdance.t30 import canopy_fraction_tiles

    # Diagonal tiles -> 8 gap pixels inside 4x4 bbox must stay NaN (not 0.0)
    t1 = _write_tif(tmp_path / "g1.tif", np.array([[10, 255], [10, 10]], dtype=np.uint8), x0=0, y1=10)
    t2 = _write_tif(tmp_path / "g2.tif", np.array([[10, 10], [255, 10]], dtype=np.uint8), x0=2, y1=8)
    merged_gap = canopy_fraction_tiles([t1, t2], 3, 60, nodata=255)
    assert int(merged_gap.notnull().sum()) == 6

    # Overlapping tiles: tile 2 has nodata=255 over tile 1's valid 10s
    o1 = _write_tif(tmp_path / "o1.tif", np.array([[10, 10], [10, 10]], dtype=np.uint8), x0=0, y1=10)
    o2 = _write_tif(tmp_path / "o2.tif", np.array([[255, 255], [255, 255]], dtype=np.uint8), x0=0, y1=10)
    for overlap in ("latest", "max"):
        merged_ov = canopy_fraction_tiles([o1, o2], 3, 60, overlap=overlap, nodata=255)
        assert int(merged_ov.notnull().sum()) == 4
        assert float(merged_ov.mean()) == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# C8: with_coverage_bounds & _canopy_area_rollup when observed_area > eligible_area
# ---------------------------------------------------------------------------

def test_c8_coverage_bounds_never_false_pass_or_invert_when_observed_exceeds_eligible(spark):
    from verdance.merge import aggregate_t30, evaluate_rule
    from verdance.utils.canopy import with_coverage_bounds

    df = pd.DataFrame({
        "building_id": ["b1", "b2"],
        "tree_count_50m": [5, 5],
        "distance_manhattan": [100.0, 100.0],
        "canopy_area_m2": [213.3, 340.0],
        "observed_area_m2": [790.0, 340.0],
        "eligible_area_m2": [698.0, 312.0],
        "canopy_cover": [27.0, 100.0],
    })
    bounded = with_coverage_bounds(df)
    ev = evaluate_rule(
        bounded, "tree_count_50m", "canopy_cover", "distance_manhattan",
        canopy_bounds=("canopy_cover_min", "canopy_cover_max"),
    )
    assert bounded.loc[0, "canopy_cover_min"] == pytest.approx(27.0, abs=0.01)
    assert bounded.loc[0, "canopy_cover_max"] == pytest.approx(27.0, abs=0.01)
    assert bool(ev.loc[0, "meets_30"]) is False
    assert bounded.loc[1, "canopy_cover_min"] == 100.0
    assert bounded.loc[1, "canopy_cover_max"] == 100.0

    # Rollup across one over-observed ward + one half-observed ward: extra pixels in W1
    # must not cancel W2's genuine 50 m² of unobserved ground.
    spark.createDataFrame(pd.DataFrame({
        "district": ["D1", "D1"], "ward": ["W1", "W2"],
        "canopy_cover": [27.27, 30.0], "canopy_area_m2": [30.0, 15.0],
        "canopy_modelled_m2": [0.0, 0.0],
        "observed_area_m2": [110.0, 50.0], "eligible_area_m2": [100.0, 100.0],
    })).createOrReplaceTempView("t30")
    agg = aggregate_t30(spark, "district", "ward").toPandas().iloc[0]
    assert agg["canopy_cover_min"] == pytest.approx(100 * 45 / 210, abs=0.01)
    assert agg["canopy_cover_max"] == pytest.approx(100 * (45 + 50) / 210, abs=0.01)
    assert agg["canopy_cover_min"] <= agg["canopy_cover_max"] <= 100.0


# ---------------------------------------------------------------------------
# C10: assess_criterion excludes unobserved (NaN) rows from examined
# ---------------------------------------------------------------------------

def test_c10_assess_criterion_excludes_unobserved_rows_from_examined():
    from verdance.assess.components import CRITERIA, assess_criterion, class_population
    from verdance.assess.report import EvidenceRule, evidence_verdict

    frame = pd.DataFrame({
        "building_id": [f"b{i}" for i in range(100)],
        "meets_3": [True] * 50 + [False] * 50,
    })
    sample = frame.copy()
    sample["ref_trees"] = [5.0] * 3 + [np.nan] * 47 + [0.0] * 3 + [np.nan] * 47
    result = assess_criterion(sample, CRITERIA["meets_3"], predicted_value_col=None,
                              population=class_population(frame["meets_3"]))
    verdict = evidence_verdict(result, EvidenceRule(min_examined=30))

    assert result["examined"] == 6
    assert result["unobserved"] == 94
    assert verdict["sufficient"] is False


# ---------------------------------------------------------------------------
# C11: --rebuild_cache clears stale DGGS, context_buildings, and removed layers
# ---------------------------------------------------------------------------

def test_c11_rebuild_cache_removes_stale_dggs_context_and_removed_layers(tmp_path):
    from verdance.config.loader import load_config
    from verdance.pipeline import check_input_cache, ensure_context_buildings

    db = tmp_path / "database"
    db.mkdir()
    census_path = tmp_path / "census.parquet"
    gpd.GeoDataFrame({"d": ["D1"]}, geometry=[box(0, 0, 100, 100)], crs=CRS).to_parquet(census_path)

    # Plant stale DGGS, context, and buildings files
    stale_files = [
        db / "h3_boundaries_res9.parquet",
        db / "h3_buildings_overlay_res9.parquet",
        db / "context_buildings.parquet",
        db / "buildings.parquet",
        db / "census_buildings_overlay.parquet",
        db / "excluded_buildings.parquet",
    ]
    for f in stale_files:
        f.write_bytes(b"stale")

    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"""
study_area_name: "Test"
crs: "{CRS}"
data:
  census_boundaries: "{census_path}"
columns:
  geo_levels: ["d"]
output:
  base_dir: "{tmp_path}"
""")
    cfg = load_config(cfg_path)
    check_input_cache(cfg, db, rebuild=True)

    for f in stale_files:
        assert not f.exists(), f"stale {f.name} survived --rebuild_cache"

    # Context buildings metadata invalidates on CRS or osm.building_types change
    import pyarrow.parquet as pq
    ctx_path = db / "context_buildings.parquet"
    gpd.GeoDataFrame({"building_id": ["c1"]}, geometry=[box(0, 0, 5, 5)], crs=CRS).to_parquet(ctx_path)
    tbl = pq.read_table(ctx_path)
    old_meta = {
        **(tbl.schema.metadata or {}),
        b"verdance_context": json.dumps({"buffer": 200.0, "source": "osm", "crs": CRS, "osm_building_types": None}).encode(),
    }
    pq.write_table(tbl.replace_schema_metadata(old_meta), ctx_path)
    # Build minimal buildings.parquet so ensure_context_buildings can run
    gpd.GeoDataFrame({"building_id": ["b1"]}, geometry=[box(10, 10, 20, 20)], crs=CRS).to_parquet(db / "buildings.parquet")

    cfg_all_path = tmp_path / "cfg_all.yaml"
    cfg_all_path.write_text(f"""
study_area_name: "Test"
crs: "{CRS}"
context_buffer: 200.0
data:
  census_boundaries: "{census_path}"
  buildings: "osm"
osm:
  building_types: ["all"]
columns:
  geo_levels: ["d"]
output:
  base_dir: "{tmp_path}"
""")
    cfg_all = load_config(cfg_all_path)
    called = []
    import verdance.osm as osm_mod
    orig_fetch = osm_mod.fetch_osm_buildings
    try:
        osm_mod.fetch_osm_buildings = lambda ring, types, crs: (
            called.append(types),
            gpd.GeoDataFrame({"building_id": ["c2"]}, geometry=[box(110, 10, 120, 20)], crs=crs),
        )[1]
        ensure_context_buildings(cfg_all)
    finally:
        osm_mod.fetch_osm_buildings = orig_fetch
    assert called == [["all"]], "ensure_context_buildings reused stale residential-only context ring"


# ---------------------------------------------------------------------------
# C12: manifest retries keep regions_needing_rerun, guard failed retries, prevent rdd bleed
# ---------------------------------------------------------------------------

def test_c12_manifest_retries_preserve_stale_list_and_prevent_rdd_bleed(tmp_path):
    from verdance.merge import zero_fill_licences
    from verdance.utils.manifest import write_run_manifest

    t3_dir = tmp_path / "T3"
    # Run 0: A, B, C under sql, tree_height=3
    write_run_manifest(
        t3_dir, "T3", ["A", "B", "C"], ["A", "B", "C"], [],
        extra={"geo_level": "d", "buffer": 50, "query_method": "sql", "params": {"tree_height": 3}},
    )
    for code in ("A", "B", "C"):
        (t3_dir / f"T3_{code}_50m.csv").write_text("building_id,tree_count_50m\nb1,1\n")

    # Failed retry at tree_height=5 must NOT overwrite params or query_method
    write_run_manifest(
        t3_dir, "T3", ["A"], [], ["A"], merge_existing=True,
        extra={"geo_level": "d", "buffer": 50, "query_method": "rdd", "params": {"tree_height": 5}},
    )
    m_fail = json.loads((t3_dir / "_manifest_50m.json").read_text())
    assert m_fail["params"]["tree_height"] == 3
    assert m_fail["query_method"] == "sql"

    # Retry 1: A succeeds at tree_height=5 with rdd -> B, C stale; query_method becomes mixed
    write_run_manifest(
        t3_dir, "T3", ["A"], ["A"], [], merge_existing=True,
        extra={"geo_level": "d", "buffer": 50, "query_method": "rdd", "params": {"tree_height": 5}},
    )
    m1 = json.loads((t3_dir / "_manifest_50m.json").read_text())
    assert m1["regions_needing_rerun"] == ["B", "C"]
    assert m1["query_method"] == "mixed"
    assert zero_fill_licences(tmp_path, [50], {"d"}) == {}

    # Retry 2: B succeeds at tree_height=5 -> C MUST remain in regions_needing_rerun
    write_run_manifest(
        t3_dir, "T3", ["B"], ["B"], [], merge_existing=True,
        extra={"geo_level": "d", "buffer": 50, "query_method": "rdd", "params": {"tree_height": 5}},
    )
    m2 = json.loads((t3_dir / "_manifest_50m.json").read_text())
    assert m2["regions_needing_rerun"] == ["C"]
    assert m2["superseded_params"]["tree_height"] == 3
    assert m2["query_method"] == "mixed"

    # Retry 3: C succeeds at tree_height=5 -> stale list clears cleanly
    write_run_manifest(
        t3_dir, "T3", ["C"], ["C"], [], merge_existing=True,
        extra={"geo_level": "d", "buffer": 50, "query_method": "rdd", "params": {"tree_height": 5}},
    )
    m3 = json.loads((t3_dir / "_manifest_50m.json").read_text())
    assert "regions_needing_rerun" not in m3
    assert "superseded_params" not in m3

    # Spectral retry merges observed_dates instead of erasing earlier regions
    sp_dir = tmp_path / "Spectral"
    write_run_manifest(sp_dir, "Spectral", ["A", "B"], ["A"], ["B"],
                       extra={"geo_level": "d", "observed_dates": {"A": {"scenes": 4}}})
    write_run_manifest(sp_dir, "Spectral", ["B"], ["B"], [], merge_existing=True,
                       extra={"geo_level": "d", "observed_dates": {"B": {"scenes": 6}}})
    ms = json.loads((sp_dir / "_manifest.json").read_text())
    assert ms["observed_dates"] == {"A": {"scenes": 4}, "B": {"scenes": 6}}


# ---------------------------------------------------------------------------
# C13: rHEALPix covers cities crossing or near ±41.81° latitude
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bbox, res", [
    ((-87.7, 41.80, -87.6, 41.90), 7),   # Chicago
    ((12.45, 41.80, 12.55, 41.92), 7),   # Rome
    ((-74.05, 40.68, -73.90, 40.82), 4), # NYC
    ((172.5, -41.90, 172.7, -41.70), 6), # South ±41.81° seam
])
def test_c13_rhealpix_covers_seam_cities_completely(bbox, res):
    from verdance.dggs import get_system

    geom = box(*bbox)
    cells = list(get_system("rhealpix").cells_covering(geom, res))
    assert len(cells) > 0
    union = shapely.union_all([p for _, p in cells])
    uncovered = 1.0 - geom.intersection(union).area / geom.area
    assert uncovered < 1e-6


# ---------------------------------------------------------------------------
# C14: Spectral scales reflectance, survives empty collections, exports float GeoTIFF
# ---------------------------------------------------------------------------

def test_c14_spectral_scales_reflectance_handles_empty_collection_and_casts_export(monkeypatch):
    from verdance.optional import spectral, spectral_download

    class _Num:
        def __init__(self, v):
            self.v = v

        def gt(self, other):
            return self.v > other

    class _Img:
        def __init__(self, bands):
            self.bands = {k: np.ma.masked_array(v, dtype=float) for k, v in bands.items()}
            self.cast_to_float = False

        def select(self, names):
            names = [names] if isinstance(names, str) else list(names)
            return _Img({k: self.bands[k] for k in names})

        def bandNames(self):
            return SimpleNamespace(getInfo=lambda: list(self.bands))

        def rename(self, names):
            names = [names] if isinstance(names, str) else list(names)
            vals = list(self.bands.values())
            if len(vals) != len(names):
                raise RuntimeError(f"Image.rename: {len(names)} != {len(vals)}")
            return _Img(dict(zip(names, vals)))

        def addBands(self, other):
            return _Img({**self.bands, **other.bands})

        def unmask(self, val=0):
            return _Img({k: np.ma.masked_array(v.filled(val), mask=False) for k, v in self.bands.items()})

        def toFloat(self):
            self.cast_to_float = True
            return self

        def toInt32(self):
            return self

        def updateMask(self, m):
            return _Img({k: np.ma.masked_all_like(v) for k, v in self.bands.items()})

        def geometry(self):
            return "geom"

    class _Col:
        def __init__(self, imgs):
            self.imgs = list(imgs)
            self.scaled = False

        def filter(self, _f):
            return _Col(self.imgs)

        def filterBounds(self, _g):
            return _Col(self.imgs)

        def first(self):
            return self.imgs[0]

        def size(self):
            return _Num(len(self.imgs))

        def map(self, fn):
            return _Col([fn(i) for i in self.imgs])

        def scaleAndOffset(self):
            out = []
            for img in self.imgs:
                out.append(_Img({k: v / 10000.0 for k, v in img.bands.items() if k in ("B8", "B4", "B2")}))
            c = _Col(out)
            c.scaled = True
            return c

        def spectralIndices(self, indexes):
            out = []
            for img in self.imgs:
                n, r, b = img.bands["B8"], img.bands["B4"], img.bands["B2"]
                evi = 2.5 * (n - r) / (n + 6.0 * r - 7.5 * b + 1.0)
                out.append(_Img({**img.bands, "EVI": evi}))
            return _Col(out)

        def select(self, names):
            return _Col([i.select(names) for i in self.imgs])

        def max(self):
            if not self.imgs:
                return _Img({})
            return _Img({k: np.ma.max([i.bands[k] for i in self.imgs], axis=0) for k in self.imgs[0].bands})

        def count(self):
            if not self.imgs:
                return _Img({})
            return _Img({k: np.ma.masked_array([len(self.imgs)], mask=False) for k in self.imgs[0].bands})

    class _FakeEE:
        class Filter:
            @staticmethod
            def date(a, b):
                return ("date", a, b)

            @staticmethod
            def lt(a, b):
                return ("lt", a, b)

        class Algorithms:
            @staticmethod
            def If(cond, true_val, false_val):
                return true_val if cond else false_val

        class Image:
            def __new__(cls, x):
                return x if isinstance(x, _Img) else _Img({"constant": [x]})

            @staticmethod
            def constant(vals):
                vals = vals if isinstance(vals, list) else [vals]
                return _Img({f"c{i}": [v] for i, v in enumerate(vals)})

        class batch:
            class Export:
                class image:
                    exported = None

                    @staticmethod
                    def toDrive(**kwargs):
                        _FakeEE.batch.Export.image.exported = kwargs["image"]
                        return SimpleNamespace(start=lambda: None, status=lambda: {"state": "COMPLETED"})

        def __init__(self, base_col):
            self._base = base_col

        def ImageCollection(self, _path):
            return self._base

    # 1. Raw DN Sentinel-2 reflectance (4000, 800, 500) -> EVI must be 0.532 (not unscaled 1.584)
    raw_scene = _Img({"B8": [4000.0], "B4": [800.0], "B2": [500.0], "SCL": [4.0]})
    fake_ee = _FakeEE(_Col([raw_scene]))
    monkeypatch.setitem(sys.modules, "ee", fake_ee)
    monkeypatch.setitem(sys.modules, "eemont", object())

    comp = spectral.composite_indices(_Col([raw_scene]), ["EVI"], composite="max")
    assert float(comp.bands["EVI"][0]) == pytest.approx(0.532, abs=0.005)

    # 2. Empty filtered collection under cloud_mask="scl" must not raise false missing-SCL error
    class _EmptyAfterFilter(_Col):
        def filter(self, _f):
            return _Col([])

    fake_ee_empty = _FakeEE(_EmptyAfterFilter([raw_scene]))
    monkeypatch.setitem(sys.modules, "ee", fake_ee_empty)
    boundary = SimpleNamespace(union=lambda: SimpleNamespace(geometry=lambda: "g"))
    col = spectral.build_collection(boundary, "COPERNICUS/S2_SR_HARMONIZED", [("2023-01-01", "2023-01-02")], 10.0, cloud_mask="scl")
    assert len(col.imgs) == 0

    # Empty collection composite returns masked index + 0 clear_observations via ee.Algorithms.If
    class _LazyEmpty(_Col):
        def scaleAndOffset(self):
            return _LazyEmpty(self.imgs)

        def spectralIndices(self, indexes):
            return _LazyEmpty(self.imgs)

        def select(self, names):
            return _LazyEmpty(self.imgs)

        def max(self):
            return _Img({})

        def count(self):
            return _Img({"EVI": [0.0]})

    out_empty = spectral.composite_indices(_LazyEmpty([]), ["EVI"], composite="max")
    assert np.ma.getmaskarray(out_empty.bands["EVI"]).all()
    assert float(out_empty.bands[spectral.OBSERVATIONS_COLUMN][0]) == 0.0

    # 3. download_imagery casts mixed-dtype composite via .toFloat()
    spectral_download.download_imagery(comp, "out_prefix")
    assert _FakeEE.batch.Export.image.exported.cast_to_float is True


# ---------------------------------------------------------------------------
# C15: Visibility Shapely 2.0 compat, zero offset+skip (raster & vector), MultiPoint trees
# ---------------------------------------------------------------------------

def test_c15_visibility_shapely20_zero_offset_skip_and_nonpolygon_trees(sedona, tmp_path, monkeypatch):
    from verdance.config.loader import load_config
    from verdance.optional.visibility import los, observers, targets, vector_engine

    # 1. Shapely 2.0 fallback when shapely.orient_polygons does not exist
    monkeypatch.delattr(shapely, "orient_polygons", raising=False)
    fp = observers.facade_points(np.array([box(0, 0, 10, 10)]), spacing=5.0, offset=0.5)
    assert len(fp.x) > 0

    # 2. Raster LOS: facade_offset=0, end_skip=0 is symmetric across West, East, North, South walls
    dsm = np.zeros((12, 12), dtype=np.float32)
    dsm[3:9, 4:8] = 20.0  # x in [4, 8], y in [3, 9] with y0=12.0, res=1.0
    cid = np.zeros((1, 12, 12), dtype=np.int32)
    walls = [
        (4.0, 6.0, -1.0, 0.0, 1.5, 6.0),  # West
        (8.0, 6.0, 1.0, 0.0, 10.5, 6.0),  # East
        (6.0, 9.0, 0.0, 1.0, 6.0, 11.5),  # North
        (6.0, 3.0, 0.0, -1.0, 6.0, 0.5),  # South
    ]
    for ox, oy, nx, ny, tx, ty in walls:
        z_jit = los.pair_min_eye_height(
            dsm, dsm, cid, 0.0, 12.0, 1.0,
            np.array([ox]), np.array([oy]), np.array([nx]), np.array([ny]),
            np.array([0], dtype=np.int64), np.array([1], dtype=np.int64),
            np.array([tx]), np.array([ty]), np.array([10.0]),
            np.array([0], dtype=np.int64), np.array([1], dtype=np.int64),
            np.array([0], dtype=np.int64), np.array([0], dtype=np.int64),
            np.array([100.0]), -np.inf, 0.0, 0.0,
        )[0]
        z_ref = los.ray_zreq_reference(dsm, dsm, cid, 0.0, 12.0, 1.0, ox, oy, tx, ty, 10.0, 0, 0.0, 0.0)
        assert z_jit == -math.inf and z_ref == -math.inf

    # 3. Non-Polygon/Point trees (MultiPoint, LineString) & non-numeric tree_area cannot bypass walls
    mp_trees = gpd.GeoDataFrame(
        {"tree_height": [15.0, 15.0], "tree_area": ["20.0", "unknown"]},
        geometry=[MultiPoint([(10, 10), (12, 10)]), LineString([(10, 10), (12, 10)])],
        crs=CRS,
    )
    tp = targets.tree_targets(mp_trees)
    assert np.isfinite(tp.x).all() and np.isfinite(tp.y).all()
    dsm_wall = np.full((20, 20), 50.0, dtype=np.float32)
    cid_wall = np.zeros((1, 20, 20), dtype=np.int32)
    z_mp = los.pair_min_eye_height(
        dsm_wall, dsm_wall, cid_wall, 0.0, 20.0, 1.0,
        np.array([0.0]), np.array([0.0]), np.array([-1.0]), np.array([0.0]),
        np.array([0], dtype=np.int64), np.array([1], dtype=np.int64),
        tp.x, tp.y, tp.z, tp.start, tp.count,
        np.array([0, 0], dtype=np.int64), np.array([0, 1], dtype=np.int64),
        np.array([10.0]), -np.inf, 0.5, 0.5,
    )
    assert np.isinf(z_mp).all() and (z_mp > 0).all()

    # 4. Vector engine: facade_offset=0.0 + end_skip=0.0 does not self-block unobstructed trees
    db = tmp_path / "database"
    db.mkdir()
    gpd.GeoDataFrame({"d": ["D1"]}, geometry=[box(0, 0, 100, 100)], crs=CRS).to_parquet(db / "census_boundaries.parquet")
    gpd.GeoDataFrame({"building_id": ["b1"], "building_height": [10.0]}, geometry=[box(10, 10, 20, 20)], crs=CRS).to_parquet(db / "buildings.parquet")
    pd.DataFrame({"building_id": ["b1"], "d": ["D1"]}).to_parquet(db / "census_buildings_overlay.parquet")
    trees_path = tmp_path / "trees.parquet"
    gpd.GeoDataFrame({"treeID": [1], "height": [12.0], "area": [20.0]}, geometry=[Point(35, 15)], crs=CRS).to_parquet(trees_path)
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"""
study_area_name: "Test"
crs: "{CRS}"
data:
  census_boundaries: "{db / 'census_boundaries.parquet'}"
  buildings: "{db / 'buildings.parquet'}"
  trees_dir: "{trees_path}"
columns:
  geo_levels: ["d"]
  building_id: "building_id"
visibility:
  engine: vector
  facade_offset: 0.0
  end_skip: 0.0
output:
  base_dir: "{tmp_path}"
""")
    cfg = load_config(cfg_path)
    from verdance.heights.enrich import build_building_heights
    build_building_heights(cfg)
    out_dir = tmp_path / "Visibility_vector"
    out_dir.mkdir()
    res = vector_engine.process_geo_code(sedona, "d", "D1", "d", cfg, out_dir, buffer=50)
    assert res is not None and int(res.loc[0, "visible_trees"]) == 1


# ---------------------------------------------------------------------------
# C16: tree_segmentation succeeds on a same-CRS treeless region
# ---------------------------------------------------------------------------

def test_c16_tree_segmentation_treeless_region_in_same_crs(tmp_path):
    from verdance.config.loader import load_config
    from verdance.optional.tree_segmentation import process_geo_code

    chm_dir = tmp_path / "chm"
    chm_dir.mkdir()
    _write_tif(chm_dir / "flat.tif", np.zeros((20, 20), dtype=np.float32), x0=0, y1=20)
    bounds = gpd.GeoDataFrame({"d": ["D1"]}, geometry=[box(2, 2, 18, 18)], crs=CRS)
    bounds_path = tmp_path / "bounds.parquet"
    bounds.to_parquet(bounds_path)
    trees_dir = tmp_path / "trees"
    cfg_path = tmp_path / "cfg.yaml"
    cfg_path.write_text(f"""
study_area_name: "Test"
crs: "{CRS}"
data:
  census_boundaries: "{bounds_path}"
  chm_tiles_dir: "{chm_dir}"
  trees_dir: "{trees_dir}"
columns:
  geo_levels: ["d"]
output:
  base_dir: "{tmp_path}"
""")
    cfg = load_config(cfg_path)
    out_path = process_geo_code("d", "D1", cfg, bounds, n_workers=1)
    assert out_path is not None and out_path.exists()
    out = gpd.read_parquet(out_path)
    assert len(out) == 0
    assert np.issubdtype(out["top_x"].dtype, np.floating)

    # T3 and the rest then read the searched region as treeless, and no other region
    from verdance.utils.data_processing import load_trees_gdf

    assert load_trees_gdf(trees_dir, bounds, cfg).empty
    elsewhere = gpd.GeoDataFrame({"d": ["D2"]}, geometry=[box(100, 100, 120, 120)], crs=CRS)
    with pytest.raises(FileNotFoundError):
        load_trees_gdf(trees_dir, elsewhere, cfg)


# ---------------------------------------------------------------------------
# C17: _gdf_to_spark registers genuine SQL NULLs (not IEEE NaN, no NullType crash)
# ---------------------------------------------------------------------------

def test_c17_gdf_to_spark_registers_genuine_sql_nulls(sedona):
    from verdance.pipeline import _gdf_to_spark

    gdf = gpd.GeoDataFrame(
        {
            "id": ["a", "b"],
            "all_null_obj": pd.Series([None, None], dtype="object"),
            "all_null_flt": pd.Series([np.nan, np.nan], dtype="float64"),
            "all_null_str": pd.Series([pd.NA, pd.NA], dtype="string"),
        },
        geometry=[box(0, 0, 1, 1), box(1, 0, 2, 1)],
        crs=CRS,
    )
    sdf = _gdf_to_spark(sedona, gdf)
    sdf.createOrReplaceTempView("c17_null_test")
    row = sedona.sql("""
        SELECT
            SUM(CASE WHEN all_null_obj IS NULL THEN 1 ELSE 0 END) AS obj_nulls,
            SUM(CASE WHEN all_null_flt IS NULL THEN 1 ELSE 0 END) AS flt_nulls,
            SUM(CASE WHEN all_null_str IS NULL THEN 1 ELSE 0 END) AS str_nulls
        FROM c17_null_test
    """).collect()[0]
    assert (row["obj_nulls"], row["flt_nulls"], row["str_nulls"]) == (2, 2, 2)
