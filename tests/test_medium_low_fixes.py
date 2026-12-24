"""Regression tests for all Medium (M1–M10) and Low (L1–L7) findings from the pre-0.5.0 review."""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import shutil
import subprocess
import sys

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import rasterio
from affine import Affine
from loguru import logger
from shapely.geometry import LineString, MultiPoint, Point, Polygon, box
from typer.testing import CliRunner


@pytest.fixture
def warnings_during():
    captured: list[str] = []
    sink = logger.add(captured.append, level="WARNING", format="{message}")
    yield captured
    logger.remove(sink)


def _reset_verdance_log_sinks() -> None:
    """Drop CliRunner closed-stderr loguru sinks so subsequent tests don't log to a closed stream."""
    logger.remove()
    logger.add(sys.stderr, level="WARNING")


def _write_raster(path: Path, arr: np.ndarray, crs: str, transform: Affine, nodata=None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=arr.shape[0],
        width=arr.shape[1],
        count=1,
        dtype=arr.dtype,
        crs=crs,
        transform=transform,
        nodata=nodata,
    ) as dst:
        dst.write(arr, 1)
    return path


def _make_minimal_cfg(tmp_path: Path, **overrides):
    from verdance.config.schema import ColumnMapping, DataPaths, OutputPaths, VerdanceConfig

    census_path = tmp_path / "census.parquet"
    if not census_path.exists():
        gpd.GeoDataFrame(
            {"LAD": ["D1"], "OA": ["U1"]},
            geometry=[box(0, 0, 100, 100)],
            crs="EPSG:32630",
        ).to_parquet(census_path)
    out_dir = tmp_path / "out"
    out_dir.mkdir(exist_ok=True)
    data_kwargs = dict(census_boundaries=str(census_path))
    col_kwargs = dict(geo_levels=["LAD", "OA"], building_id="bid")
    top_kwargs = {}
    for k, v in overrides.items():
        if k.startswith("data__"):
            data_kwargs[k[len("data__"):]] = v
        elif k.startswith("columns__"):
            col_kwargs[k[len("columns__"):]] = v
        else:
            top_kwargs[k] = v
    return VerdanceConfig(
        study_area_name="TestCity",
        crs="EPSG:32630",
        data=DataPaths(**data_kwargs),
        columns=ColumnMapping(**col_kwargs),
        output=OutputPaths(base_dir=str(out_dir)),
        **top_kwargs,
    )


# ---------------------------------------------------------------------------
# M1, M2, M3, L5: viz catalog, store, and app.js
# ---------------------------------------------------------------------------
def test_m1_viz_histogram_survives_extreme_outlier(tmp_path):
    """M1: extreme outlier (1e12) must not trigger DuckDB INT32 overflow in histogram binning."""
    from verdance.viz.store import connect, metric_stats

    con = connect(tmp_path / "hist.duckdb")
    try:
        con.execute("CREATE TABLE t (distance_euclidean DOUBLE)")
        # 200 small values + 1 extreme outlier -> 99.5% domain stays small, outlier overflows INT32 if unclamped
        rows = [(float(i % 10),) for i in range(200)] + [(1e12,)]
        con.executemany("INSERT INTO t VALUES (?)", rows)
        stats = metric_stats(con, "t", "distance_euclidean")
        assert sum(stats["hist"]) == 201
        assert stats["hist"][-1] >= 1
    finally:
        con.close()


def test_m2_viz_fingerprint_tracks_config_and_manifests_and_dggs_rule_parquet(tmp_path):
    """M2: fingerprint tracks config/manifest edits and DGGS-only merges expose rule flags."""
    from verdance.merge import write_parquet_with_metadata
    from verdance.viz.catalog import build_catalog
    from verdance.viz.store import fingerprint

    cfg = _make_minimal_cfg(tmp_path, park_min_area_ha=0.5)
    db = Path(cfg.output.base_dir) / "database"
    db.mkdir(parents=True)
    gpd.GeoDataFrame(
        {"LAD": ["D1"], "OA": ["U1"], "area": [0.01]},
        geometry=[box(0, 0, 100, 100)],
        crs="EPSG:32630",
    ).to_parquet(db / "census_boundaries.parquet")
    gpd.GeoDataFrame(
        {"building_id": ["b1"]},
        geometry=[box(10, 10, 20, 20)],
        crs="EPSG:32630",
    ).to_parquet(db / "buildings.parquet")
    gpd.GeoDataFrame(
        {"park_id": ["p1"]},
        geometry=[box(30, 30, 80, 80)],
        crs="EPSG:32630",
    ).to_parquet(db / "parks_sites.parquet")
    pd.DataFrame({"building_id": ["b1"], "LAD": ["D1"], "OA": ["U1"]}).to_parquet(
        db / "census_buildings_overlay.parquet"
    )
    # DGGS-only rule parquet (no census T3_30_300_buildings.parquet)
    write_parquet_with_metadata(
        pd.DataFrame({
            "building_id": ["b1"],
            "meets_3": [True],
            "meets_30": [True],
            "meets_300": [True],
            "meets_3_30_300": [True],
        }),
        db / "T3_30_300_buildings_h3_9.parquet",
        {"verdance_rule": {"t3_metric": "visibility"}},
    )
    t3_dir = Path(cfg.output.base_dir) / "T3"
    t3_dir.mkdir(parents=True)
    manifest = t3_dir / "_manifest_50m.json"
    manifest.write_text(json.dumps({"process": "T3", "succeeded": ["D1"], "failed": []}))

    cat1 = build_catalog(cfg)
    assert cat1.t3_metric == "visibility"
    assert any(Path(s.path).name == "T3_30_300_buildings_h3_9.parquet" for s in cat1.building_sources)
    fp1 = fingerprint(cat1, include_trees=False)

    # Mutating park_min_area_ha changes fingerprint
    cfg.park_min_area_ha = 2.0
    fp2 = fingerprint(build_catalog(cfg), include_trees=False)
    assert fp2 != fp1

    # Mutating geo_level_labels changes fingerprint
    cfg.columns.geo_level_labels = {"LAD": "District"}
    fp3 = fingerprint(build_catalog(cfg), include_trees=False)
    assert fp3 != fp2

    # Mutating a manifest changes fingerprint
    manifest.write_text(json.dumps({"process": "T3", "succeeded": ["D1"], "failed": ["D2"]}))
    fp4 = fingerprint(build_catalog(cfg), include_trees=False)
    assert fp4 != fp3


