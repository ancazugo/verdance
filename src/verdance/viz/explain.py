"""Plain-language explanations of the dashboard's metrics, and how each is grouped.

The page shows these on hover, so all text about metrics lives here and none in
the JavaScript. A metric's own text is written once; what differs between a
building's value and an area's average of it is added from the metric's *basis*.
"""

import re

from ..config.schema import WEIGHT_UNITS
from .catalog import CRITERIA_MET, RULE_FLAGS, T3_METRICS

SATELLITE = "satellite"
"""Layer name of the 10 m satellite pixels, beside the building and unit layers."""

AREA_GROUPS = {
    "area": "Measured across the area",
    "building_mean": "Average of its buildings",
    "building_share": "Share of its buildings",
}

GROUPS = ("The rule", "3 · Trees", "30 · Canopy", "300 · Parks", "The building", *AREA_GROUPS.values(), "Satellite")
"""Every heading metrics are listed under, in the order the page shows them."""

_UNITS = "|".join(WEIGHT_UNITS)
_PER_BUILDING = re.compile(
    r"mean_\w+|tree_count_\d+m|visible_trees(_ground)?_\d+m|share_visible_\d+m|building_canopy_cover_\d+m"
    r"|(park_)?distance_\w+|water_distance|building_height|" + CRITERIA_MET + r"(_\w+)?"
)
_COUNTS = re.compile(rf"(evaluated|pass|fail|unknown)_(({_UNITS})_)?meets_\w+|eligible_\w+|unweighted_buildings")
_BOUNDS = {"canopy_cover_min", "canopy_cover_max", "heightless_crown_pct", "mean_unit_canopy_cover"}

_BASIS_TEXT = {
    "building": "Measured at each building.",
    "area": "Measured over the whole area, not averaged from its buildings.",
    "building_mean": "Measured at each building, then shown as the average over the area's buildings.",
    "building_share": "Tested at each building, then counted over the area's buildings that have a result.",
    "pixel": "Every 10 m square of ground has its own value.",
}

_TREES = "The study's tree layer"
_BUILDINGS = "The study's building footprints"
_PARKS = "The study's park and road layers"


def metric_basis(name: str, layer: str) -> str:
    """What one value of a metric stands for on a layer.

    `building` and `pixel` on those layers. On an area: `building_share` for a
    percentage of its buildings, `building_mean` for an average of a value
    measured at each, `area` for anything measured over the area itself.
    """
    if layer == "buildings":
        return "building"
    if layer == SATELLITE:
        return "pixel"
    if name.startswith("pct_"):
        return "building_share"
    return "building_mean" if _PER_BUILDING.fullmatch(name) else "area"


def metric_group(name: str, basis: str) -> str:
    """The heading a metric is listed under."""
    if basis in AREA_GROUPS:
        return AREA_GROUPS[basis]
    if basis == "pixel":
        return "Satellite"
    if name in RULE_FLAGS or name.startswith(CRITERIA_MET):
        return "The rule"
    if re.fullmatch(r"(tree_count|visible_trees|share_visible)_\w+", name):
        return "3 · Trees"
    if "canopy_cover" in name:
        return "30 · Canopy"
    if name.startswith(("distance_", "park_distance_", "water_distance")):
        return "300 · Parks"
    return "The building"


def is_bookkeeping(name: str, t3_metric: str | None) -> bool:
    """Whether a column is kept out of the metric list and shown under "More figures".

    These are the counts and bounds behind a result, and the reading of the "3"
    that only repeats the one the run's own `meets_3` already follows.
    """
    if name in _BOUNDS or _COUNTS.fullmatch(name):
        return True
    return t3_metric in T3_METRICS and name.endswith(f"_{t3_metric}") and (
        "meets_3" in name or CRITERIA_MET in name
    )


def _satellite_how(spectral: dict | None) -> str:
    if not spectral or not spectral.get("windows"):
        return ""
    dates = " and ".join(f"{start} to {end}" for start, end in spectral["windows"])
    keeps = {"max": "the highest value", "median": "the middle value"}.get(spectral.get("composite"))
    kept = f", keeping {keeps} each spot reached" if keeps else ""
    return f"From cloud-screened images taken {dates}{kept}."


def _satellite_source(spectral: dict | None) -> str:
    sensor = str((spectral or {}).get("sensor") or "")
    upper = sensor.upper()
    name = "Sentinel-2" if "S2" in upper else "Landsat" if "LANDSAT" in upper else sensor
    return f"{name} satellite images, through Google Earth Engine" if name else "Satellite images, through Google Earth Engine"


def _peak_note(spectral: dict | None, index: str) -> str:
    if not spectral or spectral.get("composite") != "max":
        return ""
    if index == "NDVI":
        return " It shows the greenest moment of the period, not the yearly average."
    # each index peaks on its own date, so a field can score high on greenness, water and built-up ground at once
    return " It shows the highest moment of the period, so ground that was bare or wet for part of the period also scores high."


