"""What can block a view, and what counts as a home.

A use filter excludes a building from the *study*; it was also excluding it from
the *world*. Measured on a probe fixture: in a residential-only run the obstacle
set Visibility loaded was `['house']` — a 20 m warehouse and a 12 m building
whose use was never recorded simply did not exist, so every sightline through
them was clear and `visible_trees` equalled the unobstructed count.

Footprints the filter excludes are now kept as `excluded_buildings.parquet` and
loaded as obstacles. They carry no overlay row, which is what keeps them
obstacles and never observers: no façade points, no output row, and no place in
any denominator.
"""

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import LineString, Point, box

from verdance.config.schema import ColumnMapping, DataPaths, OutputPaths, VerdanceConfig
from verdance.pipeline import _setup_parquet_files, all_buildings

CRS = "EPSG:32618"

# house and tower are homes; the warehouse stands between them and the trees
HOUSE = box(10, 10, 20, 20)
TOWER = box(10, 30, 20, 40)
WAREHOUSE = box(30, 0, 35, 60)
UNRECORDED = box(70, 70, 80, 80)


def _inputs(tmp_path, *, use_filter=True, heights=(12.0, 33.0, 20.0, 9.0)):
    """A real input set for `_setup_parquet_files`, with four buildings and three trees."""
    gpd.GeoDataFrame({"district": ["D1"]}, geometry=[box(0, 0, 100, 100)], crs=CRS) \
        .to_parquet(tmp_path / "census.parquet")
    gpd.GeoDataFrame(
        {
            "id": ["house", "tower", "warehouse", "unrecorded"],
            "use": ["residential", "residential", "industrial", None],
            "height": list(heights),
        },
        geometry=[HOUSE, TOWER, WAREHOUSE, UNRECORDED], crs=CRS,
    ).to_parquet(tmp_path / "buildings.parquet")
    gpd.GeoDataFrame(
        {"tree_id": [1, 2, 3], "tree_height": [10.0, 10.0, 10.0], "tree_area": [50.0, 50.0, 50.0]},
        geometry=[Point(50, 25).buffer(4), Point(52, 30).buffer(4), Point(54, 35).buffer(4)], crs=CRS,
    ).to_parquet(tmp_path / "trees.parquet")
    gpd.GeoDataFrame({"id": ["p1"]}, geometry=[box(80, 80, 95, 95)], crs=CRS) \
        .to_parquet(tmp_path / "parks.parquet")
    gpd.GeoDataFrame({"id": ["p1"]}, geometry=[Point(80, 80)], crs=CRS) \
        .to_parquet(tmp_path / "access.parquet")
    gpd.GeoDataFrame(geometry=[LineString([(0, 0), (100, 100)])], crs=CRS) \
        .to_parquet(tmp_path / "roads.parquet")

    columns = dict(geo_levels=["district"], building_id="id", park_id="id", building_height_col="height",
                   tree_height_col="tree_height", tree_area_col="tree_area", tree_id_col="tree_id")
    if use_filter:
        columns |= dict(building_use_col="use", building_use_value="residential")
    return VerdanceConfig(
        study_area_name="t", crs=CRS,
        data=DataPaths(
            buildings=str(tmp_path / "buildings.parquet"),
            parks_sites=str(tmp_path / "parks.parquet"),
            parks_access=str(tmp_path / "access.parquet"),
            roads=str(tmp_path / "roads.parquet"),
            census_boundaries=str(tmp_path / "census.parquet"),
            trees_dir=str(tmp_path / "trees.parquet"),
        ),
        columns=ColumnMapping(**columns),
        output=OutputPaths(base_dir=str(tmp_path / "out")),
        context_buffer=0,
    )


def _build(cfg):
    db_dir = Path(cfg.output.base_dir) / "database"
    db_dir.mkdir(parents=True, exist_ok=True)
    _setup_parquet_files(cfg, db_dir)
    return db_dir


from pathlib import Path  # noqa: E402


# --- what the cache keeps ------------------------------------------------------


def test_a_building_excluded_by_use_is_still_an_obstacle(tmp_path):
    cfg = _inputs(tmp_path)
    db_dir = _build(cfg)

    eligible = gpd.read_parquet(db_dir / "buildings.parquet")["building_id"].tolist()
    assert sorted(eligible) == ["house", "tower"], "the study is still residential-only"

    obstacles = sorted(all_buildings(cfg)["building_id"].tolist())
    assert obstacles == ["house", "tower", "unrecorded", "warehouse"]


