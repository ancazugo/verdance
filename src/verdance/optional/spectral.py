"""
Google Earth Engine spectral index computation (optional module).
Requires gee_project and gee_boundaries_asset in config.
"""

import calendar
import re
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from loguru import logger
from pathlib import Path
from typing import TYPE_CHECKING

import pandas as pd

if TYPE_CHECKING:
    import ee

#: How a pixel is judged clear. `cloud_score_plus` reads Google's Cloud Score+
#: `cs_cdf` band, which scores clear-sky confidence per pixel and accounts for
#: clouds and their shadows together; `scl` reads Sentinel-2 L2A's own scene
#: classification; `none` keeps the old scene-level-only behaviour, so a study
#: published before per-pixel screening existed can still be reproduced.
CLOUD_MASKS = ("cloud_score_plus", "scl", "none")

#: The Cloud Score+ collection, linked to Sentinel-2 scenes by image index.
CLOUD_SCORE_COLLECTION = "GOOGLE/CLOUD_SCORE_PLUS/V1/S2_HARMONIZED"

#: Sentinel-2 L2A scene classification band, and the classes screened out of it.
SCL_BAND = "SCL"
SCL_DEFECTIVE_CLASSES = (1,)  # saturated or defective pixels
SCL_CLOUD_CLASSES = (8, 9, 10)  # cloud medium probability, cloud high probability, thin cirrus
SCL_SHADOW_CLASSES = (3,)  # cloud shadow

#: Column holding how many clear observations a unit's value was measured from.
OBSERVATIONS_COLUMN = "clear_observations"


def setup_gee(project: str | None = None) -> None:
    """Initialise Google Earth Engine (defaults to GEE_PROJECT_NAME from .env).

    Thin wrapper over verdance.utils.gee.ensure_gee so core code no longer
    depends on this optional module; both share the once-per-process guard.
    """
    from ..utils.gee import ensure_gee

    ensure_gee(project)


def parse_month_day(value: str, where: str) -> tuple[int, int]:
    """The month and day in an `MM-DD` season boundary, or a ValueError naming the field.

    A season is written without a year on purpose: it is the same weeks of
    every year, and which calendar years it is measured over is a separate
    choice (`spectral.years`).
    """
    if not isinstance(value, str) or not re.fullmatch(r"\d{2}-\d{2}", value):
        raise ValueError(f"{where} must be a month and day as MM-DD, e.g. '10-01', got {value!r}")
    month, day = int(value[:2]), int(value[3:])
    try:
        # A leap year, so 02-29 is accepted as a boundary; `_season_end` clamps
        # it in the years that do not have one.
        date(2000, month, day)
    except ValueError as exc:
        raise ValueError(f"{where} is not a real month and day: {value!r}") from exc
    return month, day


def _boundary(year: int, month: int, day: int) -> date:
    """A season boundary in `year`, with 02-29 clamped to the 28th in a common year."""
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def season_windows(season_start: str, season_end: str, years: list[int]) -> list[tuple[str, str]]:
    """One date range per year for a season written as `MM-DD` boundaries.

    Where the closing boundary falls earlier in the year than the opening one,
    the window runs into the next calendar year: `10-01` to `03-31` over 2022
    and 2023 is October 2022 to March 2023 and October 2023 to March 2024. That
    is how a southern-hemisphere growing season is written, and an absolute
    start and end date cannot express it without dragging in the intervening
    winter.

    Both boundaries are inclusive here; the returned end is the following day,
    because Earth Engine's `filterDate` excludes it.
    """
    start_month, start_day = parse_month_day(season_start, "season_start")
    end_month, end_day = parse_month_day(season_end, "season_end")
    wraps = (end_month, end_day) < (start_month, start_day)
    windows = []
    for year in sorted(set(years)):
        opens = _boundary(year, start_month, start_day)
        closes = _boundary(year + 1 if wraps else year, end_month, end_day)
        windows.append((opens.isoformat(), (closes + timedelta(days=1)).isoformat()))
    return windows