_INDICES = {
    "NDVI": ("How green the ground is: healthy plants reflect near-infrared light and absorb red.",
             "From -1 to 1. Below about 0.2 is mostly bare or built, above about 0.5 is dense vegetation."),
    "NDWI": ("How much open water there is, from green against near-infrared light.",
             "From -1 to 1. Water is above 0; plants and buildings are below."),
    "NDBI": ("How built-up the ground is, from shortwave-infrared against near-infrared light.",
             "From -1 to 1. Higher means more buildings and bare ground, lower more plants or water."),
}

_THREE = {
    "proximity": "at least 3 trees nearby",
    "visibility": "at least 3 trees in view from some window",
}


_THIRTY = "at least 30% canopy cover over its area (or close around it, if the study chose that)"
_TREE_SIZE = "Only trees over 3 m tall with a crown over 10 m² count, unless the study set other sizes."


def _rule_text(flag: str, t3_metric: str | None) -> tuple[str, str]:
    """(what the building must have, where it comes from) for one rule flag."""
    if flag == "meets_local_target":
        return "the vegetation target the study's own city adopted, which is not part of 3-30-300", "The study's settings"
    three = _THREE.get(next((m for m in T3_METRICS if flag.endswith(f"_{m}")), t3_metric or ""), "at least 3 trees")
    if flag.startswith("meets_3_30_300"):
        return f"all three parts of the rule: {three}, {_THIRTY}, and a park within 300 m", \
            "The study's tree, canopy and park layers"
    if flag == "meets_30":
        return _THIRTY, "The study's canopy data"
    if flag == "meets_300":
        return "a park within 300 m", _PARKS
    return three, _TREES


def _own_text(name: str, module: str, basis: str, spectral: dict | None, t3_metric: str | None) -> tuple[str, str, str, str]:
    """(what, how, source, read) of a metric itself, before its basis is added."""
    if name in RULE_FLAGS:
        need, source = _rule_text(name, t3_metric)
        return f"Whether the building has {need}.", "", source, "Yes means the building meets it; no data means it could not be tested."
    if m := re.fullmatch(rf"pct_(?:({_UNITS})_)?(meets_\w+)", name):
        unit, flag = m.group(1), m.group(2)
        if flag in RULE_FLAGS:
            need, source = _rule_text(flag, t3_metric)
            how = f"Each building counts for the {unit} it holds." if unit else ""
            return f"The share of the area's {unit or 'buildings'} with {need}.", how, source, \
                "Higher is better. 100% means every one with a result meets it."
    if name.startswith(CRITERIA_MET):
        need = next((lbl for m, lbl in _THREE.items() if name.endswith(f"_{m}")), _THREE.get(t3_metric or "", "at least 3 trees"))
        return "How many of the rule's three parts are met.", f"The 3 is {need}.", \
            "The study's tree, canopy and park layers", "From 0 to 3. Only 3 meets the whole rule."
    if m := re.fullmatch(r"tree_count_(\d+)m", name):
        return f"The number of trees within {m.group(1)} m of a building, in view or not.", _TREE_SIZE, _TREES, "The rule asks for at least 3."
    if m := re.fullmatch(r"visible_trees(_ground)?_(\d+)m", name):
        where = "a ground-floor window" if m.group(1) else "a window on some floor"
        return f"The number of trees within {m.group(2)} m that can be seen from {where}.", \
            "A tree counts if nothing blocks the line of sight: buildings, other trees or terrain. " + _TREE_SIZE, \
            "The study's tree layer, building footprints and building heights", \
            "The rule asks for at least 3. Building heights are often estimates, so treat small differences with care."
    if m := re.fullmatch(r"share_visible_(\d+)m", name):
        return f"Of the trees within {m.group(1)} m of a building, the share that can be seen from a window.", "", \
            "The study's tree layer, building footprints and building heights", \
            "Low values mean trees are nearby but hidden by buildings, other trees or terrain."
    if m := re.fullmatch(r"building_canopy_cover_(\d+)m", name):
        return f"The share of the ground within {m.group(1)} m of a building that lies under tree crowns.", "", \
            "The study's canopy data", "The rule asks for at least 30%."
    if name in ("canopy_cover", "unit_canopy_cover"):
        whose = "the area the building stands in" if name.startswith("unit_") else "the area"
        how = "" if name == "canopy_cover" else "Every building in the same area has the same value."
        return f"The share of {whose} that lies under tree crowns.", how, "The study's canopy data", "The rule asks for at least 30%."
    if name in ("distance_euclidean", "park_distance_euclidean"):
        return "The straight-line distance from a building to the nearest park that counts.", "", _PARKS, \
            "Lower is better. The rule asks for 300 m or less. The real walk is usually longer."
    if name in ("distance_manhattan", "park_distance_manhattan"):
        return "The walking distance from a building to the nearest park entrance.", "Measured along streets and paths.", _PARKS, \
            "Lower is better. No data means no walking route was found."
    if name in ("distance_water", "water_distance"):
        return "The distance from a building to the nearest water.", "", "The study's water layer", "Lower means closer."
    if name == "building_height":
        return "The height of a building.", "", "The first height source with a value for the building", \
            "Many heights are estimates. They decide which floors and views are tested."
    if name in ("total_trees", "tree_count"):
        return "The number of trees in the area.", "", _TREES, "Large areas hold more trees, so compare areas of similar size."
    if name == "n_buildings":
        return "The number of buildings in the area.", "", _BUILDINGS, "Averages over few buildings are less reliable."
    if name == "clear_observations":
        inside = "" if basis == "pixel" else ("The lowest count among the smaller areas inside it." if module == "Merge"
                                             else "The middle count over the area's 10 m pixels.")
        return "How many cloud-free satellite images the greenness and water values rest on.", \
            " ".join(filter(None, [_satellite_how({**spectral, "composite": None}) if spectral else "", inside])), \
            _satellite_source(spectral), "More is more reliable. Zero means the ground was never seen clear, so its values are unknown."
    if name in _INDICES or module == "Spectral":
        what, read = _INDICES.get(name, (f"The satellite index {name}.", "Compare places with each other rather than with a fixed limit."))
        inside = "" if basis == "pixel" else ("The middle value of the 10 m pixels, averaged over the smaller areas inside it."
                                             if module == "Merge" else "The middle value of the area's 10 m pixels.")
        return what, " ".join(filter(None, [_satellite_how(spectral), inside])), _satellite_source(spectral), \
            read + _peak_note(spectral, name)
    if _COUNTS.fullmatch(name) or name in _BOUNDS:
        return _bookkeeping_text(name)
    label = name.replace("_", " ")
    return f"The column “{label}” of this study's results.", "", f"The study's {module or 'own'} results", \
        "verdance has no description of this column, so check how the study defines it."


