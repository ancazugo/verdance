"""
Canopy cover from the Meta/WRI global canopy height model on AWS (optional module).

The CHM tiles of the configured release (data.meta_chm, v1 or v2) covering
the boundary are downloaded once into the CHM cache (chm_sources), cropped to
the boundary, binarised at native resolution (height within [low, high]) and
reprojected to cfg.crs. The resulting canopy mask flows through the same
zonal-statistics paths as the GEE source: t30.get_canopy_cover_raster and,
as an already-binary tile, t30_buildings.get_canopy_cover_buildings_raster.
"""

import hashlib
import json
from pathlib import Path

import geopandas as gpd
import numpy as np
import rioxarray as rxr
import xarray as xr
from loguru import logger
from rasterio.enums import Resampling

from ..config.schema import VerdanceConfig
from ..utils.gee import write_raster
from .chm_sources import boundary_bounds_in, build_vrt, download_meta_tiles, footprint_dates


def meta_cache_path(cfg: VerdanceConfig, name: str, low_threshold: float, high_threshold: float) -> Path:
    """Cache location for a cropped canopy mask, keyed by release and height band."""
    version = cfg.data.meta_chm or "v1"
    tag = f"{name}_{version}_h{low_threshold:g}-{high_threshold:g}"
    return Path(cfg.output.base_dir) / "database" / "meta_canopy" / f"{tag}.tif"


def meta_binary_canopy(
    geo_boundary_gdf: gpd.GeoDataFrame,
    cfg: VerdanceConfig,
    low_threshold: float,
    high_threshold: float,
    cache_path: Path | None = None,
    overwrite: bool = True,
) -> xr.DataArray:
    """Canopy mask over the boundary as a (band, y, x) DataArray in cfg.crs.

    Canopy pixels (height in [low_threshold, high_threshold]) are 1, other
    mapped pixels 0, unmapped pixels NaN (tile nodata) — the nodata semantics
    of t30.canopy_fraction_tiles. Binarised before reprojection (nearest neighbour),
    so no height is ever interpolated. When cache_path is given the mask is
    cached as GeoTIFF and reused if overwrite is False.

    The NaN case only exists for v2, whose tiles this package masks to the
    imagery footprints on download (nodata 255). v1 tiles declare no nodata and
    ship no footprints, so an unimaged v1 pixel reads 0 and is counted as
    mapped-but-treeless, deflating cover where imagery is missing.

    Unlike t30.canopy_fraction_tiles, this reads only the boundary window out of a VRT
    over the tiles, because a Meta tile is 32768x32768 (v2) or 65536x65536 (v1)
    pixels — 8-32 GB if it were ever materialised whole.
    """
    if cache_path is not None and cache_path.exists() and not overwrite:
        logger.debug(f"Using cached Meta canopy raster {cache_path}")
        with rxr.open_rasterio(cache_path, masked=True) as src:
            return src.load()

    from ..utils.cache import cache_dir_for

    version = cfg.data.meta_chm or "v1"
    cache_dir = cache_dir_for(cfg)
    paths = download_meta_tiles(geo_boundary_gdf, cache_dir, version=version)
    if not paths:
        raise FileNotFoundError(f"No Meta CHM {version} tiles cover the boundary")
    dates = footprint_dates(paths)
    if dates:
        logger.info(f"Meta CHM {version} imagery dates for this area: {dates[0]} to {dates[1]}")

    import rasterio
    from shapely.geometry import box

    def _tile_center_x(p: str) -> float:
        with rasterio.open(p) as src:
            b = src.bounds
            return 0.5 * (b.left + b.right)

    centers = [(_tile_center_x(p), p) for p in paths]
    xs = [c for c, _ in centers]
    with rasterio.open(paths[0]) as src:
        is_geographic = bool(src.crs is not None and src.crs.is_geographic)
    split_thresh = 100.0 if is_geographic else 1e7
    if min(xs) < -split_thresh and max(xs) > split_thresh:
        tile_groups = [g for g in ([p for c, p in centers if c < 0], [p for c, p in centers if c >= 0]) if g]
    else:
        tile_groups = [paths]

    reprojected_parts: list[xr.DataArray] = []
    for group in tile_groups:
        key = hashlib.sha1("|".join(sorted(Path(p).stem for p in group)).encode()).hexdigest()[:12]
        vrt = build_vrt(group, cache_dir / "vrt" / f"meta_{version}_{key}.vrt")
        target_gdf = geo_boundary_gdf
        if len(tile_groups) > 1:
            with rasterio.open(vrt) as vsrc:
                vrt_box = gpd.GeoDataFrame(geometry=[box(*vsrc.bounds)], crs=vsrc.crs).to_crs(geo_boundary_gdf.crs)
            clipped = gpd.clip(geo_boundary_gdf, vrt_box)
            if clipped.empty:
                continue
            target_gdf = clipped
        # pad by a few native pixels so reprojection has no empty edge
        bounds = boundary_bounds_in(vrt, target_gdf, pad=5.0)
        with rxr.open_rasterio(vrt, masked=True) as src:
            heights = src.rio.clip_box(*bounds).load()

        binary = ((heights >= low_threshold) & (heights <= high_threshold)).astype("float32")
        binary = binary.where(heights.notnull()).rio.write_nodata(np.nan)
        reprojected_parts.append(binary.rio.reproject(cfg.crs, resampling=Resampling.nearest, nodata=np.nan))

    if len(reprojected_parts) == 1:
        da = reprojected_parts[0]
    else:
        from rioxarray.merge import merge_arrays

        da = merge_arrays(reprojected_parts, nodata=np.nan)

    if cache_path is not None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        write_raster(da, cache_path)
        # Beside the mask, what it was made from. The imagery dates are a
        # property of the tiles that covered this area and of nothing else, so
        # without a sidecar they live only in this run's log — and a published
        # canopy figure cannot say what year it describes.
        (cache_path.with_suffix(".provenance.json")).write_text(
            json.dumps({
                "source": "meta_chm",
                "release": version,
                "height_band_m": [low_threshold, high_threshold],
                "imagery_dates": list(dates) if dates else None,
                "tiles": sorted(Path(x).name for x in paths),
            }, indent=2)
        )

    return da
