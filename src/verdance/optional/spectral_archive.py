"""Satellite composites from the open Sentinel-2 archive on Amazon.

The archive holds every Sentinel-2 surface reflectance image as cloud-optimised
GeoTIFFs that anyone can read in part, with no account. Element 84's Earth
Search is its catalogue. What Earth Engine does on its servers for the other
source happens here: find the images, leave out cloudy pixels, compute the
indices and keep one value per pixel.
"""

import json
import threading
import time
from collections.abc import Callable
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import rasterio
import requests
from loguru import logger
from rasterio.enums import Resampling
from rasterio.vrt import WarpedVRT
from rasterio.windows import Window
from shapely.geometry import box, shape
from shapely.geometry.base import BaseGeometry

from .spectral import SCL_CLOUD_CLASSES, SCL_DEFECTIVE_CLASSES, SCL_SHADOW_CLASSES
from .spectral_settings import parse_composite

if TYPE_CHECKING:
    from .spectral_raster import RasterGrid

SEARCH_URL = "https://earth-search.aws.element84.com/v1/search"
#: Reprocessed images first; the older collection fills the tiles and days it still lacks.
COLLECTIONS = ("sentinel-2-c1-l2a", "sentinel-2-l2a")
PAGE = 100
#: From this day on, files were written to the older collection with the offset already taken off.
CORRECTED_FROM = "2022-02-28"
MAX_UNREAD = 0.05
TRIES = 4
RETRY_WAIT_S = 2.0
NODATA = -9999.0

#: Band letters of the index formulas, and what the archive calls each one.
BANDS = {
    "A": "coastal", "B": "blue", "G": "green", "R": "red", "RE1": "rededge1", "RE2": "rededge2", "RE3": "rededge3",
    "N": "nir", "N2": "nir08", "WV": "nir09", "S1": "swir16", "S2": "swir22",
}
#: Constants of the index formulas, with the values eemont gives them for the Earth Engine source.
_CONSTANTS = {
    "g": 2.5, "C1": 6.0, "C2": 7.5, "L": 1.0, "cexp": 1.16, "nexp": 2.0, "alpha": 0.1, "sla": 1.0, "slb": 0.0,
    "gamma": 1.0, "omega": 2.0, "beta": 0.05, "k": 0.0, "fdelta": 0.581, "epsilon": 1.0,
    "lambdaN": 858.5, "lambdaR": 645.0, "lambdaG": 555.0,
}
#: Read only what is asked for, and ride out a busy server.
READ_OPTIONS = {
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR", "AWS_NO_SIGN_REQUEST": "YES", "GDAL_HTTP_MERGE_CONSECUTIVE_RANGES": "YES",
    "GDAL_HTTP_TIMEOUT": "60", "GDAL_HTTP_CONNECTTIMEOUT": "20", "GDAL_HTTP_MAX_RETRY": "3", "GDAL_HTTP_RETRY_DELAY": "1",
}


@dataclass(frozen=True)
class Scene:
    """One image: a tile of one satellite pass."""

    id: str
    day: str
    tile: str
    reprocessed: bool
    baseline: str
    assets: dict[str, tuple[str, float, float]]
    """Per band, its address and the scale and offset from stored number to reflectance."""
    footprint: BaseGeometry
    cloud: float = 0.0
    offset_unsure: bool = False
    """Whether only the day its files were written tells if the offset is still in the pixels."""


@dataclass
class Problems:
    """Images that could not be read, and how many are too many."""

    expected: int
    unread: dict[str, str] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, scene: str, why: str) -> None:
        """Note an image that is left out, and why; it is reported once."""
        with self._lock:
            if scene not in self.unread:
                logger.warning(f"Spectral: image {scene} could not be read and is left out: {why}")
            self.unread[scene] = why

    def check(self) -> None:
        """Stop when so many are missing that the composite would describe another period."""
        with self._lock:
            count, why = len(self.unread), next(iter(self.unread.values()), "")
        if count > max(1, MAX_UNREAD * self.expected) or 0 < self.expected <= count:
            raise RuntimeError(
                f"Spectral: {count} of {self.expected} satellite images could not be read ({why}). "
                "Check the connection and run it again"
            )


