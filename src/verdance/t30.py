"""T30 — the "30" of the rule: canopy cover per census unit.

Computes the share of each sub-geo unit under tree canopy, from local CHM
raster tiles, the Meta/WRI canopy height model, a Google Earth Engine asset or
tree polygons, whichever the config sets.
"""

import os
from pathlib import Path

import time
import numpy as np
import pandas as pd
import shapely
import geopandas as gpd
import xarray as xr
import rioxarray as rxr
from rioxarray.merge import merge_arrays
from rasterstats import zonal_stats
from loguru import logger
from pyspark.sql.session import SparkSession

from .config.schema import CANOPY_PRODUCTS, VerdanceConfig
from .utils.canopy import (
    AREA_COLUMNS,
    BOUND_COLUMNS,
    crown_geometries,
    load_survey_extent,
    observed_area,
    split_by_height,
    with_coverage_bounds,
)
from .utils.manifest import _code_str
from .utils.data_processing import (
    get_sub_geo_boundaries,
    find_overlapping_rasters,
    load_trees_gdf,
    drop_geo_views,
    with_parent_code,
    write_csv_atomic,
)


def _total_ram_bytes() -> int:
    """Physical RAM in bytes, or 0 when it cannot be determined."""
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (AttributeError, OSError, ValueError):
        return 0


