"""The per-building row set comes from the overlay, not from T300's output.

Starting `FROM t300` made the table describe the run rather than the city: a
region T300 failed on contributed no rows, so its buildings left the
per-building output and the denominator of every percentage over it, silently.
"""

import pandas as pd
import pytest
from loguru import logger

pyspark = pytest.importorskip("pyspark")

from verdance.merge import ZeroFillLicence, merge_t3_and_t300


def _view(spark, name, df):
    spark.createDataFrame(df).createOrReplaceTempView(name)


def _warnings_during(fn):
    """loguru does not propagate to caplog, so capture its sink directly."""
    captured = []
    sink = logger.add(captured.append, level="WARNING", format="{message}")
    try:
        result = fn()
    finally:
        logger.remove(sink)
    return result, [str(m) for m in captured]


def _views(spark, *, t300_ids=("a", "b"), t3_ids=("a", "b"), overlay_ids=("a", "b", "c"),
           t300_extra=None, building_cols=None):
    """Three buildings in the overlay; T300 and T3 cover only some of them."""
    overlay = pd.DataFrame({"building_id": list(overlay_ids), "unit": ["U"] * len(overlay_ids)})
    _view(spark, "boundaries_buildings_overlay", overlay)
    t300 = pd.DataFrame({
        "building_id": list(t300_ids),
        "distance_euclidean": [100.0 + i for i in range(len(t300_ids))],
        "distance_manhattan": [150.0 + i for i in range(len(t300_ids))],
    })
    if t300_extra is not None:
        t300 = t300.assign(**t300_extra)
    _view(spark, "t300", t300)
    _view(spark, "t3_50m", pd.DataFrame({
        "building_id": list(t3_ids), "tree_count_50m": [5 for _ in t3_ids],
    }))
    _view(spark, "buildings", pd.DataFrame({
        "building_id": list(overlay_ids), **(building_cols or {}),
    }))


def test_a_building_t300_never_reached_still_has_a_row(spark):
    """The whole point: `c` is in the city, so it is in the table."""
    _views(spark)
    out = merge_t3_and_t300(spark, [50]).toPandas().set_index("building_id").sort_index()

    assert sorted(out.index) == ["a", "b", "c"]
    assert pd.isna(out.loc["c", "distance_euclidean"])
    assert out.loc["a", "distance_euclidean"] == 100.0


def test_the_overlay_leads_so_rows_are_never_multiplied(spark):
    _views(spark)
    out = merge_t3_and_t300(spark, [50]).toPandas()

    assert len(out) == 3
    assert out["building_id"].is_unique


def test_an_unreached_building_keeps_its_unit_code(spark):
    """Without a unit code it could not count in any denominator."""
    _views(spark)
    out = merge_t3_and_t300(spark, [50]).toPandas().set_index("building_id")

    assert out.loc["c", "unit"] == "U"


def test_the_unit_code_comes_from_the_overlay_not_from_t300(spark):
    """In DGGS mode T300's own output carries the cell column.

    Taking it from there left it null for any building T300 did not reach,
    which would then aggregate into a null unit instead of its own.
    """
    _views(spark, t300_extra={"unit": ["U", "U"]})
    out = merge_t3_and_t300(spark, [50]).toPandas().set_index("building_id")

    assert list(out.columns).count("unit") == 1
    assert out.loc["c", "unit"] == "U"


def test_tree_counts_are_not_filled_without_a_licence(spark):
    """Default: a building absent from T3 is an unknown, not a measured zero."""
    _views(spark, t3_ids=("a",))
    out = merge_t3_and_t300(spark, [50]).toPandas().set_index("building_id")

    assert out.loc["a", "tree_count_50m"] == 5
    assert pd.isna(out.loc["b", "tree_count_50m"]) and pd.isna(out.loc["c", "tree_count_50m"])


def test_tree_counts_are_filled_where_the_run_licenses_the_region(spark):
    _views(spark, t3_ids=("a",))
    licence = {50: ZeroFillLicence("unit", frozenset({"U"}))}
    out = merge_t3_and_t300(spark, [50], licence).toPandas().set_index("building_id")

    assert out.loc["b", "tree_count_50m"] == 0 and out.loc["c", "tree_count_50m"] == 0


def test_a_region_outside_the_licence_is_not_filled(spark):
    """The licence is per region. A run that used `rdd` still failed, or never
    attempted, some regions — and once the row set comes from the overlay those
    regions are present, so a whole-run licence would fill an unrun city with
    zeros while its status column said `incomplete`.
    """
    overlay = pd.DataFrame({"building_id": ["a", "b"], "unit": ["U", "V"]})
    _view(spark, "boundaries_buildings_overlay", overlay)
    _view(spark, "t300", pd.DataFrame({
        "building_id": ["a", "b"], "distance_euclidean": [100.0, 100.0], "distance_manhattan": [150.0, 150.0],
    }))
    _view(spark, "t3_50m", pd.DataFrame({"building_id": ["a"], "tree_count_50m": [5]}))
    _view(spark, "buildings", pd.DataFrame({"building_id": ["a", "b"]}))

    # U finished; V did not.
    licence = {50: ZeroFillLicence("unit", frozenset({"U"}))}
    out = merge_t3_and_t300(spark, [50], licence).toPandas().set_index("building_id")

    assert out.loc["a", "tree_count_50m"] == 5
    assert pd.isna(out.loc["b", "tree_count_50m"]), "V was never measured, so its absence is not a zero"


