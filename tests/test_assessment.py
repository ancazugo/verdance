"""Assessing a finished run against observations: estimators, protocol, span, report (plan item 7).

The accuracy estimators are checked against independently computed answers
rather than against themselves — the Wilson interval against a root-find of the
score statistic it is the closed form of, the stratified estimators against the
cases where they must reduce to a simple proportion or a sample recall.
"""

import json

import numpy as np
import pandas as pd
import pytest
from loguru import logger
from scipy.optimize import brentq

from verdance.assess import accuracy as A
from verdance.assess.components import (
    CRITERIA,
    FAIL,
    PASS,
    UNKNOWN,
    assess_criterion,
    assess_detection,
    class_population,
    combined_reference,
    cross_tab,
    flag_from_value,
    predicted_class,
    value_errors,
)
from verdance.assess.report import EvidenceRule, assess_run, evidence_verdict, render_markdown, write_report
from verdance.assess.sampling import (
    SampleDesign,
    allocate,
    draw_sample,
    frame_fingerprint,
    read_protocol,
    split_holdout,
    verify_sample,
    write_protocol,
)
from verdance.assess.sensitivity import available_settings, rate_under, sensitivity


@pytest.fixture
def warnings_during():
    """Collect loguru warnings, which do not reach pytest's caplog."""
    captured: list[str] = []
    sink = logger.add(captured.append, level="WARNING", format="{message}")
    yield captured
    logger.remove(sink)


# --------------------------------------------------------------------------
# The estimators
# --------------------------------------------------------------------------
def _score_interval(successes, n, z=A.Z95):
    """The score-test interval, found numerically — what Wilson's formula solves in closed form."""
    p_hat = successes / n
    g = lambda p, side: (p_hat - p) / (p * (1 - p) / n) ** 0.5 - side * z
    lo = brentq(lambda p: g(p, 1), 1e-12, p_hat - 1e-15) if successes > 0 else 0.0
    hi = brentq(lambda p: g(p, -1), p_hat + 1e-15, 1 - 1e-12) if successes < n else 1.0
    return lo, hi


@pytest.mark.parametrize("successes, n", [(38, 40), (17, 33), (1, 7), (0, 40), (20, 20), (123, 400)])
def test_the_wilson_interval_solves_the_score_test(successes, n):
    mine = A.wilson_interval(successes, n)
    reference = _score_interval(successes, n)
    assert mine == pytest.approx(reference, abs=1e-9)


def test_an_interval_survives_a_sample_that_agreed_on_everything():
    # The textbook p ± z·sqrt(p(1-p)/n) collapses to zero width here, which
    # would report "no errors in 40 units" as certainty.
    lo, hi = A.wilson_interval(40, 40)
    assert hi == 1.0 and 0.8 < lo < 0.95


def test_equal_weights_reduce_the_stratified_estimate_to_a_simple_proportion():
    estimate = A.stratified_proportion(
        {"pass": 30, "fail": 10}, {"pass": 50, "fail": 50}, {"pass": 500, "fail": 500}
    )
    assert estimate.value == pytest.approx(40 / 100)


def test_an_over_sampled_stratum_is_weighted_back_down():
    # Every published pass examined, one failure in eighteen: the sample's own
    # share (56.7 %) is an artefact of the design, and the estimate is not it.
    estimate = A.stratified_proportion(
        {"pass": 80, "fail": 5}, {"pass": 100, "fail": 50}, {"pass": 100, "fail": 900}
    )
    assert estimate.value == pytest.approx(0.1 * 0.8 + 0.9 * 0.1)
    assert estimate.value == pytest.approx(0.17)
    assert estimate.half_width == pytest.approx(0.0760, abs=5e-4)


def test_a_stratum_nobody_sampled_leaves_the_total_unestimated():
    estimate = A.stratified_proportion({"pass": 8}, {"pass": 10}, {"pass": 100, "fail": 900})
    assert np.isnan(estimate.value) and np.isnan(estimate.se)


def test_a_narrowed_estimate_covers_only_the_strata_that_were_sampled():
    estimate = A.stratified_proportion(
        {"pass": 8}, {"pass": 10}, {"pass": 100, "fail": 900}, require_all=False
    )
    assert estimate.value == pytest.approx(0.8)  # of the pass stratum alone


def test_a_single_unit_stratum_has_a_value_but_no_interval():
    estimate = A.stratified_proportion(
        {"pass": 8, "fail": 1}, {"pass": 10, "fail": 1}, {"pass": 100, "fail": 900}
    )
    assert estimate.value == pytest.approx(0.98)
    assert np.isnan(estimate.se) and np.isnan(estimate.half_width)


