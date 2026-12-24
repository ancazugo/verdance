"""
Data loading and setup pipeline. All paths and column names come from VerdanceConfig.
"""

import json
import os
import threading
from pathlib import Path

import pandas as pd
import geopandas as gpd
from loguru import logger
from pyspark.sql.session import SparkSession

from .config.schema import VerdanceConfig, building_source, is_open_buildings, is_osm, is_overture
from .dggs import get_system
from .utils.cache import cache_dir_for
from .utils.canopy import PIXEL_EDGE_CONVENTION, POINT_CROWN_MODEL
from .utils import provenance as prov
from .utils.data_processing import assign_missing_building_ids, canonical_building_id, normalise_building_ids
from .utils import run_status as prov_access


def _write_parquet_atomic(df: pd.DataFrame | gpd.GeoDataFrame, path: Path) -> None:
    """Write a DataFrame/GeoDataFrame to parquet via a unique sibling temp file and atomic rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.part")
    try:
        df.to_parquet(tmp, index=False)
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _read_vector(path: str, layer: str | None = None) -> gpd.GeoDataFrame:
    """Read a vector file regardless of format (parquet, gpkg, shp, geojson, etc.)."""
    p = Path(path)
    if p.suffix.lower() in (".parquet", ".geoparquet"):
        gdf = gpd.read_parquet(p)
    else:
        kwargs = {"layer": layer} if layer else {}
        gdf = gpd.read_file(p, **kwargs)
    if gdf.geometry.name != "geometry":
        if "geometry" in gdf.columns:
            gdf = gdf.drop(columns=["geometry"])
        gdf = gdf.rename_geometry("geometry")
    return gdf


def _rename_columns(gdf: gpd.GeoDataFrame, mapping: dict[str | None, str]) -> gpd.GeoDataFrame:
    """Rename user-supplied column names to internal canonical names.

    Renames are applied per dataset (one mapping per file) because different
    config columns may share the same source name (e.g. road_node_id and
    park_id both defaulting to 'id'). Existing columns that would collide with
    a distinct rename target are dropped first so duplicate column names are
    never produced.
    """
    renames = {k: v for k, v in mapping.items() if k and k in gdf.columns and k != v}
    if not renames:
        return gdf
    # Exclude targets that are themselves being renamed away (swapped renames)
    collisions = [v for v in renames.values() if v in gdf.columns and v not in renames]
    if collisions:
        logger.warning(f"Dropping pre-existing column(s) {collisions} that collide with rename targets {renames}")
        gdf = gdf.drop(columns=collisions)
    return gdf.rename(columns=renames)


def setup_output_dirs(cfg: VerdanceConfig) -> dict[str, Path]:
    """Create output directories and return a dict of named paths."""
    base = Path(cfg.output.base_dir)
    dirs = {
        "base": base,
        "t3": base / "T3",
        "t30": base / "T30",
        "t30_buildings": base / "T30_buildings",
        "t300": base / "T300",
        "spectral": base / "Spectral",
        "tree_count": base / "Tree_count",
        "visibility": base / "Visibility",
        # the vector (Sedona) engine's results, kept apart so Merge never mixes engines
        "visibility_vector": base / "Visibility_vector",
        "database": base / "database",
    }
    for d in dirs.values():
        d.mkdir(parents=True, exist_ok=True)
    return dirs


def _derive_road_nodes(edges_gdf: gpd.GeoDataFrame) -> tuple[gpd.GeoDataFrame, gpd.GeoDataFrame]:
    """Derive road nodes from edge endpoint geometries when no nodes dataset is provided."""
    from shapely.geometry import Point

    edges_gdf = edges_gdf[edges_gdf.geometry.notna() & ~edges_gdf.geometry.is_empty].copy()
    if not edges_gdf.empty and (edges_gdf.geometry.geom_type == "MultiLineString").any():
        edges_gdf = edges_gdf.explode(index_parts=False).reset_index(drop=True)

    coord_to_id: dict[tuple, int] = {}
    node_records: list[dict] = []
    start_ids: list[int] = []
    end_ids: list[int] = []

    for geom in edges_gdf.geometry:
        coords = list(geom.coords)
        start_pt, end_pt = coords[0], coords[-1]
        # round to nearest decimetre to merge near-duplicate endpoints
        s = (round(start_pt[0], 1), round(start_pt[1], 1))
        e = (round(end_pt[0], 1), round(end_pt[1], 1))
        for coord in (s, e):
            if coord not in coord_to_id:
                nid = len(coord_to_id)
                coord_to_id[coord] = nid
                node_records.append({"road_node_id": nid, "geometry": Point(coord)})
        start_ids.append(coord_to_id[s])
        end_ids.append(coord_to_id[e])

    edges_gdf["road_edge_start"] = start_ids
    edges_gdf["road_edge_end"] = end_ids
    if node_records:
        nodes_gdf = gpd.GeoDataFrame(node_records, crs=edges_gdf.crs)
    else:
        nodes_gdf = gpd.GeoDataFrame({"road_node_id": pd.Series(dtype="int64")}, geometry=[], crs=edges_gdf.crs)
    return edges_gdf, nodes_gdf


def _ensure_edge_lengths(edges_gdf: gpd.GeoDataFrame, source_col: str) -> gpd.GeoDataFrame:
    """Guarantee a numeric road_edge_length (metres), T300's Dijkstra weight.

    Without it networkx silently weights every edge as 1, turning distances
    into hop counts, so missing lengths are computed from the edge geometry
    (in the projected config CRS) with a warning.
    """
    edges_gdf = edges_gdf.copy()
    if "road_edge_length" in edges_gdf.columns:
        edges_gdf["road_edge_length"] = pd.to_numeric(edges_gdf["road_edge_length"], errors="coerce")
        missing = edges_gdf["road_edge_length"].isna()
        if not missing.any():
            return edges_gdf
        logger.warning(f"{int(missing.sum())} road edges have no valid length — computing it from their geometry")
        edges_gdf.loc[missing, "road_edge_length"] = edges_gdf.geometry[missing].length
    else:
        logger.warning(
            f"Road edges have no '{source_col}' column (columns.road_edge_length) — "
            "computing edge lengths from geometry"
        )
        edges_gdf["road_edge_length"] = edges_gdf.geometry.length
    return edges_gdf


def _spark_null_type(dtype) -> str:
    """Spark SQL type for an all-null pandas column so Spark registers genuine SQL NULLs."""
    if pd.api.types.is_bool_dtype(dtype):
        return "boolean"
    if pd.api.types.is_integer_dtype(dtype):
        return "bigint"
    if pd.api.types.is_float_dtype(dtype):
        return "double"
    return "string"


def _gdf_to_spark(sedona: SparkSession, gdf: gpd.GeoDataFrame):
    """Convert a GeoDataFrame to a Spark DataFrame without failing on all-null columns.

    `sedona.createDataFrame(gdf)` cannot infer a Spark type from an all-None column
    (raising `CANNOT_DETERMINE_TYPE` on pandas 2.x), while stringifying all-null
    columns under pandas 3.0's `StringDtype` leaks IEEE `NaN` (`DoubleType`) where
    SQL `IS NULL` evaluates False. Dropping all-null columns before inference and
    restoring them via typed `lit(None).cast(...)` gives genuine SQL NULLs across
    both pandas 2.x and 3.0.
    """
    from pyspark.sql import functions as F

    geom_col = gdf.geometry.name if isinstance(gdf, gpd.GeoDataFrame) else None
    null_cols = [
        (col, _spark_null_type(gdf[col].dtype))
        for col in gdf.columns
        if col != geom_col and gdf[col].isna().all()
    ]
    if not null_cols:
        return sedona.createDataFrame(gdf)
    sdf = sedona.createDataFrame(gdf.drop(columns=[c for c, _ in null_cols]))
    for col, spark_type in null_cols:
        sdf = sdf.withColumn(col, F.lit(None).cast(spark_type))
    return sdf.select([f"`{c}`" for c in gdf.columns])


def _coerce_null_columns(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Deprecated compatibility helper; prefer `_gdf_to_spark` for Spark DataFrame creation."""
    if gdf.empty:
        return gdf
    geom_col = gdf.geometry.name if isinstance(gdf, gpd.GeoDataFrame) else None
    null_cols = [col for col in gdf.columns if col != geom_col and gdf[col].isna().all()]
    if not null_cols:
        return gdf
    gdf = gdf.copy()
    for col in null_cols:
        gdf[col] = pd.Series([None] * len(gdf), index=gdf.index, dtype="object")
    return gdf