def canopy_fraction_tiles(
    chm_paths_lst: list, low_threshold: float, high_threshold: float,
    target_crs: str | None = None, overlap: str = "latest",
    product: str = "height", fraction_max: float = 100.0, nodata: float | None = None,
) -> xr.DataArray:
    """Merge local canopy raster tiles into one canopy-fraction array in [0, 1].

    `product` says what the pixels hold, because the three kinds cannot be told
    apart from the numbers alone and reading one as another is silent:

    - `height` — a canopy height model in metres, binarised by the run's height
      band: 1 inside `low_threshold`..`high_threshold`, 0 outside.
    - `mask` — someone else already thresholded it, so 1 is canopy and 0 is not.
      Read as a height model, every pixel of a wooded city falls below a 3 m
      floor and the unit reports 0 % cover.
    - `fraction` — the share of the pixel under canopy, on 0..`fraction_max`.
      Read as a height model, a 3-60 band keeps the pixels between 3 % and 60 %
      cover and drops the densest ones: a fixture of 0/50/80/100 % cover,
      truly 57.5 % canopy, reads 25 %.

    `nodata` applies a value the tiles do not declare themselves (255 and -9999
    are common); a tile that declares its own different value is refused rather
    than silently overridden.

    Tiles are opened with their nodata mask applied, so nodata pixels stay NaN
    in the result and are excluded from canopy-cover statistics rather than
    being counted as no-canopy. Where tiles overlap, overlap="latest" keeps
    the last path in sorted order and "max" the per-pixel maximum height
    (data.chm_overlap).

    This is the `data.chm_tiles_dir` path, written for survey products tiled
    small — Defra VOM ships 5000x5000 px tiles (~95 MB each), and the mosaic for
    one English district spans up to 244 of them. It builds the whole mosaic in
    driver memory, so it does not suit globally-tiled models: one Meta/WRI CHM
    tile is 32768x32768 (v2) or 65536x65536 (v1) pixels, i.e. 8-32 GB on its
    own. Those belong to `data.meta_chm`, whose path (optional.canopy_meta)
    reads only the boundary window out of a VRT. The size check below turns
    that mistake into an error rather than an out-of-memory kill.
    """
    if overlap not in ("latest", "max"):
        raise ValueError(f"overlap must be 'latest' or 'max', got {overlap!r}")
    if product not in CANOPY_PRODUCTS:
        raise ValueError(f"product must be one of {list(CANOPY_PRODUCTS)}, got {product!r}")
    chm_paths_lst = sorted(str(p) for p in chm_paths_lst)
    logger.info(f"Binarising {len(chm_paths_lst)} CHM tiles")

    chm_xr_lst = []
    try:
        for file in chm_paths_lst:
            try:
                temp_rast = rxr.open_rasterio(file, masked=True)
                # probe a single pixel so an unreadable tile is caught and named here,
                # without forcing the whole tile resident: a full `.values` per tile held
                # every tile in memory at once on top of the mosaic merge_arrays then
                # builds. Defra VOM tiles are 5000x5000 at 1 m, so one is ~95 MB (float32)
                # and English districts reach 244 overlapping tiles (median 18, p90 60).
                temp_rast[0, :1, :1].values
            except Exception as e:
                logger.error(f"Error reading {file}: {e}")
                continue
            # Outside the read guard: a nodata value that contradicts the file is
            # a fault in the config, not an unreadable tile, and skipping it here
            # would leave the run with no tiles and a misleading reason. Check only
            # metadata here so the RAM guard below still runs before any tile is
            # materialised in memory.
            _check_declared_nodata(temp_rast, nodata, file)
            chm_xr_lst.append(temp_rast)

        if not chm_xr_lst:
            raise FileNotFoundError("No readable CHM tiles overlap the boundary")

        # Validate uniform CRS across tiles before merging
        tile_crs_set = {a.rio.crs for a in chm_xr_lst if a.rio.crs is not None}
        if len(tile_crs_set) > 1:
            raise ValueError(f"CHM tiles have mixed CRSs ({tile_crs_set}) — reproject them to a single CRS")

        # Estimate the merged mosaic bbox in float32 bytes; refuse when it cannot fit in RAM
        res_x, res_y = (abs(v) for v in chm_xr_lst[0].rio.resolution())
        bounds_list = [a.rio.bounds() for a in chm_xr_lst]
        union_w = max(b[2] for b in bounds_list) - min(b[0] for b in bounds_list)
        union_h = max(b[3] for b in bounds_list) - min(b[1] for b in bounds_list)
        union_px = int((union_w / res_x) * (union_h / res_y)) if res_x > 0 and res_y > 0 else 0
        sum_px = sum(int(a.sizes["y"]) * int(a.sizes["x"]) for a in chm_xr_lst)
        est_bytes = max(union_px, sum_px) * 4
        ram = _total_ram_bytes()
        biggest = max(int(a.sizes["y"]) * int(a.sizes["x"]) for a in chm_xr_lst)
        if ram and est_bytes > ram:
            raise MemoryError(
                f"{len(chm_xr_lst)} CHM tiles would merge into a {est_bytes / 2**30:.1f} GB mosaic, "
                f"more than this machine's {ram / 2**30:.1f} GB of RAM (largest tile {biggest:,} px). "
                "Process a finer geo_level, or — if these are globally-tiled rasters such as the "
                "Meta/WRI CHM — set data.meta_chm instead of data.chm_tiles_dir, which reads only "
                "the boundary window."
            )
        if ram and est_bytes > ram / 2:
            logger.warning(
                f"CHM mosaic for this region is ~{est_bytes / 2**30:.1f} GB against {ram / 2**30:.1f} GB "
                "of RAM; reprojection may double it. Consider a finer geo_level."
            )
        try:
            prepared = [_prepare_tile_for_merge(a, nodata) for a in chm_xr_lst]
            merged_chm_xr = merge_arrays(
                prepared, method="last" if overlap == "latest" else "max", nodata=np.nan
            )
        except MemoryError as e:
            # the mosaic is a driver-side numpy/Python array (not Spark JVM heap)
            raise MemoryError(
                f"Could not merge {len(chm_xr_lst)} CHM tiles into one mosaic in Python memory ({e}). "
                "Process a finer geo_level or use data.meta_chm for globally-tiled models."
            ) from e
    finally:
        for a in chm_xr_lst:
            a.close()

    binary = _as_canopy_fraction(merged_chm_xr, product, low_threshold, high_threshold, fraction_max)
    binary = binary.where(merged_chm_xr.notnull()).rio.write_nodata(np.nan)
    if target_crs is not None and binary.rio.crs is not None:
        from pyproj import CRS as ProjCRS
        from rasterio.enums import Resampling
        if binary.rio.crs != ProjCRS.from_user_input(target_crs):
            binary = binary.rio.reproject(target_crs, resampling=Resampling.nearest, nodata=np.nan)
    return binary


