"""A5 pentagonal equal-area grid, generated driver-side with the pya5 library.

Cell ids are stored as the 16-char hex of the uint64 id (a5.u64_to_hex).
Coverage seeds from `a5.polygon_to_cells`, densified boundary samples, and
representative points, then flood-fills across vertex-sharing neighbours
(`a5.grid_disk_vertex`) while intersecting the geometry — avoiding gaps on
narrow strips (where `polygon_to_cells` returns empty) and splitting cells that
straddle ±180° longitude cleanly.
"""

from collections import deque
from typing import Iterable

import shapely
from shapely.geometry import MultiPolygon, Polygon, box
from shapely.geometry.base import BaseGeometry

from .base import PythonDGGS

_WORLD_EAST = box(0.0, -90.0, 180.0, 90.0)
_WORLD_WEST = box(-180.0, -90.0, 0.0, 90.0)


def _a5_cell_polygon(cell: int) -> BaseGeometry:
    """Cell boundary polygon in [-180, 180], split cleanly when it crosses ±180°."""
    import a5

    coords = [(float(x), float(y)) for x, y in a5.cell_to_boundary(cell)]
    lons = [x for x, _ in coords]
    lo, hi = min(lons), max(lons)
    if lo >= -180.0 and hi <= 180.0 and (hi - lo) <= 180.0:
        poly = Polygon(coords)
        return poly if poly.is_valid else shapely.make_valid(poly)
    # Normalise across the +180° meridian:
    # - if wrapped across ±180° (hi - lo > 180), shift negative vertices by +360°
    # - if continuous past -180° (lo < -180), shift the whole ring by +360°
    # - if continuous past +180° (hi > 180), it already straddles +180°
    if (hi - lo) > 180.0:
        shifted_coords = [(x + 360.0 if x < 0.0 else x, y) for x, y in coords]
    elif lo < -180.0:
        shifted_coords = [(x + 360.0, y) for x, y in coords]
    else:
        shifted_coords = coords
    shifted = Polygon(shifted_coords)
    if not shifted.is_valid:
        shifted = shapely.make_valid(shifted)
    east = shifted.intersection(_WORLD_EAST)
    west_shifted = shifted.intersection(box(180.0, -90.0, 360.0, 90.0))
    west = shapely.transform(west_shifted, lambda xy: xy - [360.0, 0.0]) if not west_shifted.is_empty else west_shifted
    parts = [g for g in (east, west) if not g.is_empty]
    if len(parts) == 1:
        return parts[0]
    if len(parts) > 1:
        return shapely.union_all(parts)
    return MultiPolygon()


class A5System(PythonDGGS):
    name = "a5"
    min_resolution = 0
    max_resolution = 30

    def cells_covering(
        self, geom_wgs84: BaseGeometry, resolution: int
    ) -> Iterable[tuple[str, Polygon]]:
        import a5

        if geom_wgs84 is None or geom_wgs84.is_empty:
            return

        def _polygons(geom):
            if geom.is_empty:
                return
            if geom.geom_type == "Polygon":
                yield geom
            elif geom.geom_type in ("MultiPolygon", "GeometryCollection"):
                for sub in geom.geoms:
                    yield from _polygons(sub)

        # Angular step ~half an A5 cell edge so narrow strips seed every cell along their length
        edge_deg = max(float(a5.cell_edge_length_avg(resolution)) / 111_320.0, 1e-5)
        step_deg = max(edge_deg / 2.0, 1e-4)

        seeds: set[int] = set()
        for part in _polygons(geom_wgs84):
            rings = (
                [[(x, y) for x, y, *_ in part.exterior.coords]]
                + [[(x, y) for x, y, *_ in r.coords] for r in part.interiors]
            )
            seeds.update(a5.uncompact(a5.polygon_to_cells(rings, resolution)))
            pt = part.representative_point()
            seeds.add(a5.lonlat_to_cell((pt.x, pt.y), resolution))
            for ring in (part.exterior, *part.interiors):
                n_seg = min(max(int(ring.length / step_deg) + 1, 1), 2000)
                for k in range(n_seg):
                    p = ring.interpolate(k / n_seg, normalized=True)
                    seeds.add(a5.lonlat_to_cell((p.x, p.y), resolution))
                for x, y, *_ in ring.coords:
                    seeds.add(a5.lonlat_to_cell((x, y), resolution))
        if not seeds:
            pt = geom_wgs84.representative_point()
            seeds.add(a5.lonlat_to_cell((pt.x, pt.y), resolution))

        shapely.prepare(geom_wgs84)
        visited: set[int] = set(seeds)
        queue: deque[int] = deque(seeds)
        while queue:
            cell = queue.popleft()
            poly = _a5_cell_polygon(cell)
            if not poly.is_empty and geom_wgs84.intersects(poly):
                yield a5.u64_to_hex(cell), poly
                for nbr in a5.uncompact(a5.grid_disk_vertex(cell, 1)):
                    if nbr not in visited:
                        visited.add(nbr)
                        queue.append(nbr)