def test_m3_and_l5_app_js_classify_brush_and_layer_highlight():
    """M3 & L5: verify classify() boundary epsilon, integer brush exclusive upper, and layer-scoped highlight."""
    app_js_path = Path(__file__).resolve().parents[1] / "src/verdance/viz/static/app.js"
    app_js = app_js_path.read_text()
    # L5: selection highlight is scoped to the active unit layer
    assert "sel.layer === state.units.layer" in app_js
    # M3: integer brush uses exclusive upper bound and null (never ±Infinity) for open ends
    assert "rangeExclusiveUpper" in app_js
    assert "i === 0 ? null : B.bins[i].x0" in app_js
    assert "j === n - 1 ? null : B.bins[j].x1" in app_js
    assert "[-Infinity" not in app_js and "Infinity]" not in app_js

    # Execute classify() and colorExpression() directly in Node if available
    if shutil.which("node"):
        script = f"""
        const fs = require('fs');
        const src = fs.readFileSync({json.dumps(str(app_js_path))}, 'utf8');
        const colorbrewer = require({json.dumps(str(app_js_path.parent / "vendor/colorbrewer.js"))});
        const start = src.indexOf('const NINE =');
        const end = src.indexOf('/* ---------- map ---------- */');
        if (start < 0 || end < 0) throw new Error('Could not slice colour/classify block');
        eval(src.slice(start, end));
        const info = {{ name: 'distance_euclidean', threshold: 300, better: 'low', kind: 'distance' }};
        const stats = {{ domain: [0, 300 + 1e-10], integer: false, pcts: Array.from({{length: 101}}, (_, i) => i * 3) }};
        const s = {{ method: 'rule', k: 5, palette: null, diverging: 'RdBu', reverse: false, range: null, rangeExclusiveUpper: false, hidden: new Set() }};
        const c = classify(info, stats, s);
        if (c.colors.some(x => typeof x !== 'string')) throw new Error('Undefined colour: ' + JSON.stringify(c));
        if (c.colors.length !== c.breaks.length + 1) throw new Error('Colour/break mismatch: ' + JSON.stringify(c));
        // Integer brush on [0, 1) must use '<' (not '<=') and open lower end null must omit Infinity
        s.range = [null, 1];
        s.rangeExclusiveUpper = true;
        const expr = colorExpression({{ name: 'tree_count_50m', threshold: 3, better: 'high', kind: 'count' }},
                                     {{ domain: [0, 10], integer: true, pcts: Array.from({{length: 101}}, (_, i) => Math.floor(i / 10)) }}, s);
        const jsonStr = JSON.stringify(expr);
        if (!jsonStr.includes('"<"')) throw new Error('Expected strict < for integer brush: ' + jsonStr);
        if (jsonStr.includes('Infinity')) throw new Error('Unexpected Infinity in MapLibre expr: ' + jsonStr);
        console.log('OK');
        """
        res = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=False)
        assert res.returncode == 0, res.stderr
        assert "OK" in res.stdout


# ---------------------------------------------------------------------------
# M4: assess statistical edge cases, strict JSON, markdown & CLI verification
# ---------------------------------------------------------------------------
def test_m4_producers_accuracy_zero_population_and_censused_single_unit():
    """M4: zero-population class doesn't poison producers_accuracy; N_h=n_h=1 has zero variance."""
    from verdance.assess.accuracy import producers_accuracy, stratified_proportion

    pa = producers_accuracy({"pass": {"pass": 20}, "fail": {}}, {"pass": 100, "fail": 0}, "pass")
    assert pa.value == pytest.approx(1.0)
    assert np.isfinite(pa.se)

    sp_censused = stratified_proportion(
        {"pass": 8, "fail": 1}, {"pass": 10, "fail": 1}, {"pass": 100, "fail": 1}
    )
    assert np.isfinite(sp_censused.se) and np.isfinite(sp_censused.half_width)

    # Non-censused 1-unit sample (N_h=900, n_h=1) must still produce NaN SE
    sp_uncensused = stratified_proportion(
        {"pass": 8, "fail": 1}, {"pass": 10, "fail": 1}, {"pass": 100, "fail": 900}
    )
    assert np.isnan(sp_uncensused.se)


def test_m4_sampled_unknowns_enter_accuracy_and_strict_json_and_markdown(tmp_path):
    """M4: sampled unknowns enter accuracy; meets_3_30_300 unavailable without ref; JSON strict; cities/units rendered."""
    from verdance.assess.components import CRITERIA, FAIL, PASS, UNKNOWN, assess_criterion
    from verdance.assess.report import assess_run, render_markdown, write_report

    # Sampled UNKNOWN stratum holding real passes must reduce producer's and overall accuracy
    sample = pd.DataFrame({
        "meets_3": pd.array([True] * 10 + [False] * 10 + [pd.NA] * 10, dtype="boolean"),
        "ref_trees": [5] * 10 + [1] * 10 + [5] * 10,
    })
    res = assess_criterion(
        sample, CRITERIA["meets_3"], predicted_value_col=None,
        population={PASS: 100, FAIL: 100, UNKNOWN: 200},
    )
    assert res["producers_accuracy_pass"]["value"] == pytest.approx(100 / 300)
    assert res["overall_accuracy"]["value"] == pytest.approx(200 / 400)

    # Empty sample -> meets_3_30_300 must be unavailable (not available=True)
    frame = pd.DataFrame({
        "building_id": ["b1", "b2"],
        "city": ["A", "B"],
        "tree_count_50m": [5, 1],
        "canopy_cover": [40.0, 10.0],
        "distance_euclidean": [100.0, 500.0],
        "meets_3": pd.array([True, False], dtype="boolean"),
        "meets_30": pd.array([True, False], dtype="boolean"),
        "meets_300": pd.array([True, False], dtype="boolean"),
        "meets_3_30_300": pd.array([True, False], dtype="boolean"),
    })
    report = assess_run(
        frame,
        frame.iloc[:0].copy(),
        city_column="city",
        local_target={"name": "Dry target", "column": "NDVI", "threshold": 0.2, "units": None, "comparison": "ge"},
    )
    assert report["criteria"]["meets_3_30_300"]["available"] is False

    # Strict JSON (no NaN tokens) + Markdown omits "None." and includes Per-city summary
    paths = write_report(tmp_path, report)
    raw_json = paths["json"].read_text()

    def _reject_nan(tok):
        raise ValueError(f"Non-standard JSON constant: {tok}")

    json.loads(raw_json, parse_constant=_reject_nan)
    md = render_markdown(report)
    assert "0.2 None." not in md
    assert "0.2." in md
    assert "## Per-city summary" in md and "| A |" in md and "| B |" in md


