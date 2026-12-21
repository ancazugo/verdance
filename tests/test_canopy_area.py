"""Canopy as an area that physically exists: clipped, unioned, and bounded by the unit.

An inventory row is not a measurement of cover. A point records a trunk and a
crown area; adding those areas up credits the same canopy twice where two
records overlap, credits a crown beside a boundary wholly to the unit holding
its trunk, and can report more canopy than the unit has ground. Measured before
this was fixed: two 60 m² point records in a 100 m² unit reported **120 %**,
and in building buffers a single point among the crowns switched the whole
calculation to summing recorded areas, turning a crown that overlaps a 10 m
buffer by a quarter from 25 % into **129.7 %**.

Every tree is now turned into a crown polygon first — a mapped crown as it
stands, a point as a disc of its recorded area — and the same clip-and-union
arithmetic runs over both.
"""

import geopandas as gpd
import numpy as np
import pytest
import rioxarray  # noqa: F401 — registers the .rio accessor
import xarray as xr
from loguru import logger
from shapely.geometry import Point, box

from verdance.t30 import get_canopy_cover_raster, get_canopy_cover_vector
from verdance.utils.canopy import POINT_CROWN_MODEL, crown_geometries

CRS = "EPSG:27700"


@pytest.fixture
def warnings_during():
    captured: list[str] = []
    sink = logger.add(captured.append, level="WARNING", format="{message}")
    yield captured
    logger.remove(sink)


def _unit(size: float = 10.0, name: str = "A"):
    return gpd.GeoDataFrame({"u": [name]}, geometry=[box(0, 0, size, size)], crs=CRS)


def _two_units():
    return gpd.GeoDataFrame(
        {"u": ["A", "B"]}, geometry=[box(0, 0, 100, 100), box(100, 0, 200, 100)], crs=CRS
    )


def _row(result, unit="A"):
    return result.set_index("u").loc[unit]


# --- a crown that exists, not an area that was added up -----------------------


def test_two_crown_records_cannot_cover_more_than_the_unit():
    """The acceptance case: two 60 m² records in a 100 m² unit reported 120 %."""
    pts = gpd.GeoDataFrame({"tree_area": [60.0, 60.0]}, geometry=[Point(3, 3), Point(7, 7)], crs=CRS)
    got = _row(get_canopy_cover_vector(_unit(), pts))

    assert got["canopy_cover"] <= 100.0
    assert got["canopy_area_m2"] <= 100.0
    # the two discs overlap and both spill over the unit edge, so well under 100
    assert got["canopy_cover"] == pytest.approx(81.7, abs=0.1)


def test_a_modelled_crown_holds_exactly_the_recorded_area():
    """A 60 m² record becomes a 60 m² crown, not 59.9 — the arithmetic is checkable."""
    pts = gpd.GeoDataFrame({"tree_area": [60.0, 100.0]}, geometry=[Point(50, 50), Point(150, 50)], crs=CRS)
    crowns = crown_geometries(pts)
    assert list(crowns.geometry.area.round(6)) == [60.0, 100.0]
    assert list(crowns["crown_modelled"]) == [True, True]


def test_a_point_crown_is_split_at_the_unit_boundary():
    """A crown 1 m from the edge is not the containing unit's alone."""
    pts = gpd.GeoDataFrame({"tree_area": [100.0]}, geometry=[Point(99, 50)], crs=CRS)
    got = get_canopy_cover_vector(_two_units(), pts).set_index("u")

    assert got.loc["B", "canopy_area_m2"] > 0  # the neighbour gets its share
    assert got.loc["A", "canopy_area_m2"] < 100.0
    # nothing is lost: both parts together are the whole crown
    assert got["canopy_area_m2"].sum() == pytest.approx(100.0, abs=0.01)


def test_two_records_of_the_same_canopy_are_counted_once():
    pts = gpd.GeoDataFrame({"tree_area": [50.0, 50.0]}, geometry=[Point(50, 50), Point(50, 50)], crs=CRS)
    assert _row(get_canopy_cover_vector(_two_units(), pts))["canopy_area_m2"] == pytest.approx(50.0, abs=0.01)


def test_a_disc_overlapping_a_mapped_crown_adds_only_what_it_reaches_beyond_it():
    trees = gpd.GeoDataFrame(
        {"tree_area": [None, 100.0]},
        geometry=[box(40, 40, 60, 60), Point(50, 50)],
        crs=CRS,
    )
    # the disc sits wholly inside the 400 m² mapped crown
    assert _row(get_canopy_cover_vector(_two_units(), trees))["canopy_area_m2"] == pytest.approx(400.0, abs=0.01)