def cache_differences(cfg: VerdanceConfig, db_dir: Path) -> list[str]:
    """What stops the parquet cache in `db_dir` being used with this config; empty when nothing does.

    A cache with no provenance record cannot be compared, so it has none.
    """
    recorded = prov.read_provenance(db_dir)
    if recorded is None:
        return []
    # The format version is judged apart from the inputs: an adopted cache
    # leaves it unset precisely because it is unknown, and reading that as an
    # input change would refuse every cache this check had previously adopted.
    version = recorded.get("cache_version")
    differences = prov.describe_differences(
        recorded, prov.input_provenance(cfg), ignore=prov.NON_BLOCKING_FIELDS | {"cache_version"}
    )
    if version is not None and version != prov.CACHE_VERSION:
        differences.append(
            f"cache_version: {version} -> {prov.CACHE_VERSION} (this cache predates the current format; "
            "its building identifiers are not normalised, so its joins rely on Spark's implicit coercion)"
        )
    return differences


def check_input_cache(cfg: VerdanceConfig, db_dir: Path, rebuild: bool = False) -> str:
    """Compare the parquet cache in `db_dir` with what the current config would build.

    Returns one of `provenance.FRESH` (`rebuild` was set, so the cache was
    rebuilt), `UNVERIFIED`, or `COMPATIBLE`; an incompatible cache raises
    `IncompatibleCacheError` instead of returning.

    A cache with no provenance record predates this check — or was written by a
    run that crashed before stamping it. Its contents cannot be checked against
    anything, so it is stamped with `cache_version: None`: the current inputs are
    recorded, so a *later* change is still caught, while the version stays
    unclaimed because nothing here can establish how that cache was built. That
    is what keeps legacy outputs identifiable instead of being quietly adopted.
    """
    recorded = prov.read_provenance(db_dir)
    current = prov.input_provenance(cfg)

    if rebuild:
        # Unconditional: the user asked for a rebuild, which is also the escape
        # hatch for a cache this check cannot judge. Still says what changed,
        # because that is the list of module outputs now stale.
        differences = prov.describe_differences(recorded, current) if recorded else []
        reason = ("the inputs changed:\n  " + "\n  ".join(differences)) if differences else "--rebuild_cache was set"
        logger.warning(
            f"Rebuilding the parquet cache in {db_dir} because {reason}\n"
            "Every module output already in this directory was measured against the old cache "
            "and has to be re-run."
        )
        _setup_parquet_files(cfg, db_dir)
        return prov.FRESH

    if recorded is None:
        logger.warning(
            f"{db_dir} holds a parquet cache with no provenance record, so what it was built from "
            "cannot be verified — results made from it are not known to be comparable with a fresh "
            "run, and its building identifiers are not normalised (cache format "
            f"{prov.CACHE_VERSION} normalises them). Re-run with --rebuild_cache to rebuild it. "
            "Recording the current inputs so a later change is still detected."
        )
        prov.write_provenance(db_dir, {**current, "cache_version": None,
                                       "stamped": "existing cache adopted; contents not verified"})
        return prov.UNVERIFIED

    if differences := cache_differences(cfg, db_dir):
        raise prov.IncompatibleCacheError(db_dir, differences)

    version = recorded.get("cache_version")
    if version is None:
        # Inputs match, but the cache was adopted rather than built here: the
        # stamp says only "these were the inputs when we first saw it".
        logger.warning(
            f"{db_dir}'s parquet cache was adopted without verification (cache_version is unset), so "
            "its building identifiers may not be normalised. Its inputs have not changed since it was "
            "adopted. Re-run with --rebuild_cache to put it on the current cache format."
        )
        return prov.UNVERIFIED

    logger.debug(f"Parquet cache in {db_dir} matches the current inputs")
    return prov.COMPATIBLE


def load_tables(
    sedona: SparkSession, cfg: VerdanceConfig,
    dggs: str | None = None, dggs_resolution: int | None = None,
    load_roads_parks: bool = True,
    load_buildings: bool = True,
    load_buildings_gdf: bool = False,
    rebuild_cache: bool = False,
) -> dict:
    """
    Load all datasets from paths in cfg, rename columns to canonical names,
    register Spark temp views, and return a dict of named GeoDataFrames.

    When a DGGS is given, the `boundaries` view (and the buildings overlay)
    contains grid cells tagged with parent census codes instead of the census
    units themselves.

    `load_roads_parks` can be turned off for the modules that never touch them
    (everything except T300), which skips reading the road and park datasets
    into the driver and registering their views; their dict entries are then
    None. `load_buildings_gdf` defaults to False because analysis modules query
    the lazy Spark `buildings` view rather than an in-driver GeoDataFrame.

    `load_buildings` can be turned off for the processes that read no footprints
    (T30 from a canopy raster, Spectral), so a study that configures none is not
    asked for a `buildings.parquet` nothing will open. The view is registered
    whenever the file exists, whatever this is set to.
    """
    logger.debug("Loading tables from config paths")

    dirs = setup_output_dirs(cfg)
    db_dir = dirs["database"]

    buildings_parquet = db_dir / "buildings.parquet"
    parks_sites_parquet = db_dir / "parks_sites.parquet"
    parks_access_parquet = db_dir / "parks_access.parquet"
    roads_edges_parquet = db_dir / "road_edges.parquet"
    roads_nodes_parquet = db_dir / "road_nodes.parquet"
    census_parquet = db_dir / "census_boundaries.parquet"
    buildings_overlay_parquet = db_dir / "census_buildings_overlay.parquet"

    required = [census_parquet] + ([buildings_parquet] if load_buildings else [])
    if load_roads_parks:
        required += [parks_sites_parquet, parks_access_parquet, roads_edges_parquet, roads_nodes_parquet]
    if not all(p.exists() for p in required):
        if census_parquet.exists() and not rebuild_cache:
            # An existing cache is present even though a newly requested layer is
            # absent; verify inputs have not changed incompatibly before rewriting.
            check_input_cache(cfg, db_dir, rebuild=False)
        _setup_parquet_files(cfg, db_dir)
    else:
        # Reusing a cache is the point at which two runs' observations can be
        # mixed, so it is where compatibility is checked.
        check_input_cache(cfg, db_dir, rebuild=rebuild_cache)

    if dggs is not None:
        census_parquet, buildings_overlay_parquet = ensure_dggs_files(
            sedona, db_dir, cfg, dggs, dggs_resolution, build_overlay=buildings_parquet.exists()
        )

    buildings_gdf = gpd.read_parquet(buildings_parquet) if load_buildings_gdf else None
    census_boundaries_gdf = gpd.read_parquet(census_parquet)
    road_edges_gdf = gpd.read_parquet(roads_edges_parquet) if load_roads_parks else None
    road_nodes_gdf = gpd.read_parquet(roads_nodes_parquet) if load_roads_parks else None

    census_boundaries_sdf = _gdf_to_spark(sedona, census_boundaries_gdf)
    census_boundaries_sdf.createOrReplaceTempView("boundaries")

    # A canopy-only study has no footprints to register, and nothing that reads
    # the view runs in such a study: the process requirements refuse it first.
    if buildings_parquet.exists():
        buildings_sdf = sedona.read.format("geoparquet").load(str(buildings_parquet))
        buildings_sdf.createOrReplaceTempView("buildings")

        if not buildings_overlay_parquet.exists():
            # older parquet caches predate the overlay lookup — build it in place
            build_buildings_overlay(db_dir, cfg)
        overlay_sdf = sedona.read.format("parquet").load(str(buildings_overlay_parquet))
        overlay_sdf.createOrReplaceTempView("boundaries_buildings_overlay")

    park_sites_filtered = park_access_filtered = None
    if load_roads_parks:
        park_sites_filtered = _filter_parks(gpd.read_parquet(parks_sites_parquet), cfg)
        park_access_filtered = _filter_park_access(gpd.read_parquet(parks_access_parquet), park_sites_filtered, cfg)

        # registered for interactive use; the pipeline itself reads the frames above
        if not park_sites_filtered.empty:
            _gdf_to_spark(sedona, park_sites_filtered).createOrReplaceTempView("public_park_sites")
        if not park_access_filtered.empty:
            _gdf_to_spark(sedona, park_access_filtered).createOrReplaceTempView("public_park_accesses")

    return {
        "census_boundaries_gdf": census_boundaries_gdf,
        "buildings_gdf": buildings_gdf,
        "parks_sites_gdf": park_sites_filtered,
        "parks_access_gdf": park_access_filtered,
        "road_edges_gdf": road_edges_gdf,
        "road_nodes_gdf": road_nodes_gdf,
        "overlay_path": buildings_overlay_parquet,
        "output_dirs": dirs,
    }