def test_m4_cli_assess_fingerprint_mismatch_foreign_ids_and_dggs_fallback(tmp_path):
    """M4: CLI assess warns on fingerprint drift, flags foreign reference IDs, and falls back to DGGS parquet."""
    from verdance.assess.sampling import SampleDesign, draw_sample, frame_fingerprint, write_protocol
    from verdance.cli import app

    cfg_path = tmp_path / "cfg.yaml"
    census = tmp_path / "census.parquet"
    gpd.GeoDataFrame({"LAD": ["D1"]}, geometry=[box(0, 0, 100, 100)], crs="EPSG:32630").to_parquet(census)
    out = tmp_path / "out"
    db = out / "database"
    db.mkdir(parents=True)
    cfg_path.write_text(
        f"study_area_name: X\ncrs: EPSG:32630\ndata:\n  census_boundaries: {census}\n"
        f"columns:\n  geo_levels: [LAD]\noutput:\n  base_dir: {out}\n"
    )
    # Only a DGGS published table exists (no census T3_30_300_buildings.parquet)
    frame = pd.DataFrame({
        "building_id": ["001", "002", "003", "004"],
        "LAD": ["D1"] * 4,
        "tree_count_50m": [5, 4, 1, 2],
        "canopy_cover": [40.0, 35.0, 20.0, 10.0],
        "distance_euclidean": [100.0, 120.0, 400.0, 500.0],
        "meets_3": pd.array([True, True, False, False], dtype="boolean"),
        "meets_30": pd.array([True, True, False, False], dtype="boolean"),
        "meets_300": pd.array([True, True, False, False], dtype="boolean"),
        "meets_3_30_300": pd.array([True, True, False, False], dtype="boolean"),
    })
    frame.to_parquet(db / "T3_30_300_buildings_h3_9.parquet")

    design = SampleDesign(strata=["LAD"], size=2, allocation="proportional", seed=0, min_per_stratum=1)
    drawn = draw_sample(frame, design, "building_id")
    # Write a protocol with a deliberately stale fingerprint
    stale_fp = frame_fingerprint(frame.iloc[:3], "building_id")
    proto_path = tmp_path / "protocol.json"
    write_protocol(proto_path, design, stale_fp)

    # Reference CSV includes all drawn IDs PLUS a foreign ID "999" not in frame
    ref_df = pd.DataFrame({
        "building_id": list(drawn["building_id"]) + ["999"],
        "ref_trees": [5, 1, 5],
        "ref_canopy_pct": [40.0, 10.0, 40.0],
        "ref_walk_m": [100.0, 500.0, 100.0],
    })
    ref_path = tmp_path / "ref.csv"
    ref_df.to_csv(ref_path, index=False)

    runner = CliRunner()
    try:
        res = runner.invoke(
            app,
            ["assess", "-c", str(cfg_path), "--reference", str(ref_path), "--protocol", str(proto_path)],
        )
    finally:
        _reset_verdance_log_sinks()
    assert res.exit_code == 0, res.output
    assert "fingerprint" in res.output.lower()
    report = json.loads((out / "assessment" / "assessment.json").read_text())
    assert report["sample_verification"]["matches"] is False
    assert "999" in report["sample_verification"]["not_drawn"]


# ---------------------------------------------------------------------------
# M5 & L1: CLI/API parity, validation, Typer deprecations, loader NaN & null
# ---------------------------------------------------------------------------
def test_l1_cli_has_no_typer_is_flag_deprecation_warnings():
    """L1: importing and invoking verdance.cli emits zero Typer is_flag DeprecationWarnings."""
    code = (
        "import warnings; warnings.simplefilter('always', DeprecationWarning); "
        "import verdance.cli as c; "
        "from typer.testing import CliRunner; "
        "r = CliRunner().invoke(c.app, ['--help']); "
        "assert r.exit_code == 0"
    )
    proc = subprocess.run([sys.executable, "-W", "error::DeprecationWarning", "-c", code], capture_output=True, text=True)
    # Only fail if Typer's is_flag/flag_value warning fired
    assert "is_flag" not in proc.stderr and "flag_value" not in proc.stderr


def test_m5_t300_max_snap_distance_no_false_warning_and_api_no_mutation(tmp_path, monkeypatch, warnings_during):
    """M5: T300 --max_snap_distance produces no ignored-flag warning; api.run doesn't mutate cfg or run wrong vis engine."""
    from verdance.api import PROCESS_FNS, run as api_run
    from verdance.cli import _warn_ignored_flags

    monkeypatch.setattr(sys, "argv", ["verdance", "run", "-p", "T300", "--max_snap_distance", "250"])
    _warn_ignored_flags("T300", PROCESS_FNS)
    assert not any("max_snap_distance" in w for w in warnings_during)

    cfg = _make_minimal_cfg(tmp_path, max_snap_distance=100.0)
    with pytest.raises(NotImplementedError, match="vector Visibility"):
        api_run(cfg, "Visibility")

    # Calling api.run with an invalid/valid max_snap_distance must never mutate caller's cfg
    with pytest.raises(ValueError, match="buffer must be >= 0"):
        api_run(cfg, "T300", max_snap_distance=25.0, buffer=-5)
    assert cfg.max_snap_distance == 100.0

    with pytest.raises(ValueError, match="low_threshold"):
        api_run(cfg, "T30", low_threshold=20, high_threshold=10)
    with pytest.raises(ValueError, match="gee_scale"):
        api_run(cfg, "T30", gee_scale=float("nan"))


def test_m5_loader_rejects_nan_inf_and_falls_back_on_null_column_names(tmp_path):
    """M5: loader rejects .nan/.inf numbers and treats explicit YAML null on defaulted columns as defaults."""
    from verdance.config.loader import load_config

    census = tmp_path / "census.parquet"
    gpd.GeoDataFrame({"LAD": ["D1"]}, geometry=[box(0, 0, 100, 100)], crs="EPSG:32630").to_parquet(census)
    base = (
        f"study_area_name: X\ncrs: EPSG:32630\ndata:\n  census_boundaries: {census}\n"
        f"columns:\n  geo_levels: [LAD]\n  park_id: null\n  tree_layer: null\n  tree_height_col: null\n"
        f"output:\n  base_dir: {tmp_path / 'out'}\n"
    )
    p = tmp_path / "ok.yaml"
    p.write_text(base)
    cfg = load_config(p)
    assert cfg.columns.park_id == "id"
    assert cfg.columns.tree_layer == "trees"
    assert cfg.columns.tree_height_col == "height"

    for bad_line in ("context_buffer: .nan\n", "max_snap_distance: .inf\n", "park_min_area_ha: .nan\n"):
        bad = tmp_path / "bad.yaml"
        bad.write_text(base + bad_line)
        with pytest.raises(ValueError):
            load_config(bad)


