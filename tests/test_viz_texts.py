"""The dashboard's wording: one file per language, all complete, all used."""

import json
import re
from pathlib import Path

import pytest

pytest.importorskip("duckdb")

from verdance.config.schema import WEIGHT_UNITS
from verdance.viz import texts as texts_module
from verdance.viz.catalog import RULE_FLAGS, T3_METRICS, describe
from verdance.viz.explain import AREA_GROUPS, GROUPS, SATELLITE, explain, explain_study_canopy, grid_label, metric_basis, metric_group, metric_label
from verdance.viz.texts import LANGUAGES, Texts, pick_language, texts

STATIC = Path(texts_module.__file__).parent / "static"
FLAGS = list(RULE_FLAGS)
PER_BUILDING = [
    "tree_count_50m", "visible_trees_50m", "visible_trees_ground_50m", "share_visible_50m", "building_canopy_cover_100m",
    "distance_euclidean", "distance_manhattan", "distance_water", "building_height",
    "criteria_met", *(f"criteria_met_{m}" for m in T3_METRICS),
]
AREA = [
    "canopy_cover", "total_trees", "tree_count", "n_buildings", "clear_observations", "NDVI", "NDWI", "NDBI",
    "canopy_cover_min", "canopy_cover_max", "heightless_crown_pct", "mean_unit_canopy_cover", "unweighted_buildings",
    "eligible_buildings", *(f"eligible_{u}" for u in WEIGHT_UNITS), "my_column",
    "park_distance_euclidean", "park_distance_manhattan", "water_distance",
    *(f"mean_{n}" for n in PER_BUILDING),
    *(f"pct_{u}{f}" for f in FLAGS for u in ("", *(f"{w}_" for w in WEIGHT_UNITS))),
    *(f"{k}_{u}{f}" for k in ("evaluated", "pass", "fail", "unknown") for f in FLAGS for u in ("", *(f"{w}_" for w in WEIGHT_UNITS))),
]
SPECTRAL = [None, *({"windows": [["2024-01-01", "2024-03-31"], ["2023-06-01", "2023-08-31"]], "composite": c, "sensor": "COPERNICUS/S2_HARMONIZED"} for c in ("max", "median")),
            *({"windows": [["2024-01-01", "2025-01-01"]], "composite": c, "sensor": "Sentinel-2 L2A", "source": "aws",
               "cloud_mask": m, "scene_cloud_coverage": 60.0} for c, m in (("mean", "scl"), ("p90", "none")))]


def _raw(language):
    return json.loads((texts_module.LOCALES / f"{language}.json").read_text(encoding="utf-8"))


def _everything(t):
    """Every text about metrics, for every metric a run can publish."""
    for t3 in (None, *T3_METRICS):
        for spectral in SPECTRAL:
            for layer, module, names in (
                ("buildings", "Rule", [*PER_BUILDING, *FLAGS, "unit_canopy_cover"]), ("LSOA", "Merge", AREA + PER_BUILDING),
                ("LSOA", "Spectral", ["NDVI", "EVI", "clear_observations"]), (SATELLITE, "Spectral", ["NDVI", "NDWI", "EVI", "clear_observations"]),
                ("LSOA", "Other", ["my_column"]),
            ):
                for name in names:
                    yield name, metric_label(name, t3, t)
                    yield from ((name, v) for v in explain(name, module, metric_basis(name, layer), spectral, t3, t).values())
    yield "study", grid_label("h3_9", t)
    yield from (("study", v) for v in explain_study_canopy("LSOA", t).values())
    yield from ((g, t(f"group.{g}")) for g in GROUPS)


def test_the_five_languages_are_there_under_their_own_names():
    assert LANGUAGES == {"en": "English", "es": "Español", "fr": "Français", "it": "Italiano", "pt": "Português"}


@pytest.mark.parametrize("language", [x for x in LANGUAGES if x != "en"])
def test_every_language_says_everything_english_does(language):
    english, other = _raw("en"), _raw(language)
    assert list(other) == list(english)
    for key, text in english.items():
        assert other[key].strip() == other[key] != "", key
        assert set(re.findall(r"{\w+}", other[key])) == set(re.findall(r"{\w+}", text)), key
    same = {k for k in english if len(english[k].split()) > 3 and other[k] == english[k]}
    assert not same, f"left in English: {same}"


