"""Which satellite images Spectral measures from, and how it combines them.

The config's `spectral` section, the command's options and the defaults of the
chosen source come together here, so both sources and `run-all` read one answer.
"""

import re
from dataclasses import dataclass, fields, replace
from datetime import date

from ..config.schema import SpectralConfig
from .spectral import CLOUD_MASKS, date_windows, parse_month_day

SOURCES = ("aws", "earth_engine")
DEFAULT_PERIOD = ("2024-01-01", "2024-12-31")
DEFAULT_IMAGERY = "COPERNICUS/S2_HARMONIZED"
FIRST_YEAR = {"aws": 2015, "earth_engine": 1972}  # Sentinel-2's launch and Landsat's
_DEFAULTS = {
    # Pixels are screened one by one, so a half-cloudy image still helps, and
    # one missed cloud cannot decide a median as it can a maximum.
    "aws": {"max_cloud": 60.0, "cloud_mask": "scl", "composite": "median", "end_date": "2025-01-01"},
    # What Spectral used before there was a choice of source: earlier studies depend on it.
    "earth_engine": {"max_cloud": 10.0, "cloud_mask": "cloud_score_plus", "composite": "max"},
}


@dataclass(frozen=True)
class SpectralSettings:
    """The settings one Spectral run uses, with every default filled in."""

    source: str
    windows: list[tuple[str, str]]
    max_cloud: float
    cloud_mask: str
    mask_shadows: bool
    min_observations: int
    composite: str
    indexes: list[str]
    imagery_ee_path: str
    cloud_score_band: str
    cloud_score_threshold: float

    def params(self) -> dict:
        """The run's record: what it used, without the settings the source does not read."""
        out = {
            "source": self.source, "windows": [list(w) for w in self.windows], "cloud_coverage": self.max_cloud,
            "spectral_indexes": list(self.indexes), "composite": self.composite, "cloud_mask": self.cloud_mask,
            "mask_shadows": self.mask_shadows, "min_observations": self.min_observations,
        }
        if self.source == "earth_engine":
            out |= {
                "imagery_ee_path": self.imagery_ee_path, "cloud_score_band": self.cloud_score_band,
                "cloud_score_threshold": self.cloud_score_threshold,
            }
        return out


def sensor_name(params: dict) -> str | None:
    """What took the images, from a run's record. Records without a source are Earth Engine's."""
    return "Sentinel-2 L2A" if params.get("source") == "aws" else params.get("imagery_ee_path")


def parse_composite(value: str) -> float | None:
    """The quantile a composite keeps (`max` is 1, `median` 0.5, `p90` 0.9), or None for `mean`."""
    named = {"max": 1.0, "median": 0.5, "mean": None}
    if isinstance(value, str):
        if value in named:
            return named[value]
        if (m := re.fullmatch(r"p(\d{1,2})", value)) and int(m.group(1)) > 0:
            return int(m.group(1)) / 100
    raise ValueError(f"spectral.composite must be max, median, mean or a percentile such as p90, got {value!r}")


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _source(spec: SpectralConfig, imagery_ee_path: str | None) -> str:
    only_earth_engine = (
        "cloud_mask 'cloud_score_plus'" if spec.cloud_mask == "cloud_score_plus"
        else "--imagery_ee_path" if imagery_ee_path else None
    )
    if spec.source is None:
        tuned = spec.cloud_score_threshold is not None or spec.cloud_score_band is not None
        return "earth_engine" if only_earth_engine or tuned else "aws"
    if spec.source not in SOURCES:
        raise ValueError(f"spectral.source must be one of {list(SOURCES)}, got {spec.source!r}")
    if spec.source == "aws" and only_earth_engine:
        raise ValueError(f"{only_earth_engine} needs spectral.source 'earth_engine'; the open archive (aws) has no such data")
    return spec.source