# ---------------------------------------------------------------------------
# M6, L3, L4, L6: cache check, single-layer roads, OSM observer, canonical ids, RDD, DGGS
# ---------------------------------------------------------------------------
def test_m6_setup_parquet_single_layer_roads_and_osm_access_guard(tmp_path):
    """M6: single-layer GeoJSON roads work with default road_edge_layer; parks_access: osm checks prerequisites."""
    from verdance.pipeline import _setup_parquet_files

    roads_path = tmp_path / "roads.geojson"
    gpd.GeoDataFrame(
        {"length": [50.0]},
        geometry=[LineString([(0, 0), (50, 0)])],
        crs="EPSG:32630",
    ).to_file(roads_path, driver="GeoJSON")

    cfg = _make_minimal_cfg(tmp_path, data__roads=str(roads_path))
    db = Path(cfg.output.base_dir) / "database"
    db.mkdir(parents=True)
    _setup_parquet_files(cfg, db)
    assert (db / "road_edges.parquet").exists() and (db / "road_nodes.parquet").exists()

    cfg_bad = _make_minimal_cfg(tmp_path, data__parks_access="osm", data__parks_sites=None, data__roads=None)
    with pytest.raises(ValueError, match="parks_sites.*roads"):
        _setup_parquet_files(cfg_bad, db)


def test_m6_osm_default_building_types_reported_as_residential_and_warns(tmp_path, warnings_during):
    """M6: osm.building_types=None means default residential tags, not 'every building'."""
    from verdance.optional.visibility.inputs import _warn_on_incomplete_obstacles
    from verdance.pipeline import observer_definition

    cfg = _make_minimal_cfg(tmp_path, data__buildings="osm")
    assert cfg.osm.building_types is None
    desc = observer_definition(cfg)
    assert "residential" in desc.lower()
    assert desc != "every building in the footprint layer"

    _warn_on_incomplete_obstacles(cfg, Path(cfg.output.base_dir) / "database", 10, 10)
    assert any("default residential building tags" in w for w in warnings_during)


def test_m6_canonical_id_and_code_str_handle_numpy_decimal_and_nonfinite():
    """M6: np.float32, np.bool_, Decimal, and inf/nan handled consistently."""
    from verdance.utils.data_processing import canonical_building_id
    from verdance.utils.manifest import _code_str

    assert canonical_building_id(np.float32(1001.0)) == "1001"
    assert canonical_building_id(np.float32("nan")) is None
    assert canonical_building_id(np.bool_(True)) is None
    assert canonical_building_id(Decimal("1001.00")) == "1001"
    assert canonical_building_id(Decimal("NaN")) is None
    assert canonical_building_id(float("inf")) is None

    assert _code_str(np.float32(1001.0)) == "1001"
    assert _code_str(Decimal("42.0")) == "42"
    assert _code_str(np.int64(7)) == "7"


def test_m6_load_tables_checks_cache_when_new_layer_missing(spark, tmp_path):
    """M6: existing cache with changed inputs refuses instead of silently overwriting when a new layer is requested."""
    from verdance.pipeline import load_tables
    from verdance.utils.provenance import IncompatibleCacheError

    bld = tmp_path / "b.parquet"
    gpd.GeoDataFrame({"bid": ["1"]}, geometry=[box(10, 10, 20, 20)], crs="EPSG:32630").to_parquet(bld)
    cfg = _make_minimal_cfg(tmp_path)  # buildings=None initially
    load_tables(spark, cfg, load_roads_parks=False, load_buildings=False)
    assert (Path(cfg.output.base_dir) / "database" / "census_boundaries.parquet").exists()
    assert not (Path(cfg.output.base_dir) / "database" / "buildings.parquet").exists()

    # Now mutate config to add buildings without --rebuild_cache
    cfg.data.buildings = str(bld)
    with pytest.raises(IncompatibleCacheError):
        load_tables(spark, cfg, load_roads_parks=False, load_buildings=True, rebuild_cache=False)


def test_l3_sql_ident_and_sedona_config_whitespace_tmpdir(spark, monkeypatch):
    """L3: SQL columns with spaces/hyphens work via sql_ident; whitespace TMPDIR is quoted for JVM."""
    from verdance.utils.data_processing import get_sub_geo_boundaries, sql_ident

    assert sql_ident("geo level-1") == "`geo level-1`"
    gdf = gpd.GeoDataFrame(
        {"parent level": ["P1"], "sub-level": ["S1"]},
        geometry=[box(0, 0, 50, 50)],
        crs="EPSG:32630",
    )
    spark.createDataFrame(gdf).createOrReplaceTempView("boundaries")
    try:
        out = get_sub_geo_boundaries(spark, "parent level", "P1", "sub-level").toPandas()
        assert list(out["sub-level"]) == ["S1"]
    finally:
        spark.catalog.dropTempView("boundaries")
        spark.catalog.dropTempView("geo_sub_boundaries_P1")
        spark.catalog.dropTempView("geo_boundary_P1")

    # Verify whitespace quoting logic in sedona_config
    import tempfile
    from verdance.utils import sedona_config

    captured_opts: dict[str, str] = {}

    class _FakeBuilder:
        def config(self, k, v):
            captured_opts[k] = str(v)
            return self

        def master(self, _m):
            return self

        def getOrCreate(self):
            return "spark"

    monkeypatch.setattr(tempfile, "gettempdir", lambda: "/tmp/my spark dir")
    monkeypatch.setattr(sedona_config.SedonaContext, "builder", staticmethod(lambda: _FakeBuilder()))
    monkeypatch.setattr(sedona_config.SedonaContext, "create", staticmethod(lambda s: s))
    sedona_config.get_spark()
    assert captured_opts["spark.driver.extraJavaOptions"] == '"-Djava.io.tmpdir=/tmp/my spark dir"'