def _month_windows(start: str, end: str, months: list[int] | tuple[int, ...]) -> list[tuple[str, str]]:
    """The parts of `start`..`end` (end excluded) that fall in `months`, months in a row joined."""
    opens, closes = date.fromisoformat(start), date.fromisoformat(end)
    windows: list[tuple[date, date]] = []
    first = opens.replace(day=1)
    while first < closes:
        after = date(first.year + first.month // 12, first.month % 12 + 1, 1)
        if first.month in months:
            part = max(first, opens), min(after, closes)
            if windows and windows[-1][1] == part[0]:
                windows[-1] = (windows[-1][0], part[1])
            else:
                windows.append(part)
        first = after
    return [(a.isoformat(), b.isoformat()) for a, b in windows]


def date_windows(
    start_date: str,
    end_date: str,
    *,
    season_start: str | None = None,
    season_end: str | None = None,
    years: list[int] | tuple[int, ...] = (),
    months: list[int] | tuple[int, ...] = (),
) -> list[tuple[str, str]]:
    """The date ranges to query, from the most specific of a season, years and a plain period.

    `months` narrows years or a period to those calendar months; a stretch of
    months across the new year is a season instead. Every range excludes its
    end: `season_end` is inclusive as written and extended by one day, whereas
    a plain `end_date` is passed on as it is.
    """
    if season_start and season_end:
        return season_windows(season_start, season_end, list(years))
    periods = [(f"{y}-01-01", f"{y + 1}-01-01") for y in sorted(set(years))] or [(start_date, end_date)]
    if not months:
        return periods
    windows = [w for start, end in periods for w in _month_windows(start, end, months)]
    if not windows:
        raise ValueError(f"spectral.months {sorted(months)} do not fall between {start_date} and {end_date}")
    return windows


def _window_filter(windows: list[tuple[str, str]]) -> "ee.Filter":
    """An Earth Engine filter matching any of the date windows."""
    import ee

    if not windows:
        raise ValueError("Spectral: no date window to query — set start_date/end_date or spectral.season_start")
    dates = [ee.Filter.date(start, end) for start, end in windows]
    return dates[0] if len(dates) == 1 else ee.Filter.Or(*dates)


def has_band(collection: "ee.ImageCollection", band: str) -> bool:
    """Whether the collection's images carry `band` (one `getInfo` round trip)."""
    try:
        return band in list(collection.first().bandNames().getInfo() or [])
    except Exception:
        logger.warning(f"Spectral: could not read band names, assuming no {band} band")
        return False


def _scl_masker(classes: tuple[int, ...]):
    """Map function dropping pixels the scene classification puts in `classes`."""

    def mask(image):
        scl = image.select(SCL_BAND)
        bad = None
        for value in classes:
            flagged = scl.eq(value)
            bad = flagged if bad is None else bad.Or(flagged)
        return image.updateMask(bad.Not())

    return mask


def screen_clouds(
    collection: "ee.ImageCollection",
    *,
    cloud_mask: str = "cloud_score_plus",
    cloud_score_band: str = "cs_cdf",
    cloud_score_threshold: float = 0.6,
    mask_shadows: bool = True,
    has_scl: bool = False,
) -> "ee.ImageCollection":
    """Mask the cloudy and shadowed *pixels* of each scene, not whole scenes.

    A scene-level cloud percentage keeps or drops an entire image, so the
    clouds inside a kept scene — and the shadows they cast, which read as dark,
    low-index ground — are composited along with the ground. Masking per pixel
    leaves those pixels out of both the composite and the observation count, so
    a unit's value comes from the times it was actually visible.
    """
    if cloud_mask not in CLOUD_MASKS:
        raise ValueError(f"cloud_mask must be one of {list(CLOUD_MASKS)}, got {cloud_mask!r}")
    if cloud_mask == "none":
        logger.warning(
            "Spectral: cloud_mask is 'none' — pixels are screened by scene cloud percentage only, so "
            "clouds and their shadows inside a kept scene stay in the composite"
        )
        return collection
    if cloud_mask == "scl" and not has_scl:
        raise ValueError(
            f"spectral.cloud_mask 'scl' needs the {SCL_BAND} band, which this collection does not carry — "
            "Sentinel-2 surface reflectance (COPERNICUS/S2_SR_HARMONIZED) does, top-of-atmosphere does not. "
            "Use 'cloud_score_plus', which is linked to both."
        )

    if cloud_mask == "cloud_score_plus":
        import ee

        band, threshold = cloud_score_band, cloud_score_threshold
        collection = collection.linkCollection(ee.ImageCollection(CLOUD_SCORE_COLLECTION), [band])
        collection = collection.map(lambda image: image.updateMask(image.select(band).gte(threshold)))
        if mask_shadows and has_scl:
            collection = collection.map(_scl_masker(SCL_SHADOW_CLASSES))
    else:
        classes = SCL_DEFECTIVE_CLASSES + SCL_CLOUD_CLASSES + (SCL_SHADOW_CLASSES if mask_shadows else ())
        collection = collection.map(_scl_masker(classes))
    return collection


def _cloud_cover_property(collection: "ee.ImageCollection", imagery_ee_path: str) -> str | None:
    """Scene-level cloud percentage property for `imagery_ee_path`, or None if absent."""
    upper = imagery_ee_path.upper()
    if "S2" in upper:
        return "CLOUDY_PIXEL_PERCENTAGE"
    if "LANDSAT" in upper:
        return "CLOUD_COVER"
    try:
        first = collection.first()
        if hasattr(first, "propertyNames"):
            props = set(first.propertyNames().getInfo() or [])
            for candidate in ("CLOUDY_PIXEL_PERCENTAGE", "CLOUD_COVER"):
                if candidate in props:
                    return candidate
            return None
    except Exception:
        pass
    return "CLOUDY_PIXEL_PERCENTAGE"


def build_collection(
    geo_level_filt_fc: "ee.FeatureCollection",
    imagery_ee_path: str,
    windows: list[tuple[str, str]],
    cloud_coverage: float,
    *,
    cloud_mask: str = "cloud_score_plus",
    cloud_score_band: str = "cs_cdf",
    cloud_score_threshold: float = 0.6,
    mask_shadows: bool = True,
) -> "ee.ImageCollection":
    """The scenes over the boundary within the windows, screened pixel by pixel."""
    import ee

    union_geom = geo_level_filt_fc.union().geometry()
    base_collection = ee.ImageCollection(imagery_ee_path)
    collection = base_collection.filter(_window_filter(windows))
    cloud_prop = _cloud_cover_property(base_collection, imagery_ee_path)
    if cloud_prop is not None:
        collection = collection.filter(ee.Filter.lt(cloud_prop, cloud_coverage))
    collection = collection.filterBounds(union_geom)
    # Check SCL band availability on the unfiltered dataset collection rather
    # than the filtered region collection: when 0 scenes pass filters for one
    # region on S2_SR_HARMONIZED, `collection.first()` is null and must not
    # trigger a false "collection does not carry SCL" error.
    has_scl = has_band(base_collection, SCL_BAND) if cloud_mask != "none" else False
    return screen_clouds(
        collection,
        cloud_mask=cloud_mask,
        cloud_score_band=cloud_score_band,
        cloud_score_threshold=cloud_score_threshold,
        mask_shadows=mask_shadows,
        has_scl=has_scl,
    )


def composite_indices(
    collection: "ee.ImageCollection",
    spectral_indexes: list[str],
    composite: str = "max",
) -> "ee.Image":
    """Composite each index over the collection, with a clear-observation count band.

    Each index is composited independently per pixel with `composite`: "max"
    (the greenest-pixel style composite used by earlier verdance results),
    "median", "mean" or a percentile such as "p90". Bands are scaled to reflectance via `scaleAndOffset()`
    before calling `spectralIndices()` (required by eemont for indices with
    additive or scale constants such as EVI/SAVI, and for Landsat C2 SR). The
    extra `clear_observations` band counts how many screened observations each
    pixel's value came from, which is the difference between a value and a lucky
    glimpse — and is 0 where the pixel was never seen clear (including when 0
    scenes matched the region), which is how "unknown" is told from "low".
    """
    from .spectral_settings import parse_composite

    quantile = parse_composite(composite)
    if not spectral_indexes:
        raise ValueError("Spectral: no spectral index requested")
    import ee
    import eemont  # noqa: F401 — registers .scaleAndOffset() and .spectralIndices()

    # Scale to reflectance [0, 1] *after* cloud screening (scaleAndOffset drops
    # non-reflectance bands such as cs_cdf and SCL).
    if hasattr(collection, "scaleAndOffset"):
        collection = collection.scaleAndOffset()

    indices = collection.spectralIndices(spectral_indexes).select(spectral_indexes)
    if composite in ("max", "median", "mean"):
        image = getattr(indices, composite)()
    else:  # Earth Engine names the result NDVI_p90
        image = indices.reduce(ee.Reducer.percentile([round(quantile * 100)])).rename(spectral_indexes)
    counts = indices.select([spectral_indexes[0]]).count().rename(OBSERVATIONS_COLUMN).unmask(0)
    non_empty = image.addBands(counts)
    # Empty collections return a 0-band image from `.count()`, which fails
    # `.rename(OBSERVATIONS_COLUMN)` on the EE server. Guard with a server-side
    # `ee.Algorithms.If` so 0-scene regions yield masked indices + 0 observations.
    if hasattr(collection, "size") and hasattr(ee, "Algorithms"):
        empty_indices = (
            ee.Image.constant([0] * len(spectral_indexes))
            .rename(spectral_indexes)
            .toFloat()
            .updateMask(ee.Image(0))
        )
        empty_counts = ee.Image.constant(0).rename(OBSERVATIONS_COLUMN).toInt32()
        return ee.Image(ee.Algorithms.If(collection.size().gt(0), non_empty, empty_indices.addBands(empty_counts)))
    return non_empty


def get_imagery(
    geo_level_filt_fc: "ee.FeatureCollection",
    imagery_ee_path: str,
    windows: list[tuple[str, str]],
    cloud_coverage: float,
    spectral_indexes: list[str],
    composite: str = "max",
    *,
    cloud_mask: str = "cloud_score_plus",
    cloud_score_band: str = "cs_cdf",
    cloud_score_threshold: float = 0.6,
    mask_shadows: bool = True,
) -> "ee.Image":
    """Screened composite of the requested indices over the boundary (see `composite_indices`)."""
    logger.debug("Querying Earth Engine for imagery")
    collection = build_collection(
        geo_level_filt_fc, imagery_ee_path, windows, cloud_coverage,
        cloud_mask=cloud_mask, cloud_score_band=cloud_score_band,
        cloud_score_threshold=cloud_score_threshold, mask_shadows=mask_shadows,
    )
    return composite_indices(collection, spectral_indexes, composite)


def observation_dates(collection: "ee.ImageCollection") -> dict | None:
    """When the scenes behind a composite were actually taken, or None if unobtainable.

    A date range the user asked for is not the dates they got: a season can be
    half missing and the average still looks like a season. Recorded next to
    the sensor so a figure can be read years later.
    """
    try:
        stamps = [s for s in (collection.aggregate_array("system:time_start").getInfo() or []) if s]
    except Exception:
        logger.warning("Spectral: could not read observation dates from the collection")
        return None
    if not stamps:
        return {"scenes": 0, "first": None, "last": None}
    days = sorted(datetime.fromtimestamp(ms / 1000, tz=timezone.utc).date().isoformat() for ms in stamps)
    return {"scenes": len(days), "first": days[0], "last": days[-1]}


def mark_sparse_observations(
    df: pd.DataFrame,
    spectral_indexes: list[str],
    min_observations: int = 1,
) -> pd.DataFrame:
    """Report a unit measured from too few clear observations as unknown, not as a number.

    The count is the median over the unit's pixels, so a unit that was mostly
    under cloud for the whole window is unknown even where its clear corner
    produced a number: that number describes the corner, not the unit.
    """
    if OBSERVATIONS_COLUMN not in df.columns:
        return df
    counts = pd.to_numeric(df[OBSERVATIONS_COLUMN], errors="coerce").fillna(0)
    sparse = counts < min_observations
    columns = [name for name in spectral_indexes if name in df.columns]
    if columns and sparse.any():
        df.loc[sparse, columns] = float("nan")
        logger.warning(
            f"Spectral: {int(sparse.sum())}/{len(df)} areas had fewer than {min_observations} clear "
            "observations and are reported unknown"
        )
    df[OBSERVATIONS_COLUMN] = counts
    return df


def calculate_median_index(
    imagery_ic: "ee.Image",
    geometries: "ee.FeatureCollection",
    scale: float = 10.0,
    tile_scale: int = 4,
) -> "ee.FeatureCollection":
    """Reduce the index image to the median value per feature geometry."""
    import ee

    return imagery_ic.reduceRegions(
        collection=geometries,
        reducer=ee.Reducer.median(),
        scale=scale,
        tileScale=tile_scale,
    )


def over_memory_limit(exc: Exception) -> bool:
    """Whether Earth Engine refused a request for the memory it needs, which a smaller request may not."""
    return "memory limit exceeded" in str(exc).lower()


def reduce_units(measure: Callable[[list | None], list[dict]], list_units: Callable[[], list]) -> list[dict]:
    """Every unit's reduced values, in as few Earth Engine requests as its memory limit allows.

    `measure(units)` returns one property dict per unit, for all units when
    given None. A request over the memory limit is repeated in halves; each
    unit is reduced on its own either way, so the values do not depend on how
    they were grouped. `list_units` is only called when a split is needed.
    """
    try:
        return measure(None)
    except Exception as exc:
        if not over_memory_limit(exc):
            raise
    logger.info("Spectral: too much for one Earth Engine request, measuring in smaller groups")
    rows: list[dict] = []
    too_large = [list_units()]
    while too_large:
        units = too_large.pop()
        middle = (len(units) + 1) // 2
        for part in (units[:middle], units[middle:]):
            if not part:
                continue
            try:
                rows += measure(part)
            except Exception as exc:
                if not over_memory_limit(exc) or len(part) == 1:
                    raise
                too_large.append(part)
    return rows


def process_geo_code(
    geo_code: str,
    geo_level: str,
    sub_geo_level: str,
    imagery_ee_path: str,
    windows: list[tuple[str, str]],
    cloud_coverage: float,
    spectral_indexes: list[str],
    output_dir: Path,
    gee_boundaries_asset: str,
    overwrite: bool = True,
    composite: str = "max",
    *,
    cloud_mask: str = "cloud_score_plus",
    cloud_score_band: str = "cs_cdf",
    cloud_score_threshold: float = 0.6,
    mask_shadows: bool = True,
    min_observations: int = 1,
    dates_out: dict | None = None,
) -> pd.DataFrame | None:
    """Compute spectral indices per sub_geo_level unit within one geo_code via GEE.

    Each index is a temporal `composite` (max or median) of the pixels screened
    clear over `windows`, then the spatial median of that composite over each
    unit. A unit measured from fewer than `min_observations` clear observations
    is reported unknown.

    Writes `Spectral_<geo_code>.csv` with columns <sub_geo_level>, one column
    per index in spectral_indexes, and `clear_observations`. Returns the
    DataFrame, the cached CSV when overwrite is False, or None on error. Fills
    `dates_out` with the scenes actually observed, for the run manifest.
    """
    from ..utils.manifest import _code_str

    start_time = time.time()
    code_key = _code_str(geo_code)
    logger.info(f"Spectral: processing {code_key}")

    out_path = output_dir / f"Spectral_{code_key}.csv"
    try:
        if out_path.exists() and not overwrite:
            return pd.read_csv(out_path)

        import ee

        ee_code = geo_code.item() if hasattr(geo_code, "item") else geo_code
        boundaries_fc = ee.FeatureCollection(gee_boundaries_asset)
        filt_fc = boundaries_fc.filter(ee.Filter.eq(geo_level, ee_code))
        sub_values = filt_fc.aggregate_array(sub_geo_level).distinct()
        collection = build_collection(
            filt_fc, imagery_ee_path, windows, cloud_coverage,
            cloud_mask=cloud_mask, cloud_score_band=cloud_score_band,
            cloud_score_threshold=cloud_score_threshold, mask_shadows=mask_shadows,
        )
        imagery_ic = composite_indices(collection, spectral_indexes, composite)
        if dates_out is not None:
            observed = observation_dates(collection)
            if observed:
                dates_out[code_key] = observed

        def dissolve_by_code(sub_code):
            geom = filt_fc.filter(ee.Filter.eq(sub_geo_level, sub_code)).union().geometry()
            return ee.Feature(geom).set(sub_geo_level, sub_code)

        def measure(units: list | None) -> list[dict]:
            codes = sub_values if units is None else ee.List(units)
            reduced = calculate_median_index(imagery_ic, ee.FeatureCollection(codes.map(dissolve_by_code)))
            if hasattr(reduced, "select"):
                reduced = reduced.select(
                    [sub_geo_level, *spectral_indexes, OBSERVATIONS_COLUMN],
                    retainGeometry=False,
                )
            return [f["properties"] for f in reduced.getInfo()["features"]]

        geo_spectral_df = pd.DataFrame(reduce_units(measure, lambda: sub_values.getInfo()))
        missing_idx = [idx for idx in spectral_indexes if idx not in geo_spectral_df.columns]
        if missing_idx:
            counts = (
                pd.to_numeric(geo_spectral_df[OBSERVATIONS_COLUMN], errors="coerce").fillna(0)
                if OBSERVATIONS_COLUMN in geo_spectral_df.columns
                else None
            )
            # Nothing came back and nothing was seen clear: the region is
            # unknown, which is a result. Nothing came back although pixels
            # *were* seen clear: the index itself never computed, which is a
            # fault worth stopping for.
            if counts is None or bool((counts >= min_observations).any()):
                raise ValueError(
                    f"Spectral: Earth Engine returned no values for {missing_idx} in {geo_code} — check the date or "
                    "season window, cloud_coverage, spectral.cloud_mask and its threshold, and imagery_ee_path"
                )
            logger.warning(
                f"Spectral: {geo_code} — no pixel was seen clear for {missing_idx}; reported unknown"
            )
            for name in missing_idx:
                geo_spectral_df[name] = float("nan")

        geo_spectral_df = mark_sparse_observations(geo_spectral_df, spectral_indexes, min_observations)

        from ..utils.data_processing import with_parent_code, write_csv_atomic

        geo_spectral_df = with_parent_code(geo_spectral_df, geo_level, geo_code, sub_geo_level)
        write_csv_atomic(geo_spectral_df, out_path)

        end_time = time.time()
        logger.info(f"Spectral: {geo_code} — {len(geo_spectral_df)} records in {end_time - start_time:.2f}s")
        return geo_spectral_df

    except Exception:
        logger.exception(f"Spectral: error processing {geo_code}")
        return None