def _setup_parquet_files(cfg: VerdanceConfig, db_dir: Path) -> None:
    """Convert raw inputs to parquet, applying canonical column renames.

    Layers whose data path is "osm" (or "overture" for buildings and parks)
    are fetched inside the census-boundary extent instead of read from file.
    The census boundaries are loaded first because they define the query area.
    """
    logger.info("Setting up parquet cache from raw input files")
    col = cfg.columns

    # Clear derived caches that depend on census/buildings/CRS so a rebuild
    # never leaves stale DGGS grids, overlays, or context rings behind.
    for pattern in ("*_boundaries_res*.parquet", "*_buildings_overlay_res*.parquet"):
        for stale in db_dir.glob(pattern):
            stale.unlink(missing_ok=True)
    (db_dir / "context_buildings.parquet").unlink(missing_ok=True)

    excluded_gdf = None  # footprints the study's use filter excludes: obstacles, never observers

    census_gdf = _read_vector(cfg.data.census_boundaries).to_crs(cfg.crs)
    census_gdf["area"] = census_gdf.geometry.area / 1_000_000
    _write_parquet_atomic(census_gdf, db_dir / "census_boundaries.parquet")

    osm_layers = [s for s in ("buildings", "parks_sites", "parks_access", "roads") if is_osm(getattr(cfg.data, s))]
    if osm_layers or is_overture(cfg.data.parks_sites):
        from . import osm
        osm.use_cache_dir(cache_dir_for(cfg) / "osm")
        if osm_layers:
            logger.info(f"Layers sourced from OSM: {osm_layers} (fetched once, then cached as parquet)")
        # buffered so the road network can route to parks just outside the study area
        query_polygon = osm.build_query_polygon(census_gdf, cfg.osm.fetch_buffer)

    buildings_gdf = None
    if not cfg.data.buildings:
        # A study that measures neighbourhood canopy needs no footprints at all.
        # The cache is built per configured layer rather than per module, so a
        # missing layer is absent here and refused by whichever process needs it.
        logger.info("No data.buildings configured — the cache will hold no footprints")
    elif is_osm(cfg.data.buildings):
        buildings_gdf = osm.fetch_osm_buildings(osm.build_query_polygon(census_gdf), cfg.osm.building_types, cfg.crs)
    elif is_overture(cfg.data.buildings):
        from . import overture
        from .osm import build_query_polygon

        buildings_gdf = overture.fetch_overture_buildings(build_query_polygon(census_gdf), cfg.crs)
    elif is_open_buildings(cfg.data.buildings):
        from . import open_buildings
        from .osm import build_query_polygon

        buildings_gdf = open_buildings.fetch_open_buildings(
            build_query_polygon(census_gdf), cfg.open_buildings.confidence_threshold, cfg.crs, cfg.gee_project
        )
    else:
        source_gdf = _read_vector(cfg.data.buildings, layer=col.building_layer).to_crs(cfg.crs)
        use_mask = _use_filter_mask(source_gdf, cfg)
        buildings_gdf = _as_building_frame(_filter_buildings(source_gdf, cfg), cfg)
        if use_mask is not None:
            # Everything the study's use filter excludes, kept as potential
            # obstructions — including the buildings whose use was never
            # recorded, which `isin` drops along with the known mismatches.
            excluded_gdf = _as_building_frame(source_gdf[~use_mask].reset_index(drop=True), cfg)

    parks_sites_gdf = None
    if not cfg.data.parks_sites:
        logger.info("No data.parks_sites configured — the cache will hold no parks")
    elif is_osm(cfg.data.parks_sites):
        parks_sites_gdf = osm.fetch_osm_parks(query_polygon, cfg.osm.park_tags, cfg.osm.exclude_private, cfg.crs)
    elif is_overture(cfg.data.parks_sites):
        from . import overture
        parks_sites_gdf = overture.fetch_overture_parks(query_polygon, cfg.overture.park_land_use, cfg.crs)
    else:
        parks_sites_gdf = _read_vector(cfg.data.parks_sites).to_crs(cfg.crs)
        parks_sites_gdf = _rename_columns(parks_sites_gdf, {col.park_id: "park_id"})
    if parks_sites_gdf is not None:
        _write_parquet_atomic(parks_sites_gdf, db_dir / "parks_sites.parquet")

    road_edges_gdf = road_nodes_gdf = None
    if not cfg.data.roads:
        logger.info("No data.roads configured — the cache will hold no pedestrian network")
    elif is_osm(cfg.data.roads):
        road_edges_gdf, road_nodes_gdf = osm.fetch_osm_roads(query_polygon, cfg.osm.network_type, cfg.crs)
    else:
        edge_renames = {
            col.road_edge_start: "road_edge_start",
            col.road_edge_end: "road_edge_end",
            col.road_edge_length: "road_edge_length",
        }
        node_renames = {col.road_node_id: "road_node_id"}

        roads_path = Path(cfg.data.roads)
        edge_layer = col.road_edge_layer
        node_layer = col.road_node_layer
        if roads_path.suffix.lower() not in (".parquet", ".geoparquet"):
            import pyogrio
            try:
                available_layers = [name for name, _ in pyogrio.list_layers(roads_path)]
            except Exception:
                available_layers = []
            if len(available_layers) == 1:
                if edge_layer and edge_layer not in available_layers:
                    edge_layer = available_layers[0]
                if not cfg.data.road_nodes and node_layer and node_layer not in available_layers:
                    node_layer = None

        road_edges_gdf = _read_vector(cfg.data.roads, layer=edge_layer).to_crs(cfg.crs)
        road_edges_gdf = _rename_columns(road_edges_gdf, edge_renames)

        if cfg.data.road_nodes:
            road_nodes_gdf = _read_vector(cfg.data.road_nodes).to_crs(cfg.crs)
            road_nodes_gdf = _rename_columns(road_nodes_gdf, node_renames)
        elif roads_path.suffix.lower() not in (".parquet", ".geoparquet") and node_layer:
            road_nodes_gdf = _read_vector(cfg.data.roads, layer=node_layer).to_crs(cfg.crs)
            road_nodes_gdf = _rename_columns(road_nodes_gdf, node_renames)
        else:
            logger.info("No road nodes file — deriving nodes from edge endpoints")
            road_edges_gdf, road_nodes_gdf = _derive_road_nodes(road_edges_gdf)
        road_edges_gdf = _ensure_edge_lengths(road_edges_gdf, col.road_edge_length)

    if road_edges_gdf is not None:
        _write_parquet_atomic(road_edges_gdf, db_dir / "road_edges.parquet")
        _write_parquet_atomic(road_nodes_gdf, db_dir / "road_nodes.parquet")

    # Access points last: OSM derivation needs the parks and roads from above
    parks_access_gdf = None
    if not cfg.data.parks_access:
        logger.info("No data.parks_access configured — the cache will hold no park entrances")
    elif is_osm(cfg.data.parks_access):
        if parks_sites_gdf is None or road_edges_gdf is None:
            missing = [
                name for name, gdf in (("data.parks_sites", parks_sites_gdf), ("data.roads", road_edges_gdf))
                if gdf is None
            ]
            raise ValueError(
                "data.parks_access: 'osm' derives park entrances from parks and roads, "
                f"but {', '.join(missing)} is not configured"
            )
        parks_access_gdf = osm.derive_park_access_points(parks_sites_gdf, road_edges_gdf, query_polygon, cfg.crs)
    else:
        parks_access_gdf = _read_vector(cfg.data.parks_access).to_crs(cfg.crs)
        if (
            col.park_id
            and col.park_access_ref_col
            and col.park_id == col.park_access_ref_col
            and col.park_id in parks_access_gdf.columns
        ):
            # When the same column serves as both the access point's park_id and
            # park_access_ref, keep both canonical names instead of collapsing them.
            parks_access_gdf = _rename_columns(parks_access_gdf, {col.park_id: "park_id"})
            parks_access_gdf = parks_access_gdf.assign(park_access_ref=parks_access_gdf["park_id"])
        else:
            parks_access_gdf = _rename_columns(
                parks_access_gdf,
                {col.park_id: "park_id", col.park_access_ref_col: "park_access_ref"},
            )
    if parks_access_gdf is not None:
        if "access_evidence" not in parks_access_gdf.columns:
            # The study supplied these, so how each one was established is the
            # study's to state. Recorded as `supplied` rather than as a mapped
            # entrance: claiming evidence verdance did not gather is the mistake
            # this column exists to stop.
            parks_access_gdf = parks_access_gdf.assign(access_evidence=prov_access.SUPPLIED_ACCESS)
        _write_parquet_atomic(parks_access_gdf, db_dir / "parks_access.parquet")

    if buildings_gdf is None:
        for stale_name in ("buildings.parquet", "census_buildings_overlay.parquet", "excluded_buildings.parquet"):
            (db_dir / stale_name).unlink(missing_ok=True)
        prov.write_provenance(db_dir, prov.input_provenance(cfg))
        logger.info("Parquet cache created successfully (no footprints: none configured)")
        return

    # One canonicalisation of building_id, here, before any module reads the
    # cache: every downstream join is then string-to-string between identically
    # normalised values, and none of them relies on Spark coercing a numeric
    # column against a stringified one. See `normalise_building_ids`.
    buildings_gdf = assign_missing_building_ids(normalise_building_ids(buildings_gdf))
    _warn_on_duplicate_building_ids(buildings_gdf)
    buildings_gdf = attach_building_weights(buildings_gdf, cfg)

    # Footprints excluded from the study but not from the world. Written before
    # buildings.parquet so the sentinel still arrives last, and dropped when
    # nothing is excluded, so a rebuild without a use filter leaves no stale
    # obstacle layer behind.
    excluded_path = db_dir / "excluded_buildings.parquet"
    if excluded_gdf is not None and not excluded_gdf.empty:
        excluded_gdf = assign_missing_building_ids(normalise_building_ids(excluded_gdf))
        eligible_ids = set(buildings_gdf["building_id"].astype(str))
        excluded_gdf = excluded_gdf[~excluded_gdf["building_id"].astype(str).isin(eligible_ids)]
        _write_parquet_atomic(excluded_gdf, excluded_path)
        logger.info(
            f"{len(excluded_gdf)} buildings excluded from the study are kept as obstacles for Visibility "
            f"-> {excluded_path.name}"
        )
    elif excluded_path.exists():
        excluded_path.unlink()

    # Write buildings.parquet last (atomically) so a partial failure never leaves a sentinel behind
    _write_parquet_atomic(buildings_gdf, db_dir / "buildings.parquet")
    build_buildings_overlay(db_dir, cfg)

    # Stamped last, and only on success: a record written before the cache was
    # complete would vouch for files a failed run never wrote.
    prov.write_provenance(db_dir, prov.input_provenance(cfg))
    logger.info("Parquet cache created successfully")


