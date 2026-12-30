"""Per-pixel cloud screening, clear-observation counts and seasonal windows (plan item 9).

Earth Engine cannot be reached from a test, so the screening and compositing
code runs here against a numpy-backed stand-in for the handful of `ee` calls it
makes. The claims about which pixels survive are then arithmetic over known
values rather than assertions about a mock.
"""

import json
import sys

import numpy as np
import pandas as pd
import pytest
from loguru import logger

from verdance.optional import spectral
from verdance.optional.spectral_settings import resolve
from verdance.optional.spectral import (
    CLOUD_SCORE_COLLECTION,
    OBSERVATIONS_COLUMN,
    date_windows,
    mark_sparse_observations,
    observation_dates,
    parse_month_day,
    screen_clouds,
    season_windows,
)


# --------------------------------------------------------------------------
# A numpy-backed `ee`
# --------------------------------------------------------------------------
def _arr(values):
    """A masked float array, keeping any mask the input already carries.

    `np.asarray` on a masked array drops the mask, which would quietly undo
    every `updateMask` the code under test performed — and make this whole file
    vacuous.
    """
    if isinstance(values, np.ma.MaskedArray):
        return np.ma.masked_invalid(values)
    return np.ma.masked_invalid(np.ma.masked_array(np.asarray(values, dtype=float)))


class FakeList:
    def __init__(self, values):
        self.values = list(values)

    def getInfo(self):
        return list(self.values)


class FakeImage:
    """One image: named bands of masked float arrays, plus properties."""

    def __init__(self, bands, properties=None):
        self.bands = {name: _arr(values) for name, values in bands.items()}
        self.properties = dict(properties or {})

    def select(self, names):
        if isinstance(names, str):
            names = [names]
        return FakeImage({name: self.bands[name] for name in names}, self.properties)

    def bandNames(self):
        return FakeList(self.bands)

    def rename(self, names):
        names = [names] if isinstance(names, str) else names
        return FakeImage(dict(zip(names, self.bands.values(), strict=True)), self.properties)

    def addBands(self, other):
        return FakeImage({**self.bands, **other.bands}, self.properties)

    def _only(self):
        (values,) = self.bands.values()
        return values

    def _flag(self, truth):
        return FakeImage({"flag": np.asarray(truth, dtype=float)}, self.properties)

    def gte(self, value):
        return self._flag(np.ma.filled(self._only() >= value, False))

    def lt(self, value):
        return self._flag(np.ma.filled(self._only() < value, False))

    def eq(self, value):
        return self._flag(np.ma.filled(self._only() == value, False))

    def Or(self, other):
        return self._flag(np.logical_or(self._only().filled(0) > 0, other._only().filled(0) > 0))

    def And(self, other):
        return self._flag(np.logical_and(self._only().filled(0) > 0, other._only().filled(0) > 0))

    def Not(self):
        return self._flag(np.logical_not(self._only().filled(0) > 0))

    def updateMask(self, mask):
        keep = np.asarray(mask._only().filled(0) > 0)
        bands = {
            name: np.ma.masked_array(values.data, mask=np.ma.getmaskarray(values) | ~keep)
            for name, values in self.bands.items()
        }
        return FakeImage(bands, self.properties)

    def unmask(self, value=0):
        return FakeImage(
            {name: np.ma.masked_array(values.filled(value), mask=False) for name, values in self.bands.items()},
            self.properties,
        )


class FakeFilter:
    def __init__(self, test):
        self.test = test


class FakeFilters:
    @staticmethod
    def lt(name, value):
        return FakeFilter(lambda props: props.get(name) is not None and props[name] < value)

    @staticmethod
    def eq(name, value):
        return FakeFilter(lambda props: props.get(name) == value)

    @staticmethod
    def date(start, end):
        return FakeFilter(lambda props: start <= props.get("date", "") < end)

    @staticmethod
    def Or(*filters):
        return FakeFilter(lambda props: any(f.test(props) for f in filters))