def test_building_ids_of_different_dtypes_still_join(spark):
    """The overlay keeps the buildings file's dtype; the module parquets are
    forced to string by `merge_output_csv`, so the comparison is usually
    `<numeric> = <string>`.

    Spark resolves that by casting the *string side* to the numeric type —
    exactly, past 2^53 (the plan reads `bid = cast(bid as bigint)`), not by
    casting both sides to double as this test's earlier version claimed. Both
    large ids below survive either way; the float case in
    `test_a_float_building_id_still_joins` is the one that does not.
    """
    _view(spark, "boundaries_buildings_overlay", pd.DataFrame({
        "building_id": [9007199254740992, 9007199254740993], "unit": ["U", "U"],
    }))
    _view(spark, "t300", pd.DataFrame({
        "building_id": ["9007199254740992", "9007199254740993"],
        "distance_euclidean": [100.0, 200.0], "distance_manhattan": [150.0, 250.0],
    }))
    _view(spark, "t3_50m", pd.DataFrame({"building_id": ["9007199254740992"], "tree_count_50m": [5]}))
    _view(spark, "buildings", pd.DataFrame({"building_id": ["9007199254740992", "9007199254740993"]}))

    out = merge_t3_and_t300(spark, [50]).toPandas()
    assert len(out) == 2
    out = out.set_index(out["building_id"].astype(str))
    assert out.loc["9007199254740992", "distance_euclidean"] == 100.0
    assert out.loc["9007199254740993", "distance_euclidean"] == 200.0


def test_a_duplicated_building_is_rejected_and_its_table_named(spark):
    """The overlay cannot duplicate, so a repeat comes from a joined table —
    module CSVs consolidated from two different --geo_level runs, say. Those
    rows double-weight every unit average while `compute_compliance`'s DISTINCT
    collapses them, so the two published parquets would describe the same run
    differently. Merge stops and says which table is responsible.
    """
    _views(spark)
    _view(spark, "t300", pd.DataFrame({
        "building_id": ["a", "a", "b"],
        "distance_euclidean": [100.0, 100.0, 101.0], "distance_manhattan": [150.0, 150.0, 151.0],
    }))

    with pytest.raises(ValueError, match="duplicate") as excinfo:
        merge_t3_and_t300(spark, [50])

    assert "t300" in str(excinfo.value)


def test_a_null_building_id_is_not_counted_as_a_duplicate(spark):
    """`COUNT(DISTINCT col)` ignores nulls while `COUNT(*)` counts them, so the
    difference reported a lone null id as a duplicate and would now abort the
    run over it. Nulls are a different fault and only warned about."""
    from pyspark.sql.types import StringType, StructField, StructType

    _views(spark, overlay_ids=("a", "b"))
    # Built through Spark's own schema: pandas 3 renders a None in a string
    # column as the literal "NaN", which is an id, not a null.
    spark.createDataFrame(
        [("a", "U"), ("b", "U"), (None, "U")],
        StructType([StructField("building_id", StringType()), StructField("unit", StringType())]),
    ).createOrReplaceTempView("boundaries_buildings_overlay")

    df, warnings = _warnings_during(lambda: merge_t3_and_t300(spark, [50]))

    assert len(df.toPandas()) == 3
    assert any("null building_id" in w for w in warnings)


def test_optional_building_attributes_no_longer_filter_the_row_set(spark):
    """The buildings join is LEFT: as an inner join it dropped unmatched rows."""
    _views(spark, overlay_ids=("a", "b", "c"), building_cols={"map_use": ["res", "com", "res"]})
    out = merge_t3_and_t300(spark, [50]).toPandas().set_index("building_id")

    assert sorted(out.index) == ["a", "b", "c"]
    assert out.loc["c", "map_use"] == "res"


def test_a_unit_no_module_reached_gets_no_unit_row(spark):
    """Every building is in `t3_300` now, including those nothing measured.

    The unit table must not follow: a unit no module ran on would arrive with
    every average null, `merge_all` would admit it as `has_buildings`, and
    `fill_unit_counts` would publish `total_trees = 0` for a unit nothing
    measured. Counting eligible-but-unmeasured units is a column, not a row.
    """
    from verdance.merge import aggregate_t3_300_by_boundaries

    _view(spark, "boundaries_buildings_overlay", pd.DataFrame({
        "building_id": ["a", "b"], "unit": ["U", "V"],
    }))
    _view(spark, "t300", pd.DataFrame({
        "building_id": ["a"], "distance_euclidean": [100.0], "distance_manhattan": [150.0],
    }))
    _view(spark, "t3_50m", pd.DataFrame({"building_id": ["a"], "tree_count_50m": [5]}))
    _view(spark, "buildings", pd.DataFrame({"building_id": ["a", "b"]}))

    merge_t3_and_t300(spark, [50])
    agg = aggregate_t3_300_by_boundaries(spark, "unit", [50]).toPandas()

    assert agg["unit"].tolist() == ["U"], "V has a building but no measurement of any kind"


