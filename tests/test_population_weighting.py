"""Dwelling- and resident-weighted readings of the rule.

A building is one building whatever it holds, so a pass rate over buildings
answers a question about the building stock. The rule is about people. These
pin the second reading to the first: same buildings, same flags, a different
denominator, with the provenance and the coverage of the weights attached to
both so a reader can tell what the percentage represents.
"""

from contextlib import contextmanager
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pytest
from loguru import logger
from shapely.geometry import box

from verdance.config.schema import ColumnMapping, DataPaths, OutputPaths, VerdanceConfig, WeightsConfig
from verdance.merge import rule_denominators, summarise_rule, weight_record
from verdance.pipeline import WEIGHT_COLUMN, attach_building_weights

CRS = "EPSG:27700"


@pytest.fixture
def warnings_during():
    """Collect loguru warnings raised inside the block (loguru does not reach caplog)."""

    @contextmanager
    def _collect():
        captured: list[str] = []
        sink = logger.add(captured.append, level="WARNING", format="{message}")
        try:
            yield captured
        finally:
            logger.remove(sink)

    return _collect


def _cfg(tmp_path=None, **weights) -> VerdanceConfig:
    return VerdanceConfig(
        study_area_name="t", crs=CRS,
        data=DataPaths("b", "p", "a", "r", "c"),
        columns=ColumnMapping(building_id="toid", geo_levels=["unit"]),
        output=OutputPaths(str(tmp_path or "out")),
        weights=WeightsConfig(**weights),
    )


def _evaluated(**extra) -> pd.DataFrame:
    """A 100-dwelling tower that passes beside a 1-dwelling house that fails."""
    frame = {
        "building_id": ["tower", "house"],
        "unit": ["U", "U"],
        WEIGHT_COLUMN: [100.0, 1.0],
        "meets_3": [True, False],
        "meets_30": [True, True],
        "meets_300": [True, False],
        "meets_3_30_300": [True, False],
    }
    for key, value in extra.items():
        frame[key] = value
    return pd.DataFrame(frame)


def _summary(df, unit="dwellings"):
    return summarise_rule(df, "unit", weight_col=WEIGHT_COLUMN, weight_unit=unit).set_index("unit")


# --------------------------------------------------------------- the two readings

def test_a_tower_and_a_house_are_one_building_each_but_not_one_home_each():
    """The acceptance case: 50 % of the buildings pass, and 100 of 101 dwellings."""
    row = _summary(_evaluated()).loc["U"]

    assert row["eligible_buildings"] == 2
    assert row["pct_meets_3_30_300"] == 50.0
    assert row["eligible_dwellings"] == 101.0
    assert row["pct_dwellings_meets_3_30_300"] == pytest.approx(99.01, abs=0.01)
    assert row["pass_dwellings_meets_3_30_300"] == 100.0
    assert row["fail_dwellings_meets_3_30_300"] == 1.0


def test_the_unweighted_reading_is_untouched_by_the_weights():
    """Adding counts must not move a single building-counted figure."""
    df = _evaluated()
    plain = summarise_rule(df.drop(columns=[WEIGHT_COLUMN]), "unit")
    weighted = _summary(df).reset_index()

    shared = [c for c in plain.columns]
    pd.testing.assert_frame_equal(plain[shared], weighted[shared])


def test_nothing_is_weighted_until_a_weight_is_asked_for():
    """A frame that happens to carry counts is still summarised by building."""
    summary = summarise_rule(_evaluated(), "unit")
    assert not [c for c in summary.columns if "dwellings" in c]


def test_the_unit_is_named_in_every_weighted_column():
    """`residents` and `dwellings` are not interchangeable, so the column says which."""
    row = _summary(_evaluated(), unit="residents").loc["U"]
    assert row["eligible_residents"] == 101.0
    assert "pct_residents_meets_30" in row.index
    assert not [c for c in row.index if "dwellings" in c]


def test_every_weighted_percentage_names_its_own_denominator():
    summary = _summary(_evaluated()).reset_index()
    denominators = rule_denominators(list(summary.columns))

    assert denominators["pct_dwellings_meets_3_30_300"] == "evaluated_dwellings_meets_3_30_300"
    assert denominators["pct_meets_3_30_300"] == "evaluated_meets_3_30_300"


# ------------------------------------------------------------------- coverage

