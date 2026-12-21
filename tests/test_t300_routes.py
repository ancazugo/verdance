"""Plan item 3: a walk that was established, a walk that was not, and why.

The reported "walk" is a network route between two straight-line approaches —
footprint to the nearest way, and that way to the park entrance. Those
approaches cross whatever lies between them, fence or railway or river, so past
`max_snap_distance` they are a guess rather than a route. Measured before this
change, with no limit at all, on the probe fixtures below:

    fenced park, entrance 80 m inside the boundary   -> 150.0 m, meets_300 True
    river with one bridge                            -> 1700.0 m  (correct)
    island with its own park                         -> 320.0 m   (correct)
    no park access anywhere in range                 -> None, no reason

Two of those four were already right and are pinned here as regressions. The
other two are the work: a building with no walking distance now says which of
four things stopped it, and a straight line too long to be walked is refused
instead of counted.
"""

import geopandas as gpd
import pandas as pd
import pytest
from loguru import logger
from shapely.geometry import LineString, Point

from verdance.pipeline import _derive_road_nodes
from verdance.t300 import (
    ACCESS_OFF_NETWORK,
    BUILDING_OFF_NETWORK,
    NO_ACCESS_IN_RANGE,
    NO_ROUTE,
    ROUTED,
    _log_route_statuses,
    get_closest_park_manhattan,
    get_road_graph_distances,
)

CRS = "EPSG:27700"


@pytest.fixture
def warnings_during():
    from contextlib import contextmanager

    @contextmanager
    def _collect():
        captured: list[str] = []
        sink = logger.add(captured.append, level="WARNING", format="{message}")
        try:
            yield captured
        finally:
            logger.remove(sink)

    return _collect


def _network(lines, lengths=None):
    """Canonical edges/nodes for a set of street centrelines."""
    edges = gpd.GeoDataFrame(geometry=list(lines), crs=CRS)
    edges["road_edge_length"] = lengths or [line.length for line in lines]
    edges, nodes = _derive_road_nodes(edges)
    edges = edges.rename(columns={"road_edge_start": "u", "road_edge_end": "v"})
    edges["key"] = edges.groupby(["u", "v"]).cumcount()
    edges = edges.set_index(["u", "v", "key"])
    nodes = nodes.set_index("road_node_id")
    nodes["x"], nodes["y"] = nodes.geometry.x, nodes.geometry.y
    return nodes, edges


def _buildings(points):
    return gpd.GeoDataFrame(
        {"building_id": [f"B{i}" for i in range(len(points))]},
        geometry=[Point(p) for p in points], crs=CRS,
    )


def _access(points, names=None):
    """Park access points. `names` labels them, since `closest_park_access_id` is this id."""
    ids = list(names) if names else [f"A{i}" for i in range(len(points))]
    return gpd.GeoDataFrame(
        {"park_id": ids, "park_access_ref": ids},
        geometry=[Point(p) for p in points], crs=CRS,
    )


def _route(nodes, edges, buildings, access, max_snap_distance=100.0):
    graph, access, buildings = get_road_graph_distances(nodes, edges, access, buildings)
    return get_closest_park_manhattan(graph, buildings, access, max_snap_distance).set_index("building_id")


# ------------------------------------------------- the acceptance's four cases


def test_a_fenced_park_is_not_walked_into_through_the_fence():
    """An entrance 80 m inside the boundary is a straight line across a fence.

    Measured before the limit: 20 m off the house's street + 50 m along it + 80 m
    through the park boundary = **150 m**, so the building passed the 300 m
    criterion on a park it has no mapped way into. With the approach bounded, the
    entrance is not attached to the network at all and the reason is published.
    """
    nodes, edges = _network([LineString([(0, 0), (1000, 0)])])
    buildings = _buildings([(200, 20)])
    access = _access([(250, -80)])  # the park's interior point, no gate on the street

    lax = _route(nodes, edges, buildings, access, max_snap_distance=0)
    assert lax.loc["B0", "distance_manhattan"] == pytest.approx(150.0, abs=0.1), "the old behaviour"

    got = _route(nodes, edges, buildings, access, max_snap_distance=50.0)
    assert got.loc["B0", "distance_manhattan"] is None
    assert got.loc["B0", "route_status"] == ACCESS_OFF_NETWORK
    assert got.loc["B0", "building_snap_distance"] == pytest.approx(20.0, abs=0.1)


