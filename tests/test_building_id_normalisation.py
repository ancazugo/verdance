"""One canonical `building_id`, so no join depends on Spark coercing a number against a string.

Measured on Spark 3.5.5 before the fix, joining a numeric overlay `building_id`
against the module CSVs' stringified one:

    building_id  tree_count          building_id    v
              1           5         9.007199e+15  1.0   <- id 9007199254740992
              2           6         9.007199e+15  NaN      matched by id ...93
              3           7                  NaN  NaN

Building `1` was handed building `'01'`'s five trees and building `2` building
`' 2 '`'s six, because Spark casts the *string* side to the numeric type. Past
2^53 a double overlay id collides with a different string id and takes its row
— a wrong value, not a missing one. And under `spark.sql.ansi.enabled` (the
default in Spark 4.0) the first non-numeric id aborts the job outright.
"""

import geopandas as gpd
import pandas as pd
import pytest
from loguru import logger
from shapely.geometry import LineString, Point, box

from verdance.config.schema import ColumnMapping, DataPaths, OutputPaths, VerdanceConfig
from verdance.pipeline import _setup_parquet_files, _warn_on_duplicate_building_ids
from verdance.utils.data_processing import canonical_building_id, normalise_building_ids

CRS = "EPSG:27700"


@pytest.fixture
def warnings_during():
    """Collect loguru warnings raised inside the block (loguru does not reach caplog)."""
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


# ---------------------------------------------------------------- conventions


@pytest.mark.parametrize(
    "value,expected",
    [
        (1001, "1001"),
        (1001.0, "1001"),            # float64 column because of a null elsewhere
        ("1001", "1001"),
        (" 1001 ", "1001"),          # whitespace is not part of an identifier
        ("01", "01"),                # a DANE/IGAC leading zero is
        (2**53 + 1, "9007199254740993"),
        ("way/12345", "way/12345"),  # OSM ids are not numeric at all
    ],
)
def test_a_building_id_canonicalises_to_one_string(value, expected):
    assert canonical_building_id(value) == expected


@pytest.mark.parametrize("value", [None, "", "   ", float("nan"), pd.NA, True, False])
def test_an_unusable_building_id_becomes_null_not_a_string(value):
    """Better no identifier than the id `"nan"`, which every such building would share."""
    assert canonical_building_id(value) is None


def test_a_leading_zero_stays_a_different_building():
    """The fault itself, at the value level: `1` and `'01'` must not become one id."""
    assert canonical_building_id(1) != canonical_building_id("01")
    assert canonical_building_id(" 1 ") == canonical_building_id(1)


def test_normalising_does_not_mutate_its_input_and_is_idempotent():
    df = pd.DataFrame({"building_id": [1.0, 2.0], "tree_count": [3, 4]})
    once = normalise_building_ids(df)
    assert df["building_id"].tolist() == [1.0, 2.0], "input frame was mutated"
    assert once["building_id"].tolist() == ["1", "2"]
    assert normalise_building_ids(once)["building_id"].tolist() == ["1", "2"]


def test_a_frame_without_the_column_is_returned_unchanged():
    df = pd.DataFrame({"other": [1]})
    assert normalise_building_ids(df) is df


def test_normalisation_reports_identifiers_it_had_to_drop(warnings_during):
    with warnings_during() as captured:
        out = normalise_building_ids(pd.DataFrame({"building_id": ["a", "", "  ", "b"]}))
    assert out["building_id"].tolist() == ["a", None, None, "b"]
    assert any("blank or unusable" in m for m in captured), captured


def test_normalisation_reports_source_values_it_merged(warnings_during):
    """`' 1 '` and `'1'` were two rows in the file and are one building after this."""
    with warnings_during() as captured:
        normalise_building_ids(pd.DataFrame({"building_id": [" 1 ", "1", "2"]}))
    assert any("merged 1 distinct source values" in m for m in captured), captured


# ------------------------------------------------------- the join, under Spark


def test_a_leading_zero_no_longer_collects_another_buildings_trees(spark):
    """The measured defect, with both sides normalised: `1` keeps its own row.

    Written against Spark rather than pandas because the fault was Spark's
    comparison rule, not pandas'. With the overlay left numeric this join gives
    building 1 five trees and building 2 six; normalised, each gets its own.
    """
    overlay = normalise_building_ids(pd.DataFrame({"building_id": [1, 2, 3], "district": ["D1"] * 3}))
    module = normalise_building_ids(pd.DataFrame({"building_id": ["01", " 2 ", "3"], "tree_count": [5, 6, 7]}))
    spark.createDataFrame(overlay).createOrReplaceTempView("n_overlay")
    spark.createDataFrame(module).createOrReplaceTempView("n_module")
    out = spark.sql(
        "SELECT o.building_id, m.tree_count FROM n_overlay o LEFT JOIN n_module m "
        "ON o.building_id = m.building_id ORDER BY o.building_id"
    ).toPandas().set_index("building_id")["tree_count"]

    assert pd.isna(out["1"]), "building 1 was handed building '01's trees"
    assert out["2"] == 6, "' 2 ' and 2 are the same building and must still join"
    assert out["3"] == 7