def test_proportional_allocation_makes_producers_accuracy_the_sample_recall():
    # Sampled at one in ten in both classes, the cross-tabulation is a simple
    # random sample of the city, so the weighted estimator must agree with the
    # unweighted recall exactly.
    counts = {"pass": {"pass": 45, "fail": 5}, "fail": {"pass": 10, "fail": 90}}
    estimate = A.producers_accuracy(counts, {"pass": 500, "fail": 1000}, "pass")
    assert estimate.value == pytest.approx(45 / 55)


def test_producers_accuracy_is_not_the_sample_recall_when_the_design_is_lopsided():
    # Every published pass examined and one failure in eighteen: of 85 sampled
    # buildings that really pass, 80 were found — but those five missed ones
    # stand for 90 buildings in the city, and the estimate has to say so.
    counts = {"pass": {"pass": 80, "fail": 20}, "fail": {"pass": 5, "fail": 45}}
    estimate = A.producers_accuracy(counts, {"pass": 100, "fail": 900}, "pass")
    assert estimate.value == pytest.approx(80 / (80 + 900 * 5 / 50))
    assert estimate.value == pytest.approx(0.470588, abs=1e-6)
    assert 80 / 85 == pytest.approx(0.941176, abs=1e-6)  # what the raw sample would have claimed


def test_overall_accuracy_weights_the_strata_rather_than_the_sample():
    counts = {"pass": {"pass": 45, "fail": 5}, "fail": {"pass": 10, "fail": 90}}
    estimate = A.overall_accuracy(counts, {"pass": 500, "fail": 1000})
    assert estimate.value == pytest.approx((500 / 1500) * 0.9 + (1000 / 1500) * 0.9)


def test_a_map_that_agrees_everywhere_scores_one():
    counts = {"pass": {"pass": 50}, "fail": {"fail": 50}}
    population = {"pass": 300, "fail": 700}
    assert A.overall_accuracy(counts, population).value == pytest.approx(1.0)
    assert A.producers_accuracy(counts, population, "pass").value == pytest.approx(1.0)
    assert A.users_accuracy(50, 50).value == pytest.approx(1.0)


# --------------------------------------------------------------------------
# The sampling protocol
# --------------------------------------------------------------------------
def _frame(n=300, cities=("Cambridge", "Bogota"), seed=3, prefix="b"):
    rng = np.random.default_rng(seed)
    return pd.DataFrame({
        "building_id": [f"{prefix}{i:04d}" for i in range(n)],
        "city": rng.choice(list(cities), n),
        "built_form": rng.choice(["low-rise", "high-rise", "informal"], n, p=[0.6, 0.2, 0.2]),
    })


def _design(**kwargs):
    base = dict(strata=["city", "built_form"], size=60, allocation="proportional", seed=5,
                min_per_stratum=5, created="2026-12-21")
    return SampleDesign(**{**base, **kwargs})


def test_the_same_protocol_draws_the_same_units():
    frame = _frame()
    first = draw_sample(frame, _design(), "building_id")["building_id"].tolist()
    second = draw_sample(frame, _design(), "building_id")["building_id"].tolist()
    assert first == second and len(first) == 60


def test_a_different_seed_draws_a_different_sample():
    frame = _frame()
    first = set(draw_sample(frame, _design(seed=5), "building_id")["building_id"])
    second = set(draw_sample(frame, _design(seed=6), "building_id")["building_id"])
    assert first != second


def test_adding_a_stratum_does_not_reshuffle_the_others():
    # Each stratum is seeded by its own name, so a city joining the study does
    # not silently change which buildings were drawn in the cities already in
    # it — given the same quota, which is what the sizes here hold fixed.
    frame = _frame(cities=("Cambridge", "Bogota"))
    # Amsterdam sorts *before* Cambridge, so a single shared generator would
    # consume its draw first and shift every stratum after it.
    wider = pd.concat([frame, _frame(n=120, cities=("Amsterdam",), seed=9, prefix="a")], ignore_index=True)
    before = draw_sample(frame, _design(strata=["city"], size=40, allocation="equal", min_per_stratum=20),
                         "building_id")
    after = draw_sample(wider, _design(strata=["city"], size=60, allocation="equal", min_per_stratum=20),
                        "building_id")
    kept = set(before[before["city"] == "Cambridge"]["building_id"])
    still = set(after[after["city"] == "Cambridge"]["building_id"])
    assert len(kept) == 20 and kept == still


def test_every_populated_stratum_reaches_the_floor():
    frame = _frame(n=400)
    sample = draw_sample(frame, _design(size=120, min_per_stratum=25), "building_id")
    assert (sample["stratum"].value_counts() >= 25).all()