def test_a_building_with_no_count_is_not_a_building_with_no_dwellings():
    """An uncounted building leaves the weighted reading rather than diluting it."""
    df = pd.concat([_evaluated(), pd.DataFrame({
        "building_id": ["unknown"], "unit": ["U"], WEIGHT_COLUMN: [None],
        "meets_3": [False], "meets_30": [False], "meets_300": [False], "meets_3_30_300": [False],
    })], ignore_index=True)
    row = _summary(df).loc["U"]

    assert row["eligible_buildings"] == 3
    assert row["unweighted_buildings"] == 1
    assert row["eligible_dwellings"] == 101.0, "an uncounted building adds no dwellings"
    assert row["pct_dwellings_meets_3_30_300"] == pytest.approx(99.01, abs=0.01)
    assert row["pct_meets_3_30_300"] == pytest.approx(33.33, abs=0.01), "but it is still a building"


def test_a_recorded_zero_is_a_measurement_not_a_gap():
    """0 dwellings is data: the building is counted, and contributes nothing."""
    df = pd.concat([_evaluated(), pd.DataFrame({
        "building_id": ["shed"], "unit": ["U"], WEIGHT_COLUMN: [0.0],
        "meets_3": [False], "meets_30": [False], "meets_300": [False], "meets_3_30_300": [False],
    })], ignore_index=True)
    row = _summary(df).loc["U"]

    assert row["unweighted_buildings"] == 0
    assert row["eligible_dwellings"] == 101.0
    assert row["pct_dwellings_meets_3_30_300"] == pytest.approx(99.01, abs=0.01)


def test_an_unknown_criterion_keeps_its_dwellings_out_of_the_pass_rate():
    """A null flag is unknown by dwelling exactly as it is by building."""
    df = _evaluated()
    df["meets_3_30_300"] = df["meets_3_30_300"].astype("object")
    df.loc[1, "meets_3_30_300"] = None
    row = _summary(df).loc["U"]

    assert row["evaluated_dwellings_meets_3_30_300"] == 100.0
    assert row["unknown_dwellings_meets_3_30_300"] == 1.0
    assert row["fail_dwellings_meets_3_30_300"] == 0.0
    assert row["pct_dwellings_meets_3_30_300"] == 100.0


def test_fractional_counts_survive_the_roll_up():
    """Residents apportioned from a census block are not whole people per building."""
    df = _evaluated()
    df[WEIGHT_COLUMN] = [250.5, 2.25]
    row = _summary(df, unit="residents").loc["U"]

    assert row["eligible_residents"] == pytest.approx(252.75)
    assert row["pass_residents_meets_3_30_300"] == pytest.approx(250.5)
    assert row["eligible_buildings"] == 2, "building counts stay exact integers"


# ------------------------------------------------------------------- the record

def test_the_record_states_the_unit_the_source_the_year_and_the_coverage():
    cfg = _cfg(column="dwellings", unit="dwellings", year=2021, source="ONS 2021 Census")
    df = pd.concat([_evaluated(), pd.DataFrame({
        "building_id": ["unknown"], "unit": ["U"], WEIGHT_COLUMN: [None], "meets_3_30_300": [True],
    })], ignore_index=True)

    record = weight_record(cfg, df)
    assert record["unit"] == "dwellings"
    assert record["source"] == "ONS 2021 Census"
    assert record["reference_year"] == 2021
    assert record["read_from"] == "the buildings layer"
    assert record["represented"] == 101.0
    assert (record["buildings_counted"], record["buildings_total"]) == (2, 3)
    assert record["coverage_pct"] == pytest.approx(66.67, abs=0.01)


def test_the_record_reads_the_same_from_the_unit_summary():
    """The unit parquet states identical provenance without re-reading the buildings."""
    cfg = _cfg(column="dwellings")
    df = pd.concat([_evaluated(), pd.DataFrame({
        "building_id": ["unknown"], "unit": ["U"], WEIGHT_COLUMN: [None], "meets_3_30_300": [True],
    })], ignore_index=True)

    per_building = weight_record(cfg, df)
    per_unit = weight_record(cfg, _summary(df).reset_index())
    assert per_unit == per_building


def test_no_record_where_nothing_was_weighted():
    assert weight_record(_cfg(), _evaluated()) is None


# ------------------------------------------------------------------ the weights