def test_l4_and_l6_rdd_deterministic_dedup_and_dggs_overlay_warnings(spark, tmp_path, warnings_during):
    """L4: unique_objects breaks boundary ties deterministically; L6: DGGS overlay warns on null/unplaced/ambiguous."""
    from verdance.dggs.geohash import GeohashSystem
    from verdance.utils.sedona_rdd import count_trees_rdd, create_spatial_rdds

    units = gpd.GeoDataFrame(
        {"unit": ["B_unit", "A_unit"]},
        geometry=[box(0, 0, 10, 10), box(10, 0, 20, 10)],
        crs="EPSG:32630",
    )
    # Tree sits directly on shared edge x=10
    trees = gpd.GeoDataFrame(
        {"tree_id": [1]},
        geometry=[Point(10, 5)],
        crs="EPSG:32630",
    )
    u_rdd, t_rdd = create_spatial_rdds(spark.createDataFrame(units), spark.createDataFrame(trees))
    counts = count_trees_rdd(spark, u_rdd, t_rdd, "unit", unique_objects=True).toPandas()
    assert list(counts["unit"]) == ["A_unit"] and list(counts["tree_count"]) == [1]

    # L6: DGGS overlay warnings (null building_id, unplaced outside grid, ambiguous on shared edge)
    grid = gpd.GeoDataFrame(
        {"LAD": ["D1", "D1"], "geohash_5": ["c1", "c2"]},
        geometry=[box(0, 0, 10, 10), box(10, 0, 20, 10)],
        crs="EPSG:32630",
    )
    bldgs = gpd.GeoDataFrame(
        {"building_id": [None, "outside", "edge"]},
        geometry=[box(1, 1, 2, 2), box(50, 50, 52, 52), LineString([(10, 4), (10, 6)])],
        crs="EPSG:32630",
    )
    grid_p = tmp_path / "grid_l6.parquet"
    bldg_p = tmp_path / "bldg_l6.parquet"
    grid.to_parquet(grid_p)
    bldgs.to_parquet(bldg_p)
    spark.read.format("geoparquet").load(str(grid_p)).createOrReplaceTempView("test_grid_l6")
    spark.read.format("geoparquet").load(str(bldg_p)).createOrReplaceTempView("test_bldg_l6")
    try:
        ov = GeohashSystem().build_buildings_overlay(spark, "test_bldg_l6", "test_grid_l6", ["LAD", "geohash_5"])
        assert list(ov["building_id"]) == ["edge"]
    finally:
        spark.catalog.dropTempView("test_grid_l6")
        spark.catalog.dropTempView("test_bldg_l6")
    assert any("no building_id" in w for w in warnings_during)
    assert any("fall in no" in w for w in warnings_during)
    assert any("lie on a boundary" in w for w in warnings_during)


# ---------------------------------------------------------------------------
# M7: merge 3-level ancestor join, buildings duplicate guard, bad weights, FAILED status
# ---------------------------------------------------------------------------
def test_m7_merge_three_level_parent_join_weights_and_failed_status(spark):
    """M7: 3-level ancestor join prevents OA01 collision; bad weights ignored; FAILED preserved in mark_partial_canopy."""
    from verdance.merge import aggregate_t30, mark_partial_canopy, reject_duplicate_building_ids, summarise_rule
    from verdance.utils.manifest import FAILED

    # Two regions (R1, R2) each have an LSOA (L1, L2) and BOTH have child code "OA01"
    boundaries = pd.DataFrame({
        "RGN": ["R1", "R2"],
        "LSOA": ["L1", "L2"],
        "OA": ["OA01", "OA01"],
    })
    t30 = pd.DataFrame({
        "RGN": ["R1", "R2"],
        "OA": ["OA01", "OA01"],
        "canopy_cover": [10.0, 60.0],
        "total_pixels": [100, 100],
    })
    spark.createDataFrame(boundaries).createOrReplaceTempView("boundaries")
    spark.createDataFrame(t30).createOrReplaceTempView("t30")
    try:
        agg = aggregate_t30(spark, "LSOA", "OA").toPandas().set_index("LSOA")
        assert agg.loc["L1", "canopy_cover"] == pytest.approx(10.0)
        assert agg.loc["L2", "canopy_cover"] == pytest.approx(60.0)
    finally:
        spark.catalog.dropTempView("boundaries")
        spark.catalog.dropTempView("t30")
        spark.catalog.dropTempView("t30_agg")

    # Duplicate building_ids in `buildings` view are rejected
    spark.createDataFrame(pd.DataFrame({"building_id": ["b1", "b1"]})).createOrReplaceTempView("buildings_dup_m7")
    try:
        with pytest.raises(ValueError, match="buildings_dup_m7"):
            reject_duplicate_building_ids(spark, ["buildings_dup_m7"])
    finally:
        spark.catalog.dropTempView("buildings_dup_m7")

    # Non-finite and negative weights treated as unweighted
    ev = pd.DataFrame({
        "OA": ["U1", "U1", "U1"],
        "meets_3": pd.array([True, False, True], dtype="boolean"),
        "w": [10.0, -5.0, float("inf")],
    })
    summary = summarise_rule(ev, "OA", weight_col="w", weight_unit="dwellings").set_index("OA")
    assert summary.loc["U1", "eligible_dwellings"] == pytest.approx(10.0)
    assert summary.loc["U1", "unweighted_buildings"] == 2
    assert summary.loc["U1", "pct_dwellings_meets_3"] == pytest.approx(100.0)

    # mark_partial_canopy must not overwrite FAILED status with INCOMPLETE
    df = pd.DataFrame({
        "canopy_cover_min": [10.0],
        "canopy_cover_max": [50.0],
        "observed_area_m2": [50.0],
        "eligible_area_m2": [100.0],
        "t30_status": [FAILED],
        "t30_evidence": ["region failed"],
    })
    out = mark_partial_canopy(df)
    assert out.loc[0, "t30_status"] == FAILED


