"""Canopy cover within a buffer of each building.

The per-building counterpart of `verdance.t30`: the same canopy sources,
reported for the neighbourhood of every footprint rather than per census unit.
"""

import functools
import time
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import rasterio
import rioxarray as rxr
import shapely
from affine import Affine
from loguru import logger
from pyproj import CRS
from pyspark.sql.session import SparkSession
from rasterio.features import geometry_mask
from rasterio.windows import Window

from .config.schema import VerdanceConfig
from .t30 import _check_declared_nodata, _is_binary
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
    get_geometries,
    filter_buffer_geometries,
    load_trees_gdf,
    find_overlapping_rasters,
    view_suffix,
    drop_geo_views,
    write_csv_atomic,
)

RESULT_COLUMNS = ["building_id", "tree_pixels", *AREA_COLUMNS, *BOUND_COLUMNS, "total_pixels", "canopy_cover"]


# Rasters are read in blocks of about this many pixels a side: buildings are
# grouped by the block they start in, so each block is read once.
_BLOCK_PIXELS = 1024


def _count_pixels(ds, geoms: np.ndarray, spec: dict) -> tuple[np.ndarray, np.ndarray]:
    """(canopy, valid) pixel totals of every geometry over one open raster.

    A pixel belongs to a geometry when it touches it (see
    `utils.canopy.PIXEL_EDGE_CONVENTION`).
    """
    tree, valid = np.zeros(len(geoms)), np.zeros(len(geoms))
    # Pixel-space bounds from the corners, whichever way the raster's axes run
    x0, y0, x1, y1 = shapely.bounds(geoms).T
    inverse = ~ds.transform
    cols, rows = zip(*(inverse * corner for corner in ((x0, y0), (x0, y1), (x1, y0), (x1, y1))))
    c0 = np.clip(np.floor(np.min(cols, axis=0)) - 1, 0, ds.width).astype(int)
    c1 = np.clip(np.ceil(np.max(cols, axis=0)) + 1, 0, ds.width).astype(int)
    r0 = np.clip(np.floor(np.min(rows, axis=0)) - 1, 0, ds.height).astype(int)
    r1 = np.clip(np.ceil(np.max(rows, axis=0)) + 1, 0, ds.height).astype(int)

    inside = np.flatnonzero((c1 > c0) & (r1 > r0))
    blocks = pd.DataFrame({"r": r0[inside] // _BLOCK_PIXELS, "c": c0[inside] // _BLOCK_PIXELS, "i": inside})
    for _, members in blocks.groupby(["r", "c"])["i"]:
        idx = members.to_numpy()
        top, left = int(r0[idx].min()), int(c0[idx].min())
        window = Window(left, top, int(c1[idx].max()) - left, int(r1[idx].max()) - top)
        pixels = ds.read(1, window=window)
        ok = np.isfinite(pixels)
        if spec["nodata"] is not None:
            nodata = spec["nodata"]
            ok &= pixels != (pixels.dtype.type(nodata) if pixels.dtype.kind == "f" else nodata)
        canopy = np.where(ok, _canopy_fraction(pixels, spec), 0.0)
        for i in idx:
            part = np.s_[r0[i] - top:r1[i] - top, c0[i] - left:c1[i] - left]
            transform = ds.transform * Affine.translation(c0[i], r0[i])
            touched = geometry_mask(
                [geoms[i]], (r1[i] - r0[i], c1[i] - c0[i]), transform, all_touched=True, invert=True,
            )
            valid[i] = np.count_nonzero(ok[part] & touched)
            tree[i] = canopy[part][touched].sum()
    return tree, valid


def _canopy_fraction(pixels: np.ndarray, spec: dict) -> np.ndarray:
    """Pixels as a canopy share in 0..1, by what the raster holds."""
    product = spec["product"]
    if product == "binary":  # already a canopy mask, or a share per coarse pixel
        return pixels.astype("float64")
    if product == "height":
        return ((pixels >= spec["low"]) & (pixels <= spec["high"])).astype("float64")
    if product == "mask":
        return (pixels == 1).astype("float64")
    fmax = spec["fraction_max"]
    return np.where((pixels >= 0) & (pixels <= fmax), pixels / fmax, 0.0)


def _zonal_counts(rows, specs: list[dict]):
    """Spark `mapPartitions` body: canopy and valid pixels per building, summed over the tiles."""
    ids, wkbs = [], []
    for building_id, wkb in rows:
        ids.append(building_id)
        wkbs.append(None if wkb is None else bytes(wkb))
    if not ids:
        return
    geoms = shapely.from_wkb(np.array(wkbs, dtype=object))
    keep = np.flatnonzero(~(shapely.is_missing(geoms) | shapely.is_empty(geoms)))
    geoms = geoms[keep]
    tree, valid = np.zeros(len(geoms)), np.zeros(len(geoms))
    for spec in specs:
        with rasterio.open(spec["path"]) as ds:
            t, v = _count_pixels(ds, geoms, spec)
        tree += t
        valid += v
    for i, *values in zip(keep, tree, valid, shapely.area(geoms)):
        yield (ids[i], *map(float, values))


def get_canopy_cover_buildings_raster(
    sedona: SparkSession,
    chm_paths: list,
    geo_code: str,
    epsg: int,
    low_threshold: float = 3,
    high_threshold: float = 60,
    already_binary: bool = False,
    product: str = "height",
    fraction_max: float = 100.0,
    nodata: float | None = None,
) -> pd.DataFrame:
    """Per-building canopy cover (%) from canopy rasters, distributed over Spark.

    Requires the `buildings_buffers_<geo_code>` temp view to be registered
    (done by filter_buffer_geometries()). Spark hands neighbouring buildings
    to the same task, which reads the raster windows under them and counts
    pixels with rasterio. Sedona's RS_ZonalStats did this before, and lost part
    of any buffer crossing one of its 512-pixel tiles whenever the raster's
    pixel width and height differed, even by a rounding error. The sum across tiles assumes non-overlapping tiles (callers
    composite overlapping ones with chm_sources.resolve_overlap): buffers
    spanning a tile boundary aggregate correctly.

    With already_binary=True the tiles are assumed to hold a 1/0/nodata canopy
    mask already (e.g. the cached GEE download) and the height-threshold
    binarisation is skipped.

    Returns a DataFrame with building_id, tree_pixels, canopy_area_m2 (the
    canopy in square metres, from the tiles' own pixel size), canopy_modelled_m2
    (always 0 here — a canopy pixel was observed, not assumed), total_pixels and
    canopy_cover (0-100, 3 dp); buildings falling entirely in nodata are dropped.

    Every pixel **touching** the buffer counts (`allTouched`), where T30 counts
    a pixel for the unit containing its centre — both conventions are recorded
    in `utils.canopy.PIXEL_EDGE_CONVENTION`.
    """
    sfx = view_suffix(geo_code)

    # Pre-filter: skip tiles that can't be decoded (corrupt compression or
    # invalid format), sampling rows at 25/50/75% of tile height to catch
    # mid-file corruption cheaply, and fail loudly on CRS mismatches — a tile
    # in another CRS would silently miss every building.
    expected_crs = CRS.from_epsg(epsg)
    import math

    specs: list[dict] = []
    pixel_areas: set[float] = set()
    for path in chm_paths:
        try:
            with rxr.open_rasterio(path, masked=True) as r:
                tile_crs = CRS.from_user_input(r.rio.crs) if r.rio.crs is not None else None
                if tile_crs != expected_crs:
                    raise ValueError(
                        f"Tile {path} is in {tile_crs} but the config CRS is "
                        f"EPSG:{epsg} — reproject the tiles or fix cfg.crs"
                    )
                _check_declared_nodata(r, nodata, str(path))
                declared = r.rio.encoded_nodata
                if declared is None:
                    declared = r.rio.nodata
                eff_nd: float | None = None
                if declared is not None and math.isfinite(float(declared)):
                    eff_nd = float(declared)
                elif nodata is not None and math.isfinite(float(nodata)):
                    eff_nd = float(nodata)
                if not already_binary and product in ("mask", "fraction"):
                    vals = r.where(r != nodata) if nodata is not None else r
                    finite = vals.where(vals.notnull())
                    low, high = float(finite.min()), float(finite.max())
                    if product == "mask":
                        if not np.isnan(low) and (low < 0 or high > 1 or not _is_binary(finite)):
                            raise ValueError(
                                f"data.canopy_product is 'mask' but {path} holds values from {low:g} to {high:g}, "
                                "not 0 and 1. Set canopy_product: fraction (with canopy_fraction_max) for a cover "
                                "percentage, or height for a canopy height model."
                            )
                    elif not np.isnan(low) and (low < 0 or high > fraction_max):
                        raise ValueError(
                            f"data.canopy_product is 'fraction' but {path} holds values from {low:g} to {high:g}, "
                            f"outside 0..{fraction_max:g} (data.canopy_fraction_max)."
                        )
                else:
                    n_rows = r.shape[1]
                    for frac in [0.25, 0.50, 0.75]:
                        _ = r.isel(y=slice(int(n_rows * frac), int(n_rows * frac) + 1)).values
                xres, yres = r.rio.resolution()
                pixel_areas.add(round(abs(xres * yres), 6))
            specs.append({
                "path": str(path), "nodata": eff_nd, "product": "binary" if already_binary else product,
                "low": low_threshold, "high": high_threshold, "fraction_max": fraction_max,
            })
        except ValueError:
            raise
        except Exception as e:
            logger.warning(f"Skipping unreadable tile {Path(path).name}: {e}")

    if not specs:
        raise FileNotFoundError(f"No valid CHM tiles found for {geo_code}")

    logger.debug(f"Loading {len(specs)}/{len(chm_paths)} valid CHM tiles")

    if not already_binary and product not in ("height", "mask", "fraction"):
        raise ValueError(f"Unknown canopy_product {product!r}, expected 'height', 'mask', or 'fraction'")

    # Neighbours share a task, so a task reads one stretch of the raster
    buffers = sedona.sql(
        f"SELECT building_id, ST_AsBinary(geometry) AS wkb, "
        f"FLOOR(ST_YMin(geometry) / 1000) AS _row, ST_XMin(geometry) AS _col FROM buildings_buffers_{sfx}"
    )
    n_tasks = min(sedona.sparkContext.defaultParallelism, buffers.count() // 500 + 1)
    counted = (
        buffers.repartitionByRange(n_tasks, "_row", "_col")
        .select("building_id", "wkb")
        .rdd.mapPartitions(functools.partial(_zonal_counts, specs=specs))
        .collect()
    )
    result_df = pd.DataFrame(counted, columns=["building_id", "tree_pixels", "total_pixels", "eligible_area_m2"])
    logger.debug(f"Counted canopy pixels around {len(result_df)} buildings before filtering")

    if result_df.empty:
        return pd.DataFrame(columns=RESULT_COLUMNS)

    # Drop buildings whose geometry fell entirely in nodata regions of the raster
    result_df = result_df[result_df["total_pixels"] > 0].copy()
    result_df["tree_pixels"] = result_df["tree_pixels"].fillna(0)
    result_df["canopy_cover"] = (100.0 * result_df["tree_pixels"] / result_df["total_pixels"]).round(3)
    if len(pixel_areas) > 1:
        logger.warning(
            f"CHM tiles for {geo_code} have different pixel sizes ({sorted(pixel_areas)} m²); "
            "canopy areas in m² use the largest, so a finer tile's canopy is overstated"
        )
    pixel_area = max(pixel_areas) if pixel_areas else 1.0
    result_df["canopy_area_m2"] = (result_df["tree_pixels"] * pixel_area).round(3)
    # Nothing is assumed on the raster path: a canopy pixel was observed as one
    result_df["canopy_modelled_m2"] = 0.0
    # ...and every pixel of a height model has a height
    result_df["canopy_unknown_m2"] = 0.0
    result_df["observed_area_m2"] = (result_df["total_pixels"] * pixel_area).round(3)
    result_df["eligible_area_m2"] = result_df["eligible_area_m2"].round(3)
    return with_coverage_bounds(result_df)[RESULT_COLUMNS]


def get_canopy_cover_buildings_vector(
    sedona: SparkSession,
    geo_code: str,
    trees_gdf: gpd.GeoDataFrame,
    low_threshold: float | None = None,
    high_threshold: float | None = None,
    survey_extent: gpd.GeoDataFrame | None = None,
) -> pd.DataFrame:
    """Per-building canopy cover (%) from tree vectors via a Sedona spatial join.

    Every tree becomes a crown polygon first — a mapped crown as it stands, a
    point as a disc of its recorded area (see `utils.canopy.crown_geometries`)
    — and the crowns are clipped to the buffer and unioned, so overlapping
    crowns are not double-counted and a crown reaching into the buffer
    contributes only the part that is inside it. This used to hold for a
    wholly polygonal inventory only: a single point among the crowns switched
    the whole calculation to summing recorded areas, and a 20 m crown
    overlapping a 10 m buffer by a quarter then reported **129.7 %** cover
    where clipping gives 25 %.

    `canopy_area_m2` is the measured canopy and `canopy_modelled_m2` the part
    of it coming from discs; `tree_pixels` keeps the canopy area under its
    original name, and `total_pixels` holds the buffer area in m² (1 m² ≈ one
    pixel) for consistency with the raster path. Buildings with no trees get 0.

    The spatial join is an inner join, which Sedona plans as a partitioned
    spatial join; a LEFT JOIN on ST_Intersects falls back to a nested loop over
    every building x tree pair (hours for a city). Buildings without trees are
    added back with 0 afterwards.
    """
    sfx = view_suffix(geo_code)

    result_df = sedona.sql(f"""
        SELECT building_id, geometry, ST_Area(geometry) AS _area
        FROM buildings_buffers_{sfx}
    """).toPandas()
    if result_df.empty:
        return pd.DataFrame(columns=RESULT_COLUMNS)

    # How much of each buffer the inventory covers. Undeclared, it covers all of
    # it — the assumption the vector path has always made, now stated.
    buffers = gpd.GeoDataFrame(result_df, geometry="geometry", crs=trees_gdf.crs)
    result_df["observed_area_m2"] = observed_area(buffers, survey_extent).round(3)
    result_df = result_df.drop(columns="geometry")

    trees_clean = trees_gdf[trees_gdf.geometry.notna() & ~trees_gdf.geometry.is_empty]
    trees_clean, heightless = split_by_height(trees_clean, low_threshold, high_threshold)

    crowns = crown_geometries(trees_clean)
    unknown_crowns = crown_geometries(heightless)

    if crowns.empty and unknown_crowns.empty:
        result_df["tree_pixels"] = 0.0
        result_df["canopy_area_m2"] = 0.0
        result_df["canopy_modelled_m2"] = 0.0
        result_df["canopy_unknown_m2"] = 0.0
        result_df["eligible_area_m2"] = result_df["_area"].round(3)
        result_df["total_pixels"] = result_df["_area"].round()
        result_df["canopy_cover"] = np.where(result_df["observed_area_m2"] > 0, 0.0, np.nan)
        return with_coverage_bounds(result_df)[RESULT_COLUMNS]

    def _clipped_union_area(subset: gpd.GeoDataFrame, column: str) -> pd.DataFrame:
        """Area of (union of these crowns) ∩ each buffer, per building."""
        if subset.empty:
            return pd.DataFrame({"building_id": result_df["building_id"].iloc[:0], column: pd.Series(dtype=float)})
        view = f"t30b_crowns_{column}_{sfx}"
        sedona.createDataFrame(subset[["geometry"]]).createOrReplaceTempView(view)
        try:
            return sedona.sql(f"""
                SELECT b.building_id,
                       ST_Area(ST_Intersection(FIRST(b.geometry), ST_Union_Aggr(t.geometry))) AS {column}
                FROM buildings_buffers_{sfx} b
                JOIN {view} t ON ST_Intersects(b.geometry, t.geometry)
                GROUP BY b.building_id
            """).toPandas()
        finally:
            sedona.catalog.dropTempView(view)

    result_df = result_df.merge(_clipped_union_area(crowns, "canopy_area_m2"), on="building_id", how="left")
    modelled = crowns[crowns["crown_modelled"].astype(bool)]
    result_df = result_df.merge(_clipped_union_area(modelled, "canopy_modelled_m2"), on="building_id", how="left")

    # Any mapped canopy inside the buffer that overhangs or lies outside the
    # declared survey_extent is ground we know has canopy — add it to
    # observed_area_m2 (capped at buffer area) so canopy_cover never exceeds
    # 100 % and overhanging crowns are not double-counted as unobserved.
    if survey_extent is not None and not survey_extent.empty and not crowns.empty:
        import shapely

        ext = survey_extent.to_crs(trees_gdf.crs) if survey_extent.crs and trees_gdf.crs else survey_extent
        survey_geom = shapely.union_all(ext.geometry.values)
        if survey_geom is not None and not survey_geom.is_empty:
            diff_geoms = shapely.difference(crowns.geometry.values, survey_geom)
            keep = (~shapely.is_missing(diff_geoms)) & (~shapely.is_empty(diff_geoms))
            overhang = crowns.assign(geometry=diff_geoms).loc[keep]
            if not overhang.empty:
                result_df = result_df.merge(_clipped_union_area(overhang, "_overhang_m2"), on="building_id", how="left")
                result_df["observed_area_m2"] = (
                    result_df["observed_area_m2"] + result_df["_overhang_m2"].fillna(0.0)
                ).clip(upper=result_df["_area"]).round(3)

    result_df["canopy_area_m2"] = result_df["canopy_area_m2"].fillna(0.0)
    if unknown_crowns.empty:
        result_df["canopy_unknown_m2"] = 0.0
    else:
        # Only the ground no qualifying crown already covers is in question
        either = gpd.GeoDataFrame(pd.concat([crowns, unknown_crowns], ignore_index=True), crs=trees_gdf.crs)
        result_df = result_df.merge(_clipped_union_area(either, "either_m2"), on="building_id", how="left")
        result_df["canopy_unknown_m2"] = (
            result_df["either_m2"].fillna(0.0) - result_df["canopy_area_m2"]
        ).clip(lower=0).round(3)
    result_df["canopy_modelled_m2"] = result_df["canopy_modelled_m2"].fillna(0.0)
    result_df = result_df[result_df["_area"] > 0].copy()
    result_df["tree_pixels"] = result_df["canopy_area_m2"].round(3)
    result_df["canopy_area_m2"] = result_df["canopy_area_m2"].round(3)
    result_df["canopy_modelled_m2"] = result_df["canopy_modelled_m2"].round(3)
    result_df["eligible_area_m2"] = result_df["_area"].round(3)
    result_df["total_pixels"] = result_df["_area"].round()
    observed = result_df["observed_area_m2"].where(result_df["observed_area_m2"] > 0)
    result_df["canopy_cover"] = (100.0 * result_df["tree_pixels"] / observed).round(3)
    return with_coverage_bounds(result_df)[RESULT_COLUMNS]


def process_geo_code(
    sedona: SparkSession,
    geo_level: str,
    geo_code: str,
    cfg: VerdanceConfig,
    output_dir: Path,
    buffer: int = 100,
    low_threshold: int = 3,
    high_threshold: int = 60,
    gee_scale: float = 1.0,
    overwrite: bool = True,
) -> pd.DataFrame | None:
    """Compute canopy cover (%) within `buffer` metres of each building in one geo_code.

    Canopy source, in T30's priority order: local CHM raster tiles
    (cfg.data.chm_tiles_dir) > the Meta/WRI CHM from AWS (cfg.data.meta_chm)
    > a GEE canopy-height asset binarised server-side
    (cfg.data.canopy_height_ee_path) > tree polygon areas (cfg.data.trees_dir).
    Writes `T30_buildings_<geo_code>_<buffer>m.csv` with columns building_id,
    tree_pixels, canopy_area_m2, canopy_modelled_m2, canopy_unknown_m2, total_pixels,
    canopy_cover. Returns the DataFrame, the cached CSV when overwrite is
    False, or None on error.
    """
    start_time = time.time()
    logger.info(f"T30_buildings: processing {geo_code} with buffer {buffer}m")

    out_path = output_dir / f"T30_buildings_{_code_str(geo_code)}_{buffer}m.csv"

    try:
        if out_path.exists() and not overwrite:
            return pd.read_csv(out_path)

        epsg = CRS.from_user_input(cfg.crs).to_epsg()
        if epsg is None:
            raise ValueError(
                f"cfg.crs '{cfg.crs}' has no EPSG code — T30_buildings needs one for ST_SetSRID"
            )

        get_geometries(sedona, geo_level, geo_code, dissolve=True)
        filter_buffer_geometries(sedona, geo_level, geo_code, "buildings", buffer, id_col="building_id")
        sfx = view_suffix(geo_code)

        # Buffered buildings extend up to `buffer` metres past the geo boundary,
        # so canopy tiles/trees must be selected against the widened boundary too
        boundary_gdf = gpd.GeoDataFrame(
            sedona.table(f"geo_boundary_{sfx}").toPandas(), geometry="geometry", crs=cfg.crs
        )
        search_gdf = boundary_gdf.copy()
        search_gdf["geometry"] = search_gdf.buffer(buffer or 0)

        if cfg.data.chm_tiles_dir:
            chm_paths = find_overlapping_rasters(search_gdf, Path(cfg.data.chm_tiles_dir), pattern=cfg.data.chm_pattern)
            if not chm_paths:
                raise FileNotFoundError(
                    f"No CHM tiles in {cfg.data.chm_tiles_dir} (pattern {cfg.data.chm_pattern!r}) overlap {geo_code}"
                )
            # Validate tile CRS and declared nodata before compositing so
            # mismatches fail loudly instead of silently mixing pixels, while
            # unreadable/corrupt tiles are skipped with a warning.
            expected_crs = CRS.from_epsg(epsg)
            valid_chm_paths = []
            for p in chm_paths:
                try:
                    with rxr.open_rasterio(p, masked=True) as r:
                        tile_crs = CRS.from_user_input(r.rio.crs) if r.rio.crs is not None else None
                        if tile_crs != expected_crs:
                            raise ValueError(
                                f"Tile {p} is in {tile_crs} but the config CRS is "
                                f"EPSG:{epsg} — reproject the tiles or fix cfg.crs"
                            )
                        _check_declared_nodata(r, cfg.data.canopy_nodata, str(p))
                    valid_chm_paths.append(p)
                except ValueError:
                    raise
                except Exception as e:
                    logger.warning(f"Skipping unreadable tile {Path(p).name}: {e}")
            if not valid_chm_paths:
                raise FileNotFoundError(f"No valid CHM tiles found for {geo_code}")
            chm_paths = valid_chm_paths
            # pixel counts are summed per tile, so overlapping tiles (e.g. survey
            # years) are first composited into non-overlapping chunks
            from .optional.chm_sources import resolve_overlap
            from .utils.cache import cache_dir_for
            chm_paths = resolve_overlap(
                chm_paths, cfg.data.chm_overlap,
                cache_dir_for(cfg) / "composite" / f"T30_buildings_{_code_str(geo_code)}_b{buffer}m",
                bounds=tuple(search_gdf.total_bounds),
                nodata=cfg.data.canopy_nodata,
            )
            result_df = get_canopy_cover_buildings_raster(
                sedona, chm_paths, geo_code, epsg, low_threshold, high_threshold,
                product=cfg.data.canopy_product,
                fraction_max=cfg.data.canopy_fraction_max,
                nodata=cfg.data.canopy_nodata,
            )

        elif cfg.data.meta_chm:
            from .optional.canopy_meta import meta_binary_canopy, meta_cache_path
            # buffer-suffixed cache: T30's raster only covers the unbuffered boundary bounds
            cache = meta_cache_path(cfg, f"{geo_code}_b{buffer}m", low_threshold, high_threshold)
            meta_binary_canopy(search_gdf, cfg, low_threshold, high_threshold, cache_path=cache, overwrite=overwrite)
            result_df = get_canopy_cover_buildings_raster(
                sedona, [cache], geo_code, epsg, already_binary=True
            )

        elif cfg.data.canopy_height_ee_path:
            from .optional.canopy_gee import download_binary_canopy, gee_cache_path  # lazy: keeps ee/xee optional
            # buffer-suffixed cache: T30's raster only covers the unbuffered boundary bounds
            cache = gee_cache_path(cfg, f"{geo_code}_b{buffer}m", low_threshold, high_threshold, gee_scale)
            download_binary_canopy(
                search_gdf, cfg, low_threshold, high_threshold,
                scale=gee_scale, cache_path=cache, overwrite=overwrite,
            )
            result_df = get_canopy_cover_buildings_raster(
                sedona, [cache], geo_code, epsg, already_binary=True
            )

        elif cfg.data.trees_dir:
            trees_gdf = load_trees_gdf(Path(cfg.data.trees_dir), search_gdf, cfg)
            result_df = get_canopy_cover_buildings_vector(
                sedona, geo_code, trees_gdf, low_threshold=low_threshold, high_threshold=high_threshold,
                survey_extent=load_survey_extent(cfg),
            )

        else:
            raise ValueError(
                "No canopy source configured — set one of chm_tiles_dir, meta_chm, "
                "canopy_height_ee_path, or trees_dir to compute T30_buildings"
            )

        result_df = result_df[RESULT_COLUMNS]
        write_csv_atomic(result_df, out_path)

        end_time = time.time()
        logger.info(f"T30_buildings: {geo_code} — {len(result_df)} records in {end_time - start_time:.2f}s")
        return result_df

    except Exception:
        logger.exception(f"T30_buildings: error processing {geo_code}")
        return None
    finally:
        drop_geo_views(sedona, geo_code)
