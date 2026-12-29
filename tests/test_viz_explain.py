"""What each dashboard metric is, how it was measured, and which ones stay out of the list."""

import pytest

pytest.importorskip("duckdb")

from verdance.viz.catalog import build_catalog, describe
from verdance.viz.explain import GROUPS, explain, explain_study_canopy, is_bookkeeping, metric_basis, metric_group, present
from verdance.viz.store import connect, ensure_store, read_meta
from verdance.viz.texts import texts
from viz_fixtures import make_config, make_outputs

KEYS = ("what", "how", "source", "read")


@pytest.mark.parametrize("name,basis", [
    ("canopy_cover", "area"), ("total_trees", "area"), ("NDVI", "area"), ("n_buildings", "area"),
    ("clear_observations", "area"),
    ("tree_count_50m", "building_mean"), ("mean_tree_count_50m", "building_mean"),
    ("visible_trees_ground_50m", "building_mean"), ("building_canopy_cover_100m", "building_mean"),
    ("park_distance_euclidean", "building_mean"), ("share_visible_100m", "building_mean"),
    ("water_distance", "building_mean"), ("mean_criteria_met", "building_mean"),
    ("pct_meets_3_30_300", "building_share"), ("pct_dwellings_meets_30", "building_share"),
])
def test_basis_of_area_metrics(name, basis):
    assert metric_basis(name, "LSOA21CD") == basis


def test_basis_of_buildings_and_pixels():
    assert metric_basis("tree_count_50m", "buildings") == "building"
    assert metric_basis("NDVI", "satellite") == "pixel"


def test_groups_name_how_the_number_came_about():
    assert metric_group("canopy_cover", "area") == "area"
    assert metric_group("tree_count_50m", "building_mean") == "building_mean"
    assert metric_group("pct_meets_3", "building_share") == "building_share"
    assert metric_group("meets_3_30_300", "building") == "rule"
    assert metric_group("criteria_met", "building") == "rule"
    assert metric_group("tree_count_50m", "building") == "trees"
    assert metric_group("visible_trees_50m", "building") == "trees"
    assert metric_group("building_canopy_cover_100m", "building") == "canopy"
    assert metric_group("distance_euclidean", "building") == "parks"
    assert metric_group("building_height", "building") == "building"


def test_bookkeeping_is_hidden_and_results_are_not():
    for n in ("evaluated_meets_3", "pass_meets_30", "fail_meets_300", "unknown_meets_3_30_300",
              "evaluated_dwellings_meets_3", "eligible_dwellings", "unweighted_buildings",
              "eligible_buildings", "canopy_cover_min", "canopy_cover_max", "heightless_crown_pct",
              "mean_unit_canopy_cover", "pct_meets_3_proximity", "meets_3_30_300_proximity",
              "pct_dwellings_meets_3_proximity", "criteria_met_proximity", "mean_criteria_met_proximity"):
        assert is_bookkeeping(n, "proximity"), n
    for n in ("canopy_cover", "pct_meets_3", "pct_meets_3_visibility", "clear_observations", "criteria_met",
              "tree_count_50m", "total_trees"):
        assert not is_bookkeeping(n, "proximity"), n


def test_no_rule_reading_is_hidden_when_the_run_does_not_say_which_it_used():
    assert not is_bookkeeping("meets_3_proximity", None)
    assert not is_bookkeeping("meets_3_visibility", None)


def test_an_average_says_it_was_measured_at_each_building():
    e = explain("tree_count_50m", "Merge", "building_mean")
    assert "each building" in e["how"] and "average" in e["how"].lower()


def test_the_view_share_is_not_described_as_an_average_of_buildings_in_merge():
    # Merge takes it over all building-tree pairs, so a building with many trees counts for more
    assert "every pair of a building and a tree" in explain("share_visible_50m", "Merge", "building_mean")["how"]


def test_satellite_explanation_names_the_runs_dates_and_composite():
    e = explain("NDVI", "Spectral", "pixel", {"windows": [["2024-01-01", "2024-12-31"]], "composite": "max"})
    assert "1 January 2024 to 30 December 2024" in e["how"] and "highest" in e["how"]
    assert "greenest" in e["read"]
    median = explain("NDVI", "Spectral", "pixel", {"windows": [["2024-01-01", "2024-12-31"]], "composite": "median"})
    assert "highest" not in median["how"] and "greenest" not in median["read"]


def test_the_yearly_peak_is_not_read_as_water():
    """Cambridge fields peak above 0 in NDWI when bare or wet, without being open water."""
    record = {"windows": [["2024-01-01", "2024-12-31"]], "composite": "max"}
    for index in ("NDWI", "NDBI"):
        assert "bare or wet for part of the period" in explain(index, "Spectral", "pixel", record)["read"]
        assert "bare or wet" not in explain(index, "Spectral", "pixel", record | {"composite": "median"})["read"]


