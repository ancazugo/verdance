"""
Building footprints from Google Open Buildings v3 (data.buildings: open_buildings).

Queries the polygons FeatureCollection through Google Earth Engine, so it needs
`gee_project` (or the GEE_PROJECT_NAME env var) and a prior `earthengine
authenticate`. The dataset covers Africa, South and Southeast Asia, and Latin
America & the Caribbean only — NOT Europe or North America — and ships no
building heights: Visibility needs heights.sources beyond `native` (e.g.
open_buildings_temporal, gba, ghs_built_h).
"""

import geopandas as gpd
import pandas as pd
from loguru import logger
from shapely.geometry import MultiPolygon, Polygon, box, mapping

from .utils.gee import ensure_gee

OPEN_BUILDINGS_ASSET = "GOOGLE/Research/open-buildings/v3/polygons"
_MAX_CHUNK_DEPTH = 8


def _is_payload_limit(exc: Exception) -> bool:
    """True when GEE rejects computeFeatures because the requested chunk is too large."""
    msg = str(exc).lower()
    return any(tok in msg for tok in (
        "payload", "too large", "memory limit", "too many", "exceeds",
        "413", "collection query aborted", "user memory", "request size",
    ))


def _fetch_chunk(
    polygon_4326: Polygon | MultiPolygon,
    confidence_threshold: float,
    with_retry,
    depth: int = 0,
) -> list[gpd.GeoDataFrame]:
    """Fetch Open Buildings for `polygon_4326`, quartering recursively on GEE payload caps."""
    import ee

    region = ee.Geometry(mapping(polygon_4326))
    fc = (
        ee.FeatureCollection(OPEN_BUILDINGS_ASSET)
        .filterBounds(region)
        .filter(ee.Filter.gte("confidence", confidence_threshold))
        .select(["full_plus_code", "confidence"])
    )
    try:
        chunk = with_retry(
            lambda: ee.data.computeFeatures({"expression": fc, "fileFormat": "GEOPANDAS_GEODATAFRAME"}),
            what="open_buildings computeFeatures",
        )
        return [chunk] if chunk is not None and not chunk.empty else []
    except Exception as exc:
        if depth >= _MAX_CHUNK_DEPTH or not _is_payload_limit(exc):
            raise
        minx, miny, maxx, maxy = polygon_4326.bounds
        mx, my = (minx + maxx) / 2.0, (miny + maxy) / 2.0
        logger.info(
            f"Open Buildings chunk hit an Earth Engine limit ({exc}); quartering bbox at depth {depth + 1}"
        )
        quads = [
            box(minx, miny, mx, my),
            box(mx, miny, maxx, my),
            box(minx, my, mx, maxy),
            box(mx, my, maxx, maxy),
        ]
        frames: list[gpd.GeoDataFrame] = []
        for q in quads:
            sub = polygon_4326.intersection(q)
            if sub.is_empty:
                continue
            frames.extend(_fetch_chunk(sub, confidence_threshold, with_retry, depth + 1))
        return frames


def fetch_open_buildings(
    polygon_4326: Polygon | MultiPolygon,
    confidence_threshold: float,
    crs: str,
    gee_project: str | None,
) -> gpd.GeoDataFrame:
    """Fetch Open Buildings v3 footprints with canonical column `building_id` (no heights)."""
    logger.warning(
        "Google Open Buildings provides no building heights — add height sources to heights.sources "
        "(e.g. open_buildings_temporal, gba) before running Visibility"
    )
    logger.warning(
        "Google Open Buildings v3 covers Africa, South and Southeast Asia, and Latin America & "
        "the Caribbean only — Europe and North America are NOT covered"
    )

    from .heights.gee import _with_retry

    ensure_gee(gee_project)
    logger.info(f"Fetching Open Buildings polygons (confidence >= {confidence_threshold})")
    frames = _fetch_chunk(polygon_4326, confidence_threshold, _with_retry)
    if frames:
        norm = [f.set_crs("EPSG:4326") if f.crs is None else f for f in frames]
        gdf = norm[0] if len(norm) == 1 else gpd.GeoDataFrame(pd.concat(norm, ignore_index=True), crs="EPSG:4326")
    else:
        gdf = gpd.GeoDataFrame(geometry=[], crs="EPSG:4326")
    # filterBounds matches by intersection with the region bounds server-side; trim to the polygon
    if not gdf.empty:
        gdf = gdf[gdf.geometry.intersects(polygon_4326)].copy()
    if gdf.empty:
        raise ValueError(
            "Google Open Buildings returned no footprints for the study area — the boundary is likely "
            "outside dataset coverage (Africa, South/Southeast Asia, Latin America & Caribbean only; "
            f"NOT Europe or North America), or open_buildings.confidence_threshold ({confidence_threshold}) "
            "is too high"
        )
    if "full_plus_code" in gdf.columns:
        gdf = gdf.drop_duplicates(subset=["full_plus_code"])
        gdf["building_id"] = gdf["full_plus_code"]
    else:
        gdf = gdf.drop_duplicates(subset=["geometry"])
        gdf["building_id"] = [f"ob_{i}" for i in range(len(gdf))]
    gdf = gdf[[c for c in ("building_id", "confidence", "geometry") if c in gdf.columns]]
    logger.info(f"Fetched {len(gdf)} Open Buildings footprints")
    return gdf.to_crs(crs).reset_index(drop=True)
