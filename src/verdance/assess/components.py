"""Comparing each criterion of the rule with an independent observation of it.

The three criteria are observed in three different ways, and each has its own
reference column in the sample file:

| Criterion | Observed as | Reference column |
| --- | --- | --- |
| 3 | trees in view from the home's windows, counted on site or from street-level imagery | `ref_trees` |
| 30 | the canopy share of the neighbourhood, interpreted from imagery or measured from local lidar | `ref_canopy_pct` |
| 300 | the walk to a verified entrance, traced on the ground | `ref_walk_m` |

What the surveyor records is a measurement, never a verdict: the reference
flag is derived from the reference value at the same threshold the run uses, so
a sample taken under one assumption can be re-read under another.

Every comparison reports four things the acceptance asks for — false passes,
false failures, unknowns, and the uncertainty of each figure — plus the share
of its disagreements that sit within a hair of the threshold, where a
disagreement says more about the threshold than about the measurement.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd
from loguru import logger

from ..merge import RULE_MAX_DISTANCE, RULE_MIN_CANOPY, RULE_MIN_TREES
from .accuracy import (
    Z95,
    overall_accuracy,
    producers_accuracy,
    stratified_proportion,
    users_accuracy,
)

PASS, FAIL, UNKNOWN = "pass", "fail", "unknown"


@dataclass(frozen=True)
class CriterionSpec:
    """How one criterion is observed, and how close to its threshold is "near"."""

    flag: str
    label: str
    reference_column: str
    threshold: float
    comparison: str
    """`ge` — the value must reach the threshold (trees, canopy); `le` — it must stay under it (distance)."""
    near_band: float
    """Half-width of the band around the threshold within which a disagreement is a
    threshold effect rather than a measurement error: one tree, five percentage
    points of canopy, fifty metres of walk."""
    observed_as: str
    units: str


#: The three criteria as this assessment observes them.
CRITERIA: dict[str, CriterionSpec] = {
    "meets_3": CriterionSpec(
        "meets_3", "3 trees in view", "ref_trees", RULE_MIN_TREES, "ge", 1,
        "trees in view from the home's windows, counted on site or from street-level imagery", "trees",
    ),
    "meets_30": CriterionSpec(
        "meets_30", "30% canopy cover", "ref_canopy_pct", RULE_MIN_CANOPY, "ge", 5.0,
        "the neighbourhood's canopy share, interpreted from imagery or measured from local lidar", "% cover",
    ),
    "meets_300": CriterionSpec(
        "meets_300", "a park within 300 m", "ref_walk_m", RULE_MAX_DISTANCE, "le", 50.0,
        "the walk to a verified entrance, traced on the ground", "m",
    ),
}


def flag_from_value(values: pd.Series, spec: CriterionSpec) -> pd.Series:
    """The criterion's verdict for a column of measurements, as a nullable boolean."""
    numeric = pd.to_numeric(values, errors="coerce")
    met = numeric >= spec.threshold if spec.comparison == "ge" else numeric <= spec.threshold
    return met.astype("boolean").mask(numeric.isna())


def predicted_class(flags: pd.Series) -> pd.Series:
    """`pass`, `fail` or `unknown` per row — the strata a reference sample is drawn within.

    `unknown` is a class of its own, not a missing value to be dropped: a
    building the run could not evaluate still has a true state, and an
    assessment that drops those buildings silently reports the accuracy of the
    measurable city as the accuracy of the city.
    """
    out = pd.Series(UNKNOWN, index=flags.index, dtype="object")
    out[flags == True] = PASS  # noqa: E712
    out[flags == False] = FAIL  # noqa: E712
    return out


def value_errors(predicted: pd.Series, reference: pd.Series) -> dict:
    """Bias, mean absolute error and RMSE of a measurement against its observation."""
    p = pd.to_numeric(predicted, errors="coerce")
    r = pd.to_numeric(reference, errors="coerce")
    both = p.notna() & r.notna()
    error = (p[both] - r[both]).to_numpy(dtype=float)
    if error.size == 0:
        return {"n": 0, "bias": None, "mae": None, "rmse": None}
    return {
        "n": int(error.size),
        "bias": float(error.mean()),
        "mae": float(np.abs(error).mean()),
        "rmse": float(np.sqrt((error**2).mean())),
    }


def cross_tab(predicted: pd.Series, reference: pd.Series) -> dict[str, dict[str, int]]:
    """Sampled counts as `counts[predicted class][reference class]`."""
    counts: dict[str, dict[str, int]] = {}
    for mapped in (PASS, FAIL, UNKNOWN):
        rows = reference[predicted == mapped]
        counts[mapped] = {
            PASS: int((rows == True).sum()),  # noqa: E712
            FAIL: int((rows == False).sum()),  # noqa: E712
        }
        unobserved = int(rows.isna().sum())
        if unobserved:
            counts[mapped][UNKNOWN] = unobserved
    return counts


