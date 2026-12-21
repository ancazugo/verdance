"""Per-criterion status and evidence columns on the per-building output.

The value alone cannot say whether it may be read as an observation: a zero can
be a measurement, a filled placeholder, or a building whose identifier failed to
join, and all three look the same in the column.
"""

import pandas as pd

from verdance.merge import CriterionSource, attach_criterion_status
from verdance.utils.manifest import FAILED, INCOMPLETE, MEASURED, UNREACHABLE, write_run_manifest
from verdance.utils.run_status import (
    ACCESS_OFF_NETWORK,
    BUILDING_OFF_NETWORK,
    NO_ACCESS_IN_RANGE,
    NO_ROUTE,
    ROUTED,
    region_output_path,
)


def _run(base, process, *, geo_level="LAD22CD", succeeded=(), failed=(), buffer=None,
         query_method=None, with_outputs=True):
    """Record a run for `process` and write the per-region CSVs it claims."""
    directory = base / process
    directory.mkdir(parents=True, exist_ok=True)
    extra = {"geo_level": geo_level}
    if buffer is not None:
        extra["buffer"] = buffer
    if query_method is not None:
        extra["query_method"] = query_method
    write_run_manifest(
        directory, process,
        attempted=list(succeeded) + list(failed), succeeded=list(succeeded), failed=list(failed),
        extra=extra,
    )
    if with_outputs:
        for code in succeeded:
            region_output_path(directory, process, code, buffer).write_text("building_id,value\n1,1\n")
    return directory


def _buildings(codes, values, level="LAD22CD"):
    return pd.DataFrame({
        "building_id": [f"b{i}" for i in range(len(codes))],
        level: list(codes),
        "distance_euclidean": list(values),
    })


_T300 = [CriterionSource("t300", "T300", None, "distance_euclidean")]


def test_measured_region_with_a_value(tmp_path):
    _run(tmp_path, "T300", succeeded=["A"])
    out = attach_criterion_status(_buildings(["A"], [120.0]), tmp_path, _T300)

    assert out.loc[0, "t300_status"] == MEASURED
    assert out.loc[0, "t300_evidence"] is None


def test_failed_region(tmp_path):
    _run(tmp_path, "T300", succeeded=[], failed=["B"])
    out = attach_criterion_status(_buildings(["B"], [None]), tmp_path, _T300)

    assert out.loc[0, "t300_status"] == FAILED


def test_region_the_run_never_touched(tmp_path):
    _run(tmp_path, "T300", succeeded=["A"])
    out = attach_criterion_status(_buildings(["Z"], [None]), tmp_path, _T300)

    assert out.loc[0, "t300_status"] == INCOMPLETE
    assert "did not attempt" in out.loc[0, "t300_evidence"]


def test_finished_region_whose_output_has_gone(tmp_path):
    """The manifest outlives its outputs; the building must not read as measured."""
    _run(tmp_path, "T300", succeeded=["A"], with_outputs=False)
    out = attach_criterion_status(_buildings(["A"], [120.0]), tmp_path, _T300)

    assert out.loc[0, "t300_status"] == INCOMPLETE
    assert "missing" in out.loc[0, "t300_evidence"]


def test_no_park_within_a_wide_enough_buffer_is_unreachable(tmp_path):
    """The distinction the plan asks for: a documented absence, not an unknown."""
    _run(tmp_path, "T300", succeeded=["A"])
    out = attach_criterion_status(
        _buildings(["A"], [None]), tmp_path, _T300, null_distance_fails=True,
    )

    assert out.loc[0, "t300_status"] == UNREACHABLE
    assert "300" in out.loc[0, "t300_evidence"]


def test_no_distance_on_a_narrow_search_is_merely_unknown(tmp_path):
    """Below 300 m the search cannot settle whether a park exists."""
    _run(tmp_path, "T300", succeeded=["A"])
    out = attach_criterion_status(
        _buildings(["A"], [None]), tmp_path, _T300, null_distance_fails=False,
    )

    assert out.loc[0, "t300_status"] == INCOMPLETE


# --- T300: which missing walks are a finding about the city ---


def _routed(codes, values, statuses, level="LAD22CD"):
    df = _buildings(codes, values, level)
    df["route_status"] = list(statuses)
    return df


def test_only_no_access_in_range_licenses_reading_a_null_distance_as_a_failure(tmp_path):
    """A null distance has four causes and only one of them is about the city.

    Before T300 recorded the reason, all four read as `unreachable`, so
    `meets_300` came out False for a building whose walk simply could not be
    measured — a published non-compliance the run never established.
    """
    _run(tmp_path, "T300", succeeded=["A"])
    out = attach_criterion_status(
        _routed(["A"] * 4, [None] * 4,
                [NO_ACCESS_IN_RANGE, BUILDING_OFF_NETWORK, ACCESS_OFF_NETWORK, NO_ROUTE]),
        tmp_path, _T300, null_distance_fails=True,
    )

    assert out.loc[0, "t300_status"] == UNREACHABLE
    assert "300" in out.loc[0, "t300_evidence"]
    for row in (1, 2, 3):
        assert out.loc[row, "t300_status"] == INCOMPLETE, out.loc[row].to_dict()
        assert "could not establish a walk" in out.loc[row, "t300_evidence"]
    assert ACCESS_OFF_NETWORK in out.loc[2, "t300_evidence"]