def test_a_building_with_no_recorded_use_is_kept_as_a_possible_obstruction(tmp_path):
    db_dir = _build(_inputs(tmp_path))
    excluded = gpd.read_parquet(db_dir / "excluded_buildings.parquet")
    assert sorted(excluded["building_id"]) == ["unrecorded", "warehouse"]
    # and it kept its height, or it would obstruct nothing
    assert excluded.set_index("building_id").loc["unrecorded", "building_height"] == 9.0


def test_an_excluded_building_never_enters_the_study(tmp_path):
    """No overlay row: no observer, no output row, no denominator."""
    db_dir = _build(_inputs(tmp_path))
    overlay = pd.read_parquet(db_dir / "census_buildings_overlay.parquet")
    assert sorted(overlay["building_id"]) == ["house", "tower"]


def test_without_a_use_filter_there_is_no_separate_obstacle_layer(tmp_path):
    cfg = _inputs(tmp_path, use_filter=False)
    db_dir = _build(cfg)
    assert not (db_dir / "excluded_buildings.parquet").exists()
    assert len(all_buildings(cfg)) == 4, "every footprint is eligible, so every one is in buildings.parquet"


def test_a_rebuild_without_a_filter_leaves_no_stale_obstacle_layer(tmp_path):
    db_dir = _build(_inputs(tmp_path))
    assert (db_dir / "excluded_buildings.parquet").exists()

    _setup_parquet_files(_inputs(tmp_path, use_filter=False), db_dir)
    assert not (db_dir / "excluded_buildings.parquet").exists()


def test_the_heights_chain_covers_the_obstacles(tmp_path):
    """`VisibilityInputs.load` refuses a footprint with no height, so this is load-bearing."""
    from verdance.heights.enrich import load_building_heights

    cfg = _inputs(tmp_path)
    _build(cfg)
    heights = load_building_heights(cfg).set_index("building_id")
    assert heights.loc["warehouse", "building_height"] == 20.0
    assert sorted(heights.index) == ["house", "tower", "unrecorded", "warehouse"]


# --- the acceptance case, through the engine -----------------------------------

pytest.importorskip("sedona", reason="Sedona not installed")

from verdance.optional.visibility import vector_engine  # noqa: E402


def _visibility(sedona, cfg, db_dir):
    vector_engine._INPUTS.clear()  # inputs are cached per (base_dir, overlay); each case rebuilds the cache
    out = vector_engine.process_geo_code(
        sedona, "district", "D1", "district", cfg, db_dir,
        buffer=100, tree_area=10, tree_height=3,
        overlay_path=db_dir / "census_buildings_overlay.parquet",
    )
    assert out is not None, "the engine returned nothing — see the logged traceback"
    return out.set_index("building_id")


@pytest.mark.spark
def test_a_warehouse_blocks_the_view_it_physically_blocks(sedona, tmp_path):
    """The plan's acceptance: the nearby count holds, the visible count falls.

    The house is 12 m, the warehouse between it and the trees is 20 m, so no
    floor of the house sees over it. The three trees are still within 100 m of
    the footprint, so T3's count — `candidate_trees`, the same rule — is
    unchanged. Before the obstacle layer, `visible_trees` was 3 as well.
    """
    cfg = _inputs(tmp_path)
    db_dir = _build(cfg)
    got = _visibility(sedona, cfg, db_dir)

    assert "warehouse" not in got.index, "an excluded building is never an observer"
    assert got.loc["house", "candidate_trees"] == 3
    assert got.loc["house", "visible_trees"] == 0


@pytest.mark.spark
def test_the_same_trees_are_visible_once_nothing_stands_in_the_way(sedona, tmp_path):
    """The other half of the measurement: the fixture is not blind for another reason."""
    cfg = _inputs(tmp_path)
    db_dir = _build(cfg)
    # drop the obstacle layer: exactly the state before this change
    (db_dir / "excluded_buildings.parquet").unlink()
    (db_dir / "building_heights_native.parquet").unlink(missing_ok=True)
    for stale in db_dir.glob("building_heights*.parquet"):
        stale.unlink()
    got = _visibility(sedona, cfg, db_dir)

    assert got.loc["house", "visible_trees"] == 3, "with the warehouse gone the trees are in plain view"


@pytest.mark.spark
def test_an_upper_floor_sees_over_what_the_ground_floor_cannot(sedona, tmp_path):
    """The multistorey case: 33 m of tower against a 20 m warehouse."""
    cfg = _inputs(tmp_path)
    db_dir = _build(cfg)
    got = _visibility(sedona, cfg, db_dir)

    assert got.loc["tower", "candidate_trees"] == 3
    assert got.loc["tower", "visible_trees_ground"] == 0
    assert got.loc["tower", "visible_trees"] == 3
    assert got.loc["tower", "n_floors"] > 1


