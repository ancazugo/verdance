"""The satellite raster drawn as map tiles, and what the page learns about it."""

import json
import math
import os
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import geopandas as gpd
import numpy as np
import pytest
import rasterio

pytest.importorskip("duckdb")

from verdance.viz.catalog import build_catalog
from verdance.viz.explain import explain
from verdance.viz.raster_tiles import RasterTiles, parse_ramp
from verdance.viz.server import make_handler
from verdance.viz.store import connect, ensure_store, fingerprint, read_meta
from verdance.viz.tiles import TileStore
from viz_fixtures import CRS, X0, Y0, make_config, make_outputs, make_satellite

RED, BLUE, FADED = (255, 0, 0, 255), (0, 0, 255, 255), (0xE4, 0xDF, 0xD3, 255)
STEP = "c=ff0000,0000ff&b=0.5&m=step"


def _lonlat(dx, dy):
    """Longitude and latitude `dx`, `dy` metres from the raster's centre."""
    p = gpd.GeoSeries.from_xy([X0 + 100 + dx], [Y0 + 50 + dy], crs=CRS).to_crs(4326).iloc[0]
    return p.x, p.y


def _locate(z, lon, lat):
    """(tile x, tile y, column, row) of a place on the map at zoom z."""
    n = 2**z
    fx = (lon + 180) / 360 * n
    fy = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    return int(fx), int(fy), int(fx % 1 * 256), int(fy % 1 * 256)


def _colour(tiles, lon, lat, query, band="NDVI", z=16):
    x, y, col, row = _locate(z, lon, lat)
    png = tiles.tile(band, z, x, y, parse_ramp(query))
    with rasterio.MemoryFile(png) as mem, mem.open() as img:
        assert (img.driver, img.width, img.height, img.count) == ("PNG", 256, 256, 4)
        return tuple(int(v) for v in img.read()[:, row, col])


@pytest.fixture
def tiles(tmp_path):
    (tmp_path / "database").mkdir()
    t = RasterTiles(make_satellite(tmp_path))
    yield t
    t.close()


WEST, EAST = _lonlat(-250, 0), _lonlat(250, 0)
CLOUDY, NOT_FETCHED = _lonlat(0, 400), _lonlat(0, -450)


@pytest.mark.parametrize("z", [12, 14, 16, 18])
def test_tile_pixels_take_the_class_colours_sent(tiles, z):
    assert _colour(tiles, *WEST, STEP, z=z) == RED  # 0.2
    assert _colour(tiles, *EAST, STEP, z=z) == BLUE  # 0.6


def test_zoomed_out_tiles_read_the_smaller_copies(tmp_path):
    """A whole-city tile read from the full raster takes seconds, so the overviews saved with it are used."""
    (tmp_path / "database").mkdir()
    path = make_satellite(tmp_path)
    with rasterio.open(path, "r+") as full:  # leaves the overviews at 0.2 and 0.6
        full.write(np.full((100, 100), 0.9, "float32"), 1)
    t = RasterTiles(path)
    colours = "c=ff0000,0000ff,00ff00&b=0.5,0.8&m=step"
    try:
        assert _colour(t, *WEST, colours, z=16) == (0, 255, 0, 255)
        assert _colour(t, *WEST, colours, z=11) == RED
        assert _colour(t, *EAST, colours, z=11) == BLUE
    finally:
        t.close()


def test_break_value_falls_in_the_upper_class(tiles):
    """As colorForValue does in app.js, so the legend and the map agree."""
    assert _colour(tiles, *WEST, "c=ff0000,0000ff&b=5", band="clear_observations") == BLUE


def test_continuous_colours_are_interpolated_between_the_stops(tiles):
    r, g, b, a = _colour(tiles, *WEST, "c=000000,ffffff&b=0,0.4&m=linear")
    assert r == g == b and abs(r - 128) <= 1 and a == 255
    assert _colour(tiles, *EAST, "c=000000,ffffff&b=0,0.4&m=linear") == (255, 255, 255, 255)


