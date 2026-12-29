"""The Spectral composite saved as one 10 m GeoTIFF of the study area.

The pixels come from the open Sentinel-2 archive (`spectral_archive`) or from
Earth Engine. The dashboard's satellite maps draw them and grid cells are
measured from them. So are areas, except with Earth Engine, which measures
those itself.
"""

import json
import math
import os
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import geopandas as gpd
import numpy as np
import pandas as pd
import pyproj
import rasterio
import shapely
from affine import Affine
from loguru import logger
from rasterio.enums import Resampling
from rasterio.features import geometry_mask
from rasterio.windows import Window
from shapely.geometry import box
from tqdm import tqdm

from .spectral import (
    OBSERVATIONS_COLUMN,
    build_collection,
    composite_indices,
    mark_sparse_observations,
    over_memory_limit,
)

if TYPE_CHECKING:
    import ee

RASTER_NAME = "spectral_raster.tif"
NODATA = -9999.0
PIXEL_M = 10
PAD_M = 1000
PARAMS_TAG = "verdance_spectral"
"""GeoTIFF tag holding the settings the raster was made with, as JSON."""
DATES_TAG = "verdance_spectral_dates"
"""GeoTIFF tag holding the images behind an open-archive raster: how many, and their dates."""
_BLOCK_MB = 2000  # what the clear values of one block may take in memory
_READERS = 32  # images read at once; nearly all of that time is waiting for the network


@dataclass(frozen=True)
class RasterGrid:
    """The pixel grid of a study area's satellite raster."""

    crs: str
    transform: Affine
    width: int
    height: int


