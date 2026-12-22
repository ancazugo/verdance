"""Drawing a reference sample, and proving it was drawn before the results were seen.

Two things make an assessment credible, and neither is arithmetic. The sample
has to cover the kinds of place the study contains rather than the kinds it
finds convenient — high-rise and low-rise districts, informal settlements, dry
climates, steep terrain, islands — and the cities it is judged on have to be
chosen before anything is tuned to them. Both are recorded here as a
*protocol*: the strata, the allocation, the seed, the cities held out, and a
fingerprint of the population the sample was drawn from.

The protocol is what makes the draw checkable. Sampling is deterministic in
(seed, strata, sorted unit ids), so `verify_sample` can redraw it and confirm
that the units examined are the units the protocol chose — a sample quietly
reshaped around the answer no longer matches its own protocol, and the
assessment says so instead of reporting an accuracy it cannot support.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date
from hashlib import sha1
from pathlib import Path

import numpy as np
import pandas as pd
from loguru import logger

#: How the sample is spread across strata.
#:
#: - `proportional` — each stratum gets a share of the sample equal to its
#:   share of the population. Simple, and the overall estimate needs no
#:   weighting, but a small stratum (an informal settlement that is 2 % of the
#:   footprints) gets too few units to say anything about.
#: - `equal` — every stratum gets the same number, which is what a comparison
#:   *between* strata needs.
#: - `neyman` — more units where the attribute varies most, i.e. where the
#:   predicted pass share is nearest a half. Cheapest route to a tight overall
#:   interval, and the worst for the small strata.
ALLOCATIONS = ("proportional", "equal", "neyman")

#: Below this many reference units a stratum cannot support an estimate of its
#: own. 30 is a floor, not a recommendation: Olofsson et al. suggest 50-100 per
#: class where a per-class accuracy is wanted.
DEFAULT_MIN_PER_STRATUM = 30


@dataclass(frozen=True)
class SampleDesign:
    """A sampling protocol: what is being sampled, how, and what is held out."""

    strata: list[str]
    """Columns whose combination defines a stratum (e.g. `["city", "built_form"]`)."""
    size: int
    """Total reference units to examine."""
    allocation: str = "proportional"
    seed: int = 0
    """Any integer; the draw is reproducible from it."""
    holdout: list[str] = field(default_factory=list)
    """Cities reserved for evaluation, never used for tuning."""
    city_column: str | None = None
    """Which column names the city. Required where `holdout` is set."""
    min_per_stratum: int = DEFAULT_MIN_PER_STRATUM
    created: str = ""
    """The date the protocol was written, as the report cites it."""
    note: str = ""
    """What the sample is for, and anything about the reference data's limits."""

    def validate(self) -> None:
        """Refuse a design that cannot be executed, naming what is wrong with it."""
        if not self.strata:
            raise ValueError("A sample design needs at least one stratum column")
        if self.allocation not in ALLOCATIONS:
            raise ValueError(f"allocation must be one of {list(ALLOCATIONS)}, got {self.allocation!r}")
        if self.size <= 0:
            raise ValueError(f"size must be a positive number of reference units, got {self.size}")
        if self.min_per_stratum < 1:
            raise ValueError(f"min_per_stratum must be at least 1, got {self.min_per_stratum}")
        if self.holdout and not self.city_column:
            raise ValueError("holdout names cities to reserve, so city_column must say which column holds them")


def stratum_key(frame: pd.DataFrame, strata: list[str]) -> pd.Series:
    """One string per row identifying its stratum, from the strata columns."""
    missing = [column for column in strata if column not in frame.columns]
    if missing:
        raise ValueError(f"The sampling frame has no column(s) {missing} to stratify by")
    return frame[strata].astype("string").fillna("(unrecorded)").agg(" | ".join, axis=1)


def allocate(sizes: dict[str, int], design: SampleDesign, spread: dict[str, float] | None = None) -> dict[str, int]:
    """How many units to examine in each stratum, under the design's allocation.

    Every stratum present in the population gets at least `min_per_stratum`
    units, or all of its units where it holds fewer — a stratum sampled at its
    proportional share would otherwise contribute an estimate with no interval,
    which is worse than an explicit "this stratum is too small to sample".
    `spread` gives Neyman's per-stratum standard deviation, for which the
    predicted pass share is the natural stand-in.
    """
    populated = {name: size for name, size in sizes.items() if size > 0}
    if not populated:
        return {}
    out = {name: min(size, design.min_per_stratum) for name, size in populated.items()}
    total_pop = sum(populated.values())
    target = min(design.size, total_pop)
    if sum(out.values()) >= target:
        if sum(out.values()) > design.size:
            logger.warning(
                f"A sample of {design.size} cannot give {design.min_per_stratum} units to each of "
                f"{len(populated)} strata; every stratum gets its floor and the sample is "
                f"{sum(out.values())} units instead"
            )
        return out

    # Iteratively distribute the remaining budget across uncapped strata so a
    # small stratum hitting its population size redistributes its surplus rather
    # than silently shrinking the sample.
    while sum(out.values()) < target:
        open_strata = {name: populated[name] - out[name] for name in populated if out[name] < populated[name]}
        if not open_strata:
            break
        remaining = target - sum(out.values())
        if design.allocation == "equal":
            shares = {name: 1.0 for name in open_strata}
        elif design.allocation == "neyman":
            sp = spread or {}
            shares = {name: populated[name] * max(sp.get(name, 0.5), 1e-9) for name in open_strata}
        else:
            shares = {name: float(populated[name]) for name in open_strata}

        total_share = sum(shares.values())
        extra = {name: remaining * share / total_share for name, share in shares.items()}
        capped_any = False
        for name, value in extra.items():
            if value >= open_strata[name]:
                out[name] = populated[name]
                capped_any = True
        if capped_any:
            continue
        for name, value in extra.items():
            out[name] += int(value)
        # Hand the rounding remainder to the strata with the largest fractional part,
        # so the sample is exactly the size that was asked for.
        short = target - sum(out.values())
        for name in sorted(extra, key=lambda n: (-(extra[n] % 1), n))[:max(0, short)]:
            out[name] += 1
        break
    return out