def test_a_sample_too_small_for_its_strata_says_so(warnings_during):
    sizes = {"a": 100, "b": 100, "c": 100}
    quotas = allocate(sizes, _design(size=30, min_per_stratum=20))
    assert quotas == {"a": 20, "b": 20, "c": 20}
    assert any("cannot give" in message for message in warnings_during)


def test_equal_allocation_spreads_the_sample_evenly():
    sizes = {"big": 900, "small": 100}
    proportional = allocate(sizes, _design(size=200, allocation="proportional", min_per_stratum=10))
    equal = allocate(sizes, _design(size=200, allocation="equal", min_per_stratum=10))
    assert proportional["big"] > 3 * proportional["small"]
    assert equal["big"] == equal["small"] == 100


def test_neyman_allocation_follows_where_the_attribute_varies():
    sizes = {"mixed": 500, "uniform": 500}
    quotas = allocate(
        sizes, _design(size=200, allocation="neyman", min_per_stratum=10),
        spread={"mixed": 0.5, "uniform": 0.05},
    )
    assert quotas["mixed"] > quotas["uniform"]


def test_whole_cities_are_reserved_for_evaluation():
    frame = _frame(n=200, cities=("Cambridge", "Bogota", "Kolkata"))
    design = _design(holdout=["Kolkata"], city_column="city")
    tuning, evaluation = split_holdout(frame, design)
    assert set(evaluation["city"]) == {"Kolkata"}
    assert "Kolkata" not in set(tuning["city"])
    assert len(tuning) + len(evaluation) == len(frame)


def test_a_reserved_city_that_was_never_measured_is_reported(warnings_during):
    frame = _frame(n=100, cities=("Cambridge",))
    split_holdout(frame, _design(holdout=["Nairobi"], city_column="city"))
    assert any("Nairobi" in message for message in warnings_during)


def test_a_faithful_sample_matches_its_protocol():
    frame = _frame()
    design = _design()
    drawn = draw_sample(frame, design, "building_id")
    check = verify_sample(frame, design, drawn["building_id"], "building_id")
    assert check["matches"] and check["drawn"] == check["examined"] == 60


def test_a_sample_reshaped_after_the_fact_does_not_match():
    frame = _frame()
    design = _design()
    drawn = draw_sample(frame, design, "building_id")
    swapped = list(drawn["building_id"][:-5]) + [b for b in frame["building_id"] if b not in set(drawn["building_id"])][:5]
    check = verify_sample(frame, design, swapped, "building_id")
    assert not check["matches"]
    assert len(check["not_examined"]) == 5 and len(check["not_drawn"]) == 5


def test_verification_draws_from_the_reserved_cities_the_protocol_used():
    # The draw was made inside the held-out cities, so verifying it against the
    # whole frame would report every examined unit as one the protocol never chose.
    frame = _frame(n=240, cities=("Cambridge", "Bogota", "Kolkata"))
    design = _design(holdout=["Kolkata"], city_column="city", size=40, min_per_stratum=5)
    _, evaluation = split_holdout(frame, design)
    drawn = draw_sample(evaluation, design, "building_id")
    assert verify_sample(frame, design, drawn["building_id"], "building_id")["matches"]


def test_the_protocol_round_trips_through_its_file(tmp_path):
    frame = _frame()
    design = _design(note="first pass", holdout=["Bogota"], city_column="city")
    written = write_protocol(tmp_path / "protocol.json", design, frame_fingerprint(frame, "building_id"))
    again, fingerprint = read_protocol(tmp_path / "protocol.json")
    assert again == design
    assert fingerprint["units"] == len(frame) and fingerprint["digest"]
    assert written["written"] == "2026-12-21"


def test_the_fingerprint_follows_the_units_sampled():
    frame = _frame()
    other = frame.copy()
    other.loc[0, "building_id"] = "b9999"
    assert frame_fingerprint(frame, "building_id")["digest"] != frame_fingerprint(other, "building_id")["digest"]


@pytest.mark.parametrize("kwargs, message", [
    (dict(strata=[]), "at least one stratum"),
    (dict(allocation="whatever"), "allocation must be"),
    (dict(size=0), "positive number"),
    (dict(min_per_stratum=0), "min_per_stratum"),
    (dict(holdout=["Kolkata"], city_column=None), "city_column"),
])
def test_a_design_that_cannot_be_executed_is_refused(kwargs, message):
    with pytest.raises(ValueError, match=message):
        _design(**kwargs).validate()


def test_a_stratum_column_the_frame_lacks_is_named():
    with pytest.raises(ValueError, match="climate"):
        draw_sample(_frame(), _design(strata=["climate"]), "building_id")