def _study_utm(boundary: gpd.GeoDataFrame) -> pyproj.CRS:
    """The UTM zone of the study area's middle, also where it lies across the 180th meridian."""
    lonlat = shapely.get_coordinates(boundary.to_crs(4326).geometry.values)
    if np.ptp(lonlat[:, 0]) <= 180:
        return boundary.estimate_utm_crs()
    east = lonlat[:, 0] % 360
    middle = ((east.min() + east.max()) / 2 + 180) % 360  # degrees from the start of zone 1
    return pyproj.CRS.from_epsg((32600 if lonlat[:, 1].mean() >= 0 else 32700) + int(middle // 6) + 1)


def raster_grid(boundary: gpd.GeoDataFrame, pad_m: float = 1000) -> RasterGrid:
    """10 m grid over the study area and `pad_m` around it, in its UTM zone.

    UTM on multiples of 10 m is the grid Sentinel-2 is delivered on, so pixels
    are copied rather than resampled. The margin keeps grid cells on the edge
    of the study area whole.
    """
    utm = _study_utm(boundary)
    minx, miny, maxx, maxy = boundary.to_crs(utm).total_bounds
    left, top = math.floor((minx - pad_m) / PIXEL_M) * PIXEL_M, math.ceil((maxy + pad_m) / PIXEL_M) * PIXEL_M
    width = math.ceil((maxx + pad_m - left) / PIXEL_M)
    height = math.ceil((top - (miny - pad_m)) / PIXEL_M)
    return RasterGrid(f"EPSG:{utm.to_epsg()}", Affine(PIXEL_M, 0, left, 0, -PIXEL_M, top), width, height)


def grid_windows(grid: RasterGrid, boundary: gpd.GeoDataFrame, tile_px: int = 512, pad_m: float = 1000) -> list[Window]:
    """Windows of the grid that come within `pad_m` of the study area.

    A study area can be scattered (islands, separate towns), and the ground
    between its parts is never shown or measured.
    """
    units = boundary.to_crs(grid.crs)
    windows = []
    for row in range(0, grid.height, tile_px):
        for col in range(0, grid.width, tile_px):
            window = Window(col, row, min(tile_px, grid.width - col), min(tile_px, grid.height - row))
            left, top = grid.transform * (col, row)
            right, bottom = grid.transform * (col + window.width, row + window.height)
            if len(units.sindex.query(box(left, bottom, right, top).buffer(pad_m), predicate="intersects")):
                windows.append(window)
    return windows


def fetch_window(image: "ee.Image", grid: RasterGrid, window: Window, min_px: int = 64) -> np.ndarray:
    """One window of the image as `(bands, height, width)` float32.

    Earth Engine limits the memory of one request, and how much a composite
    needs depends on how many scenes cover the spot. A window over the limit is
    fetched in quarters, down to `min_px` a side.
    """
    import ee

    col, row, width, height = (int(v) for v in (window.col_off, window.row_off, window.width, window.height))
    left, top = grid.transform * (col, row)
    try:
        pixels = ee.data.computePixels({
            "expression": image,
            "fileFormat": "NUMPY_NDARRAY",
            "grid": {
                "dimensions": {"width": width, "height": height},
                "affineTransform": {
                    "scaleX": PIXEL_M, "shearX": 0, "translateX": left,
                    "shearY": 0, "scaleY": -PIXEL_M, "translateY": top,
                },
                "crsCode": grid.crs,
            },
        })
    except Exception as exc:
        if not over_memory_limit(exc) or max(width, height) <= min_px:
            raise
        half_w, half_h = math.ceil(width / 2), math.ceil(height / 2)
        rows = []
        for y, h in ((0, half_h), (half_h, height - half_h)):
            parts = [
                fetch_window(image, grid, Window(col + x, row + y, w, h), min_px)
                for x, w in ((0, half_w), (half_w, width - half_w)) if w and h
            ]
            if parts:
                rows.append(np.concatenate(parts, axis=2))
        return np.concatenate(rows, axis=1)
    return np.stack([pixels[name] for name in pixels.dtype.names]).astype("float32")


def _tag(path: Path, name: str) -> dict | None:
    path = Path(path)
    if not path.exists():
        return None
    try:
        with rasterio.open(path) as src:
            return json.loads(src.tags()[name])
    except (rasterio.errors.RasterioError, KeyError, ValueError):
        return None


def raster_params(path: Path) -> dict | None:
    """The settings a satellite raster was made with, or None if it is not one."""
    params = _tag(path, PARAMS_TAG)
    # rasters from before there was a choice of source are Earth Engine's
    return None if params is None else {"source": "earth_engine"} | params


def raster_dates(path: Path) -> dict | None:
    """The images behind a raster made from the open archive: their number, days, first and last."""
    return _tag(path, DATES_TAG)


def _matches(path: Path, params: dict, grid: RasterGrid) -> bool:
    """Whether the raster at `path` was made with these settings over this grid."""
    if raster_params(path) != {"source": "earth_engine"} | json.loads(json.dumps(params, default=str)):
        return False
    with rasterio.open(path) as src:
        return (src.transform, src.width, src.height) == (grid.transform, grid.width, grid.height) \
            and src.crs == rasterio.crs.CRS.from_string(grid.crs)


def _composite(boundary: gpd.GeoDataFrame, params: dict, pad_m: float) -> "ee.Image":
    """The composite Spectral averages, over the padded study area, with nodata filled in."""
    import ee

    # A polygon with Earth Engine's default geodesic edges: a planar rectangle
    # fails with "Please specify a non-zero error margin" once it is unioned.
    padded = boundary.to_crs(boundary.estimate_utm_crs()).total_bounds + np.array([-1, -1, 1, 1]) * 2 * pad_m
    west, south, east, north = (
        float(v) for v in gpd.GeoSeries([box(*padded)], crs=boundary.estimate_utm_crs()).to_crs(4326).total_bounds
    )
    outline = ee.Geometry.Polygon([[west, south], [east, south], [east, north], [west, north], [west, south]])
    collection = build_collection(
        ee.FeatureCollection([ee.Feature(outline)]), params["imagery_ee_path"],
        [tuple(w) for w in params["windows"]], params["cloud_coverage"],
        cloud_mask=params["cloud_mask"], cloud_score_band=params["cloud_score_band"],
        cloud_score_threshold=params["cloud_score_threshold"], mask_shadows=params["mask_shadows"],
    )
    return composite_indices(collection, params["spectral_indexes"], params["composite"]).toFloat().unmask(NODATA)


def block_size(days: int, indexes: int) -> int:
    """Side of the blocks an open-archive raster is made in: as large as the memory for all their days allows."""
    side = math.sqrt(_BLOCK_MB * 1e6 / (4 * max(days, 1) * indexes * 2))  # twice, for the copy that is sorted
    return min(max(int(side // 256) * 256, 256), 1024)


def _write_raster(path, grid, params, windows, fetch, n_workers, tags=None) -> None:
    """Fill a new raster window by window, and put it in place once it is whole. `tags` is called at the end."""
    bands = [*params["spectral_indexes"], OBSERVATIONS_COLUMN]
    tmp = path.with_name(f".{path.stem}.{os.getpid()}.tif")
    path.parent.mkdir(parents=True, exist_ok=True)
    pool = ThreadPoolExecutor(max_workers=n_workers)
    try:
        with rasterio.open(
            tmp, "w", driver="GTiff", width=grid.width, height=grid.height, count=len(bands), dtype="float32",
            crs=grid.crs, transform=grid.transform, nodata=NODATA, tiled=True, blockxsize=256, blockysize=256,
            compress="deflate", predictor=3, BIGTIFF="IF_SAFER",
        ) as dst:
            dst.descriptions = bands
            dst.update_tags(**{PARAMS_TAG: json.dumps(params, default=str)})
            pending = {pool.submit(fetch, w): w for w in windows}
            for done in tqdm(as_completed(pending), total=len(pending), desc="Satellite raster"):
                # popped, so that a finished block does not stay in memory
                dst.write(done.result(), window=pending.pop(done))
            if tags:
                dst.update_tags(**tags())
        with rasterio.open(tmp, "r+") as dst:
            dst.build_overviews([2, 4, 8, 16], Resampling.nearest)
        tmp.replace(path)
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        tmp.unlink(missing_ok=True)


def find_scenes(boundary: gpd.GeoDataFrame, params: dict) -> list:
    """The open archive's images of the study area that pass the run's filters."""
    from .spectral_archive import search_scenes

    utm = boundary.to_crs(_study_utm(boundary))
    area = utm.geometry.buffer(max(PAD_M, 1)).union_all().simplify(100)
    area = gpd.GeoSeries([area], crs=utm.crs).to_crs(4326).iloc[0]
    west, _, east, _ = area.bounds
    if east - west > 180:  # across the 180th meridian: a part on each side of it
        whole = shapely.transform(area, lambda xy: np.column_stack([xy[:, 0] % 360, xy[:, 1]]))
        beyond = whole.intersection(box(180, -90, 360, 90))
        area = shapely.union_all([whole.intersection(box(0, -90, 180, 90)), shapely.affinity.translate(beyond, -360)])
    return search_scenes(area, [tuple(w) for w in params["windows"]], params["cloud_coverage"])


def _from_archive(boundary: gpd.GeoDataFrame, path: Path, params: dict, grid: RasterGrid) -> None:
    from .spectral_archive import Problems, block_composite, by_day, index_functions, observed

    index_functions(params["spectral_indexes"])  # refuse an index it cannot give before downloading
    scenes = find_scenes(boundary, params)
    if not scenes:
        last = [(start, (date.fromisoformat(end) - timedelta(days=1)).isoformat()) for start, end in params["windows"]]
        raise ValueError(
            f"Spectral: the archive has no image of this area from {', '.join(f'{a} to {b}' for a, b in last)} "
            f"with at most {params['cloud_coverage']:g}% cloud. Widen the dates or raise spectral.max_cloud"
        )
    days, dates = by_day(scenes), observed(scenes)
    side = block_size(len(days), len(params["spectral_indexes"]))
    windows = grid_windows(grid, boundary, tile_px=side, pad_m=PAD_M)
    logger.info(
        f"Spectral: reading {len(scenes)} images from {len(days)} days ({dates['first']} to {dates['last']}) "
        f"over {grid.width} x {grid.height} pixels of 10 m, in {len(windows)} blocks"
    )
    problems = Problems(expected=len(scenes))
    with ThreadPoolExecutor(max_workers=_READERS) as readers:
        _write_raster(
            path, grid, params, windows,
            lambda window: block_composite(
                days, grid, window, params["spectral_indexes"], params["composite"],
                cloud_mask=params["cloud_mask"], mask_shadows=params["mask_shadows"], problems=problems, pool=readers,
            ),
            n_workers=2,
            tags=lambda: {DATES_TAG: json.dumps(dates | ({"unread": len(problems.unread)} if problems.unread else {}))},
        )
    if problems.unread:
        logger.warning(f"Spectral: {len(problems.unread)} of {len(scenes)} images could not be read and were left out")


def _from_earth_engine(boundary: gpd.GeoDataFrame, path: Path, params: dict, grid: RasterGrid, n_workers: int) -> None:
    windows = grid_windows(grid, boundary, pad_m=PAD_M)
    logger.info(f"Spectral: downloading {grid.width} x {grid.height} pixels of 10 m in {len(windows)} tiles")
    image = _composite(boundary, params, PAD_M)
    _write_raster(path, grid, params, windows, lambda window: fetch_window(image, grid, window), n_workers)


def download_spectral_raster(
    boundary: gpd.GeoDataFrame, path: Path, params: dict, n_workers: int = 4, overwrite: bool = True
) -> Path:
    """Save the composite over the study area as a GeoTIFF: one band per index, then clear observations.

    `params` are the Spectral run's own settings (`SpectralSettings.params`),
    stored in the file. A pixel never seen clear has no index value and a count
    of 0; ground outside the study area has no value in any band. With
    `overwrite=False` a raster of the same settings and area is kept. If the
    download fails, an existing raster stays, unless areas were already measured
    with other settings, as Earth Engine does before this is called.
    """
    path = Path(path)
    grid = raster_grid(boundary, PAD_M)
    if not overwrite and _matches(path, params, grid):
        logger.info(f"Spectral: keeping {path.name}, already made with these settings")
        return path
    try:
        if params.get("source") == "aws":
            _from_archive(boundary, path, params, grid)
        else:
            _from_earth_engine(boundary, path, params, grid, n_workers)
    except BaseException:
        if params.get("source") != "aws" and path.exists() and not _matches(path, params, grid):
            path.unlink()
            logger.warning(f"Spectral: removed {path.name}, which was made with other settings")
        raise
    return path


def _cell_pixels(src: rasterio.DatasetReader, cell) -> np.ndarray:
    """`(bands, n)` values of the pixels centred in a cell, or of the one under it if it holds none."""
    left, bottom, right, top = cell.bounds
    inverse = ~src.transform
    (col0, row0), (col1, row1) = inverse * (left, top), inverse * (right, bottom)
    col0, row0 = max(math.floor(col0), 0), max(math.floor(row0), 0)
    col1, row1 = min(math.ceil(col1), src.width), min(math.ceil(row1), src.height)
    if col1 <= col0 or row1 <= row0:
        return np.empty((src.count, 0), dtype="float32")
    window = Window(col0, row0, col1 - col0, row1 - row0)
    pixels = src.read(window=window)
    inside = geometry_mask([cell], pixels.shape[1:], src.window_transform(window), invert=True)
    if not inside.any():
        point = cell.representative_point()
        col, row = (math.floor(v) for v in inverse * (point.x, point.y))
        inside[min(max(row - row0, 0), inside.shape[0] - 1), min(max(col - col0, 0), inside.shape[1] - 1)] = True
    return pixels[:, inside]


def aggregate_to_cells(raster: Path, cells: gpd.GeoDataFrame, id_col: str, min_observations: int = 1) -> pd.DataFrame:
    """Median satellite values of each grid cell: `id_col`, one column per index and `clear_observations`.

    The median over pixels is the reduction Earth Engine applies to census
    units. A cell is measured whole, past the edge of the study area where it
    crosses it. A cell seen clear fewer than `min_observations` times is unknown.
    """
    rows, cut_off = [], 0
    with rasterio.open(raster) as src:
        names = list(src.descriptions)
        clear = names.index(OBSERVATIONS_COLUMN)
        for cell in cells.to_crs(src.crs).geometry:
            values = _cell_pixels(src, cell)
            fetched = values[:, values[clear] != src.nodata]
            expected = cell.area / PIXEL_M**2
            cut_off += expected > 4 and fetched.shape[1] < 0.9 * expected
            medians = []
            for band in fetched:
                valid = band[(band != src.nodata) & np.isfinite(band)]
                medians.append(float(np.median(valid)) if valid.size else math.nan)
            rows.append(medians)
    if cut_off:
        logger.warning(
            f"Spectral: {cut_off}/{len(cells)} cells reach more than 1 km past the study area and are measured "
            "on the part inside that distance"
        )
    out = pd.DataFrame(rows, columns=names)
    out.insert(0, id_col, cells[id_col].to_numpy())
    return mark_sparse_observations(out, [n for n in names if n != OBSERVATIONS_COLUMN], min_observations)


def measure_areas(raster: Path, areas: gpd.GeoDataFrame, id_col: str, min_observations: int = 1) -> pd.DataFrame:
    """Median satellite values of each area, as `aggregate_to_cells` gives; an area in several rows is one."""
    parts = areas[[id_col, areas.geometry.name]]
    whole = parts.set_geometry(parts.geometry.make_valid()).dissolve(by=id_col).reset_index()
    return aggregate_to_cells(raster, whole, id_col, min_observations)
