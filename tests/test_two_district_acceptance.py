"""Plan item 1's acceptance: a failed district stays in the city, and in the denominator.

The first end-to-end test of `merge.process_data`. Everything before it drove
the merge functions one view at a time, which is how several defects of the
row-set flip survived their own tests: the per-metric flag mask wiped the wrong
module's flag through 506 passing tests, because no test put both metrics in one
frame, and nothing checked that `process_data` wires the per-building tables
into the duplicate check at all.

The plan states the acceptance as an invariant rather than a value: in a
two-district fixture, separately fail T3 and T300 in one district, and *both
runs retain the same eligible buildings*, with `pass + fail + unknown` equal to
eligible for every criterion. That is the property the flip exists to establish,
and it is the one an aggregate percentage cannot show you — a district that
vanishes from the numerator and the denominator together still reports a
plausible rate.
"""

import pandas as pd
import pytest

pyspark = pytest.importorskip("pyspark")
gpd = pytest.importorskip("geopandas")
from shapely.geometry import Point, box

from verdance.merge import process_data
from verdance.utils.manifest import write_run_manifest
from verdance.utils.run_status import region_output_path

# D1 holds b1 and b2, D2 holds b3 and b4. b2 is the surveyed building with no
# trees near it: a measured zero, which must read as a failure and never as an
# unknown, or "no trees here" and "we did not look" collapse into one answer.
DISTRICTS = {"D1": ["b1", "b2"], "D2": ["b3", "b4"]}
BUILDINGS = [b for bs in DISTRICTS.values() for b in bs]
TREES_50M = {"b1": 5, "b2": 0, "b3": 5, "b4": 5}
CRITERIA = ["meets_3", "meets_30", "meets_300"]


def _cfg(base):
    from verdance.config.schema import ColumnMapping, DataPaths, OutputPaths, VerdanceConfig

    return VerdanceConfig(
        study_area_name="acceptance", crs="EPSG:32632",
        data=DataPaths("b", "p", "a", "r", "c"),
        columns=ColumnMapping(geo_levels=["district"]),
        output=OutputPaths(str(base)),
    )


def _write_run(base, process, *, succeeded, failed=(), buffer=None, query_method=None):
    """A module's manifest plus the per-region CSVs it would have left behind.

    Only the finished regions get a CSV, because that is the state on disk that
    `run_status.region_evidence` corroborates the manifest against: a region
    recorded as finished whose output is gone is not evidence of anything.
    """
    directory = base / process
    directory.mkdir(parents=True, exist_ok=True)
    extra = {"geo_level": "district"}
    if query_method is not None:
        extra["query_method"] = query_method
    if buffer is not None:
        extra["buffer"] = buffer
    write_run_manifest(
        directory, process,
        attempted=list(succeeded) + list(failed),
        succeeded=list(succeeded), failed=list(failed), extra=extra,
    )
    for code in succeeded:
        region_output_path(directory, process, code, buffer).write_text("building_id,value\n1,1\n")


