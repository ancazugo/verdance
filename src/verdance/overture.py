"""
Building footprints and parks from Overture Maps (data.buildings / data.parks_sites: overture).

Reads Overture's GeoParquet directly from its public S3 release via the
`overturemaps` package. Coverage is global, though the native building `height`
attribute is sparse outside major cities — add height sources to
`heights.sources` (e.g. `gba`, `ghs_built_h`) or rely on
`heights.default_height` before running Visibility. Parks come from the base
theme's land_use features (see overture.park_land_use).
"""

import pandas as pd
import geopandas as gpd
from loguru import logger
from shapely.geometry import Polygon, MultiPolygon

from .utils.geo import antimeridian_bboxes


def _read_overture(overture_type: str, polygon_4326: Polygon | MultiPolygon) -> gpd.GeoDataFrame:
    """Features of one Overture type intersecting the polygon (EPSG:4326)."""
    from overturemaps import core

    frames = []
    # A study area crossing the antimeridian needs one read either side of the
    # line; its plain bounds would ask S3 for everything in between.
    # Under overturemaps>=2.1.2, STAC returns None when a bbox overlaps no
    # tiles (for example the ocean half of an antimeridian split), so skip
    # empty halves and deduplicate features that straddle split bboxes by `id`.
    bboxes = antimeridian_bboxes(polygon_4326)
    for bbox in bboxes:
        reader = core.record_batch_reader(overture_type, bbox)
        if reader is None:
            logger.debug(f"Overture Maps {overture_type}: no STAC tiles intersect bbox {bbox}")
            continue
        part = _arrow_to_gdf(reader.read_all())
        if not part.empty:
            frames.append(part)
    if not frames:
        return gpd.GeoDataFrame(geometry=[], crs="EPSG:4326")
    gdf = frames[0] if len(frames) == 1 else gpd.GeoDataFrame(pd.concat(frames, ignore_index=True), crs="EPSG:4326")
    if len(frames) > 1 and "id" in gdf.columns:
        gdf = gdf.drop_duplicates(subset=["id"])
    if gdf.crs is None:
        gdf = gdf.set_crs("EPSG:4326")
    # the S3 read is bbox-based, so trim to the actual study-area polygon
    return gdf[gdf.geometry.intersects(polygon_4326)]


def _arrow_to_gdf(table) -> gpd.GeoDataFrame:
    """One Overture Arrow table as a GeoDataFrame, with or without geoarrow metadata."""
    try:
        return gpd.GeoDataFrame.from_arrow(table)
    except ValueError:
        # older releases without geoarrow metadata: geometry column is plain WKB
        import shapely

        df = table.to_pandas()
        return gpd.GeoDataFrame(df, geometry=shapely.from_wkb(df["geometry"]), crs="EPSG:4326")


def fetch_overture_buildings(polygon_4326: Polygon | MultiPolygon, crs: str) -> gpd.GeoDataFrame:
    """Fetch Overture building footprints with canonical columns `building_id`/`building_height`."""
    logger.info("Fetching Overture Maps buildings (GeoParquet from S3 — this can take a few minutes)")
    gdf = _read_overture("building", polygon_4326)
    gdf = gdf[gdf.geometry.geom_type.isin(["Polygon", "MultiPolygon"])].copy()
    if gdf.empty:
        raise ValueError("Overture returned no building footprints for the study area — check the boundary")

    gdf = gdf.rename(columns={"id": "building_id", "height": "building_height"})
    if "building_height" in gdf.columns:
        gdf["building_height"] = pd.to_numeric(gdf["building_height"], errors="coerce")
        n_total = len(gdf)
        n_missing = int((gdf["building_height"].isna() | (gdf["building_height"] <= 0)).sum())
        if n_missing:
            logger.warning(
                f"Overture buildings: {n_missing}/{n_total} ({n_missing / n_total:.1%}) footprints have no height — "
                "add height sources to heights.sources (e.g. gba, ghs_built_h) before running Visibility "
                "(Overture height coverage is sparse outside major cities)"
            )
    if "num_floors" in gdf.columns:
        # floor counts back up missing heights in the Heights process (native source)
        gdf["num_floors"] = pd.to_numeric(gdf["num_floors"], errors="coerce")
    keep = ("building_id", "building_height", "num_floors", "subtype", "class", "geometry")
    gdf = gdf[[c for c in keep if c in gdf.columns]]
    logger.info(f"Fetched {len(gdf)} Overture buildings")
    return gdf.to_crs(crs).reset_index(drop=True)


def select_parks(land_use: gpd.GeoDataFrame, park_land_use: list[str]) -> gpd.GeoDataFrame:
    """land_use polygons whose subtype or class is in park_land_use, as park_id/name/subtype/class."""
    wanted = set(park_land_use)
    subtype = land_use["subtype"] if "subtype" in land_use.columns else pd.Series(None, index=land_use.index)
    cls = land_use["class"] if "class" in land_use.columns else pd.Series(None, index=land_use.index)
    keep = subtype.isin(wanted) | cls.isin(wanted)
    parks = land_use[keep & land_use.geometry.geom_type.isin(["Polygon", "MultiPolygon"])].copy()
    for col in ("subtype", "class"):
        if col not in parks.columns:
            parks[col] = None
    names = parks["names"] if "names" in parks.columns else None
    parks["name"] = names.map(lambda n: n.get("primary") if isinstance(n, dict) else None) if names is not None else None
    parks = parks.rename(columns={"id": "park_id"})
    return parks[["park_id", "name", "subtype", "class", "geometry"]].reset_index(drop=True)


def fetch_overture_parks(polygon_4326: Polygon | MultiPolygon, park_land_use: list[str], crs: str) -> gpd.GeoDataFrame:
    """Fetch Overture land_use polygons matching park_land_use as parks (canonical column `park_id`)."""
    logger.info(f"Fetching Overture Maps parks (land_use in {park_land_use})")
    parks = select_parks(_read_overture("land_use", polygon_4326), park_land_use)
    if parks.empty:
        raise ValueError(f"Overture returned no land_use polygons matching {park_land_use} for the study area")
    logger.info(f"Fetched {len(parks)} Overture parks")
    return parks.to_crs(crs)