def test_a_river_with_one_bridge_is_crossed_at_the_bridge():
    """A gate 100 m away as the crow flies, 1.7 km away on foot. Already correct; pinned."""
    nodes, edges = _network([
        LineString([(0, 100), (900, 100)]), LineString([(900, 100), (1000, 100)]),
        LineString([(0, 0), (900, 0)]), LineString([(900, 0), (1000, 0)]),
        LineString([(900, 100), (900, 0)]),  # the only bridge
    ])
    buildings = _buildings([(100, 100)])
    access = _access([(100, 0)])

    got = _route(nodes, edges, buildings, access)
    assert got.loc["B0", "route_status"] == ROUTED
    assert got.loc["B0", "distance_manhattan"] == pytest.approx(1700.0, abs=0.1)
    assert got.loc["B0", "distance_manhattan"] > 300, "a straight line across the river would pass"


def test_an_island_reaches_its_own_park_and_not_the_mainlands():
    """A genuinely disconnected network is kept, not bridged. Already correct; pinned.

    The multi-source Dijkstra starts from a virtual node joined to *every*
    entrance, mainland ones included, so this is the case that would break if
    the components were merged or the search were seeded from one of them.
    """
    nodes, edges = _network([
        LineString([(0, 0), (500, 0)]),         # mainland street
        LineString([(2000, 0), (2500, 0)]),     # island street, no link to it
    ])
    buildings = _buildings([(100, 10), (2100, 10)])
    access = _access([(400, 10), (2400, 10)], names=["mainland", "island"])

    got = _route(nodes, edges, buildings, access)
    assert got.loc["B0", "closest_park_access_id"] == "mainland"
    assert got.loc["B1", "closest_park_access_id"] == "island"
    assert got.loc["B0", "distance_manhattan"] == pytest.approx(320.0, abs=0.1)
    assert got.loc["B1", "distance_manhattan"] == pytest.approx(320.0, abs=0.1)


def test_an_island_with_no_park_says_no_route_not_no_park():
    """Both ends are on a network; the network does not join them. That is the finding."""
    nodes, edges = _network([
        LineString([(0, 0), (500, 0)]),
        LineString([(2000, 0), (2500, 0)]),
    ])
    buildings = _buildings([(2100, 10)])     # on the island
    access = _access([(400, 10)])            # the only park is on the mainland

    got = _route(nodes, edges, buildings, access)
    assert got.loc["B0", "route_status"] == NO_ROUTE
    assert got.loc["B0", "distance_manhattan"] is None
    # The footprint itself attached fine — blaming it would point at the wrong thing
    assert got.loc["B0", "building_snap_distance"] == pytest.approx(10.0, abs=0.1)


# ------------------------------- a missing entrance vs a verified long walk


def test_a_verified_long_walk_is_not_a_missing_entrance():
    """The acceptance's last clause. Both have no `meets_300`; they are not the same finding."""
    nodes, edges = _network([LineString([(0, 0), (1000, 0)])])

    far = _route(nodes, edges, _buildings([(50, 5)]), _access([(950, 5)]))
    assert far.loc["B0", "route_status"] == ROUTED
    assert far.loc["B0", "distance_manhattan"] == pytest.approx(910.0, abs=0.1)

    missing = _route(nodes, edges, _buildings([(50, 5)]), _access([]))
    assert missing.loc["B0", "route_status"] == NO_ACCESS_IN_RANGE
    assert missing.loc["B0", "distance_manhattan"] is None


