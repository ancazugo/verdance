"""Published numbers that were wrong with nothing marking them, each measured before it was fixed.

- a region that failed on its latest run still contributed its earlier CSV;
- CSVs written by two versions were read by position, so columns shifted;
- a unit counted in part published the partial sum as its `total_trees`;
- every building without an identifier collapsed into one row, then none;
- crowns of no recorded height were dropped and the cover called measured;
- the map drew a zero wherever a module had left a file.
"""

import geopandas as gpd
import pandas as pd
import pytest
from loguru import logger
from shapely.geometry import box

from verdance.config.schema import ColumnMapping, DataPaths, OutputPaths, VerdanceConfig
from verdance.merge import (
    ZeroFillLicence,
    evaluate_rule,
    fill_unit_counts,
    mark_partial_canopy,
    merge_all,
    merge_output_csv,
    tree_count_licence,
)
from verdance.pipeline import _build_overlay
from verdance.t30 import get_canopy_cover_vector, heightless_share
from verdance.utils.canopy import split_by_height, with_coverage_bounds
from verdance.utils.data_processing import assign_missing_building_ids, normalise_building_ids
from verdance.utils.manifest import write_run_manifest
from verdance.viz.catalog import _zero_fill_codes

CRS = "EPSG:32632"


@pytest.fixture
def warnings():
    captured = []
    handle = logger.add(captured.append, level="WARNING", format="{message}")
    yield captured
    logger.remove(handle)


def _cfg(base):
    return VerdanceConfig(
        study_area_name="x", crs=CRS, data=DataPaths("b", "p", "a", "r", "c"),
        columns=ColumnMapping(geo_levels=["district"]), output=OutputPaths(str(base)),
    )


def _module(base, process, files, succeeded=(), failed=(), **extra):
    (base / "database").mkdir(exist_ok=True)
    d = base / process
    d.mkdir(exist_ok=True)
    for name, text in files.items():
        (d / name).write_text(text)
    if succeeded or failed:
        write_run_manifest(
            d, process, attempted=[*succeeded, *failed], succeeded=list(succeeded), failed=list(failed),
            extra={"geo_level": "district", **extra},
        )
    return d


# --------------------------------------------------------------- consolidation


def test_a_region_that_failed_since_contributes_no_values(spark, tmp_path, warnings):
    _module(tmp_path, "T300", {
        "T300_A.csv": "building_id,distance_euclidean\na,1.5\n",
        "T300_B.csv": "building_id,distance_euclidean\nb,999.5\n",
    }, succeeded=["A"], failed=["B"])
    merge_output_csv(spark, _cfg(tmp_path), [])
    out = pd.read_parquet(tmp_path / "database" / "T300.parquet")
    assert out["building_id"].tolist() == ["a"]
    assert any("T300_B.csv" in w for w in warnings)


def test_a_failure_at_one_buffer_does_not_drop_another(spark, tmp_path):
    files = {f"T3_A_{b}m.csv": f"building_id,tree_count_{b}m\na,{b}\n" for b in (50, 150)}
    _module(tmp_path, "T3", files, failed=["A"], buffer=50)
    write_run_manifest(tmp_path / "T3", "T3", attempted=["A"], succeeded=["A"], failed=[],
                       extra={"geo_level": "district", "buffer": 150})
    merge_output_csv(spark, _cfg(tmp_path), [50, 150])
    db = tmp_path / "database"
    assert len(pd.read_parquet(db / "T3_50m.parquet")) == 0
    assert pd.read_parquet(db / "T3_150m.parquet")["tree_count_150m"].tolist() == [150]


def test_a_module_that_failed_everywhere_replaces_the_previous_parquet(spark, tmp_path):
    """Skipping it would leave the last merge's values on disk, to be read as this one's."""
    _module(tmp_path, "T300", {"T300_A.csv": "building_id,distance_euclidean\na,1.5\n"}, failed=["A"])
    old = tmp_path / "database" / "T300.parquet"
    pd.DataFrame({"building_id": ["a"], "distance_euclidean": [1.5]}).to_parquet(old)
    merge_output_csv(spark, _cfg(tmp_path), [])
    out = pd.read_parquet(old)
    assert len(out) == 0 and list(out.columns) == ["building_id", "distance_euclidean"]