# ---------------------------------------------------------------------------
# M8 & L2: T3 polygon area fallback, T30_buildings nodata/corrupt tile, canopy, T300, corrupt CSVs
# ---------------------------------------------------------------------------
def test_m8_t3_polygon_area_fallback_and_canopy_invalid_and_heightless(spark, tmp_path):
    """M8: T3 filters small polygons without tree_area col; invalid crowns repaired; heightless_share uses crowns."""
    from verdance.t3 import read_trees_unique
    from verdance.t30 import get_canopy_cover_vector, heightless_share
    from verdance.utils.canopy import crown_geometries

    trees_path = tmp_path / "trees.parquet"
    # Two polygons with NO tree_area column: 4 m² (shrub <= 10) and 25 m² (tree > 10)
    gpd.GeoDataFrame(
        {"tree_height": [5.0, 8.0]},
        geometry=[box(0, 0, 2, 2), box(10, 10, 15, 15)],
        crs="EPSG:32630",
    ).to_parquet(trees_path)
    cfg = _make_minimal_cfg(tmp_path, data__trees_dir=str(trees_path))
    boundary = gpd.GeoDataFrame(geometry=[box(-10, -10, 50, 50)], crs="EPSG:32630")
    sdf = read_trees_unique(spark, trees_path, boundary, cfg, "G1", tree_area=10, tree_height=3)
    try:
        assert sdf.count() == 1
    finally:
        spark.catalog.dropTempView("geo_trees_G1")

    # Invalid bowtie polygon + LineString + MultiPoint in crown_geometries
    bowtie = Polygon([(0, 0), (10, 10), (10, 0), (0, 10), (0, 0)])
    assert not bowtie.is_valid
    mixed = gpd.GeoDataFrame(
        {"tree_area": [50.0, 25.0, 16.0]},
        geometry=[bowtie, LineString([(20, 20), (30, 20)]), MultiPoint([(40, 40), (45, 40)])],
        crs="EPSG:32630",
    )
    crowns = crown_geometries(mixed)
    assert len(crowns) == 3
    assert all(crowns.geometry.is_valid)
    # Non-point geometries become discs of exact recorded area
    assert crowns.iloc[1].geometry.area == pytest.approx(25.0, rel=1e-3)
    assert crowns.iloc[2].geometry.area == pytest.approx(16.0, rel=1e-3)

    # get_canopy_cover_vector succeeds on bowtie crown without TopologyException
    unit = gpd.GeoDataFrame({"OA": ["U1"]}, geometry=[box(0, 0, 100, 100)], crs="EPSG:32630")
    cov = get_canopy_cover_vector(unit, mixed)
    assert cov.loc[0, "canopy_area_m2"] > 0

    # heightless_share intersects crowns (point trunk at x=-1 overhangs unit [0, 10])
    u2 = gpd.GeoDataFrame({"OA": ["U1"]}, geometry=[box(0, 0, 10, 10)], crs="EPSG:32630")
    t_all = gpd.GeoDataFrame(
        {"tree_height": [np.nan], "tree_area": [50.0]},  # r ≈ 4 m reaches into [0, 10]
        geometry=[Point(-1.0, 5.0)],
        crs="EPSG:32630",
    )
    assert heightless_share(u2, t_all, t_all).iloc[0] == pytest.approx(100.0)


def test_m8_t30_buildings_nodata_in_height_band_and_corrupt_tile_skip(spark, tmp_path):
    """M8: file-declared finite nodata inside [low, high] is NOT canopy; corrupt tile skipped before overlap."""
    from verdance.t30_buildings import get_canopy_cover_buildings_raster, process_geo_code

    chm_dir = tmp_path / "chm"
    # 4x4 grid at 1 m: half pixels are valid 10 m trees, half are declared nodata = 50.0 (inside [3, 60]!)
    arr = np.full((4, 4), 50.0, dtype=np.float32)
    arr[:, :2] = 10.0  # 8 canopy pixels
    arr[0:2, 0:1] = 0.0  # 2 bare ground pixels -> 6 canopy / 8 valid = 75%
    good_tile = _write_raster(
        chm_dir / "good.tif", arr, "EPSG:32630", Affine(1.0, 0.0, 0.0, 0.0, -1.0, 4.0), nodata=50.0
    )
    spark.createDataFrame(
        gpd.GeoDataFrame({"building_id": ["b1"]}, geometry=[box(0.1, 0.1, 3.9, 3.9)], crs="EPSG:32630")
    ).createOrReplaceTempView("buildings_buffers_G1")
    try:
        res = get_canopy_cover_buildings_raster(
            spark, [good_tile], "G1", 32630, low_threshold=3, high_threshold=60
        )
        assert res.loc[0, "total_pixels"] == pytest.approx(8.0)
        assert res.loc[0, "tree_pixels"] == pytest.approx(6.0)
        assert res.loc[0, "canopy_cover"] == pytest.approx(75.0)
    finally:
        spark.catalog.dropTempView("buildings_buffers_G1")
        spark.catalog.dropTempView("binary_tiles_G1")
        spark.catalog.dropTempView("buildings_partitioned_G1")

    # Corrupt tile beside valid tile is skipped cleanly inside process_geo_code
    corrupt = chm_dir / "corrupt.tif"
    corrupt.write_bytes(b"not a geotiff at all")
    cfg = _make_minimal_cfg(tmp_path, data__chm_tiles_dir=str(chm_dir))
    bounds_gdf = gpd.GeoDataFrame({"LAD": ["G1"], "OA": ["U1"]}, geometry=[box(0, 0, 4, 4)], crs="EPSG:32630")
    bldg_gdf = gpd.GeoDataFrame({"building_id": ["b1"]}, geometry=[box(0.5, 0.5, 3.5, 3.5)], crs="EPSG:32630")
    ov_df = pd.DataFrame({"building_id": ["b1"], "LAD": ["G1"], "OA": ["U1"]})
    spark.createDataFrame(bounds_gdf).createOrReplaceTempView("boundaries")
    spark.createDataFrame(bldg_gdf).createOrReplaceTempView("buildings")
    spark.createDataFrame(ov_df).createOrReplaceTempView("boundaries_buildings_overlay")
    try:
        out = process_geo_code(spark, "LAD", "G1", cfg, tmp_path / "t30b_out", buffer=0)
        assert out is not None and out.loc[0, "canopy_cover"] == pytest.approx(75.0)
    finally:
        for v in ("boundaries", "buildings", "boundaries_buildings_overlay"):
            spark.catalog.dropTempView(v)


def test_m8_t300_per_row_access_evidence_and_null_park_id():
    """M8: duplicate park_id keeps per-row evidence; null park_id still routes cleanly."""
    import networkx as nx
    from verdance.t300 import get_closest_park_manhattan, snap_to_edges
    from verdance.utils.run_status import INTERIOR_POINT, MAPPED_ENTRANCE, ROUTED

    edges = gpd.GeoDataFrame(
        {"u": [1], "v": [2], "key": [0], "road_edge_length": [100.0]},
        geometry=[LineString([(0, 0), (100, 0)])],
        crs="EPSG:32630",
    )
    G = nx.MultiGraph()
    G.add_edge(1, 2, road_edge_length=100.0)

    # Two access points sharing park_id="P1" with different evidence, plus one with park_id=None
    access = gpd.GeoDataFrame(
        {
            "park_id": ["P1", "P1", None],
            "access_evidence": [MAPPED_ENTRANCE, INTERIOR_POINT, MAPPED_ENTRANCE],
        },
        geometry=[Point(10, 0), Point(90, 0), Point(50, 0)],
        crs="EPSG:32630",
    )
    buildings = gpd.GeoDataFrame(
        {"building_id": ["b_near_mapped", "b_near_null_pid"]},
        geometry=[Point(8, 0), Point(51, 0)],
        crs="EPSG:32630",
    )
    access = snap_to_edges(access, edges)
    buildings = snap_to_edges(buildings, edges)
    out = get_closest_park_manhattan(G, buildings, access).set_index("building_id")
    assert out.loc["b_near_mapped", "route_status"] == ROUTED
    assert out.loc["b_near_mapped", "park_access_evidence"] == MAPPED_ENTRANCE
    assert out.loc["b_near_null_pid", "route_status"] == ROUTED
    assert out.loc["b_near_null_pid", "distance_manhattan"] == pytest.approx(1.0)
    assert out.loc["b_near_null_pid", "park_access_evidence"] == MAPPED_ENTRANCE