def _warn_on_duplicate_building_ids(buildings_gdf: gpd.GeoDataFrame) -> int:
    """Report footprints sharing a `building_id`, at cache-build time. Returns how many rows repeat.

    Duplicates already abort the merge (`merge.reject_duplicate_building_ids`),
    but only after every module has run — hours of work thrown away for a fault
    visible the moment the footprints are read. Reported rather than raised
    here: a duplicate is sometimes a genuine multipart footprint the user
    intends to dissolve, and refusing to build the cache would block the Trees
    and Heights steps that need it.
    """
    if "building_id" not in buildings_gdf.columns:
        return 0
    ids = buildings_gdf["building_id"].dropna()
    duplicated = int(ids.duplicated().sum())
    if duplicated:
        examples = sorted(ids[ids.duplicated()].unique())[:5]
        logger.warning(
            f"{duplicated} footprints share a building_id with another ({len(ids) - duplicated} distinct "
            f"ids), e.g. {examples}. Each shared id makes one row carry several buildings' measurements, "
            "and Merge will refuse to consolidate them. Dissolve the duplicates or give them distinct ids."
        )
    return duplicated


def context_ring(census_gdf: gpd.GeoDataFrame, buffer: float):
    """The band `buffer` metres wide around the study area (census union), in the census CRS."""
    union = census_gdf.geometry.union_all()
    return union.buffer(buffer).difference(union)


