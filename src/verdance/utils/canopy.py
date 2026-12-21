"""What a canopy measurement is made of, shared by T30 and T30_buildings.

Both modules answer the same question at different scales — what share of an
area is under tree canopy — and both can answer it from a raster of canopy
pixels or from a vector inventory of trees. This module holds the part of that
answer which is about geometry rather than about either scale: turning an
inventory row into a crown that can be clipped and unioned, and saying which
crowns were assumed rather than mapped.
"""

from __future__ import annotations

import geopandas as gpd
import numpy as np
import pandas as pd
from loguru import logger

#: How a point tree is given a crown, in the words used in the docs and metadata.
POINT_CROWN_MODEL = "circle of the recorded tree_area centred on the point"

#: Quadrant segments in a modelled crown: 4 x 16 = a 64-sided polygon.
_CROWN_QUAD_SEGS = 16


def _disc_radius(area: np.ndarray) -> np.ndarray:
    """Radius whose `_CROWN_QUAD_SEGS` polygon has exactly the given area.

    A buffered point is a polygon inscribed in the circle, so its area falls
    short of the circle's by ~0.06 % at 64 sides. Solving for the polygon
    rather than the circle keeps a 60 m² record contributing 60 m², which
    matters when the arithmetic is being checked against a hand calculation.
    """
    n = 4 * _CROWN_QUAD_SEGS
    return np.sqrt(2 * area / (n * np.sin(2 * np.pi / n)))

#: Which pixels a zonal statistic counts, per module — see `docs/modules.md`.
PIXEL_EDGE_CONVENTION = {
    "T30": "pixel centre inside the unit",
    "T30_buildings": "pixel touching the buffer",
}


def crown_geometries(trees_gdf: gpd.GeoDataFrame, area_col: str = "tree_area") -> gpd.GeoDataFrame:
    """Every tree as a crown polygon, a point becoming a disc of its recorded area.

    A point inventory records a trunk position and a crown area, not a crown,
    and adding those areas up is not a measurement of cover: two 60 m² records
    in a 100 m² unit sum to 120 %, two records of the same overlapping canopy
    count twice, and a crown beside a boundary is credited whole to the unit
    holding its trunk. Modelling each point as a circle of radius
    `sqrt(area / pi)` about the trunk puts the estimate on the same footing as
    a mapped crown: the same clip-and-union arithmetic then applies to both,
    and the result cannot exceed the area it is measured over.

    The circle is an assumption, so it is marked. The returned frame carries a
    `crown_modelled` flag per row, and callers publish the modelled share of
    the canopy beside the canopy itself — a measurement resting mostly on
    discs is a different thing from one resting on surveyed crowns, and the
    numbers alone do not say which it is.

    Rows with no usable geometry are dropped. A point whose recorded area is
    missing or not positive gets no crown, since there is nothing to model it
    from; a run says how many it dropped.
    """
    trees_gdf = trees_gdf[trees_gdf.geometry.notna() & ~trees_gdf.geometry.is_empty]
    if trees_gdf.empty:
        return gpd.GeoDataFrame(
            {"crown_modelled": pd.Series([], dtype=bool)},
            geometry=gpd.GeoSeries([], crs=trees_gdf.crs),
            crs=trees_gdf.crs,
        )

    is_poly = trees_gdf.geometry.geom_type.isin(["Polygon", "MultiPolygon"])
    crowns = trees_gdf.loc[is_poly, ["geometry"]].copy()
    crowns["crown_modelled"] = False

    points = trees_gdf.loc[~is_poly]
    if not points.empty:
        if area_col not in points.columns:
            raise ValueError(
                f"Non-polygon trees need a {area_col} column (columns.tree_area_col) to compute canopy cover"
            )
        area = pd.to_numeric(points[area_col], errors="coerce")
        usable = area > 0
        if (~usable).any():
            logger.warning(
                f"{(~usable).sum()} of {len(points)} point trees have no positive {area_col} "
                "and contribute no canopy — they cannot be given a crown"
            )
        discs = points.loc[usable, ["geometry"]].copy()
        discs["geometry"] = discs.geometry.buffer(
            _disc_radius(area[usable].to_numpy()), resolution=_CROWN_QUAD_SEGS
        )
        discs["crown_modelled"] = True
        logger.debug(f"Modelled {len(discs)} point trees as crowns: {POINT_CROWN_MODEL}")
        crowns = gpd.GeoDataFrame(
            pd.concat([crowns, discs], ignore_index=True), geometry="geometry", crs=trees_gdf.crs
        )

    return gpd.GeoDataFrame(crowns, geometry="geometry", crs=trees_gdf.crs)