# --------------------------------------------------------------------------
# Comparing a criterion with an observation
# --------------------------------------------------------------------------
def test_a_verdict_is_derived_from_the_observation_at_the_run_s_own_threshold():
    trees = flag_from_value(pd.Series([5, 3, 2, None]), CRITERIA["meets_3"])
    walks = flag_from_value(pd.Series([100.0, 300.0, 301.0, None]), CRITERIA["meets_300"])
    assert list(trees[:3]) == [True, True, False] and pd.isna(trees[3])
    assert list(walks[:3]) == [True, True, False] and pd.isna(walks[3])


def test_an_unevaluable_building_is_a_class_of_its_own():
    classes = predicted_class(pd.Series([True, False, None], dtype="boolean"))
    assert list(classes) == [PASS, FAIL, UNKNOWN]


def test_the_cross_tabulation_counts_the_unobserved_separately():
    mapped = pd.Series([PASS, PASS, FAIL, FAIL, UNKNOWN])
    reference = pd.Series([True, False, True, False, True], dtype="boolean")
    reference.iloc[1] = pd.NA
    counts = cross_tab(mapped, reference)
    assert counts[PASS] == {PASS: 1, FAIL: 0, UNKNOWN: 1}
    assert counts[FAIL] == {PASS: 1, FAIL: 1}
    assert counts[UNKNOWN] == {PASS: 1, FAIL: 0}


def test_a_criterion_the_run_never_published_is_unavailable_not_inaccurate():
    sample = pd.DataFrame({"ref_trees": [4, 1]})
    result = assess_criterion(sample, CRITERIA["meets_3"], predicted_value_col=None,
                              population={PASS: 1, FAIL: 1, UNKNOWN: 0})
    assert result["available"] is False and "meets_3" in result["reason"]


def test_an_observation_nobody_made_is_unavailable_too():
    sample = pd.DataFrame({"meets_3": pd.array([True], dtype="boolean")})
    result = assess_criterion(sample, CRITERIA["meets_3"], predicted_value_col=None,
                              population={PASS: 1, FAIL: 0, UNKNOWN: 0})
    assert result["available"] is False and "ref_trees" in result["reason"]


def test_a_biased_run_publishes_one_pass_rate_and_the_sample_corrects_it():
    # 40 buildings examined in each class. The run calls 100 of 1000 buildings
    # passing; a fifth of those really fail, and one in ten of the failures
    # really passes — so the city's pass rate is not the published 10 %.
    sample = pd.DataFrame({
        "meets_3": pd.array([True] * 40 + [False] * 40, dtype="boolean"),
        "ref_trees": [5] * 32 + [1] * 8 + [5] * 4 + [1] * 36,
    })
    result = assess_criterion(sample, CRITERIA["meets_3"], predicted_value_col=None,
                              population={PASS: 100, FAIL: 900, UNKNOWN: 0})
    assert result["published_pass_rate"] == pytest.approx(0.10)
    assert result["corrected_pass_rate"]["value"] == pytest.approx(0.1 * 0.8 + 0.9 * 0.1)
    assert result["false_pass"] == 8 and result["false_fail"] == 4
    assert result["users_accuracy_pass"]["value"] == pytest.approx(0.8)
    assert result["coverage"] == pytest.approx(1.0)


def test_measurement_error_is_reported_in_the_criterion_s_own_units():
    stats = value_errors(pd.Series([10.0, 20.0, 30.0]), pd.Series([12.0, 18.0, 33.0]))
    assert stats["n"] == 3
    assert stats["bias"] == pytest.approx((-2 + 2 - 3) / 3)
    assert stats["mae"] == pytest.approx(7 / 3)
    assert stats["rmse"] == pytest.approx(np.sqrt((4 + 4 + 9) / 3))


def test_a_disagreement_a_hair_from_the_threshold_is_counted_as_one():
    sample = pd.DataFrame({
        "meets_30": pd.array([True, True, False], dtype="boolean"),
        "canopy_cover": [31.0, 62.0, 10.0],
        "ref_canopy_pct": [29.0, 4.0, 45.0],
    })
    result = assess_criterion(sample, CRITERIA["meets_30"], predicted_value_col="canopy_cover",
                              population={PASS: 2, FAIL: 1, UNKNOWN: 0})
    near = result["near_threshold"]
    # Three disagreements: 31/29 straddles the threshold by two points; 62/4 and
    # 10/45 are nowhere near it.
    assert near["disagreements"] == 3 and near["near"] == 1
    assert near["share_near"] == pytest.approx(1 / 3)


def test_the_whole_rule_is_unknown_where_one_criterion_was_not_observed():
    sample = pd.DataFrame({
        "ref_trees": [4, 4, 1], "ref_canopy_pct": [40.0, None, 40.0], "ref_walk_m": [100.0, 100.0, 100.0],
    })
    reference = combined_reference(sample)
    assert list(reference[[0, 2]]) == [True, False] and pd.isna(reference[1])


