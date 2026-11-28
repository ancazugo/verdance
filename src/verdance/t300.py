"""T300 — the "300" of the rule: distance from each building to green space.

Measures both the road-network walking distance and the straight-line distance
from every building to the nearest public park access point.
"""

from collections import defaultdict
from pathlib import Path

import time
import numpy as np
import pandas as pd
import geopandas as gpd
import networkx as nx
import osmnx as ox
import shapely
from loguru import logger
from pyspark.sql.session import SparkSession

from .config.schema import VerdanceConfig
from .pipeline import _filter_parks, _filter_park_access
from .utils.data_processing import filter_buffer_geometries, get_geometries, drop_geo_views, sql_str, write_csv_atomic


def filter_features(
    sedona: SparkSession,
    geo_level: str,
    geo_code: str,
    road_nodes_gdf: gpd.GeoDataFrame,
    road_edges_gdf: gpd.GeoDataFrame,
    geo_boundary_gdf: gpd.GeoDataFrame,
    cfg: VerdanceConfig,
    search_buffer: int | None = None,
    parks_sites_gdf: gpd.GeoDataFrame | None = None,
    parks_access_gdf: gpd.GeoDataFrame | None = None,
) -> tuple:
    """Spatially filter roads, parks, and buildings to the geo_code.

    Buildings are those owned by geo_code in the buildings overlay. Roads and
    parks use the boundary buffered by search_buffer metres (default
    cfg.osm.fetch_buffer, 2000 m) so the network can route to parks outside it.

    Pass the already-filtered parks from load_tables as parks_sites_gdf /
    parks_access_gdf; they are read from disk and re-filtered here only when
    omitted. Re-reading them per geo code cost a full pass over the parks
    datasets for every unit (England: 308 districts x ~43 MB, and 157k park
    sites re-filtered each time), while the road frames were already hoisted.
    """
    if search_buffer is None:
        search_buffer = cfg.osm.fetch_buffer
    logger.debug("Filtering GeoDataFrames by spatial join")

    buffered = geo_boundary_gdf.copy()
    buffered["geometry"] = geo_boundary_gdf.geometry.buffer(search_buffer)

    drop_edge_cols = [c for c in ("index_right", "index_left") if c in road_edges_gdf.columns]
    _edges = road_edges_gdf.drop(columns=drop_edge_cols) if drop_edge_cols else road_edges_gdf
    drop_buf_cols = [c for c in ("index_right", "index_left") if c in buffered.columns]
    _buffered = buffered.drop(columns=drop_buf_cols) if drop_buf_cols else buffered
    geo_road_edges_gdf = gpd.sjoin(_edges, _buffered).rename(columns={"road_edge_start": "u", "road_edge_end": "v"})
    geo_road_edges_gdf["key"] = geo_road_edges_gdf.groupby(["u", "v"]).cumcount()
    geo_road_edges_gdf = geo_road_edges_gdf.set_index(["u", "v", "key"])

    node_id_col = "road_node_id"
    geo_road_nodes_gdf = road_nodes_gdf[
        road_nodes_gdf[node_id_col].isin(geo_road_edges_gdf.index.get_level_values(0))
        | road_nodes_gdf[node_id_col].isin(geo_road_edges_gdf.index.get_level_values(1))
    ].set_index(node_id_col)
    geo_road_nodes_gdf["x"] = geo_road_nodes_gdf.geometry.x
    geo_road_nodes_gdf["y"] = geo_road_nodes_gdf.geometry.y

    # Buildings: exact OA boundary only
    geo_buildings_sdf = filter_buffer_geometries(sedona, geo_level, geo_code, "buildings", id_col="building_id")
    geo_buildings_gdf = gpd.GeoDataFrame(geo_buildings_sdf.toPandas(), geometry="geometry", crs=cfg.crs)

    # Parks and access points: use buffered boundary so nearby parks are reachable.
    # Apply the same function/linkage filters that load_tables() applies.
    if parks_sites_gdf is not None and parks_access_gdf is not None:
        park_sites_all, park_access_all = parks_sites_gdf, parks_access_gdf
    else:
        db_dir = Path(cfg.output.base_dir) / "database"
        park_sites_all = _filter_parks(gpd.read_parquet(db_dir / "parks_sites.parquet"), cfg)
        park_access_all = _filter_park_access(gpd.read_parquet(db_dir / "parks_access.parquet"), park_sites_all, cfg)

    geo_park_sites_gdf = gpd.sjoin(
        park_sites_all,
        buffered.drop(columns=[c for c in buffered.columns if c not in ("geometry",)]),
        how="inner",
    ).drop(columns=["index_right"], errors="ignore")

    geo_park_access_gdf = gpd.sjoin(
        park_access_all,
        buffered.drop(columns=[c for c in buffered.columns if c not in ("geometry",)]),
        how="inner",
    ).drop(columns=["index_right"], errors="ignore")

    return geo_road_nodes_gdf, geo_road_edges_gdf, geo_park_sites_gdf, geo_park_access_gdf, geo_buildings_gdf


