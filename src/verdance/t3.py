"""T3 — the "3" of the rule: trees within a buffer of each building.

Counts the tree crowns whose centroid falls within ``--buffer`` metres of each
building, keeping only trees above the ``--tree_height`` and ``--tree_area``
thresholds, and writes one CSV per geo code.
"""

from pathlib import Path

import time
import pandas as pd
import geopandas as gpd
from loguru import logger
from pyspark.sql.dataframe import DataFrame
from pyspark.sql.session import SparkSession
from pyspark.sql.functions import monotonically_increasing_id

from .config.schema import VerdanceConfig
from .utils.data_processing import (
    filter_buffer_geometries,
    get_geometries,
    load_trees_gdf,
    sql_str,
    view_suffix,
    drop_geo_views,
    write_csv_atomic,
)
from .utils.manifest import _code_str
from .utils.sedona_rdd import create_spatial_rdds, count_trees_rdd


def read_trees_unique(
    sedona: SparkSession,
    trees_dir: Path,
    geo_boundary_gdf: gpd.GeoDataFrame,
    cfg: VerdanceConfig,
    geo_code: str,
    tree_area: int = 10,
    tree_height: int = 3,
) -> DataFrame:
    """Load trees for the geo_code boundary and register the `geo_trees_<geo_code>` view.

    Reads either a single tree file or the files in trees_dir overlapping
    geo_boundary_gdf (pass it buffered by the building buffer so edge
    buildings see trees in neighbouring tiles). Columns are renamed to the
    canonical tree_height/tree_area names and reprojected to cfg.crs, then
    filtered (area > tree_area, height > tree_height, both strict) and reduced
    to centroids with a generated tree_id.
    """
    logger.debug(f"Reading tree vector files for {geo_code}")

    geo_trees_gdf = load_trees_gdf(trees_dir, geo_boundary_gdf, cfg)
    geo_trees_gdf = geo_trees_gdf[geo_trees_gdf.geometry.notna() & ~geo_trees_gdf.geometry.is_empty].copy()

    # Deduplicate trees that fell on shared boundaries between adjacent tree files
    if not geo_trees_gdf.empty:
        geo_trees_gdf["_wkb"] = geo_trees_gdf.geometry.to_wkb()
        geo_trees_gdf = geo_trees_gdf.drop_duplicates(subset="_wkb").drop(columns="_wkb")

    # Apply height and area filters in pandas before Spark so extra all-null columns or empty sets don't fail Spark inference
    if "tree_height" in geo_trees_gdf.columns:
        geo_trees_gdf = geo_trees_gdf[pd.to_numeric(geo_trees_gdf["tree_height"], errors="coerce") > tree_height]
    if "tree_area" in geo_trees_gdf.columns:
        geo_trees_gdf = geo_trees_gdf[pd.to_numeric(geo_trees_gdf["tree_area"], errors="coerce") > tree_area]
    elif tree_area > 0 and not geo_trees_gdf.empty:
        is_poly = geo_trees_gdf.geometry.geom_type.isin(["Polygon", "MultiPolygon"])
        if is_poly.any():
            geo_trees_gdf = geo_trees_gdf[~is_poly | (geo_trees_gdf.geometry.area > tree_area)]

    if geo_trees_gdf.empty:
        geo_trees_sdf = sedona.sql(
            "SELECT CAST(NULL AS GEOMETRY) AS geometry, CAST(NULL AS BIGINT) AS tree_id WHERE 1 = 0"
        )
    else:
        centroids_gdf = gpd.GeoDataFrame(geometry=geo_trees_gdf.geometry.centroid, crs=cfg.crs).reset_index(drop=True)
        geo_trees_sdf = (
            sedona.createDataFrame(centroids_gdf)
            .withColumn("tree_id", monotonically_increasing_id())
        )
    geo_trees_sdf.createOrReplaceTempView(f"geo_trees_{view_suffix(geo_code)}")

    return geo_trees_sdf


def count_trees(sedona: SparkSession, geo_code: str) -> pd.DataFrame:
    """Count trees per building buffer using a SQL spatial join.

    Every building is returned, with tree_count 0 when its buffer holds no
    tree — but the counts come from an inner spatial join plus a zero-fill
    rather than one LEFT JOIN on ST_Intersects. Sedona cannot push a spatial
    index through an outer join, so the LEFT JOIN form degenerated into a
    nested loop over every building x tree pair (the same trap
    t30_buildings.get_canopy_cover_buildings_vector documents). Measured on one
    English district (46k buildings x 68k trees): the LEFT JOIN form took
    1156 s, this form 3.4 s, and the RDD path 6.1 s; on the London region
    (2.83M x 2.58M) this form took 46.9 s and the RDD path 74.3 s. All agree on
    the tree total, and this form agrees row for row with the LEFT JOIN, while
    the RDD path omits buildings with no tree in range (4.5% of London).
    """
    sfx = view_suffix(geo_code)
    trees_within_buffer_sdf = sedona.sql(
        f"""
        SELECT b.building_id, COALESCE(c.tree_count, 0) AS tree_count
        FROM buildings_buffers_{sfx} b
        LEFT JOIN (
            SELECT bb.building_id, COUNT(*) AS tree_count
            FROM buildings_buffers_{sfx} bb, geo_trees_{sfx} t
            WHERE ST_Intersects(bb.geometry, t.geometry)
            GROUP BY bb.building_id
        ) c ON b.building_id = c.building_id
        """
    )
    return trees_within_buffer_sdf.toPandas()