def test_outputs_without_a_manifest_are_all_kept(spark, tmp_path):
    _module(tmp_path, "T300", {f"T300_{c}.csv": f"building_id,distance_euclidean\n{c},1.5\n" for c in "AB"})
    merge_output_csv(spark, _cfg(tmp_path), [])
    assert len(pd.read_parquet(tmp_path / "database" / "T300.parquet")) == 2


def test_csvs_of_two_formats_are_joined_by_name(spark, tmp_path):
    """Read by position, A's 100 pixels came out as 100 m² of canopy."""
    _module(tmp_path, "T30", {
        "T30_01.csv": "district,canopy_cover,total_pixels\n01,40.0,100\n",
        "T30_02.csv": "district,canopy_cover,canopy_area_m2,total_pixels\n02,20.0,777.5,300\n",
        # nothing measured: every value blank, which alone would be inferred as text
        "T30_03.csv": "district,total_pixels,canopy_cover\n03,0,\n",
    })
    merge_output_csv(spark, _cfg(tmp_path), [])
    out = pd.read_parquet(tmp_path / "database" / "T30.parquet").set_index("district").sort_index()
    assert list(out.index) == ["01", "02", "03"], "codes keep their leading zeros"
    assert pd.isna(out.loc["01", "canopy_area_m2"]) and out.loc["02", "canopy_area_m2"] == 777.5
    assert out["total_pixels"].tolist() == [100, 300, 0]
    assert pd.api.types.is_float_dtype(out["canopy_cover"])


def test_a_geo_code_with_glob_characters_names_one_file(spark, tmp_path):
    _module(tmp_path, "T300", {
        "T300_A[1].csv": "building_id,distance_euclidean\nbracket,1.5\n",
        "T300_A1.csv": "building_id,distance_euclidean\nplain,2.5\n",
    }, succeeded=["A[1]"], failed=["A1"])
    merge_output_csv(spark, _cfg(tmp_path), [])
    assert pd.read_parquet(tmp_path / "database" / "T300.parquet")["building_id"].tolist() == ["bracket"]


# ----------------------------------------------------------------- tree totals


def _totals(spark, licence):
    def view(name, df):
        spark.createDataFrame(df).createOrReplaceTempView(name)

    # A: wards W1 (12 trees) and W2; B: ward W3 (7 trees); C: ward W4, no trees
    view("boundaries", pd.DataFrame({"cell": ["A", "A", "B", "C"], "ward": ["W1", "W2", "W3", "W4"]}))
    view("t3_300_agg", pd.DataFrame({"cell": ["A"], "tree_count_50m": [4.0]}))
    view("t30_spectral", pd.DataFrame({"cell": ["A", "B", "C"], "canopy_cover": [1.0, 2.0, 3.0]}))
    view("tree_count_agg", pd.DataFrame({"cell": ["A", "B"], "total_trees": [12, 7]}))
    view("compliance_agg", pd.DataFrame({"cell": ["A"], "pct_meets_3_30_300": [25.0]}))
    return fill_unit_counts(merge_all(spark, "cell", tree_licence=licence).toPandas(), []).set_index("cell")


def test_a_partly_counted_unit_has_no_total(spark, warnings):
    done = frozenset({"W1", "W3", "W4"})
    out = _totals(spark, ZeroFillLicence("ward", done, done))
    assert pd.isna(out.loc["A", "total_trees"]), "12 is the sum of one ward of two"
    assert out.loc["A", "total_trees_min"] == 12
    assert out["total_trees_status"].to_dict() == {"A": "incomplete", "B": "measured", "C": "measured"}
    assert out.loc["B", "total_trees"] == out.loc["B", "total_trees_min"] == 7
    assert out.loc["C", "total_trees"] == 0
    assert "tree_count_complete" not in out.columns
    assert any("1 units have trees counted in only part" in w for w in warnings)


def test_an_output_older_than_the_manifest_still_counts(spark):
    """One ward re-run writes a manifest naming only that ward; the others' counts are whole."""
    out = _totals(spark, ZeroFillLicence("ward", frozenset({"W1"}), frozenset({"W1", "W2", "W3"})))
    assert out.loc["A", "total_trees"] == 12 and out.loc["B", "total_trees"] == 7
    assert pd.isna(out.loc["C", "total_trees"]), "no output and no record is not a zero"