def test_a_unit_t3_reached_but_t300_did_not_keeps_its_row(spark):
    """Keyed on T300 alone, the guard above dropped a unit whose T3 run
    succeeded and whose T300 run failed — while `merge_all` still gave that unit
    a row through `t30_spectral` and `compliance_agg`. It was published with
    `pct_meets_3` computed over buildings whose `tree_count_50m` had just been
    withheld: a pass rate beside a null mean, over the same buildings.
    """
    from verdance.merge import aggregate_t3_300_by_boundaries

    _view(spark, "boundaries_buildings_overlay", pd.DataFrame({
        "building_id": ["a", "b"], "unit": ["U", "V"],
    }))
    _view(spark, "t300", pd.DataFrame({
        "building_id": ["a"], "distance_euclidean": [100.0], "distance_manhattan": [150.0],
    }))
    # T3 reached both; only T300 failed on V.
    _view(spark, "t3_50m", pd.DataFrame({"building_id": ["a", "b"], "tree_count_50m": [5, 8]}))
    _view(spark, "buildings", pd.DataFrame({"building_id": ["a", "b"]}))

    merge_t3_and_t300(spark, [50])
    agg = aggregate_t3_300_by_boundaries(spark, "unit", [50]).toPandas().set_index("unit")

    assert sorted(agg.index) == ["U", "V"], "V has a T3 measurement, so it keeps the mean it has"
    assert agg.loc["V", "tree_count_50m"] == 8.0
    assert pd.isna(agg.loc["V", "park_distance_euclidean"])


def test_a_float_building_id_still_joins(spark):
    """A buildings file with numeric ids and any null gives the overlay a
    DoubleType building_id — `dropna()` does not downcast.

    Casting both sides of the join to a string, which an earlier version of this
    work did on the strength of a 2^53 collision that Spark does not actually
    produce, compared '1001.0' against the module's '1001' and matched nothing
    whatsoever: every measurement in the city arrived null, with no status
    column saying anything was wrong, because every building was present and
    simply unmeasured. Left to Spark, the string side casts to a double and the
    two meet.
    """
    _view(spark, "boundaries_buildings_overlay", pd.DataFrame({
        "building_id": [1001.0, 1002.0], "unit": ["U", "U"],
    }))
    _view(spark, "t300", pd.DataFrame({
        "building_id": ["1001", "1002"],
        "distance_euclidean": [100.0, 200.0], "distance_manhattan": [150.0, 250.0],
    }))
    _view(spark, "t3_50m", pd.DataFrame({"building_id": ["1001"], "tree_count_50m": [5]}))
    _view(spark, "buildings", pd.DataFrame({"building_id": ["1001", "1002"], "map_use": ["res", "com"]}))

    out = merge_t3_and_t300(spark, [50]).toPandas().set_index("building_id")

    assert out.loc[1001.0, "distance_euclidean"] == 100.0
    assert out.loc[1002.0, "distance_euclidean"] == 200.0
    assert out.loc[1001.0, "tree_count_50m"] == 5
    assert out.loc[1001.0, "map_use"] == "res", "the optional-attributes join too"


def test_duplicates_in_visibility_are_rejected_too(spark):
    """`merge_t3_and_t300` never joins `visibility_<N>m` or `t30_buildings_<N>m`,
    so its own duplicate check cannot see them — and duplicates there
    double-weight `aggregate_visibility` while `compute_compliance`'s retained
    `SELECT DISTINCT` collapses the identical ones: the same split between the
    unit table and the per-building table that rejecting them removed for T3
    and T300.
    """
    from verdance.merge import reject_duplicate_building_ids

    _view(spark, "visibility_50m", pd.DataFrame({
        "building_id": ["a", "a", "b"], "visible_trees": [7, 7, 3],
    }))

    with pytest.raises(ValueError, match="more than once") as excinfo:
        reject_duplicate_building_ids(spark, ["visibility_50m"])

    assert "visibility_50m" in str(excinfo.value)


def test_clean_per_building_tables_pass_the_duplicate_check(spark):
    """Non-vacuity: the check must not refuse an ordinary run."""
    from verdance.merge import reject_duplicate_building_ids

    _view(spark, "visibility_50m", pd.DataFrame({
        "building_id": ["a", "b"], "visible_trees": [7, 3],
    }))

    reject_duplicate_building_ids(spark, ["visibility_50m"])
