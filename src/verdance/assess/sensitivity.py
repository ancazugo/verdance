"""How much of a city's pass rate is the city, and how much is the settings.

The rule fixes three numbers — three trees, thirty per cent, three hundred
metres — and leaves open what each of them is measured over: trees nearby or
trees in view, the canopy of the neighbourhood or of the building's own
surroundings, a straight line or a walk. Every one of those choices is
defensible and every one moves the answer, and a study that publishes a single
pass rate has silently made all three.

On a 400-building fixture, the combined pass rate ran from **3.8 % to 21.0 %**
across the eight combinations of settings a single ordinary run already
publishes columns for — a span of 17 points, with nothing in the output saying
the other seven existed.

So the span is reported, and it is not a confidence interval: it is the range
of answers the same buildings give under choices the rule does not make.
"""

from __future__ import annotations

import itertools
import re

import pandas as pd

from ..merge import RULE_MAX_DISTANCE, RULE_MIN_CANOPY, RULE_MIN_TREES

#: Each criterion's settings, as (regex over column names, how to label a match,
#: threshold, comparison). The two column conventions — the per-building table's
#: `distance_euclidean` and the unit table's `park_distance_euclidean` — are both
#: matched, so an assessment reads either table.
_PATTERNS: dict[str, tuple[tuple[str, str], ...]] = {
    "3": (
        (r"^tree_count_(\d+)m$", "trees within {0} m"),
        (r"^visible_trees_(\d+)m$", "trees in view within {0} m"),
        (r"^visible_trees_ground_(\d+)m$", "trees in view from the ground floor within {0} m"),
    ),
    "30": (
        (r"^(?:unit_)?canopy_cover$", "canopy of the unit"),
        (r"^building_canopy_cover_(\d+)m$", "canopy within {0} m of the building"),
    ),
    "300": (
        (r"^(?:park_)?distance_euclidean$", "straight line to a park"),
        (r"^(?:park_)?distance_manhattan$", "walk to a park"),
    ),
}

#: Threshold and direction per criterion, as the rule states them.
_TESTS = {
    "3": (RULE_MIN_TREES, "ge"),
    "30": (RULE_MIN_CANOPY, "ge"),
    "300": (RULE_MAX_DISTANCE, "le"),
}


def available_settings(columns) -> dict[str, dict[str, str]]:
    """Which settings of each criterion this table can actually be read under.

    Only what is present: a run that merged with one canopy definition
    published one canopy column, and the assessment says so rather than
    inventing the other.
    """
    present = list(columns)
    found: dict[str, dict[str, str]] = {}
    for criterion, patterns in _PATTERNS.items():
        options: dict[str, str] = {}
        for pattern, template in patterns:
            for column in present:
                match = re.fullmatch(pattern, column)
                if match:
                    options[template.format(*match.groups())] = column
        if options:
            found[criterion] = dict(sorted(options.items()))
    return found


def flag_under(frame: pd.DataFrame, criterion: str, column: str) -> pd.Series:
    """The criterion's verdict read from one column, as a nullable boolean."""
    threshold, comparison = _TESTS[criterion]
    values = pd.to_numeric(frame[column], errors="coerce")
    met = values >= threshold if comparison == "ge" else values <= threshold
    return met.astype("boolean").mask(values.isna())


def rate_under(frame: pd.DataFrame, choice: dict[str, str], weight_col: str | None = None) -> dict:
    """The combined pass rate when the rule is read under one choice of settings.

    The denominator is the buildings where all three criteria are known, which
    is `summarise_rule`'s convention — so a rate here and a rate in the unit
    table mean the same thing. `unknown` counts the rest.
    """
    flags = pd.DataFrame({criterion: flag_under(frame, criterion, column) for criterion, column in choice.items()})
    known = flags.notna().all(axis=1)
    passes = known & flags.fillna(False).all(axis=1)
    out = {
        "settings": {criterion: column for criterion, column in choice.items()},
        "eligible": int(len(frame)),
        "evaluated": int(known.sum()),
        "unknown": int((~known).sum()),
        "passes": int(passes.sum()),
        "pass_rate": float(100 * passes.sum() / known.sum()) if known.any() else None,
    }
    if weight_col and weight_col in frame.columns:
        weights = pd.to_numeric(frame[weight_col], errors="coerce")
        measured = weights.where(known, 0).fillna(0)
        out["weighted_evaluated"] = float(measured.sum())
        out["weighted_passes"] = float(weights.where(passes, 0).fillna(0).sum())
        out["weighted_pass_rate"] = (
            float(100 * out["weighted_passes"] / out["weighted_evaluated"]) if out["weighted_evaluated"] else None
        )
    return out


def sensitivity(
    frame: pd.DataFrame,
    settings: dict[str, dict[str, str]] | None = None,
    weight_col: str | None = None,
    labels: dict[str, str] | None = None,
) -> dict:
    """Every pass rate this table supports, per criterion and combined.

    Returns the per-criterion rates (one per setting), one row per combination
    of settings, and the span between the lowest and the highest combined rate
    — the part of a published figure that is the analyst's choice rather than
    the city's greenery. Criteria the table can only read one way are named in
    `not_varied`, because a span computed over one option is not a span.
    """
    settings = settings if settings is not None else available_settings(frame.columns)
    labels = labels or {}
    per_criterion = {}
    for criterion, options in settings.items():
        per_criterion[criterion] = [
            {
                "setting": label, "column": column,
                "evaluated": int(flag_under(frame, criterion, column).notna().sum()),
                "pass_rate": _rate(flag_under(frame, criterion, column)),
            }
            for label, column in options.items()
        ]

    missing = [criterion for criterion in _TESTS if criterion not in settings]
    combinations: list[dict] = []
    if not missing:
        names = list(settings)
        for choice in itertools.product(*(settings[name].items() for name in names)):
            labelled = {name: label for name, (label, _) in zip(names, choice)}
            columns = {name: column for name, (_, column) in zip(names, choice)}
            row = rate_under(frame, columns, weight_col)
            row["labels"] = labelled
            combinations.append(row)

    rates = [row["pass_rate"] for row in combinations if row["pass_rate"] is not None]
    span = {
        "lowest": min(rates) if rates else None,
        "highest": max(rates) if rates else None,
        "points": (max(rates) - min(rates)) if rates else None,
        "combinations": len(combinations),
    }
    return {
        "per_criterion": per_criterion,
        "combinations": combinations,
        "span": span,
        "not_varied": [criterion for criterion, options in settings.items() if len(options) < 2],
        "not_measured": missing,
        "chosen": labels,
        "note": (
            "The span is the range of answers these buildings give under settings the rule leaves open. "
            "It is not a confidence interval: every combination is measured over the same census of "
            "buildings, so none of the spread is sampling error."
        ),
    }


def _rate(flags: pd.Series) -> float | None:
    known = flags.notna()
    if not known.any():
        return None
    return float(100 * (flags == True).sum() / known.sum())  # noqa: E712
