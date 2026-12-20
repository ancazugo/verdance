"""SQL literal escaping (quotes in census codes) and per-module run manifests."""


import json
import threading

import numpy as np
import pandas as pd
import pytest

from verdance.utils.data_processing import sql_str
from verdance.utils.manifest import (
    FAILED,
    INCOMPLETE,
    MEASURED,
    UNRECORDED,
    BUFFERED_PROCESSES,
    manifest_path,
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


def test_malformed_failed_list_does_not_vouch_for_the_region(tmp_path):
    """A corrupt `failed` field must not promote a failed region to MEASURED.

    Regression: `codes()` used to return an empty set for an unparseable field.
    For `failed` that failed *open* — the codes stayed in `succeeded`, so
    status_for returned MEASURED and licensed zero-filling for a region that had
    actually failed. An unparseable manifest must prove nothing at all.
    """
    (tmp_path / "_manifest.json").write_text(
        json.dumps({"process": "T3", "n_failed": 1, "succeeded": ["A", "B"], "failed": "B", "attempted": ["A", "B"]})
    )
    status = read_module_status(tmp_path)

    assert status.recorded is False
    assert status.status_for("B") == INCOMPLETE
    assert status.completed("B") is False
    # The region that really did succeed is not trusted either: one bad field
    # makes the whole file unusable, which is the safe reading.
    assert status.completed("A") is False


def test_malformed_succeeded_list_is_also_distrusted(tmp_path):
    """The same rule in the direction that already failed safe."""
    (tmp_path / "_manifest.json").write_text(
        json.dumps({"process": "t3", "succeeded": "A", "failed": [], "attempted": ["A"]})
    )
    status = read_module_status(tmp_path)

    assert status.recorded is False
    assert status.status_for("A") == INCOMPLETE


def test_failed_as_a_mapping_is_distrusted(tmp_path):
    """A plausible future schema change (failed -> {code: reason}) must not fail open."""
    (tmp_path / "_manifest.json").write_text(
        json.dumps({"process": "t3", "succeeded": ["A", "B"], "failed": {"B": "OOM"}, "attempted": ["A", "B"]})
    )
    status = read_module_status(tmp_path)

    assert status.recorded is False
    assert status.completed("B") is False


def test_non_scalar_code_entries_are_distrusted(tmp_path):
    (tmp_path / "_manifest.json").write_text(
        json.dumps({"process": "t3", "succeeded": ["A", {"code": "B"}], "failed": [], "attempted": ["A", "B"]})
    )
    assert read_module_status(tmp_path).recorded is False


def test_count_disagreeing_with_its_list_is_distrusted(tmp_path):
    """A truncated list is detectable only by its count; nothing else catches it."""
    (tmp_path / "_manifest.json").write_text(
        json.dumps({"process": "t3", "n_failed": 2, "succeeded": ["A"], "failed": [], "attempted": ["A", "B", "C"]})
    )
    status = read_module_status(tmp_path)

    assert status.recorded is False
    assert status.completed("A") is False


def test_duplicate_codes_do_not_distrust_a_valid_manifest(tmp_path):
    """The count check compares raw list length, so a repeated code is tolerated."""
    (tmp_path / "_manifest.json").write_text(
        json.dumps({"process": "t3", "n_succeeded": 3, "n_failed": 0, "n_attempted": 3,
                    "succeeded": ["A", "A", "B"], "failed": [], "attempted": ["A", "A", "B"]})
    )
    status = read_module_status(tmp_path)

    assert status.recorded is True
    assert status.status_for("A") == MEASURED
    assert status.status_for("B") == MEASURED


def test_empty_dict_manifest_fails_closed(tmp_path):
    """A manifest with no keys at all vouches for nothing."""
    (tmp_path / "_manifest.json").write_text(json.dumps({}))
    status = read_module_status(tmp_path)

    assert status.completed("A") is False
    assert status.status_for("A") == INCOMPLETE


# --- variant keying, float codes, and concurrent merges ---


def test_buffers_do_not_overwrite_each_others_manifests(tmp_path):
    """The multi-buffer clobber: one file per directory vouched for every buffer.

    T3 writes every buffer's CSVs into one directory. With a single
    `_manifest.json`, a later `--buffer 100` run that succeeded erased the
    record of `--buffer 50` failing the same region, and Merge then zero-filled
    that region's 50 m tree counts as a measured zero.
    """
    write_run_manifest(
        tmp_path, "T3", attempted=["A", "B"], succeeded=["A"], failed=["B"],
        extra={"geo_level": "LAD22CD", "sub_geo_level": "OA21CD", "buffer": 50},
    )
    write_run_manifest(
        tmp_path, "T3", attempted=["A", "B"], succeeded=["A", "B"], failed=[],
        extra={"geo_level": "LAD22CD", "sub_geo_level": "OA21CD", "buffer": 100},
    )

    assert manifest_path(tmp_path, "50m").exists()
    assert manifest_path(tmp_path, "100m").exists()

    at_50 = read_module_status(tmp_path, "50m")
    at_100 = read_module_status(tmp_path, "100m")

    assert at_50.status_for("B") == FAILED
    assert at_50.completed("B") is False
    assert at_100.status_for("B") == MEASURED


def test_legacy_manifest_answers_only_for_its_own_buffer(tmp_path):
    """An unsuffixed manifest from before variant keying is read only for its buffer."""
    legacy = manifest_path(tmp_path)
    legacy.write_text(json.dumps({
        "process": "T3", "buffer": 50, "n_attempted": 2, "n_succeeded": 1, "n_failed": 1,
        "attempted": ["A", "B"], "succeeded": ["A"], "failed": ["B"],
    }))

    assert read_module_status(tmp_path, "50m").status_for("A") == MEASURED
    # It says nothing about 100 m — trusting it there is the original bug.
    assert read_module_status(tmp_path, "100m").recorded is False
    assert read_module_status(tmp_path, "100m").completed("A") is False


def test_retry_at_the_same_geo_level_still_merges(tmp_path):
    """The compatibility check must not break the resume it exists to protect."""
    write_run_manifest(
        tmp_path, "T300", attempted=["A", "B"], succeeded=["A"], failed=["B"],
        extra={"geo_level": "LAD22CD"},
    )
    write_run_manifest(
        tmp_path, "T300", attempted=["B"], succeeded=["B"], failed=[],
        extra={"geo_level": "LAD22CD"}, merge_existing=True,
    )

    status = read_module_status(tmp_path)
    assert status.status_for("A") == MEASURED
    assert status.status_for("B") == MEASURED


def test_float_geo_codes_are_written_without_a_decimal_tail(tmp_path):
    """A census column with any NaN yields float64 codes; str() would write "1001.0".

    Merge reads codes as strings ("1001"), so the tail would make every lookup
    miss and report a false unknown for a region that ran perfectly.
    """
    write_run_manifest(
        tmp_path, "T3",
        attempted=[np.float64(1001.0), np.float64(1002.0)],
        succeeded=[np.float64(1001.0)], failed=[np.float64(1002.0)],
    )
    manifest = read_run_manifest(tmp_path)

    assert manifest["succeeded"] == ["1001"]
    assert manifest["failed"] == ["1002"]

    status = read_module_status(tmp_path)
    assert status.status_for("1001") == MEASURED
    assert status.status_for(1001) == MEASURED
    assert status.status_for("1002") == FAILED


def test_non_integral_floats_keep_their_value(tmp_path):
    """Only an integral float is normalised; anything else is left recognisable."""
    write_run_manifest(tmp_path, "T3", attempted=[1.5], succeeded=[1.5], failed=[])
    assert read_run_manifest(tmp_path)["succeeded"] == ["1.5"]


def test_concurrent_region_retries_do_not_lose_results(tmp_path):
    """Two per-region jobs merging at once must not erase each other.

    Atomic rename stops a torn file, not a lost update: without a lock around
    the read-modify-write, each job reads the same previous manifest and the
    second rename discards the first's result. A SLURM array of `--geo_code`
    jobs does exactly this.
    """
    write_run_manifest(tmp_path, "T3", attempted=[], succeeded=[], failed=[], extra={"geo_level": "LAD22CD"})

    codes = [f"R{i:02d}" for i in range(8)]
    barrier = threading.Barrier(len(codes))

    def retry(code: str) -> None:
        barrier.wait()  # maximise contention on the read-modify-write
        write_run_manifest(
            tmp_path, "T3", attempted=[code], succeeded=[code], failed=[],
            extra={"geo_level": "LAD22CD"}, merge_existing=True,
        )

    threads = [threading.Thread(target=retry, args=(c,)) for c in codes]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    status = read_module_status(tmp_path)
    missing = [c for c in codes if status.status_for(c) != MEASURED]
    assert not missing, f"lost {len(missing)} concurrent results: {missing}"


def test_warn_on_incomplete_runs_sees_every_buffer(tmp_path):
    """A failure at one buffer must still warn once the file is per-buffer."""
    t3 = tmp_path / "T3"
    t3.mkdir()
    write_run_manifest(t3, "T3", attempted=["A"], succeeded=["A"], failed=[], extra={"buffer": 50})
    write_run_manifest(t3, "T3", attempted=["A"], succeeded=[], failed=["A"], extra={"buffer": 100})

    assert warn_on_incomplete_runs(tmp_path, {"T3": t3}) == ["T3"]


def test_read_module_statuses_accepts_per_module_variants(tmp_path):
    t3 = tmp_path / "T3"
    t300 = tmp_path / "T300"
    t3.mkdir()
    t300.mkdir()
    write_run_manifest(t3, "T3", attempted=["A"], succeeded=[], failed=["A"], extra={"buffer": 50})
    write_run_manifest(t300, "T300", attempted=["A"], succeeded=["A"], failed=[])

    statuses = read_module_statuses({"T3": t3, "T300": t300}, variants={"T3": "50m"})

    assert statuses["T3"].status_for("A") == FAILED
    assert statuses["T300"].status_for("A") == MEASURED


# --- the variant rule as the CLI and API actually call it ---

# The six processes that share the CLI/API region loop. All of them receive
# "buffer" in `extra` (it defaults to 100), whether or not they use one.
_LOOP_PROCESSES = ("T3", "T30", "T30_buildings", "T300", "Tree_count", "Visibility")
_CLI_EXTRA = {"geo_level": "LAD22CD", "sub_geo_level": "OA21CD", "buffer": 100}


def test_unbuffered_processes_keep_the_unsuffixed_manifest(tmp_path):
    """Regression: an unused default buffer must not rename T30/T300/Tree_count's manifest.

    The variant was first derived from `extra["buffer"]` alone. The CLI and API
    pass that key for every process in their shared loop, defaulting to 100, so
    T300 wrote `_manifest_100m.json` while Merge looked for `_manifest.json` —
    every region of every unbuffered module read back as UNRECORDED. The
    process name, not the buffer, decides.
    """
    for process in ("T30", "T300", "Tree_count"):
        directory = tmp_path / process
        directory.mkdir()
        written = write_run_manifest(
            directory, process, attempted=["A"], succeeded=["A"], failed=[], extra=dict(_CLI_EXTRA),
        )

        assert written == manifest_path(directory), f"{process} wrote {written.name}"
        assert written.name == "_manifest.json"
        # And Merge, which asks for no variant, finds it.
        assert read_module_status(directory).status_for("A") == MEASURED


def test_buffered_processes_are_keyed_by_buffer(tmp_path):
    for process in ("T3", "T30_buildings", "Visibility"):
        directory = tmp_path / process
        directory.mkdir()
        written = write_run_manifest(
            directory, process, attempted=["A"], succeeded=["A"], failed=[], extra=dict(_CLI_EXTRA),
        )

        assert written.name == "_manifest_100m.json"
        assert read_module_status(directory, "100m").status_for("A") == MEASURED


def test_every_loop_process_is_classified(tmp_path):
    """BUFFERED_PROCESSES must name only processes that exist in the loop."""
    assert BUFFERED_PROCESSES <= set(_LOOP_PROCESSES)
    assert BUFFERED_PROCESSES == {"T3", "T30_buildings", "Visibility"}


# --- remaining parsing holes ---


def test_null_failed_field_does_not_vouch_for_the_region(tmp_path):
    """`"failed": null` took the "missing means empty" path and failed open."""
    (tmp_path / "_manifest.json").write_text(
        json.dumps({"process": "T3", "succeeded": ["A", "B"], "failed": None, "attempted": ["A", "B"]})
    )
    status = read_module_status(tmp_path)

    assert status.recorded is False
    assert status.completed("B") is False


def test_absent_failed_key_does_not_vouch_for_the_region(tmp_path):
    """write_run_manifest always writes all three keys; absence means a foreign file."""
    (tmp_path / "_manifest.json").write_text(json.dumps({"process": "T3", "succeeded": ["A", "B"]}))

    assert read_module_status(tmp_path).completed("B") is False


def test_non_finite_codes_are_distrusted(tmp_path):
    """json.loads parses NaN and Infinity by default; neither can name a region."""
    (tmp_path / "_manifest.json").write_text(
        '{"process": "T3", "succeeded": [NaN], "failed": [], "attempted": [NaN]}'
    )
    assert read_module_status(tmp_path).recorded is False


def test_non_integer_counts_are_distrusted(tmp_path):
    (tmp_path / "_manifest.json").write_text(
        json.dumps({"process": "T3", "n_failed": "2", "succeeded": ["A"], "failed": [], "attempted": ["A"]})
    )
    assert read_module_status(tmp_path).recorded is False


def test_float_codes_are_normalised_on_lookup_too(tmp_path):
    """The writer normalised 1001.0 to "1001"; status_for must look it up the same way."""
    write_run_manifest(tmp_path, "T3", attempted=[1001], succeeded=[1001], failed=[])
    status = read_module_status(tmp_path)

    assert status.status_for(np.float64(1001.0)) == MEASURED
    assert status.status_for(1001) == MEASURED
    assert status.status_for("1001") == MEASURED


# --- merging against a damaged or incompatible previous manifest ---


def test_merge_survives_a_null_previous_list(tmp_path):
    """`for c in None` used to raise, failing the run after every region succeeded."""
    (tmp_path / "_manifest.json").write_text(
        json.dumps({"process": "T300", "succeeded": None, "failed": [], "attempted": [], "geo_level": "LAD22CD"})
    )
    write_run_manifest(
        tmp_path, "T300", attempted=["B"], succeeded=["B"], failed=[],
        extra={"geo_level": "LAD22CD"}, merge_existing=True,
    )

    assert read_module_status(tmp_path).status_for("B") == MEASURED


def test_merge_does_not_invent_regions_from_a_string_list(tmp_path):
    """Iterating a string field would turn "AB" into regions "A" and "B"."""
    (tmp_path / "_manifest.json").write_text(
        json.dumps({"process": "T300", "succeeded": "AB", "failed": [], "attempted": "AB", "geo_level": "LAD22CD"})
    )
    write_run_manifest(
        tmp_path, "T300", attempted=["C"], succeeded=["C"], failed=[],
        extra={"geo_level": "LAD22CD"}, merge_existing=True,
    )
    status = read_module_status(tmp_path)

    assert status.status_for("C") == MEASURED
    assert status.status_for("A") == INCOMPLETE
    assert status.status_for("B") == INCOMPLETE


def test_retry_at_a_different_geo_level_raises_instead_of_wiping(tmp_path):
    """Replacing would delete the whole city's record to note one retried region."""
    write_run_manifest(
        tmp_path, "T300", attempted=["R1", "R2"], succeeded=["R1", "R2"], failed=[],
        extra={"geo_level": "RGN22CD"},
    )
    with pytest.raises(ValueError, match="geo_level"):
        write_run_manifest(
            tmp_path, "T300", attempted=["E01"], succeeded=["E01"], failed=[],
            extra={"geo_level": "LSOA21CD"}, merge_existing=True,
        )

    # The earlier run's record is intact.
    status = read_module_status(tmp_path)
    assert status.status_for("R1") == MEASURED
    assert status.status_for("R2") == MEASURED


def test_retry_under_a_changed_config_merges_but_records_the_supersession(tmp_path):
    write_run_manifest(
        tmp_path, "T300", attempted=["A"], succeeded=["A"], failed=[],
        cfg={"tree_height": 3}, extra={"geo_level": "LAD22CD"},
    )
    write_run_manifest(
        tmp_path, "T300", attempted=["B"], succeeded=["B"], failed=[],
        cfg={"tree_height": 5}, extra={"geo_level": "LAD22CD"}, merge_existing=True,
    )
    manifest = read_run_manifest(tmp_path)

    assert set(manifest["succeeded"]) == {"A", "B"}
    assert manifest["superseded_config_hash"]
    assert manifest["superseded_config_hash"] != manifest["config_hash"]


def test_legacy_manifest_is_removed_once_its_variant_is_written(tmp_path):
    """Otherwise warn_on_incomplete_runs reads both and reports a fixed failure forever."""
    legacy = manifest_path(tmp_path)
    legacy.write_text(json.dumps({
        "process": "T3", "buffer": 50, "n_attempted": 2, "n_succeeded": 1, "n_failed": 1,
        "attempted": ["A", "B"], "succeeded": ["A"], "failed": ["B"], "geo_level": "LAD22CD",
    }))

    write_run_manifest(
        tmp_path, "T3", attempted=["B"], succeeded=["B"], failed=[],
        extra={"geo_level": "LAD22CD", "buffer": 50}, merge_existing=True,
    )

    assert manifest_path(tmp_path, "50m").exists()
    assert not legacy.exists(), "superseded legacy manifest still warns about the fixed failure"
    assert warn_on_incomplete_runs(tmp_path.parent, {"T3": tmp_path}) == []
    assert read_module_status(tmp_path, "50m").status_for("B") == MEASURED


def test_legacy_manifest_for_another_buffer_is_kept(tmp_path):
    """It is the one case where the legacy file still carries unique information."""
    legacy = manifest_path(tmp_path)
    legacy.write_text(json.dumps({
        "process": "T3", "buffer": 25, "attempted": ["A"], "succeeded": ["A"], "failed": [],
    }))
    write_run_manifest(
        tmp_path, "T3", attempted=["A"], succeeded=["A"], failed=[], extra={"buffer": 50},
    )

    assert legacy.exists()


def test_module_status_carries_the_provenance_merge_needs(tmp_path):
    write_run_manifest(
        tmp_path, "T3", attempted=["A"], succeeded=["A"], failed=[], cfg={"x": 1},
        extra={"geo_level": "LAD22CD", "sub_geo_level": "OA21CD", "buffer": 50, "query_method": "rdd"},
    )
    status = read_module_status(tmp_path, "50m")

    assert status.geo_level == "LAD22CD"
    assert status.query_method == "rdd"
    assert status.config_hash
    # Absent provenance stays None rather than raising.
    assert UNRECORDED.geo_level is None
    assert UNRECORDED.query_method is None