def _footprints(**extra) -> gpd.GeoDataFrame:
    frame = {"building_id": ["10001", "10002"], "geometry": [box(0, 0, 1, 1), box(2, 2, 3, 3)]}
    frame.update(extra)
    return gpd.GeoDataFrame(frame, crs=CRS)


def test_a_count_on_the_buildings_layer_becomes_the_weight():
    out = attach_building_weights(_footprints(homes=[100, 1]), _cfg(column="homes"))
    assert out[WEIGHT_COLUMN].tolist() == [100.0, 1.0]


def test_a_count_from_its_own_file_joins_on_the_building_id(tmp_path):
    """Ids are read as text: a zero-padded id inferred as a number loses its padding,
    and `0010023` then matches no footprint at all."""
    path = tmp_path / "dwellings.csv"
    path.write_text("toid,dwellings\n0010023,40\n0010024,2\n")
    footprints = _footprints()
    footprints["building_id"] = ["0010023", "0010024"]

    out = attach_building_weights(footprints, _cfg(column="dwellings", path=str(path)))
    assert out[WEIGHT_COLUMN].tolist() == [40.0, 2.0]


def test_a_building_the_file_does_not_mention_keeps_a_null_weight(tmp_path):
    path = tmp_path / "dwellings.csv"
    path.write_text("toid,dwellings\n10001,40\n")
    out = attach_building_weights(_footprints(), _cfg(column="dwellings", path=str(path)))

    assert out[WEIGHT_COLUMN].tolist()[0] == 40.0
    assert pd.isna(out[WEIGHT_COLUMN].tolist()[1])


def test_two_rows_for_one_building_are_refused(tmp_path):
    """Summing them would invent dwellings wherever a file merely repeats a building."""
    path = tmp_path / "dwellings.csv"
    path.write_text("toid,dwellings\n10001,40\n10001,5\n")

    with pytest.raises(ValueError, match="more than one dwellings count"):
        attach_building_weights(_footprints(), _cfg(column="dwellings", path=str(path)))


def test_a_negative_count_is_unmeasured_not_zero(warnings_during):
    with warnings_during() as captured:
        out = attach_building_weights(_footprints(homes=[-3, 1]), _cfg(column="homes"))

    assert pd.isna(out[WEIGHT_COLUMN].tolist()[0])
    assert any("negative" in m for m in captured)


def test_a_count_that_matches_nothing_says_so(tmp_path, warnings_during):
    path = tmp_path / "dwellings.csv"
    path.write_text("toid,dwellings\nsomewhere-else,40\n")
    with warnings_during() as captured:
        out = attach_building_weights(_footprints(), _cfg(column="dwellings", path=str(path)))

    assert out[WEIGHT_COLUMN].isna().all()
    assert any("matched no building" in m for m in captured)


def test_a_missing_weight_column_says_where_to_look(tmp_path):
    with pytest.raises(ValueError, match="not in the buildings layer"):
        attach_building_weights(_footprints(), _cfg(column="homes"))

    path = tmp_path / "dwellings.csv"
    path.write_text("toid,flats\n10001,40\n")
    with pytest.raises(ValueError, match=r"no column\(s\) \['homes'\]"):
        attach_building_weights(_footprints(), _cfg(column="homes", path=str(path)))


def test_nothing_is_attached_when_no_weight_is_configured():
    out = attach_building_weights(_footprints(homes=[100, 1]), _cfg())
    assert WEIGHT_COLUMN not in out.columns


# --------------------------------------------------------------- configuration

def _write_config(tmp_path, weights_yaml: str) -> Path:
    path = tmp_path / "config.yaml"
    path.write_text(
        "study_area_name: t\ncrs: EPSG:27700\n"
        "data: {buildings: b.gpkg, parks_sites: p, parks_access: a, roads: r, census_boundaries: c}\n"
        "columns: {building_id: toid, geo_levels: [unit]}\n"
        f"output: {{base_dir: {tmp_path}}}\n{weights_yaml}"
    )
    return path


def test_a_weights_block_loads(tmp_path):
    from verdance import load_config

    cfg = load_config(_write_config(tmp_path, (
        "weights:\n  column: dwellings\n  path: dwellings.csv\n  id_column: toid\n"
        "  unit: residents\n  year: 2021\n  source: ONS\n"
    )))
    assert (cfg.weights.column, cfg.weights.unit, cfg.weights.year) == ("dwellings", "residents", 2021)
    assert cfg.weights.id_column == "toid" and cfg.weights.source == "ONS"