def test_the_population_is_counted_over_the_run_not_the_sample():
    flags = pd.Series([True] * 5 + [False] * 3 + [None] * 2, dtype="boolean")
    assert class_population(flags) == {PASS: 5, FAIL: 3, UNKNOWN: 2}


def test_detection_accuracy_comes_from_the_existing_evaluator():
    detections = pd.DataFrame({"x": [0.0, 10.0, 40.0], "y": [0.0, 0.0, 0.0], "tree_height": [8.0, 6.0, 7.0]})
    reference = pd.DataFrame({"x": [0.5, 10.4], "y": [0.0, 0.0], "ref_height": [7.0, 6.0],
                              "ref_crown_spread": [6.0, 6.0]})
    scores = assess_detection(detections, reference)
    assert scores["available"] and scores["matched"] == 2 and scores["recall"] == pytest.approx(1.0)
    # The reference is a street-tree list, so the third detection is not an error.
    assert "precision" not in scores
    assert assess_detection(detections, reference, complete_reference=True)["precision"] == pytest.approx(2 / 3)


# --------------------------------------------------------------------------
# The settings, not the city
# --------------------------------------------------------------------------
def _settings_frame():
    # Eight buildings, chosen so each setting gives a different, checkable rate.
    return pd.DataFrame({
        "building_id": [f"b{i}" for i in range(8)],
        "tree_count_50m": [5, 4, 3, 3, 2, 6, 4, 1],
        "visible_trees_50m": [3, 1, 2, 3, 0, 4, 1, 0],
        "canopy_cover": [40.0, 35.0, 31.0, 20.0, 50.0, 29.0, 60.0, 10.0],
        "distance_euclidean": [100.0, 250.0, 290.0, 120.0, 310.0, 200.0, 150.0, 80.0],
        "distance_manhattan": [180.0, 400.0, 350.0, 240.0, 520.0, 320.0, 290.0, 140.0],
    })


def test_both_column_conventions_are_recognised():
    building_table = available_settings(_settings_frame().columns)
    assert building_table["300"] == {"straight line to a park": "distance_euclidean",
                                     "walk to a park": "distance_manhattan"}
    unit_table = available_settings(["park_distance_euclidean", "park_distance_manhattan",
                                     "unit_canopy_cover", "building_canopy_cover_100m", "tree_count_50m"])
    assert unit_table["300"]["walk to a park"] == "park_distance_manhattan"
    assert unit_table["30"] == {"canopy of the unit": "unit_canopy_cover",
                                "canopy within 100 m of the building": "building_canopy_cover_100m"}


def test_the_same_buildings_give_different_answers_under_different_settings():
    frame = _settings_frame()
    report = sensitivity(frame)
    rates = {tuple(row["labels"].values()): row["pass_rate"] for row in report["combinations"]}
    # Trees nearby + straight line: b0, b1, b2 and b6 pass (b3's canopy is 20 %,
    # b5's 29 %, b4 has two trees, b7 has one).
    assert rates[("trees within 50 m", "canopy of the unit", "straight line to a park")] == pytest.approx(50.0)
    # The same buildings, judged on trees in view and a walk: only b0.
    assert rates[("trees in view within 50 m", "canopy of the unit", "walk to a park")] == pytest.approx(12.5)
    assert report["span"]["points"] == pytest.approx(37.5)
    assert report["span"]["combinations"] == 4


def test_a_criterion_with_one_published_setting_is_named_as_unvaried():
    report = sensitivity(_settings_frame())
    assert report["not_varied"] == ["30"]
    assert report["not_measured"] == []


def test_a_criterion_the_table_lacks_stops_the_combined_span():
    frame = _settings_frame().drop(columns=["distance_euclidean", "distance_manhattan"])
    report = sensitivity(frame)
    assert report["not_measured"] == ["300"]
    assert report["combinations"] == [] and report["span"]["points"] is None


def test_the_denominator_is_the_buildings_all_three_criteria_are_known_for():
    frame = _settings_frame()
    frame.loc[0, "canopy_cover"] = None
    row = rate_under(frame, {"3": "tree_count_50m", "30": "canopy_cover", "300": "distance_euclidean"})
    assert row["eligible"] == 8 and row["evaluated"] == 7 and row["unknown"] == 1
    # b0 passed on every setting and is now unknown, so it is in neither the
    # numerator nor the denominator.
    assert row["passes"] == 3 and row["pass_rate"] == pytest.approx(100 * 3 / 7)