def _attach_sub_geo_level(
    sedona, geo_tree_count_df: pd.DataFrame, geo_level: str, geo_code: str, sub_geo_level: str
) -> pd.DataFrame:
    """Join the sub_geo_level code of each building onto the counts.

    Uses the boundaries_buildings_overlay lookup so the assignment always
    matches the one Merge aggregates by — a spatial re-join can disagree with
    it for buildings in cells assigned to a neighbouring geo_level unit.
    """
    building_level_df = sedona.sql(
        f"""
        SELECT building_id, {sub_geo_level}
        FROM boundaries_buildings_overlay
        WHERE {geo_level} = {sql_str(geo_code)}
        """
    ).toPandas()
    # the RDD query path returns building_id as string while file-backed ids may be numeric
    building_level_df["building_id"] = building_level_df["building_id"].astype(str)
    geo_tree_count_df = geo_tree_count_df.assign(building_id=geo_tree_count_df["building_id"].astype(str))
    return geo_tree_count_df.merge(building_level_df, on="building_id", how="left")


def process_geo_code(
    sedona: SparkSession,
    query_method: str,
    geo_level: str,
    geo_code: str,
    sub_geo_level: str,
    cfg: VerdanceConfig,
    output_dir: Path,
    buffer: int = 100,
    tree_area: int = 10,
    tree_height: int = 3,
    overwrite: bool = True,
) -> pd.DataFrame | None:
    """Compute T3 (trees within `buffer` metres of each building) for one geo_code.

    Writes `T3_<geo_code>_<buffer>m.csv` to output_dir with columns
    building_id, tree_count_<buffer>m, <sub_geo_level>. Returns the DataFrame,
    the cached CSV when it exists and overwrite is False, or None on error.
    """
    start_time = time.time()
    logger.info(f"T3: processing {geo_code} with buffer {buffer}m")

    out_path = output_dir / f"T3_{_code_str(geo_code)}_{buffer}m.csv"

    try:
        if out_path.exists() and not overwrite:
            return pd.read_csv(out_path)

        geo_boundary_sdf = get_geometries(sedona, geo_level, geo_code, dissolve=True)
        geo_buildings_buffer_sdf = filter_buffer_geometries(
            sedona, geo_level, geo_code, "buildings", buffer, id_col="building_id"
        )

        trees_dir = Path(cfg.data.trees_dir)
        # Buffers reach `buffer` metres past the boundary, so trees are searched
        # against the widened boundary too
        search_gdf = gpd.GeoDataFrame(geo_boundary_sdf.toPandas(), geometry="geometry", crs=cfg.crs)
        search_gdf["geometry"] = search_gdf.buffer(buffer or 0)

        geo_trees_sdf = read_trees_unique(
            sedona, trees_dir, search_gdf, cfg, geo_code, tree_area, tree_height
        )

        if query_method == "sql":
            logger.debug("Executing T3 query using SQL")
            geo_tree_count_df = count_trees(sedona, geo_code)
        else:
            logger.debug("Executing T3 query using Spatial RDD")
            geo_buildings_buffer_rdd, geo_trees_rdd = create_spatial_rdds(
                geo_buildings_buffer_sdf, geo_trees_sdf, build_on_spatial_partitioned_rdd=True
            )
            geo_tree_count_sdf = count_trees_rdd(sedona, geo_buildings_buffer_rdd, geo_trees_rdd, "building_id", using_index=True)
            geo_tree_count_df = geo_tree_count_sdf.toPandas()

        geo_tree_count_df.rename(columns={"tree_count": f"tree_count_{buffer}m"}, inplace=True)
        geo_tree_count_df = _attach_sub_geo_level(sedona, geo_tree_count_df, geo_level, geo_code, sub_geo_level)
        write_csv_atomic(geo_tree_count_df, out_path)

        end_time = time.time()
        logger.info(f"T3: {geo_code} — {len(geo_tree_count_df)} records in {end_time - start_time:.2f}s")
        return geo_tree_count_df

    except Exception:
        logger.exception(f"T3: error processing {geo_code}")
        return None
    finally:
        drop_geo_views(sedona, geo_code)