def _check(spec: SpectralConfig, source: str, first_year: int) -> None:
    """Refuse a setting that cannot be used, by its config name."""
    if spec.cloud_mask not in CLOUD_MASKS:
        raise ValueError(f"spectral.cloud_mask must be one of {list(CLOUD_MASKS)}, got {spec.cloud_mask!r}")
    if isinstance(spec.max_cloud, bool) or not isinstance(spec.max_cloud, (int, float)) or not 0 <= spec.max_cloud <= 100:
        raise ValueError(f"spectral.max_cloud must be a percentage between 0 and 100, got {spec.max_cloud!r}")
    threshold = spec.cloud_score_threshold
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0.0 <= threshold <= 1.0:
        raise ValueError(f"spectral.cloud_score_threshold must be between 0 and 1, got {threshold!r}")
    if spec.cloud_score_band not in ("cs", "cs_cdf"):
        raise ValueError(f"spectral.cloud_score_band must be 'cs' or 'cs_cdf', got {spec.cloud_score_band!r}")
    if not isinstance(spec.mask_shadows, bool):
        raise ValueError(f"spectral.mask_shadows must be true or false, got {spec.mask_shadows!r}")
    if not _is_int(spec.min_observations) or spec.min_observations < 1:
        raise ValueError(f"spectral.min_observations must be a whole number of observations >= 1, got {spec.min_observations!r}")
    parse_composite(spec.composite)
    names = spec.indexes
    if not isinstance(names, list) or not names or any(not isinstance(n, str) for n in names) or len(set(names)) < len(names):
        raise ValueError(f"the spectral indices must be a list of one or more different names, e.g. [NDVI, NDWI], got {names!r}")

    if not isinstance(spec.years, list) or any(not _is_int(y) for y in spec.years):
        raise ValueError(f"spectral.years must be a list of whole years, got {spec.years!r}")
    if early := [y for y in spec.years if not first_year <= y <= 9998]:
        raise ValueError(f"spectral.years: there are no images from {early[0]} (the first are from {first_year})")
    if not isinstance(spec.months, list) or any(not _is_int(m) or not 1 <= m <= 12 for m in spec.months):
        raise ValueError(f"spectral.months must be a list of month numbers from 1 to 12, got {spec.months!r}")
    for name in ("season_start", "season_end"):
        if getattr(spec, name) is not None:
            parse_month_day(getattr(spec, name), f"spectral.{name}")
    if bool(spec.season_start) != bool(spec.season_end):
        raise ValueError("spectral.season_start and season_end must be set together (both MM-DD, or neither)")
    if spec.season_start and not spec.years:
        raise ValueError(
            "spectral.years must list the calendar years each season begins in, e.g. [2022, 2023] — "
            "a season window without a year is not a date range"
        )
    if spec.season_start and spec.months:
        raise ValueError("spectral.months and spectral.season_start both say which part of the year; set one of them")
    for name in ("start_date", "end_date"):
        value = getattr(spec, name)
        try:
            date.fromisoformat(value)
        except (TypeError, ValueError):
            raise ValueError(f"spectral.{name} must be a date as YYYY-MM-DD in quotes, got {value!r}") from None
    if not spec.years and spec.end_date <= spec.start_date:
        raise ValueError(
            f"spectral.end_date ({spec.end_date}) must be after start_date ({spec.start_date}); set both to choose a period"
        )


def resolve(
    spec: SpectralConfig, *, imagery_ee_path: str | None = None, loading: bool = False, **options
) -> SpectralSettings:
    """The settings of a run: command `options` over the config over the source's defaults.

    `options` are named as in the config; None or an empty list means not given.
    Saying *when* on the command replaces the config's answer: dates replace
    its years and season, and months and season replace each other. `loading`
    is for a config on its own, when the command may still choose a source
    with earlier images.
    """
    unknown = set(options) - {f.name for f in fields(SpectralConfig)}
    if unknown:
        raise TypeError(f"unknown spectral options {sorted(unknown)}")
    given = {k: v for k, v in options.items() if v is not None and v != []}
    if "years" in given and {"start_date", "end_date"} & given.keys():
        raise ValueError("--years and --start_date or --end_date both say when; give one of them")
    dropped: dict = {}
    if {"start_date", "end_date"} & given.keys():
        dropped |= {"years": [], "season_start": None, "season_end": None}
    if "months" in given:
        dropped |= {"season_start": None, "season_end": None}
    elif {"season_start", "season_end"} & given.keys():
        dropped |= {"months": []}
    spec = replace(spec, **(dropped | given))

    source = _source(spec, imagery_ee_path)
    defaults = {
        "start_date": DEFAULT_PERIOD[0], "end_date": DEFAULT_PERIOD[1], "cloud_score_threshold": 0.6, "cloud_score_band": "cs_cdf",
    } | _DEFAULTS[source]
    first_year = min(FIRST_YEAR.values()) if loading and spec.source is None else FIRST_YEAR[source]
    spec = replace(spec, **{k: v for k, v in defaults.items() if getattr(spec, k) is None})
    _check(spec, source, first_year)
    windows = date_windows(
        spec.start_date, spec.end_date,
        season_start=spec.season_start, season_end=spec.season_end, years=spec.years, months=spec.months,
    )
    return SpectralSettings(
        source=source, windows=windows, max_cloud=float(spec.max_cloud), cloud_mask=spec.cloud_mask,
        mask_shadows=spec.mask_shadows, min_observations=spec.min_observations, composite=spec.composite,
        indexes=list(spec.indexes), imagery_ee_path=imagery_ee_path or DEFAULT_IMAGERY,
        cloud_score_band=spec.cloud_score_band, cloud_score_threshold=spec.cloud_score_threshold,
    )
