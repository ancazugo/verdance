"""Canopy cover within a buffer of each building.

The per-building counterpart of `verdance.t30`: the same canopy sources,
reported for the neighbourhood of every footprint rather than per census unit.
"""

from pathlib import Path

import time
import numpy as np
import pandas as pd
import geopandas as gpd
import rioxarray as rxr
from loguru import logger
from pyproj import CRS
from pyspark.sql.session import SparkSession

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
    """Per-building canopy cover (%) via distributed Sedona RS_ZonalStats.

    Requires the `buildings_buffers_<geo_code>` temp view to be registered
    (done by filter_buffer_geometries()). All tiles are binarised and loaded
    into one Sedona DataFrame so Spark distributes the (building x tile) join
    in a single job. SUM across tiles assumes non-overlapping tiles (callers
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
    # in another CRS would silently miss every building in RS_Intersects.
    expected_crs = CRS.from_epsg(epsg)
    from collections import defaultdict
    import functools
    import math

    paths_by_nd: dict[float | None, list[str]] = defaultdict(list)
    valid_paths = []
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
            valid_paths.append(str(path))
            paths_by_nd[eff_nd].append(str(path))
        except ValueError:
            raise
        except Exception as e:
            logger.warning(f"Skipping unreadable tile {Path(path).name}: {e}")

    if not valid_paths:
        raise FileNotFoundError(f"No valid CHM tiles found for {geo_code}")

    logger.debug(f"Loading {len(valid_paths)}/{len(chm_paths)} valid CHM tiles into Sedona")

    # Tile-explode large rasters into 512×512 chunks, then convert pixels into
    # canopy fraction in [0, 1] (`tile`) and valid-pixel counts according to
    # `product` (height / mask / fraction).
    # In Sedona / GeoTools:
    # - Finite file-declared nodata tags (e.g. -9999, 255) are preserved by
    #   RS_BandNoDataValue and skipped by RS_ZonalStats(raw_tile, ..., 'count'),
    #   but Jiffle's `isnull(rast[0])` does NOT treat finite file nodata as null.
    #   Grouping tiles by their effective finite nodata ensures RS_MapAlgebra
    #   always maps declared nodata to 0.0 even when low_threshold <= nodata <= high_threshold.
    # - Float32 tiles tagged with nodata=NaN (such as `resolve_overlap`, Meta v2,
    #   and GEE binary masks) report RS_BandNoDataValue IS NULL, and
    #   RS_ZonalStats(..., 'count') counts NaN as valid; Jiffle's `isnull(rast[0])`
    #   catches those NaN pixels (and must wrap all comparisons via ternary since
    #   Jiffle does not short-circuit &&/|| over null).
    if already_binary:
        inner_tree = "rast[0]"
    elif product == "height":
        inner_tree = f"(rast[0] >= {float(low_threshold)} && rast[0] <= {float(high_threshold)}) ? 1.0 : 0.0"
    elif product == "mask":
        inner_tree = "(rast[0] == 1.0) ? 1.0 : 0.0"
    elif product == "fraction":
        fmax = float(fraction_max)
        inner_tree = f"(rast[0] >= 0.0 && rast[0] <= {fmax}) ? (rast[0] / {fmax}) : 0.0"
    else:
        raise ValueError(f"Unknown canopy_product {product!r}, expected 'height', 'mask', or 'fraction'")

    group_dfs = []
    for nd_val, group_paths in paths_by_nd.items():
        if nd_val is not None:
            tree_script = f"out = isnull(rast[0]) ? 0.0 : (rast[0] == {nd_val} ? 0.0 : ({inner_tree}));"
            valid_script = f"out = isnull(rast[0]) ? 0.0 : (rast[0] == {nd_val} ? 0.0 : 1.0);"
        else:
            tree_script = f"out = isnull(rast[0]) ? 0.0 : ({inner_tree});"
            valid_script = "out = isnull(rast[0]) ? 0.0 : 1.0;"

        tile_expr = (
            f"CASE WHEN RS_BandNoDataValue(tile, 1) IS NOT NULL THEN tile "
            f"ELSE RS_MapAlgebra(tile, 'D', '{tree_script}') END"
            if already_binary
            else f"RS_MapAlgebra(tile, 'D', '{tree_script}')"
        )
        valid_tile_expr = f"RS_MapAlgebra(tile, 'D', '{valid_script}')"
        group_raw = (
            sedona.read.format("binaryFile")
            .load(group_paths)
            .selectExpr("RS_FromGeoTiff(content) AS raster")
        )
        group_exploded = group_raw.selectExpr("RS_TileExplode(raster, 512, 512) AS (x_idx, y_idx, tile)")
        group_dfs.append(
            group_exploded.selectExpr(
                f"{tile_expr} AS tile",
                "tile AS raw_tile",
                f"{valid_tile_expr} AS valid_tile",
                "(RS_BandNoDataValue(tile, 1) IS NOT NULL) AS has_file_nd",
            )
        )
    binary_sdf = functools.reduce(lambda a, b: a.unionAll(b), group_dfs)
    binary_sdf.createOrReplaceTempView(f"binary_tiles_{sfx}")

    buildings_sdf = sedona.sql(
        f"SELECT building_id, ST_SetSRID(geometry, {epsg}) AS geometry FROM buildings_buffers_{sfx}"
    )
    buildings_sdf.createOrReplaceTempView(f"buildings_partitioned_{sfx}")

    # 'sum' on `tile` = tree pixels (canopy fraction for fraction/coarsened GEE
    # masks); valid pixels use RS_ZonalStats(..., 'count') when the tile carries
    # a finite file-declared nodata tag, and `valid_tile` sum otherwise (which
    # excludes IEEE NaN and config-declared `canopy_nodata`). allTouched is true.
    result_sdf = sedona.sql(f"""
        SELECT
            b.building_id,
            SUM(RS_ZonalStats(bt.tile, b.geometry, 1, 'sum', true)) AS tree_pixels,
            SUM(
                CASE WHEN bt.has_file_nd
                     THEN RS_ZonalStats(bt.raw_tile,   b.geometry, 1, 'count', true)
                     ELSE RS_ZonalStats(bt.valid_tile, b.geometry, 1, 'sum',   true)
                END
            ) AS total_pixels
        FROM buildings_partitioned_{sfx} b, binary_tiles_{sfx} bt
        WHERE RS_Intersects(bt.tile, b.geometry)
        GROUP BY b.building_id
    """)

    result_df = result_sdf.toPandas()
    logger.debug(f"RS_ZonalStats returned {len(result_df)} buildings before filtering")

    if result_df.empty:
        return pd.DataFrame(columns=RESULT_COLUMNS)

    # Drop buildings whose geometry fell entirely in nodata regions of the raster
    result_df = result_df[result_df["total_pixels"] > 0].copy()
    result_df["tree_pixels"] = result_df["tree_pixels"].fillna(0)
    result_df["canopy_cover"] = (100.0 * result_df["tree_pixels"] / result_df["total_pixels"]).round(3)
    buffer_areas = sedona.sql(
        f"SELECT building_id, ST_Area(geometry) AS eligible_area_m2 FROM buildings_buffers_{sfx}"
    ).toPandas()
    result_df = result_df.merge(buffer_areas, on="building_id", how="left")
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
