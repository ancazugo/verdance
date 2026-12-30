"""`Spectral` and `run-all` with the open archive: no account, every filter reachable, and one record of it all."""

import json

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import box
from test_spectral_archive import CLOUD, LEFT, N, TOP, UTM, _Catalogue, _ndvi, item  # noqa: F401
from typer.testing import CliRunner

from verdance import cli
from verdance.optional import spectral_archive as archive, spectral_raster
from verdance.run_all import plan_steps


@pytest.fixture
def study(tmp_path, item, monkeypatch):  # noqa: F811
    """A config with two districts, and three images of them: June 2023, June 2024 and a cloudy August 2024."""
    monkeypatch.setattr(spectral_raster, "PAD_M", 0)
    monkeypatch.setattr("verdance.optional.spectral.setup_gee", lambda *a: pytest.fail("Earth Engine was asked"))
    catalogue = _Catalogue([
        item("2023-06-10", nir=0.15), item("2024-06-10", nir=0.45), item("2024-08-10", nir=0.45, scl=CLOUD),
    ])
    monkeypatch.setattr(archive, "_post", catalogue)
    gpd.GeoDataFrame(
        {"district": ["D1", "D1", "D2"], "ward": ["W1", "W2", "W3"]},
        geometry=[box(LEFT + a, TOP - 160, LEFT + b, TOP) for a, b in ((0, 40), (40, 80), (80, 160))], crs=UTM,
    ).to_parquet(tmp_path / "areas.parquet")

    def config(spectral="", extra=""):
        path = tmp_path / "cfg.yaml"
        path.write_text(
            f"study_area_name: X\ncrs: {UTM}\ndata: {{census_boundaries: {tmp_path / 'areas.parquet'}}}\n"
            f"columns: {{geo_levels: [district, ward]}}\noutput: {{base_dir: {tmp_path / 'out'}}}\n"
            f"spectral: {{indexes: [NDVI]{', ' + spectral if spectral else ''}}}\n{extra}"
        )
        return path

    return config, tmp_path / "out", catalogue


def _run(path, *args, code=0):
    result = CliRunner().invoke(cli.app, ["run", "-c", str(path), "-p", "Spectral", *args])
    assert result.exit_code == code, result.output
    return result.output


def _ward(out, ward, district="D1"):
    return pd.read_csv(out / "Spectral" / f"Spectral_{district}.csv").set_index("ward").loc[ward]


def test_a_study_without_an_account_gets_its_indices_and_its_map(study):
    config, out, _ = study
    _run(config())
    assert _ward(out, "W1")["NDVI"] == pytest.approx(_ndvi(0.05, 0.45), abs=1e-3)
    assert _ward(out, "W3", "D2")["clear_observations"] == 1
    assert pd.read_csv(out / "Spectral" / "Spectral_D1.csv").columns.tolist() == ["district", "ward", "NDVI", "clear_observations"]
    assert (out / "database" / "spectral_raster.tif").exists()


def test_the_record_says_which_images_were_used(study):
    config, out, _ = study
    _run(config("max_cloud: 40"))
    manifest = json.loads((out / "Spectral" / "_manifest.json").read_text())
    assert manifest["params"]["source"] == "aws" and manifest["params"]["cloud_coverage"] == 40
    assert manifest["observed_dates"]["D1"] == {"scenes": 2, "days": 2, "first": "2024-06-10", "last": "2024-08-10"}


def test_years_and_months_can_be_chosen_in_the_config_or_on_the_command(study):
    config, out, catalogue = study
    _run(config("years: [2023], months: [6]"))
    assert _ward(out, "W1")["NDVI"] == pytest.approx(_ndvi(0.05, 0.15), abs=1e-3)
    _run(config("years: [2023], months: [6]"), "--years", "2024", "--years", "2023", "--composite", "max")
    assert _ward(out, "W1")["NDVI"] == pytest.approx(_ndvi(0.05, 0.45), abs=1e-3)
    assert _ward(out, "W1")["clear_observations"] == 2
    catalogue.asked.clear()
    _run(config(), "--max_cloud", "35")
    assert [b["query"]["eo:cloud_cover"]["lte"] for b in catalogue.asked if "query" in b] == [35]


def test_no_matching_image_is_one_clear_line(study):
    config, _, _ = study
    output = _run(config("years: [2024], months: [1]"), code=1)
    assert "no image of this area from 2024-01-01 to 2024-01-31" in output and "Traceback" not in output