class FakeCollection:
    """An image collection: an ordered list of FakeImage."""

    def __init__(self, images):
        self.images = list(images)

    def filter(self, flt):
        return FakeCollection([img for img in self.images if flt.test(img.properties)])

    def filterDate(self, start, end):
        return self.filter(FakeFilters.date(start, end))

    def filterBounds(self, _geometry):
        return self

    def first(self):
        return self.images[0]

    def map(self, fn):
        return FakeCollection([fn(img) for img in self.images])

    def select(self, names):
        return FakeCollection([img.select(names) for img in self.images])

    def aggregate_array(self, key):
        return FakeList([img.properties.get(key) for img in self.images])

    def linkCollection(self, other, bands):
        by_index = {img.properties.get("system:index"): img for img in other.images}
        linked = []
        for img in self.images:
            extra = by_index.get(img.properties.get("system:index"))
            if extra is not None:  # Earth Engine drops a scene with no match
                linked.append(img.addBands(extra.select(bands)))
        return FakeCollection(linked)

    def spectralIndices(self, indexes):
        """What eemont registers, for the two indices these tests need."""
        if isinstance(indexes, str):
            indexes = [indexes]
        out = []
        for img in self.images:
            bands = dict(img.bands)
            for index in indexes:
                if index in bands:
                    continue
                if index == "NDVI":
                    nir, red = bands["B8"], bands["B4"]
                    bands["NDVI"] = (nir - red) / (nir + red)
                elif index == "NDBI":
                    swir, nir = bands["B11"], bands["B8"]
                    bands["NDBI"] = (swir - nir) / (swir + nir)
                else:
                    raise KeyError(f"fake eemont cannot compute {index}")
            out.append(FakeImage(bands, img.properties))
        return FakeCollection(out)

    def _stack(self, name):
        return np.ma.stack([img.bands[name] for img in self.images])

    def _reduce(self, fn):
        names = list(self.images[0].bands)
        return FakeImage({name: fn(self._stack(name)) for name in names}, {})

    def max(self):
        return self._reduce(lambda stack: np.ma.max(stack, axis=0))

    def median(self):
        return self._reduce(lambda stack: np.ma.median(stack, axis=0))

    def mean(self):
        return self._reduce(lambda stack: np.ma.mean(stack, axis=0))

    def reduce(self, percent):
        """A percentile, whose bands Earth Engine renames after it."""
        image = self._reduce(lambda stack: np.ma.masked_invalid(np.nanpercentile(stack.filled(np.nan), percent, axis=0)))
        return FakeImage({f"{name}_p{percent}": values for name, values in image.bands.items()})

    def count(self):
        return self._reduce(lambda stack: (~np.ma.getmaskarray(stack)).sum(axis=0).astype(float))


class FakeReducer:
    @staticmethod
    def percentile(values):
        (value,) = values
        return value


class FakeEE:
    """The `ee` surface the Spectral module touches."""

    Filter = FakeFilters
    Reducer = FakeReducer

    def __init__(self, collections=None):
        self.collections = dict(collections or {})

    def ImageCollection(self, path):
        if path not in self.collections:
            raise KeyError(f"fake ee has no collection {path!r}")
        return self.collections[path]


class _Boundary:
    """Stands in for the region feature collection, which only gets unioned."""

    def union(self):
        return self

    def geometry(self):
        return self


SCENES = "COPERNICUS/S2_SR_HARMONIZED"


def _scene(index, date, cloud_pct, b8, b4, b11, scl=None):
    bands = {"B8": b8, "B4": b4, "B11": b11}
    if scl is not None:
        bands["SCL"] = scl
    return FakeImage(bands, {"system:index": index, "date": date, "CLOUDY_PIXEL_PERCENTAGE": cloud_pct,
                             "system:time_start": _epoch_ms(date)})


def _epoch_ms(day: str) -> int:
    from datetime import datetime, timezone

    return int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp() * 1000)


#: Three pixels: [0] clear in both scenes, [1] under cloud in the second scene
#: only, [2] never seen clear. Both scenes pass a 10 % scene-level cloud filter.
def _two_scenes(with_scl=False):
    scl1 = [4, 4, 9] if with_scl else None  # 4 = vegetation, 9 = high-probability cloud
    scl2 = [4, 9, 9] if with_scl else None
    scenes = FakeCollection([
        _scene("s1", "2023-11-05", 4.0, [0.30, 0.30, 0.12], [0.10, 0.10, 0.10], [0.18, 0.18, 0.08], scl1),
        _scene("s2", "2023-12-20", 6.0, [0.32, 0.90, 0.88], [0.09, 0.88, 0.86], [0.17, 0.92, 0.90], scl2),
    ])
    score = FakeCollection([
        FakeImage({"cs_cdf": [0.95, 0.90, 0.05]}, {"system:index": "s1"}),
        FakeImage({"cs_cdf": [0.93, 0.10, 0.02]}, {"system:index": "s2"}),
    ])
    return scenes, score


