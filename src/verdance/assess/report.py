"""Assembling the held-out assessment, and saying where the evidence runs out.

The report is the deliverable: sample sizes, what share of the study the
reference covers, the error of each component with an interval, the pass rate
corrected for that error, and how far the same city moves under settings the
rule leaves open. The last section is the one that matters most for comparing
cities — a difference of four points between two cities means nothing where
each estimate carries a ten-point interval, and the assessment says so rather
than leaving the reader to notice.
"""

from __future__ import annotations

import json
import math
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
from loguru import logger

from .accuracy import Z95
from .components import (
    COMBINED,
    CRITERIA,
    assess_criterion,
    class_population,
    combined_reference,
)
from .sampling import SampleDesign, frame_fingerprint, split_holdout, stratum_key, verify_sample
from .sensitivity import sensitivity


@dataclass(frozen=True)
class EvidenceRule:
    """When a figure is strong enough to compare cities on.

    Three ways it is not: too few units examined, an interval too wide to
    separate the cities being compared, or a sample that misses part of the
    study altogether. All three are judgements about the *design*, so they are
    stated as settings rather than buried in prose.
    """

    min_examined: int = 30
    """Fewest reference units a figure may rest on. Olofsson et al. suggest
    50-100 per class where a per-class accuracy is wanted; 30 is the floor
    below which an interval is not worth quoting."""
    max_half_width: float = 0.05
    """Widest half-interval (as a proportion) a comparable figure may carry.
    0.05 is five percentage points — about the size of the differences between
    cities that studies usually want to report."""
    min_coverage: float = 0.95
    """Least share of the published units the sampled strata must hold."""


def evidence_verdict(result: dict, rule: EvidenceRule) -> dict:
    """Whether one criterion's result supports a cross-city comparison, and why not."""
    if not result.get("available"):
        return {"sufficient": False, "reasons": [result.get("reason", "not assessed")]}
    reasons = []
    examined = result.get("examined", 0)
    if examined < rule.min_examined:
        reasons.append(f"only {examined} reference units examined (at least {rule.min_examined} needed)")
    half = (result.get("corrected_pass_rate") or {}).get("half_width")
    if half is None or half != half:
        reasons.append("the corrected pass rate has no interval: a stratum holds too few units, or none")
    elif half > rule.max_half_width:
        reasons.append(
            f"the corrected pass rate is ±{100 * half:.1f} points, wider than the ±"
            f"{100 * rule.max_half_width:.0f} a comparison needs"
        )
    coverage = result.get("coverage")
    if coverage is not None and coverage == coverage and coverage < rule.min_coverage:
        reasons.append(
            f"the sampled strata hold {100 * coverage:.0f}% of the published units, "
            f"under the {100 * rule.min_coverage:.0f}% asked for"
        )
    return {"sufficient": not reasons, "reasons": reasons}


