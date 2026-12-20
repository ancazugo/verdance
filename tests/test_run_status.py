"""Corroborating a module's recorded run against the outputs it describes."""

from pathlib import Path

import pytest

from verdance.utils.manifest import FAILED, INCOMPLETE, MEASURED, read_module_status, write_run_manifest
from verdance.utils.run_status import region_evidence, region_output_path


def _finished(tmp_path, process, codes, *, buffer=None, query_method=None, failed=()):
    """Write a manifest recording `codes` as finished, and return its status."""
    extra = {"geo_level": "LAD22CD"}
    if buffer is not None:
        extra["buffer"] = buffer
    if query_method is not None:
        extra["query_method"] = query_method
    write_run_manifest(
        tmp_path, process,
        attempted=list(codes) + list(failed),
        succeeded=list(codes), failed=list(failed),
        extra=extra,
    )
    return read_module_status(tmp_path, f"{buffer}m" if buffer is not None else None)


def _write_output(tmp_path, process, geo_code, buffer=None, content="building_id,tree_count\n1,4\n"):
    path = region_output_path(tmp_path, process, geo_code, buffer)
    path.write_text(content)
    return path


# --- output paths ---


def test_output_path_matches_each_module(tmp_path):
    assert region_output_path(tmp_path, "T300", "A").name == "T300_A.csv"
    assert region_output_path(tmp_path, "T30", "A").name == "T30_A.csv"
    assert region_output_path(tmp_path, "Tree_count", "A").name == "Tree_count_A.csv"
    assert region_output_path(tmp_path, "T3", "A", 50).name == "T3_A_50m.csv"
    assert region_output_path(tmp_path, "T30_buildings", "A", 50).name == "T30_buildings_A_50m.csv"
    assert region_output_path(tmp_path, "Visibility", "A", 50).name == "Visibility_A_50m.csv"


def test_buffered_output_path_requires_a_buffer(tmp_path):
    with pytest.raises(ValueError, match="buffer"):
        region_output_path(tmp_path, "T3", "A")


# --- corroboration ---


def test_finished_region_with_its_output_is_measured(tmp_path):
    status = _finished(tmp_path, "T300", ["A"])
    _write_output(tmp_path, "T300", "A")

    evidence = region_evidence(status, tmp_path, "T300", "A")

    assert evidence.status == MEASURED
    assert evidence.reason is None


def test_deleted_output_downgrades_a_finished_region(tmp_path):
    """The gap this module exists to close: the manifest outlives its outputs.

    Without corroboration Merge reads the absent rows of a region whose CSV was
    deleted as measured zeros, which is the under-reporting that per-region
    status is meant to prevent.
    """
    status = _finished(tmp_path, "T300", ["A"])
    # No output written at all.

    evidence = region_evidence(status, tmp_path, "T300", "A")

    assert evidence.status == INCOMPLETE
    assert evidence.may_read_absent_as_zero is False
    assert "missing" in evidence.reason


def test_truncated_output_downgrades_a_finished_region(tmp_path):
    status = _finished(tmp_path, "T300", ["A"])
    _write_output(tmp_path, "T300", "A", content="")

    evidence = region_evidence(status, tmp_path, "T300", "A")

    assert evidence.status == INCOMPLETE
    assert "empty" in evidence.reason


def test_header_only_output_is_still_measured(tmp_path):
    """A region with no buildings is recorded as failed, so a header-only file
    belongs to a region that genuinely measured nothing — not a truncated write."""
    status = _finished(tmp_path, "T300", ["A"])
    _write_output(tmp_path, "T300", "A", content="building_id,distance_euclidean\n")

    assert region_evidence(status, tmp_path, "T300", "A").status == MEASURED


def test_failed_region_keeps_its_verdict_without_an_output(tmp_path):
    """A failed region is not expected to have written anything."""
    status = _finished(tmp_path, "T300", [], failed=["B"])

    evidence = region_evidence(status, tmp_path, "T300", "B")

    assert evidence.status == FAILED
    assert evidence.may_read_absent_as_zero is False
    # A non-measured status still says why, so the evidence column is never
    # blank exactly where a reader needs it.
    assert "recorded this region as failed" in evidence.reason


def test_unattempted_region_stays_incomplete(tmp_path):
    status = _finished(tmp_path, "T300", ["A"])

    assert region_evidence(status, tmp_path, "T300", "Z").status == INCOMPLETE


# --- whether an absent row may be read as zero ---


def test_rdd_run_may_read_an_absent_building_as_zero(tmp_path):
    """Only the rdd join omits buildings with no tree in range."""
    status = _finished(tmp_path, "T3", ["A"], buffer=50, query_method="rdd")
    _write_output(tmp_path, "T3", "A", 50)

    evidence = region_evidence(status, tmp_path, "T3", "A", 50)

    assert evidence.status == MEASURED
    assert evidence.may_read_absent_as_zero is True


