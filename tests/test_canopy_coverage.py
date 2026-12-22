"""How much of an area was observed, and what that allows the 30 % criterion to say.

Cover was reported over the pixels or the ground that were actually observed,
and published as the unit's canopy share. Measured on a probe fixture: a unit a
fifth observed, with canopy over half of what was observed, reported **50 %**
and passed the criterion — where the whole-unit share is anywhere between 10 %
and 90 %, and the run established neither. The observed and eligible areas are
now published beside the canopy, the two ends are published with them, and a
measurement that cannot settle the criterion says so instead of deciding it.
"""

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import rioxarray  # noqa: F401 — registers the .rio accessor
import xarray as xr
from loguru import logger
from shapely.geometry import box

from verdance.merge import evaluate_rule, mark_partial_canopy
from verdance.pipeline import canopy_provenance
from verdance.t30 import get_canopy_cover_raster, get_canopy_cover_vector
from verdance.utils.canopy import with_coverage_bounds
from verdance.utils.manifest import INCOMPLETE, MEASURED

CRS = "EPSG:27700"


@pytest.fixture
def warnings_during():
    captured: list[str] = []
    sink = logger.add(captured.append, level="WARNING", format="{message}")
    yield captured
    logger.remove(sink)


def _unit():
    """One 100 x 100 m unit = 10 000 m²."""
    return gpd.GeoDataFrame({"u": ["A"]}, geometry=[box(0, 0, 100, 100)], crs=CRS)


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


# --- the bounds themselves -----------------------------------------------------


def test_the_plans_arithmetic():
    """20 % coverage with canopy on half of it bounds the unit at 10-90 %."""
    df = pd.DataFrame({
        "canopy_area_m2": [1000.0], "observed_area_m2": [2000.0], "eligible_area_m2": [10000.0],
    })
    got = with_coverage_bounds(df).iloc[0]
    assert got["canopy_cover_min"] == 10.0
    assert got["canopy_cover_max"] == 90.0


def test_a_fully_observed_unit_is_not_uncertain():
    df = pd.DataFrame({
        "canopy_area_m2": [3000.0], "observed_area_m2": [10000.0], "eligible_area_m2": [10000.0],
    })
    got = with_coverage_bounds(df).iloc[0]
    assert got["canopy_cover_min"] == got["canopy_cover_max"] == 30.0


def test_a_fully_observed_treeless_unit_still_reports_zero():
    """The acceptance's fourth case: 0 % is a measurement, not an absence of one."""
    df = pd.DataFrame({
        "canopy_area_m2": [0.0], "observed_area_m2": [10000.0], "eligible_area_m2": [10000.0],
    })
    got = with_coverage_bounds(df).iloc[0]
    assert got["canopy_cover_min"] == 0.0 and got["canopy_cover_max"] == 0.0


def test_an_area_observed_beyond_its_own_edge_has_no_negative_unobserved_ground():
    """A touched-pixel count can exceed the buffer it was counted over.

    `canopy_area_m2` was measured over `observed_area_m2` (340 m²), not
    `eligible_area_m2` (312 m²), so both bounds collapse to the observed share
    120 / 340 = 35.294 % rather than inflating cover to 120 / 312 = 38.462 %.
    """
    df = pd.DataFrame({
        "canopy_area_m2": [120.0], "observed_area_m2": [340.0], "eligible_area_m2": [312.0],
    })
    got = with_coverage_bounds(df).iloc[0]
    assert got["canopy_cover_min"] == got["canopy_cover_max"] == pytest.approx(35.294, abs=0.01)


# --- what each path publishes --------------------------------------------------


def test_the_raster_path_publishes_what_it_observed_and_what_it_covered():
    arr = np.full((100, 100), np.nan)
    arr[:, :20] = 0.0     # a fifth of the unit observed
    arr[:50, :20] = 1.0   # canopy over half of that
    got = get_canopy_cover_raster(_unit(), _raster(arr)).set_index("u").loc["A"]

    assert got["canopy_cover"] == 50.0           # over what was observed, as before
    assert got["canopy_area_m2"] == 1000.0
    assert got["observed_area_m2"] == 2000.0
    assert got["eligible_area_m2"] == 10000.0
    assert (got["canopy_cover_min"], got["canopy_cover_max"]) == (10.0, 90.0)