def assess_run(
    frame: pd.DataFrame,
    sample: pd.DataFrame,
    *,
    design: SampleDesign | None = None,
    id_column: str = "building_id",
    city_column: str | None = None,
    weight_col: str | None = None,
    value_columns: dict[str, str] | None = None,
    rule: EvidenceRule | None = None,
    z: float = Z95,
    detection: dict | None = None,
    local_target: dict | None = None,
    examined_ids=None,
) -> dict:
    """The whole assessment: components, corrected rates, settings span, verdicts.

    `frame` is the run's published table — every unit it evaluated, which is
    the population the sample is weighted back to. `sample` is the reference
    observations joined to that table, one row per examined unit.
    `value_columns` maps a criterion flag to the run's own measurement of it
    (e.g. `{"meets_3": "tree_count_50m"}`), without which the report has the
    verdicts but not the measurement errors.
    """
    rule = rule or EvidenceRule()
    value_columns = value_columns or {}
    # The table's one pair of coverage bounds describes the canopy column its rule was read from
    bounds_column = value_columns.get("meets_30")
    report: dict = {
        "generated": date.today().isoformat(),
        "frame": frame_fingerprint(frame, id_column) if id_column in frame.columns else {"units": int(len(frame))},
        "examined": int(len(sample)),
        "evidence_rule": asdict(rule),
    }
    if design is not None:
        report["protocol"] = asdict(design)
        ids_to_verify = (
            examined_ids if examined_ids is not None
            else (sample[id_column] if id_column in sample.columns else None)
        )
        if id_column in frame.columns and ids_to_verify is not None:
            report["sample_verification"] = verify_sample(frame, design, ids_to_verify, id_column)
            if not report["sample_verification"]["matches"]:
                logger.warning(
                    "The units examined are not the units the protocol drew — see sample_verification; "
                    "an assessment over a sample chosen after the fact is not a held-out estimate"
                )
        if design.holdout and city_column:
            report["held_out_cities"] = sorted(set(map(str, design.holdout)))

    def _design_strata(frame_part: pd.DataFrame, sample_part: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, int] | None]:
        if design is None:
            return sample_part, None
        if not all(col in frame_part.columns for col in design.strata):
            return sample_part, None
        f_strata = stratum_key(frame_part, design.strata)
        s_pop = {str(k): int(v) for k, v in f_strata.value_counts().items()}
        if "stratum" in sample_part.columns:
            return sample_part, s_pop
        if all(col in sample_part.columns for col in design.strata):
            return sample_part.assign(stratum=stratum_key(sample_part, design.strata)), s_pop
        return sample_part, None

    def _one(frame_part: pd.DataFrame, sample_part: pd.DataFrame) -> dict:
        sample_with_strata, s_pop = _design_strata(frame_part, sample_part)
        results = {}
        for flag, spec in CRITERIA.items():
            if flag not in frame_part.columns:
                results[flag] = {"criterion": flag, "available": False,
                                 "reason": f"the run published no {flag} column"}
                continue
            results[flag] = assess_criterion(
                sample_with_strata, spec,
                predicted_value_col=value_columns.get(flag),
                population=class_population(frame_part[flag]),
                z=z,
                stratum_population=s_pop,
            )
        if COMBINED.flag in frame_part.columns:
            missing_ref = [
                spec.reference_column for spec in CRITERIA.values()
                if spec.reference_column not in sample_with_strata.columns
            ]
            if missing_ref:
                results[COMBINED.flag] = {
                    "criterion": COMBINED.flag,
                    "available": False,
                    "reason": f"the reference file is missing {', '.join(missing_ref)}",
                }
            else:
                results[COMBINED.flag] = assess_criterion(
                    sample_with_strata, COMBINED,
                    predicted_value_col=None,
                    population=class_population(frame_part[COMBINED.flag]),
                    z=z,
                    reference=combined_reference(sample_with_strata),
                    stratum_population=s_pop,
                )
        for flag, result in results.items():
            result["evidence"] = evidence_verdict(result, rule)
        return results

    # When the design reserves held-out cities, weight the held-out sample back
    # to the held-out cities' population rather than diluting it across tuning
    # cities that were deliberately excluded from sampling.
    if design is not None and design.holdout and design.city_column and design.city_column in frame.columns:
        _, eval_frame = split_holdout(frame, design)
        if design.city_column in sample.columns:
            eval_sample = sample[sample[design.city_column].astype("string").isin([str(c) for c in design.holdout])]
        else:
            eval_sample = sample
    else:
        eval_frame, eval_sample = frame, sample

    report["criteria"] = _one(eval_frame, eval_sample)
    if city_column and city_column in frame.columns and city_column in sample.columns:
        cities = {}
        for city in sorted(frame[city_column].dropna().astype("string").unique()):
            in_city = frame[frame[city_column].astype("string") == city]
            sampled = sample[sample[city_column].astype("string") == city]
            cities[city] = {
                "units": int(len(in_city)),
                "examined": int(len(sampled)),
                "criteria": _one(in_city, sampled),
                "sensitivity": sensitivity(in_city, weight_col=weight_col, bounds_column=bounds_column),
            }
        report["cities"] = cities
    report["sensitivity"] = sensitivity(frame, weight_col=weight_col, bounds_column=bounds_column)
    if detection:
        report["detection"] = detection
    if local_target:
        report["local_target"] = local_target
    report["comparable"] = sorted(
        flag for flag, result in report["criteria"].items() if result.get("evidence", {}).get("sufficient")
    )
    return report


def _pct(value) -> str:
    if value is None or value != value:
        return "—"
    return f"{100 * value:.1f}%"


def _interval(estimate: dict | None) -> str:
    if not estimate or estimate.get("value") is None or estimate["value"] != estimate["value"]:
        return "—"
    half = estimate.get("half_width")
    if half is None or half != half:
        return f"{_pct(estimate['value'])} (no interval)"
    return f"{_pct(estimate['value'])} ± {100 * half:.1f}"