def test_the_licence_counts_outputs_but_not_failed_ones(tmp_path):
    d = _module(tmp_path, "Tree_count", {
        f"Tree_count_{c}.csv": f"district,tree_count\n{c},1\n" for c in ("ran", "older", "failed")
    }, succeeded=["ran"], failed=["failed"])
    (d / "Tree_count_empty.csv").write_text("")
    licence = tree_count_licence(tmp_path, {"district"})
    assert licence.codes == {"ran"} and licence.counted == {"ran", "older"}


# ---------------------------------------------------------------- building ids


def _buildings(ids, xs):
    return gpd.GeoDataFrame({"building_id": ids}, geometry=[box(x, 1, x + 1, 2) for x in xs], crs=CRS)


def test_buildings_without_an_id_stay_in_the_city(tmp_path, warnings):
    b = assign_missing_building_ids(normalise_building_ids(_buildings(["a", None, "  ", None], [1, 3, 5, 7])))
    units = gpd.GeoDataFrame({"district": ["D"]}, geometry=[box(0, 0, 10, 10)], crs=CRS)
    _build_overlay(b, units, ["district"], tmp_path / "o.parquet")
    out = pd.read_parquet(tmp_path / "o.parquet")
    assert len(out) == 4 and out["building_id"].notna().all() and out["building_id"].is_unique
    assert any("3 of 4 buildings have no building_id" in w for w in warnings)
    assert not any("fall in no" in w or "on a boundary" in w for w in warnings)


def test_a_derived_id_follows_the_footprint_not_the_row_order():
    ids = [None, "a", None]
    one = assign_missing_building_ids(_buildings(ids, [1, 3, 5]))
    two = assign_missing_building_ids(_buildings(ids[::-1], [5, 3, 1]))
    assert sorted(one["building_id"]) == sorted(two["building_id"])
    assert one["building_id"].iloc[0] == two["building_id"].iloc[2]


def test_two_unidentified_buildings_on_one_footprint_are_told_apart():
    out = assign_missing_building_ids(_buildings([None, None], [1, 1]))
    assert out["building_id"].is_unique, "a repeated id aborts the merge"


def test_an_old_cache_says_why_its_buildings_are_missing(tmp_path, warnings):
    units = gpd.GeoDataFrame({"district": ["D"]}, geometry=[box(0, 0, 10, 10)], crs=CRS)
    _build_overlay(_buildings(["a", None, None, "far"], [1, 3, 5, 50]), units, ["district"], tmp_path / "o.parquet")
    assert pd.read_parquet(tmp_path / "o.parquet")["building_id"].tolist() == ["a"]
    assert any("2 buildings have no building_id" in w and "--rebuild_cache" in w for w in warnings)
    assert any("1 of 2 buildings fall in no" in w for w in warnings), "only the one that does"


# ------------------------------------------------------------ heightless crowns


def _canopy(crowns, unit=box(0, 0, 100, 100)):
    """T30 over one 10,000 m² unit from `(polygon, height)` crowns, band 3-60 m."""
    trees = gpd.GeoDataFrame({"tree_height": [h for _, h in crowns]}, geometry=[g for g, _ in crowns], crs=CRS)
    units = gpd.GeoDataFrame({"district": ["D"]}, geometry=[unit], crs=CRS)
    known, unknown = split_by_height(trees, 3, 60)
    out = get_canopy_cover_vector(units, known, heightless_gdf=unknown)
    return out.assign(pct=heightless_share(units, trees, unknown)).iloc[0]


def test_heightless_crowns_widen_the_upper_bound_only():
    # 20 % known; 15 % heightless of which 5 % lies under a known crown; a 1 m shrub counts nowhere
    got = _canopy([(box(0, 0, 20, 100), 10.0), (box(15, 0, 30, 100), None), (box(80, 0, 100, 100), 1.0)])
    assert got["canopy_cover"] == got["canopy_cover_min"] == 20.0
    assert got["canopy_unknown_m2"] == 1000.0 and got["canopy_cover_max"] == 30.0
    assert got["pct"] == pytest.approx(33.3)