# --- saying which method produced the number -----------------------------------


def test_the_method_record_names_the_observer_the_radius_and_the_obstacles(tmp_path):
    from verdance.pipeline import t3_method

    cfg = _inputs(tmp_path)
    _build(cfg)
    record = t3_method(cfg, metric="visibility", params={"buffer": 100, "tree_area": 10, "tree_height": 3})

    assert record["measure"].startswith("trees whose crown is in a clear line of sight")
    assert record["observer_definition"] == "buildings with use in ['residential']"
    assert record["radius_m"] == 100
    assert record["tree_criteria"] == {"min_area_m2": 10, "min_height_m": 3}
    assert record["obstacles"]["buildings_excluded_from_the_study"] is True
    assert record["terrain"]["configured"] == "fabdem"
    assert "the vector engine assumes flat ground" in record["terrain"]["note"]
    assert record["observers"]["floors"].startswith("every floor")


def test_the_record_says_when_excluded_buildings_were_not_available(tmp_path):
    cfg = _inputs(tmp_path)
    db_dir = _build(cfg)
    (db_dir / "excluded_buildings.parquet").unlink()
    record = t3_method_or_none(cfg)
    assert record["obstacles"]["buildings_excluded_from_the_study"] is False


def t3_method_or_none(cfg):
    from verdance.pipeline import t3_method

    return t3_method(cfg, metric="visibility", params={})


def test_the_proximity_record_claims_no_sightlines(tmp_path):
    from verdance.pipeline import t3_method

    cfg = _inputs(tmp_path)
    _build(cfg)
    record = t3_method(cfg, metric="proximity", params={"buffer": 50, "tree_area": 10, "tree_height": 3})
    assert record["measure"] == "trees within the buffer, whether in view or not"
    assert "obstacles" not in record and "observers" not in record


def test_every_building_is_an_observer_when_no_use_filter_is_set(tmp_path):
    from verdance.pipeline import observer_definition

    assert observer_definition(_inputs(tmp_path, use_filter=False)) == "every building in the footprint layer"


def test_a_visibility_run_warns_when_the_obstacle_layer_is_missing(tmp_path, warnings_during):
    """The one case where a cache built before this change is silently wrong."""
    from verdance.optional.visibility.inputs import _warn_on_incomplete_obstacles

    cfg = _inputs(tmp_path)
    db_dir = _build(cfg)
    (db_dir / "excluded_buildings.parquet").unlink()
    _warn_on_incomplete_obstacles(cfg, db_dir, 2, 2)

    assert any("cannot obstruct any sightline" in w for w in warnings_during)


def test_no_warning_once_the_obstacles_are_recorded(tmp_path, warnings_during):
    from verdance.optional.visibility.inputs import _warn_on_incomplete_obstacles

    cfg = _inputs(tmp_path)
    db_dir = _build(cfg)
    _warn_on_incomplete_obstacles(cfg, db_dir, 4, 2)
    assert not any("cannot obstruct" in w for w in warnings_during)


def test_an_osm_run_is_told_which_buildings_it_fetched(tmp_path, warnings_during):
    from verdance.config.schema import OSMConfig
    from verdance.optional.visibility.inputs import _warn_on_incomplete_obstacles

    cfg = _inputs(tmp_path, use_filter=False)
    cfg.data.buildings = "osm"
    cfg.osm = OSMConfig(building_types=["residential", "house"])
    _warn_on_incomplete_obstacles(cfg, Path(cfg.output.base_dir) / "database", 10, 10)

    assert any("decided which buildings were fetched" in w for w in warnings_during)


@pytest.fixture
def warnings_during():
    from loguru import logger

    captured: list[str] = []
    sink = logger.add(captured.append, level="WARNING", format="{message}")
    yield captured
    logger.remove(sink)


def test_the_chosen_method_reaches_the_map_heading():
    from verdance.viz.explain import explain, metric_label
    from verdance.viz.texts import texts

    assert metric_label("meets_3", "visibility") == "Meets 3 (trees in view)"
    assert metric_label("meets_3", "proximity") == "Meets 3 (trees nearby)"
    assert metric_label("meets_3") == "Meets 3 (trees)"
    assert "in view" in explain("meets_3", "Rule", "building", None, "visibility", texts("en"))["what"]
    assert metric_label("criteria_met", "visibility").endswith("with trees in view")