def ensure_context_buildings(cfg: VerdanceConfig) -> Path | None:
    """database/context_buildings.parquet: footprints in the context_buffer ring around the study area.

    They have no census unit, so they are never observers or outputs — only
    obstacles for Visibility (with heights from the Heights chain). Fetched
    once from the remote building source (osm, overture, open_buildings);
    file sources already keep every footprint in the file (extend it beyond
    the study area to cover the ring). Returns None when there is no ring.
    """
    import json

    import pyarrow.parquet as pq

    from .config.schema import building_source

    db_dir = Path(cfg.output.base_dir) / "database"
    out = db_dir / "context_buildings.parquet"
    source = building_source(cfg.data.buildings)
    if cfg.context_buffer <= 0 or source is None:
        return None
    expected_meta = {
        "buffer": cfg.context_buffer,
        "source": source,
        "crs": cfg.crs,
        "osm_building_types": list(cfg.osm.building_types) if (source == "osm" and cfg.osm.building_types is not None) else None,
        "open_buildings_confidence": cfg.open_buildings.confidence_threshold if source == "open_buildings" else None,
    }
    if out.exists():
        meta = pq.read_schema(out).metadata or {}
        cached = json.loads(meta.get(b"verdance_context") or meta.get(b"greenpy_context", b"{}"))
        if all(cached.get(k) == v for k, v in expected_meta.items()):
            return out

    census_gdf = gpd.read_parquet(db_dir / "census_boundaries.parquet")
    ring = gpd.GeoSeries([context_ring(census_gdf, cfg.context_buffer)], crs=census_gdf.crs).to_crs(4326).iloc[0]
    logger.info(f"Fetching {source} buildings in the {cfg.context_buffer:g} m context ring around the study area")
    try:
        if source == "osm":
            from . import osm
            osm.use_cache_dir(cache_dir_for(cfg) / "osm")
            gdf = osm.fetch_osm_buildings(ring, cfg.osm.building_types, cfg.crs)
        elif source == "overture":
            from . import overture
            gdf = overture.fetch_overture_buildings(ring, cfg.crs)
        else:
            from . import open_buildings
            gdf = open_buildings.fetch_open_buildings(ring, cfg.open_buildings.confidence_threshold, cfg.crs, cfg.gee_project)
    except ValueError as e:  # the fetchers refuse empty results
        logger.warning(f"No context buildings: {e}")
        gdf = gpd.GeoDataFrame({"building_id": []}, geometry=[], crs=cfg.crs)
    # Normalised the same way as buildings.parquet: the exclusion below, and
    # Visibility's obstacle lookup, both compare these ids with that file's.
    gdf = assign_missing_building_ids(normalise_building_ids(gdf))
    inside = set(pd.read_parquet(db_dir / "buildings.parquet", columns=["building_id"])["building_id"].astype(str))
    gdf = gdf[~gdf["building_id"].astype(str).isin(inside)].reset_index(drop=True)

    # GeoParquet first, then the ring width/source added to its metadata (a changed buffer or source refetches)
    tmp = out.with_name(f".{out.name}.{os.getpid()}.{threading.get_ident()}.part")
    try:
        gdf.to_parquet(tmp, index=False)
        table = pq.read_table(tmp)
        meta = {
            **(table.schema.metadata or {}),
            b"verdance_context": json.dumps(expected_meta).encode(),
        }
        pq.write_table(table.replace_schema_metadata(meta), tmp)
        tmp.replace(out)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)
    logger.info(f"Context ring: {len(gdf)} buildings -> {out.name}")
    return out


def all_buildings(cfg: VerdanceConfig, columns: list[str] | None = None) -> gpd.GeoDataFrame:
    """Every footprint verdance knows of, building_id as str — the obstacle set.

    Three layers, and only the first of them is the study:

    - `buildings.parquet` — the eligible buildings: observers, denominators,
      outputs.
    - `context_buildings.parquet` — the ring beyond the study area, fetched so a
      building at the edge is not lit from outside by buildings that exist.
    - `excluded_buildings.parquet` — footprints the use filter excluded from the
      study. A residential study does not measure a warehouse; the warehouse
      still blocks the view from the house behind it, and before this layer
      existed it did not, because the obstacle set was the filtered one.

    The last two carry no overlay row, which is what keeps them obstacles and
    never observers — `VisibilityInputs` selects observers through the overlay.
    """
    db_dir = Path(cfg.output.base_dir) / "database"
    parts = [gpd.read_parquet(db_dir / "buildings.parquet", columns=columns)]
    ctx = db_dir / "context_buildings.parquet"
    if ctx.exists() and cfg.context_buffer > 0 and building_source(cfg.data.buildings) is not None:
        c = gpd.read_parquet(ctx)
        parts.append(c[[k for k in (columns or c.columns) if k in c.columns]])
    excluded = db_dir / "excluded_buildings.parquet"
    if excluded.exists():
        e = gpd.read_parquet(excluded)
        parts.append(e[[k for k in (columns or e.columns) if k in e.columns]])
    out = gpd.GeoDataFrame(pd.concat(parts, ignore_index=True), geometry="geometry", crs=parts[0].crs)
    out["building_id"] = out["building_id"].astype(str)
    return out.drop_duplicates("building_id").reset_index(drop=True)


def _build_overlay(buildings_gdf: gpd.GeoDataFrame, boundaries_gdf: gpd.GeoDataFrame, code_cols: list[str], out_path: Path) -> None:
    """Write a building_id → boundary-codes lookup parquet.

    Used as the `boundaries_buildings_overlay` view, which decides the one unit
    each building belongs to. Buildings are reduced to representative points;
    `intersects` (not `within`) keeps points lying exactly on a shared unit
    boundary, which then go to the first matching unit.
    """
    points_gdf = buildings_gdf[["building_id", "geometry"]].reset_index(drop=True)
    # Only a cache built before `assign_missing_building_ids` still has these.
    # Dropped here, and counted, because the dedupe below would otherwise fold
    # all of them into a single null row and report the rest as lying outside
    # the boundaries.
    unidentified = points_gdf["building_id"].isna()
    if unidentified.any():
        logger.warning(
            f"{int(unidentified.sum())} buildings have no building_id in this parquet cache, so they appear in no "
            "output and in no denominator. Rerun with --rebuild_cache to give them one."
        )
        points_gdf = points_gdf[~unidentified]
    points_gdf["geometry"] = points_gdf.representative_point()
    overlay_gdf = gpd.sjoin(points_gdf, boundaries_gdf[code_cols + ["geometry"]], how="inner", predicate="intersects")
    overlay_df = pd.DataFrame(overlay_gdf[["building_id"] + code_cols]).drop_duplicates(subset="building_id")

    # The overlay defines the city: a building absent from it has no unit, so it
    # leaves the per-building table and `eligible_buildings` with it. Both ways
    # that happens were silent.
    #
    # `how="inner"` drops a building whose representative point lies in no unit
    # — a footprint outside the boundary file, or a boundary file that does not
    # cover the footprints' extent. Those are eligible buildings excluded from
    # every denominator, which is the fault plan item 1 exists to prevent, and
    # it happens before any of item 1's machinery can see it.
    # Counted by row, not by id: a repeated id is reported when the cache is
    # built, and is neither outside the boundaries nor on one.
    placed = overlay_gdf.index.nunique()
    unplaced = len(points_gdf) - placed
    if unplaced:
        logger.warning(
            f"{unplaced} of {len(points_gdf)} buildings fall in no {'/'.join(code_cols)} unit and are "
            "excluded from the overlay, so they appear in no output and in no denominator. Check that the "
            "boundary file covers the buildings' extent and shares their CRS."
        )

    # `intersects` keeps a point lying exactly on a shared edge, which then
    # matches two units and is assigned to whichever the join returned first.
    # One assignment is the invariant Merge needs, so the dedupe stays, but
    # which one is arbitrary and the user should be told how often it was.
    ambiguous = len(overlay_gdf) - placed
    if ambiguous:
        logger.warning(
            f"{ambiguous} buildings lie on a boundary between two {'/'.join(code_cols)} units and were "
            "assigned to the first match. Their unit is arbitrary; if that share matters for your study, "
            "disambiguate the boundaries or the footprints."
        )
    _write_parquet_atomic(overlay_df, out_path)


