"""Checks `verdance validate` runs over a config's input files.

Kept out of the CLI so each check can be tested without a terminal, and out of
the config loader because every one of them opens a file: the loader's job is to
say whether the config is well formed, and this module's is to say whether the
data it points at will measure what the study thinks it is measuring.

Each check returns `(level, message)` pairs, `level` being "error" (the run
cannot be trusted) or "warning" (worth knowing, not fatal).
"""

from pathlib import Path

import geopandas as gpd
from shapely.geometry import box

from .config.requirements import PROCESS_INPUTS, missing_inputs
from .config.schema import VerdanceConfig, is_osm

Finding = tuple[str, str]

# Geometry types a tree inventory can be measured from: crowns, or trunks with a
# recorded crown area. A line layer is a hedge register or a path network.
TREE_GEOMETRIES = {"Polygon", "MultiPolygon", "Point", "MultiPoint"}

# Above this, the configured CRS distorts local distance or area enough that the
# rule's thresholds mean something other than what they say. A correct UTM zone
# or national grid sits near 0.01 %; Web Mercator over Bogotá reaches 1 %.
PROJECTION_TOLERANCE_PCT = 0.5


def runnable_processes(cfg: VerdanceConfig) -> dict[str, list[str]]:
    """Per process, the inputs this config is missing for it (empty list = ready)."""
    return {process: missing_inputs(cfg, process) for process in sorted(PROCESS_INPUTS)}


def check_tree_inventory(cfg: VerdanceConfig) -> list[Finding]:
    """Read the tree file's metadata and say what would be measured from it.

    Everything here is something a run would otherwise discover by measuring the
    wrong thing: the wrong layer of a survey GeoPackage, coordinates whose CRS
    nobody declared, heights in feet, a layer whose extent is nowhere near the
    city, or geometry that is not a crown at all.
    """
    from .utils.data_processing import tree_file_layers

    out: list[Finding] = []
    path_str = cfg.data.trees_dir
    if not path_str:
        return out
    path = Path(path_str)
    if not path.exists():
        return [("warning", f"data.trees_dir: path not found: {path}")]

    files = [path] if path.is_file() else sorted(
        [p for pattern in ("*.gpkg", "*.parquet", "*.geoparquet") for p in path.glob(pattern)]
    )[:1]
    if not files:
        return [("warning", f"data.trees_dir: no .gpkg/.parquet tree files in {path}")]

    file = files[0]
    layers = tree_file_layers(file) if file.suffix.lower() not in (".parquet", ".geoparquet") else []
    if len(layers) > 1 and cfg.columns.tree_layer not in layers:
        level = "error" if cfg.data.trees_layer_required else "warning"
        out.append((
            level,
            f"columns.tree_layer: {file.name} holds {sorted(layers)} and none is "
            f"{cfg.columns.tree_layer!r} — the first layer would be read instead of the crowns",
        ))

    try:
        # Named explicitly even when falling back, so reading the file to check it
        # does not itself warn about the ambiguity it is checking for.
        read = {"layer": cfg.columns.tree_layer if cfg.columns.tree_layer in layers else layers[0]} if layers else {}
        head = (
            gpd.read_parquet(file) if file.suffix.lower() in (".parquet", ".geoparquet")
            else gpd.read_file(file, rows=50, **read)
        )
    except Exception as e:
        return out + [("warning", f"Could not read data.trees_dir file {file.name}: {e}")]

    if head.crs is None and not cfg.data.trees_crs:
        out.append((
            "error",
            f"{file.name} has no CRS and data.trees_crs is unset — unreferenced coordinates are not "
            f"in {cfg.crs} by default, they are in an unknown system",
        ))
    kinds = set(head.geom_type.dropna().unique())
    if kinds - TREE_GEOMETRIES:
        out.append((
            "error",
            f"{file.name} holds {sorted(kinds - TREE_GEOMETRIES)} geometry — a tree inventory is "
            "crown polygons or trunk points with a recorded crown area",
        ))
    for key, column in (("tree_height_col", cfg.columns.tree_height_col),
                        ("tree_area_col", cfg.columns.tree_area_col)):
        if column not in head.columns:
            out.append(("warning", f"columns.{key}: '{column}' is not in {file.name} (has: {sorted(head.columns)[:12]})"))
    if cfg.data.tree_units != "m":
        out.append((
            "warning",
            f"data.tree_units is '{cfg.data.tree_units}': heights are multiplied to metres and areas to "
            "square metres on read — check the file is not already metric",
        ))

    out += _check_tree_extent(cfg, head, file)
    return out


def _check_tree_extent(cfg: VerdanceConfig, trees: gpd.GeoDataFrame, file: Path) -> list[Finding]:
    """Whether the tree file's extent reaches the study area at all.

    A layer that misses the city is the visible symptom of several invisible
    faults — the wrong CRS declared, the wrong tile downloaded, coordinates in
    feet — and the run it produces is not empty-looking: T3 counts zero trees
    everywhere and publishes a city with no canopy.
    """
    if trees.empty or not cfg.data.census_boundaries or not Path(cfg.data.census_boundaries).exists():
        return []
    if trees.crs is None:
        if not cfg.data.trees_crs:
            return []
        trees = trees.set_crs(cfg.data.trees_crs)
    try:
        census = gpd.read_file(cfg.data.census_boundaries, rows=200).to_crs(cfg.crs)
        tree_box = box(*trees.to_crs(cfg.crs).total_bounds)
    except Exception as e:  # a boundary file this cannot open is the census check's business
        return [("warning", f"Could not compare tree and boundary extents: {e}")]
    if not tree_box.intersects(box(*census.total_bounds)):
        return [(
            "error",
            f"{file.name}'s extent does not overlap the census boundaries at all — check "
            "data.trees_crs and that the file covers this study area",
        )]
    return []