def _check_declared_nodata(rast: xr.DataArray, nodata: float | None, path: str) -> None:
    """Refuse a `canopy_nodata` setting that contradicts the tile's own nodata tag (metadata-only)."""
    if nodata is None:
        return
    # With masked=True the file's own value moves to `encoded_nodata` and
    # `nodata` becomes NaN, so the encoded one is what the tile actually says.
    declared = rast.rio.encoded_nodata
    if declared is None:
        declared = rast.rio.nodata
    if declared is not None and not np.isnan(float(declared)) and float(declared) != float(nodata):
        raise ValueError(
            f"{path} declares nodata {declared} but data.canopy_nodata is {nodata}. "
            "Remove data.canopy_nodata to trust the file, or fix the tiles — reading both as "
            "nothing would drop valid pixels, and reading either as data would invent canopy."
        )


def _prepare_tile_for_merge(rast: xr.DataArray, nodata: float | None) -> xr.DataArray:
    """Ensure every tile carries NaN nodata before `merge_arrays` so gaps stay NaN and overlaps don't wipe valid data."""
    if nodata is not None:
        base = rast.astype("float32") if np.issubdtype(rast.dtype, np.integer) else rast
        return base.where(rast != nodata).rio.write_nodata(np.nan)
    if rast.rio.nodata is None:
        base = rast.astype("float32") if np.issubdtype(rast.dtype, np.integer) else rast
        return base.rio.write_nodata(np.nan)
    return rast


def _apply_declared_nodata(rast: xr.DataArray, nodata: float | None, path: str) -> xr.DataArray:
    """Mask `nodata` where the tile declares none itself; refuse a contradiction.

    A product that ships 255 or -9999 as a plain number is read as data, which
    makes a hole in the coverage either canopy or a negative tree. The config
    can declare the value, but only where the file is silent: if the tile says
    one thing and the config another, one of the two is wrong about this raster
    and guessing which would decide the coverage of the whole study.
    """
    _check_declared_nodata(rast, nodata, path)
    if nodata is None:
        return rast
    return _prepare_tile_for_merge(rast, nodata)


def _as_canopy_fraction(
    values: xr.DataArray, product: str, low_threshold: float, high_threshold: float, fraction_max: float,
) -> xr.DataArray:
    """Convert a canopy raster's pixels to the fraction of each pixel under canopy."""
    if product == "height":
        return ((values >= low_threshold) & (values <= high_threshold)).astype("float32")

    finite = values.where(values.notnull())
    low, high = float(finite.min()), float(finite.max())
    if product == "mask":
        if not np.isnan(low) and (low < 0 or high > 1 or not _is_binary(finite)):
            raise ValueError(
                f"data.canopy_product is 'mask' but the tiles hold values from {low:g} to {high:g}, "
                "not 0 and 1. Set canopy_product: fraction (with canopy_fraction_max) for a cover "
                "percentage, or height for a canopy height model."
            )
        return finite.astype("float32")

    if not np.isnan(low) and (low < 0 or high > fraction_max):
        raise ValueError(
            f"data.canopy_product is 'fraction' but the tiles hold values from {low:g} to {high:g}, "
            f"outside 0..{fraction_max:g} (data.canopy_fraction_max). A percentage declared as a 0-1 "
            "share reads as a hundredfold canopy; set canopy_fraction_max to what full cover is."
        )
    return (finite / fraction_max).astype("float32")


def _is_binary(values: xr.DataArray) -> bool:
    """Whether every valid pixel is exactly 0 or 1."""
    unique = np.unique(values.values[~np.isnan(values.values)])
    return bool(np.all(np.isin(unique, (0.0, 1.0))))