def test_a_weighted_pass_rate_counts_homes_not_buildings():
    frame = _settings_frame()
    frame["building_weight"] = [100.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0, 1.0]
    row = rate_under(
        frame, {"3": "tree_count_50m", "30": "canopy_cover", "300": "distance_euclidean"},
        weight_col="building_weight",
    )
    # Four of eight buildings pass, but one of them holds 100 of the 107 homes.
    assert row["pass_rate"] == pytest.approx(50.0)
    assert row["weighted_pass_rate"] == pytest.approx(100 * 103 / 107)


# --------------------------------------------------------------------------
# The report
# --------------------------------------------------------------------------
def test_too_few_units_examined_cannot_carry_a_comparison():
    verdict = evidence_verdict(
        {"available": True, "examined": 12, "corrected_pass_rate": {"value": 0.3, "half_width": 0.01},
         "coverage": 1.0}, EvidenceRule(),
    )
    assert not verdict["sufficient"] and "12 reference units" in verdict["reasons"][0]


def test_an_interval_wider_than_the_difference_cannot_carry_one_either():
    verdict = evidence_verdict(
        {"available": True, "examined": 200, "corrected_pass_rate": {"value": 0.3, "half_width": 0.12},
         "coverage": 1.0}, EvidenceRule(),
    )
    assert not verdict["sufficient"] and "±12.0 points" in verdict["reasons"][0]


def test_a_sample_that_misses_part_of_the_study_cannot_speak_for_it():
    verdict = evidence_verdict(
        {"available": True, "examined": 200, "corrected_pass_rate": {"value": 0.3, "half_width": 0.02},
         "coverage": 0.6}, EvidenceRule(),
    )
    assert not verdict["sufficient"] and "60 %" in verdict["reasons"][0]


def test_a_figure_with_no_interval_is_never_comparable():
    verdict = evidence_verdict(
        {"available": True, "examined": 200, "corrected_pass_rate": {"value": 0.3, "half_width": float("nan")},
         "coverage": 1.0}, EvidenceRule(),
    )
    assert not verdict["sufficient"] and "no interval" in verdict["reasons"][0]


def test_a_well_designed_sample_supports_a_comparison():
    verdict = evidence_verdict(
        {"available": True, "examined": 200, "corrected_pass_rate": {"value": 0.3, "half_width": 0.02},
         "coverage": 1.0}, EvidenceRule(),
    )
    assert verdict["sufficient"] and verdict["reasons"] == []


def _run_frame(n=600, seed=19, bias=1.5):
    """A published run whose canopy is read a little high and whose trees are under-detected."""
    rng = np.random.default_rng(seed)
    truth = pd.DataFrame({
        "building_id": [f"b{i:04d}" for i in range(n)],
        "city": rng.choice(["Cambridge", "Kolkata"], n),
        "built_form": rng.choice(["low-rise", "high-rise"], n),
        "ref_trees": rng.poisson(3.2, n),
        "ref_canopy_pct": np.clip(rng.normal(30, 8, n), 0, 100),
        "ref_walk_m": np.clip(rng.gamma(4.0, 70.0, n), 20, None),
    })
    frame = truth[["building_id", "city", "built_form"]].copy()
    frame["tree_count_50m"] = np.maximum(0, truth["ref_trees"] - rng.binomial(truth["ref_trees"], 0.2))
    frame["visible_trees_50m"] = rng.binomial(frame["tree_count_50m"], 0.6)
    frame["canopy_cover"] = np.clip(truth["ref_canopy_pct"] + rng.normal(bias, 4.0, n), 0, 100)
    frame["distance_euclidean"] = truth["ref_walk_m"] * rng.normal(1.0, 0.05, n)
    frame["distance_manhattan"] = frame["distance_euclidean"] * rng.uniform(1.2, 1.7, n)
    for flag, spec, column in (
        ("meets_3", CRITERIA["meets_3"], "tree_count_50m"),
        ("meets_30", CRITERIA["meets_30"], "canopy_cover"),
        ("meets_300", CRITERIA["meets_300"], "distance_euclidean"),
    ):
        frame[flag] = flag_from_value(frame[column], spec)
    flags = frame[["meets_3", "meets_30", "meets_300"]]
    frame["meets_3_30_300"] = flags.all(axis=1).astype("boolean").mask(flags.isna().any(axis=1))
    return frame, truth