def test_an_undeclared_survey_extent_means_the_whole_unit_was_surveyed():
    crowns = gpd.GeoDataFrame(geometry=[box(10, 10, 40, 40)], crs=CRS)
    got = get_canopy_cover_vector(_unit(), crowns).set_index("u").loc["A"]

    assert got["observed_area_m2"] == got["eligible_area_m2"] == 10000.0
    assert got["canopy_cover"] == got["canopy_cover_min"] == got["canopy_cover_max"] == 9.0


def test_a_declared_survey_extent_bounds_what_the_inventory_can_say():
    """A street survey covering a fifth of the unit, with canopy over half of it."""
    extent = gpd.GeoDataFrame(geometry=[box(0, 0, 20, 100)], crs=CRS)
    crowns = gpd.GeoDataFrame(geometry=[box(0, 0, 20, 50)], crs=CRS)
    got = get_canopy_cover_vector(_unit(), crowns, survey_extent=extent).set_index("u").loc["A"]

    assert got["observed_area_m2"] == 2000.0
    assert got["canopy_cover"] == 50.0  # of the surveyed strip
    assert (got["canopy_cover_min"], got["canopy_cover_max"]) == (10.0, 90.0)


def test_canopy_outside_the_declared_extent_is_still_measured():
    """The extent says what was looked at, not what may be counted."""
    extent = gpd.GeoDataFrame(geometry=[box(0, 0, 20, 100)], crs=CRS)
    crowns = gpd.GeoDataFrame(geometry=[box(50, 50, 70, 70)], crs=CRS)
    got = get_canopy_cover_vector(_unit(), crowns, survey_extent=extent).set_index("u").loc["A"]
    assert got["canopy_area_m2"] == 400.0


# --- what the rule does with them ----------------------------------------------


def _buildings(cover, lo, hi):
    return pd.DataFrame({
        "building_id": [f"B{i}" for i in range(len(cover))],
        "canopy_cover": cover, "canopy_cover_min": lo, "canopy_cover_max": hi,
        "tree_count_50m": [5] * len(cover), "park_distance_manhattan": [100.0] * len(cover),
    })


def _meets_30(df, bounds=("canopy_cover_min", "canopy_cover_max")):
    out = evaluate_rule(df, "tree_count_50m", "canopy_cover", "park_distance_manhattan",
                        canopy_bounds=bounds)
    return list(out["meets_30"])


def test_bounds_that_straddle_the_threshold_leave_the_criterion_unknown():
    df = _buildings([50.0], [10.0], [90.0])
    assert _meets_30(df) == [pd.NA]


def test_bounds_wholly_above_the_threshold_pass_and_wholly_below_fail():
    df = _buildings([50.0, 5.0], [35.0, 1.0], [40.0, 9.0])
    assert _meets_30(df) == [True, False]


def test_a_fully_observed_unit_reads_exactly_as_it_did_before():
    df = _buildings([31.0, 29.0], [31.0, 29.0], [31.0, 29.0])
    assert _meets_30(df) == [True, False]


def test_an_output_with_no_bounds_keeps_the_observed_reading():
    """A T30 output from before the areas were recorded still evaluates."""
    df = _buildings([50.0, 10.0], [10.0, 1.0], [90.0, 9.0]).drop(
        columns=["canopy_cover_min", "canopy_cover_max"]
    )
    assert _meets_30(df) == [True, False]


def test_an_undecided_canopy_says_why_rather_than_reading_as_measured(warnings_during):
    df = _buildings([50.0], [10.0], [90.0])
    df["observed_area_m2"], df["eligible_area_m2"] = [2000.0], [10000.0]
    df["t30_status"], df["t30_evidence"] = MEASURED, None

    got = mark_partial_canopy(df).iloc[0]
    assert got["t30_status"] == INCOMPLETE
    assert "observed over 20.0% of the area" in got["t30_evidence"]
    assert "between 10.0% and 90.0%" in got["t30_evidence"]
    assert any("cannot settle the 30 % criterion" in w for w in warnings_during)


def test_a_decided_canopy_keeps_its_status():
    df = _buildings([31.0], [31.0], [31.0])
    df["observed_area_m2"], df["eligible_area_m2"] = [10000.0], [10000.0]
    df["t30_status"], df["t30_evidence"] = MEASURED, None
    assert mark_partial_canopy(df).iloc[0]["t30_status"] == MEASURED