def frame_fingerprint(frame: pd.DataFrame, id_column: str) -> dict:
    """Identity of the population a sample was drawn from: its size and a hash of its ids.

    The report cites this so an assessment cannot be quietly re-run against a
    different set of buildings than the one its protocol describes.
    """
    ids = sorted(frame[id_column].astype("string").dropna().unique())
    digest = sha1("\n".join(ids).encode()).hexdigest()[:12]
    return {"id_column": id_column, "units": len(ids), "digest": digest}


def draw_sample(frame: pd.DataFrame, design: SampleDesign, id_column: str) -> pd.DataFrame:
    """Draw the reference sample, deterministically in (seed, strata, sorted ids).

    Returns the sampled rows with a `stratum` column and the number of units
    the stratum holds in the population (`stratum_population`), which the
    accuracy estimators need in order to weight the sample back to the city.
    """
    design.validate()
    frame = frame.copy()
    frame["stratum"] = stratum_key(frame, design.strata)
    sizes = frame["stratum"].value_counts().to_dict()
    spread: dict[str, float] | None = None
    if design.allocation == "neyman":
        # Per-stratum Bernoulli standard deviation sqrt(p * (1 - p)) from the
        # run's predicted pass flag so Neyman places more units in strata near
        # 50 % pass share rather than collapsing to proportional allocation.
        flag_col = next(
            (c for c in ("meets_3_30_300", "meets_3", "meets_30", "meets_300") if c in frame.columns),
            None,
        )
        if flag_col is not None:
            spread = {}
            for s_name, grp in frame.groupby("stratum"):
                vals = grp[flag_col].dropna()
                if len(vals):
                    p = float((vals == True).mean())  # noqa: E712
                    spread[s_name] = float(np.sqrt(max(p * (1.0 - p), 0.0)))
                else:
                    spread[s_name] = 0.5
    quotas = allocate(sizes, design, spread=spread)
    picked = []
    for stratum, quota in sorted(quotas.items()):
        rows = frame[frame["stratum"] == stratum].sort_values(id_column, kind="stable")
        if quota >= len(rows):
            picked.append(rows)
            continue
        # One generator per stratum, seeded by the stratum's name, so adding a
        # stratum does not reshuffle the units drawn in the others.
        seed = int.from_bytes(sha1(f"{design.seed}:{stratum}".encode()).digest()[:8], "big")
        chosen = np.random.default_rng(seed).choice(len(rows), size=quota, replace=False)
        picked.append(rows.iloc[sorted(chosen)])
    sample = pd.concat(picked).reset_index(drop=True) if picked else frame.iloc[:0].copy()
    sample["stratum_population"] = sample["stratum"].map(sizes).astype("int64")
    return sample


def split_holdout(frame: pd.DataFrame, design: SampleDesign) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(tuning, evaluation) halves of a frame, by the design's reserved cities.

    A city named in `holdout` but absent from the frame is reported rather than
    ignored: a held-out city that was never measured is not evidence, and an
    assessment that silently drops it claims coverage it does not have.
    """
    design.validate()
    if not design.holdout:
        return frame, frame.iloc[:0].copy()
    cities = frame[design.city_column].astype("string")
    reserved = cities.isin([str(city) for city in design.holdout])
    absent = sorted(set(map(str, design.holdout)) - set(cities.dropna().unique()))
    if absent:
        logger.warning(f"Held-out cities {absent} are not in the frame at all — they contribute no evidence")
    return frame[~reserved].copy(), frame[reserved].copy()


def write_protocol(path: Path, design: SampleDesign, fingerprint: dict) -> dict:
    """Write the protocol a sample was drawn under. Returns what was written."""
    design.validate()
    record = {
        "design": asdict(design),
        "frame": fingerprint,
        "written": design.created or date.today().isoformat(),
    }
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2))
    return record


def read_protocol(path: Path) -> tuple[SampleDesign, dict]:
    """The design and the frame fingerprint a protocol file records."""
    record = json.loads(Path(path).read_text())
    design = SampleDesign(**record["design"])
    design.validate()
    return design, record.get("frame", {})


def verify_sample(frame: pd.DataFrame, design: SampleDesign, examined_ids, id_column: str) -> dict:
    """Whether the units examined are the units the protocol drew.

    Returns the two differences by name — units the protocol chose that were
    never examined, and units examined that it never chose. Both are ordinary
    in field work (a surveyed address turns out to be demolished), which is why
    this reports them rather than refusing: what it rules out is a sample
    *reshaped* after the fact, where neither set is small.
    """
    # The protocol's draw was made within the reserved cities where it names
    # any, so verification has to look at the same frame or every unit it
    # examined would read as one the protocol never chose.
    population = split_holdout(frame, design)[1] if design.holdout else frame
    drawn = set(draw_sample(population, design, id_column)[id_column].astype("string"))
    examined = {str(unit) for unit in examined_ids}
    missing, extra = sorted(drawn - examined), sorted(examined - drawn)
    return {
        "drawn": len(drawn), "examined": len(examined),
        "not_examined": missing, "not_drawn": extra,
        "matches": not missing and not extra,
    }