# --- mixed inventories ---------------------------------------------------------


def test_adding_a_point_keeps_the_crowns_clipped():
    """The acceptance's second case, at census-unit scale."""
    crown_only = gpd.GeoDataFrame({"tree_area": [400.0]}, geometry=[box(90, 40, 110, 60)], crs=CRS)
    mixed = gpd.GeoDataFrame(
        {"tree_area": [400.0, 25.0]},
        geometry=[box(90, 40, 110, 60), Point(150, 90)],
        crs=CRS,
    )
    before = get_canopy_cover_vector(_two_units(), crown_only).set_index("u")["canopy_area_m2"]
    after = get_canopy_cover_vector(_two_units(), mixed).set_index("u")["canopy_area_m2"]

    assert before.loc["A"] == pytest.approx(200.0)  # half the straddling crown
    assert after.loc["A"] == pytest.approx(200.0)   # the point in B changes nothing in A
    assert after.loc["B"] == pytest.approx(225.0, abs=0.01)  # 200 of crown + 25 of disc


def test_the_modelled_share_is_reported_beside_the_canopy():
    mixed = gpd.GeoDataFrame(
        {"tree_area": [None, 25.0]},
        geometry=[box(10, 10, 30, 30), Point(70, 70)],
        crs=CRS,
    )
    got = _row(get_canopy_cover_vector(_two_units(), mixed))
    assert got["canopy_area_m2"] == pytest.approx(425.0, abs=0.01)
    assert got["canopy_modelled_m2"] == pytest.approx(25.0, abs=0.01)


def test_a_mapped_inventory_reports_nothing_as_modelled():
    crowns = gpd.GeoDataFrame(geometry=[box(10, 10, 30, 30)], crs=CRS)
    assert _row(get_canopy_cover_vector(_two_units(), crowns))["canopy_modelled_m2"] == 0.0


def test_a_point_with_no_usable_area_gets_no_crown(warnings_during):
    pts = gpd.GeoDataFrame({"tree_area": [None, 0.0, 25.0]},
                           geometry=[Point(10, 10), Point(20, 20), Point(30, 30)], crs=CRS)
    got = _row(get_canopy_cover_vector(_two_units(), pts))
    assert got["canopy_area_m2"] == pytest.approx(25.0, abs=0.01)
    assert any("2 of 3 point trees have no positive tree_area" in w for w in warnings_during)


def test_points_without_an_area_column_still_raise():
    pts = gpd.GeoDataFrame(geometry=[Point(10, 10)], crs=CRS)
    with pytest.raises(ValueError, match="tree_area"):
        get_canopy_cover_vector(_two_units(), pts)


def test_the_point_assumption_is_stated_in_one_place():
    """Docs, metadata and the log all quote the same sentence."""
    assert POINT_CROWN_MODEL == "circle of the recorded tree_area centred on the point"


# --- the raster path, and what it agrees with ----------------------------------


def _raster(values, res: float = 1.0):
    n_y, n_x = values.shape
    return xr.DataArray(
        values[np.newaxis], dims=("band", "y", "x"),
        coords={
            "band": [1],
            "y": np.arange(n_y * res - res / 2, 0, -res),
            "x": np.arange(res / 2, n_x * res, res),
        },
    ).rio.write_crs(CRS)


def test_canopy_area_in_square_metres_follows_the_pixel_size():
    arr = np.zeros((50, 100))
    arr[:, :25] = 1.0  # 25 x 50 pixels of canopy at 2 m = 5 000 m²
    got = _row(get_canopy_cover_raster(_two_units(), _raster(arr, res=2.0)))
    assert got["canopy_area_m2"] == pytest.approx(5000.0)
    assert got["canopy_cover"] == pytest.approx(50.0)


def test_nothing_on_the_raster_path_is_modelled():
    arr = np.ones((100, 200))
    assert _row(get_canopy_cover_raster(_two_units(), _raster(arr)))["canopy_modelled_m2"] == 0.0


