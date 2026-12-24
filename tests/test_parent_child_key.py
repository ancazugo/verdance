"""A sub-level code identifies its unit only within its parent.

Plan item 2's first clause, with the fixture the plan specifies: two districts
that both have a `Ward 01`, one with 10 % canopy and the other with 60 %.

Measured on this repo before the fix, both districts reported **35 %** — the
mean of the two wards — and both reported 55 trees, their sum. That is the
shape of the defect worth naming: not a crash and not an implausible number,
but the same wrong number in both units, arrived at by averaging a measurement
with a stranger's. Nothing downstream could have noticed.
"""

import pandas as pd
import pytest
from loguru import logger

pyspark = pytest.importorskip("pyspark")

from verdance import merge
from verdance.merge import aggregate_t30, aggregate_tree_count, merge_t30_and_spectral
from verdance.utils.data_processing import with_parent_code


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


def _boundaries(spark):
    """Two districts, each with a ward coded `Ward 01` and a ward of its own."""
    _view(spark, "boundaries", pd.DataFrame({
        "district": ["D1", "D1", "D2", "D2"],
        "ward": ["Ward 01", "Ward 02", "Ward 01", "Ward 03"],
    }))


def _t30(spark, *, with_parent):
    rows = pd.DataFrame({
        "district": ["D1", "D1", "D2", "D2"],
        "ward": ["Ward 01", "Ward 02", "Ward 01", "Ward 03"],
        "canopy_cover": [10.0, 10.0, 60.0, 60.0],
        "total_pixels": [100, 100, 100, 100],
    })
    _view(spark, "t30", rows if with_parent else rows.drop(columns=["district"]))


def test_a_ward_code_shared_by_two_districts_stays_in_its_own(spark):
    """The plan's fixture. 10 % district reads 10 %, 60 % district reads 60 %."""
    _boundaries(spark)
    _t30(spark, with_parent=True)

    out = aggregate_t30(spark, "district", "ward").toPandas().set_index("district")

    assert len(out) == 2, "a shared ward code must not multiply the district rows"
    assert out.loc["D1", "canopy_cover"] == 10.0
    assert out.loc["D2", "canopy_cover"] == 60.0


def test_tree_counts_are_not_summed_across_a_shared_ward_code(spark):
    """The same collision in Tree_count, where it shows up as a sum rather than a mean."""
    _boundaries(spark)
    _view(spark, "tree_count", pd.DataFrame({
        "district": ["D1", "D1", "D2", "D2"],
        "ward": ["Ward 01", "Ward 02", "Ward 01", "Ward 03"],
        "tree_count": [5, 5, 50, 50],
    }))

    out = aggregate_tree_count(spark, "district", "ward").toPandas().set_index("district")

    assert out.loc["D1", "total_trees"] == 10
    assert out.loc["D2", "total_trees"] == 100


def test_spectral_indices_are_not_averaged_across_a_shared_ward_code(spark):
    """And in Spectral, which rolls up the same way."""
    _boundaries(spark)
    _t30(spark, with_parent=True)
    aggregate_t30(spark, "district", "ward")
    _view(spark, "spectral", pd.DataFrame({
        "district": ["D1", "D1", "D2", "D2"],
        "ward": ["Ward 01", "Ward 02", "Ward 01", "Ward 03"],
        "ndvi": [0.2, 0.2, 0.8, 0.8],
    }))

    out = merge_t30_and_spectral(spark, "district", "ward", True).toPandas().set_index("district")

    assert out.loc["D1", "ndvi"] == 0.2
    assert out.loc["D2", "ndvi"] == 0.8


def test_an_output_without_a_parent_column_still_works_and_says_so(spark):
    """A table written before the parent code was recorded must not break.

    The lookup through `boundaries` is all a child code supports, so the
    fallback stays — but a halved canopy figure that nothing warned about is
    worse than a noisy one, so the warning names the table and the reason.
    """
    _boundaries(spark)
    _t30(spark, with_parent=False)
    # The warning fires once per (table, geo_level) so a city of forty regions
    # does not log it forty times. That makes it order-dependent in a test
    # session, so clear the record rather than relying on being first.
    merge._PARENT_KEY_WARNED.discard(("t30", "district"))

    out, warnings = _warnings_during(lambda: aggregate_t30(spark, "district", "ward").toPandas())

    assert any("t30 carries no district column" in w for w in warnings), warnings
    assert any("counted in each of them" in w for w in warnings), warnings
    # The old, wrong answer, recorded deliberately: this is what a legacy output
    # can still produce, which is the reason the warning exists.
    assert set(out["district"]) == {"D1", "D2"}