@pytest.fixture
def fake_ee(monkeypatch):
    """Install the stand-in `ee` (and a no-op `eemont`) for the duration of a test."""

    def install(scenes, score):
        fake = FakeEE({SCENES: scenes, CLOUD_SCORE_COLLECTION: score})
        monkeypatch.setitem(sys.modules, "ee", fake)
        monkeypatch.setitem(sys.modules, "eemont", object())
        return fake

    return install


def _composite(scenes, score, fake_ee, indexes=("NDVI", "NDBI"), composite="max", **screening):
    fake_ee(scenes, score)
    collection = spectral.build_collection(
        _Boundary(), SCENES, [("2023-10-01", "2024-04-01")], 10.0, **screening
    )
    image = spectral.composite_indices(collection, list(indexes), composite)
    return {name: np.ma.filled(values, np.nan) for name, values in image.bands.items()}


@pytest.fixture
def warnings_during():
    """Collect loguru warnings, which do not reach pytest's caplog."""
    captured: list[str] = []
    sink = logger.add(captured.append, level="WARNING", format="{message}")
    yield captured
    logger.remove(sink)


# --------------------------------------------------------------------------
# The seasonal window
# --------------------------------------------------------------------------
def test_southern_hemisphere_season_spans_two_calendar_years():
    assert season_windows("10-01", "03-31", [2022, 2023]) == [
        ("2022-10-01", "2023-04-01"),
        ("2023-10-01", "2024-04-01"),
    ]


def test_northern_season_stays_inside_one_year():
    assert season_windows("04-01", "09-30", [2023]) == [("2023-04-01", "2023-10-01")]


def test_season_end_is_inclusive_so_the_window_closes_the_day_after():
    # Earth Engine's filterDate excludes its end, and a user writing 03-31 means
    # the 31st of March is in the season.
    (_, closes), = season_windows("03-01", "03-31", [2023])
    assert closes == "2023-04-01"


def test_leap_day_boundary_is_clamped_in_a_common_year():
    assert season_windows("12-01", "02-29", [2022, 2023]) == [
        ("2022-12-01", "2023-03-01"),  # 2023 has no 29 February: the 28th closes it
        ("2023-12-01", "2024-03-01"),  # 2024 does, so the window runs one day longer
    ]


def test_years_are_sorted_and_deduplicated():
    assert season_windows("06-01", "06-30", [2023, 2022, 2023]) == [
        ("2022-06-01", "2022-07-01"),
        ("2023-06-01", "2023-07-01"),
    ]


@pytest.mark.parametrize("value", ["1-01", "2023-10-01", "October", "13-01", "02-30", 1001, None])
def test_a_month_day_that_is_not_one_is_refused(value):
    with pytest.raises(ValueError, match="season_start"):
        parse_month_day(value, "season_start")


def test_without_a_season_the_plain_date_range_is_used():
    assert date_windows("2024-01-01", "2024-12-31") == [("2024-01-01", "2024-12-31")]


def test_a_configured_season_wins_over_the_date_range():
    # 2024 is a leap year, so a season closing on the 28th closes before the
    # 29th: the window ends the day after the day the user wrote, not the month.
    assert date_windows(
        "2024-01-01", "2024-12-31", season_start="11-01", season_end="02-28", years=[2023]
    ) == [("2023-11-01", "2024-02-29")]


def test_only_scenes_inside_the_windows_are_queried(fake_ee):
    scenes, score = _two_scenes()
    scenes.images.append(_scene("s3", "2023-07-15", 1.0, [0.9], [0.9], [0.9]))
    fake_ee(scenes, score)
    kept = spectral.build_collection(
        _Boundary(), SCENES, season_windows("10-01", "03-31", [2023]), 10.0, cloud_mask="none"
    )
    assert [img.properties["system:index"] for img in kept.images] == ["s1", "s2"]