# --- what the figure was measured from -----------------------------------------


def _cfg(tmp_path, **data_kwargs):
    from verdance.config.schema import (
        ColumnMapping, DataPaths, OSMConfig, OutputPaths, VerdanceConfig,
    )
    return VerdanceConfig(
        study_area_name="test", crs=CRS,
        data=DataPaths(
            buildings="b.gpkg", parks_sites="p.gpkg", parks_access="a.gpkg",
            roads="r.gpkg", census_boundaries="c.gpkg", **data_kwargs,
        ),
        columns=ColumnMapping(geo_levels=["district", "ward"]),
        output=OutputPaths(base_dir=str(tmp_path)),
        osm=OSMConfig(),
    )


def test_the_canopy_record_names_the_release_the_band_and_the_neighbourhood(tmp_path):
    cfg = _cfg(tmp_path, meta_chm="v2")
    record = canopy_provenance(
        cfg, process="T30", params={"low_threshold": 3, "high_threshold": 60}, sub_geo_level="ward"
    )
    assert record["source"] == "meta_chm" and record["release"] == "v2"
    assert record["height_band_m"] == [3, 60]
    assert record["neighbourhood"] == {"definition": "census unit", "level": "ward"}
    assert record["pixel_edge_convention"] == "pixel centre inside the unit"
    assert "point_crown_model" not in record


def test_a_vector_inventory_records_its_extent_and_whether_private_trees_count(tmp_path):
    cfg = _cfg(tmp_path, trees_dir="trees/", tree_survey_extent="highway.gpkg",
               tree_survey_includes_private=False)
    record = canopy_provenance(cfg, process="T30_buildings", params={"low_threshold": 3}, buffer=15)

    assert record["source"] == "tree_polygons"
    assert record["survey_extent"] == "highway.gpkg"
    assert record["survey_includes_private"] is False
    assert record["neighbourhood"] == {"definition": "building buffer", "buffer_m": 15}
    assert record["pixel_edge_convention"] == "pixel touching the buffer"


def test_an_undeclared_private_tree_answer_is_recorded_as_not_said(tmp_path):
    cfg = _cfg(tmp_path, trees_dir="trees/")
    record = canopy_provenance(cfg, process="T30", params={}, sub_geo_level="ward")
    assert record["survey_includes_private"] is None
    assert record["height_band_m"] is None


def test_the_imagery_dates_come_from_the_cached_masks(tmp_path):
    import json
    cache = tmp_path / "database" / "meta_canopy"
    cache.mkdir(parents=True)
    (cache / "a.provenance.json").write_text(json.dumps({"imagery_dates": ["2016-04-01", "2018-09-30"]}))
    (cache / "b.provenance.json").write_text(json.dumps({"imagery_dates": ["2011-06-02", "2017-01-01"]}))
    (cache / "c.provenance.json").write_text("not json at all")

    record = canopy_provenance(_cfg(tmp_path, meta_chm="v2"), process="T30", sub_geo_level="ward")
    assert record["imagery_dates"] == ["2011-06-02", "2018-09-30"]


# --- declaring the extent in the config ----------------------------------------


_CONFIG = """study_area_name: X
crs: EPSG:32630
data:
  buildings: {b}
  parks_sites: {p}
  parks_access: {a}
  roads: {r}
  census_boundaries: {c}
  trees_dir: {t}
{extra}
columns: {{geo_levels: [LAD, OA], building_id: bid}}
output: {{base_dir: {out}}}
"""


def _written_config(tmp_path, extra: str = ""):
    from shapely.geometry import Point

    gpd.GeoDataFrame({"OA": ["a"], "LAD": ["x"]}, geometry=[box(0, 0, 1, 1)], crs=32630) \
        .to_parquet(tmp_path / "census.parquet")
    gpd.GeoDataFrame({"bid": [1]}, geometry=[Point(0.5, 0.5)], crs=32630).to_parquet(tmp_path / "b.parquet")
    for n in ("p", "a", "r", "t"):
        gpd.GeoDataFrame({"id": [1]}, geometry=[box(0, 0, 1, 1)], crs=32630).to_parquet(tmp_path / f"{n}.parquet")
    path = tmp_path / "cfg.yaml"
    path.write_text(_CONFIG.format(
        b=tmp_path / "b.parquet", p=tmp_path / "p.parquet", a=tmp_path / "a.parquet",
        r=tmp_path / "r.parquet", c=tmp_path / "census.parquet", t=tmp_path / "t.parquet",
        out=tmp_path / "out", extra=extra,
    ))
    return path