def test_an_unweighted_study_is_the_default(tmp_path):
    from verdance import load_config

    cfg = load_config(_write_config(tmp_path, ""))
    assert cfg.weights.column is None and cfg.weights.unit == "dwellings"


@pytest.mark.parametrize("block,message", [
    ("weights:\n  path: d.csv\n", "needs weights.column"),
    ("weights:\n  column: d\n  unit: people\n", "weights.unit must be one of"),
    ("weights:\n  column: d\n  id_column: toid\n", "only applies to weights.path"),
    ("weights:\n  column: d\n  year: '2021ish'\n", "weights.year must be a whole year"),
    ("weights:\n  column: d\n  units: dwellings\n", "Unknown weights keys"),
    ("weights:\n  column: ''\n", "must be a non-empty string"),
])
def test_an_incomplete_weights_block_is_refused(tmp_path, block, message):
    """Silently publishing nothing is the one outcome a study cannot audit."""
    from verdance import load_config

    with pytest.raises(ValueError, match=message):
        load_config(_write_config(tmp_path, block))


# --------------------------------------------------------------- end to end

pyspark = pytest.importorskip("pyspark")


def _views(spark, weights=(100.0, 1.0)):
    from verdance.merge import compute_compliance  # noqa: F401  (import cost only once Spark is up)

    spark.createDataFrame(pd.DataFrame({
        "building_id": ["tower", "house"], "tree_count_50m": [5, 0],
        "distance_euclidean": [100.0, 100.0],
    })).createOrReplaceTempView("t3_300")
    spark.createDataFrame(pd.DataFrame({
        "building_id": ["tower", "house"], "unit": ["U", "U"],
    })).createOrReplaceTempView("boundaries_buildings_overlay")
    spark.createDataFrame(pd.DataFrame({
        "unit": ["U"], "canopy_cover": [40.0],
    })).createOrReplaceTempView("t30")
    buildings = pd.DataFrame({"building_id": ["tower", "house"]})
    if weights is not None:
        buildings[WEIGHT_COLUMN] = list(weights)
    spark.createDataFrame(buildings).createOrReplaceTempView("buildings")


@pytest.mark.spark
def test_the_weighted_figures_reach_the_parquet_and_the_summary(spark, tmp_path):
    """The wiring, not the arithmetic: a weighted run must publish both readings."""
    from verdance.merge import compute_compliance

    _views(spark)
    (tmp_path / "database").mkdir(exist_ok=True)
    cfg = _cfg(tmp_path, column="dwellings", year=2021, source="Census")

    summary = compute_compliance(spark, cfg, "unit", "unit", [50], [], rule_t3_buffer=50).toPandas()
    assert summary["pct_meets_3_30_300"].iloc[0] == 50.0
    assert summary["pct_dwellings_meets_3_30_300"].iloc[0] == pytest.approx(99.01, abs=0.01)

    import pyarrow.parquet as pq
    meta = pq.read_schema(tmp_path / "database" / "T3_30_300_buildings.parquet").metadata
    import json
    record = json.loads(meta[b"verdance_weights"])
    assert record["unit"] == "dwellings" and record["reference_year"] == 2021
    assert record["represented"] == 101.0 and record["coverage_pct"] == 100.0
    out = pd.read_parquet(tmp_path / "database" / "T3_30_300_buildings.parquet")
    assert out[WEIGHT_COLUMN].tolist() == [100.0, 1.0], "the weight travels with the building"


@pytest.mark.spark
def test_a_cache_without_the_weight_column_says_to_rebuild(spark, tmp_path, warnings_during):
    """Configuring weights after the cache was built must not fail silently."""
    from verdance.merge import compute_compliance

    _views(spark, weights=None)
    (tmp_path / "database").mkdir(exist_ok=True)
    cfg = _cfg(tmp_path, column="dwellings")

    with warnings_during() as captured:
        summary = compute_compliance(spark, cfg, "unit", "unit", [50], [], rule_t3_buffer=50).toPandas()

    assert any("--rebuild_cache" in m for m in captured)
    assert summary["pct_meets_3_30_300"].iloc[0] == 50.0
    assert not [c for c in summary.columns if "dwellings" in c]
