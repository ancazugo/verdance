"""Satellite composites from the open Sentinel-2 archive, on small local images and no network."""

import numpy as np
import pytest
import rasterio
from affine import Affine
from rasterio.windows import Window
from shapely.geometry import box

from verdance.optional import spectral_archive as archive
from verdance.optional.spectral_raster import NODATA, RasterGrid

UTM = "EPSG:32630"
LEFT, TOP, N = 500_000, 5_800_000, 16
GRID = RasterGrid(UTM, Affine(10, 0, LEFT, 0, -10, TOP), N, N)
ALL = Window(0, 0, N, N)
VEG, SHADOW, CLOUD = 4, 3, 9


def _write(path, values, res, crs=UTM, left=LEFT, top=TOP):
    values = np.asarray(values, dtype="uint16")
    with rasterio.open(path, "w", driver="GTiff", height=values.shape[0], width=values.shape[1], count=1, dtype="uint16",
                       crs=crs, transform=Affine(res, 0, left, 0, -res, top), nodata=0) as dst:
        dst.write(values, 1)
    return str(path)


@pytest.fixture
def item(tmp_path):
    """Builds a catalogue entry with its images on disk. Band values are reflectances."""
    made = []

    def build(day, *, red=0.05, nir=0.45, scl=VEG, tile="30UYC", c1=True, applied=None, baseline="05.10", offset=0.1,
              missing=(), cover=None, **where):
        folder = tmp_path / f"s{len(made)}"
        folder.mkdir()
        assets = {}
        for name, value in (("red", red), ("nir", nir)):
            dn = np.round(np.broadcast_to(np.asarray(value, dtype=float), (N, N)) * 10_000 + offset * 10_000)
            if cover is not None:
                dn = np.where(cover, dn, 0)
            href = str(folder / "gone.tif") if name in missing else _write(folder / f"{name}.tif", dn, 10, **where)
            assets[name] = {"href": href, "raster:bands": [{"nodata": 0, "scale": 0.0001, "offset": -0.1}]}
        classes = np.broadcast_to(np.asarray(scl), (N // 2, N // 2))
        if cover is not None:
            classes = np.where(cover[::2, ::2], classes, 0)
        assets["scl"] = {"href": _write(folder / "scl.tif", classes, 20, **where)}
        properties = {"datetime": f"{day}T11:10:00Z", "grid:code": f"MGRS-{tile}", "eo:cloud_cover": 5.0,
                      "s2:processing_baseline": baseline, "updated": "2024-01-01T00:00:00Z"}
        if applied is not None:
            properties["earthsearch:boa_offset_applied"] = applied
        made.append({
            "id": f"S2_{tile}_{day}_{len(made)}", "collection": archive.COLLECTIONS[0 if c1 else 1], "assets": assets,
            "properties": properties, "geometry": box(-180, -89, 180, 89).__geo_interface__,
        })
        return made[-1]

    return build


def _block(items, *, indexes=("NDVI",), composite="median", window=ALL, grid=GRID, **options):
    scenes = archive.choose_scenes([archive.parse_scene(i) for i in items])
    problems = archive.Problems(expected=len(scenes))
    out = archive.block_composite(archive.by_day(scenes), grid, window, list(indexes), composite,
                                  cloud_mask=options.pop("cloud_mask", "scl"), mask_shadows=options.pop("mask_shadows", True),
                                  problems=problems)
    return out, problems


def _ndvi(red, nir):
    return (nir - red) / (nir + red)


# ------------------------------------------------------------------ brightness


def test_brightness_values_are_converted_with_the_offset_the_images_carry(item):
    (ndvi, days), _ = _block([item("2024-06-01")])
    assert ndvi == pytest.approx(_ndvi(0.05, 0.45), abs=1e-3)
    assert (days == 1).all()


def test_an_offset_already_applied_is_not_applied_again(item):
    # the older collection lists the offset in its metadata although its pixels already have it
    (ndvi, _), _ = _block([item("2022-06-01", c1=False, applied=True, offset=0.0)])
    assert ndvi == pytest.approx(_ndvi(0.05, 0.45), abs=1e-3)


def test_images_from_before_the_offset_existed_have_none(item):
    (ndvi, _), _ = _block([item("2018-06-01", c1=False, applied=False, baseline="02.08", offset=0.0)])
    assert ndvi == pytest.approx(_ndvi(0.05, 0.45), abs=1e-3)


@pytest.mark.parametrize("day, written, stored", [
    ("2022-02-10", "2022-02-10", 0.1),  # as delivered, with the offset still in it
    ("2022-02-10", "2022-06-08", 0.0),  # reached the archive after it began to correct images
    ("2022-07-10", None, 0.0),  # flagged like the first two, although corrected
])
def test_the_offset_of_early_2022_goes_by_when_the_file_was_written(item, monkeypatch, day, written, stored):
    image = item(day, c1=False, applied=False, baseline="04.00", offset=stored)
    monkeypatch.setattr(archive, "_post", _Catalogue([image]))
    monkeypatch.setattr(archive, "_written", lambda url: written or pytest.fail("no need to ask"))
    scenes = archive.search_scenes(box(-3, 52, -2, 53), [("2022-01-01", "2023-01-01")], 60)
    out = archive.block_composite(archive.by_day(scenes), GRID, ALL, ["NDVI"], "max", problems=archive.Problems(expected=1))
    assert out[0] == pytest.approx(_ndvi(0.05, 0.45), abs=1e-3)


def test_brightness_below_zero_does_not_leave_the_range_of_the_index(item):
    (ndvi, _), _ = _block([item("2024-06-01", red=-0.02, nir=0.3)], composite="max")
    assert np.isfinite(ndvi).all() and (ndvi <= 1).all()


# ------------------------------------------------------------------ clouds


def test_a_cloudy_pixel_counts_for_neither_the_value_nor_the_days(item):
    scl = np.full((8, 8), VEG)
    scl[:4] = CLOUD
    (ndvi, days), _ = _block([item("2024-06-01"), item("2024-06-11", red=0.4, nir=0.42, scl=scl)], composite="mean")
    both = (_ndvi(0.05, 0.45) + _ndvi(0.4, 0.42)) / 2
    assert ndvi[:8] == pytest.approx(_ndvi(0.05, 0.45), abs=1e-3) and (days[:8] == 1).all()
    assert ndvi[8:] == pytest.approx(both, abs=1e-3) and (days[8:] == 2).all()


def test_ground_never_seen_clear_is_unknown_and_not_low(item):
    (ndvi, days), _ = _block([item("2024-06-01", scl=CLOUD)])
    assert (ndvi == NODATA).all() and (days == 0).all()


def test_shadow_is_left_out_only_when_asked(item):
    image = item("2024-06-01", scl=SHADOW)
    assert (_block([image])[0][1] == 0).all()
    assert (_block([image], mask_shadows=False)[0][1] == 1).all()


def test_without_a_cloud_mask_clouds_stay_but_missing_ground_does_not(item):
    cover = np.ones((N, N), bool)
    cover[:, :8] = False
    (_, days), _ = _block([item("2024-06-01", scl=CLOUD, cover=cover)], cloud_mask="none")
    assert (days[:, :8] == 0).all() and (days[:, 8:] == 1).all()


# ------------------------------------------------------------------ days and tiles


def test_two_tiles_of_one_pass_are_one_image_of_the_day(item):
    left = np.ones((N, N), bool)
    left[:, 10:] = False
    images = [item("2024-06-01", cover=left), item("2024-06-01", tile="31UCT", red=0.2, nir=0.3)]
    (ndvi, days), _ = _block(images)
    assert (days == 1).all()
    assert ndvi[:, :10] == pytest.approx(_ndvi(0.05, 0.45), abs=1e-3)
    assert ndvi[:, 10:] == pytest.approx(_ndvi(0.2, 0.3), abs=1e-3)


def test_a_tile_in_the_neighbouring_projection_lands_in_the_right_place(item):
    from rasterio.warp import transform

    (x,), (y,) = transform(UTM, "EPSG:32631", [LEFT], [TOP])
    step = np.linspace(0.1, 0.8, N)
    wide = {"crs": "EPSG:32631", "left": round(x, -1) - 40, "top": round(y, -1) + 40}
    (ndvi, days), _ = _block([item("2024-06-01", nir=step, **wide)])
    seen = days > 0
    assert 0.2 < seen.mean() < 1
    rows = [np.diff(r[s]) for r, s in zip(ndvi, seen) if s.sum() > 2]
    assert rows and all((d >= 0).all() for d in rows)


def test_the_reprocessed_image_replaces_the_older_one_of_that_tile_and_day(item):
    old = item("2024-06-01", c1=False, applied=True, offset=0.0, red=0.3)
    new = item("2024-06-01")
    only_old = item("2022-06-01", c1=False, applied=True, offset=0.0)
    chosen = archive.choose_scenes([archive.parse_scene(i) for i in (old, new, only_old)])
    assert {s.id for s in chosen} == {new["id"], only_old["id"]}


def test_a_part_of_a_larger_area_is_read_where_it_is(item):
    step = np.linspace(0.1, 0.8, N)
    (whole, _), _ = _block([item("2024-06-01", nir=step)])
    (part, _), _ = _block([item("2024-06-01", nir=step)], window=Window(4, 2, 6, 5))
    assert part == pytest.approx(whole[2:7, 4:10])


# ------------------------------------------------------------------ composites and indices


@pytest.mark.parametrize("composite,expected", [("max", 0.8), ("median", 0.4), ("mean", 0.45), ("p75", 0.6), ("p90", 0.72)])
def test_what_a_pixel_keeps_of_its_values(composite, expected):
    values = np.array([0.8, 0.2, np.nan, 0.4], dtype="float32").reshape(4, 1, 1)
    if composite == "mean":
        expected = (0.8 + 0.2 + 0.4) / 3
    assert archive.composite_of(values.copy(), composite)[0, 0] == pytest.approx(expected, abs=1e-6)


def test_the_composite_of_nothing_is_unknown():
    assert np.isnan(archive.composite_of(np.full((2, 1, 1), np.nan, dtype="float32"), "median")).all()


def test_index_formulas_are_those_earth_engine_runs_use():
    bands = {"N": 0.4, "R": 0.1, "B": 0.05, "G": 0.08, "S1": 0.2}
    needed, compute = archive.index_functions(["NDVI", "EVI", "NDWI", "NDBI"])
    assert set(needed) == set(bands)
    ndvi, evi, ndwi, ndbi = compute({k: np.array([v]) for k, v in bands.items()})
    assert ndvi[0] == pytest.approx(0.6) and ndwi[0] == pytest.approx(-0.32 / 0.48)
    assert evi[0] == pytest.approx(2.5 * 0.3 / (0.4 + 0.6 - 0.375 + 1)) and ndbi[0] == pytest.approx(-0.2 / 0.6)


@pytest.mark.parametrize("name,message", [("NDXI", "NDXI"), ("kNDVI", "kNDVI"), ("DpRVIHH", "DpRVIHH")])
def test_an_index_the_images_cannot_give_is_refused_by_name(name, message):
    with pytest.raises(ValueError, match=message):
        archive.index_functions(["NDVI", name])


# ------------------------------------------------------------------ images that cannot be read


def test_an_unreadable_image_is_left_out_and_counted(item, monkeypatch):
    monkeypatch.setattr(archive, "RETRY_WAIT_S", 0)
    (ndvi, days), problems = _block([item("2024-06-01"), item("2024-06-11", missing=("nir",))])
    assert (days == 1).all() and ndvi == pytest.approx(_ndvi(0.05, 0.45), abs=1e-3)
    assert len(problems.unread) == 1


def test_too_many_unreadable_images_stop_the_run():
    problems = archive.Problems(expected=20)
    problems.add("a", "gone")
    problems.check()
    problems.add("b", "gone")
    with pytest.raises(RuntimeError, match="2 of 20"):
        problems.check()


def test_a_run_without_one_readable_image_is_not_a_result():
    problems = archive.Problems(expected=1)
    problems.add("a", "gone")
    with pytest.raises(RuntimeError, match="1 of 1"):
        problems.check()


def test_only_a_missing_file_is_not_asked_for_again(monkeypatch):
    monkeypatch.setattr(archive, "RETRY_WAIT_S", 0)
    tries = []

    def fail(message):
        def opened(address):
            tries.append(address)
            raise rasterio.errors.RasterioIOError(message)
        return opened

    for message, expected in (("HTTP response code: 404", 1), ("S2A_20240412.tif: not recognised", archive.TRIES)):
        tries.clear()
        monkeypatch.setattr(archive.rasterio, "open", fail(message))
        with pytest.raises(rasterio.errors.RasterioError):
            archive._read("x.tif", GRID, ALL)
        assert len(tries) == expected


# ------------------------------------------------------------------ the catalogue


class _Catalogue:
    """Answers searches page by page, as the archive's search service does."""

    def __init__(self, items, fail=0):
        self.items, self.fail, self.asked = items, fail, []

    def __call__(self, url, body):
        self.asked.append(body)
        if self.fail:
            self.fail -= 1
            raise archive.requests.ConnectionError("no route")
        start = int(body.get("next", 0))
        hits = [i for i in self.items if i["collection"] in body["collections"]
                and body["datetime"].split("/")[0] <= i["properties"]["datetime"] <= body["datetime"].split("/")[1]]
        links = [{"rel": "next", "href": url, "body": body | {"next": start + 2}}] if len(hits) > start + 2 else []
        return {"features": hits[start:start + 2], "links": links}


def test_every_page_of_every_window_is_searched(item, monkeypatch):
    images = [item(f"{y}-06-{d:02d}") for y in (2022, 2023) for d in (1, 6, 11, 16, 21)] + [item("2022-12-01")]
    monkeypatch.setattr(archive, "_post", _Catalogue(images))
    found = archive.search_scenes(box(-3, 52, -2, 53), [("2022-06-01", "2022-07-01"), ("2023-06-01", "2023-06-21")], 60)
    assert sorted(s.day for s in found) == [f"2022-06-{d:02d}" for d in (1, 6, 11, 16, 21)] + [f"2023-06-{d:02d}" for d in (1, 6, 11, 16)]


def test_images_over_the_cloud_limit_are_not_used(item, monkeypatch):
    clear, cloudy = item("2024-06-01"), item("2024-06-11")
    cloudy["properties"]["eo:cloud_cover"] = 36
    monkeypatch.setattr(archive, "_post", _Catalogue([clear, cloudy]))
    found = archive.search_scenes(box(-3, 52, -2, 53), [("2024-01-01", "2025-01-01")], 35)
    assert [s.id for s in found] == [clear["id"]]


def test_an_image_too_cloudy_once_reprocessed_does_not_come_back_in_its_older_version(item, monkeypatch):
    new, old = item("2024-06-01"), item("2024-06-01", c1=False, applied=True, offset=0.0)
    new["properties"]["eo:cloud_cover"], old["properties"]["eo:cloud_cover"] = 61, 59
    monkeypatch.setattr(archive, "_post", _Catalogue([new, old]))
    assert archive.search_scenes(box(-3, 52, -2, 53), [("2024-01-01", "2025-01-01")], 60) == []


def test_a_reply_too_large_for_the_service_is_asked_for_in_smaller_pages(item, monkeypatch):
    monkeypatch.setattr(archive, "RETRY_WAIT_S", 0)
    catalogue = _Catalogue([item("2024-06-01")])

    def post(url, body):
        if body["limit"] > 30:
            reply = archive.requests.Response()
            reply.status_code = 502
            reply.raise_for_status()
        return catalogue(url, body)

    monkeypatch.setattr(archive, "_post", post)
    assert len(archive.search_scenes(box(-3, 52, -2, 53), [("2024-01-01", "2025-01-01")], 60)) == 1


def test_an_area_across_the_180th_meridian_is_not_searched_around_the_globe(item, monkeypatch):
    import geopandas as gpd

    from verdance.optional.spectral_raster import find_scenes, raster_grid

    islands = gpd.GeoDataFrame(geometry=[box(179.6, -17.2, 179.95, -16.7), box(-179.98, -17.2, -179.8, -16.7)], crs=4326).to_crs(3832)
    catalogue = _Catalogue([item("2024-06-01")])
    monkeypatch.setattr(archive, "_post", catalogue)
    assert len(find_scenes(islands, _settings().params())) == 1
    boxes = {tuple(b["bbox"]) for b in catalogue.asked}
    assert len(boxes) == 2 and all(east - west < 1 for west, _, east, _ in boxes)
    grid = raster_grid(islands)
    assert grid.crs in ("EPSG:32760", "EPSG:32701") and grid.width < 10_000


def test_images_beside_the_study_area_are_not_used(item, monkeypatch):
    beside, over = item("2024-06-01"), item("2024-06-11")
    beside["geometry"] = box(0, 52, 1, 53).__geo_interface__
    monkeypatch.setattr(archive, "_post", _Catalogue([beside, over]))
    assert [s.id for s in archive.search_scenes(box(-3, 52, -2, 53), [("2024-01-01", "2025-01-01")], 60)] == [over["id"]]


def test_a_search_is_tried_again_after_a_dropped_connection(item, monkeypatch):
    monkeypatch.setattr(archive, "RETRY_WAIT_S", 0)
    monkeypatch.setattr(archive, "_post", _Catalogue([item("2024-06-01")], fail=2))
    assert len(archive.search_scenes(box(-3, 52, -2, 53), [("2024-01-01", "2025-01-01")], 60)) == 1


def test_what_the_images_were_is_recorded(item):
    scenes = [archive.parse_scene(i) for i in (item("2024-06-11"), item("2024-06-01"), item("2024-06-01", tile="31UCT"))]
    assert archive.observed(scenes) == {"scenes": 3, "days": 2, "first": "2024-06-01", "last": "2024-06-11"}


# ------------------------------------------------------------------ the raster and the areas measured from it


@pytest.fixture
def city(item, monkeypatch):
    """Two areas side by side, the west one split in two parts, and a month of images over them."""
    import geopandas as gpd

    from verdance.optional import spectral_raster

    left, top = LEFT, TOP
    parts = [box(left, top - 160, left + 40, top), box(left + 40, top - 160, left + 80, top), box(left + 80, top - 160, left + 160, top)]
    boundary = gpd.GeoDataFrame({"city": ["C"] * 3, "area": ["west", "west", "east"]}, geometry=parts, crs=UTM)
    nir = np.where(np.arange(N) < 8, 0.45, 0.15)
    images = [item("2024-06-01", nir=nir), item("2024-06-11", nir=nir), item("2024-06-21", nir=nir, scl=CLOUD)]
    catalogue = _Catalogue(images)
    monkeypatch.setattr(archive, "_post", catalogue)
    # the fixture's images are 160 m wide, so no margin
    monkeypatch.setattr(spectral_raster, "PAD_M", 0)
    return boundary, catalogue


def _settings(**options):
    from verdance.config.schema import SpectralConfig
    from verdance.optional.spectral_settings import resolve

    return resolve(SpectralConfig(indexes=["NDVI"], years=[2024], **options))


def test_the_raster_holds_the_composite_and_says_how_it_was_made(city, tmp_path):
    from verdance.optional.spectral_raster import download_spectral_raster, raster_dates, raster_params

    boundary, _ = city
    path = download_spectral_raster(boundary, tmp_path / "s.tif", _settings().params())
    with rasterio.open(path) as src:
        assert src.descriptions == ("NDVI", "clear_observations") and src.nodata == NODATA
        ndvi, days = src.read()
    assert ndvi[:, :8] == pytest.approx(_ndvi(0.05, 0.45), abs=1e-3)
    assert ndvi[:, 8:] == pytest.approx(_ndvi(0.05, 0.15), abs=1e-3)
    assert (days == 2).all()
    assert raster_params(path) == _settings().params()
    assert raster_dates(path) == {"scenes": 3, "days": 3, "first": "2024-06-01", "last": "2024-06-21"}


def test_a_period_without_images_is_an_error_that_names_the_filters(city, tmp_path):
    from verdance.optional.spectral_raster import download_spectral_raster

    params = _settings(months=[1], max_cloud=20).params()
    with pytest.raises(ValueError, match=r"2024-01-01 to 2024-01-31.*20"):
        download_spectral_raster(city[0], tmp_path / "s.tif", params)
    assert not list(tmp_path.glob("*.tif"))


def test_areas_are_measured_from_the_raster_and_an_area_in_parts_is_one(city, tmp_path):
    from verdance.optional.spectral_raster import download_spectral_raster, measure_areas

    boundary, _ = city
    path = download_spectral_raster(boundary, tmp_path / "s.tif", _settings().params())
    table = measure_areas(path, boundary, "area").set_index("area")
    assert sorted(table.index) == ["east", "west"]
    assert table.loc["west", "NDVI"] == pytest.approx(_ndvi(0.05, 0.45), abs=1e-3)
    assert table.loc["east", "NDVI"] == pytest.approx(_ndvi(0.05, 0.15), abs=1e-3)
    assert (table["clear_observations"] == 2).all()
    assert measure_areas(path, boundary, "area", min_observations=3)["NDVI"].isna().all()


def test_a_raster_of_the_same_settings_is_kept_without_asking_the_archive(city, tmp_path):
    from verdance.optional.spectral_raster import download_spectral_raster

    boundary, catalogue = city
    download_spectral_raster(boundary, tmp_path / "s.tif", _settings().params())
    catalogue.asked.clear()
    download_spectral_raster(boundary, tmp_path / "s.tif", _settings().params(), overwrite=False)
    assert catalogue.asked == []


def test_a_failed_download_leaves_the_raster_the_areas_were_measured_from(city, tmp_path):
    from verdance.optional.spectral_raster import download_spectral_raster, raster_params

    path = download_spectral_raster(city[0], tmp_path / "s.tif", _settings().params())
    with pytest.raises(ValueError):
        download_spectral_raster(city[0], path, _settings(months=[1]).params())
    assert raster_params(path) == _settings().params()


def test_an_area_whose_outline_crosses_itself_is_still_measured(city, tmp_path):
    import geopandas as gpd
    from shapely.geometry import Polygon

    from verdance.optional.spectral_raster import download_spectral_raster, measure_areas

    path = download_spectral_raster(city[0], tmp_path / "s.tif", _settings().params())
    x, y = LEFT, TOP - 160
    bow = Polygon([(x, y), (x + 80, y + 160), (x + 80, y), (x, y + 160)])
    areas = gpd.GeoDataFrame({"area": ["west"] * 2}, geometry=[bow, box(x, y, x + 80, y + 100)], crs=UTM)
    assert measure_areas(path, areas, "area")["NDVI"].iloc[0] == pytest.approx(_ndvi(0.05, 0.45), abs=1e-3)


def test_blocks_get_smaller_as_the_number_of_days_grows():
    from verdance.optional.spectral_raster import block_size

    assert block_size(days=60, indexes=3) == 1024
    assert block_size(days=2000, indexes=3) < 512
    assert all(block_size(d, i) % 256 == 0 for d in (1, 50, 400, 5000) for i in (1, 3, 10))


def test_rasters_from_before_there_was_a_choice_are_earth_engine_s(tmp_path):
    from verdance.optional.spectral_raster import PARAMS_TAG, raster_params

    with rasterio.open(tmp_path / "old.tif", "w", driver="GTiff", height=1, width=1, count=1, dtype="float32") as dst:
        dst.update_tags(**{PARAMS_TAG: '{"composite": "max"}'})
    assert raster_params(tmp_path / "old.tif") == {"source": "earth_engine", "composite": "max"}