def test_a_wholly_heightless_inventory_is_not_a_treeless_unit():
    got = _canopy([(box(0, 0, 50, 100), None)])
    assert got["canopy_cover"] == 0.0 and got["canopy_cover_max"] == 50.0


def test_complete_heights_leave_the_bounds_where_they_were():
    got = _canopy([(box(0, 0, 20, 100), 10.0)])
    assert got["canopy_cover_min"] == got["canopy_cover_max"] == 20.0 and got["pct"] == 0


@pytest.mark.parametrize("known,unknown,expected", [(2000, 1500, None), (4000, 1500, True), (1000, 500, False)])
def test_meets_30_is_withheld_only_where_the_heights_could_change_it(known, unknown, expected):
    df = with_coverage_bounds(pd.DataFrame({
        "building_id": ["b"], "canopy_cover": [known / 100], "canopy_area_m2": [known],
        "canopy_unknown_m2": [float(unknown)], "observed_area_m2": [10000], "eligible_area_m2": [10000],
        "tree_count_50m": [5], "distance_euclidean": [10.0], "t30_status": ["measured"], "t30_evidence": [None],
    }))
    out = mark_partial_canopy(evaluate_rule(
        df, "tree_count_50m", "canopy_cover", "distance_euclidean",
        canopy_bounds=("canopy_cover_min", "canopy_cover_max"),
    )).iloc[0]
    if expected is None:
        assert pd.isna(out["meets_30"]) and out["t30_status"] == "incomplete"
        assert "no recorded height cover a further 1500.0 m²" in out["t30_evidence"]
    else:
        assert out["meets_30"] == expected and out["t30_status"] == "measured"


def test_building_buffers_bound_heightless_crowns_too(spark):
    from verdance.t30_buildings import get_canopy_cover_buildings_vector

    try:
        spark.sql("SELECT ST_Area(ST_GeomFromWKT('POINT(0 0)'))").collect()
    except Exception:
        pytest.skip("needs Sedona")
    buffers = gpd.GeoDataFrame({"building_id": ["b", "c"]}, geometry=[box(0, 0, 100, 100), box(500, 0, 600, 100)])
    spark.createDataFrame(buffers).createOrReplaceTempView("buildings_buffers_z")
    crowns = [(box(0, 0, 20, 100), 10.0), (box(15, 0, 30, 100), None)]
    for subset, cover, unknown in ((crowns, 20.0, 1000.0), (crowns[1:], 0.0, 1500.0)):
        trees = gpd.GeoDataFrame({"tree_height": [h for _, h in subset]}, geometry=[g for g, _ in subset], crs=CRS)
        out = get_canopy_cover_buildings_vector(spark, "z", trees, 3, 60).set_index("building_id")
        assert out.loc["b", "canopy_cover"] == pytest.approx(cover)
        assert out.loc["b", "canopy_unknown_m2"] == pytest.approx(unknown)
        assert out.loc["b", "canopy_cover_max"] == pytest.approx(cover + unknown / 100)
        assert out.loc["c", "canopy_unknown_m2"] == 0 and out.loc["c", "canopy_cover_max"] == 0


# --------------------------------------------------------------------- the map


@pytest.mark.parametrize("method,expected", [("rdd", ["A"]), ("sql", [])])
def test_the_map_fills_only_what_merge_would(tmp_path, method, expected):
    files = {f"T3_{c}_50m.csv": "building_id,tree_count_50m\nx,1\n" for c in "AB"}
    d = _module(tmp_path, "T3", files, succeeded=["A"], failed=["B"], buffer=50, query_method=method)
    assert _zero_fill_codes(d, "T3", 50) == expected


def test_the_map_does_not_draw_a_failed_district_as_treeless(tmp_path):
    files = {f"Tree_count_{c}.csv": "district,tree_count\nx,1\n" for c in "AB"}
    d = _module(tmp_path, "Tree_count", files)
    assert _zero_fill_codes(d, "Tree_count") == ["A", "B"], "no manifest: as Merge does"
    _module(tmp_path, "Tree_count", {}, succeeded=["A"], failed=["B"])
    assert _zero_fill_codes(d, "Tree_count") == ["A"]