def test_l2_corrupt_cached_csv_returns_none_under_no_overwrite(spark, tmp_path):
    """L2: 0-byte cached CSV under overwrite=False returns None instead of raising EmptyDataError."""
    from verdance import t3, t30, t30_buildings, t300, tree_count
    from verdance.optional import spectral
    from verdance.optional.visibility import raster_engine, vector_engine
    from verdance.optional.visibility.params import VisibilityParams

    cfg = _make_minimal_cfg(tmp_path)
    out_dir = tmp_path / "cached"
    out_dir.mkdir()
    for name in (
        "T3_G1_50m.csv",
        "T30_G1.csv",
        "T30_buildings_G1_50m.csv",
        "T300_G1.csv",
        "Tree_count_G1.csv",
        "Spectral_G1.csv",
        "Visibility_G1_50m.csv",
    ):
        (out_dir / name).write_bytes(b"")

    assert t3.process_geo_code(spark, "sql", "LAD", "G1", "OA", cfg, out_dir, buffer=50, overwrite=False) is None
    assert t30.process_geo_code(spark, "LAD", "G1", "OA", cfg, out_dir, overwrite=False) is None
    assert t30_buildings.process_geo_code(spark, "LAD", "G1", cfg, out_dir, buffer=50, overwrite=False) is None
    assert t300.process_geo_code(spark, "LAD", "G1", "OA", None, None, cfg, out_dir, overwrite=False) is None
    assert tree_count.process_geo_code(spark, "LAD", "OA", "G1", cfg, out_dir, overwrite=False) is None
    assert spectral.process_geo_code("G1", "LAD", "OA", "COPERNICUS/S2_SR_HARMONIZED", [("2024-01-01", "2024-02-01")], 10.0, ["NDVI"], out_dir, "asset", overwrite=False) is None
    assert vector_engine.process_geo_code(spark, "LAD", "G1", "OA", cfg, out_dir, buffer=50, overwrite=False) is None
    assert raster_engine.process_geo_code_raster("LAD", "G1", "OA", cfg, None, VisibilityParams.from_cfg(cfg, 50, 10, 3), out_dir, overwrite=False) is None


# ---------------------------------------------------------------------------
# M9: spectral, canopy_meta, chm_sources, pipeline provenance, visibility DSM/cache
# ---------------------------------------------------------------------------
def test_m9_spectral_scl_class1_cloud_prop_and_retain_geometry_false(tmp_path, monkeypatch):
    """M9: SCL class 1 masked; Landsat uses CLOUD_COVER; reduceRegions strips geometry."""
    from verdance.optional import spectral

    assert 1 in spectral.SCL_DEFECTIVE_CLASSES
    assert spectral._cloud_cover_property(None, "LANDSAT/LC09/C02/T1_L2") == "CLOUD_COVER"
    assert spectral._cloud_cover_property(None, "COPERNICUS/S2_SR_HARMONIZED") == "CLOUDY_PIXEL_PERCENTAGE"

    # Verify SCL class 1 is masked via the real _scl_masker / screen_clouds path
    class _BandImg:
        def __init__(self, scl, vals):
            self.scl = np.asarray(scl, dtype=int)
            self.vals = np.ma.masked_array(np.asarray(vals, dtype=float), mask=np.zeros(len(vals), dtype=bool))

        def select(self, _band):
            return self

        def eq(self, v):
            return _MaskFlag(self.scl == v)

        def updateMask(self, m):
            out = _BandImg(self.scl, self.vals.data)
            out.vals = np.ma.masked_array(self.vals.data, mask=np.ma.getmaskarray(self.vals) | ~m.flag)
            return out

    class _MaskFlag:
        def __init__(self, flag):
            self.flag = np.asarray(flag, dtype=bool)

        def Or(self, other):
            return _MaskFlag(self.flag | other.flag)

        def Not(self):
            return _MaskFlag(~self.flag)

    class _Col:
        def __init__(self, imgs):
            self.imgs = imgs

        def map(self, fn):
            return _Col([fn(i) for i in self.imgs])

    screened = spectral.screen_clouds(_Col([_BandImg([4, 1, 9], [0.5, 0.5, 0.5])]), cloud_mask="scl", has_scl=True)
    # pixel 0 (vegetation=4) unmasked; pixel 1 (saturated/defective=1) and pixel 2 (cloud=9) masked
    assert list(np.ma.getmaskarray(screened.imgs[0].vals)) == [False, True, True]

    # Verify process_geo_code calls select(..., retainGeometry=False) before getInfo()
    select_calls = []

    class _Reduced:
        def select(self, props, retainGeometry=True):
            select_calls.append((list(props), retainGeometry))
            return self

        def getInfo(self):
            return {"features": [{"properties": {"OA": "U1", "NDVI": 0.5, spectral.OBSERVATIONS_COLUMN: 3.0}}]}

    class _FakeFC:
        def __init__(self, *a, **k):
            pass

        def filter(self, _f):
            return self

        def aggregate_array(self, _k):
            return self

        def distinct(self):
            return self

        def map(self, _fn):
            return self

    class _FakeEE2:
        class Filter:
            @staticmethod
            def eq(a, b):
                return (a, b)

        FeatureCollection = _FakeFC

    monkeypatch.setitem(sys.modules, "ee", _FakeEE2)
    monkeypatch.setattr(spectral, "build_collection", lambda *a, **k: "col")
    monkeypatch.setattr(spectral, "composite_indices", lambda *a, **k: "img")
    monkeypatch.setattr(spectral, "calculate_median_index", lambda *a, **k: _Reduced())
    out = spectral.process_geo_code(
        "D1", "LAD", "OA", "COPERNICUS/S2_SR_HARMONIZED", [("2024-01-01", "2024-12-31")],
        10.0, ["NDVI"], tmp_path, "asset",
    )
    assert out is not None
    assert select_calls == [(["OA", "NDVI", spectral.OBSERVATIONS_COLUMN], False)]


