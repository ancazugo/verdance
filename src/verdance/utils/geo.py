"""
Geometry helpers with no Spark or raster dependencies.

Kept deliberately light: `verdance.overture` and `verdance.optional.chm_sources`
both need the antimeridian rule, and neither should pull PySpark in to get it.
"""

import math

import geopandas as gpd
import shapely
from shapely.geometry import base as shapely_base

# A study area wider than this many degrees of longitude is taken to straddle
# the antimeridian rather than to be genuinely that wide. No city spans half
# the globe, whereas the naive bounds of a city on the dateline always do.
_CROSSING_SPAN_DEGREES = 180.0


def _split_sides(part_bounds: list[tuple[float, float, float, float]]) -> tuple[float | None, float | None]:
    """The real west and east edges of an extent whose parts straddle 180 degrees.

    Returns `(None, None)` when the parts do not fall either side of the line —
    a single geometry whose own vertices cross it cannot be split this way.
    """
    eastern = [b[0] for b in part_bounds if b[0] >= 0.0]  # parts lying just west of +180
    western = [b[2] for b in part_bounds if b[2] < 0.0]  # parts lying just east of -180
    if not eastern or not western:
        return None, None
    return min(eastern), max(western)


def antimeridian_total_bounds(boundary_gdf: gpd.GeoDataFrame) -> tuple[float, float, float, float]:
    """`total_bounds` in EPSG:4326, reported as west > east when the extent crosses 180 degrees.

    GeoPandas describes a boundary straddling the antimeridian as spanning
    almost the whole globe (-179.9 .. 179.9), because a plain bounding box
    cannot say "the short way round". RFC 7946 section 5.2 writes such a box
    with west greater than east, which is the form
    `verdance.optional.chm_sources.quadkeys_for_bounds` understands.
    """
    gdf = boundary_gdf.to_crs("EPSG:4326")
    west, south, east, north = (float(v) for v in gdf.total_bounds)
    if math.isnan(west) or math.isnan(east) or (east - west) <= _CROSSING_SPAN_DEGREES:
        return west, south, east, north
    parts = [tuple(float(v) for v in b) for b in gdf.geometry.bounds.itertuples(index=False)]
    real_west, real_east = _split_sides(parts)
    if real_west is None or real_east is None:
        return west, south, east, north
    return real_west, south, real_east, north


def antimeridian_bboxes(geom: shapely_base.BaseGeometry) -> list[tuple[float, float, float, float]]:
    """Bounding boxes covering `geom`: one normally, two when it crosses 180 degrees.

    Callers that query a bbox-indexed source — Overture's S3 GeoParquet, for
    instance — would otherwise ask for everything between the two halves of a
    Pacific study area, which is nearly the whole planet.
    """
    west, south, east, north = (float(v) for v in geom.bounds)
    if math.isnan(west) or math.isnan(east) or (east - west) <= _CROSSING_SPAN_DEGREES:
        return [(west, south, east, north)]
    parts = [tuple(float(v) for v in part.bounds) for part in shapely.get_parts(geom)]
    real_west, real_east = _split_sides(parts)
    if real_west is None or real_east is None:
        return [(west, south, east, north)]
    return [(real_west, south, 180.0, north), (-180.0, south, real_east, north)]