def test_a_scene_over_the_cloud_percentage_is_still_dropped(fake_ee):
    scenes, score = _two_scenes()
    scenes.images.append(_scene("s3", "2023-11-20", 44.0, [0.9], [0.9], [0.9]))
    fake_ee(scenes, score)
    kept = spectral.build_collection(_Boundary(), SCENES, [("2023-10-01", "2024-04-01")], 10.0, cloud_mask="none")
    assert "s3" not in [img.properties["system:index"] for img in kept.images]


# --------------------------------------------------------------------------
# Per-pixel screening
# --------------------------------------------------------------------------
def test_a_cloudy_pixel_in_an_otherwise_clear_scene_is_excluded(fake_ee):
    scenes, score = _two_scenes()
    unscreened = _composite(scenes, score, fake_ee, cloud_mask="none")
    screened = _composite(*_two_scenes(), fake_ee, cloud_mask="cloud_score_plus", cloud_score_threshold=0.6)

    # Pixel 1 is vegetation seen clear once and under cloud once. The cloud is
    # bright in both the shortwave and the near infrared, so a max composite of
    # NDBI picks the cloud and publishes built-up land where there is none.
    assert unscreened["NDBI"][1] == pytest.approx(0.0109890, abs=1e-6)
    assert screened["NDBI"][1] == pytest.approx(-0.25, abs=1e-6)
    # The clear pixel is untouched by screening.
    assert screened["NDBI"][0] == pytest.approx(unscreened["NDBI"][0], abs=1e-9)


def test_a_cloudy_pixel_halves_a_median_composite_until_it_is_screened(fake_ee):
    unscreened = _composite(*_two_scenes(), fake_ee, indexes=["NDVI"], composite="median", cloud_mask="none")
    screened = _composite(
        *_two_scenes(), fake_ee, indexes=["NDVI"], composite="median",
        cloud_mask="cloud_score_plus", cloud_score_threshold=0.6,
    )
    assert unscreened["NDVI"][1] == pytest.approx(0.2556180, abs=1e-6)
    assert screened["NDVI"][1] == pytest.approx(0.5, abs=1e-6)


def test_a_pixel_never_seen_clear_is_unknown_not_dark(fake_ee):
    unscreened = _composite(*_two_scenes(), fake_ee, cloud_mask="none")
    screened = _composite(*_two_scenes(), fake_ee, cloud_mask="cloud_score_plus", cloud_score_threshold=0.6)

    # Under cloud in both scenes, the old composite still published a number.
    assert unscreened["NDVI"][2] == pytest.approx(0.0909090, abs=1e-6)
    assert unscreened[OBSERVATIONS_COLUMN][2] == 2
    # Screened, the pixel has no value at all and says so.
    assert np.isnan(screened["NDVI"][2])
    assert screened[OBSERVATIONS_COLUMN][2] == 0


def test_the_observation_count_is_per_pixel(fake_ee):
    screened = _composite(*_two_scenes(), fake_ee, cloud_mask="cloud_score_plus", cloud_score_threshold=0.6)
    # Clear twice, clear once, never clear.
    assert list(screened[OBSERVATIONS_COLUMN]) == [2.0, 1.0, 0.0]


def test_a_stricter_threshold_keeps_fewer_observations(fake_ee):
    lenient = _composite(*_two_scenes(), fake_ee, cloud_mask="cloud_score_plus", cloud_score_threshold=0.6)
    strict = _composite(*_two_scenes(), fake_ee, cloud_mask="cloud_score_plus", cloud_score_threshold=0.94)
    assert list(lenient[OBSERVATIONS_COLUMN]) == [2.0, 1.0, 0.0]
    assert list(strict[OBSERVATIONS_COLUMN]) == [1.0, 0.0, 0.0]


def test_scene_level_screening_only_is_still_available_and_says_so(fake_ee, warnings_during):
    unscreened = _composite(*_two_scenes(), fake_ee, cloud_mask="none")
    assert list(unscreened[OBSERVATIONS_COLUMN]) == [2.0, 2.0, 2.0]
    assert any("cloud_mask is 'none'" in message for message in warnings_during)


