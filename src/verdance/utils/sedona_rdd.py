from __future__ import annotations

from loguru import logger
from typing import TYPE_CHECKING

from sedona.spark.utils.adapter import Adapter
from sedona.spark.core.enums import GridType, IndexType
from sedona.spark.core.spatialOperator import JoinQueryRaw
from pyspark.sql.session import SparkSession
from pyspark.sql.dataframe import DataFrame

if TYPE_CHECKING:
    from sedona.spark.core.SpatialRDD import SpatialRDD


def create_spatial_rdds(query_sdf: DataFrame, object_sdf: DataFrame, build_on_spatial_partitioned_rdd: bool = True) -> tuple:
    """Convert two spatial DataFrames to partitioned SpatialRDDs with a quadtree index on the query side."""
    logger.debug("Creating Spatial RDDs for two spatial dataframes")

    query_rdd = Adapter.toSpatialRdd(query_sdf, "geometry")
    object_rdd = Adapter.toSpatialRdd(object_sdf, "geometry")

    query_rdd.analyze()
    object_rdd.analyze()

    # KDB-tree partitioning requires partitions <= records/2 and a non-empty envelope
    default_parallelism = query_sdf.sparkSession.sparkContext.defaultParallelism
    total = object_rdd.approximateTotalCount or 0
    if total >= 2 and query_rdd.approximateTotalCount:
        num_partitions = max(1, min(default_parallelism, total // 2))
        object_rdd.spatialPartitioning(GridType.KDBTREE, num_partitions)
        query_rdd.spatialPartitioning(object_rdd.getPartitioner())
        query_rdd.buildIndex(IndexType.QUADTREE, build_on_spatial_partitioned_rdd)
    elif total == 1 and query_rdd.approximateTotalCount:
        object_rdd.spatialPartitioning(GridType.QUADTREE, 1)
        query_rdd.spatialPartitioning(object_rdd.getPartitioner())
        query_rdd.buildIndex(IndexType.QUADTREE, build_on_spatial_partitioned_rdd)

    return query_rdd, object_rdd


def count_trees_rdd(
    sedona: SparkSession, query_rdd: SpatialRDD, object_rdd: SpatialRDD, query_column: str,
    using_index: bool = True, unique_objects: bool = False,
) -> DataFrame:
    """Count object features (trees) intersecting each query feature via an RDD spatial join.

    Inner-join semantics: query features intersecting no trees are absent from
    the result (tree_count >= 1 for all returned rows); downstream consumers
    fill missing counts with 0. With unique_objects, each tree is credited to
    a single query feature — for partitions such as census units, where a
    tree point on a shared edge would otherwise count in both; the object
    side's only attribute must then be its id.
    """
    logger.debug("Counting trees for each area using RDD")

    if not object_rdd.approximateTotalCount or not query_rdd.approximateTotalCount:
        from pyspark.sql.types import LongType, StringType, StructField, StructType

        return sedona.createDataFrame(
            [],
            StructType([StructField(query_column, StringType(), True), StructField("tree_count", LongType(), False)]),
        )

    query_result = JoinQueryRaw.SpatialJoinQueryFlat(object_rdd, query_rdd, using_index, True)
    query_result_sdf = Adapter.toDf(query_result, [query_column], ["treeID"], sedona)
    if unique_objects:
        # Use a Window row_number rather than orderBy().dropDuplicates(): Catalyst's
        # EliminateSorts rule can drop a standalone sort before dropDuplicates,
        # making tie-breaking for edge trees non-deterministic.
        from pyspark.sql import Window, functions as F

        w = Window.partitionBy("treeID").orderBy(F.col(query_column).asc_nulls_last())
        query_result_sdf = (
            query_result_sdf
            .withColumn("_rn", F.row_number().over(w))
            .filter(F.col("_rn") == 1)
            .drop("_rn")
        )

    geo_tree_count_df = (
        query_result_sdf
        .groupBy(query_column)
        .count()
        .withColumnRenamed("count", "tree_count")
        .orderBy(query_column)
    )

    return geo_tree_count_df