def test_an_id_past_2_to_the_53_keeps_its_own_measurement(spark):
    """A double overlay id took a *different* string id's row — a wrong value, not a gap."""
    near = 2**53
    overlay = normalise_building_ids(pd.DataFrame({"building_id": [float(near), float(near + 2)]}))
    module = normalise_building_ids(pd.DataFrame({"building_id": [str(near + 1)], "v": [1]}))
    spark.createDataFrame(overlay).createOrReplaceTempView("n_big_overlay")
    spark.createDataFrame(module).createOrReplaceTempView("n_big_module")
    out = spark.sql(
        "SELECT o.building_id, m.v FROM n_big_overlay o LEFT JOIN n_big_module m "
        "ON o.building_id = m.building_id"
    ).toPandas()
    assert out["v"].isna().all(), f"{str(near + 1)} matched a different building: {out.to_dict('records')}"


def test_a_non_numeric_id_does_not_force_a_numeric_cast(spark):
    """Under `spark.sql.ansi.enabled` this comparison is what aborts the whole job."""
    overlay = normalise_building_ids(pd.DataFrame({"building_id": ["way/1", "way/2"]}))
    module = normalise_building_ids(pd.DataFrame({"building_id": ["way/2"], "v": [9]}))
    spark.createDataFrame(overlay).createOrReplaceTempView("n_osm_overlay")
    spark.createDataFrame(module).createOrReplaceTempView("n_osm_module")
    plan = spark.sql(
        "SELECT o.building_id, m.v FROM n_osm_overlay o LEFT JOIN n_osm_module m "
        "ON o.building_id = m.building_id"
    )
    assert "cast" not in plan._jdf.queryExecution().optimizedPlan().toString().lower()
    matched = plan.toPandas().set_index("building_id")["v"]
    assert matched["way/2"] == 9
    assert pd.isna(matched["way/1"])


# ------------------------------------------------- the cache is what normalises


def _write_inputs(tmp_path, building_ids):
    """A minimal but real set of input files for `_setup_parquet_files`."""
    gpd.GeoDataFrame({"district": ["D1"]}, geometry=[box(0, 0, 100, 100)], crs=CRS) \
        .to_parquet(tmp_path / "census.parquet")
    gpd.GeoDataFrame(
        {"id": building_ids},
        geometry=[Point(10 + 10 * i, 10) for i in range(len(building_ids))], crs=CRS,
    ).to_parquet(tmp_path / "buildings.parquet")
    gpd.GeoDataFrame({"id": ["p1"]}, geometry=[box(60, 60, 90, 90)], crs=CRS) \
        .to_parquet(tmp_path / "parks.parquet")
    gpd.GeoDataFrame({"id": ["p1"]}, geometry=[Point(60, 60)], crs=CRS) \
        .to_parquet(tmp_path / "access.parquet")
    gpd.GeoDataFrame(geometry=[LineString([(0, 0), (100, 100)])], crs=CRS) \
        .to_parquet(tmp_path / "roads.parquet")
    return VerdanceConfig(
        study_area_name="t", crs=CRS,
        data=DataPaths(
            buildings=str(tmp_path / "buildings.parquet"),
            parks_sites=str(tmp_path / "parks.parquet"),
            parks_access=str(tmp_path / "access.parquet"),
            roads=str(tmp_path / "roads.parquet"),
            census_boundaries=str(tmp_path / "census.parquet"),
        ),
        columns=ColumnMapping(geo_levels=["district"], building_id="id", park_id="id"),
        output=OutputPaths(base_dir=str(tmp_path / "out")),
        context_buffer=0,
    )


def test_the_parquet_cache_is_written_with_canonical_ids(tmp_path):
    """Normalisation has to happen here: the modules all read this file.

    A float64 id column is the common case — one null anywhere in the footprints'
    id column is enough — and `1001.0` written here would be `'1001.0'` to every
    module that stringifies it.
    """
    cfg = _write_inputs(tmp_path, [1001.0, 1002.0, 7.0])
    db_dir = tmp_path / "out" / "database"
    db_dir.mkdir(parents=True)
    _setup_parquet_files(cfg, db_dir)

    ids = gpd.read_parquet(db_dir / "buildings.parquet")["building_id"].tolist()
    assert ids == ["1001", "1002", "7"], ids
    overlay = pd.read_parquet(db_dir / "census_buildings_overlay.parquet")
    assert sorted(overlay["building_id"]) == ["1001", "1002", "7"]
    # A string dtype, whatever pandas calls it this release — the point is that
    # nothing downstream has to compare a number against a stringified number.
    assert pd.api.types.is_string_dtype(overlay["building_id"])
    assert not pd.api.types.is_numeric_dtype(overlay["building_id"])


def test_duplicate_building_ids_are_reported_when_the_cache_is_built(warnings_during):
    """Named hours before Merge refuses them, which is where the duplicate surfaced."""
    gdf = gpd.GeoDataFrame({"building_id": ["a", "a", "b"]}, geometry=[Point(0, 0)] * 3, crs=CRS)
    with warnings_during() as captured:
        assert _warn_on_duplicate_building_ids(gdf) == 1
    assert any("share a building_id" in m for m in captured), captured


def test_a_null_building_id_is_not_counted_as_a_duplicate():
    """Two buildings with no identifier are two unknowns, not one repeated id."""
    gdf = gpd.GeoDataFrame({"building_id": [None, None, "b"]}, geometry=[Point(0, 0)] * 3, crs=CRS)
    assert _warn_on_duplicate_building_ids(gdf) == 0