def test_m9_canopy_meta_null_properties_and_non_meta_provenance_isolation(tmp_path):
    """M9: footprint_dates handles null properties; canopy_provenance hides Meta dates on non-Meta runs."""
    from verdance.optional.chm_sources import footprint_dates
    from verdance.pipeline import canopy_provenance

    tif = tmp_path / "tile.tif"
    tif.write_bytes(b"")
    tif.with_suffix(".geojson").write_text(json.dumps({
        "type": "FeatureCollection",
        "features": [{"type": "Feature", "properties": None}, {"type": "Feature", "properties": {"acq_date": "2020-06-01"}}],
    }))
    assert footprint_dates([str(tif)]) == ("2020-06-01", "2020-06-01")

    cfg = _make_minimal_cfg(tmp_path, data__trees_dir=str(tmp_path))
    meta_dir = Path(cfg.output.base_dir) / "database" / "meta_canopy"
    meta_dir.mkdir(parents=True)
    (meta_dir / "old.provenance.json").write_text(json.dumps({"release": "v2", "imagery_dates": ["2019-01-01", "2020-01-01"]}))
    prov = canopy_provenance(cfg, process="T30", sub_geo_level="OA")
    assert prov["source"] == "tree_polygons"
    assert prov["imagery_dates"] is None


def test_m9_visibility_dsm_non_metre_chm_uphill_roof_small_crown_and_cache_key(tmp_path):
    """M9: read_chm supports non-metre CRS; uphill roof clamped >= ground; small crown marked all_touched; cache invalidates."""
    from verdance.optional.visibility.dsm import build_dsm, read_chm

    # Non-metre projected CHM (EPSG:2263 — US survey feet)
    chm_ft = _write_raster(
        tmp_path / "chm_ft.tif",
        np.full((4, 4), 12.0, dtype=np.float32),
        "EPSG:2263",
        Affine(3.0, 0.0, 1_000_000.0, 0.0, -3.0, 200_000.0),
    )
    # Just verify read_chm runs without raising ValueError on non-metre CRS
    veg = read_chm([chm_ft], "EPSG:32618", Affine(1.0, 0.0, 580_000.0, 0.0, -1.0, 4_500_000.0), (4, 4), res=1.0)
    assert veg.shape == (4, 4)

    # Steep hillside DEM (left=0 m, right=50 m) with 5 m building spanning the slope:
    # roof must NEVER dip below local ground!
    slope = np.tile(np.linspace(0.0, 50.0, 10, dtype=np.float32), (10, 1))
    dem = _write_raster(tmp_path / "dem.tif", slope, "EPSG:32630", Affine(1.0, 0.0, 0.0, 0.0, -1.0, 10.0))
    # Small 0.3 m crown sitting off-centre (0.05..0.35) inside pixel [0, 1] x [0, 1]
    small_crown = box(0.05, 0.05, 0.35, 0.35)
    dsm = build_dsm(
        (0.0, 0.0, 10.0, 10.0),
        res=1.0,
        crs="EPSG:32630",
        bldg_geoms=np.array([box(0.0, 0.0, 10.0, 10.0)], dtype=object),
        bldg_h=np.array([5.0]),
        target_crowns=np.array([small_crown], dtype=object),
        dem_layers=[dem],
    )
    assert np.all(dsm.bldg >= dsm.ground - 1e-5)
    assert np.all(dsm.dsm >= dsm.ground - 1e-5)
    assert int((dsm.crown_id == 1).sum()) >= 1  # all_touched catches sub-pixel-offset small crown

    # vector_engine._inputs cache key must invalidate when building heights file updates
    from verdance.heights.enrich import heights_cache_path
    from verdance.optional.visibility import vector_engine

    cfg = _make_minimal_cfg(tmp_path)
    db = Path(cfg.output.base_dir) / "database"
    db.mkdir(parents=True)
    gpd.GeoDataFrame({"building_id": ["b1"]}, geometry=[box(0, 0, 10, 10)], crs="EPSG:32630").to_parquet(
        db / "buildings.parquet"
    )
    pd.DataFrame({"building_id": ["b1"], "LAD": ["D1"], "OA": ["U1"]}).to_parquet(
        db / "census_buildings_overlay.parquet"
    )
    hp = heights_cache_path(cfg)
    pd.DataFrame({"building_id": ["b1"], "building_height": [6.0], "height_source": ["default"]}).to_parquet(hp)
    vector_engine._INPUTS.clear()
    first = vector_engine._inputs(cfg, db / "census_buildings_overlay.parquet")
    assert first.height[0] == pytest.approx(6.0)
    # Rewrite heights with a different height value (different file size/mtime)
    pd.DataFrame(
        {"building_id": ["b1", "b2"], "building_height": [18.0, 9.0], "height_source": ["lidar", "lidar"]}
    ).to_parquet(hp)
    second = vector_engine._inputs(cfg, db / "census_buildings_overlay.parquet")
    assert second.height[0] == pytest.approx(18.0)
    vector_engine._INPUTS.clear()


# ---------------------------------------------------------------------------
# M10 & L7: docs, example config, release workflow
# ---------------------------------------------------------------------------
def test_m10_and_l7_generic_yaml_docs_and_release_workflow(warnings_during):
    """M10 & L7: generic.yaml loads with zero warnings; docs & release workflow fixes are in place."""
    from verdance.assess.accuracy import wilson_interval
    from verdance.config.loader import load_config

    root = Path(__file__).resolve().parents[1]
    load_config(root / "examples" / "generic.yaml")
    assert warnings_during == []

    modules_md = (root / "docs" / "modules.md").read_text()
    assert "data.building_use_col" not in modules_md
    assert "columns.building_use_col" in modules_md
    assert "verdance --process Merge" not in modules_md
    assert "verdance run -c config.yaml -p Merge --fail_on_partial" in modules_md

    assess_md = (root / "docs" / "assessment.md").read_text()
    lo, _ = wilson_interval(40, 40)
    assert f"{100 * lo:.1f}" in assess_md  # 91.2

    release_yml = (root / ".github" / "workflows" / "release.yml").read_text()
    assert '[ -z "$CFF_DATE" ]' in release_yml