def test_nodata_is_transparent(tiles):
    for place in (CLOUDY, NOT_FETCHED):
        assert _colour(tiles, *place, STEP)[3] == 0
    # never seen clear is still an observation count of zero
    assert _colour(tiles, *CLOUDY, "c=ff0000,0000ff&b=1", band="clear_observations") == RED


def test_range_filter_fades_the_rest(tiles):
    assert _colour(tiles, *WEST, STEP + "&lo=0.5") == FADED
    assert _colour(tiles, *EAST, STEP + "&lo=0.5") == BLUE
    assert _colour(tiles, *EAST, STEP + "&lo=&hi=0.5") == FADED
    assert _colour(tiles, *CLOUDY, STEP + "&lo=0.5")[3] == 0


@pytest.mark.parametrize("query", [
    "", "c=", "c=zzz&b=", "c=ff0000,0000ff", "c=ff0000,0000ff&b=0.1,0.2", "c=ff0000,0000ff,00ff00&b=0.5,0.2",
    "c=ff0000,0000ff&b=nan", "c=ff0000,0000ff&b=inf", "c=ff0000,0000ff&b=x", "c=ff0000&b=0.5&m=linear",
    "c=ff0000,0000ff&b=0.5&m=cubic", STEP + "&lo=nan", STEP + "&hi=x", "c=" + ",".join(["ff0000"] * 300) + "&b=",
])
def test_bad_queries_are_refused(query):
    with pytest.raises(ValueError):
        parse_ramp(query)


def test_tile_outside_the_raster_is_empty_and_a_strange_band_is_an_error(tiles):
    assert tiles.tile("NDVI", 16, 0, 0, parse_ramp(STEP)) is None
    with pytest.raises(KeyError):
        tiles.tile("EVI", 16, 0, 0, parse_ramp(STEP))
    with pytest.raises(ValueError):
        tiles.tile("NDVI", 3, 9, 0, parse_ramp(STEP))


def test_a_new_palette_does_not_read_the_file_again(tiles):
    x, y, _, _ = _locate(16, *WEST)
    tiles.tile("NDVI", 16, x, y, parse_ramp(STEP))
    tiles._read = lambda *a: pytest.fail("read again")
    assert tiles.tile("NDVI", 16, x, y, parse_ramp("c=00ff00,ffff00&b=0.5"))


def test_pixel_returns_every_band(tiles):
    assert tiles.pixel(*EAST) == {"NDVI": pytest.approx(0.6), "NDWI": pytest.approx(-0.6), "NDBI": pytest.approx(0.1),
                                  "clear_observations": 5}
    assert tiles.pixel(*CLOUDY) == {"NDVI": None, "NDWI": None, "NDBI": None, "clear_observations": 0}
    assert tiles.pixel(*NOT_FETCHED) is None
    assert tiles.pixel(10.0, 10.0) is None


# --------------------------------------------------------------------------
# The store and the server
# --------------------------------------------------------------------------
def _serve(base):
    path = ensure_store(build_catalog(make_config(base)))
    con = connect(path, read_only=True)
    meta = read_meta(con)
    con.close()
    store = TileStore(path, meta)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(store))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return store, httpd


@pytest.fixture
def server(tmp_path):
    make_outputs(tmp_path, merged=True)
    make_satellite(tmp_path)
    store, httpd = _serve(tmp_path)
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()
    store.close()


def _get(url):
    try:
        with urllib.request.urlopen(url) as r:
            return r.status, r.headers.get("Content-Type"), r.read()
    except urllib.error.HTTPError as e:
        return e.code, None, b""