@pytest.mark.parametrize("composite, says", [
    ("mean", "keeps its average value"), ("p90", "the value that 90% of its values stay below"),
])
def test_satellite_explanation_names_the_other_composites(composite, says):
    e = explain("NDVI", "Spectral", "pixel", {"windows": [["2024-01-01", "2024-12-31"]], "composite": composite})
    assert says in e["how"] and "greenest" not in e["read"]


def test_satellite_explanation_says_where_the_images_came_from():
    record = {"windows": [["2024-01-01", "2024-12-31"]], "sensor": "Sentinel-2 L2A", "source": "aws"}
    source = explain("NDVI", "Spectral", "pixel", record)["source"]
    assert "Sentinel-2" in source and "Amazon" in source and "Earth Engine" not in source
    old = explain("NDVI", "Spectral", "pixel", {"sensor": "COPERNICUS/S2_HARMONIZED", "windows": []})["source"]
    assert "Earth Engine" in old


def test_satellite_explanation_names_the_cloud_filter():
    record = {"windows": [["2024-01-01", "2024-12-31"]], "scene_cloud_coverage": 60.0, "cloud_mask": "scl"}
    assert "more than 60% cloudy were left out" in explain("NDVI", "Spectral", "pixel", record)["how"]
    everything = explain("NDVI", "Spectral", "pixel", record | {"scene_cloud_coverage": 100.0, "cloud_mask": "none"})["how"]
    assert "cloudy were left out" not in everything
    assert "cloud-free" not in everything and "Clouds were not removed" in everything


def test_a_period_ends_on_its_last_day():
    """The record keeps the day after the period: June is 1 June up to, not including, 1 July."""
    how = explain("NDVI", "Spectral", "pixel", {"windows": [["2024-06-01", "2024-07-01"]]})["how"]
    assert "1 June 2024 to 30 June 2024" in how
    season = explain("NDVI", "Spectral", "pixel", {"windows": [["2024-04-01", "2024-09-16"]]})["how"]
    assert "to 15 September 2024" in season


def test_satellite_explanation_without_a_record_claims_no_dates():
    e = explain("NDVI", "Spectral", "area")
    assert "None" not in " ".join(e.values()) and "period" not in e["how"]


def test_the_rules_three_says_which_trees_were_counted():
    assert "in view" in explain("meets_3", "Rule", "building", t3_metric="visibility")["what"]
    assert "in view" not in explain("meets_3", "Rule", "building", t3_metric="proximity")["what"]


def test_every_metric_in_a_store_is_explained(tmp_path):
    make_outputs(tmp_path, merged=True)
    con = connect(ensure_store(build_catalog(make_config(tmp_path))), read_only=True)
    try:
        meta = read_meta(con)
    finally:
        con.close()
    metrics = [m for layer in meta["layers"].values() for m in layer["metrics"]]
    assert metrics
    for m in metrics:
        assert not {"label", "explain"} & set(m)  # the store keeps facts, worded when the page asks
        shown = present(m, meta["spectral"], meta["t3_metric"], texts("en"))
        assert shown["label"] and all(shown["explain"][k] for k in KEYS), m["name"]
        assert m["group"] and m["basis"] and m["hidden"] in (True, False)
    dist = {m["name"]: m for m in meta["layers"]["DIST"]["metrics"]}
    assert (dist["canopy_cover"]["basis"], dist["tree_count_50m"]["basis"]) == ("area", "building_mean")
    assert meta["summary"]["medians"] and all(m["group"] and "value" in m for m in meta["summary"]["medians"])


def test_an_unknown_column_still_gets_an_honest_explanation():
    e = explain("my_column", "Other", "area")
    assert "my column" in e["what"] and e["read"]


def test_greener_ndvi_is_the_good_end():
    assert describe("NDVI", "Spectral").better == "high"


def test_every_group_has_a_place_in_the_list():
    """The page lists groups in this order; one it does not know would be lost."""
    names = ["meets_3", "tree_count_50m", "building_canopy_cover_50m", "distance_euclidean", "building_height"]
    groups = [metric_group(n, "building") for n in names]
    groups += [metric_group("x", b) for b in ("area", "building_mean", "building_share", "pixel")]
    assert groups == list(GROUPS)


def test_the_study_wide_canopy_figure_says_what_it_divides():
    e = explain_study_canopy("LSOA")
    assert "LSOA" in e["how"] and "total" in e["how"]
    assert all(e[k] for k in ("what", "how", "source", "read"))


def test_tree_counts_say_which_trees_count():
    for name in ("tree_count_50m", "visible_trees_50m"):
        assert "3 m" in explain(name, "T3", "building")["how"] and "10 m²" in explain(name, "T3", "building")["how"], name


def test_the_30_does_not_claim_canopy_around_the_building():
    """By default the rule's 30 is the canopy of the building's area, not of the ground around it."""
    for name, basis in (("meets_30", "building"), ("meets_3_30_300", "building"), ("pct_meets_30", "building_share")):
        what = explain(name, "Rule", basis)["what"]
        assert "canopy cover around it" not in what and "building's area" in what, name
