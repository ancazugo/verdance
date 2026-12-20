"""Merge's unit table: every unit with canopy, trees or buildings gets a row (local Spark, no Sedona)."""


import pandas as pd
import pytest

pyspark = pytest.importorskip("pyspark")

from verdance.merge import fill_unit_counts, merge_all


def _view(spark, name, df):
    spark.createDataFrame(df).createOrReplaceTempView(name)


def test_units_without_buildings_keep_canopy_and_trees(spark):
    # cells A (buildings) and B (a forest: canopy and trees, no buildings); C has nothing
    _view(spark, "boundaries", pd.DataFrame({"cell": ["A", "B", "C"]}))
    _view(spark, "t3_300_agg", pd.DataFrame({"cell": ["A"], "tree_count_50m": [4.0], "park_distance_euclidean": [120.0]}))
    _view(spark, "t30_spectral", pd.DataFrame({"cell": ["A", "B"], "canopy_cover": [12.0, 97.1]}))
    _view(spark, "tree_count_agg", pd.DataFrame({"cell": ["B"], "total_trees": [2616]}))
    _view(spark, "compliance_agg", pd.DataFrame({"cell": ["A"], "pct_meets_3_30_300": [25.0]}))

    df = merge_all(spark, "cell").toPandas().set_index("cell")
    assert sorted(df.index) == ["A", "B"]  # C has no data at all
    assert df.loc["B", "canopy_cover"] == 97.1 and df.loc["B", "total_trees"] == 2616
    assert pd.isna(df.loc["B", "pct_meets_3_30_300"]) and pd.isna(df.loc["B", "tree_count_50m"])
    assert bool(df.loc["A", "has_buildings"]) and not bool(df.loc["B", "has_buildings"])


def _unit_counts_frame():
    return pd.DataFrame({
        "cell": ["A", "B"], "tree_count_50m": [None, None], "total_trees": [None, 2616], "has_buildings": [True, False],
    })


def test_fill_unit_counts_fills_total_trees_only():
    """Tree_count omits a unit only when it holds no tree, which is a measurement.

    The per-buffer tree means are not filled here at all. That fill moved into
    `merge_t3_and_t300`, where the licence can be checked against the region the
    building is in; repeating it per unit would fill the mean of a unit whose
    region was never measured.
    """
    out = fill_unit_counts(_unit_counts_frame(), [50]).set_index("cell")
    assert "has_buildings" not in out.columns
    assert out.loc["A", "total_trees"] == 0 and out.loc["B", "total_trees"] == 2616
    assert pd.isna(out.loc["A", "tree_count_50m"]) and pd.isna(out.loc["B", "tree_count_50m"])


def _compliance_views(spark, with_visibility=True):
    _view(spark, "t3_300", pd.DataFrame({
        "building_id": ["a", "b", "c"], "tree_count_50m": [5, 3, 0], "distance_euclidean": [100.0, 100.0, 100.0],
    }))
    _view(spark, "boundaries_buildings_overlay", pd.DataFrame({"building_id": ["a", "b", "c"], "unit": ["U", "U", "U"]}))
    _view(spark, "t30", pd.DataFrame({"unit": ["U"], "canopy_cover": [40.0]}))
    if with_visibility:
        _view(spark, "visibility_50m", pd.DataFrame({
            "building_id": ["a", "b", "c"], "visible_trees": [4, 1, 0], "visible_trees_ground": [2, 0, 0],
        }))


def _cfg(tmp_path):
    from verdance.config.schema import ColumnMapping, DataPaths, VerdanceConfig, OutputPaths
    (tmp_path / "database").mkdir(exist_ok=True)
    return VerdanceConfig(study_area_name="t", crs="EPSG:32632", data=DataPaths("b", "p", "a", "r", "c"),
                         columns=ColumnMapping(geo_levels=["unit"]), output=OutputPaths(str(tmp_path)))


@pytest.mark.parametrize("metric, expected", [("proximity", [True, True, False]), ("visibility", [True, False, False])])
def test_compliance_rule_t3_metric(spark, tmp_path, metric, expected):
    from verdance.merge import compute_compliance, read_rule_metadata

    _compliance_views(spark)
    compute_compliance(spark, _cfg(tmp_path), "unit", "unit", [50], [], rule_t3_buffer=50,
                       rule_t3_metric=metric, visibility_buffers=[50])
    path = tmp_path / "database" / "T3_30_300_buildings.parquet"
    out = pd.read_parquet(path).set_index("building_id").sort_index()
    assert out["meets_3"].tolist() == expected
    assert out["meets_3_proximity"].tolist() == [True, True, False]
    assert out["meets_3_visibility"].tolist() == [True, False, False]
    assert out["visible_trees_ground_50m"].tolist() == [2, 0, 0]
    meta = read_rule_metadata(path)
    assert meta["t3_metric"] == metric
    assert meta["t3_col"] == ("visible_trees_50m" if metric == "visibility" else "tree_count_50m")
    agg = spark.table("compliance_agg").toPandas()
    assert {"pct_meets_3_proximity", "pct_meets_3_visibility", "pct_meets_3_30_300_proximity",
            "pct_meets_3_30_300_visibility"} <= set(agg.columns)
    assert out["meets_3_30_300_proximity"].tolist() == [True, True, False]  # unit canopy 40 %, parks at 100 m
    assert out["meets_3_30_300_visibility"].tolist() == [True, False, False]


