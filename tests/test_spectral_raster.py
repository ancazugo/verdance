"""The satellite composite saved as one 10 m raster, and districts too large for one request.

Earth Engine is replaced by a stand-in whose pixel values are a function of
where the pixel is, so a tile put in the wrong place gives the wrong number.
"""

import sys
import types

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import rasterio
from rasterio.windows import Window
from shapely.geometry import box
from typer.testing import CliRunner

from verdance.optional import spectral, spectral_raster
from verdance.optional.spectral_raster import (
    NODATA,
    download_spectral_raster,
    fetch_window,
    grid_windows,
    raster_grid,
    raster_params,
)

CRS = "EPSG:27700"
X0, Y0 = 530000, 180000
BANDS = ("NDVI", "NDWI", "NDBI", "clear_observations")
PARAMS = {
    "source": "earth_engine", "windows": [["2024-01-01", "2024-12-31"]], "imagery_ee_path": "COPERNICUS/S2_HARMONIZED",
    "cloud_coverage": 60.0, "spectral_indexes": ["NDVI", "NDWI", "NDBI"], "composite": "max",
    "cloud_mask": "cloud_score_plus", "cloud_score_band": "cs_cdf", "cloud_score_threshold": 0.6,
    "mask_shadows": True, "min_observations": 1,
}


class EEException(Exception):
    pass


def _boundary(*boxes):
    return gpd.GeoDataFrame({"code": range(len(boxes))}, geometry=[box(*b) for b in boxes], crs=CRS)


def _values(transform, width, height):
    """(4, h, w): NDVI follows x, NDWI follows y, so every pixel says where it belongs."""
    xs = transform["translateX"] + 10 * (np.arange(width) + 0.5)
    ys = transform["translateY"] - 10 * (np.arange(height) + 0.5)
    x, y = np.meshgrid(xs, ys)
    return np.stack([x % 10007 / 10007, y % 10007 / 10007, np.full_like(x, 0.1), np.full_like(x, 7.0)])


class FakeEarthEngine:
    """Serves pixels, and fails as Earth Engine does above `limit` pixels a side."""

    def __init__(self, limit=10_000, fail_with=None, cloudy=False):
        self.limit, self.fail_with, self.cloudy, self.requests = limit, fail_with, cloudy, []

    def compute_pixels(self, request):
        size = request["grid"]["dimensions"]
        w, h = size["width"], size["height"]
        self.requests.append((w, h))
        if self.fail_with:
            raise EEException(self.fail_with)
        if max(w, h) > self.limit:
            raise EEException("User memory limit exceeded.")
        values = _values(request["grid"]["affineTransform"], w, h)
        if self.cloudy:
            values[:3], values[3] = NODATA, 0
        out = np.zeros((h, w), dtype=[(b, "f4") for b in BANDS])
        for b, v in zip(BANDS, values):
            out[b] = v
        return out


class _Image:
    def toFloat(self):
        return self

    def unmask(self, _value):
        return self


@pytest.fixture
def earth_engine(monkeypatch):
    def use(**kw):
        fake = FakeEarthEngine(**kw)
        ee = types.ModuleType("ee")
        ee.data = types.SimpleNamespace(computePixels=fake.compute_pixels)
        ee.Geometry = types.SimpleNamespace(Polygon=lambda coords: coords)
        ee.Feature = lambda geom: geom
        ee.FeatureCollection = lambda features: features
        monkeypatch.setitem(sys.modules, "ee", ee)
        monkeypatch.setattr(spectral_raster, "build_collection", lambda *a, **k: "collection")
        monkeypatch.setattr(spectral_raster, "composite_indices", lambda *a, **k: _Image())
        return fake

    return use


def _expected(grid, window):
    t = grid.transform
    origin = {"translateX": t.c + 10 * window.col_off, "translateY": t.f - 10 * window.row_off}
    return _values(origin, int(window.width), int(window.height)).astype("float32")


# --------------------------------------------------------------------------
# The grid
# --------------------------------------------------------------------------
def test_grid_is_utm_ten_metre_and_covers_the_padded_area():
    area = _boundary((X0, Y0, X0 + 2000, Y0 + 3000))
    grid = raster_grid(area, pad_m=1000)
    assert grid.crs == "EPSG:32630"
    assert (grid.transform.a, grid.transform.e) == (10, -10)
    assert grid.transform.c % 10 == 0 and grid.transform.f % 10 == 0
    minx, miny, maxx, maxy = area.to_crs(grid.crs).total_bounds
    assert grid.transform.c <= minx - 1000 and grid.transform.f >= maxy + 1000
    assert grid.transform.c + 10 * grid.width >= maxx + 1000
    assert grid.transform.f - 10 * grid.height <= miny - 1000