def test_raster_and_vector_agree_on_a_crown_crossing_a_unit_boundary():
    """The pixel-edge convention, measured rather than asserted.

    A 20 x 20 m crown centred on the boundary between two 100 m units. The
    vector path clips it: 200 m² each side. At 1 m, pixel centres fall 0.5 m
    inside each column, so the raster splits it the same way — the conventions
    differ by less than the boundary is accurate to. They would not agree if
    the grid were offset by half a pixel, which is why the convention is
    written down rather than assumed.
    """
    crown = gpd.GeoDataFrame({"tree_area": [400.0]}, geometry=[box(90, 40, 110, 60)], crs=CRS)
    vector = get_canopy_cover_vector(_two_units(), crown).set_index("u")["canopy_area_m2"]

    arr = np.zeros((100, 200))
    arr[40:60, 90:110] = 1.0
    raster = get_canopy_cover_raster(_two_units(), _raster(arr)).set_index("u")["canopy_area_m2"]

    assert list(vector.round(3)) == [200.0, 200.0]
    assert list(raster.round(3)) == [200.0, 200.0]


# --- building buffers: the same arithmetic, in Sedona --------------------------

sedona_available = pytest.importorskip("sedona", reason="Sedona not installed")

from verdance.t30_buildings import get_canopy_cover_buildings_vector  # noqa: E402
from verdance.utils.data_processing import view_suffix  # noqa: E402

BUFFER_GEO = "CANOPY_AREA"


@pytest.fixture(scope="module")
def one_buffer(sedona):
    """One building with a 10 m buffer at the origin (312 m² as Sedona segments it)."""
    sfx = view_suffix(BUFFER_GEO)
    sedona.createDataFrame([("B0", 0.0, 0.0)], ["building_id", "x", "y"]) \
        .createOrReplaceTempView("canopy_area_pts")
    sedona.sql(
        "SELECT building_id, ST_Buffer(ST_Point(x, y), 10) AS geometry FROM canopy_area_pts"
    ).createOrReplaceTempView(f"buildings_buffers_{sfx}")
    return sfx


@pytest.mark.spark
def test_a_crown_reaching_into_a_buffer_counts_only_the_part_inside(sedona, one_buffer):
    crowns = gpd.GeoDataFrame({"tree_area": [400.0]}, geometry=[box(0, 0, 20, 20)], crs=CRS)
    got = get_canopy_cover_buildings_vector(sedona, BUFFER_GEO, crowns).set_index("building_id")
    # a quarter of the buffer, not the whole 400 m² crown
    assert got.loc["B0", "canopy_cover"] == pytest.approx(25.0, abs=0.1)


@pytest.mark.spark
def test_one_point_no_longer_abandons_polygon_clipping(sedona, one_buffer):
    """Measured before the fix: this reported 129.7 % cover of a 312 m² buffer."""
    mixed = gpd.GeoDataFrame(
        {"tree_area": [400.0, 5.0]},
        geometry=[box(0, 0, 20, 20), Point(5, 5)],
        crs=CRS,
    )
    got = get_canopy_cover_buildings_vector(sedona, BUFFER_GEO, mixed).set_index("building_id")

    assert got.loc["B0", "canopy_cover"] <= 100.0
    # the point's disc lies wholly inside the mapped crown, so it adds no canopy
    assert got.loc["B0", "canopy_cover"] == pytest.approx(25.0, abs=0.1)
    # but 5 m² of that canopy is also claimed by an assumption, and says so
    assert got.loc["B0", "canopy_modelled_m2"] == pytest.approx(5.0, abs=0.01)


@pytest.mark.spark
def test_a_point_only_inventory_is_clipped_to_the_buffer_too(sedona, one_buffer):
    pts = gpd.GeoDataFrame({"tree_area": [400.0]}, geometry=[Point(0, 0)], crs=CRS)
    got = get_canopy_cover_buildings_vector(sedona, BUFFER_GEO, pts).set_index("building_id")
    # a 400 m² crown centred on a 312 m² buffer fills it, and cannot exceed it
    assert got.loc["B0", "canopy_cover"] == pytest.approx(100.0, abs=0.5)
    assert got.loc["B0", "canopy_area_m2"] <= got.loc["B0", "total_pixels"] + 1


@pytest.mark.spark
def test_a_building_with_no_trees_in_reach_reports_zero_canopy(sedona, one_buffer):
    far = gpd.GeoDataFrame(geometry=[box(500, 500, 520, 520)], crs=CRS)
    got = get_canopy_cover_buildings_vector(sedona, BUFFER_GEO, far).set_index("building_id")
    assert got.loc["B0", "canopy_cover"] == 0.0
    assert got.loc["B0", "canopy_area_m2"] == 0.0