def _decided(counts: dict[str, dict[str, int]]) -> dict[str, dict[str, int]]:
    """The pass/fail block of a cross-tabulation: what an accuracy can be computed over."""
    return {
        mapped: {ref: n for ref, n in row.items() if ref in (PASS, FAIL)}
        for mapped, row in counts.items()
        if mapped in (PASS, FAIL)
    }


def assess_criterion(
    sample: pd.DataFrame,
    spec: CriterionSpec,
    *,
    predicted_value_col: str | None,
    population: dict[str, int],
    z: float = Z95,
    reference: pd.Series | None = None,
    stratum_population: dict[str, int] | None = None,
    stratum_col: str = "stratum",
) -> dict:
    """Compare one criterion against the reference observations in `sample`.

    `sample` holds the examined units with the run's own flag (`spec.flag`),
    optionally the run's measurement (`predicted_value_col`), and the
    observation (`spec.reference_column`). `population` is how many units of
    the whole study the run put in each class — `pass`, `fail` and `unknown` —
    which is what weights the sample back to the city. When `stratum_population`
    is also supplied (for a design whose sampling strata split mapped classes at
    unequal sampling rates), the corrected pass rate and coverage weight by
    those design strata directly.
    """
    if spec.flag not in sample.columns:
        return {"criterion": spec.flag, "available": False,
                "reason": f"the run published no {spec.flag} column"}
    if reference is None and spec.reference_column not in sample.columns:
        return {"criterion": spec.flag, "available": False,
                "reason": f"the reference file has no {spec.reference_column} column"}

    mapped = predicted_class(sample[spec.flag].astype("boolean"))
    if reference is None:
        reference = flag_from_value(sample[spec.reference_column], spec)
    counts = cross_tab(mapped, reference)
    decided = _decided(counts)
    sampled = {name: sum(row.values()) for name, row in decided.items()}
    decided_population = {name: population.get(name, 0) for name in (PASS, FAIL)}

    hits = {name: row.get(PASS, 0) for name, row in counts.items()}
    examined = {name: sum(v for k, v in row.items() if k in (PASS, FAIL)) for name, row in counts.items()}
    # When the run left some units unknown AND those units were actually sampled
    # against ground truth, include the unknown stratum in overall and producer's
    # accuracy: real passes the run left unknown are missed passes, and unknown
    # units are not correctly classified.
    if population.get(UNKNOWN, 0) > 0 and examined.get(UNKNOWN, 0) > 0:
        acc_counts = {
            **decided,
            UNKNOWN: {ref: n for ref, n in counts.get(UNKNOWN, {}).items() if ref in (PASS, FAIL)},
        }
        acc_population = {**decided_population, UNKNOWN: population[UNKNOWN]}
    else:
        acc_counts = decided
        acc_population = decided_population
    if stratum_population and stratum_col in sample.columns:
        s_hits: dict[str, int] = {}
        s_examined: dict[str, int] = {}
        strata_vals = sample[stratum_col].astype("string")
        for s_name in stratum_population:
            ref_s = reference[strata_vals == str(s_name)]
            s_hits[s_name] = int((ref_s == True).sum())  # noqa: E712
            s_examined[s_name] = int(ref_s.notna().sum())
        corrected = stratified_proportion(s_hits, s_examined, stratum_population, z, require_all=False)
        covered = sum(size for name, size in stratum_population.items() if s_examined.get(name, 0) > 0)
        total = sum(stratum_population.values())
    else:
        corrected = stratified_proportion(hits, examined, population, z, require_all=False)
        covered = sum(size for name, size in population.items() if examined.get(name, 0) > 0)
        total = sum(population.values())

    near = _near_threshold(sample, spec, predicted_value_col, mapped, reference)
    out = {
        "criterion": spec.flag,
        "label": spec.label,
        "available": True,
        "observed_as": spec.observed_as,
        "threshold": spec.threshold,
        "units": spec.units,
        "examined": int(sum(examined.values())),
        "counts": counts,
        "population": dict(population),
        "false_pass": int(decided.get(PASS, {}).get(FAIL, 0)),
        "false_fail": int(decided.get(FAIL, {}).get(PASS, 0)),
        "true_pass": int(decided.get(PASS, {}).get(PASS, 0)),
        "true_fail": int(decided.get(FAIL, {}).get(FAIL, 0)),
        "unknown_predicted_examined": int(examined.get(UNKNOWN, 0)),
        "unobserved": int(sum(row.get(UNKNOWN, 0) for row in counts.values())),
        "overall_accuracy": overall_accuracy(acc_counts, acc_population, z).as_dict(),
        "users_accuracy_pass": users_accuracy(
            decided.get(PASS, {}).get(PASS, 0), sampled.get(PASS, 0), z
        ).as_dict(),
        "producers_accuracy_pass": producers_accuracy(acc_counts, acc_population, PASS, z).as_dict(),
        "corrected_pass_rate": corrected.as_dict(),
        "published_pass_rate": _published_rate(population),
        "coverage": covered / total if total else float("nan"),
        "near_threshold": near,
    }
    if predicted_value_col and predicted_value_col in sample.columns:
        out["value_errors"] = value_errors(sample[predicted_value_col], sample[spec.reference_column])
        out["value_column"] = predicted_value_col
    return out