def get_road_graph_distances(
    geo_road_nodes_gdf: gpd.GeoDataFrame,
    geo_road_edges_gdf: gpd.GeoDataFrame,
    geo_park_access_gdf: gpd.GeoDataFrame,
    geo_buildings_gdf: gpd.GeoDataFrame,
) -> tuple:
    """Build road network graph and snap buildings + park accesses to nearest nodes."""
    logger.debug("Generating road graph")

    if "road_edge_length" not in geo_road_edges_gdf.columns or geo_road_edges_gdf["road_edge_length"].isna().any():
        # networkx would silently weight missing lengths as 1 (hop counts)
        raise ValueError(
            "Road edges lack road_edge_length — set columns.road_edge_length, or delete the "
            "database/ cache so it is recomputed from edge geometry"
        )
    geo_graph = ox.graph_from_gdfs(geo_road_nodes_gdf, geo_road_edges_gdf).to_undirected()

    def _snap(gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
        return snap_to_edges(gdf, geo_road_edges_gdf if geo_graph.number_of_nodes() else gdf.iloc[:0])

    return geo_graph, _snap(geo_park_access_gdf), _snap(geo_buildings_gdf)


SNAP_COLUMNS: dict[str, type] = {
    "snap_edge_u": object,
    "snap_edge_v": object,
    "snap_edge_key": object,
    "snap_edge_length": float,
    "snap_pos": float,
    "snap_offset": float,
    "nearest_road_node": object,
    "nearest_road_node_distance": float,
}


def snap_to_edges(gdf: gpd.GeoDataFrame, geo_road_edges_gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Snap points to a position *along* their nearest road edge.

    Snapping to the nearest road *node* instead sends a walk between two
    points on the same long street out to the end of it and back: a home and
    a park gate 200 m and 250 m along a 1 km edge come out 450 m apart rather
    than 50 m, which fails the 300 m criterion for no reason but the spacing
    of the graph's vertices.

    Adds, per row: the edge snapped to (`snap_edge_u`, `snap_edge_v`,
    `snap_edge_key`) and its `snap_edge_length`, the distance `snap_pos` along
    that edge from `snap_edge_u`, and the straight-line `snap_offset` from the
    point to the edge. `nearest_road_node` and `nearest_road_node_distance`
    are kept as the cheaper endpoint and the cost of walking to it.

    `snap_pos` is measured in `road_edge_length` units: where that differs
    from the geometry's own length the position is scaled, so a position and
    a graph weight are never mixed on different scales.
    """
    gdf = gdf.copy()
    if gdf.empty or geo_road_edges_gdf.empty:
        for col, dtype in SNAP_COLUMNS.items():
            fill = None if dtype is object else float("nan")
            gdf[col] = pd.Series([fill] * len(gdf), index=gdf.index, dtype=dtype)
        return gdf

    edges = geo_road_edges_gdf.reset_index()[["u", "v", "key", "road_edge_length", "geometry"]]
    points = gpd.GeoDataFrame(geometry=gdf.geometry.centroid.to_numpy(), index=gdf.index, crs=gdf.crs)
    near = gpd.sjoin_nearest(points, edges, how="left", distance_col="snap_offset")
    near = near[~near.index.duplicated(keep="first")].reindex(gdf.index)

    idx = near["index_right"].to_numpy(dtype="int64")
    lines = edges.geometry.to_numpy()[idx]
    weights = edges["road_edge_length"].to_numpy(dtype=float)[idx]
    geom_length = shapely.length(lines)
    along = shapely.line_locate_point(lines, points.geometry.to_numpy())
    scale = np.where(geom_length > 0, weights / np.where(geom_length > 0, geom_length, 1.0), 1.0)

    gdf["snap_edge_u"] = edges["u"].to_numpy()[idx]
    gdf["snap_edge_v"] = edges["v"].to_numpy()[idx]
    gdf["snap_edge_key"] = edges["key"].to_numpy()[idx]
    gdf["snap_edge_length"] = weights
    gdf["snap_pos"] = np.clip(along * scale, 0.0, weights)
    gdf["snap_offset"] = near["snap_offset"].to_numpy(dtype=float)

    to_u = gdf["snap_offset"] + gdf["snap_pos"]
    to_v = gdf["snap_offset"] + (gdf["snap_edge_length"] - gdf["snap_pos"])
    gdf["nearest_road_node"] = np.where(to_u <= to_v, gdf["snap_edge_u"], gdf["snap_edge_v"])
    gdf["nearest_road_node_distance"] = np.minimum(to_u, to_v)
    return gdf


def _attachments(row) -> list[tuple[object, float]]:
    """The two endpoints of the snapped edge, and the cost of walking to each."""
    return [
        (row.snap_edge_u, row.snap_offset + row.snap_pos),
        (row.snap_edge_v, row.snap_offset + row.snap_edge_length - row.snap_pos),
    ]


def _street(row) -> tuple:
    """A key identifying the snapped edge regardless of which way round it is stored.

    Road data often holds a street as one row per direction. Keying on the
    unordered node pair, the multi-edge key and the length lets two points on
    the same street be recognised as such whichever row each snapped to,
    while genuinely parallel edges between the same two nodes stay distinct.
    """
    u, v = row.snap_edge_u, row.snap_edge_v
    lo, hi = (u, v) if str(u) <= str(v) else (v, u)
    return lo, hi, row.snap_edge_key, round(float(row.snap_edge_length), 6)


def _position_from_low_node(row, low) -> float:
    """`snap_pos` measured from the canonical end of the street, so two rows agree."""
    return float(row.snap_pos if row.snap_edge_u == low else row.snap_edge_length - row.snap_pos)


def get_closest_park_manhattan(
    geo_graph: nx.MultiGraph,
    geo_buildings_gdf: gpd.GeoDataFrame,
    geo_park_access_gdf: gpd.GeoDataFrame,
) -> pd.DataFrame:
    """Network shortest-path distance from each building to its nearest park access point.

    Despite the historical name and output column (`distance_manhattan`, kept
    for compatibility), this is road-network distance weighted by
    road_edge_length, plus the straight-line snap distances of building and
    access point to their nearest road nodes. Computed with a single
    multi-source Dijkstra from a virtual source linked to every access node
    (weighted by its snap distance), which equals the minimum over all access
    points. Unreachable buildings get None.
    """
    logger.debug(f"Computing park distances for {len(geo_buildings_gdf)} buildings, {len(geo_park_access_gdf)} access points")

    # per road node: the cheapest access point to reach it from, over both
    # endpoints of every access point's snapped edge
    valid_access = geo_park_access_gdf[geo_park_access_gdf["snap_edge_u"].notna()]
    best_access: dict[object, tuple[float, object]] = {}
    for access in valid_access.itertuples():
        for node, cost in _attachments(access):
            current = best_access.get(node)
            if current is None or cost < current[0]:
                best_access[node] = (cost, access.park_id)

    source = object()  # virtual node, cannot collide with road node ids
    graph = nx.Graph()
    for u, v, w in geo_graph.edges(data="road_edge_length"):
        if not graph.has_edge(u, v) or w < graph[u][v]["w"]:
            graph.add_edge(u, v, w=w)
    for node, (cost, _park_id) in best_access.items():
        graph.add_edge(source, node, w=cost)

    dist, paths = (
        nx.single_source_dijkstra(graph, source, weight="w") if best_access else ({}, {})
    )

    # access points indexed by the street they sit on, so a building sharing
    # that street can walk straight to one instead of out via an endpoint
    access_by_street: dict[tuple, list[tuple[float, float, object]]] = defaultdict(list)
    for access in valid_access.itertuples():
        street = _street(access)
        access_by_street[street].append(
            (_position_from_low_node(access, street[0]), float(access.snap_offset), access.park_id)
        )

    if geo_buildings_gdf.empty:
        return pd.DataFrame({
            "building_id": pd.Series(dtype=geo_buildings_gdf["building_id"].dtype),
            "closest_park_access_id": pd.Series(dtype=object),
            "distance_manhattan": pd.Series(dtype=float),
        })

    distances = []
    for building in geo_buildings_gdf.itertuples():
        best_distance, best_park = float("inf"), None
        if building.snap_edge_u is not None and not pd.isna(building.snap_edge_length):
            for node, cost in _attachments(building):
                if node in dist:
                    candidate = dist[node] + cost
                    if candidate < best_distance:
                        # paths[node][1] is the access node the walk starts from
                        best_distance, best_park = candidate, best_access[paths[node][1]][1]
            street = _street(building)
            position = _position_from_low_node(building, street[0])
            for access_position, access_offset, park_id in access_by_street.get(street, ()):
                candidate = building.snap_offset + access_offset + abs(position - access_position)
                if candidate < best_distance:
                    best_distance, best_park = candidate, park_id
        if best_park is None:
            distances.append((building.building_id, None, None))
        else:
            distances.append((building.building_id, best_park, round(best_distance, 1)))

    return pd.DataFrame(distances, columns=["building_id", "closest_park_access_id", "distance_manhattan"])


def get_closest_park_euclidean(
    geo_buildings_gdf: gpd.GeoDataFrame,
    geo_park_sites_gdf: gpd.GeoDataFrame,
) -> pd.DataFrame:
    """Euclidean (straight-line) distance from each building to nearest park site polygon."""
    if geo_park_sites_gdf.empty or geo_buildings_gdf.empty:
        return pd.DataFrame({
            "building_id": geo_buildings_gdf["building_id"],
            "closest_park_site_id": None,
            "distance_euclidean": float("nan"),
        })
    result = gpd.sjoin_nearest(
        geo_buildings_gdf[["building_id", "geometry"]],
        geo_park_sites_gdf[["park_id", "geometry"]],
        distance_col="distance_euclidean",
    )
    result["distance_euclidean"] = result["distance_euclidean"].round(1)
    # sjoin_nearest returns one row per tied nearest park — keep one per building
    result = result.drop_duplicates(subset="building_id")
    return result[["building_id", "park_id", "distance_euclidean"]].rename(columns={"park_id": "closest_park_site_id"})


def get_closest_park(
    sedona: SparkSession,
    geo_graph: nx.MultiGraph,
    geo_buildings_gdf: gpd.GeoDataFrame,
    geo_park_access_gdf: gpd.GeoDataFrame,
    geo_park_sites_gdf: gpd.GeoDataFrame,
) -> pd.DataFrame:
    """Combine network and Euclidean nearest-park distances into one row per building.

    Every building is kept: with no reachable park (or none within the search
    buffer) its distances are null.
    """
    manhattan_df = get_closest_park_manhattan(geo_graph, geo_buildings_gdf, geo_park_access_gdf)
    euclidean_df = get_closest_park_euclidean(geo_buildings_gdf, geo_park_sites_gdf)
    return pd.merge(manhattan_df, euclidean_df, on="building_id", how="left")


def process_geo_code(
    sedona: SparkSession,
    geo_level: str,
    geo_code: str,
    sub_geo_level: str,
    road_nodes_gdf: gpd.GeoDataFrame,
    road_edges_gdf: gpd.GeoDataFrame,
    cfg: VerdanceConfig,
    output_dir: Path,
    overwrite: bool = True,
    parks_sites_gdf: gpd.GeoDataFrame | None = None,
    parks_access_gdf: gpd.GeoDataFrame | None = None,
) -> pd.DataFrame | None:
    """Compute T300 (distance from each building to its nearest park) for one geo_code.

    Writes `T300_<geo_code>.csv` with columns building_id,
    closest_park_access_id, distance_manhattan (network distance),
    closest_park_site_id, distance_euclidean, <sub_geo_level>. Returns the
    DataFrame, the cached CSV when overwrite is False, or None on error.
    """
    start_time = time.time()
    logger.info(f"T300: processing {geo_code}")

    out_path = output_dir / f"T300_{geo_code}.csv"

    if out_path.exists() and not overwrite:
        return pd.read_csv(out_path)

    try:
        geo_boundary_sdf = get_geometries(sedona, geo_level, geo_code, dissolve=True)
        geo_boundary_gdf = gpd.GeoDataFrame(geo_boundary_sdf.toPandas(), geometry="geometry", crs=cfg.crs)

        geo_road_nodes_gdf, geo_road_edges_gdf, geo_park_sites_gdf, geo_park_access_gdf, geo_buildings_gdf = filter_features(
            sedona, geo_level, geo_code, road_nodes_gdf, road_edges_gdf, geo_boundary_gdf, cfg,
            parks_sites_gdf=parks_sites_gdf, parks_access_gdf=parks_access_gdf,
        )
        geo_graph, geo_park_access_gdf, geo_buildings_gdf = get_road_graph_distances(
            geo_road_nodes_gdf, geo_road_edges_gdf, geo_park_access_gdf, geo_buildings_gdf
        )
        geo_park_distance_df = get_closest_park(
            sedona, geo_graph, geo_buildings_gdf, geo_park_access_gdf, geo_park_sites_gdf
        )
        # Overlay lookup so the assignment always matches the one Merge aggregates by
        buildings_with_level = sedona.sql(
            f"""
            SELECT building_id, {sub_geo_level}
            FROM boundaries_buildings_overlay
            WHERE {geo_level} = {sql_str(geo_code)}
            """
        ).toPandas()
        # ids may be numeric in file-backed sources while views return strings
        buildings_with_level["building_id"] = buildings_with_level["building_id"].astype(str)
        geo_park_distance_df = geo_park_distance_df.assign(building_id=geo_park_distance_df["building_id"].astype(str))
        geo_park_distance_df = geo_park_distance_df.merge(buildings_with_level, on="building_id", how="left")

        write_csv_atomic(geo_park_distance_df, out_path)

        end_time = time.time()
        logger.info(f"T300: {geo_code} — {len(geo_park_distance_df)} records in {end_time - start_time:.2f}s")
        return geo_park_distance_df

    except Exception:
        logger.exception(f"T300: error processing {geo_code}")
        return None
    finally:
        drop_geo_views(sedona, geo_code)
