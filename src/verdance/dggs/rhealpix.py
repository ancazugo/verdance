"""rHEALPix equal-area grid, generated driver-side with the rhealpixdggs library.

Uses the predefined WGS84 ellipsoid instance with N_side=3. Cell ids are the
standard string form (e.g. "N24785"). Coverage is computed by seeding cells on
the ellipsoid and flood-filling across ellipsoidal cell neighbours rather than
via planar bounding boxes: the rHEALPix projection plane is a discontinuous
T-shaped cross, so planar bounding boxes near or across ±41.81° latitude fall
into the void outside faces P/Q/R and return no cells.
"""

from collections import deque
from typing import Iterable

import shapely
from shapely.geometry import Polygon
from shapely.geometry.base import BaseGeometry

from .base import PythonDGGS


class RHEALPixSystem(PythonDGGS):
    name = "rhealpix"
    min_resolution = 0
    max_resolution = 15

    def cells_covering(
        self, geom_wgs84: BaseGeometry, resolution: int
    ) -> Iterable[tuple[str, Polygon]]:
        from rhealpixdggs.dggs import WGS84_003

        if geom_wgs84 is None or geom_wgs84.is_empty:
            return

        def _parts(g):
            if g.is_empty:
                return
            if g.geom_type == "Polygon":
                yield g
            elif hasattr(g, "geoms"):
                for sub in g.geoms:
                    yield from _parts(sub)

        centre = geom_wgs84.representative_point()
        seed_cell = WGS84_003.cell_from_point(resolution, (centre.x, centre.y), plane=False)
        sminx, sminy, smaxx, smaxy = Polygon(seed_cell.vertices(plane=False, trim_dart=True)).bounds
        step_deg = max(min(smaxx - sminx, smaxy - sminy) / 2.0, 1e-4)

        seeds = []
        for part in _parts(geom_wgs84):
            pt = part.representative_point()
            seeds.append(WGS84_003.cell_from_point(resolution, (pt.x, pt.y), plane=False))
            for ring in (part.exterior, *part.interiors):
                n_seg = min(max(int(ring.length / step_deg) + 1, 1), 2000)
                for k in range(n_seg):
                    p = ring.interpolate(k / n_seg, normalized=True)
                    seeds.append(WGS84_003.cell_from_point(resolution, (p.x, p.y), plane=False))
                for x, y, *_ in ring.coords:
                    seeds.append(WGS84_003.cell_from_point(resolution, (x, y), plane=False))

        visited: dict[str, object] = {}
        queue = deque()
        for cell in seeds:
            cid = str(cell)
            if cid not in visited:
                visited[cid] = cell
                queue.append(cell)

        shapely.prepare(geom_wgs84)
        while queue:
            cell = queue.popleft()
            poly = Polygon(cell.vertices(plane=False, trim_dart=True))
            if not poly.is_valid:
                poly = shapely.make_valid(poly)
            if geom_wgs84.intersects(poly):
                yield str(cell), poly
                for nbr in cell.neighbors(plane=False).values():
                    nid = str(nbr)
                    if nid not in visited:
                        visited[nid] = nbr
                        queue.append(nbr)