def test_windows_far_from_the_study_area_are_not_requested():
    area = _boundary((X0, Y0, X0 + 500, Y0 + 500), (X0 + 30000, Y0 + 30000, X0 + 30500, Y0 + 30500))
    grid = raster_grid(area)
    windows = grid_windows(grid, area, tile_px=512)
    full = -(-grid.width // 512) * -(-grid.height // 512)
    assert 2 <= len(windows) < full / 2
    assert all(w.col_off + w.width <= grid.width and w.row_off + w.height <= grid.height for w in windows)


# --------------------------------------------------------------------------
# One window
# --------------------------------------------------------------------------
def test_a_window_over_the_memory_limit_is_split_and_reassembled(earth_engine):
    fake = earth_engine(limit=256)
    grid = raster_grid(_boundary((X0, Y0, X0 + 8000, Y0 + 8000)))
    window = Window(0, 0, 512, 500)
    assert np.array_equal(fetch_window(_Image(), grid, window), _expected(grid, window))
    assert fake.requests[0] == (512, 500) and len(fake.requests) == 5


def test_a_window_that_never_fits_raises_instead_of_splitting_for_ever(earth_engine):
    fake = earth_engine(limit=1)
    grid = raster_grid(_boundary((X0, Y0, X0 + 8000, Y0 + 8000)))
    with pytest.raises(EEException, match="memory"):
        fetch_window(_Image(), grid, Window(0, 0, 256, 256), min_px=64)
    assert len(fake.requests) == 3  # 256, 128, 64


def test_other_earth_engine_errors_are_raised(earth_engine):
    fake = earth_engine(fail_with="Collection asset not found")
    grid = raster_grid(_boundary((X0, Y0, X0 + 500, Y0 + 500)))
    with pytest.raises(EEException, match="not found"):
        fetch_window(_Image(), grid, Window(0, 0, 200, 200))
    assert len(fake.requests) == 1


# --------------------------------------------------------------------------
# The file
# --------------------------------------------------------------------------
def test_bands_are_named_and_parameters_are_stored(earth_engine, tmp_path):
    earth_engine()
    area = _boundary((X0, Y0, X0 + 8000, Y0 + 3000))
    path = download_spectral_raster(area, tmp_path / "r.tif", PARAMS)
    grid = raster_grid(area)
    with rasterio.open(path) as src:
        assert src.descriptions == BANDS
        assert src.crs.to_epsg() == 32630 and src.nodata == NODATA
        assert src.overviews(1) == [2, 4, 8, 16]
        # every tile landed where it belongs
        assert np.array_equal(src.read(), _expected(grid, Window(0, 0, grid.width, grid.height)))
    assert raster_params(path) == PARAMS
    assert [p.name for p in tmp_path.iterdir()] == ["r.tif"]


def test_never_seen_clear_differs_from_not_fetched(earth_engine, tmp_path):
    earth_engine(cloudy=True)
    area = _boundary((X0, Y0, X0 + 500, Y0 + 500), (X0 + 20000, Y0 + 20000, X0 + 20500, Y0 + 20500))
    path = download_spectral_raster(area, tmp_path / "r.tif", PARAMS)
    with rasterio.open(path) as src:
        ndvi, clear = src.read(1), src.read(4)
    assert (ndvi == NODATA).all()
    assert set(np.unique(clear)) == {NODATA, 0.0}
    assert clear[-100, 100] == 0  # beside the first unit
    assert clear[100, 100] == NODATA  # far from both


def test_matching_raster_is_reused_without_overwrite(earth_engine, tmp_path):
    area = _boundary((X0, Y0, X0 + 500, Y0 + 500))
    earth_engine()
    path = download_spectral_raster(area, tmp_path / "r.tif", PARAMS)
    fake = earth_engine()
    download_spectral_raster(area, path, PARAMS, overwrite=False)
    assert fake.requests == []
    download_spectral_raster(area, path, {**PARAMS, "composite": "median"}, overwrite=False)
    assert fake.requests and raster_params(path)["composite"] == "median"
    fake.requests.clear()
    moved = _boundary((X0 + 5000, Y0, X0 + 5500, Y0 + 500))
    download_spectral_raster(moved, path, {**PARAMS, "composite": "median"}, overwrite=False)
    assert fake.requests, "a raster of another area must not be reused"


def test_a_failed_download_removes_a_raster_from_other_settings_only(earth_engine, tmp_path):
    area = _boundary((X0, Y0, X0 + 500, Y0 + 500))
    earth_engine()
    path = download_spectral_raster(area, tmp_path / "r.tif", PARAMS)
    earth_engine(fail_with="Too many requests")
    with pytest.raises(EEException):
        download_spectral_raster(area, path, PARAMS)
    assert path.exists()
    with pytest.raises(EEException):
        download_spectral_raster(area, path, {**PARAMS, "composite": "median"})
    assert not path.exists() and list(tmp_path.iterdir()) == []


def test_a_file_that_is_not_our_raster_has_no_parameters(tmp_path):
    assert raster_params(tmp_path / "missing.tif") is None
    (tmp_path / "broken.tif").write_bytes(b"not a tiff")
    assert raster_params(tmp_path / "broken.tif") is None


# --------------------------------------------------------------------------
# Districts too large for one request
# --------------------------------------------------------------------------
def _measure(limit, requests):
    def measure(units):
        asked = list("abcdefg") if units is None else list(units)
        requests.append(asked)
        if len(asked) > limit:
            raise EEException("User memory limit exceeded.")
        return [{"OA": u, "NDVI": ord(u) / 200} for u in asked]

    return measure


def test_a_district_over_the_memory_limit_is_measured_in_halves():
    requests = []
    rows = spectral.reduce_units(_measure(2, requests), lambda: list("abcdefg"))
    assert sorted(r["OA"] for r in rows) == list("abcdefg")
    assert all(r["NDVI"] == ord(r["OA"]) / 200 for r in rows)


def test_a_district_that_fits_is_one_request_and_its_units_are_not_listed():
    requests = []
    spectral.reduce_units(_measure(7, requests), lambda: pytest.fail("no need to list the units"))
    assert len(requests) == 1


def test_a_single_unit_over_the_limit_is_an_error():
    with pytest.raises(EEException, match="memory"):
        spectral.reduce_units(_measure(0, []), lambda: ["a"])


def test_another_error_is_not_retried_in_halves():
    def measure(_units):
        raise EEException("Asset not found")

    with pytest.raises(EEException, match="not found"):
        spectral.reduce_units(measure, lambda: pytest.fail("must not split"))


# --------------------------------------------------------------------------
# The command
# --------------------------------------------------------------------------
def _study(tmp_path):
    db = tmp_path / "database"
    db.mkdir()
    gpd.GeoDataFrame({"LSOA": ["A", "B"]}, geometry=[box(X0, Y0, X0 + 100, Y0 + 100), box(X0 + 100, Y0, X0 + 200, Y0 + 100)],
                     crs=CRS).to_parquet(db / "census_boundaries.parquet")
    cfg = tmp_path / "cfg.yaml"
    cfg.write_text(
        f"study_area_name: T\ncrs: {CRS}\ngee_boundaries_asset: a/b\nspectral: {{source: earth_engine}}\n"
        f"data: {{census_boundaries: {db / 'census_boundaries.parquet'}}}\ncolumns: {{geo_levels: [LSOA]}}\n"
        f"output: {{base_dir: {tmp_path}}}\n"
    )
    return cfg


@pytest.fixture
def run_spectral(tmp_path, monkeypatch):
    from verdance import cli

    cfg = _study(tmp_path)
    monkeypatch.setattr(spectral, "setup_gee", lambda project=None: None)

    def fake_region(code, *a, output_dir, **kw):
        df = pd.DataFrame({"LSOA": [code], "NDVI": [0.4]})
        df.to_csv(output_dir / f"Spectral_{code}.csv", index=False)
        return df

    monkeypatch.setattr(spectral, "process_geo_code", fake_region)

    def run(*args):
        from loguru import logger

        try:
            return CliRunner().invoke(cli.app, ["run", "-c", str(cfg), "-p", "Spectral", *args])
        finally:
            logger.remove()
            logger.add(sys.stderr)

    return run


def test_spectral_saves_the_raster_with_the_manifests_parameters(run_spectral, earth_engine, tmp_path):
    from verdance.utils.manifest import read_module_status

    earth_engine()
    res = run_spectral("--cloud_coverage", "60")
    assert res.exit_code == 0, res.output
    params = raster_params(tmp_path / "database" / "spectral_raster.tif")
    assert params == read_module_status(tmp_path / "Spectral").params and params["cloud_coverage"] == 60


def test_raster_failure_keeps_census_outputs_and_exits_1(run_spectral, earth_engine, tmp_path):
    from verdance.utils.manifest import read_module_status

    earth_engine(fail_with="Too many requests")
    res = run_spectral()
    assert res.exit_code == 1
    assert {p.name for p in (tmp_path / "Spectral").glob("*.csv")} == {"Spectral_A.csv", "Spectral_B.csv"}
    assert set(read_module_status(tmp_path / "Spectral").succeeded) == {"A", "B"}


@pytest.mark.parametrize("args", [("--geo_code", "A"), ("--no-spectral_raster",)])
def test_one_region_or_an_opt_out_leaves_the_raster_alone(run_spectral, earth_engine, tmp_path, args):
    fake = earth_engine()
    assert run_spectral(*args).exit_code == 0
    assert fake.requests == [] and not (tmp_path / "database" / "spectral_raster.tif").exists()
