"""Which satellite images count: one set of settings from the config, the command and the source's defaults."""

import pytest

from verdance.config.schema import SpectralConfig
from verdance.optional.spectral import date_windows
from verdance.optional.spectral_settings import parse_composite, resolve, sensor_name

PERIOD = ("2024-01-01", "2024-12-31")


# ------------------------------------------------------------------ source


def test_the_open_archive_is_the_default_and_screens_each_pixel():
    s = resolve(SpectralConfig())
    assert (s.source, s.max_cloud, s.cloud_mask, s.composite) == ("aws", 60.0, "scl", "median")
    assert s.windows == [("2024-01-01", "2025-01-01")]  # the whole of 2024
    assert s.indexes == ["NDVI", "NDWI", "NDBI"]


def test_earth_engine_keeps_the_defaults_earlier_studies_were_made_with():
    s = resolve(SpectralConfig(source="earth_engine"))
    assert (s.max_cloud, s.cloud_mask, s.composite) == (10.0, "cloud_score_plus", "max")
    assert s.imagery_ee_path == "COPERNICUS/S2_HARMONIZED"
    assert s.windows == [PERIOD] and (s.cloud_score_threshold, s.cloud_score_band) == (0.6, "cs_cdf")


def test_settings_only_earth_engine_has_select_it_when_no_source_is_named():
    assert resolve(SpectralConfig(cloud_mask="cloud_score_plus")).source == "earth_engine"
    assert resolve(SpectralConfig(cloud_score_threshold=0.5)).source == "earth_engine"
    assert resolve(SpectralConfig(cloud_score_band="cs")).source == "earth_engine"
    assert resolve(SpectralConfig(), imagery_ee_path="LANDSAT/LC09/C02/T1_L2").source == "earth_engine"


@pytest.mark.parametrize("options", [{"cloud_mask": "cloud_score_plus"}, {"imagery_ee_path": "COPERNICUS/S2_HARMONIZED"}])
def test_the_open_archive_refuses_what_only_earth_engine_has(options):
    with pytest.raises(ValueError, match="earth_engine"):
        resolve(SpectralConfig(source="aws"), **options)


def test_a_command_option_wins_over_the_config():
    spec = SpectralConfig(max_cloud=30, composite="max", indexes=["EVI"], min_observations=2)
    s = resolve(spec, max_cloud=80.0, composite="p90", indexes=["NDVI"], min_observations=4)
    assert (s.max_cloud, s.composite, s.indexes, s.min_observations) == (80.0, "p90", ["NDVI"], 4)
    s = resolve(spec)
    assert (s.max_cloud, s.composite, s.indexes, s.min_observations) == (30.0, "max", ["EVI"], 2)


# ------------------------------------------------------------------ when


def test_whole_years():
    assert date_windows(*PERIOD, years=[2023, 2021]) == [("2021-01-01", "2022-01-01"), ("2023-01-01", "2024-01-01")]


def test_months_of_each_year():
    assert date_windows(*PERIOD, years=[2022, 2023], months=[8, 6, 7]) == [
        ("2022-06-01", "2022-09-01"), ("2023-06-01", "2023-09-01"),
    ]


def test_separate_months_are_separate_windows_and_december_ends_with_the_year():
    assert date_windows(*PERIOD, years=[2023], months=[1, 2, 5, 12]) == [
        ("2023-01-01", "2023-03-01"), ("2023-05-01", "2023-06-01"), ("2023-12-01", "2024-01-01"),
    ]


def test_months_within_a_period_are_cut_to_it():
    assert date_windows("2022-06-15", "2023-07-10", months=[6, 7]) == [
        ("2022-06-15", "2022-08-01"), ("2023-06-01", "2023-07-10"),
    ]


def test_months_outside_the_period_are_refused():
    with pytest.raises(ValueError, match="months"):
        date_windows("2024-01-01", "2024-03-01", months=[7])


def test_a_period_that_ends_before_it_starts_is_refused():
    with pytest.raises(ValueError, match="end_date"):
        resolve(SpectralConfig(), start_date="2025-01-01")


@pytest.mark.parametrize("value", ["2024-13-01", "last year", 2024])
def test_a_date_that_is_not_one_is_refused(value):
    with pytest.raises(ValueError, match="start_date"):
        resolve(SpectralConfig(start_date=value))


