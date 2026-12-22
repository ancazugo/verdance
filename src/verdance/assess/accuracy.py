"""Accuracy estimators for comparing a published flag with an independent observation.

A pass rate is a measurement, and a measurement without an interval is a claim.
The estimators here follow Olofsson et al. (2014), *Good practices for
estimating area and assessing accuracy of land change*
(https://doi.org/10.1016/j.rse.2014.02.015), whose design is the one this
assessment uses: the reference sample is drawn within the *mapped* classes —
here the buildings the run published as passing and as failing — so each class
is sampled at a rate the analyst chooses rather than at the rate it happens to
occur. Everything then has to be re-weighted back to the population by
`W_i = N_i / N`, which is what separates the corrected pass rate from the raw
share of the sample.

Three numbers come out of that design, and they answer different questions:

- **user's accuracy** of the pass class — of the buildings the run calls
  passing, the share that really pass. One minus this is the false-pass rate.
- **producer's accuracy** of the pass class — of the buildings that really
  pass, the share the run finds. One minus this is the false-fail rate.
- **the corrected pass rate** — the share of the population that really
  passes, estimated from the sample rather than from the map. This is the
  figure a city should be compared on, and it is not the published one.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass

#: Two-sided 95 % normal quantile, the default interval everywhere here.
Z95 = 1.959963984540054


@dataclass(frozen=True)
class Estimate:
    """A proportion with its standard error and confidence interval.

    `se` and the interval are `nan` where the sample cannot support one — a
    stratum of a single unit has no within-stratum variance to estimate, and
    saying so is the point. `n` is the sample the estimate rests on.
    """

    value: float
    se: float
    lo: float
    hi: float
    n: int

    @property
    def half_width(self) -> float:
        """Half the interval's width in the same units, or `nan` where there is none."""
        if math.isnan(self.lo) or math.isnan(self.hi):
            return float("nan")
        return (self.hi - self.lo) / 2

    def as_dict(self) -> dict:
        """The estimate as plain data, for the report's JSON."""
        return {**asdict(self), "half_width": self.half_width}


_NO_ESTIMATE = Estimate(float("nan"), float("nan"), float("nan"), float("nan"), 0)


def wilson_interval(successes: int, n: int, z: float = Z95) -> tuple[float, float]:
    """Wilson score interval for a binomial proportion.

    Not the textbook `p ± z·sqrt(p(1-p)/n)`: that interval runs past 0 and 1,
    and collapses to zero width exactly where an assessment most needs one —
    a sample in which every unit agreed. The Wilson interval stays inside
    [0, 1] and keeps a width when `p` is 0 or 1, which is the honest reading of
    "no errors in 40 units".
    """
    if n <= 0:
        return (float("nan"), float("nan"))
    p = successes / n
    denom = 1 + z**2 / n
    centre = (p + z**2 / (2 * n)) / denom
    spread = z * math.sqrt(p * (1 - p) / n + z**2 / (4 * n**2)) / denom
    return (max(0.0, centre - spread), min(1.0, centre + spread))


def proportion(successes: int, n: int, z: float = Z95) -> Estimate:
    """A simple proportion with a Wilson interval, for an unstratified sample."""
    if n <= 0:
        return _NO_ESTIMATE
    p = successes / n
    lo, hi = wilson_interval(successes, n, z)
    se = math.sqrt(p * (1 - p) / n) if n else float("nan")
    return Estimate(p, se, lo, hi, n)