def _city(base, *, t3_failed=(), t300_failed=(), stale_values=False):
    """Write the consolidated parquets and manifests for a two-district city.

    A module that failed on a district leaves no CSV for it, so its rows are
    absent from the consolidated parquet. Writing the full parquet and only
    flipping the manifest would test half the problem: the point is that a
    building with no measurement keeps its row regardless.

    `stale_values` writes the failed district's rows anyway, which is the state
    a succeeded-then-retried-and-failed region actually leaves on disk:
    `merge_output_csv` consolidates whatever CSVs it finds, so the earlier run's
    values survive into the parquet under a manifest that records the failure.
    That is the only arrangement in which the status mask does any work — with
    the rows absent the value is null and `evaluate_rule` nulls the flag on its
    own, so a fixture without this case cannot tell the two apart.
    """
    db = base / "database"
    db.mkdir(parents=True, exist_ok=True)

    t3_districts = [d for d in DISTRICTS if d not in t3_failed]
    t300_districts = [d for d in DISTRICTS if d not in t300_failed]
    if stale_values:
        t3_districts, t300_districts = list(DISTRICTS), list(DISTRICTS)
    t3_ids = [b for d in t3_districts for b in DISTRICTS[d]]
    t300_ids = [b for d in t300_districts for b in DISTRICTS[d]]

    gpd.GeoDataFrame(
        {"district": list(DISTRICTS)},
        geometry=[box(0, 0, 10, 10), box(10, 0, 20, 10)], crs="EPSG:32632",
    ).to_parquet(db / "census_boundaries.parquet")
    gpd.GeoDataFrame(
        {"building_id": BUILDINGS},
        geometry=[Point(1 + 5 * i, 1) for i in range(len(BUILDINGS))], crs="EPSG:32632",
    ).to_parquet(db / "buildings.parquet")
    pd.DataFrame({
        "building_id": BUILDINGS,
        "district": [d for d, bs in DISTRICTS.items() for _ in bs],
    }).to_parquet(db / "census_buildings_overlay.parquet")

    pd.DataFrame({
        "building_id": t3_ids, "tree_count_50m": [TREES_50M[b] for b in t3_ids],
    }).to_parquet(db / "T3_50m.parquet")
    pd.DataFrame({
        "building_id": t300_ids,
        "distance_euclidean": [100.0] * len(t300_ids),
        "distance_manhattan": [150.0] * len(t300_ids),
    }).to_parquet(db / "T300.parquet")
    pd.DataFrame({
        "district": list(DISTRICTS), "canopy_cover": [40.0, 40.0], "total_pixels": [100, 100],
    }).to_parquet(db / "T30.parquet")
    pd.DataFrame({
        "district": list(DISTRICTS), "tree_count": [10, 10],
    }).to_parquet(db / "Tree_count.parquet")

    _write_run(base, "T3", succeeded=[d for d in DISTRICTS if d not in t3_failed],
               failed=list(t3_failed), buffer=50, query_method="sql")
    _write_run(base, "T300", succeeded=[d for d in DISTRICTS if d not in t300_failed],
               failed=list(t300_failed))
    _write_run(base, "T30", succeeded=list(DISTRICTS))
    _write_run(base, "Tree_count", succeeded=list(DISTRICTS))


def _run(spark, base):
    process_data(spark, _cfg(base), "district", "district", [50], rule_t3_buffer=50)
    return pd.read_parquet(base / "database" / "T3_30_300_buildings.parquet").set_index("building_id")


def _counts(out, flag):
    """pass / fail / unknown for one criterion."""
    col = out[flag]
    return int((col == True).sum()), int((col == False).sum()), int(col.isna().sum())  # noqa: E712


@pytest.mark.parametrize("scenario,failed", [
    ("clean", {}),
    ("t3_fails_d1", {"t3_failed": ["D1"]}),
    ("t300_fails_d2", {"t300_failed": ["D2"]}),
])
def test_every_eligible_building_survives_a_failed_district(spark, tmp_path, scenario, failed):
    """The plan's first clause: both runs retain the same eligible buildings.

    Before the row-set flip the per-building table started `FROM t300`, so the
    two buildings of a district T300 failed on were simply not in the output.
    Nothing was wrong with the rows that remained, which is what made it hard to
    see: the district left the numerator and the denominator together and the
    published rate stayed plausible.
    """
    base = tmp_path / scenario
    _city(base, **failed)
    out = _run(spark, base)

    assert sorted(out.index) == BUILDINGS, f"{scenario} lost a building from the city"
    assert len(out) == len(BUILDINGS), f"{scenario} multiplied a row"


@pytest.mark.parametrize("scenario,failed", [
    ("clean", {}),
    ("t3_fails_d1", {"t3_failed": ["D1"]}),
    ("t300_fails_d2", {"t300_failed": ["D2"]}),
])
def test_pass_fail_and_unknown_account_for_every_building(spark, tmp_path, scenario, failed):
    """The plan's arithmetic clause, per criterion and for the combined rule.

    A building must land in exactly one of the three. The flip's whole purpose
    is that the third bucket exists and is populated rather than being folded
    into `fail` (a null distance read as "no park within 300 m") or disappearing
    with its row.
    """
    base = tmp_path / scenario
    _city(base, **failed)
    out = _run(spark, base)
    eligible = len(BUILDINGS)

    for flag in [*CRITERIA, "meets_3_30_300"]:
        passed, failed_n, unknown = _counts(out, flag)
        assert passed + failed_n + unknown == eligible, (
            f"{scenario}: {flag} accounts for {passed + failed_n + unknown} of {eligible} buildings"
        )


def test_a_surveyed_building_with_no_trees_still_fails(spark, tmp_path):
    """The plan's distinguishing case, and the reason the licence exists.

    b2 was surveyed and has no tree within 50 m. That is a measurement, so it is
    a failure. It must not become an unknown now that unknowns are available,
    and it must not be confused with b1's district failing.
    """
    base = tmp_path / "zero"
    _city(base)
    out = _run(spark, base)

    assert out.loc["b2", "tree_count_50m"] == 0
    assert out.loc["b2", "meets_3"] is False or out.loc["b2", "meets_3"] == False  # noqa: E712
    assert not pd.isna(out.loc["b2", "meets_3"]), "a measured zero is a failure, not an unknown"
    assert out.loc["b2", "t3_status"] == "measured"


