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


def _split_sides(
    part_bounds: list[tuple[float, float, float, float]],
    part_geoms: list[shapely_base.BaseGeometry] | None = None,
) -> tuple[float | None, float | None]:
    """The real west and east edges of an extent whose parts straddle 180 degrees.

    Returns `(None, None)` when the parts do not fall cleanly on the ±180° sides
    (for instance a geometry genuinely crossing 0° longitude). For a single part
    whose own vertices straddle ±180° (`east - west > 180°`), its positive and
    negative vertex longitudes are included instead of dropping the part.
    """
    eastern: list[float] = []
    western: list[float] = []
    geoms = part_geoms if part_geoms is not None else [None] * len(part_bounds)
    for b, geom in zip(part_bounds, geoms):
        if math.isnan(b[0]) or math.isnan(b[2]):
            continue
        if b[0] >= 0.0:
            eastern.append(b[0])
        elif b[2] < 0.0:
            western.append(b[2])
        elif (b[2] - b[0]) > _CROSSING_SPAN_DEGREES and geom is not None:
            xs = shapely.get_coordinates(geom)[:, 0]
            pos = xs[xs >= 0.0]
            neg = xs[xs < 0.0]
            if len(pos) and len(neg):
                e_min, w_max = float(pos.min()), float(neg.max())
                if (360.0 + w_max) - e_min <= _CROSSING_SPAN_DEGREES:
                    eastern.append(e_min)
                    western.append(w_max)
                    continue
            return None, None
        else:
            # Part genuinely crosses the prime meridian (0°): not an antimeridian split
            return None, None
    if not eastern or not western:
        return None, None
    return min(eastern), max(western)


def _explode_non_empty(geoms) -> list[shapely_base.BaseGeometry]:
    parts: list[shapely_base.BaseGeometry] = []
    for g in geoms:
        if g is None or g.is_empty:
            continue
        for p in shapely.get_parts(g):
            if p is not None and not p.is_empty:
                parts.append(p)
    return parts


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
    geoms = _explode_non_empty(gdf.geometry.values)
    parts = [tuple(float(v) for v in p.bounds) for p in geoms]
    real_west, real_east = _split_sides(parts, geoms)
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
    geoms = _explode_non_empty([geom])
    parts = [tuple(float(v) for v in p.bounds) for p in geoms]
    real_west, real_east = _split_sides(parts, geoms)
    if real_west is None or real_east is None:
        return [(west, south, east, north)]
    return [(real_west, south, 180.0, north), (-180.0, south, real_east, north)]