@pytest.mark.parametrize("language", LANGUAGES)
def test_texts_are_safe_to_put_in_the_page(language):
    for key, text in _raw(language).items():
        assert not re.search(r'[<>&"]', text), key


def test_no_text_is_missing_or_left_over():
    """Every key the code asks for exists, and every key in the file is asked for."""
    asked = set()

    class Recording(Texts):
        def __call__(self, key, **values):
            asked.add(key)
            return super().__call__(key, **values)

    t = Recording("en")
    for _ in _everything(t):
        pass
    t.date("2024-01-01")
    page = "".join((STATIC / f).read_text() for f in ("index.html", "app.js", "metric-picker.js"))
    asked |= set(re.findall(r"""["'`](ui\.[\w.]+)["'`]""", page))
    asked |= {k for k in t.keys() if any(k.startswith(p) for p in re.findall(r"`(ui\.[\w.]+)\$\{", page))}
    server = Path(texts_module.__file__).with_name("server.py").read_text()
    asked |= set(re.findall(r'\bt\("([\w.]+)"\)', server))
    asked |= {"language.name", "language.region", "date.months", "date.day"}
    assert asked == set(t.keys())


@pytest.mark.parametrize("language", LANGUAGES)
def test_every_metric_is_named_and_explained_in_every_language(language):
    t = texts(language)
    for name, text in _everything(t):
        assert "{" not in text and "None" not in text and "  " not in text, (name, text)
    for name in (*PER_BUILDING, *FLAGS):
        e = explain(name, "Rule", "building", None, None, t)
        assert all(e.values()), name


@pytest.mark.parametrize("language", LANGUAGES)
def test_headings_and_labels_tell_metrics_apart(language):
    t = texts(language)
    assert len({t(f"group.{g}") for g in GROUPS}) == len(GROUPS)
    for t3 in T3_METRICS:
        named = {n: metric_label(n, t3, t) for n in AREA if not n.startswith("mean_") and not n.endswith((f"_{t3}", "distance_euclidean"))}
        del named["tree_count"]  # the module's own name for total_trees
        assert len(set(named.values())) == len(named)


def test_labels():
    t = texts("en")
    assert metric_label("meets_3", None, t) == "Meets 3 (trees)"
    assert metric_label("meets_3", "visibility", t) == metric_label("meets_3_visibility", None, t) == "Meets 3 (trees in view)"
    assert metric_label("meets_3_30_300", "proximity", t) == "Meets 3-30-300 (with trees nearby)"
    assert metric_label("pct_meets_30", None, t) == "% of buildings that meet 30 (canopy)"
    assert metric_label("pct_dwellings_meets_300", None, t) == "% of dwellings whose building meets 300 (park)"
    assert metric_label("evaluated_residents_meets_3", "proximity", t) == "Residents with a result for 3 (trees nearby)"
    assert metric_label("EVI", None, t) == "EVI" and metric_label("my_column", None, t) == "my column"
    assert grid_label("rhealpix_7", t) == "rHEALPix grid, resolution 7"


def test_an_average_has_the_name_of_what_it_averages():
    """The heading says it is an average, whether Merge or the dashboard worked it out."""
    t = texts("en")
    assert metric_label("mean_tree_count_50m", None, t) == metric_label("tree_count_50m", None, t) == "Trees within 50 m"
    assert t("group." + metric_group("tree_count_50m", "building_mean")) == t("group." + AREA_GROUPS[1]) == "Average of its buildings"


@pytest.mark.parametrize("wanted, language", [
    ("es-CO,es,en", "es"), ("de-DE,pt-PT", "pt"), ("FR", "fr"), ("de,nl", "en"), ("", "en"), (None, "en"), ("../en,it", "it"), ("zh;q=0.9,es;q=0.8", "es"),
])
def test_the_first_language_we_have_wins(wanted, language):
    assert pick_language(wanted) == language


def test_dates_are_written_out():
    assert texts("en").date("2024-03-31") == "31 March 2024"
    assert texts("es").date("2024-01-01") == "1 de enero de 2024"
    assert texts("fr").date("2024-01-01") == "1er janvier 2024"
    assert texts("it").date("2024-12-31") == "31 dicembre 2024"
    assert texts("en").date("last summer") == "last summer"  # an odd record is shown as it is


def test_facts_about_a_metric_hold_no_wording():
    assert not {"label", "note"} & set(vars(describe("tree_count_50m")))