def test_a_failed_district_is_unknown_and_its_neighbour_is_not(spark, tmp_path):
    """The failure must be scoped to the district that had it.

    Both halves matter. D1's buildings go unknown for the criterion T3 failed
    on, and D2's stay measured — a failure that spread would be as wrong as one
    that vanished, and would also satisfy the arithmetic above.
    """
    base = tmp_path / "scoped"
    _city(base, t3_failed=["D1"])
    out = _run(spark, base)

    for b in DISTRICTS["D1"]:
        assert pd.isna(out.loc[b, "meets_3"]), f"{b} is in the district T3 failed on"
        assert pd.isna(out.loc[b, "meets_3_30_300"])
        assert out.loc[b, "t3_status"] == "failed"
        # Not zero. The run used the default `sql` join, which writes every
        # building, so an absent row is a join mismatch or a failure — never a
        # surveyed zero. Fabricating one here would make D1 look like a district
        # with no trees, which is the second of the two failures the flip was
        # for, and it would survive the flag mask untouched.
        assert pd.isna(out.loc[b, "tree_count_50m"]), f"{b} has no measurement, not a zero"
    for b in DISTRICTS["D2"]:
        assert out.loc[b, "meets_3"] == True, f"{b} is in the district T3 finished"  # noqa: E712
        assert out.loc[b, "t3_status"] == "measured"
    # The criteria that did run are unaffected in both districts.
    assert out["meets_300"].notna().all(), "T3's failure is not T300's"
    assert out["meets_30"].notna().all()


def test_a_successful_retry_restores_a_clean_run(spark, tmp_path):
    """The plan's last clause, and the one that would catch a sticky failure.

    A region that failed and was retried successfully must leave no trace: the
    manifest merges the retry over the failure, the CSV reappears, and the
    output has to match a city that never failed. `_merge_with_previous` keeps
    the earlier record, so a retry that did not clear the failed entry would
    publish unknowns forever.
    """
    clean = tmp_path / "clean"
    _city(clean)
    expected = _run(spark, clean)

    retried = tmp_path / "retried"
    _city(retried, t3_failed=["D1"])
    after_failure = _run(spark, retried)
    assert after_failure.loc["b1", "t3_status"] == "failed", "the failure must be real first"

    _city(retried)  # the retry: full parquet, manifest records D1 as finished
    after_retry = _run(spark, retried)

    shared = [c for c in expected.columns if c in after_retry.columns]
    pd.testing.assert_frame_equal(
        after_retry[shared].sort_index(), expected[shared].sort_index(),
        check_dtype=False,
    )


def test_a_stale_value_from_a_superseded_run_publishes_no_flag(spark, tmp_path):
    """The case the status mask exists for, and the only one that exercises it.

    D1 finished once, was retried, and the retry failed. Its CSV is still on
    disk, so `merge_output_csv` consolidates the earlier values into the parquet
    and the buildings arrive with a tree count — a real measurement from a run
    the manifest no longer stands behind. The value being present is exactly why
    nulling the flag has to come from the status: `evaluate_rule` has no reason
    to doubt a 5.

    The stale `tree_count_50m` is still published beside the nulled flag. That
    is the recorded `merge_output_csv` follow-up, asserted here so the day it is
    fixed this test says so rather than silently passing.
    """
    base = tmp_path / "stale"
    _city(base, t3_failed=["D1"], stale_values=True)
    out = _run(spark, base)

    assert sorted(out.index) == BUILDINGS
    for b in DISTRICTS["D1"]:
        assert out.loc[b, "t3_status"] == "failed"
        assert not pd.isna(out.loc[b, "tree_count_50m"]), "the stale value is what makes this case"
        assert pd.isna(out.loc[b, "meets_3"]), "a superseded run does not publish a flag"
        assert pd.isna(out.loc[b, "meets_3_30_300"])
    for b in DISTRICTS["D2"]:
        assert out.loc[b, "meets_3"] == True  # noqa: E712

    for flag in [*CRITERIA, "meets_3_30_300"]:
        passed, failed_n, unknown = _counts(out, flag)
        assert passed + failed_n + unknown == len(BUILDINGS)
