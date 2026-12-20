"""SQL literal escaping (quotes in census codes) and per-module run manifests."""


import json

import pandas as pd

from verdance.utils.data_processing import sql_str
from verdance.utils.manifest import (
    FAILED,
    INCOMPLETE,
    MEASURED,
    read_module_status,
    read_module_statuses,
    read_run_manifest,
    warn_on_incomplete_runs,
    write_run_manifest,
)


def test_sql_str_escapes_quotes_and_backslashes():
    assert sql_str("E01000001") == "'E01000001'"
    assert sql_str("King's Cross") == r"'King\'s Cross'"
    assert sql_str(123) == "'123'"
    assert sql_str("a\\b") == r"'a\\b'"
    # no raw single quote survives unescaped (would break/inject the query)
    assert "'" not in sql_str("L'Hospitalet")[1:-1].replace("\\'", "")


def test_write_and_read_manifest(tmp_path):
    path = write_run_manifest(
        tmp_path, "T3", attempted=["A", "B", "C"], succeeded=["A", "C"], failed=["B"],
        duration_s=1.23, extra={"geo_level": "LAD"},
    )
    assert path.name == "_manifest.json"
    manifest = read_run_manifest(tmp_path)
    assert manifest["process"] == "T3"
    assert manifest["n_attempted"] == 3
    assert manifest["n_failed"] == 1
    assert manifest["failed"] == ["B"]
    assert manifest["geo_level"] == "LAD"
    assert manifest["duration_s"] == 1.23


def test_manifest_stringifies_numeric_codes(tmp_path):
    write_run_manifest(tmp_path, "T30", attempted=[1, 2], succeeded=[1, 2], failed=[])
    assert read_run_manifest(tmp_path)["succeeded"] == ["1", "2"]


def test_read_manifest_absent_returns_none(tmp_path):
    assert read_run_manifest(tmp_path) is None


def test_warn_on_incomplete_runs_flags_failures(tmp_path):
    good, bad = tmp_path / "T30", tmp_path / "T3"
    write_run_manifest(good, "T30", attempted=["A"], succeeded=["A"], failed=[])
    write_run_manifest(bad, "T3", attempted=["A", "B"], succeeded=["A"], failed=["B"])
    incomplete = warn_on_incomplete_runs(tmp_path, {"T30": good, "T3": bad, "T300": tmp_path / "missing"})
    assert incomplete == ["T3"]


def test_sql_str_round_trips_through_spark(spark):
    # a code with an apostrophe must filter correctly, not raise a parse error
    spark.createDataFrame(
        pd.DataFrame({"geo": ["L'Hospitalet", "Barcelona", "King's Lynn"], "n": [1, 2, 3]})
    ).createOrReplaceTempView("places")
    for code, expected in [("L'Hospitalet", 1), ("King's Lynn", 3), ("Barcelona", 2)]:
        rows = spark.sql(f"SELECT n FROM places WHERE geo = {sql_str(code)}").collect()
        assert [r["n"] for r in rows] == [expected]


# --- per-region processing status (plan item 1) ---


def test_module_status_distinguishes_finished_failed_and_never_attempted(tmp_path):
    write_run_manifest(
        tmp_path, "t300",
        attempted=["A", "B", "C"], succeeded=["A", "B"], failed=["C"],
    )
    status = read_module_status(tmp_path)

    assert status.recorded is True
    assert status.status_for("A") == MEASURED
    assert status.status_for("C") == FAILED
    # Never mentioned by the run at all: unknown, not measured.
    assert status.status_for("Z") == INCOMPLETE
    assert status.completed("A") is True
    assert status.completed("C") is False
    assert status.completed("Z") is False


def test_missing_manifest_means_unknown_not_complete(tmp_path):
    """A module that never wrote a manifest must not license zero-filling.

    This is the case the plan singles out: sparse historical outputs may only be
    zero-filled where the region is known to have completed.
    """
    status = read_module_status(tmp_path)

    assert status.recorded is False
    assert status.status_for("A") == INCOMPLETE
    assert status.completed("A") is False


def test_empty_manifest_is_recorded_but_completes_nothing(tmp_path):
    """An empty manifest is a fact (the module attempted nothing), unlike a missing one."""
    write_run_manifest(tmp_path, "t3", attempted=[], succeeded=[], failed=[])
    status = read_module_status(tmp_path)

    assert status.recorded is True
    assert status.status_for("A") == INCOMPLETE


def test_attempted_but_unresolved_region_is_incomplete(tmp_path):
    """A run killed after logging the attempt leaves a code in neither list."""
    write_run_manifest(tmp_path, "t30", attempted=["A", "B"], succeeded=["A"], failed=[])
    status = read_module_status(tmp_path)

    assert status.status_for("A") == MEASURED
    assert status.status_for("B") == INCOMPLETE
    assert "B" in status.attempted


def test_contradictory_manifest_resolves_to_failed(tmp_path):
    """A code recorded as both succeeded and failed takes the safer reading."""
    write_run_manifest(tmp_path, "t3", attempted=["A"], succeeded=["A"], failed=["A"])
    status = read_module_status(tmp_path)

    assert status.status_for("A") == FAILED
    assert status.completed("A") is False


def test_numeric_geo_codes_round_trip(tmp_path):
    """Census codes are stringified into the manifest, so lookups must match either way."""
    write_run_manifest(tmp_path, "t3", attempted=[1001, 1002], succeeded=[1001], failed=[1002])
    status = read_module_status(tmp_path)

    assert status.status_for(1001) == MEASURED
    assert status.status_for("1001") == MEASURED
    assert status.status_for(1002) == FAILED


def test_read_module_statuses_keeps_modules_independent(tmp_path):
    """One module failing a region must not change another module's verdict on it."""
    t3_dir, t300_dir = tmp_path / "t3", tmp_path / "t300"
    t3_dir.mkdir()
    t300_dir.mkdir()
    write_run_manifest(t3_dir, "t3", attempted=["A", "B"], succeeded=["A", "B"], failed=[])
    write_run_manifest(t300_dir, "t300", attempted=["A", "B"], succeeded=["A"], failed=["B"])

    statuses = read_module_statuses({"T3": t3_dir, "T300": t300_dir})

    assert statuses["T3"].status_for("B") == MEASURED
    assert statuses["T300"].status_for("B") == FAILED


def test_malformed_manifest_lists_are_ignored_not_trusted(tmp_path):
    """A non-list `succeeded` must not crash, and must not vouch for any region.

    Covers the guard in read_module_status: a hand-edited or truncated manifest
    degrades to "nothing is known", never to a silent measured zero.
    """
    (tmp_path / "_manifest.json").write_text(
        json.dumps({"process": "t3", "succeeded": "A", "failed": None, "attempted": ["A"]})
    )
    status = read_module_status(tmp_path)

    # Recorded, because the file exists and parsed — but it proves nothing.
    assert status.recorded is True
    assert status.succeeded == frozenset()
    assert status.status_for("A") == INCOMPLETE
    assert status.completed("A") is False
