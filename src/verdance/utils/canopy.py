"""What a canopy measurement is made of, shared by T30 and T30_buildings.

Both modules answer the same question at different scales — what share of an
area is under tree canopy — and both can answer it from a raster of canopy
pixels or from a vector inventory of trees. This module holds the part of that
answer which is about geometry rather than about either scale: turning an
inventory row into a crown that can be clipped and unioned, and saying which
crowns were assumed rather than mapped.
"""

from __future__ import annotations

from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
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
    if not crowns.empty:
        invalid = ~shapely.is_valid(crowns.geometry.values)
        if invalid.any():
            repaired = shapely.make_valid(crowns.geometry.values)
            cleaned = []
            for g in repaired:
                if g.geom_type in ("Polygon", "MultiPolygon"):
                    cleaned.append(g)
                else:
                    polys = [p for p in shapely.get_parts(g) if p.geom_type in ("Polygon", "MultiPolygon")]
                    cleaned.append(shapely.unary_union(polys) if polys else shapely.Polygon())
            crowns["geometry"] = gpd.GeoSeries(cleaned, index=crowns.index, crs=trees_gdf.crs)
            crowns = crowns[~crowns.geometry.is_empty].copy()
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
        not_point = discs.geometry.geom_type != "Point"
        if not_point.any():
            discs.loc[not_point, "geometry"] = shapely.point_on_surface(discs.loc[not_point, "geometry"].values)
        discs["geometry"] = discs.geometry.buffer(
            _disc_radius(area[usable].to_numpy()), resolution=_CROWN_QUAD_SEGS
        )
        discs["crown_modelled"] = True
        logger.debug(f"Modelled {len(discs)} point trees as crowns: {POINT_CROWN_MODEL}")
        crowns = gpd.GeoDataFrame(
            pd.concat([crowns, discs], ignore_index=True), geometry="geometry", crs=trees_gdf.crs
        )

    return gpd.GeoDataFrame(crowns, geometry="geometry", crs=trees_gdf.crs)


#: Columns every canopy measurement carries, whatever it was measured from.
AREA_COLUMNS = (
    "canopy_area_m2", "canopy_modelled_m2", "canopy_unknown_m2", "observed_area_m2", "eligible_area_m2",
)

#: The bounds on the whole-area share, where part of the area was never observed.
BOUND_COLUMNS = ("canopy_cover_min", "canopy_cover_max")


def split_by_height(
    trees_gdf: gpd.GeoDataFrame, low: float | None, high: float | None, column: str = "tree_height",
) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    """`(in_band, unknown)`: the trees inside the height band, and those of no recorded height.

    A tree outside the band is known not to count and is in neither. One with no
    height is in question: counting it readmits the shrubs the band exists to
    exclude, and dropping it silently understates canopy wherever heights are
    sparse. An inventory with no height column at all is taken as it stands.
    """
    if column not in trees_gdf.columns:
        return trees_gdf, trees_gdf.iloc[:0]
    height = pd.to_numeric(trees_gdf[column], errors="coerce")
    in_band = height.notna()
    if low is not None:
        in_band &= height >= low
    if high is not None:
        in_band &= height <= high
    return trees_gdf[in_band], trees_gdf[height.isna()]


def with_coverage_bounds(
    df: pd.DataFrame,
    canopy: str = "canopy_area_m2",
    observed: str = "observed_area_m2",
    eligible: str = "eligible_area_m2",
    unknown: str = "canopy_unknown_m2",
) -> pd.DataFrame:
    """Add the whole-area bounds the observed extent allows.

    Cover is reported over the area that was actually observed, which is the
    only honest reading of it — but it is not the number the 30 % criterion
    asks about. A unit 20 % observed with canopy over half of that observes
    50 % cover, while its whole-unit share is anywhere between 10 % (the
    unobserved 80 % holds nothing) and 90 % (it is all canopy). Published as
    "50 %" the unit passes the criterion; the run never established that.

    `canopy_cover_min` and `canopy_cover_max` are those two ends. Where the
    whole area was observed they are both the observed cover, so a fully
    surveyed study reads exactly as it did before — including a treeless unit,
    which still reports 0 % with both bounds at 0 rather than becoming unknown.

    `unknown` is canopy that was observed but may not qualify: crowns with no
    recorded height, left out of the cover because nothing says they clear the
    height band. It widens the upper end only. An output without the column
    predates it and is bounded as before.
    """
    df = df.copy()
    canopy_area = pd.to_numeric(df[canopy], errors="coerce")
    observed_area = pd.to_numeric(df[observed], errors="coerce")
    eligible_area = pd.to_numeric(df[eligible], errors="coerce")

    # A touched-pixel count can exceed the area it was counted over, and so can
    # a reprojected one; neither means negative unobserved ground. When observed
    # area exceeds eligible area, canopy_area was measured over observed_area —
    # dividing by eligible_area would inflate cover past 30 % (false pass) and
    # push canopy_cover_min above 100 % (min > max). Using observed_area +
    # unobserved (= max(eligible_area, observed_area)) equals eligible_area
    # whenever coverage is partial and equals observed_area when fully/over
    # observed, guaranteeing 0 <= canopy_cover_min <= canopy_cover_max <= 100.
    unobserved = (eligible_area - observed_area).clip(lower=0)
    total_area = observed_area + unobserved
    denominator = total_area.where(total_area > 0)
    in_question = unobserved
    if unknown in df.columns:
        in_question = unobserved + pd.to_numeric(df[unknown], errors="coerce").fillna(0)

    df["canopy_cover_min"] = (100 * canopy_area / denominator).clip(lower=0, upper=100).round(3)
    df["canopy_cover_max"] = (100 * (canopy_area + in_question) / denominator).clip(lower=0, upper=100).round(3)
    return df


def load_survey_extent(cfg) -> gpd.GeoDataFrame | None:
    """The polygon bounding what a tree inventory covers, or None if none is declared.

    Declaring nothing means the inventory is taken to cover every unit in full,
    which is what the vector path always assumed. It is the right default only
    because the alternative — guessing the extent from the trees' own convex
    hull — would call a gap in the survey a gap in the canopy, or the reverse,
    with nothing to say which.
    """
    path = getattr(cfg.data, "tree_survey_extent", None)
    if not path:
        return None
    extent = gpd.read_file(path) if Path(path).suffix.lower() not in (".parquet", ".geoparquet") \
        else gpd.read_parquet(path)
    extent = extent.to_crs(cfg.crs) if extent.crs is not None else extent.set_crs(cfg.crs)
    logger.info(f"Tree survey extent: {len(extent)} polygons from {path}")
    return extent


def observed_area(units: gpd.GeoDataFrame, survey_extent: gpd.GeoDataFrame | None) -> pd.Series:
    """Per unit, how much of it the inventory covers, in m²."""
    if survey_extent is None or survey_extent.empty:
        return units.geometry.area
    covered = shapely.union_all(survey_extent.geometry.values)
    return units.geometry.intersection(covered).area