def _bookkeeping_text(name: str) -> tuple[str, str, str, str]:
    source = "The study's own results"
    if name in ("canopy_cover_min", "canopy_cover_max"):
        end = "lowest" if name.endswith("min") else "highest"
        return f"The {end} canopy cover the area could have, given ground and crowns that could not be measured.", "", \
            "The study's canopy data", "When the lowest and highest are close, the canopy figure is well measured."
    if name == "heightless_crown_pct":
        return "The share of the area under crowns whose height is unknown.", "", _TREES, "High values make the canopy figure less certain."
    if name == "mean_unit_canopy_cover":
        return "The canopy cover the rule used for each building's area.", "", "The study's canopy data", "Use Canopy cover instead."
    if name == "unweighted_buildings":
        return "Buildings with no dwelling or resident count.", "", source, "They are left out of the weighted percentages."
    kind = name.split("_", 1)[0]
    what = {
        "evaluated": "How many could be tested against this part of the rule.",
        "pass": "How many meet this part of the rule.",
        "fail": "How many do not meet this part of the rule.",
        "unknown": "How many could not be tested against this part of the rule.",
        "eligible": "How many belong in the result, tested or not.",
    }[kind]
    return what, "", source, "Use it to check what a percentage is out of."


def explain(
    name: str, module: str, basis: str, spectral: dict | None = None, t3_metric: str | None = None
) -> dict[str, str]:
    """`what` a metric is, `how` it was measured, its `source`, and how to `read` it.

    `spectral` is Merge's record of the Spectral run (`merge.spectral_record`),
    so satellite metrics name the dates they really come from. `t3_metric` is
    which trees the run's own "3" counted.
    """
    inner = name.removeprefix("mean_") if name not in _BOUNDS else name
    what, how, source, read = _own_text(inner, module, basis, spectral, t3_metric)
    basis_text = _BASIS_TEXT[basis]
    if module == "Merge" and inner.startswith("share_visible_"):
        basis_text = "Counted over all building-tree pairs in the area, so buildings with many trees weigh more."
    elif basis == "area" and (_COUNTS.fullmatch(name) or name == "n_buildings"):
        basis_text = "Counted over the area's buildings."
    return {"what": what, "how": " ".join(filter(None, [how, basis_text])), "source": source, "read": read}


def explain_study_canopy(units: int, level: str) -> dict[str, str]:
    """`explain`, for the one canopy figure of the whole study area."""
    return {
        "what": "The share of the study area that lies under tree crowns.",
        "how": f"The total canopy divided by the total measured area of its {units:,} {level} units, so large units count for more.",
        "source": "The study's canopy data",
        "read": "It describes the whole area. Individual neighbourhoods can be far above or below it.",
    }