def test_a_held_out_assessment_reports_what_the_acceptance_asks_for(tmp_path):
    frame, truth = _run_frame()
    design = _design(strata=["city", "built_form"], size=120, holdout=["Kolkata"], city_column="city",
                     min_per_stratum=20, seed=4)
    _, evaluation = split_holdout(frame, design)
    sample = draw_sample(evaluation, design, "building_id").merge(
        truth[["building_id", "ref_trees", "ref_canopy_pct", "ref_walk_m"]], on="building_id"
    )
    report = assess_run(
        frame, sample, design=design, city_column="city",
        value_columns={"meets_3": "tree_count_50m", "meets_30": "canopy_cover",
                       "meets_300": "distance_euclidean"},
    )
    # Sample sizes and coverage
    assert report["examined"] == len(sample) == 120
    assert report["sample_verification"]["matches"]
    assert report["held_out_cities"] == ["Kolkata"]
    # Component errors with intervals
    trees = report["criteria"]["meets_3"]
    assert trees["value_errors"]["bias"] < 0  # the run under-detects trees
    assert trees["corrected_pass_rate"]["value"] > trees["published_pass_rate"]
    canopy = report["criteria"]["meets_30"]
    assert canopy["value_errors"]["bias"] > 0  # and reads canopy high
    assert canopy["corrected_pass_rate"]["value"] < canopy["published_pass_rate"]
    for result in report["criteria"].values():
        assert result["users_accuracy_pass"]["half_width"] > 0
    # Changes in the combined pass rate under the tested assumptions
    assert report["sensitivity"]["span"]["points"] > 0
    # Per city, and a verdict on what can be compared
    assert set(report["cities"]) == {"Cambridge", "Kolkata"}
    assert report["cities"]["Cambridge"]["examined"] == 0  # not held out: never examined
    assert isinstance(report["comparable"], list)


def test_the_assessment_runs_without_any_field_work_at_all():
    frame, _ = _run_frame(n=200)
    report = assess_run(frame, frame.iloc[:0].copy())
    assert report["examined"] == 0
    assert report["sensitivity"]["span"]["points"] > 0
    assert all(not r["evidence"]["sufficient"] for r in report["criteria"].values())


def test_a_sample_that_does_not_match_its_protocol_is_called_out(warnings_during):
    frame, truth = _run_frame(n=200)
    design = _design(strata=["city"], size=40, min_per_stratum=10, seed=2)
    chosen = draw_sample(frame, design, "building_id")
    reshaped = pd.concat([chosen.iloc[:20], frame[~frame["building_id"].isin(chosen["building_id"])].iloc[:20]])
    sample = reshaped.merge(truth[["building_id", "ref_trees"]], on="building_id")
    report = assess_run(frame, sample, design=design)
    assert not report["sample_verification"]["matches"]
    assert any("not the units the protocol drew" in message for message in warnings_during)
    assert "not a held-out estimate" in render_markdown(report)


def test_the_report_is_written_as_a_document_and_as_data(tmp_path):
    frame, truth = _run_frame(n=200)
    design = _design(strata=["city"], size=40, min_per_stratum=10, seed=2)
    sample = draw_sample(frame, design, "building_id").merge(
        truth[["building_id", "ref_trees", "ref_canopy_pct", "ref_walk_m"]], on="building_id")
    report = assess_run(frame, sample, design=design,
                        value_columns={"meets_30": "canopy_cover"},
                        local_target={"name": "20 % vegetation cover", "column": "NDVI", "threshold": 0.2,
                                      "adopted_by": "Dubai Municipality", "comparison": "ge"})
    paths = write_report(tmp_path, report)
    text = paths["markdown"].read_text()
    assert "# Held-out assessment" in text
    assert "## Components" in text and "## The settings, not the city" in text
    assert "## Where the evidence runs out" in text
    assert "Dubai Municipality" in text and "never inside the rule's 30" in text
    assert json.loads(paths["json"].read_text())["examined"] == 40


def test_the_markdown_says_how_far_the_settings_move_the_answer():
    frame, _ = _run_frame(n=300)
    text = render_markdown(assess_run(frame, frame.iloc[:0].copy()))
    span = sensitivity(frame)["span"]
    assert f"{span['points']:.1f} points" in text
    assert "not a confidence interval" in text


# --------------------------------------------------------------------------
# A locally adopted vegetation target, beside the rule and never inside it
# --------------------------------------------------------------------------
_CONFIG = """study_area_name: X
crs: EPSG:32630
data: {{census_boundaries: {c}}}
columns: {{geo_levels: [LAD, OA], building_id: bid}}
output: {{base_dir: {out}}}
{extra}"""


def _config(tmp_path, extra: str = ""):
    from verdance.config.loader import load_config

    path = tmp_path / "cfg.yaml"
    path.write_text(_CONFIG.format(c=tmp_path / "census.parquet", out=tmp_path / "out", extra=extra))
    return load_config(path)


_TARGET = (
    "local_target:\n"
    "  name: 20 % vegetation cover\n"
    "  column: NDVI\n"
    "  threshold: 0.2\n"
    "  comparison: ge\n"
    "  units: index\n"
    "  adopted_by: Dubai Municipality\n"
    "  note: Counts drought-adapted shrub and irrigated grass, not only tree canopy.\n"
)