def build_buildings_overlay(db_dir: Path, cfg: VerdanceConfig) -> None:
    """Create census_buildings_overlay.parquet mapping each building to its census units."""
    logger.info("Building census/buildings overlay lookup")
    buildings_gdf = gpd.read_parquet(db_dir / "buildings.parquet")
    census_gdf = gpd.read_parquet(db_dir / "census_boundaries.parquet")
    _build_overlay(buildings_gdf, census_gdf, cfg.columns.geo_levels, db_dir / "census_buildings_overlay.parquet")


# Modules whose outputs are keyed by the sub-geo unit; in DGGS mode they are
# written under grid-suffixed names so grid and census-unit results coexist
UNIT_LEVEL_OUTPUTS = ("T30", "Tree_count", "Spectral", "T3_30_300_spectral", "T3_30_300_buildings", "merge_outcome")


def unit_output_name(name: str, dggs: str | None = None, dggs_resolution: int | None = None) -> str:
    """Output name for a unit-level module: `name`, or `name_<grid column>` (e.g. T30_h3_9) in DGGS mode."""
    if dggs is None or name not in UNIT_LEVEL_OUTPUTS:
        return name
    return f"{name}_{get_system(dggs).column_name(dggs_resolution)}"


def ensure_dggs_files(
    sedona: SparkSession,
    db_dir: Path,
    cfg: VerdanceConfig,
    system_name: str,
    resolution: int,
    *,
    build_overlay: bool = True,
) -> tuple[Path, Path]:
    """Build (if missing) and return the DGGS boundaries and buildings-overlay parquets.

    Files are system- and resolution-suffixed so multiple grids can coexist in
    the same database directory (for h3 the names match the pre-DGGS caches,
    which stay valid). When `build_overlay` is False or `buildings.parquet` does
    not exist (canopy-only DGGS studies), only the grid boundaries are built.
    """
    system = get_system(system_name)
    system.validate_resolution(resolution)
    grid_parquet = db_dir / f"{system.name}_boundaries_res{resolution}.parquet"
    grid_overlay_parquet = db_dir / f"{system.name}_buildings_overlay_res{resolution}.parquet"

    if not grid_parquet.exists():
        census_gdf = gpd.read_parquet(db_dir / "census_boundaries.parquet")
        grid_gdf = system.build_boundaries(sedona, census_gdf, resolution, cfg.columns.geo_levels, cfg.crs)
        _write_parquet_atomic(grid_gdf, grid_parquet)

    buildings_parquet = db_dir / "buildings.parquet"
    if build_overlay and not grid_overlay_parquet.exists() and buildings_parquet.exists():
        logger.info(f"Building {system.name}/buildings overlay lookup")
        sedona.read.format("geoparquet").load(str(grid_parquet)).createOrReplaceTempView("dggs_grid_src")
        sedona.read.format("geoparquet").load(str(buildings_parquet)) \
            .createOrReplaceTempView("dggs_buildings_src")
        try:
            code_cols = cfg.columns.geo_levels + [system.column_name(resolution)]
            overlay_df = system.build_buildings_overlay(sedona, "dggs_buildings_src", "dggs_grid_src", code_cols)
            _write_parquet_atomic(overlay_df, grid_overlay_parquet)
        finally:
            sedona.catalog.dropTempView("dggs_grid_src")
            sedona.catalog.dropTempView("dggs_buildings_src")

    return grid_parquet, grid_overlay_parquet


def ensure_h3_files(sedona: SparkSession, db_dir: Path, cfg: VerdanceConfig, resolution: int) -> tuple[Path, Path]:
    """Deprecated: use ensure_dggs_files(..., "h3", resolution)."""
    return ensure_dggs_files(sedona, db_dir, cfg, "h3", resolution)


def _as_building_frame(gdf: gpd.GeoDataFrame, cfg: VerdanceConfig) -> gpd.GeoDataFrame:
    """A read building layer under canonical names, with a numeric height column."""
    col = cfg.columns
    gdf = _rename_columns(gdf, {col.building_id: "building_id", col.building_height_col: "building_height"})
    if "building_height" in gdf.columns:
        # non-numeric values become NaN and fall back to later Heights sources or default_height
        gdf["building_height"] = pd.to_numeric(gdf["building_height"], errors="coerce")
    return gdf


WEIGHT_COLUMN = "building_weight"
"""Canonical column holding each footprint's dwelling or resident count."""


def _read_weight_table(cfg: VerdanceConfig) -> "pd.DataFrame":
    """The two columns of `weights.path` that matter: the building id and the count."""
    w = cfg.weights
    path = Path(w.path)
    id_col = w.id_column or cfg.columns.building_id or "building_id"
    suffix = path.suffix.lower()
    if suffix in (".csv", ".tsv", ".txt"):
        # The id is read as text. Inferred, a zero-padded id becomes a number
        # and loses its padding — `0010023` arrives as `10023` and matches no
        # footprint — and the join then silently weights nothing.
        table = pd.read_csv(path, sep="\t" if suffix == ".tsv" else ",", dtype={id_col: "string"})
    elif suffix in (".parquet", ".geoparquet"):
        table = pd.read_parquet(path)
    else:
        table = pd.DataFrame(_read_vector(path).drop(columns="geometry", errors="ignore"))
    missing = [c for c in (id_col, w.column) if c not in table.columns]
    if missing:
        raise ValueError(
            f"weights.path {path} has no column(s) {missing} (found: {sorted(table.columns)[:20]}). "
            "Set weights.id_column and weights.column to the names it does use."
        )
    return table[[id_col, w.column]].rename(columns={id_col: "building_id"})