def get_canopy_cover_raster(subgeo_gdf: gpd.GeoDataFrame, binary_chm_xr: xr.DataArray) -> gpd.GeoDataFrame:
    """Per-unit canopy cover (%) via zonal statistics on a canopy-fraction raster.

    Pixels hold canopy fraction in [0, 1]: 1/0 for a binarised CHM, or the
    fraction of canopy sub-pixels for a coarsened GEE download. Cover is the
    mean fraction over valid pixels (pixel centres inside the unit). Nodata
    (NaN) pixels are excluded from both numerator and denominator;
    total_pixels is the number of valid pixels per unit, and
    `canopy_area_m2` the observed canopy in square metres.

    A pixel belongs to the unit containing its **centre** — `rasterstats`
    credits a pixel to one unit — where T30_buildings counts every pixel
    touching a buffer. Both conventions are recorded in
    `utils.canopy.PIXEL_EDGE_CONVENTION`: at 1 m they differ by less than the
    boundary itself is accurate to, but a crown lying on a unit boundary is
    split between units here and credited whole to both buffers there.
    """
    logger.debug("Calculating canopy cover from raster")

    zs = zonal_stats(
        subgeo_gdf,
        binary_chm_xr[0].values,
        affine=binary_chm_xr.rio.transform(),
        stats=["sum", "count"],
        nodata=np.nan,
    )
    canopy = [z["sum"] or 0 for z in zs]
    valid = [z["count"] or 0 for z in zs]
    xres, yres = binary_chm_xr.rio.resolution()
    pixel_area = abs(xres * yres)
    subgeo_gdf = subgeo_gdf.copy()
    subgeo_gdf["canopy_cover"] = [
        round(100 * c / t, 3) if t else np.nan for c, t in zip(canopy, valid)
    ]
    subgeo_gdf["canopy_area_m2"] = [round(c * pixel_area, 3) for c in canopy]
    # Nothing is assumed on the raster path: a canopy pixel was observed as one
    subgeo_gdf["canopy_modelled_m2"] = 0.0
    # ...and every pixel of a height model has a height
    subgeo_gdf["canopy_unknown_m2"] = 0.0
    # What the raster actually saw, against what the unit is: nodata is not canopy
    # and not bare ground, and the difference is what the bounds are made of.
    subgeo_gdf["observed_area_m2"] = [round(v * pixel_area, 3) for v in valid]
    subgeo_gdf["eligible_area_m2"] = subgeo_gdf.geometry.area.round(3)
    subgeo_gdf["total_pixels"] = valid
    return with_coverage_bounds(subgeo_gdf)