def test_a_local_target_is_read_from_the_config(tmp_path):
    target = _config(tmp_path, _TARGET).local_target
    assert target.name == "20 % vegetation cover" and target.column == "NDVI"
    assert target.threshold == 0.2 and target.adopted_by == "Dubai Municipality"


def test_no_local_target_is_the_default(tmp_path):
    assert _config(tmp_path).local_target.name is None


@pytest.mark.parametrize("block, message", [
    ("local_target: {threshold: 0.2}\n", "together"),
    ("local_target: {name: x, column: NDVI}\n", "together"),
    ("local_target: {name: x, column: NDVI, threshold: 0.2, comparison: about}\n", "comparison"),
    ("local_target: {name: x, column: NDVI, threshold: high}\n", "must be a number"),
    ("local_target: {name: '', column: NDVI, threshold: 0.2}\n", "must not be empty"),
    ("local_target: {targett: x}\n", "local_target"),
])
def test_a_target_that_cannot_be_published_is_refused(tmp_path, block, message):
    with pytest.raises(ValueError, match=message):
        _config(tmp_path, block)


def _evaluated():
    """Four buildings: the rule's verdict and a vegetation index beside it."""
    from verdance.merge import evaluate_rule

    df = pd.DataFrame({
        "building_id": ["a", "b", "c", "d"],
        "OA": ["U", "U", "U", "U"],
        "tree_count_50m": [5, 5, 1, 5],
        "canopy_cover": [45.0, 12.0, 45.0, 45.0],
        "distance_euclidean": [100.0, 100.0, 100.0, 100.0],
        # b is a dry-city building: shrub and grass, little canopy.
        "NDVI": [0.5, 0.35, 0.5, 0.05],
    })
    return evaluate_rule(df, "tree_count_50m", "canopy_cover", "distance_euclidean")


def test_the_target_is_published_beside_the_rule_and_not_inside_it(tmp_path):
    from verdance.merge import attach_local_target

    out = attach_local_target(_evaluated(), _config(tmp_path, _TARGET))
    assert list(out["meets_local_target"]) == [True, True, True, False]
    # b meets the local target and fails the rule's 30: both are published, and
    # the rule's verdict is untouched by the target.
    assert list(out["meets_30"]) == [True, False, True, True]
    assert list(out["meets_3_30_300"]) == [True, False, False, True]


def test_a_target_on_a_column_the_run_does_not_publish_is_left_out(tmp_path, warnings_during):
    from verdance.merge import attach_local_target

    cfg = _config(tmp_path, _TARGET.replace("column: NDVI", "column: shrub_cover"))
    out = attach_local_target(_evaluated(), cfg)
    assert "meets_local_target" not in out.columns
    assert any("shrub_cover" in message for message in warnings_during)


def test_without_a_configured_target_nothing_is_added(tmp_path):
    from verdance.merge import attach_local_target

    assert "meets_local_target" not in attach_local_target(_evaluated(), _config(tmp_path)).columns


def test_the_target_gets_a_pass_rate_and_its_denominators(tmp_path):
    from verdance.merge import attach_local_target, rule_denominators, summarise_rule

    out = attach_local_target(_evaluated(), _config(tmp_path, _TARGET))
    summary = summarise_rule(out, "OA").set_index("OA")
    assert summary.loc["U", "pct_meets_local_target"] == pytest.approx(75.0)
    assert summary.loc["U", "evaluated_meets_local_target"] == 4
    assert summary.loc["U", "pass_meets_local_target"] == 3
    assert rule_denominators(summary.columns)["pct_meets_local_target"] == "evaluated_meets_local_target"
    # The rule's own rate is unaffected by the target's.
    assert summary.loc["U", "pct_meets_3_30_300"] == pytest.approx(50.0)


def test_the_published_table_records_whose_target_it_is(tmp_path):
    from verdance.merge import local_target_record

    record = local_target_record(_config(tmp_path, _TARGET))
    assert record["name"] == "20 % vegetation cover" and record["adopted_by"] == "Dubai Municipality"
    assert record["threshold"] == 0.2 and record["flag"] == "meets_local_target"
    assert record["part_of_rule"] is False
    assert local_target_record(_config(tmp_path)) is None


def test_a_reader_is_told_the_target_is_not_the_rule():
    from verdance.viz.catalog import describe

    metric = describe("meets_local_target")
    assert metric.label == "Meets the local vegetation target"
    assert "not part of the 3-30-300 rule" in (metric.note or "")
    assert "verdance_local_target" in metric.note