def test_catalog_describes_the_satellite_layer_with_the_rasters_own_dates(server):
    sat = json.loads(_get(server + "/api/catalog")[2])["satellite"]
    assert [m["name"] for m in sat["metrics"]] == ["NDVI", "NDWI", "NDBI", "clear_observations"]
    ndvi = sat["metrics"][0]
    assert ndvi["basis"] == "pixel" and "1 May 2023" in ndvi["explain"]["how"]
    w, s, e, n = sat["bounds"]
    assert w < WEST[0] < e and s < WEST[1] < n
    assert "path" not in sat


def test_the_page_says_a_map_came_from_the_open_archive(tmp_path):
    from verdance.optional.spectral_settings import resolve
    from verdance.viz.store import _satellite_meta

    make_outputs(tmp_path, merged=True)
    path = make_satellite(tmp_path)
    cfg = make_config(tmp_path)
    with rasterio.open(path, "r+") as dst:
        dst.update_tags(verdance_spectral=json.dumps(resolve(cfg.spectral, max_cloud=40).params()))
    explained = explain("NDVI", "Spectral", "pixel", _satellite_meta(build_catalog(cfg), ["NDVI"])["spectral"])
    assert "Amazon" in explained["source"] and "more than 40% cloudy" in explained["how"]


def test_satellite_statistics_count_the_downloaded_pixels(server):
    stats = json.loads(_get(server + "/api/stats/satellite/NDVI")[2])
    assert (stats["n"], stats["null"]) == (9000, 2000)  # the strip never downloaded is not "no data"
    assert (stats["min"], stats["max"]) == (pytest.approx(0.2), pytest.approx(0.6))
    clear = json.loads(_get(server + "/api/stats/satellite/clear_observations")[2])
    assert clear["integer"] is True and (clear["n"], clear["null"]) == (9000, 0)


def test_raster_routes(server):
    x, y, _, _ = _locate(16, *WEST)
    status, ctype, body = _get(f"{server}/raster/NDVI/16/{x}/{y}.png?{STEP}")
    assert (status, ctype) == (200, "image/png") and body.startswith(b"\x89PNG")
    assert _get(f"{server}/raster/NDVI/16/{x}/{y}.png")[0] == 400
    assert _get(f"{server}/raster/NDVI/16/{x}/{y}.png?c=ff0000,0000ff&b=nan")[0] == 400
    assert _get(f"{server}/raster/EVI/16/{x}/{y}.png?{STEP}")[0] == 404
    assert _get(f"{server}/raster/NDVI/16/0/0.png?{STEP}")[0] == 204
    lon, lat = EAST
    assert json.loads(_get(f"{server}/api/pixel/{lon}/{lat}")[2])["clear_observations"] == 5
    assert _get(f"{server}/api/pixel/10/10")[0] == 404


def test_catalog_without_a_raster_has_satellite_null(tmp_path):
    make_outputs(tmp_path, merged=True)
    store, httpd = _serve(tmp_path)
    url = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        assert json.loads(_get(url + "/api/catalog")[2])["satellite"] is None
        assert _get(f"{url}/raster/NDVI/16/0/0.png?{STEP}")[0] == 404
        assert _get(f"{url}/api/pixel/0/51")[0] == 404
    finally:
        httpd.shutdown()
        httpd.server_close()
        store.close()


def test_a_file_that_is_not_our_raster_is_ignored(tmp_path):
    make_outputs(tmp_path)
    (tmp_path / "database" / "spectral_raster.tif").write_bytes(b"half a download")
    assert build_catalog(make_config(tmp_path)).satellite is None


def test_new_raster_makes_the_store_stale(tmp_path):
    make_outputs(tmp_path)
    before = fingerprint(build_catalog(make_config(tmp_path)), True)
    raster = make_satellite(tmp_path)
    added = fingerprint(build_catalog(make_config(tmp_path)), True)
    os.utime(raster, ns=(1, 1))
    assert len({before, added, fingerprint(build_catalog(make_config(tmp_path)), True)}) == 3


def test_fixture_values_are_what_the_tests_assume(tiles):
    assert np.isclose(tiles.pixel(*WEST)["NDVI"], 0.2)
