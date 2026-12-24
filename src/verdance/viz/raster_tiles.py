"""Map tiles drawn from the 10 m satellite raster.

The page works out colours and class breaks for every layer, so it sends them
with each tile request and this module only looks pixels up and paints them.
"""

import math
import re
import threading
import warnings
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs

import numpy as np
import rasterio
from affine import Affine
from rasterio.enums import Resampling
from rasterio.errors import NotGeoreferencedWarning
from rasterio.vrt import WarpedVRT
from rasterio.warp import transform, transform_bounds
from rasterio.windows import Window

from .tiles import tile_bounds

TILE_PX = 256
MAX_COLORS = 256
EARTH_RADIUS = 6378137.0
FADED = (0xE4, 0xDF, 0xD3)
"""Colour of values outside the legend's selected range; `FILTERED` in app.js."""


@dataclass(frozen=True)
class Ramp:
    """How values become colours: classes split at `breaks`, or colours interpolated between them.

    `keep` is the value range left in colour, either end open when None;
    everything outside it is faded.
    """

    colors: tuple[str, ...]
    breaks: tuple[float, ...]
    continuous: bool
    keep: tuple[float | None, float | None] | None


def _number(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"not a finite number: {text}")
    return value


def parse_ramp(query: str) -> Ramp:
    """The colours in a tile URL's query: `c` hex colours, `b` breaks, `m` step or linear, `lo` and `hi`."""
    fields = {k: v[0] for k, v in parse_qs(query, keep_blank_values=True).items()}
    colors = tuple(fields.get("c", "").split(","))
    if len(colors) > MAX_COLORS or not all(re.fullmatch(r"[0-9a-fA-F]{6}", c) for c in colors):
        raise ValueError("c must be hex colours such as ff0000,0000ff")
    breaks = tuple(_number(b) for b in fields.get("b", "").split(",") if b)
    mode = fields.get("m", "step")
    if mode not in ("step", "linear"):
        raise ValueError("m must be step or linear")
    if len(breaks) != len(colors) - (mode == "step") or (mode == "linear" and len(breaks) < 2):
        raise ValueError("the number of breaks does not fit the number of colours")
    if any(b <= a for a, b in zip(breaks, breaks[1:])):
        raise ValueError("breaks must increase")
    ends = tuple(_number(fields[k]) if fields.get(k) else None for k in ("lo", "hi"))
    return Ramp(colors, breaks, mode == "linear", None if ends == (None, None) else ends)


def _paint(values: np.ndarray, valid: np.ndarray, ramp: Ramp) -> np.ndarray:
    """`(4, h, w)` RGBA of a tile; invalid pixels are transparent."""
    palette = np.array([[int(c[i:i + 2], 16) for i in (0, 2, 4)] for c in ramp.colors], dtype="float64")
    breaks = np.array(ramp.breaks, dtype="float32")
    if ramp.continuous:
        rgb = np.stack([np.interp(values, breaks, channel) for channel in palette.T])
    else:
        # a value on a break belongs to the class above it, as in the legend
        rgb = np.moveaxis(palette[np.searchsorted(breaks, values, side="right")], -1, 0)
    if ramp.keep is not None:
        lo, hi = ramp.keep
        outside = np.zeros(values.shape, dtype=bool)
        if lo is not None:
            outside |= values < np.float32(lo)
        if hi is not None:
            outside |= values > np.float32(hi)
        rgb = np.where(outside, np.array(FADED, dtype="float64")[:, None, None], rgb)
    alpha = np.where(valid, 255, 0)[None]
    return np.concatenate([np.rint(rgb) * valid, alpha]).astype("uint8")


def _png(rgba: np.ndarray) -> bytes:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", NotGeoreferencedWarning)
        with rasterio.MemoryFile() as mem:
            with mem.open(driver="PNG", width=rgba.shape[2], height=rgba.shape[1], count=4, dtype="uint8") as dst:
                dst.write(rgba)
            return mem.read()