def get_canopy_cover_vector(
    subgeo_gdf: gpd.GeoDataFrame,
    trees_gdf: gpd.GeoDataFrame,
    survey_extent: gpd.GeoDataFrame | None = None,
    heightless_gdf: gpd.GeoDataFrame | None = None,
) -> gpd.GeoDataFrame:
    """Vector-based canopy cover: canopy area inside each census unit / unit area.

    Every tree becomes a crown polygon first — a mapped crown as it stands, a
    point as a disc of its recorded area (see `utils.canopy.crown_geometries`)
    — and the crowns are then clipped to each unit and unioned per unit. A
    crown straddling two units therefore contributes only its own part to each,
    overlapping crowns are not double-counted, and the canopy credited to a
    unit cannot exceed the unit: before the discs, two 60 m² point records in a
    100 m² unit reported 120 % cover.

    Alongside the cover, `canopy_area_m2` is the measured canopy and
    `canopy_modelled_m2` the part of it coming from modelled discs — the share
    of the answer that rests on the point assumption rather than on a surveyed
    crown. Where a disc overlaps a mapped crown the overlap is counted in
    both, so the modelled figure is an upper bound on what the assumption
    contributed. `total_pixels` holds the unit area in m² (1 m² ≈ one pixel)
    so the Merge step can area-weight its aggregation, consistent with the
    raster path.

    `heightless_gdf` holds the trees whose height was never recorded. They stay
    out of the cover, and the ground only they shade is `canopy_unknown_m2`,
    which raises `canopy_cover_max`: the 30 % verdict is then withheld exactly
    where those crowns could change it.
    """
    logger.debug("Calculating canopy cover from tree vectors")

    subgeo_gdf = subgeo_gdf.copy()
    unit_areas = subgeo_gdf.geometry.area
    units = subgeo_gdf[["geometry"]].reset_index(names="_idx")

    def _clip(trees: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
        crowns = crown_geometries(trees)
        if crowns.empty:
            return crowns.assign(_idx=pd.Series(dtype=units["_idx"].dtype))
        return gpd.overlay(crowns, units, how="intersection", keep_geom_type=True)

    def _union_area(pieces: gpd.GeoDataFrame) -> pd.Series:
        if pieces.empty:
            return pd.Series(0.0, index=subgeo_gdf.index)
        areas = pieces.groupby("_idx").geometry.agg(lambda g: shapely.union_all(g.values).area)
        return areas.reindex(subgeo_gdf.index).fillna(0.0).astype(float)

    pieces = _clip(trees_gdf)
    canopy_area = _union_area(pieces)
    modelled_area = _union_area(pieces[pieces["crown_modelled"].astype(bool)])
    unknown_area = pd.Series(0.0, index=subgeo_gdf.index)
    if heightless_gdf is not None and not heightless_gdf.empty:
        # Only the ground no qualifying crown already covers is in question
        either = pd.concat([pieces, _clip(heightless_gdf)], ignore_index=True)
        unknown_area = (_union_area(either) - canopy_area).clip(lower=0)
    surveyed = observed_area(subgeo_gdf, survey_extent)
    # Any mapped canopy inside the unit that overhangs or sits outside the
    # declared survey_extent is ground we *do* know has canopy — include it in
    # observed_area_m2 so canopy_cover never exceeds 100 % and the overhanging
    # crown is not double-counted as unobserved ground in canopy_cover_max.
    if survey_extent is not None and not survey_extent.empty and not pieces.empty:
        ext = survey_extent.to_crs(subgeo_gdf.crs) if survey_extent.crs and subgeo_gdf.crs else survey_extent
        survey_geom = shapely.union_all(ext.geometry.values)
        if survey_geom is not None and not survey_geom.is_empty:
            diff_geoms = shapely.difference(pieces.geometry.values, survey_geom)
            keep = (~shapely.is_missing(diff_geoms)) & (~shapely.is_empty(diff_geoms))
            overhang = pieces.assign(geometry=diff_geoms).loc[keep]
            surveyed = (surveyed + _union_area(overhang)).clip(upper=unit_areas)
    subgeo_gdf["canopy_area_m2"] = canopy_area.round(3)
    subgeo_gdf["canopy_modelled_m2"] = modelled_area.round(3)
    subgeo_gdf["canopy_unknown_m2"] = unknown_area.round(3)
    subgeo_gdf["observed_area_m2"] = surveyed.round(3)
    subgeo_gdf["eligible_area_m2"] = unit_areas.round(3)
    # Cover is over what was surveyed, not over the whole unit: a street-tree
    # survey that touches a corner of a unit says nothing about the rest of it.
    subgeo_gdf["canopy_cover"] = (canopy_area / surveyed.where(surveyed > 0) * 100).round(3)
    subgeo_gdf["total_pixels"] = unit_areas.fillna(0).round().astype(int)
    return with_coverage_bounds(subgeo_gdf)


def heightless_share(
    subgeo_gdf: gpd.GeoDataFrame, trees_gdf: gpd.GeoDataFrame, heightless_gdf: gpd.GeoDataFrame,
) -> pd.Series:
    """Per unit, the % of the mapped tree crowns touching it that have no recorded height (0 where there are none)."""
    units = subgeo_gdf[["geometry"]].reset_index(names="_idx")

    def _to_crowns(trees: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
        if trees.empty:
            return trees
        try:
            return crown_geometries(trees)
        except ValueError:
            return trees[["geometry"]]

    def _count(trees: gpd.GeoDataFrame) -> pd.Series:
        crowns = _to_crowns(trees)
        if crowns.empty:
            return pd.Series(0, index=subgeo_gdf.index)
        hits = gpd.sjoin(units, crowns[["geometry"]], how="inner", predicate="intersects")
        return hits.groupby("_idx").size().reindex(subgeo_gdf.index).fillna(0)

    total = _count(trees_gdf)
    return (100 * _count(heightless_gdf) / total.where(total > 0)).fillna(0).round(1)


def process_geo_code(
    sedona: SparkSession,
    geo_level: str,
    geo_code: str,
    sub_geo_level: str,
    cfg: VerdanceConfig,
    output_dir: Path,
    low_threshold: int = 3,
    high_threshold: int = 60,
    gee_scale: float = 1.0,
    overwrite: bool = True,
) -> pd.DataFrame | None:
    """Compute T30 (canopy cover %) per sub_geo_level unit within one geo_code.

    Canopy source, in priority order: local CHM raster tiles
    (cfg.data.chm_tiles_dir) > the Meta/WRI CHM from AWS (cfg.data.meta_chm,
    v1 or v2) > a GEE canopy-height asset binarised server-side and
    downloaded at gee_scale metres (cfg.data.canopy_height_ee_path) > tree
    polygon areas (cfg.data.trees_dir). Writes `T30_<geo_code>.csv` with columns <sub_geo_level>, canopy_cover,
    canopy_area_m2, canopy_modelled_m2 (the part of the canopy modelled from
    point records), canopy_unknown_m2 (crowns of no recorded height, left out
    of the cover), heightless_crown_pct and total_pixels. Returns the
    DataFrame, the cached CSV when overwrite is False, or None on error.
    """
    start_time = time.time()
    logger.info(f"T30: processing {geo_code}")

    out_path = output_dir / f"T30_{_code_str(geo_code)}.csv"

    try:
        if out_path.exists() and not overwrite:
            return pd.read_csv(out_path)

        geo_boundary_sdf = get_sub_geo_boundaries(sedona, geo_level, geo_code, sub_geo_level)
        geo_boundary_gdf = gpd.GeoDataFrame(geo_boundary_sdf.toPandas(), geometry="geometry", crs=cfg.crs)

        if cfg.data.chm_tiles_dir:
            chm_dir = Path(cfg.data.chm_tiles_dir)
            chm_paths = find_overlapping_rasters(geo_boundary_gdf, chm_dir, pattern=cfg.data.chm_pattern)
            binary_chm_xr = canopy_fraction_tiles(
                chm_paths, low_threshold, high_threshold, target_crs=cfg.crs, overlap=cfg.data.chm_overlap,
                product=cfg.data.canopy_product, fraction_max=cfg.data.canopy_fraction_max,
                nodata=cfg.data.canopy_nodata,
            )
            geo_canopy_cover_df = get_canopy_cover_raster(geo_boundary_gdf, binary_chm_xr)

        elif cfg.data.meta_chm:
            from .optional.canopy_meta import meta_binary_canopy, meta_cache_path
            binary_chm_xr = meta_binary_canopy(
                geo_boundary_gdf, cfg, low_threshold, high_threshold,
                cache_path=meta_cache_path(cfg, geo_code, low_threshold, high_threshold), overwrite=overwrite,
            )
            geo_canopy_cover_df = get_canopy_cover_raster(geo_boundary_gdf, binary_chm_xr)

        elif cfg.data.canopy_height_ee_path:
            from .optional.canopy_gee import download_binary_canopy, gee_cache_path  # lazy: keeps ee/xee optional
            cache = gee_cache_path(cfg, geo_code, low_threshold, high_threshold, gee_scale)
            binary_chm_xr = download_binary_canopy(
                geo_boundary_gdf, cfg, low_threshold, high_threshold,
                scale=gee_scale, cache_path=cache, overwrite=overwrite,
            )
            geo_canopy_cover_df = get_canopy_cover_raster(geo_boundary_gdf, binary_chm_xr)

        elif cfg.data.trees_dir:
            trees_gdf = load_trees_gdf(Path(cfg.data.trees_dir), geo_boundary_gdf, cfg)
            in_band, heightless = split_by_height(trees_gdf, low_threshold, high_threshold)
            geo_canopy_cover_df = get_canopy_cover_vector(
                geo_boundary_gdf, in_band, survey_extent=load_survey_extent(cfg), heightless_gdf=heightless,
            )
            geo_canopy_cover_df["heightless_crown_pct"] = heightless_share(geo_boundary_gdf, trees_gdf, heightless)
            if len(heightless):
                logger.warning(
                    f"T30: {geo_code}: {len(heightless)} of {len(trees_gdf)} trees have no recorded height. They are "
                    "left out of canopy_cover and counted in canopy_cover_max, so meets_30 is unknown where they "
                    "could change it."
                )

        else:
            raise ValueError(
                "No canopy source configured — set one of chm_tiles_dir, meta_chm, "
                "canopy_height_ee_path, or trees_dir to compute T30"
            )

        if "heightless_crown_pct" not in geo_canopy_cover_df.columns:
            geo_canopy_cover_df["heightless_crown_pct"] = 0.0
        geo_canopy_cover_df = geo_canopy_cover_df[
            [sub_geo_level, "canopy_cover", *AREA_COLUMNS, *BOUND_COLUMNS, "heightless_crown_pct", "total_pixels"]
        ]
        geo_canopy_cover_df = with_parent_code(geo_canopy_cover_df, geo_level, geo_code, sub_geo_level)
        write_csv_atomic(geo_canopy_cover_df, out_path)

        end_time = time.time()
        logger.info(f"T30: {geo_code} — {len(geo_canopy_cover_df)} records in {end_time - start_time:.2f}s")
        return geo_canopy_cover_df

    except Exception:
        logger.exception(f"T30: error processing {geo_code}")
        return None
    finally:
        drop_geo_views(sedona, geo_code)
