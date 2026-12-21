"""Plan item 3's second bullet: what the "300" was measured against.

A pass rate for the 300 m criterion depends on what was allowed to be a park and
on what was allowed to be a way into it, and the output said neither. The tier
that matters most is the last resort: a park with no mapped gate and no path
across its boundary is given a point in its own middle, and a walk "to" that
point ends by crossing the boundary wherever the straight line falls. Before
this, that was indistinguishable from a walk to a surveyed gate.
"""

import geopandas as gpd
import pytest
from loguru import logger
from shapely.geometry import LineString, Point, box

from verdance.config.schema import ColumnMapping, DataPaths, OSMConfig, OutputPaths, VerdanceConfig
from verdance.merge import DISTANCE_LABELS, distance_labels
from verdance.osm import derive_park_access_points
from verdance.pipeline import _filter_park_access, _filter_parks, park_eligibility
from verdance.t300 import get_closest_park_manhattan, get_road_graph_distances
from verdance.utils.run_status import (
    INTERIOR_POINT,
    MAPPED_ENTRANCE,
    PATH_CROSSING,
    SUPPLIED_ACCESS,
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


def _cfg(**kwargs):
    kwargs.setdefault("data", DataPaths(
        buildings="b", parks_sites="p", parks_access="pa", roads="r", census_boundaries="c",
    ))
    kwargs.setdefault("columns", ColumnMapping(geo_levels=["district"]))
    return VerdanceConfig(
        study_area_name="t", crs=CRS, output=OutputPaths(base_dir="/tmp/x"), **kwargs,
    )


# ------------------------------------------------- how each access point arose


def _parks(boxes, ids=None):
    ids = ids or [f"P{i}" for i in range(len(boxes))]
    return gpd.GeoDataFrame({"park_id": ids}, geometry=[box(*b) for b in boxes], crs=CRS)


def _edges(lines):
    return gpd.GeoDataFrame(geometry=list(lines), crs=CRS)


def test_a_park_with_no_gate_and_no_path_is_marked_as_a_guess(warnings_during, monkeypatch):
    """The fenced park. Its "entrance" is a point in its middle, and it says so."""
    monkeypatch.setattr("verdance.osm._fetch_entrance_nodes", lambda *a, **k: None)
    parks = _parks([(0, 0, 100, 100)])
    # The only street runs well clear of the park, so nothing crosses its boundary
    with warnings_during() as captured:
        access = derive_park_access_points(parks, _edges([LineString([(0, 500), (200, 500)])]), None, CRS)

    assert list(access["access_evidence"]) == [INTERIOR_POINT]
    assert access.geometry.iloc[0].within(parks.geometry.iloc[0]), "the stand-in is inside the park"
    assert any("no mapped entrance" in m for m in captured), captured


def test_a_boundary_crossed_by_a_path_is_marked_as_inferred(monkeypatch):
    """A way in is likely, but nobody mapped it as one."""
    monkeypatch.setattr("verdance.osm._fetch_entrance_nodes", lambda *a, **k: None)
    parks = _parks([(0, 0, 100, 100)])
    access = derive_park_access_points(parks, _edges([LineString([(-50, 50), (150, 50)])]), None, CRS)

    assert set(access["access_evidence"]) == {PATH_CROSSING}
    assert len(access) == 2, "the path crosses the boundary twice"


def test_a_mapped_gate_outranks_a_path_crossing(monkeypatch):
    """Someone surveyed a way in; that is better evidence than a line crossing a line."""
    gate = gpd.GeoDataFrame(geometry=[Point(0, 50)], crs=CRS)
    monkeypatch.setattr("verdance.osm._fetch_entrance_nodes", lambda *a, **k: gate)
    parks = _parks([(0, 0, 100, 100)])
    access = derive_park_access_points(parks, _edges([LineString([(-50, 50), (150, 50)])]), None, CRS)

    assert list(access["access_evidence"]) == [MAPPED_ENTRANCE]
    assert access.geometry.iloc[0].equals(Point(0, 50))


def test_each_park_is_judged_on_its_own_evidence(monkeypatch):
    """One park's gate must not vouch for another's."""
    gate = gpd.GeoDataFrame(geometry=[Point(0, 50)], crs=CRS)
    monkeypatch.setattr("verdance.osm._fetch_entrance_nodes", lambda *a, **k: gate)
    parks = _parks([(0, 0, 100, 100), (500, 0, 600, 100)], ids=["gated", "fenced"])
    access = derive_park_access_points(parks, _edges([LineString([(0, 900), (10, 900)])]), None, CRS)

    by_park = dict(zip(access["park_access_ref"], access["access_evidence"]))
    assert by_park == {"gated": MAPPED_ENTRANCE, "fenced": INTERIOR_POINT}


def test_a_studys_own_access_file_is_recorded_as_supplied():
    """Not as a mapped entrance: claiming evidence verdance did not gather is the fault."""
    from verdance.utils.run_status import ACCESS_EVIDENCE

    assert SUPPLIED_ACCESS in ACCESS_EVIDENCE
    assert SUPPLIED_ACCESS not in (MAPPED_ENTRANCE, PATH_CROSSING, INTERIOR_POINT)


# -------------------------------------- the evidence reaches the building row


def _network():
    from verdance.pipeline import _derive_road_nodes

    edges = gpd.GeoDataFrame(geometry=[LineString([(0, 0), (1000, 0)])], crs=CRS)
    edges["road_edge_length"] = [1000.0]
    edges, nodes = _derive_road_nodes(edges)
    edges = edges.rename(columns={"road_edge_start": "u", "road_edge_end": "v"})
    edges["key"] = edges.groupby(["u", "v"]).cumcount()
    edges = edges.set_index(["u", "v", "key"])
    nodes = nodes.set_index("road_node_id")
    nodes["x"], nodes["y"] = nodes.geometry.x, nodes.geometry.y
    return nodes, edges


def test_the_building_row_says_what_its_nearest_entrance_was():
    """A 90 m walk to a surveyed gate and a 90 m walk to a guess are not the same number."""
    nodes, edges = _network()
    buildings = gpd.GeoDataFrame({"building_id": ["B0"]}, geometry=[Point(200, 10)], crs=CRS)
    access = gpd.GeoDataFrame(
        {"park_id": ["gate"], "park_access_ref": ["P"], "access_evidence": [MAPPED_ENTRANCE]},
        geometry=[Point(250, 10)], crs=CRS,
    )
    graph, access, buildings = get_road_graph_distances(nodes, edges, access, buildings)
    got = get_closest_park_manhattan(graph, buildings, access).set_index("building_id")

    assert got.loc["B0", "park_access_evidence"] == MAPPED_ENTRANCE


def test_the_evidence_follows_the_entrance_actually_used():
    """Not the nearest entrance, and not the first: the one on the shortest walk.

    The two candidates are found by different parts of the search, which is what
    makes this worth asserting. Walking out to the street's end reaches the
    mapped gate at 510 m, and that is what the network search settles on; the
    guess 10 m further along the same street is 20 m away and wins. Published
    evidence has to follow the second, and a fixture where both searches happen
    to land on the same access point cannot tell.
    """
    nodes, edges = _network()
    buildings = gpd.GeoDataFrame({"building_id": ["B0"]}, geometry=[Point(500, 5)], crs=CRS)
    access = gpd.GeoDataFrame(
        {"park_id": ["end_gate", "near_guess"], "park_access_ref": ["P1", "P2"],
         "access_evidence": [MAPPED_ENTRANCE, INTERIOR_POINT]},
        geometry=[Point(0, 5), Point(510, 5)], crs=CRS,
    )
    graph, access, buildings = get_road_graph_distances(nodes, edges, access, buildings)
    got = get_closest_park_manhattan(graph, buildings, access).set_index("building_id")

    assert got.loc["B0", "closest_park_access_id"] == "near_guess"
    assert got.loc["B0", "distance_manhattan"] == pytest.approx(20.0, abs=0.1)
    assert got.loc["B0", "park_access_evidence"] == INTERIOR_POINT


def test_an_unrouted_building_has_no_entrance_evidence():
    nodes, edges = _network()
    buildings = gpd.GeoDataFrame({"building_id": ["B0"]}, geometry=[Point(200, 5)], crs=CRS)
    access = gpd.GeoDataFrame(
        {"park_id": [], "park_access_ref": [], "access_evidence": []}, geometry=[], crs=CRS,
    )
    graph, access, buildings = get_road_graph_distances(nodes, edges, access, buildings)
    got = get_closest_park_manhattan(graph, buildings, access).set_index("building_id")

    assert got.loc["B0", "park_access_evidence"] is None


# ------------------------------------------- an entrance to an excluded park


def test_an_entrance_linked_to_an_excluded_park_is_dropped_with_it():
    """The acceptance case. A 0.25 ha park excluded by the area criterion takes its gate."""
    parks = gpd.GeoDataFrame(
        {"park_id": ["small", "big"]},
        geometry=[box(0, 0, 50, 50), box(200, 0, 300, 100)], crs=CRS,  # 0.25 ha, 1 ha
    )
    access = gpd.GeoDataFrame(
        {"park_id": ["small_acc0", "big_acc0"], "park_access_ref": ["small", "big"],
         "access_evidence": [MAPPED_ENTRANCE, MAPPED_ENTRANCE]},
        geometry=[Point(0, 25), Point(200, 50)], crs=CRS,
    )
    cfg = _cfg(park_min_area_ha=0.5)

    kept_parks = _filter_parks(parks, cfg)
    assert list(kept_parks["park_id"]) == ["big"]
    assert list(_filter_park_access(access, kept_parks, cfg)["park_id"]) == ["big_acc0"]


def test_an_unlinked_access_file_cannot_be_filtered_and_says_so(warnings_during):
    """Without `park_access_ref_col`, a walk can still reach an excluded park."""
    parks = gpd.GeoDataFrame({"park_id": ["big"]}, geometry=[box(200, 0, 300, 100)], crs=CRS)
    access = gpd.GeoDataFrame({"park_id": ["a0"]}, geometry=[Point(0, 25)], crs=CRS)

    with warnings_during() as captured:
        out = _filter_park_access(access, parks, _cfg(park_min_area_ha=0.5))
    assert len(out) == 1, "nothing can be filtered, so nothing is"
    assert any("may reach excluded parks" in m for m in captured), captured


def test_a_qualifying_park_keeps_the_area_that_qualified_it():
    """The criterion is checkable from the output, not taken on trust."""
    parks = gpd.GeoDataFrame({"park_id": ["big"]}, geometry=[box(200, 0, 300, 100)], crs=CRS)
    out = _filter_parks(parks, _cfg(park_min_area_ha=0.5))
    assert out.loc[0, "park_area_m2"] == pytest.approx(10_000.0)


def test_a_study_can_name_several_locally_qualifying_space_types():
    """What counts as public green space differs between cities, so it takes a list."""
    parks = gpd.GeoDataFrame(
        {"park_id": ["a", "b", "c"], "kind": ["park", "plaza", "golf_course"]},
        geometry=[box(0, 0, 100, 100)] * 3, crs=CRS,
    )
    cfg = _cfg(columns=ColumnMapping(
        geo_levels=["district"], park_function_col="kind", park_function_value=["park", "plaza"],
    ))
    assert list(_filter_parks(parks, cfg)["park_id"]) == ["a", "b"]


# ---------------------------------------------- what the run says it measured


def test_park_eligibility_records_the_criteria_actually_applied():
    cfg = _cfg(
        park_min_area_ha=0.5,
        columns=ColumnMapping(geo_levels=["district"], park_function_col="kind",
                              park_function_value=["park", "plaza"]),
    )
    record = park_eligibility(cfg)
    assert record["area_criterion_ha"] == 0.5
    assert record["qualifying_values"] == ["park", "plaza"]
    assert record["qualifying_column"] == "kind"
    assert record["quality_assessed"] is False
    assert "not inspected by verdance" in record["public_access_evidence"]


def test_park_eligibility_says_when_no_criterion_was_applied():
    """"Every polygon counted" is itself a finding and must not read as a missing field."""
    record = park_eligibility(_cfg())
    assert record["area_criterion_ha"] is None
    assert record["qualifying_values"] is None


def test_park_eligibility_names_the_osm_access_tag_as_its_public_access_evidence():
    cfg = _cfg(data=DataPaths(buildings="b", parks_sites="osm", parks_access="osm", roads="r",
                              census_boundaries="c"))
    assert park_eligibility(cfg)["public_access_evidence"] == "osm access tag"

    lax = _cfg(
        data=DataPaths(buildings="b", parks_sites="osm", parks_access="osm", roads="r",
                       census_boundaries="c"),
        osm=OSMConfig(exclude_private=False),
    )
    assert "private spaces kept" in park_eligibility(lax)["public_access_evidence"]


def test_each_published_distance_carries_what_it_is_a_distance_between():
    """`distance_manhattan` is a network route, and the name has said otherwise for years."""
    labels = distance_labels(["building_id", "distance_euclidean", "park_distance_manhattan", "canopy_cover"])

    assert set(labels) == {"distance_euclidean", "park_distance_manhattan"}
    assert "not a Manhattan distance" in labels["park_distance_manhattan"]
    assert "Not a walk" in labels["distance_euclidean"]
    assert set(DISTANCE_LABELS) == {"distance_euclidean", "distance_manhattan"}


def test_a_table_with_no_distance_columns_gets_no_labels():
    assert distance_labels(["building_id", "canopy_cover"]) == {}