def test_the_scene_classification_can_do_the_screening_instead(fake_ee):
    screened = _composite(*_two_scenes(with_scl=True), fake_ee, cloud_mask="scl")
    # SCL calls pixel 1 cloud in the second scene and pixel 2 cloud in both.
    assert list(screened[OBSERVATIONS_COLUMN]) == [2.0, 1.0, 0.0]
    assert screened["NDBI"][1] == pytest.approx(-0.25, abs=1e-6)


def test_shadow_classes_are_screened_only_when_asked(fake_ee):
    scenes, score = _two_scenes(with_scl=True)
    scenes.images[1].bands["SCL"] = _arr([3, 9, 9])  # 3 = cloud shadow over pixel 0
    with_shadows = _composite(scenes, score, fake_ee, cloud_mask="scl", mask_shadows=True)
    scenes, score = _two_scenes(with_scl=True)
    scenes.images[1].bands["SCL"] = _arr([3, 9, 9])
    without = _composite(scenes, score, fake_ee, cloud_mask="scl", mask_shadows=False)
    assert with_shadows[OBSERVATIONS_COLUMN][0] == 1.0
    assert without[OBSERVATIONS_COLUMN][0] == 2.0


def test_cloud_score_plus_also_takes_the_classification_s_word_on_shadow(fake_ee):
    scenes, score = _two_scenes(with_scl=True)
    # Cloud Score+ calls pixel 0 clear in both scenes; SCL calls the second a shadow.
    scenes.images[1].bands["SCL"] = _arr([3, 4, 4])
    screened = _composite(scenes, score, fake_ee, cloud_mask="cloud_score_plus", mask_shadows=True)
    assert screened[OBSERVATIONS_COLUMN][0] == 1.0


def test_classification_screening_without_the_band_is_refused(fake_ee):
    fake_ee(*_two_scenes(with_scl=False))
    with pytest.raises(ValueError, match="SCL"):
        spectral.build_collection(
            _Boundary(), SCENES, [("2023-10-01", "2024-04-01")], 10.0, cloud_mask="scl"
        )


def test_an_unknown_cloud_mask_is_refused():
    with pytest.raises(ValueError, match="cloud_mask"):
        screen_clouds(object(), cloud_mask="guess")


def test_an_unknown_composite_is_refused(fake_ee):
    fake_ee(*_two_scenes())
    collection = spectral.build_collection(
        _Boundary(), SCENES, [("2023-10-01", "2024-04-01")], 10.0, cloud_mask="none"
    )
    with pytest.raises(ValueError, match="composite"):
        spectral.composite_indices(collection, ["NDVI"], "average")


@pytest.mark.parametrize("composite, share", [("mean", 0.5), ("p90", 0.9)])
def test_mean_and_percentile_composites_keep_the_index_names(fake_ee, composite, share):
    """Earth Engine calls the 90th percentile of NDVI `NDVI_p90`; the results call it NDVI."""
    bands = _composite(*_two_scenes(), fake_ee, composite=composite, cloud_mask="none")
    assert set(bands) == {"NDVI", "NDBI", spectral.OBSERVATIONS_COLUMN}
    first, second = 0.20 / 0.40, 0.23 / 0.41
    assert bands["NDVI"][0] == pytest.approx(first + share * (second - first))


# --------------------------------------------------------------------------
# What was actually observed
# --------------------------------------------------------------------------
def test_observation_dates_report_the_scenes_behind_a_composite(fake_ee):
    fake_ee(*_two_scenes())
    collection = spectral.build_collection(
        _Boundary(), SCENES, [("2023-10-01", "2024-04-01")], 10.0, cloud_mask="none"
    )
    assert observation_dates(collection) == {"scenes": 2, "first": "2023-11-05", "last": "2023-12-20"}


def test_observation_dates_of_an_empty_collection_say_nothing_was_seen():
    assert observation_dates(FakeCollection([])) == {"scenes": 0, "first": None, "last": None}


# --------------------------------------------------------------------------
# Too few observations to publish a number
# --------------------------------------------------------------------------
def test_a_unit_with_too_few_clear_observations_is_reported_unknown(warnings_during):
    df = pd.DataFrame({"OA": ["a", "b", "c"], "NDVI": [0.5, 0.4, 0.3], OBSERVATIONS_COLUMN: [6.0, 2.0, 0.0]})
    out = mark_sparse_observations(df, ["NDVI"], min_observations=3)
    assert out.loc[0, "NDVI"] == 0.5
    assert pd.isna(out.loc[1, "NDVI"]) and pd.isna(out.loc[2, "NDVI"])
    # The count survives, so a reader can see why the value is missing.
    assert list(out[OBSERVATIONS_COLUMN]) == [6.0, 2.0, 0.0]
    assert any("fewer than 3 clear observations" in message for message in warnings_during)