def test_compliance_visibility_requires_output(spark, tmp_path):
    from verdance.merge import compute_compliance

    _compliance_views(spark, with_visibility=False)
    with pytest.raises(FileNotFoundError, match="Visibility"):
        compute_compliance(spark, _cfg(tmp_path), "unit", "unit", [50], [], rule_t3_buffer=50,
                           rule_t3_metric="visibility", visibility_buffers=[])


def test_aggregate_visibility_share_in_view(spark):
    from verdance.merge import aggregate_visibility

    _view(spark, "boundaries_buildings_overlay", pd.DataFrame({"building_id": ["a", "b", "c"], "unit": ["U", "U", "V"]}))
    _view(spark, "visibility_50m", pd.DataFrame({
        "building_id": ["a", "b", "c"], "visible_trees": [4, 1, 0], "visible_trees_ground": [2, 0, 0],
        "candidate_trees": [5, 5, 0],
    }))
    out = aggregate_visibility(spark, "unit", [50]).toPandas().set_index("unit")
    # pairs, not buildings: (4 + 1) of (5 + 5) trees nearby are in view; V has no nearby trees
    assert out.loc["U", "share_visible_50m"] == 50.0 and pd.isna(out.loc["V", "share_visible_50m"])
    assert out.loc["U", "visible_trees_50m"] == 2.5


def test_fill_unit_counts_leaves_total_trees_unknown_where_tree_count_did_not_run():
    """`merge_all`'s marker says which units Tree_count finished.

    Filling without it published a hard `total_trees = 0` for a district nobody
    had counted, beside a canopy figure that made the row look measured. The
    column is nullable `Int64` so the unknown survives to the parquet.
    """
    frame = _unit_counts_frame().assign(tree_count_measured=[False, True])

    out = fill_unit_counts(frame, [50]).set_index("cell")

    assert "tree_count_measured" not in out.columns
    assert pd.isna(out.loc["A", "total_trees"]), "a unit Tree_count never reached is unknown, not zero"
    assert out.loc["B", "total_trees"] == 2616


def test_fill_unit_counts_still_fills_a_unit_the_run_did_reach():
    """Non-vacuity: an absent unit inside a finished region is a measured zero."""
    frame = _unit_counts_frame().assign(tree_count_measured=[True, True])

    out = fill_unit_counts(frame, [50]).set_index("cell")

    assert out.loc["A", "total_trees"] == 0


def _licensed_views(spark):
    _view(spark, "boundaries", pd.DataFrame({"cell": ["A", "B"], "ward": ["W1", "W2"]}))
    _view(spark, "t3_300_agg", pd.DataFrame({"cell": ["A"], "tree_count_50m": [4.0]}))
    _view(spark, "t30_spectral", pd.DataFrame({"cell": ["A", "B"], "canopy_cover": [12.0, 97.1]}))
    _view(spark, "tree_count_agg", pd.DataFrame({"cell": ["A"], "total_trees": [12]}))
    _view(spark, "compliance_agg", pd.DataFrame({"cell": ["A"], "pct_meets_3_30_300": [25.0]}))


def test_merge_all_marks_only_the_units_tree_count_reached(spark):
    """The marker is an aggregate over `boundaries`, not a selected column:
    Tree_count's geo level can be finer than the merge's, and selecting it would
    multiply the unit rows."""
    from verdance.merge import ZeroFillLicence

    _licensed_views(spark)

    df = merge_all(spark, "cell", tree_licence=ZeroFillLicence("ward", frozenset({"W1"}))).toPandas()

    assert len(df) == 2, "one row per unit, whatever level the licence is at"
    marked = df.set_index("cell")["tree_count_measured"]
    assert bool(marked["A"]) and not bool(marked["B"])


def test_merge_all_marks_every_unit_without_a_tree_count_manifest(spark):
    """None means "nothing recorded", which is where the fill falls back to what
    it did before manifests existed."""
    _licensed_views(spark)

    df = merge_all(spark, "cell", tree_licence=None).toPandas().set_index("cell")

    assert bool(df.loc["A", "tree_count_measured"]) and bool(df.loc["B", "tree_count_measured"])


def test_merge_all_does_not_mark_a_unit_whose_sub_unit_failed(spark):
    """A unit is measured only if every part of it was.

    `MAX(CASE WHEN ...)` is a logical OR, so a cell containing one finished ward
    and one failed ward counted as measured, and `total_trees` was published as
    0 with the failed ward's trees never counted. The earlier test of this
    marker used a one-to-one ward map, where MAX and MIN agree.
    """
    from verdance.merge import ZeroFillLicence

    # Cell A spans two wards; Tree_count finished W1 and failed W2.
    _view(spark, "boundaries", pd.DataFrame({
        "cell": ["A", "A", "B"], "ward": ["W1", "W2", "W3"],
    }))
    _view(spark, "t3_300_agg", pd.DataFrame({"cell": ["A"], "tree_count_50m": [4.0]}))
    _view(spark, "t30_spectral", pd.DataFrame({"cell": ["A", "B"], "canopy_cover": [12.0, 97.1]}))
    _view(spark, "tree_count_agg", pd.DataFrame({"cell": ["B"], "total_trees": [7]}))
    _view(spark, "compliance_agg", pd.DataFrame({"cell": ["A"], "pct_meets_3_30_300": [25.0]}))

    df = merge_all(
        spark, "cell", tree_licence=ZeroFillLicence("ward", frozenset({"W1", "W3"})),
    ).toPandas().set_index("cell")

    assert len(df) == 2, "still one row per unit"
    assert not bool(df.loc["A", "tree_count_measured"]), "W2 failed, so A's total is not a measured zero"
    assert bool(df.loc["B", "tree_count_measured"]), "B's only ward finished"