def test_a_season_and_months_cannot_both_say_which_part_of_the_year():
    with pytest.raises(ValueError, match="months"):
        resolve(SpectralConfig(season_start="04-01", season_end="09-30", years=[2023], months=[5]))


def test_dates_on_the_command_replace_the_years_and_season_of_the_config():
    spec = SpectralConfig(season_start="04-01", season_end="09-30", years=[2022, 2023])
    assert resolve(spec, start_date="2020-01-01", end_date="2020-02-01").windows == [("2020-01-01", "2020-02-01")]


def test_years_on_the_command_keep_the_season_of_the_config():
    spec = SpectralConfig(season_start="04-01", season_end="09-30", years=[2022, 2023])
    assert resolve(spec, years=[2021]).windows == [("2021-04-01", "2021-10-01")]


def test_years_and_dates_cannot_both_be_given_on_the_command():
    with pytest.raises(ValueError, match="years.*start_date"):
        resolve(SpectralConfig(), years=[2023], start_date="2024-01-01")


def test_years_before_sentinel_2_load_until_a_source_without_them_is_used():
    """A Landsat study names its collection on the command, which the config cannot know."""
    spec = SpectralConfig(years=[2010])
    assert resolve(spec, loading=True).windows == [("2010-01-01", "2011-01-01")]
    assert resolve(spec, imagery_ee_path="LANDSAT/LT05/C02/T1_L2").source == "earth_engine"
    with pytest.raises(ValueError, match="2010"):
        resolve(spec)


def test_months_on_the_command_replace_the_season_of_the_config():
    spec = SpectralConfig(season_start="04-01", season_end="09-30", years=[2022])
    assert resolve(spec, months=[1]).windows == [("2022-01-01", "2022-02-01")]


def test_a_season_on_the_command_replaces_the_months_of_the_config():
    spec = SpectralConfig(years=[2022], months=[1])
    assert resolve(spec, season_start="10-01", season_end="03-31").windows == [("2022-10-01", "2023-04-01")]


# ------------------------------------------------------------------ the rest


@pytest.mark.parametrize("value,expected", [("max", 1.0), ("median", 0.5), ("p90", 0.9), ("p5", 0.05), ("mean", None)])
def test_a_composite_is_a_mean_or_a_quantile(value, expected):
    assert parse_composite(value) == expected


@pytest.mark.parametrize("value", ["p0", "p100", "p", "90", "mode", None, 90])
def test_an_unknown_composite_is_refused(value):
    with pytest.raises(ValueError, match="composite"):
        parse_composite(value)


@pytest.mark.parametrize("field,value,message", [
    ("source", "google", "source"), ("max_cloud", 120, "max_cloud"), ("max_cloud", "low", "max_cloud"),
    ("max_cloud", True, "max_cloud"), ("months", [0], "months"), ("months", 6, "months"), ("months", ["June"], "months"),
    ("indexes", [], "spectral indices"), ("indexes", "NDVI", "spectral indices"), ("indexes", ["NDVI", "NDVI"], "spectral indices"),
    ("composite", "average", "composite"), ("min_observations", 0, "min_observations"), ("cloud_mask", "fmask", "cloud_mask"),
    ("years", [1990], "years"),
])
def test_a_setting_that_cannot_be_used_is_refused_by_name(field, value, message):
    with pytest.raises(ValueError, match=message):
        resolve(SpectralConfig(**{field: value}))


def test_the_record_says_what_was_used_and_leaves_out_what_was_not():
    aws = resolve(SpectralConfig()).params()
    assert aws["source"] == "aws" and aws["cloud_coverage"] == 60.0 and aws["windows"] == [["2024-01-01", "2025-01-01"]]
    assert "imagery_ee_path" not in aws and "cloud_score_threshold" not in aws
    gee = resolve(SpectralConfig(source="earth_engine")).params()
    assert gee["source"] == "earth_engine" and gee["imagery_ee_path"] == "COPERNICUS/S2_HARMONIZED"
    assert gee["cloud_score_threshold"] == 0.6


def test_the_sensor_is_named_for_either_source():
    assert sensor_name({"source": "aws"}) == "Sentinel-2 L2A"
    assert sensor_name({"imagery_ee_path": "LANDSAT/LC09/C02/T1_L2"}) == "LANDSAT/LC09/C02/T1_L2"
    assert sensor_name({}) is None