def test_one_clear_observation_is_enough_by_default():
    df = pd.DataFrame({"OA": ["a", "b"], "NDVI": [0.5, 0.4], OBSERVATIONS_COLUMN: [1.0, 0.0]})
    out = mark_sparse_observations(df, ["NDVI"])
    assert out.loc[0, "NDVI"] == 0.5
    assert pd.isna(out.loc[1, "NDVI"])


def test_a_missing_count_counts_as_none():
    df = pd.DataFrame({"OA": ["a"], "NDVI": [0.5], OBSERVATIONS_COLUMN: [None]})
    out = mark_sparse_observations(df, ["NDVI"])
    assert pd.isna(out.loc[0, "NDVI"])
    assert out.loc[0, OBSERVATIONS_COLUMN] == 0


def test_a_frame_without_the_count_is_left_alone():
    df = pd.DataFrame({"OA": ["a"], "NDVI": [0.5]})
    assert mark_sparse_observations(df, ["NDVI"]).equals(df)


# --------------------------------------------------------------------------
# The region write-out
# --------------------------------------------------------------------------
def _stub_gee(monkeypatch, properties):
    """Replace the Earth Engine round trip with a canned reduceRegions result."""
    monkeypatch.setattr(spectral, "build_collection", lambda *a, **k: "collection")
    monkeypatch.setattr(spectral, "composite_indices", lambda *a, **k: "image")
    monkeypatch.setattr(spectral, "observation_dates", lambda _c: {"scenes": 1, "first": "2023-11-05", "last": "2023-11-05"})

    class _Result:
        def getInfo(self):
            return {"features": [{"properties": props} for props in properties]}

    monkeypatch.setattr(spectral, "calculate_median_index", lambda *a, **k: _Result())

    class _FakeEE:
        class Filter:
            @staticmethod
            def eq(name, value):
                return (name, value)

        class FeatureCollection:
            def __init__(self, *a, **k):
                pass

            def filter(self, _f):
                return self

            def aggregate_array(self, _k):
                return self

            def distinct(self):
                return self

            def map(self, _fn):
                return self

    monkeypatch.setitem(sys.modules, "ee", _FakeEE)


def test_a_region_seen_clear_writes_its_observation_count(tmp_path, monkeypatch):
    _stub_gee(monkeypatch, [
        {"OA": "a", "NDVI": 0.52, OBSERVATIONS_COLUMN: 7.0},
        {"OA": "b", "NDVI": 0.33, OBSERVATIONS_COLUMN: 1.0},
    ])
    out = spectral.process_geo_code(
        "X", "LAD", "OA", SCENES, [("2023-10-01", "2024-04-01")], 10.0, ["NDVI"],
        output_dir=tmp_path, gee_boundaries_asset="asset", min_observations=5,
    )
    assert out is not None
    assert list(out[OBSERVATIONS_COLUMN]) == [7.0, 1.0]
    assert out.loc[0, "NDVI"] == 0.52
    assert pd.isna(out.loc[1, "NDVI"])  # one clear look is not five
    written = pd.read_csv(tmp_path / "Spectral_X.csv")
    assert OBSERVATIONS_COLUMN in written.columns


def test_a_region_never_seen_clear_is_unknown_rather_than_failed(tmp_path, monkeypatch, warnings_during):
    # Every pixel masked: reduceRegions returns no index property at all.
    _stub_gee(monkeypatch, [{"OA": "a", OBSERVATIONS_COLUMN: 0.0}, {"OA": "b", OBSERVATIONS_COLUMN: 0.0}])
    out = spectral.process_geo_code(
        "X", "LAD", "OA", SCENES, [("2023-10-01", "2024-04-01")], 10.0, ["NDVI"],
        output_dir=tmp_path, gee_boundaries_asset="asset",
    )
    assert out is not None
    assert out["NDVI"].isna().all()
    assert list(out[OBSERVATIONS_COLUMN]) == [0.0, 0.0]
    assert any("no pixel was seen clear" in message for message in warnings_during)