def test_a_study_can_declare_its_survey_extent_and_its_private_trees(tmp_path):
    from verdance.config.loader import load_config

    cfg = load_config(_written_config(
        tmp_path, "  tree_survey_extent: highway.gpkg\n  tree_survey_includes_private: true\n"
    ))
    assert cfg.data.tree_survey_extent == "highway.gpkg"
    assert cfg.data.tree_survey_includes_private is True


def test_an_undeclared_study_says_nothing_either_way(tmp_path):
    from verdance.config.loader import load_config

    cfg = load_config(_written_config(tmp_path))
    assert cfg.data.tree_survey_extent is None
    assert cfg.data.tree_survey_includes_private is None


def test_a_private_tree_answer_that_is_neither_yes_nor_no_is_refused(tmp_path):
    from verdance.config.loader import load_config

    with pytest.raises(ValueError, match="tree_survey_includes_private"):
        load_config(_written_config(tmp_path, "  tree_survey_includes_private: sometimes\n"))


# --- rolling the areas up to a coarser geography -------------------------------

pytest.importorskip("sedona", reason="Sedona not installed")

from verdance.merge import aggregate_t30  # noqa: E402


def _t30_view(spark, rows: pd.DataFrame):
    spark.createDataFrame(rows).createOrReplaceTempView("t30")
    spark.createDataFrame(
        pd.DataFrame({"district": ["D1", "D1"], "ward": ["W1", "W2"]})
    ).createOrReplaceTempView("boundaries")


@pytest.mark.spark
def test_a_district_of_half_observed_wards_stays_half_observed(spark):
    """Bounds cannot be averaged: they are re-derived from the summed areas."""
    _t30_view(spark, pd.DataFrame({
        "district": ["D1", "D1"], "ward": ["W1", "W2"],
        "canopy_cover": [50.0, 50.0],
        "canopy_area_m2": [1000.0, 1000.0], "canopy_modelled_m2": [0.0, 0.0],
        "observed_area_m2": [2000.0, 2000.0], "eligible_area_m2": [10000.0, 10000.0],
        "total_pixels": [10000, 10000],
    }))
    got = aggregate_t30(spark, "district", "ward").toPandas().set_index("district").loc["D1"]

    assert got["canopy_cover"] == 50.0           # over the ground that was observed
    assert got["observed_area_m2"] == 4000.0
    assert got["eligible_area_m2"] == 20000.0
    assert (got["canopy_cover_min"], got["canopy_cover_max"]) == (10.0, 90.0)


@pytest.mark.spark
def test_a_barely_surveyed_ward_does_not_speak_for_the_whole_district(spark):
    """The weight is the observed area, not the ward's own size."""
    _t30_view(spark, pd.DataFrame({
        "district": ["D1", "D1"], "ward": ["W1", "W2"],
        "canopy_cover": [90.0, 10.0],
        "canopy_area_m2": [90.0, 900.0], "canopy_modelled_m2": [0.0, 0.0],
        "observed_area_m2": [100.0, 9000.0], "eligible_area_m2": [10000.0, 10000.0],
        "total_pixels": [10000, 10000],
    }))
    got = aggregate_t30(spark, "district", "ward").toPandas().set_index("district").loc["D1"]
    # weighted by observed area: (90*100 + 10*9000) / 9100, not the 50 % a
    # size-weighted mean of the two covers would give
    assert got["canopy_cover"] == pytest.approx(10.88, abs=0.01)


@pytest.mark.spark
def test_an_output_without_areas_aggregates_as_it_always_did(spark):
    _t30_view(spark, pd.DataFrame({
        "district": ["D1", "D1"], "ward": ["W1", "W2"],
        "canopy_cover": [10.0, 60.0], "total_pixels": [100, 100],
    }))
    got = aggregate_t30(spark, "district", "ward").toPandas().set_index("district").loc["D1"]
    assert got["canopy_cover"] == 35.0
    assert "canopy_cover_min" not in got.index