def stratified_proportion(
    hits: dict[str, int],
    sampled: dict[str, int],
    population: dict[str, int],
    z: float = Z95,
    require_all: bool = True,
) -> Estimate:
    """A population proportion from a stratified sample (Olofsson eq. 9-10).

    `hits` counts the sampled units in each stratum with the attribute,
    `sampled` the units examined in that stratum, and `population` how many
    units the stratum holds in the whole study. The estimate is
    `Σ_h W_h · (hits_h / sampled_h)` with `W_h = N_h / N`, so a stratum
    deliberately over-sampled — which is the point of this design — does not
    speak for more of the city than it holds.

    A stratum present in `population` but absent from `sampled` is not ignored:
    it has no estimate, so neither does the total, and the result's `se` is
    `nan`. Dropping it would silently report the rest of the city as the whole.
    With `require_all=False` the estimate is made over the strata that *were*
    sampled, renormalised to them — for the caller that publishes the share of
    the population those strata hold beside it, so the narrowed claim is
    visible rather than implied.
    """
    if not require_all:
        population = {name: size for name, size in population.items() if sampled.get(name, 0) > 0}
    total_population = sum(population.values())
    if total_population <= 0:
        return _NO_ESTIMATE
    estimate = 0.0
    variance = 0.0
    examined = 0
    for stratum, size in population.items():
        if size <= 0:
            continue
        weight = size / total_population
        n_h = sampled.get(stratum, 0)
        if n_h <= 0:
            return Estimate(float("nan"), float("nan"), float("nan"), float("nan"), sum(sampled.values()))
        share = hits.get(stratum, 0) / n_h
        estimate += weight * share
        examined += n_h
        if n_h > 1:
            variance += weight**2 * share * (1 - share) / (n_h - 1)
        elif n_h == 1 and size == 1:
            # Entire single-unit stratum was censused: zero sampling variance.
            variance += 0.0
        else:
            variance += float("nan")
    se = math.sqrt(variance) if variance == variance else float("nan")
    if se != se:
        return Estimate(estimate, float("nan"), float("nan"), float("nan"), examined)
    return Estimate(estimate, se, max(0.0, estimate - z * se), min(1.0, estimate + z * se), examined)


def users_accuracy(agreeing: int, sampled: int, z: float = Z95) -> Estimate:
    """Of the units the run put in a class, the share that belong to it (Olofsson eq. 6).

    With the sample drawn inside the mapped class, this is a simple proportion
    of that class, so its interval is the Wilson one — no weighting is needed
    for a figure that is *about* the mapped class rather than about the city.
    """
    return proportion(agreeing, sampled, z)


def producers_accuracy(
    counts: dict[str, dict[str, int]],
    population: dict[str, int],
    target: str,
    z: float = Z95,
) -> Estimate:
    """Of the units that really belong to a class, the share the run finds (Olofsson eq. 7).

    `counts[mapped][reference]` is the sampled cross-tabulation; `population`
    how many units the run published in each mapped class. Unlike user's
    accuracy this one needs the weights: the units the run *missed* are sitting
    in the other mapped classes, which were sampled at a different rate.

    The variance is Olofsson's eq. (7), which has two parts — the uncertainty
    in the target class's own user's accuracy, and the uncertainty in how many
    members of the class the other classes are hiding.
    """
    n_target = sum(counts.get(target, {}).values())
    if n_target <= 1 or population.get(target, 0) <= 0:
        return _NO_ESTIMATE
    # N̂_·j: the population of the reference class, estimated class by class.
    estimated = 0.0
    for mapped, size in population.items():
        if size <= 0:
            continue
        n_i = sum(counts.get(mapped, {}).values())
        if n_i <= 0:
            return _NO_ESTIMATE
        estimated += size * counts.get(mapped, {}).get(target, 0) / n_i
    if estimated <= 0:
        return _NO_ESTIMATE
    n_jj = counts[target].get(target, 0)
    value = population[target] * n_jj / n_target / estimated
    u_j = n_jj / n_target
    variance = population[target] ** 2 * (1 - value) ** 2 * u_j * (1 - u_j) / (n_target - 1)
    for mapped, size in population.items():
        if mapped == target or size <= 0:
            continue
        n_i = sum(counts.get(mapped, {}).values())
        if n_i <= 1:
            if n_i == 1 and size == 1:
                continue
            return Estimate(min(1.0, value), float("nan"), float("nan"), float("nan"), n_target)
        share = counts.get(mapped, {}).get(target, 0) / n_i
        variance += value**2 * size**2 * share * (1 - share) / (n_i - 1)
    se = math.sqrt(variance) / estimated
    value = min(1.0, value)
    return Estimate(value, se, max(0.0, value - z * se), min(1.0, value + z * se), n_target)


def overall_accuracy(
    counts: dict[str, dict[str, int]],
    population: dict[str, int],
    z: float = Z95,
) -> Estimate:
    """The share of the *population* the run classifies correctly (Olofsson eq. 5).

    Not the share of the sample: a design that examines every published pass
    and one failure in a hundred would otherwise report the accuracy of the
    passes as the accuracy of the city.
    """
    hits = {mapped: counts.get(mapped, {}).get(mapped, 0) for mapped in population}
    sampled = {mapped: sum(counts.get(mapped, {}).values()) for mapped in population}
    return stratified_proportion(hits, sampled, population, z)