def render_markdown(report: dict) -> str:
    """The assessment as a document, in the order a reader needs it."""
    lines: list[str] = ["# Held-out assessment of the 3-30-300 rule", ""]
    lines.append(f"Generated {report.get('generated', '')}. "
                 f"{report['frame'].get('units', '?')} published units, {report['examined']} examined.")
    protocol = report.get("protocol")
    if protocol:
        lines += [
            "",
            f"Sampling protocol written {protocol.get('created') or 'undated'}: "
            f"{protocol['size']} units, {protocol['allocation']} allocation over strata "
            f"({', '.join(protocol['strata'])}), seed {protocol['seed']}.",
        ]
        if protocol.get("holdout"):
            lines.append(f"Cities reserved for evaluation: {', '.join(map(str, protocol['holdout']))}.")
        verification = report.get("sample_verification")
        if verification:
            lines.append(
                f"Sample verification: {verification['examined']} of {verification['drawn']} drawn units examined"
                + ("; the sample matches its protocol." if verification["matches"] else
                   f"; {len(verification['not_drawn'])} examined units were not drawn and "
                   f"{len(verification['not_examined'])} drawn units were not examined — "
                   "this is not a held-out estimate.")
            )

    lines += ["", "## Components", "",
              "| Part of the rule | Examined | False pass | False fail | Unknown | User's accuracy | "
              "Producer's accuracy | Published | Corrected | Comparable |",
              "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for flag, result in report["criteria"].items():
        if not result.get("available"):
            lines.append(f"| {flag} | — | — | — | — | — | — | — | — | no: {result.get('reason', '')} |")
            continue
        evidence = result.get("evidence", {})
        lines.append(
            f"| {result['label']} | {result['examined']} | {result['false_pass']} | {result['false_fail']} | "
            f"{result['unknown_predicted_examined']} | {_interval(result['users_accuracy_pass'])} | "
            f"{_interval(result['producers_accuracy_pass'])} | {_pct(result['published_pass_rate'])} | "
            f"{_interval(result['corrected_pass_rate'])} | {'yes' if evidence.get('sufficient') else 'no'} |"
        )
    lines += ["", "Published is the rate the run reports over the units it could evaluate; corrected is the "
                  "rate estimated from the reference sample, weighted back to the population.", ""]

    errors = [(r["label"], r["value_errors"], r.get("value_column"), r["units"])
              for r in report["criteria"].values() if r.get("available") and r.get("value_errors")]
    if errors:
        lines += ["## Measurement error", "",
                  "| Part of the rule | Column | n | Bias | MAE | RMSE |", "| --- | --- | --- | --- | --- | --- |"]
        for label, stats, column, units in errors:
            def fmt(value, signed=False):
                if value is None or value != value:
                    return "—"
                return f"{value:+.2f} {units}" if signed else f"{value:.2f} {units}"

            lines.append(f"| {label} | `{column}` | {stats['n']} | {fmt(stats['bias'], signed=True)} | "
                         f"{fmt(stats['mae'])} | {fmt(stats['rmse'])} |")
        lines.append("")

    near = [(r["label"], r["near_threshold"], r["units"]) for r in report["criteria"].values()
            if r.get("available") and r.get("near_threshold", {}).get("disagreements")
            and r["near_threshold"].get("near") is not None]
    if near:
        lines += ["## Disagreements near the threshold", ""]
        for label, stats, units in near:
            lines.append(
                f"- **{label}**: {stats['near']} of {stats['disagreements']} disagreements lie within "
                f"±{stats['band']:g} {units} of the threshold "
                f"({_pct(stats['share_near'])} — the threshold falling inside the measurement's own error, "
                "rather than a failure to measure)."
            )
        lines.append("")

    span = report["sensitivity"]["span"]
    lines += ["## The settings, not the city", ""]
    if span.get("points") is not None:
        lines.append(
            f"Across {span['combinations']} combinations of settings this table supports, the combined pass "
            f"rate runs from **{span['lowest']:.1f}%** to **{span['highest']:.1f}%** — a span of "
            f"**{span['points']:.1f} points**."
        )
    else:
        lines.append("The table does not carry all three parts of the rule, so no combined rate can be varied.")
    not_varied = report["sensitivity"].get("not_varied") or []
    not_measured = report["sensitivity"].get("not_measured") or []
    if not_varied:
        lines.append(f"Parts of the rule the run published only one setting for, and so could not be varied: "
                     f"{', '.join(not_varied)}.")
    if not_measured:
        lines.append(f"Parts of the rule absent from the table altogether: {', '.join(not_measured)}.")
    lines += ["", report["sensitivity"]["note"], ""]
    for criterion, options in report["sensitivity"]["per_criterion"].items():
        lines.append(f"- The {criterion}: " + ", ".join(
            f"{o['setting']} {o['pass_rate']:.1f}%" if o["pass_rate"] is not None else f"{o['setting']} —"
            for o in options
        ))
    lines.append("")

    if report.get("detection", {}).get("available"):
        d = report["detection"]
        lines += ["## Tree detection", "",
                  f"- {d['matched']} of {d['n_ref']} reference trees matched "
                  f"(recall {_pct(d.get('recall'))}" + (f", precision {_pct(d.get('precision'))}" if d.get("precision") is not None else "")
                  + ")."]
        if d.get("height_rmse") is not None:
            lines.append(f"- Height error: bias {d['height_bias']:+.2f} m, RMSE {d['height_rmse']:.2f} m.")
        if not d.get("complete_reference"):
            lines.append("- The reference is incomplete (a street-tree inventory omits private trees), so "
                         "precision is not reported: an unmatched detection in a garden is not an error.")
        lines.append("")

    if report.get("local_target"):
        target = report["local_target"]
        lines += ["## Locally adopted vegetation target", "",
                  f"- **{target.get('name', 'local target')}** "
                  f"({target.get('adopted_by') or 'adopting body unrecorded'}): "
                  f"{target.get('column')} {'≥' if target.get('comparison', 'ge') == 'ge' else '≤'} "
                  f"{target.get('threshold')} {target.get('units') or ''}".rstrip() + ".",
                  "- Reported beside tree canopy, never inside the rule's 30: a target met by irrigated grass "
                  "or by drought-adapted shrub is a different claim from a canopy share, and folding the two "
                  "together would make two cities' \"30\" incomparable.", ""]

    if report.get("cities"):
        lines += ["## Per-city summary", "",
                  "| City | Published units | Examined | Settings span | Comparable parts of the rule |",
                  "| --- | --- | --- | --- | --- |"]
        for city, info in report["cities"].items():
            city_span = (info.get("sensitivity") or {}).get("span") or {}
            span_txt = (
                f"{city_span['lowest']:.1f}–{city_span['highest']:.1f}% ({city_span['points']:.1f} pts)"
                if city_span.get("points") is not None else "—"
            )
            city_comp = sorted(
                flag for flag, res in (info.get("criteria") or {}).items()
                if res.get("evidence", {}).get("sufficient")
            )
            lines.append(
                f"| {city} | {info.get('units', 0)} | {info.get('examined', 0)} | "
                f"{span_txt} | {', '.join(city_comp) if city_comp else 'none'} |"
            )
        lines.append("")

    unsupported = {flag: result["evidence"]["reasons"]
                   for flag, result in report["criteria"].items()
                   if not result.get("evidence", {}).get("sufficient")}
    lines += ["## Where the evidence runs out", ""]
    if not unsupported:
        lines.append("Every part of the rule assessed here meets the stated evidence rule.")
    for flag, reasons in unsupported.items():
        lines.append(f"- **{flag}** — " + "; ".join(reasons) + ".")
    for criterion in report["sensitivity"].get("not_varied") or []:
        lines.append(
            f"- **the {criterion}** — the run published one setting for it, so this study cannot say "
            "how much of its figure that choice is worth. Re-running Merge under the alternative settles it."
        )
    for criterion in report["sensitivity"].get("not_measured") or []:
        lines.append(f"- **the {criterion}** — absent from the table: the run did not measure it at all.")
    lines += ["", "A figure listed here should not be used to compare this study with another one.", ""]
    return "\n".join(lines)


def _json_safe(obj):
    """Replace NaN/Inf floats with None and unwrap numpy scalars for strict RFC 8259 JSON."""
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_json_safe(v) for v in obj]
    if isinstance(obj, (bool, np.bool_)):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        v = float(obj)
        return None if (math.isnan(v) or math.isinf(v)) else v
    return obj


def write_report(directory: Path, report: dict, stem: str = "assessment") -> dict[str, Path]:
    """Write the assessment as JSON and as markdown. Returns both paths."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    paths = {"json": directory / f"{stem}.json", "markdown": directory / f"{stem}.md"}
    paths["json"].write_text(json.dumps(_json_safe(report), indent=2, allow_nan=False, default=str))
    paths["markdown"].write_text(render_markdown(report))
    return paths