# ------------------------------------------------------------------ the catalogue


def _post(url: str, body: dict) -> dict:
    response = requests.post(url, json=body, timeout=60)
    response.raise_for_status()
    return response.json()


def _written(address: str) -> str:
    """The day a file was written to the archive."""
    response = requests.head(address, timeout=60)
    response.raise_for_status()
    return parsedate_to_datetime(response.headers["Last-Modified"]).date().isoformat()


def _again(call: Callable, what: str):
    """`call()`, tried again after a dropped connection or a busy server."""
    for attempt in range(1, TRIES + 1):
        try:
            return call()
        except requests.RequestException as exc:
            status = getattr(exc.response, "status_code", None)
            if attempt == TRIES or (status is not None and status < 500 and status != 429):
                raise RuntimeError(f"Spectral: {what} failed: {exc}") from exc
            time.sleep(RETRY_WAIT_S * attempt)


def parse_scene(item: dict) -> Scene:
    """A catalogue entry as a `Scene`."""
    properties, reprocessed = item["properties"], item["collection"] == COLLECTIONS[0]
    baseline = str(properties.get("s2:processing_baseline", ""))
    # Images from processing baseline 04.00 on (January 2022) are delivered 1000 too
    # high, which the listed offset corrects. The older collection lists it on every
    # image, but took it off the pixels itself from CORRECTED_FROM on. Its flag for
    # that is wrong for many images, so `_settle_offsets` looks at the files' dates.
    unsure = not reprocessed and baseline >= "04.00" and not properties.get("earthsearch:boa_offset_applied") \
        and properties["datetime"] < CORRECTED_FROM
    has_offset = reprocessed or unsure
    assets = {}
    for name in (*BANDS.values(), "scl"):
        if asset := item["assets"].get(name):
            band = (asset.get("raster:bands") or [{}])[0]
            offset = band.get("offset", 0.0) if has_offset else 0.0
            assets[name] = (asset["href"], band.get("scale", 0.0001), offset)
    footprint = shape(item["geometry"])
    # The local day: one pass over the Pacific can straddle midnight UTC
    taken = datetime.fromisoformat(properties["datetime"].replace("Z", "+00:00"))
    day = (taken + timedelta(hours=footprint.centroid.x / 15)).date().isoformat()
    return Scene(
        item["id"], day, properties.get("grid:code", ""), reprocessed, baseline, assets, footprint,
        cloud=float(properties.get("eo:cloud_cover") or 0), offset_unsure=unsure,
    )


def _settle_offsets(scenes: list[Scene]) -> list[Scene]:
    """The scenes, without the offset where their files were written already corrected."""

    def settled(scene: Scene) -> Scene:
        if not scene.offset_unsure:
            return scene
        address = scene.assets[next(b for b in scene.assets if b != "scl")][0]
        if _again(lambda: _written(address), "the date of a satellite image") < CORRECTED_FROM:
            return scene
        return replace(scene, assets={name: (href, scale, 0.0) for name, (href, scale, _) in scene.assets.items()})

    with ThreadPoolExecutor(max_workers=16) as pool:
        return list(pool.map(settled, scenes))


def choose_scenes(scenes: list[Scene]) -> list[Scene]:
    """Each tile and day once: reprocessed where there is such an image, else from the older collection."""
    reprocessed = {(s.tile, s.day) for s in scenes if s.reprocessed}
    kept = {s.id: s for s in scenes if s.reprocessed or (s.tile, s.day) not in reprocessed}
    return sorted(kept.values(), key=lambda s: (s.day, s.tile, s.id))