def test_sql_run_may_not_read_an_absent_building_as_zero(tmp_path):
    """sql writes every building with tree_count = 0, so an absent one is a bug.

    Zero-filling it would invent a measurement for a building whose identifier
    failed to join.
    """
    status = _finished(tmp_path, "T3", ["A"], buffer=50, query_method="sql")
    _write_output(tmp_path, "T3", "A", 50)

    evidence = region_evidence(status, tmp_path, "T3", "A", 50)

    assert evidence.status == MEASURED
    assert evidence.may_read_absent_as_zero is False


def test_unrecorded_query_method_may_not_zero_fill(tmp_path):
    """A run from before query_method was recorded may have been sparse, but
    "may have been" is not grounds for writing a zero."""
    status = _finished(tmp_path, "T3", ["A"], buffer=50)
    _write_output(tmp_path, "T3", "A", 50)

    evidence = region_evidence(status, tmp_path, "T3", "A", 50)

    assert evidence.status == MEASURED
    assert evidence.may_read_absent_as_zero is False


def test_no_other_module_licenses_zero_filling(tmp_path):
    """None of them is known to omit a row it measured."""
    for process in ("T30", "T300"):
        status = _finished(tmp_path, process, ["A"], query_method="rdd")
        _write_output(tmp_path, process, "A")

        assert region_evidence(status, tmp_path, process, "A").may_read_absent_as_zero is False


def test_tree_count_always_licenses_zero_filling(tmp_path):
    """`count_trees_rdd` joins inner-join by construction, so a unit holding no
    tree is absent from the output rather than written as a zero — and unlike
    T3 there is no query_method that would write one. Without this, every unit
    Tree_count found no tree in read as unmeasured."""
    status = _finished(tmp_path, "Tree_count", ["A"], query_method=None)
    _write_output(tmp_path, "Tree_count", "A")

    assert region_evidence(status, tmp_path, "Tree_count", "A").may_read_absent_as_zero is True


def test_tree_count_licenses_nothing_for_a_region_whose_output_has_gone(tmp_path):
    """The manifest's word is not enough for Tree_count either."""
    status = _finished(tmp_path, "Tree_count", ["A"])

    evidence = region_evidence(status, tmp_path, "Tree_count", "A")

    assert evidence.status == INCOMPLETE
    assert evidence.may_read_absent_as_zero is False


def test_zero_fill_needs_the_output_as_well_as_the_method(tmp_path):
    """An rdd run whose CSV has gone licenses nothing."""
    status = _finished(tmp_path, "T3", ["A"], buffer=50, query_method="rdd")

    evidence = region_evidence(status, tmp_path, "T3", "A", 50)

    assert evidence.status == INCOMPLETE
    assert evidence.may_read_absent_as_zero is False


def test_unrecorded_module_licenses_nothing(tmp_path):
    """No manifest at all: every region unknown, nothing fillable."""
    from verdance.utils.manifest import UNRECORDED

    _write_output(tmp_path, "T3", "A", 50)
    evidence = region_evidence(UNRECORDED, tmp_path, "T3", "A", 50)

    assert evidence.status == INCOMPLETE
    assert evidence.may_read_absent_as_zero is False


# --- Merge's use of the licence ---


def test_merge_warns_when_zero_filling_is_unlicensed(tmp_path):
    """Merge must notice that it is filling absent counts it cannot vouch for."""
    from verdance.merge import warn_on_unlicensed_zero_fill

    t3 = tmp_path / "T3"
    t3.mkdir()
    _finished(t3, "T3", ["A"], buffer=50, query_method="sql")
    _finished(t3, "T3", ["A"], buffer=100, query_method="rdd")

    unlicensed = warn_on_unlicensed_zero_fill(tmp_path, [50, 100])

    # sql writes every building, so an absent one is a mismatch, not a zero.
    assert unlicensed == [50]


def test_merge_warns_for_a_module_with_no_manifest(tmp_path):
    from verdance.merge import warn_on_unlicensed_zero_fill

    (tmp_path / "T3").mkdir()

    assert warn_on_unlicensed_zero_fill(tmp_path, [50]) == [50]


def test_a_float_geo_code_finds_the_file_the_module_wrote():
    """`status_for` normalises a code; the output path has to agree.

    Census codes arrive as float64 whenever the overlay carries numeric codes
    and any one of them is null, so a finished region was looked for at
    `T300_1001.0.csv` while the module had written `T300_1001.csv` — and the
    region was reported as one whose output had gone.
    """
    assert region_output_path(Path("/tmp/x"), "T300", 1001.0).name == "T300_1001.csv"
    assert region_output_path(Path("/tmp/x"), "T3", 1001.0, 50).name == "T3_1001_50m.csv"