def test_a_missing_index_on_pixels_that_were_clear_is_still_a_failure(tmp_path, monkeypatch):
    # Clear observations but no index: the index itself never computed, which
    # is a fault to stop for rather than a region to report as unknown.
    _stub_gee(monkeypatch, [{"OA": "a", OBSERVATIONS_COLUMN: 9.0}])
    assert spectral.process_geo_code(
        "X", "LAD", "OA", SCENES, [("2023-10-01", "2024-04-01")], 10.0, ["NDVI"],
        output_dir=tmp_path, gee_boundaries_asset="asset",
    ) is None
    assert not (tmp_path / "Spectral_X.csv").exists()


def test_the_dates_actually_observed_are_handed_back_for_the_manifest(tmp_path, monkeypatch):
    _stub_gee(monkeypatch, [{"OA": "a", "NDVI": 0.5, OBSERVATIONS_COLUMN: 3.0}])
    observed: dict = {}
    spectral.process_geo_code(
        "X", "LAD", "OA", SCENES, [("2023-10-01", "2024-04-01")], 10.0, ["NDVI"],
        output_dir=tmp_path, gee_boundaries_asset="asset", dates_out=observed,
    )
    assert observed == {"X": {"scenes": 1, "first": "2023-11-05", "last": "2023-11-05"}}


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
_BASE = """study_area_name: X
crs: EPSG:32630
data: {{census_boundaries: {c}}}
columns: {{geo_levels: [LAD, OA], building_id: bid}}
output: {{base_dir: {out}}}
"""


def _config(tmp_path, spectral_block: str = ""):
    from verdance.config.loader import load_config

    text = _BASE.format(c=tmp_path / "census.parquet", out=tmp_path / "out") + spectral_block
    path = tmp_path / "cfg.yaml"
    path.write_text(text)
    return load_config(path)


def test_spectral_defaults_screen_per_pixel(tmp_path):
    cfg = _config(tmp_path)
    # Left unset in the config: each source has its own way of finding cloud.
    assert cfg.spectral.cloud_mask is None
    assert [resolve(cfg.spectral, source=s).cloud_mask for s in ("aws", "earth_engine")] == ["scl", "cloud_score_plus"]
    assert resolve(cfg.spectral, source="earth_engine").cloud_score_threshold == 0.6
    assert cfg.spectral.mask_shadows is True
    assert cfg.spectral.min_observations == 1
    assert cfg.spectral.season_start is None and cfg.spectral.years == []


def test_a_season_is_read_from_the_config(tmp_path):
    cfg = _config(tmp_path, "spectral: {season_start: '10-01', season_end: '03-31', years: [2022, 2023]}\n")
    assert date_windows(
        "2024-01-01", "2024-12-31",
        season_start=cfg.spectral.season_start, season_end=cfg.spectral.season_end, years=cfg.spectral.years,
    ) == [("2022-10-01", "2023-04-01"), ("2023-10-01", "2024-04-01")]


@pytest.mark.parametrize("block, message", [
    ("spectral: {season_start: '10-01'}\n", "together"),
    ("spectral: {season_start: '10-01', season_end: '03-31'}\n", "years"),
    ("spectral: {season_start: 'October', season_end: '03-31', years: [2023]}\n", "MM-DD"),
    ("spectral: {season_start: '10-01', season_end: '03-31', years: ['2023']}\n", "whole years"),
    ("spectral: {cloud_mask: guess}\n", "cloud_mask"),
    ("spectral: {cloud_score_threshold: 60}\n", "between 0 and 1"),
    ("spectral: {cloud_score_band: cs_qa}\n", "cloud_score_band"),
    ("spectral: {mask_shadows: maybe}\n", "true or false"),
    ("spectral: {min_observations: 0}\n", "min_observations"),
    ("spectral: {cloud_treshold: 0.6}\n", "spectral"),
])
def test_a_spectral_block_that_cannot_be_measured_is_refused(tmp_path, block, message):
    with pytest.raises(ValueError, match=message):
        _config(tmp_path, block)