def _pages(body: dict):
    """The catalogue's entries for a search, page by page."""
    url, size = SEARCH_URL, PAGE

    def ask():
        # The service answers 502 to a reply over about 6 MB, however often it is asked
        nonlocal size
        try:
            return _post(url, body | {"limit": size})
        except requests.HTTPError as exc:
            if getattr(exc.response, "status_code", None) == 502:
                size = max(size // 2, 5)
            raise

    while url:
        page = _again(ask, "the search for satellite images")
        yield from page["features"]
        following = next((link for link in page.get("links", []) if link["rel"] == "next"), None)
        url, body = (following["href"], following.get("body", body)) if following else (None, body)


def _boxes(area: BaseGeometry) -> list[list[float]]:
    """The bounds to search: two where the area lies on both sides of the 180th meridian."""
    west, south, east, north = area.bounds
    if east - west <= 180:
        return [[west, south, east, north]]
    halves = (area.intersection(box(-180, -90, 0, 90)), area.intersection(box(0, -90, 180, 90)))
    return [list(half.bounds) for half in halves if not half.is_empty]


def search_scenes(area: BaseGeometry, windows: list[tuple[str, str]], max_cloud: float) -> list[Scene]:
    """The images over `area` (in longitude and latitude) taken in the windows, up to `max_cloud` percent cloudy.

    Reprocessed images are asked for whatever their cloud, so that one over the
    limit also keeps out its older version.
    """
    found = []
    for start, end in windows:
        last = date.fromisoformat(end) - timedelta(days=1)
        for bounds in _boxes(area):
            for collection in COLLECTIONS:
                body = {"collections": [collection], "bbox": bounds, "datetime": f"{start}T00:00:00Z/{last}T23:59:59Z"}
                if collection != COLLECTIONS[0]:
                    body["query"] = {"eo:cloud_cover": {"lte": max_cloud}}
                found += [parse_scene(i) for i in _pages(body)]
    chosen = choose_scenes([s for s in found if s.footprint.intersects(area)])
    return _settle_offsets([s for s in chosen if s.cloud <= max_cloud])


def by_day(scenes: list[Scene]) -> list[list[Scene]]:
    """The images grouped by day, in date order."""
    days: dict[str, list[Scene]] = {}
    for scene in scenes:
        days.setdefault(scene.day, []).append(scene)
    return [days[d] for d in sorted(days)]


def observed(scenes: list[Scene]) -> dict:
    """What the images were, for the run's record."""
    days = sorted({s.day for s in scenes})
    return {"scenes": len(scenes), "days": len(days), "first": days[0] if days else None, "last": days[-1] if days else None}


# ------------------------------------------------------------------ indices and composites


def _formulas() -> dict:
    """The Awesome Spectral Indices list that ships with ee_extra, read without importing Earth Engine."""
    folder = Path(find_spec("ee_extra").submodule_search_locations[0])
    content = json.loads((folder / "data" / "spectral-indices-dict.json").read_text(encoding="utf-8"))
    return content.get("SpectralIndices", content)


def index_functions(names: list[str]) -> tuple[list[str], Callable[[dict], list[np.ndarray]]]:
    """The band letters the indices need, and a function from those reflectances to the index values."""
    known, needed, compiled = _formulas(), [], []
    for name in names:
        if name not in known:
            raise ValueError(
                f"spectral index {name} is not known; names are those of the Awesome Spectral Indices list"
            )
        parts = known[name]["bands"]
        if absent := [p for p in parts if p not in BANDS and p not in _CONSTANTS]:
            raise ValueError(
                f"spectral index {name} needs {', '.join(absent)}, which the open Sentinel-2 archive does not give"
            )
        needed += [p for p in parts if p in BANDS and p not in needed]
        compiled.append(compile(known[name]["formula"], name, "eval"))

    def compute(bands: dict) -> list[np.ndarray]:
        with np.errstate(divide="ignore", invalid="ignore"):
            # the formulas come from the installed package, never from the user
            values = [eval(code, {"__builtins__": {}}, _CONSTANTS | bands) for code in compiled]  # noqa: S307
        return [np.where(np.isfinite(v), v, np.nan) for v in values]

    return needed, compute


def composite_of(values: np.ndarray, composite: str) -> np.ndarray:
    """One value per pixel from `(days, h, w)`, ignoring NaN; NaN where every day is. Reorders `values`."""
    quantile = parse_composite(composite)
    count = np.isfinite(values).sum(axis=0)
    if quantile is None:
        with np.errstate(invalid="ignore"):
            return np.where(count > 0, np.nansum(values, axis=0) / np.maximum(count, 1), np.nan).astype("float32")
    values.sort(axis=0)  # NaN last
    at = np.maximum(count - 1, 0) * quantile
    low = np.floor(at).astype("int64")
    high = np.minimum(low + 1, np.maximum(count - 1, 0))
    first, second = (np.take_along_axis(values, i[None], axis=0)[0] for i in (low, high))
    return (first + (second - first) * (at - low)).astype("float32")


# ------------------------------------------------------------------ pixels


def _read(address: str, grid: "RasterGrid", window: Window) -> np.ndarray:
    """One block of an image on the study's 10 m grid; 0 where the image has nothing."""
    where = rasterio.windows.transform(window, grid.transform)
    for attempt in range(1, TRIES + 1):
        try:
            with rasterio.Env(**READ_OPTIONS), rasterio.open(address) as src, WarpedVRT(
                src, crs=grid.crs, transform=where, width=int(window.width), height=int(window.height),
                resampling=Resampling.nearest, src_nodata=0, nodata=0,
            ) as block:
                return block.read(1)
        except rasterio.errors.RasterioError as exc:
            if attempt == TRIES or "response code: 404" in str(exc) or "No such file" in str(exc):
                raise
            time.sleep(RETRY_WAIT_S * attempt)


def _one_day(
    scenes: list[Scene], grid: "RasterGrid", window: Window, letters: list[str], left_out: tuple[int, ...], problems: Problems
) -> dict[str, np.ndarray] | None:
    """The day's reflectances where the ground was seen clear, NaN elsewhere; None if it nowhere was."""
    shape_ = int(window.height), int(window.width)
    seen, out = np.zeros(shape_, bool), {b: np.full(shape_, np.nan, "float32") for b in letters}
    # images already on the study's own grid are copied rather than resampled
    zone = grid.crs[-2:].lstrip("0")
    for scene in sorted(scenes, key=lambda s: not s.tile.removeprefix("MGRS-").lstrip("0").startswith(zone)):
        try:
            classes = _read(scene.assets["scl"][0], grid, window)
            new = (classes != 0) & ~seen
            clear = new & ~np.isin(classes, left_out)
            bands = {}
            if clear.any():
                for letter in letters:
                    address, scale, offset = scene.assets[BANDS[letter]]
                    stored = _read(address, grid, window)
                    # the ground reflects a little always; darker is noise around zero
                    bands[letter] = np.where(stored == 0, np.nan, np.maximum(stored * scale + offset, 0.0001))
        except (rasterio.errors.RasterioError, KeyError) as exc:
            problems.add(scene.id, str(exc) if not isinstance(exc, KeyError) else f"it has no {exc} band")
            continue
        for letter, values in bands.items():
            out[letter][clear] = values[clear]
        seen |= new
        if seen.all():
            break
    return out if any(np.isfinite(v).any() for v in out.values()) else None


def block_composite(
    days: list[list[Scene]], grid: "RasterGrid", window: Window, indexes: list[str], composite: str, *,
    cloud_mask: str = "scl", mask_shadows: bool = True, problems: Problems, pool: Executor | None = None,
) -> np.ndarray:
    """One block of the composite: `(indices + 1, h, w)`, the last band counting the days seen clear."""
    letters, compute = index_functions(indexes)
    left_out = () if cloud_mask == "none" else (
        SCL_DEFECTIVE_CLASSES + SCL_CLOUD_CLASSES + (SCL_SHADOW_CLASSES if mask_shadows else ())
    )

    def values_of(scenes: list[Scene]) -> list[np.ndarray] | None:
        bands = _one_day(scenes, grid, window, letters, left_out, problems)
        return None if bands is None else [v.astype("float32") for v in compute(bands)]

    results = [v for v in (pool.map if pool else map)(values_of, days) if v is not None]
    problems.check()
    out = np.full((len(indexes) + 1, int(window.height), int(window.width)), NODATA, "float32")
    out[-1] = 0
    if results:
        out[-1] = sum(np.isfinite(day[0]) for day in results)
        for i in range(len(indexes)):
            kept = composite_of(np.stack([day[i] for day in results]), composite)
            out[i] = np.where(np.isfinite(kept), kept, NODATA)
    return out