@pytest.mark.parametrize(
    "building,access,expected",
    [
        ((50, 5), [], NO_ACCESS_IN_RANGE),       # nothing to walk to
        ((50, 400), [(950, 5)], BUILDING_OFF_NETWORK),  # the footprint is nowhere near a way
        ((50, 5), [(950, 400)], ACCESS_OFF_NETWORK),    # the entrance is not on the network
    ],
)
def test_each_cause_of_a_missing_walk_is_named(building, access, expected):
    """Four causes used to collapse into one null, and they are not the same question."""
    nodes, edges = _network([LineString([(0, 0), (1000, 0)])])
    got = _route(nodes, edges, _buildings([building]), _access(access))
    assert got.loc["B0", "route_status"] == expected
    assert got.loc["B0", "distance_manhattan"] is None


def test_a_region_wide_cause_outranks_an_off_network_footprint():
    """With no park in range, "nowhere to walk to" is the finding, not "this house is remote"."""
    nodes, edges = _network([LineString([(0, 0), (1000, 0)])])
    got = _route(nodes, edges, _buildings([(50, 400)]), _access([]))
    assert got.loc["B0", "route_status"] == NO_ACCESS_IN_RANGE


# ------------------------------------------------- what every route publishes


def test_a_routed_building_publishes_both_snap_distances():
    """How much of the reported walk was a straight line, at each end."""
    nodes, edges = _network([LineString([(0, 0), (1000, 0)])])
    got = _route(nodes, edges, _buildings([(200, 12)]), _access([(250, -7)]))

    assert got.loc["B0", "route_status"] == ROUTED
    assert got.loc["B0", "building_snap_distance"] == pytest.approx(12.0, abs=0.1)
    assert got.loc["B0", "park_access_snap_distance"] == pytest.approx(7.0, abs=0.1)
    # 12 off the street + 50 along it + 7 off the far end
    assert got.loc["B0", "distance_manhattan"] == pytest.approx(69.0, abs=0.1)


def test_the_published_snap_distance_belongs_to_the_entrance_actually_used():
    """Not the nearest entrance: the one on the shortest walk."""
    nodes, edges = _network([LineString([(0, 0), (1000, 0)])])
    buildings = _buildings([(200, 5)])
    # A0 is nearer the street but far along it; A1 is set further back but adjacent
    access = _access([(900, 1), (210, 40)], names=["far", "near"])
    got = _route(nodes, edges, buildings, access)

    assert got.loc["B0", "closest_park_access_id"] == "near"
    assert got.loc["B0", "park_access_snap_distance"] == pytest.approx(40.0, abs=0.1)


def test_zero_lifts_the_limit_rather_than_refusing_everything():
    """`0` has to mean "no limit": read as a distance it would reject every point."""
    nodes, edges = _network([LineString([(0, 0), (1000, 0)])])
    got = _route(nodes, edges, _buildings([(200, 300)]), _access([(250, -300)]), max_snap_distance=0)
    assert got.loc["B0", "route_status"] == ROUTED


def test_no_buildings_still_returns_the_route_columns():
    """An empty region must not change the CSV's schema."""
    nodes, edges = _network([LineString([(0, 0), (1000, 0)])])
    got = _route(nodes, edges, _buildings([]), _access([(250, 5)]))
    assert list(got.reset_index().columns) == [
        "building_id", "closest_park_access_id", "distance_manhattan",
        "route_status", "building_snap_distance", "park_access_snap_distance",
        "park_access_evidence",
    ]


def test_the_region_summary_names_the_causes_once(warnings_during):
    """One line per region: a city with no mapped ways must not log 40 000 warnings."""
    df = pd.DataFrame({"route_status": [ROUTED, ROUTED, NO_ROUTE, BUILDING_OFF_NETWORK]})
    with warnings_during() as captured:
        counts = _log_route_statuses("D1", df, 100.0)

    assert counts == {ROUTED: 2, NO_ACCESS_IN_RANGE: 0, BUILDING_OFF_NETWORK: 1,
                      ACCESS_OFF_NETWORK: 0, NO_ROUTE: 1}
    assert len(captured) == 1
    assert "2 of 4 buildings have no walking distance" in captured[0]


def test_a_fully_routed_region_is_silent(warnings_during):
    with warnings_during() as captured:
        _log_route_statuses("D1", pd.DataFrame({"route_status": [ROUTED, ROUTED]}), 100.0)
    assert captured == []