def test_a_setting_that_cannot_be_used_is_one_clear_line(study):
    config, _, _ = study
    assert "composite" in _run(config(), "--composite", "typical", code=1)


def test_one_region_is_measured_without_reading_the_images_again(study):
    config, out, catalogue = study
    _run(config())
    catalogue.asked.clear()
    (out / "Spectral" / "Spectral_D2.csv").unlink()
    _run(config(), "--geo_code", "D2")
    assert catalogue.asked == [] and _ward(out, "W3", "D2")["clear_observations"] == 1


def test_no_overwrite_never_keeps_numbers_of_other_settings(study):
    config, out, _ = study
    _run(config(), "--years", "2023")
    _run(config(), "--years", "2024", "--no-overwrite")
    assert _ward(out, "W1")["NDVI"] == pytest.approx(_ndvi(0.05, 0.45), abs=1e-3)


def test_a_filter_that_leaves_no_image_keeps_the_last_results(study):
    config, out, _ = study
    _run(config())
    _run(config(), "--years", "2020", code=1)
    assert (out / "database" / "spectral_raster.tif").exists() and _ward(out, "W1")["clear_observations"] == 1


def test_a_grid_run_does_not_ignore_other_satellite_options(study):
    config, _, _ = study
    _run(config())
    grid = ("--dggs", "h3", "--dggs_resolution", "9")
    assert "composite" in _run(config(), *grid, "--composite", "typical", code=1)
    output = _run(config(), *grid, "--years", "2023", code=1)
    assert "without --dggs" in output and "Traceback" not in output


def test_earth_engine_still_needs_its_boundaries_and_says_there_is_another_way(study):
    config, _, _ = study
    output = _run(config("source: earth_engine"), code=1)
    assert "gee_boundaries_asset" in output and "aws" in output


def test_run_all_needs_no_earth_engine_for_satellite_images(study, monkeypatch):
    config, _, _ = study
    monkeypatch.delenv("GEE_PROJECT_NAME", raising=False)
    monkeypatch.setattr("verdance.utils.constants.get_gee_project_name", lambda: None)
    steps = {s.name: s for s in plan_steps(cli.load_config(config()))}
    assert steps["Spectral"].skip is None
    steps = {s.name: s for s in plan_steps(cli.load_config(config("source: earth_engine")))}
    assert "gee_boundaries_asset" in steps["Spectral"].skip


def _dry_run(path, *args):
    result = CliRunner().invoke(cli.app, ["run-all", "-c", str(path), "--dry_run", *args])
    assert result.exit_code == 0, result.output
    return result.output


def test_a_dry_run_counts_the_images_before_anything_is_downloaded(study):
    config, out, _ = study
    assert "2 from 2 days, 2024-06-10 to 2024-08-10, at most 60% cloudy" in _dry_run(config())
    assert "1 from 1 days, 2023-06-10 to 2023-06-10" in _dry_run(config(), "--years", "2023")
    assert "none match" in _dry_run(config(), "--months", "2")
    assert not (out / "database" / "spectral_raster.tif").exists()


def test_a_dry_run_works_without_a_connection(study, monkeypatch):
    config, _, _ = study
    monkeypatch.setattr(archive, "RETRY_WAIT_S", 0)
    monkeypatch.setattr(archive, "_post", _Catalogue([], fail=99))
    assert "could not be counted" in _dry_run(config())


def test_run_all_hands_every_satellite_option_to_the_step(study, monkeypatch):
    config, _, _ = study
    seen = {}
    monkeypatch.setattr("verdance.run_all.run_steps", lambda steps, *a, **k: seen.update({s.name: s for s in steps}) or 0)
    options = ["--years", "2022", "--years", "2023", "--season_start", "10-01", "--season_end", "03-31", "--max_cloud", "30.0",
               "--cloud_mask", "none", "--min_observations", "3", "--composite", "p90", "--spectral_indexes", "EVI",
               "--spectral_source", "aws"]
    result = CliRunner().invoke(cli.app, ["run-all", "-c", str(config()), *options])
    assert result.exit_code == 0, result.output
    args = " ".join(seen["Spectral"].args)
    for flag, value in zip(options[::2], options[1::2]):
        assert f"{flag} {value}" in args
    assert "--years" not in " ".join(seen["T30"].args)