class RasterTiles:
    """Thread-safe tiles and point lookups over one GeoTIFF whose bands are named in their descriptions."""

    def __init__(self, path: Path, cache_size: int = 256):
        self._src = rasterio.open(path)
        self.bands = list(self._src.descriptions)
        self._nodata, self._crs, self._transform = self._src.nodata, self._src.crs, self._src.transform
        self._size = self._src.width, self._src.height
        self._extent = transform_bounds(self._crs, "EPSG:3857", *self._src.bounds)
        # smaller copies saved in the file, by how many pixels each of theirs stands for
        self._levels = [(1, self._src)]
        for i, factor in enumerate(self._src.overviews(1)):
            self._levels.append((factor, rasterio.open(path, OVERVIEW_LEVEL=i)))
        # one reader at a time: a rasterio dataset is not safe to share between threads
        self._lock = threading.Lock()
        self._cache: OrderedDict = OrderedDict()
        self._cache_size = cache_size

    def _read(self, band: int, bounds: tuple[float, float, float, float]) -> np.ndarray | None:
        """A tile's values, or None where the raster holds nothing."""
        minx, miny, maxx, maxy = bounds
        left, bottom, right, top = self._extent
        if minx >= right or maxx <= left or miny >= top or maxy <= bottom:
            return None
        size = (maxx - minx) / TILE_PX
        # Web Mercator stretches with latitude; without the correction the copy chosen would be too coarse
        ground = size / math.cosh((miny + maxy) / 2 / EARTH_RADIUS)
        source = [src for factor, src in self._levels if factor == 1 or factor * self._transform.a <= ground][-1]
        # UNIFIED_SRC_NODATA=NO: each band has its own missing pixels. Ground never seen clear
        # has a count but no index, and GDAL would otherwise paint its nodata as a value.
        with WarpedVRT(
            source, crs="EPSG:3857", transform=Affine(size, 0, minx, 0, -size, maxy),
            width=TILE_PX, height=TILE_PX, resampling=Resampling.nearest, nodata=self._nodata,
            UNIFIED_SRC_NODATA="NO",
        ) as warped:
            values = warped.read(band)
        return values if (values != self._nodata).any() else None

    def tile(self, band: str, z: int, x: int, y: int, ramp: Ramp) -> bytes | None:
        """One coloured 256-pixel PNG tile, or None where there is nothing to draw. KeyError for an unknown band."""
        if band not in self.bands:
            raise KeyError(band)
        bounds = tile_bounds(z, x, y)
        # values are cached rather than images, so trying another palette reads nothing again
        key = (band, z, x, y)
        with self._lock:
            if key not in self._cache:
                self._cache[key] = self._read(self.bands.index(band) + 1, bounds)
                if len(self._cache) > self._cache_size:
                    self._cache.popitem(last=False)
            self._cache.move_to_end(key)
            values = self._cache[key]
        if values is None:
            return None
        return _png(_paint(values, values != self._nodata, ramp))

    def pixel(self, lon: float, lat: float) -> dict | None:
        """Every band's value at a place (None where it has none), or None where nothing was downloaded."""
        xs, ys = transform("EPSG:4326", self._crs, [lon], [lat])
        if not (math.isfinite(xs[0]) and math.isfinite(ys[0])):
            return None
        col, row = (math.floor(v) for v in ~self._transform * (xs[0], ys[0]))
        if not (0 <= col < self._size[0] and 0 <= row < self._size[1]):
            return None
        with self._lock:
            values = self._src.read(window=Window(col, row, 1, 1))[:, 0, 0]
        if (values == self._nodata).all():
            return None
        return {n: None if v == self._nodata else round(float(v), 4) for n, v in zip(self.bands, values)}

    def close(self) -> None:
        """Close the raster."""
        with self._lock:
            for _, src in self._levels:
                src.close()