def test_a_routed_building_with_a_distance_is_still_measured(tmp_path):
    _run(tmp_path, "T300", succeeded=["A"])
    out = attach_criterion_status(
        _routed(["A"], [120.0], [ROUTED]), tmp_path, _T300, null_distance_fails=True,
    )
    assert out.loc[0, "t300_status"] == MEASURED


def test_a_t300_output_without_a_route_status_keeps_the_old_reading(tmp_path):
    """A legacy CSV cannot say why, and guessing would be worse than the old answer."""
    _run(tmp_path, "T300", succeeded=["A"])
    out = attach_criterion_status(
        _buildings(["A"], [None]), tmp_path, _T300, null_distance_fails=True,
    )
    assert out.loc[0, "t300_status"] == UNREACHABLE


# --- T3: whether an absent building is a measured zero ---


def _t3_frame(codes, counts):
    return pd.DataFrame({
        "building_id": [f"b{i}" for i in range(len(codes))],
        "LAD22CD": list(codes),
        "tree_count_50m": list(counts),
    })


_T3 = [CriterionSource("t3", "T3", 50, "tree_count_50m")]


def test_absent_building_under_sql_is_an_identifier_mismatch(tmp_path):
    """sql writes every building, so an absent one was never matched, not measured."""
    _run(tmp_path, "T3", succeeded=["A"], buffer=50, query_method="sql")
    out = attach_criterion_status(_t3_frame(["A"], [None]), tmp_path, _T3)

    assert out.loc[0, "t3_status"] == INCOMPLETE
    assert "identifier mismatch" in out.loc[0, "t3_evidence"]


def test_absent_building_under_rdd_is_a_measured_zero(tmp_path):
    """rdd omits buildings with no tree in range, so absence is the measurement."""
    _run(tmp_path, "T3", succeeded=["A"], buffer=50, query_method="rdd")
    out = attach_criterion_status(_t3_frame(["A"], [None]), tmp_path, _T3)

    assert out.loc[0, "t3_status"] == MEASURED
    assert out.loc[0, "t3_evidence"] is None


def test_absent_building_with_no_recorded_join_is_unknown(tmp_path):
    _run(tmp_path, "T3", succeeded=["A"], buffer=50)
    out = attach_criterion_status(_t3_frame(["A"], [None]), tmp_path, _T3)

    assert out.loc[0, "t3_status"] == INCOMPLETE
    assert "did not record which join" in out.loc[0, "t3_evidence"]


def test_present_count_is_measured_whatever_the_join(tmp_path):
    _run(tmp_path, "T3", succeeded=["A"], buffer=50, query_method="sql")
    out = attach_criterion_status(_t3_frame(["A"], [0]), tmp_path, _T3)

    # A zero that is actually in the output is a measurement.
    assert out.loc[0, "t3_status"] == MEASURED


def test_missing_criterion_output_says_so(tmp_path):
    """evaluate_rule leaves the flag null; the status explains the null."""
    out = attach_criterion_status(
        _t3_frame(["A"], [None]), tmp_path,
        [CriterionSource("t3", "T3", 50, None)],
    )

    assert out.loc[0, "t3_status"] == INCOMPLETE
    assert "no T3 output" in out.loc[0, "t3_evidence"]


# --- modules that ran at another geography ---


def test_status_is_keyed_by_the_level_the_module_ran_at(tmp_path):
    """T300 at region level, Merge aggregating at district: the codes differ.

    Looking a district code up in a region-keyed manifest would report every
    region as unattempted, so the manifest's own geo_level decides the column.
    """
    _run(tmp_path, "T300", geo_level="RGN22CD", succeeded=["R1"], failed=["R2"])
    df = pd.DataFrame({
        "building_id": ["b0", "b1"],
        "LAD22CD": ["E06000001", "E06000002"],
        "RGN22CD": ["R1", "R2"],
        "distance_euclidean": [120.0, None],
    })

    out = attach_criterion_status(df, tmp_path, _T300)

    assert out.loc[0, "t300_status"] == MEASURED
    assert out.loc[1, "t300_status"] == FAILED


def test_unknown_recorded_level_is_reported_not_guessed(tmp_path):
    """A manifest keyed by a column this output does not carry proves nothing."""
    _run(tmp_path, "T300", geo_level="WARD22CD", succeeded=["W1"])
    out = attach_criterion_status(_buildings(["A"], [120.0]), tmp_path, _T300)

    assert out.loc[0, "t300_status"] == INCOMPLETE
    assert "not a column" in out.loc[0, "t300_evidence"]


def test_a_module_with_no_manifest_is_unknown_not_guessed(tmp_path):
    """A pre-manifest run records no geography, so no code can be looked up.

    The frame still carries string columns a lookup could be keyed by, and
    keying it by one of those would dress a guess up as evidence: every verdict
    would read as `measured` or `incomplete` according to which column happened
    to be picked. Being unable to say is the honest answer.
    """
    (tmp_path / "T300").mkdir(parents=True)
    df = _buildings(["A"], [120.0])
    df["map_use"] = ["residential"]
    out = attach_criterion_status(df, tmp_path, _T300)

    assert out.loc[0, "t300_status"] == INCOMPLETE
    assert "no run manifest recording which geography" in out.loc[0, "t300_evidence"]