def test_the_parent_code_is_recorded_once_and_only_where_it_is_needed(spark):
    """`with_parent_code`, the convention the three modules share."""
    df = pd.DataFrame({"ward": ["Ward 01"], "canopy_cover": [10.0]})

    out = with_parent_code(df, "district", "D1", "ward")
    assert list(out.columns) == ["district", "ward", "canopy_cover"], "parent then child"
    assert out["district"].tolist() == ["D1"]

    # A module whose geo_level is its sub_geo_level already has the code.
    same = with_parent_code(df.rename(columns={"ward": "district"}), "district", "D1", "district")
    assert list(same.columns) == ["district", "canopy_cover"]

    # Idempotent, so a re-run or a module that already set it does not double up.
    assert list(with_parent_code(out, "district", "D1", "ward").columns) == list(out.columns)
    assert df.columns.tolist() == ["ward", "canopy_cover"], "the input frame is not mutated"


def test_a_building_in_no_unit_is_reported_rather_than_quietly_dropped(tmp_path):
    """A building the overlay cannot place leaves the city, and every denominator with it.

    `_build_overlay` joins `how="inner"`, so a footprint outside the boundary
    file is not in the overlay — and the overlay is what plan item 1 made the
    row set come from. The building is then missing from the per-building table
    and from `eligible_buildings`, which is exactly the silent-denominator fault
    item 1 fixed, arriving one step earlier than any of its machinery can see.
    """
    gpd = pytest.importorskip("geopandas")
    from shapely.geometry import Point, box

    from verdance.pipeline import _build_overlay

    buildings = gpd.GeoDataFrame(
        {"building_id": ["inside", "outside"]},
        geometry=[Point(1, 1), Point(99, 99)], crs="EPSG:32632",
    )
    boundaries = gpd.GeoDataFrame(
        {"district": ["D1"]}, geometry=[box(0, 0, 10, 10)], crs="EPSG:32632",
    )

    out = tmp_path / "overlay.parquet"
    _, warnings = _warnings_during(lambda: _build_overlay(buildings, boundaries, ["district"], out))

    assert any("fall in no district area" in w for w in warnings), warnings
    assert any("in no denominator" in w for w in warnings), warnings
    placed = pd.read_parquet(out)
    assert placed["building_id"].tolist() == ["inside"]


def test_a_building_on_a_shared_boundary_is_assigned_once_and_reported(tmp_path):
    """One assignment is the invariant; which one is arbitrary, so say how often.

    `intersects` keeps a point lying exactly on the edge two units share, and it
    matches both. Merge needs exactly one row per building, so the dedupe stays
    — but it picks the first match, and a study where that share is large is
    one whose unit assignment is partly a coin toss.
    """
    gpd = pytest.importorskip("geopandas")
    from shapely.geometry import Point, box

    from verdance.pipeline import _build_overlay

    buildings = gpd.GeoDataFrame(
        {"building_id": ["on_the_line"]},
        geometry=[Point(10, 5)], crs="EPSG:32632",  # exactly on the shared edge
    )
    boundaries = gpd.GeoDataFrame(
        {"district": ["D1", "D2"]},
        geometry=[box(0, 0, 10, 10), box(10, 0, 20, 10)], crs="EPSG:32632",
    )

    out = tmp_path / "overlay.parquet"
    _, warnings = _warnings_during(lambda: _build_overlay(buildings, boundaries, ["district"], out))

    assert any("lie on a boundary between two district areas" in w for w in warnings), warnings
    placed = pd.read_parquet(out)
    assert len(placed) == 1, "Merge requires exactly one unit per building"
    assert placed.loc[0, "district"] in {"D1", "D2"}