# --------------------------------------------------------------------------
# Provenance
# --------------------------------------------------------------------------
def test_the_run_manifest_records_sensor_windows_and_screening(tmp_path):
    from verdance.utils.manifest import read_module_status, write_run_manifest
    from verdance.utils.provenance import module_params

    cfg = _config(tmp_path, "spectral: {cloud_mask: scl, min_observations: 4}\n")
    params = module_params(cfg, "Spectral", {
        "windows": [["2022-10-01", "2023-04-01"]], "imagery_ee_path": SCENES, "cloud_coverage": 10.0,
        "spectral_indexes": ["NDVI"], "composite": "median", "cloud_mask": cfg.spectral.cloud_mask,
        "cloud_score_band": cfg.spectral.cloud_score_band,
        "cloud_score_threshold": cfg.spectral.cloud_score_threshold,
        "mask_shadows": cfg.spectral.mask_shadows, "min_observations": cfg.spectral.min_observations,
        "buffer": 50,  # not a spectral parameter: must not be recorded as one
    })
    assert "buffer" not in params
    write_run_manifest(
        tmp_path, "Spectral", ["X"], ["X"], [], cfg=cfg, duration_s=1.0,
        extra={"params": params, "observed_dates": {"X": {"scenes": 2, "first": "2022-11-05", "last": "2023-02-01"}}},
    )
    status = read_module_status(tmp_path)
    assert status.params["imagery_ee_path"] == SCENES
    assert status.params["windows"] == [["2022-10-01", "2023-04-01"]]
    assert status.params["composite"] == "median"
    assert status.params["cloud_mask"] == "scl"
    assert status.params["min_observations"] == 4
    assert status.observed_dates["X"]["last"] == "2023-02-01"


def test_the_published_figure_carries_how_it_was_measured(tmp_path):
    from verdance.merge import spectral_record

    cfg = _config(tmp_path, "spectral: {min_observations: 2}\n")
    base = tmp_path / "out"
    (base / "Spectral").mkdir(parents=True)
    (base / "Spectral" / "_manifest.json").write_text(json.dumps({
        "succeeded": ["X"], "failed": [], "attempted": ["X"],
        "params": {
            "imagery_ee_path": SCENES, "windows": [["2022-10-01", "2023-04-01"]], "composite": "median",
            "spectral_indexes": ["NDVI"], "cloud_mask": "cloud_score_plus", "cloud_score_band": "cs_cdf",
            "cloud_score_threshold": 0.6, "mask_shadows": True, "cloud_coverage": 10.0, "min_observations": 2,
        },
        "observed_dates": {"X": {"scenes": 2, "first": "2022-11-05", "last": "2023-02-01"}},
    }))
    record = spectral_record(cfg)
    assert record["sensor"] == SCENES
    assert record["windows"] == [["2022-10-01", "2023-04-01"]]
    assert record["composite"] == "median"
    assert record["cloud_mask"] == "cloud_score_plus"
    assert record["min_observations"] == 2
    assert record["observed_dates"]["X"]["scenes"] == 2
    assert record["observations_col"] == OBSERVATIONS_COLUMN


def test_the_published_figure_names_the_open_archive(tmp_path):
    from verdance.merge import spectral_record

    folder = tmp_path / "out" / "Spectral"
    folder.mkdir(parents=True)
    params = resolve(_config(tmp_path).spectral).params()
    (folder / "_manifest.json").write_text(json.dumps({"succeeded": ["X"], "failed": [], "attempted": ["X"], "params": params}))
    record = spectral_record(_config(tmp_path))
    assert (record["source"], record["sensor"], record["scene_cloud_coverage"]) == ("aws", "Sentinel-2 L2A", 60.0)


def test_a_run_that_recorded_nothing_claims_nothing(tmp_path):
    from verdance.merge import spectral_record

    cfg = _config(tmp_path)
    assert spectral_record(cfg) is None


def test_the_observation_count_is_described_for_a_reader():
    from verdance.viz.catalog import describe
    from verdance.viz.explain import explain, metric_label

    metric = describe(OBSERVATIONS_COLUMN)
    assert metric_label(OBSERVATIONS_COLUMN) == "Clear satellite images"
    assert metric.module == "Spectral"
    assert "values are unknown" in explain(OBSERVATIONS_COLUMN, "Spectral", "area")["read"]