#: The combined rule, assessed the same way as its parts. Its "measurement" is
#: the three criteria together, so it has no value column and no near-threshold
#: band of its own — a disagreement near a threshold shows up in the criterion
#: that caused it.
COMBINED = CriterionSpec(
    "meets_3_30_300", "the whole rule", "", float("nan"), "ge", 0.0,
    "all three parts of the rule observed on the same building", "",
)


def combined_reference(sample: pd.DataFrame) -> pd.Series:
    """The reference verdict on the whole rule: all three observed criteria, or unknown.

    Unknown where any one of the three was not observed — the rule is a
    conjunction, and two observed passes say nothing about a building whose
    third criterion nobody looked at.
    """
    parts = []
    for spec in CRITERIA.values():
        if spec.reference_column not in sample.columns:
            return pd.Series(pd.NA, index=sample.index, dtype="boolean")
        parts.append(flag_from_value(sample[spec.reference_column], spec))
    frame = pd.concat(parts, axis=1)
    return frame.all(axis=1).astype("boolean").mask(frame.isna().any(axis=1))


def _published_rate(population: dict[str, int]) -> float:
    """The pass rate the run published: over the units it could evaluate."""
    decided = population.get(PASS, 0) + population.get(FAIL, 0)
    return population.get(PASS, 0) / decided if decided else float("nan")


def _near_threshold(
    sample: pd.DataFrame,
    spec: CriterionSpec,
    predicted_value_col: str | None,
    mapped: pd.Series,
    reference: pd.Series,
) -> dict:
    """How many disagreements sit within `near_band` of the threshold, on either measurement.

    A building the run puts at 29 % canopy and the surveyor at 31 % is not a
    failure of measurement; it is the threshold falling inside the measurement's
    own error, and it should not be reported in the same breath as a building
    the run puts at 60 % and the surveyor at 5 %.
    """
    disagreed = ((mapped == PASS) & (reference == False)) | ((mapped == FAIL) & (reference == True))  # noqa: E712
    total = int(disagreed.sum())
    if not total:
        return {"disagreements": 0, "near": 0, "share_near": None, "band": spec.near_band}
    columns = [spec.reference_column, predicted_value_col]
    values = [pd.to_numeric(sample[column], errors="coerce") for column in columns
              if column and column in sample.columns]
    if not values:
        # The combined rule has no measurement of its own: a disagreement near a
        # threshold belongs to whichever criterion caused it, and is counted there.
        return {"disagreements": total, "near": None, "share_near": None, "band": None}
    near = pd.Series(False, index=sample.index)
    for series in values:
        near |= (series - spec.threshold).abs() <= spec.near_band
    near &= disagreed
    return {
        "disagreements": total,
        "near": int(near.sum()),
        "share_near": float(near.sum() / total),
        "band": spec.near_band,
    }


def assess_detection(
    detections: pd.DataFrame,
    reference_trees: pd.DataFrame,
    *,
    x: str = "x", y: str = "y",
    radius: float | None = None,
    complete_reference: bool = False,
) -> dict:
    """Detection accuracy of the segmented trees, through the existing evaluator.

    Recall is meaningful for any survey; precision only where the reference is
    complete, which a council inventory listing street trees is not —
    `complete_reference` says which, and `tree_eval` leaves precision out
    otherwise rather than counting a garden tree as a false positive.
    """
    from ..optional.tree_eval import point_scores

    if detections.empty or reference_trees.empty:
        return {"available": False, "reason": "no detections or no reference trees"}
    spread = reference_trees.get("ref_crown_spread")
    if radius is None:
        if spread is not None:
            half_spread = pd.to_numeric(spread, errors="coerce").to_numpy(dtype=float) / 2.0
            radius = np.fmax(3.0, half_spread)
        else:
            radius = 3.0
    scores = point_scores(
        detections[[x, y]].to_numpy(float),
        reference_trees[[x, y]].to_numpy(float),
        radius,
        det_height=detections.get("tree_height"),
        ref_height=reference_trees.get("ref_height"),
        det_area=detections.get("tree_area"),
        ref_spread=spread,
        complete_reference=complete_reference,
    )
    return {"available": True, "complete_reference": complete_reference,
            **{k: (None if isinstance(v, float) and v != v else v) for k, v in scores.items()}}


def class_population(flags: pd.Series) -> dict[str, int]:
    """How many units the run put in each class, over the whole study.

    This is the population the sample is weighted back to, so it must be
    counted over every unit the run published — not over the sample, and not
    over the subset the reference happens to cover.
    """
    classes = predicted_class(flags.astype("boolean"))
    counts = classes.value_counts().to_dict()
    population = {name: int(counts.get(name, 0)) for name in (PASS, FAIL, UNKNOWN)}
    if population[UNKNOWN]:
        logger.debug(f"{population[UNKNOWN]} units are unknown for this part of the rule and form a stratum of their own")
    return population
