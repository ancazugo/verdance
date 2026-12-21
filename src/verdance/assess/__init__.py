"""Assessing a finished run against independent observations.

`verdance.validation` checks the *inputs* — that a tree file is in the CRS it
claims, that a canopy raster holds what it says. This package checks the
*output*: whether a building the run calls compliant is compliant, how far the
published pass rate moves once that error is accounted for, and how much of the
figure was the analyst's choice of settings rather than the city.

Four pieces, usable separately:

- `sampling` — the protocol: strata, allocation, reserved cities, and a draw
  that can be verified against it afterwards.
- `accuracy` — the estimators, following Olofsson et al. (2014): user's and
  producer's accuracy, overall accuracy, and a pass rate corrected for
  classification error, each with an interval.
- `components` — the comparison itself, criterion by criterion, including the
  share of disagreements that are threshold effects.
- `sensitivity` — the same buildings read under every setting the run
  published columns for, and the span between the answers.
- `report` — the assembled assessment, and where its evidence runs out.
"""

from .accuracy import (
    Estimate,
    overall_accuracy,
    producers_accuracy,
    proportion,
    stratified_proportion,
    users_accuracy,
    wilson_interval,
)
from .components import CRITERIA, assess_criterion, assess_detection, class_population
from .report import EvidenceRule, assess_run, render_markdown, write_report
from .sampling import SampleDesign, draw_sample, read_protocol, split_holdout, verify_sample, write_protocol
from .sensitivity import available_settings, sensitivity

__all__ = [
    "CRITERIA", "Estimate", "EvidenceRule", "SampleDesign",
    "assess_criterion", "assess_detection", "assess_run", "available_settings", "class_population",
    "draw_sample", "overall_accuracy", "producers_accuracy", "proportion", "read_protocol",
    "render_markdown", "sensitivity", "split_holdout", "stratified_proportion", "users_accuracy",
    "verify_sample", "wilson_interval", "write_protocol", "write_report",
]