def attach_building_weights(buildings_gdf: gpd.GeoDataFrame, cfg: VerdanceConfig) -> gpd.GeoDataFrame:
    """Give every footprint the dwelling or resident count the study has for it.

    Attached here, with the rest of the cache, so that every reading of the rule
    is weighted by the same numbers: a weight read per module could differ
    between them, and a pass rate that depends on which module answered is not a
    pass rate. A footprint with no count keeps a null weight rather than a zero —
    an unmeasured building is not an empty one, and the difference is exactly
    what the published coverage figure is for.
    """
    w = cfg.weights
    if not w.column:
        return buildings_gdf
    if w.path:
        table = _read_weight_table(cfg)
        ids = pd.Series([canonical_building_id(v) for v in table["building_id"]], index=table.index)
        counts = pd.to_numeric(table[w.column], errors="coerce")
        mapping = pd.Series(counts.to_numpy(), index=ids).dropna()
        mapping = mapping[~mapping.index.isna()]
        if mapping.index.has_duplicates:
            # Two rows for one footprint are two claims about the same thing,
            # and summing them would invent dwellings wherever a file simply
            # repeats a building. Refused rather than guessed at.
            repeated = mapping.index[mapping.index.duplicated()].unique().tolist()
            raise ValueError(
                f"weights.path {w.path} gives {len(repeated)} building(s) more than one {w.unit} count "
                f"(e.g. {repeated[:5]}). Aggregate the file to one row per building first."
            )
        weights = buildings_gdf["building_id"].map(mapping)
    else:
        if w.column not in buildings_gdf.columns:
            raise ValueError(
                f"weights.column {w.column!r} is not in the buildings layer "
                f"(found: {sorted(c for c in buildings_gdf.columns if c != 'geometry')[:20]}). "
                "Set weights.path to read the counts from their own file."
            )
        weights = pd.to_numeric(buildings_gdf[w.column], errors="coerce")

    negative = int((weights < 0).sum())
    if negative:
        logger.warning(
            f"{negative} buildings have a negative {w.unit} count; treated as unmeasured, not as zero"
        )
        weights = weights.where(weights >= 0)

    out = buildings_gdf.assign(**{WEIGHT_COLUMN: weights.astype(float)})
    known = int(out[WEIGHT_COLUMN].notna().sum())
    total = len(out)
    if known == 0:
        logger.warning(
            f"weights.column {w.column!r} matched no building: every weighted figure will be null. "
            "Check the id column and that the counts cover this study area."
        )
    else:
        logger.info(
            f"{known}/{total} buildings ({100 * known / total:.1f} %) have a {w.unit} count, "
            f"{out[WEIGHT_COLUMN].sum():.0f} {w.unit} in all"
        )
    return out


def _use_filter_mask(buildings_gdf: gpd.GeoDataFrame, cfg: VerdanceConfig) -> "pd.Series | None":
    """Which rows the configured use filter keeps, or None when no filter is configured.

    Separated from `_filter_buildings` because the rows it drops are not
    nothing: a building is excluded from the *study* by its use, not from the
    *world*. A warehouse still stands between a house and a tree, and a
    building whose use was never recorded still blocks whatever it blocks.
    The complement of this mask is written to `excluded_buildings.parquet` and
    loaded by Visibility as obstacles — never as observers, since it has no
    overlay row.
    """
    col = cfg.columns
    if not (col.building_use_col and col.building_use_value is not None):
        return None
    if col.building_use_col not in buildings_gdf.columns:
        raise ValueError(
            f"building_use_col '{col.building_use_col}' not found in buildings columns: "
            f"{list(buildings_gdf.columns)}"
        )
    values = col.building_use_value if isinstance(col.building_use_value, list) else [col.building_use_value]
    return buildings_gdf[col.building_use_col].isin(values)


def _filter_buildings(buildings_gdf: gpd.GeoDataFrame, cfg: VerdanceConfig) -> gpd.GeoDataFrame:
    """Keep only buildings matching building_use_value if a use filter is configured.

    building_use_value may be a single value or a list; when unset all buildings
    are kept. File-based sources only (OSM is filtered at fetch by building_types).
    """
    col = cfg.columns
    mask = _use_filter_mask(buildings_gdf, cfg)
    if mask is None:
        return buildings_gdf
    values = col.building_use_value if isinstance(col.building_use_value, list) else [col.building_use_value]
    n_before = len(buildings_gdf)
    kept = buildings_gdf[mask].reset_index(drop=True)
    unrecorded = int(buildings_gdf[col.building_use_col].isna().sum())
    logger.info(
        f"Filtered buildings on {col.building_use_col} in {values}: {n_before} → {len(kept)}"
        + (f" ({unrecorded} with no recorded use)" if unrecorded else "")
    )
    if kept.empty:
        raise ValueError(f"No buildings match building_use_value {values} in column '{col.building_use_col}'")
    return kept


def park_eligibility(cfg: VerdanceConfig) -> dict:
    """Which green spaces this run counted as parks, and on what evidence.

    A pass rate for the "300" depends entirely on what was allowed to be a park,
    and nothing in the output said. Three things decide it, and all three are
    recorded so two cities' figures can be compared knowing whether they asked
    the same question:

    - `area_criterion_ha` — the minimum size, or None if every polygon counted
      whatever its size. The WHO guidance behind the rule uses 0.5–1 ha.
    - `qualifying_values` — the locally qualifying spaces a study named through
      `columns.park_function_col` / `park_function_value`, or None where the run
      took whatever the source called a park.
    - `public_access_evidence` — how public access was established. For OSM that
      is the `access` tag (`osm.exclude_private` drops private/no/customers);
      for a study's own file it is the study's own selection, which verdance
      cannot inspect.
    - `quality_assessed` — whether any criterion beyond size and function was
      applied. Always False today: verdance has no measure of a park's quality,
      and saying so is better than leaving the question open.
    """
    col = cfg.columns
    values = col.park_function_value
    if values is not None and not isinstance(values, list):
        values = [values]
    from .config.schema import is_osm, is_overture
    if is_osm(cfg.data.parks_sites):
        access = "osm access tag" + ("" if cfg.osm.exclude_private else " (private spaces kept: exclude_private is off)")
    elif is_overture(cfg.data.parks_sites):
        access = "overture land use class, no access tag inspected"
    else:
        access = "supplied by the study; not inspected by verdance"
    return {
        "area_criterion_ha": cfg.park_min_area_ha,
        "qualifying_column": col.park_function_col if values else None,
        "qualifying_values": values if col.park_function_col else None,
        "public_access_evidence": access,
        "quality_assessed": False,
    }


def observer_definition(cfg: VerdanceConfig) -> str:
    """Which buildings this study treats as homes, in words."""
    col = cfg.columns
    if col.building_use_col and col.building_use_value is not None:
        values = col.building_use_value if isinstance(col.building_use_value, list) else [col.building_use_value]
        return f"buildings with {col.building_use_col} in {values}"
    if is_osm(cfg.data.buildings):
        if cfg.osm.building_types is None:
            from .osm import DEFAULT_BUILDING_TYPES
            return f"OSM residential buildings (default tags: {DEFAULT_BUILDING_TYPES})"
        if "all" not in cfg.osm.building_types:
            return f"OSM buildings tagged building in {cfg.osm.building_types}"
    return "every building in the footprint layer"


def t3_method(
    cfg: VerdanceConfig,
    *,
    metric: str,
    buffer: float | None = None,
    params: dict | None = None,
) -> dict:
    """How this run counted the rule's "3", in enough detail to compare two cities.

    Three trees "per home" is a different measurement depending on what a home
    is, how far counts as near, what counts as a tree, and whether the trees
    merely stand nearby or can actually be seen — and a bare count of three
    carries none of it. `metric` is the choice between the two measures, and
    the rest says what each one was applied to.

    For the modelled measure the record also names what the sightlines were
    tested against: every footprint verdance holds, the buildings excluded from
    the study among them, the context ring beyond the study area, the crowns of
    other trees, and the configured terrain. That entry records
    what was configured rather than what was applied, because only the raster
    engine reads it: the vector engine assumes flat ground whatever is set, and
    which engine ran is not something this record can see.
    """
    params = params or {}
    record = {
        "metric": metric,
        "measure": (
            "trees whose crown is in a clear line of sight from a facade window"
            if metric == "visibility"
            else "trees within the buffer, whether in view or not"
        ),
        "observer_definition": observer_definition(cfg),
        "radius_m": params.get("buffer", buffer),
        "tree_criteria": {
            "min_area_m2": params.get("tree_area"),
            "min_height_m": params.get("tree_height"),
        },
        "height_sources": [spec.label for spec in cfg.heights.sources],
    }
    if metric != "visibility":
        return record
    v = cfg.visibility
    db_dir = Path(cfg.output.base_dir) / "database"
    record |= {
        "observers": {
            "points": f"facade points every {v.facade_spacing:g} m, {v.facade_offset:g} m outside the wall",
            "eye_height_m": v.eye_height,
            "storey_height_m": cfg.heights.storey_height,
            "floors": "every floor; visible_trees_ground reports the ground floor alone",
        },
        "obstacles": {
            "study_buildings": True,
            "buildings_excluded_from_the_study": (db_dir / "excluded_buildings.parquet").exists(),
            "context_ring_m": cfg.context_buffer,
            "other_tree_crowns": True,
        },
        "terrain": {
            "configured": cfg.terrain.source,
            "note": (
                "ground elevation is modelled by the raster engine only; the vector engine assumes flat "
                "ground, which flatters a view uphill and denies one downhill"
            ),
        },
    }
    return record