def check_park_access_references(cfg: VerdanceConfig) -> list[Finding]:
    """Check access points reference parks that exist.

    `park_access_ref_col` joins entrances to parks. When the values match no
    park id, every entrance is filtered out and T300 falls back to interior
    points for the whole study — a run that completes and reports distances to
    places nobody can necessarily enter.
    """
    col = cfg.columns
    if not (cfg.data.parks_access and cfg.data.parks_sites and col.park_access_ref_col):
        return []
    if is_osm(cfg.data.parks_access) or is_osm(cfg.data.parks_sites):
        return []
    access_path, sites_path = Path(cfg.data.parks_access), Path(cfg.data.parks_sites)
    if not (access_path.exists() and sites_path.exists()):
        return []
    try:
        access = gpd.read_file(access_path, rows=500)
        sites = gpd.read_file(sites_path, rows=2000)
    except Exception as e:
        return [("warning", f"Could not read the park layers to check entrance references: {e}")]
    if col.park_access_ref_col not in access.columns:
        return [("error", f"columns.park_access_ref_col: '{col.park_access_ref_col}' is not in {access_path.name}")]
    if col.park_id not in sites.columns:
        return [("error", f"columns.park_id: '{col.park_id}' is not in {sites_path.name}")]
    refs = set(access[col.park_access_ref_col].dropna().astype(str))
    ids = set(sites[col.park_id].dropna().astype(str))
    if refs and not (refs & ids):
        return [(
            "error",
            f"no access point in {access_path.name} references a park id in {sites_path.name} "
            f"(e.g. {sorted(refs)[:3]} against {sorted(ids)[:3]}) — every entrance would be dropped",
        )]
    unmatched = len(refs - ids)
    if unmatched:
        return [("warning", f"{unmatched} of {len(refs)} entrance references match no park id (sampled)")]
    return []


def projection_distortion(crs: str, lon: float, lat: float) -> dict[str, float]:
    """How far `crs` stretches distance and area at one point, as a percentage.

    A projected CRS is only metric near the ground it was made for. Measured
    against the ellipsoid: a 1 km step east and north from the point, and the
    1 km square they span.
    """
    from pyproj import Geod, Transformer

    geod = Geod(ellps="WGS84")
    to_xy = Transformer.from_crs("EPSG:4326", crs, always_xy=True)
    to_ll = Transformer.from_crs(crs, "EPSG:4326", always_xy=True)
    x, y = to_xy.transform(lon, lat)
    lon0, lat0 = to_ll.transform(x, y)
    out = {}
    for name, (dx, dy) in {"east": (1000.0, 0.0), "north": (0.0, 1000.0)}.items():
        lon1, lat1 = to_ll.transform(x + dx, y + dy)
        _, _, metres = geod.inv(lon0, lat0, lon1, lat1)
        out[name] = 100 * (metres - 1000.0) / 1000.0
    corners = [(x, y), (x + 1000.0, y), (x + 1000.0, y + 1000.0), (x, y + 1000.0)]
    lons, lats = zip(*[to_ll.transform(*c) for c in corners])
    area, _ = geod.polygon_area_perimeter(lons, lats)
    out["area"] = 100 * (abs(area) - 1e6) / 1e6
    return out


def check_projection(cfg: VerdanceConfig) -> list[Finding]:
    """Check `crs` measures this study area's distances and areas honestly.

    The loader already refuses a geographic or non-metric CRS, which catches the
    obvious mistake. The quiet one is a metric CRS made for somewhere else: the
    300 m then is not 300 m and the 30 % is not 30 %, and every figure still
    looks like a figure. Measured rather than inferred from the zone, so a
    national grid, an equal-area projection and a UTM zone are judged alike.
    """
    if not cfg.data.census_boundaries or not Path(cfg.data.census_boundaries).exists():
        return []
    try:
        census = gpd.read_file(cfg.data.census_boundaries, rows=200)
        centroid = census.to_crs("EPSG:4326").union_all().centroid
        distortion = projection_distortion(cfg.crs, float(centroid.x), float(centroid.y))
    except Exception as e:
        return [("warning", f"Could not check whether {cfg.crs} suits this study area: {e}")]
    worst = max(abs(distortion["east"]), abs(distortion["north"]))
    if worst > PROJECTION_TOLERANCE_PCT or abs(distortion["area"]) > 2 * PROJECTION_TOLERANCE_PCT:
        return [(
            "warning",
            f"crs {cfg.crs} distorts this study area: a kilometre measures "
            f"{distortion['east']:+.2f} % east / {distortion['north']:+.2f} % north and a square "
            f"kilometre {distortion['area']:+.2f} %, so the rule's 300 m and 30 % are measured on a "
            "stretched ruler. Use the local UTM zone or national grid.",
        )]
    return []