def canopy_provenance(
    cfg: VerdanceConfig,
    *,
    process: str,
    params: dict | None = None,
    sub_geo_level: str | None = None,
    buffer: float | None = None,
) -> dict:
    """What the canopy figure was measured from, and over what neighbourhood.

    Two cities' canopy percentages are only comparable if they answered the same
    question, and four things decide it — none of which the number itself
    carries:

    - `source` / `release` — the canopy data. The same city reads 7.63 % under
      Meta CHM v1 and 12.78 % under v2, so the release is part of the figure.
    - `height_band_m` — what counted as a tree. Read from the module's own run
      manifest, so it is the band that actually ran rather than the one the
      config holds now.
    - `pixel_size_m` — the sampling the cover was counted at, where the run
      chose it (`--gee_scale`); null where it is the source's native grid.
    - `neighbourhood` — what "neighbourhood" meant: a census unit at a named
      level, or a buffer of a given radius around each footprint.

    `imagery_dates` comes from the sidecar written beside a cached Meta mask;
    it is the range across the tiles that covered the area, and null when the
    source does not declare dates. A vector inventory adds the point-crown
    assumption, the survey extent it was declared to cover, and whether private
    trees are represented — `None` there meaning the study has not said, which
    is recorded as not-said rather than read as a no.
    """
    data = cfg.data
    params = params or {}
    if data.chm_tiles_dir:
        source, release = "chm_tiles", None
    elif data.meta_chm:
        source, release = "meta_chm", data.meta_chm
    elif data.canopy_height_ee_path:
        source, release = "gee_asset", data.canopy_height_ee_path
    elif data.trees_dir:
        source, release = "tree_polygons", None
    else:
        source, release = None, None

    band = [params.get("low_threshold"), params.get("high_threshold")]
    record = {
        "source": source,
        "release": release,
        "height_band_m": band if any(v is not None for v in band) else None,
        "pixel_size_m": params.get("gee_scale") if source == "gee_asset" else None,
        "imagery_dates": _canopy_imagery_dates(cfg) if source == "meta_chm" else None,
        "neighbourhood": (
            {"definition": "building buffer", "buffer_m": buffer}
            if buffer is not None
            else {"definition": "census unit", "level": sub_geo_level}
        ),
        "pixel_edge_convention": PIXEL_EDGE_CONVENTION.get(process),
        "crowns_clipped_and_unioned": True,
    }
    if source == "tree_polygons":
        record |= {
            "point_crown_model": POINT_CROWN_MODEL,
            "survey_extent": data.tree_survey_extent,
            "survey_includes_private": data.tree_survey_includes_private,
        }
    return record


def _canopy_imagery_dates(cfg: VerdanceConfig) -> list[str] | None:
    """The imagery date range across the cached Meta masks of this study, if any."""
    cache = Path(cfg.output.base_dir) / "database" / "meta_canopy"
    if not cache.exists():
        return None
    dates: list[str] = []
    for sidecar in sorted(cache.glob("*.provenance.json")):
        try:
            doc = json.loads(sidecar.read_text())
        except (OSError, ValueError):
            continue
        # Ignore sidecars belonging to a different Meta release when release is recorded
        if cfg.data.meta_chm and doc.get("release") and doc.get("release") != cfg.data.meta_chm:
            continue
        recorded = doc.get("imagery_dates")
        if recorded:
            dates += [d for d in recorded if d]
    return [min(dates), max(dates)] if dates else None


def _filter_parks(parks_sites_gdf: gpd.GeoDataFrame, cfg: VerdanceConfig) -> gpd.GeoDataFrame:
    """Filter park sites by function and minimum area if configured; otherwise use all features.

    park_min_area_ha drops parks smaller than the threshold (area in the
    projected config CRS), e.g. 0.5–1 ha for the WHO green-space guideline
    behind the 300 rule. `park_function_value` may name one qualifying value or
    a list of them, since what counts as public green space differs between
    cities.

    Every surviving park keeps its `park_area_m2`, so a reader can see the
    criterion was met rather than taking it on trust — and can apply a stricter
    one without re-deriving areas from geometry.
    """
    col = cfg.columns
    if col.park_function_col and col.park_function_value is not None and col.park_function_value != []:
        func_col = col.park_function_col
        func_val = col.park_function_value
        values = func_val if isinstance(func_val, list) else [func_val]
        if func_col not in parks_sites_gdf.columns:
            raise ValueError(
                f"park_function_col '{func_col}' not found in parks_sites columns: "
                f"{list(parks_sites_gdf.columns)}"
            )
        n_before = len(parks_sites_gdf)
        parks_sites_gdf = parks_sites_gdf[parks_sites_gdf[func_col].isin(values)]
        logger.info(f"Filtered parks on {func_col} in {values}: {n_before} → {len(parks_sites_gdf)}")
    # Always compute park area from projected geometry rather than trusting an
    # arbitrary pre-existing `park_area_m2` attribute from source files.
    parks_sites_gdf = parks_sites_gdf.assign(park_area_m2=parks_sites_gdf.geometry.area.round(1))
    if cfg.park_min_area_ha:
        n_before = len(parks_sites_gdf)
        parks_sites_gdf = parks_sites_gdf[parks_sites_gdf["park_area_m2"] >= cfg.park_min_area_ha * 10_000]
        logger.info(f"Filtered parks to >= {cfg.park_min_area_ha} ha: {n_before} → {len(parks_sites_gdf)}")
    return parks_sites_gdf.reset_index(drop=True)


def _filter_park_access(parks_access_gdf: gpd.GeoDataFrame, parks_sites_gdf: gpd.GeoDataFrame, cfg: VerdanceConfig) -> gpd.GeoDataFrame:
    """Filter park access points to those linked to filtered park sites."""
    from .utils.manifest import _code_str

    if "park_access_ref" in parks_access_gdf.columns:
        site_ids = {_code_str(v) for v in parks_sites_gdf["park_id"].dropna().tolist()}
        refs = parks_access_gdf["park_access_ref"].map(lambda v: _code_str(v) if pd.notna(v) else None)
        return parks_access_gdf[refs.isin(site_ids)].reset_index(drop=True)
    if cfg.park_min_area_ha or cfg.columns.park_function_col:
        logger.warning(
            "Park access points have no park_access_ref link (columns.park_access_ref_col) — "
            "they cannot be filtered to the selected parks, so network distances may reach excluded parks"
        )
    return parks_access_gdf.reset_index(drop=True)
