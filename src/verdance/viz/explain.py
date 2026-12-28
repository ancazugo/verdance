"""What each of the dashboard's metrics is called, how it is grouped and how it is explained.

The page shows these on hover. The wording itself is in `locales/`, one file per
language; this module decides which texts a metric gets. What differs between a
building's value and an area's average of it is added from the metric's *basis*.
"""

import re
from datetime import date, timedelta
from functools import reduce

from ..config.schema import WEIGHT_UNITS
from .catalog import CRITERIA_MET, GRID_NAME, RULE_FLAGS, T3_METRICS
from .texts import Texts, texts

SATELLITE = "satellite"
"""Layer name of the 10 m satellite pixels, beside the building and unit layers."""

AREA_GROUPS = ("area", "building_mean", "building_share")
"""The bases an area's value can have, each a heading of its own."""

GROUPS = ("rule", "trees", "canopy", "parks", "building", *AREA_GROUPS, SATELLITE)
"""Every heading metrics are listed under, in the order the page shows them (`group.*` in the texts)."""

_UNITS = "|".join(WEIGHT_UNITS)
_PER_BUILDING = re.compile(
    r"mean_\w+|tree_count_\d+m|visible_trees(_ground)?_\d+m|share_visible_\d+m|building_canopy_cover_\d+m"
    r"|(park_)?distance_\w+|water_distance|building_height|" + CRITERIA_MET + r"(_\w+)?"
)
_COUNT = re.compile(rf"(evaluated|pass|fail|unknown)_(?:({_UNITS})_)?({'|'.join(RULE_FLAGS)})|(eligible)_(buildings|{_UNITS})")
_SHARE = re.compile(rf"pct_(?:({_UNITS})_)?({'|'.join(RULE_FLAGS)})")
_COUNTS = re.compile(rf"(evaluated|pass|fail|unknown)_(({_UNITS})_)?meets_\w+|eligible_\w+|unweighted_buildings")
_BOUNDS = {"canopy_cover_min", "canopy_cover_max", "heightless_crown_pct", "mean_unit_canopy_cover"}
_SYSTEMS = {"h3": "H3", "s2": "S2", "geohash": "Geohash", "a5": "A5", "rhealpix": "rHEALPix"}
_INDICES = ("NDVI", "NDWI", "NDBI")

# metrics with a fixed name -> the key of their texts
_TOPICS = {
    "canopy_cover": "canopy", "unit_canopy_cover": "area_canopy",
    "distance_euclidean": "park_straight", "park_distance_euclidean": "park_straight",
    "distance_manhattan": "park_walk", "park_distance_manhattan": "park_walk",
    "distance_water": "water", "water_distance": "water",
    "building_height": "building_height", "total_trees": "trees", "tree_count": "trees", "n_buildings": "n_buildings",
    "clear_observations": "clear_images", "unweighted_buildings": "unweighted",
    "canopy_cover_min": "canopy_min", "canopy_cover_max": "canopy_max",
    "heightless_crown_pct": "heightless", "mean_unit_canopy_cover": "rule_canopy",
}
# metrics named after a distance in metres
_WITHIN = {
    re.compile(r"tree_count_(\d+)m"): "tree_count",
    re.compile(r"visible_trees_(\d+)m"): "trees_in_view",
    re.compile(r"visible_trees_ground_(\d+)m"): "trees_in_view_ground",
    re.compile(r"share_visible_(\d+)m"): "share_in_view",
    re.compile(r"building_canopy_cover_(\d+)m"): "building_canopy",
}
_SOURCES = {
    "canopy": "canopy", "area_canopy": "canopy", "building_canopy": "canopy", "canopy_min": "canopy", "canopy_max": "canopy",
    "rule_canopy": "canopy", "park_straight": "parks", "park_walk": "parks", "water": "water", "building_height": "heights",
    "trees": "trees", "tree_count": "trees", "heightless": "trees", "n_buildings": "buildings",
    "trees_in_view": "view", "trees_in_view_ground": "view", "share_in_view": "view", "unweighted": "results",
}
_READ = {
    "building_canopy": "canopy", "area_canopy": "canopy", "trees_in_view_ground": "trees_in_view",
    "canopy_min": "canopy_bounds", "canopy_max": "canopy_bounds",
}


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
    """The heading a metric is listed under, one of `GROUPS`."""
    if basis in AREA_GROUPS:
        return basis
    if basis == "pixel":
        return SATELLITE
    if name in RULE_FLAGS or name.startswith(CRITERIA_MET):
        return "rule"
    if re.fullmatch(r"(tree_count|visible_trees|share_visible)_\w+", name):
        return "trees"
    if "canopy_cover" in name:
        return "canopy"
    if name.startswith(("distance_", "park_distance_", "water_distance")):
        return "parks"
    return "building"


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


def _inner(name: str) -> str:
    """The metric an average is taken of; the heading already says it is an average."""
    return name if name in _BOUNDS else name.removeprefix("mean_")


def _three(name: str, t3_metric: str | None) -> str:
    """`_proximity` or `_visibility` when the name or the run says which trees the "3" counts, else nothing."""
    metric = next((m for m in T3_METRICS if name.endswith(f"_{m}")), t3_metric)
    return f"_{metric}" if metric in T3_METRICS else ""


def _part(flag: str, t3_metric: str | None, t: Texts) -> str:
    """A rule flag's short name, such as "3 (trees nearby)"."""
    if flag in ("meets_3", "meets_3_30_300"):
        flag += _three(flag, t3_metric)
    return t(f"part.{flag}")


def _topic(name: str) -> tuple[str | None, dict]:
    """The key of a metric's texts and the values to fill in."""
    for pattern, topic in _WITHIN.items():
        if m := pattern.fullmatch(name):
            return topic, {"m": m.group(1)}
    return _TOPICS.get(name), {}


def metric_label(name: str, t3_metric: str | None = None, t: Texts | None = None) -> str:
    """What a metric is called. `t3_metric` is which trees the run's own "3" counted."""
    t = t or texts()
    name = _inner(name)
    if name in RULE_FLAGS:
        return t("label.flag", part=_part(name, t3_metric, t))
    if m := _SHARE.fullmatch(name):
        return t(f"label.share.{m.group(1) or 'buildings'}", part=_part(m.group(2), t3_metric, t))
    if name.startswith(CRITERIA_MET):
        return t(f"label.parts_met{_three(name, t3_metric)}")
    if m := _COUNT.fullmatch(name):
        if m.group(4):
            return t("label.count.eligible", unit=t(f"unit.{m.group(5)}"))
        return t(f"label.count.{m.group(1)}", unit=t(f"unit.{m.group(2) or 'buildings'}"), part=_part(m.group(3), t3_metric, t))
    if name in _INDICES:
        return t(f"label.{name}")
    topic, values = _topic(name)
    return t(f"label.{topic}", **values) if topic else name.replace("_", " ")


def grid_label(name: str, t: Texts) -> str:
    """What a grid layer such as `h3_9` is called."""
    system, _, resolution = name.rpartition("_")
    return t("level.grid", system=_SYSTEMS.get(system, system), resolution=resolution)


def level_label(name: str, label: str | None, t: Texts) -> str:
    """A level's own label from the study's settings, or a grid's name in this language."""
    return label or (grid_label(name, t) if GRID_NAME.fullmatch(name) else name)


def _needs(flag: str, t3_metric: str | None, t: Texts) -> tuple[str, dict]:
    """Which wording a rule flag takes (`part`, `all` or `local`) and what it asks for."""
    three = t(f"need.3{_three(flag, t3_metric)}")
    if flag == "meets_local_target":
        return "local", {}
    if flag.startswith("meets_3_30_300"):
        return "all", {"three": three, "thirty": t("need.30"), "park": t("need.300")}
    return "part", {"need": {"meets_30": t("need.30"), "meets_300": t("need.300")}.get(flag, three)}


def _rule_source(flag: str) -> str:
    if flag.startswith("meets_3_30_300"):
        return "source.rule"
    return {"meets_local_target": "source.settings", "meets_30": "source.canopy", "meets_300": "source.parks"}.get(flag, "source.trees")


def _satellite_how(spectral: dict | None, t: Texts, composite: bool = True) -> list[str]:
    if not spectral or not spectral.get("windows"):
        return []
    ranges = [t("date.range", start=t.date(start), end=t.date(_last_day(end))) for start, end in spectral["windows"]]
    dates = reduce(lambda first, then: t("date.and", first=first, then=then), ranges)
    out = [t("satellite.dates_cloudy" if spectral.get("cloud_mask") == "none" else "satellite.dates", dates=dates)]
    if (cloudy := spectral.get("scene_cloud_coverage")) is not None and cloudy < 100:
        out.append(t("satellite.max_cloud", percent=f"{cloudy:g}"))
    kept = str(spectral.get("composite") or "")
    if composite and kept in ("max", "median", "mean"):
        out.append(t(f"satellite.{kept}"))
    elif composite and (m := re.fullmatch(r"p(\d+)", kept)):
        out.append(t("satellite.percentile", percent=int(m.group(1))))
    return out


def _last_day(end: str) -> str:
    """The last day of a period recorded as ending on the first of the next month.

    A plain end date is recorded as it was typed, so any other day stays as it is.
    """
    try:
        day = date.fromisoformat(end)
    except ValueError:
        return end
    return (day - timedelta(days=1)).isoformat() if day.day == 1 else end


def _satellite_source(spectral: dict | None, t: Texts) -> str:
    sensor = str((spectral or {}).get("sensor") or "")
    upper = sensor.upper()
    name = "Sentinel-2" if "S2" in upper else "Landsat" if "LANDSAT" in upper else sensor
    if name and (spectral or {}).get("source") == "aws":
        return t("source.satellite_open", sensor=name)
    return t("source.satellite", sensor=name) if name else t("source.satellite_unnamed")


def _own_text(
    name: str, module: str, basis: str, spectral: dict | None, t3_metric: str | None, t: Texts
) -> tuple[str, list[str], str, str]:
    """(what, how, source, read) of a metric itself, before its basis is added."""
    if name in RULE_FLAGS:
        kind, values = _needs(name, t3_metric, t)
        return t(f"flag.{kind}.what", **values), [], t(_rule_source(name)), t("flag.read")
    if m := _SHARE.fullmatch(name):
        unit = m.group(1) or "buildings"
        kind, values = _needs(m.group(2), t3_metric, t)
        how = [t(f"share.{unit}.how")] if m.group(1) else []
        return t(f"share.{unit}.{kind}.what", **values), how, t(_rule_source(m.group(2))), t("share.read")
    if name.startswith(CRITERIA_MET):
        three = t(f"need.3{_three(name, t3_metric)}")
        return t("parts_met.what"), [t("parts_met.how", three=three)], t("source.rule"), t("parts_met.read")
    if m := _COUNT.fullmatch(name):
        return t(f"count.{m.group(1) or 'eligible'}.what"), [], t("source.results"), t("count.read")
    inside = "how_merged" if module == "Merge" else "how_area"
    if name == "clear_observations":
        how = _satellite_how(spectral, t, composite=False) + ([] if basis == "pixel" else [t(f"clear_images.{inside}")])
        return t("clear_images.what"), how, _satellite_source(spectral, t), t("clear_images.read")
    if name in _INDICES or module == "Spectral":
        known = name in _INDICES
        how = _satellite_how(spectral, t) + ([] if basis == "pixel" else [t(f"satellite.{inside}")])
        read = [t(f"{name}.read") if known else t("index.read")]
        if (spectral or {}).get("composite") == "max":
            # each index peaks on its own date, so a field can score high on greenness, water and built-up ground at once
            read.append(t("satellite.peak_green" if name == "NDVI" else "satellite.peak_other"))
        return t(f"{name}.what") if known else t("index.what", name=name), how, _satellite_source(spectral, t), " ".join(read)
    topic, values = _topic(name)
    if topic is None:
        source = t("source.module", module=module) if module not in ("", "Other") else t("source.results")
        return t("other.what", name=name.replace("_", " ")), [], source, t("other.read")
    how = {
        "tree_count": ["tree_size.how"], "trees_in_view": ["trees_in_view.how", "tree_size.how"],
        "trees_in_view_ground": ["trees_in_view.how", "tree_size.how"], "area_canopy": ["area_canopy.how"], "park_walk": ["park_walk.how"],
    }.get(topic, [])
    return t(f"{topic}.what", **values), [t(k) for k in how], t(f"source.{_SOURCES[topic]}"), t(f"{_READ.get(topic, topic)}.read")


def explain(
    name: str, module: str, basis: str, spectral: dict | None = None, t3_metric: str | None = None, t: Texts | None = None
) -> dict[str, str]:
    """`what` a metric is, `how` it was measured, its `source`, and how to `read` it.

    `spectral` is Merge's record of the Spectral run (`merge.spectral_record`),
    so satellite metrics name the dates they really come from. `t3_metric` is
    which trees the run's own "3" counted.
    """
    t = t or texts()
    inner = _inner(name)
    what, how, source, read = _own_text(inner, module, basis, spectral, t3_metric, t)
    if module == "Merge" and inner.startswith("share_visible_"):
        basis = "pairs"
    elif basis == "area" and (_COUNTS.fullmatch(name) or name == "n_buildings"):
        basis = "count"
    return {"what": what, "how": " ".join([*how, t(f"basis.{basis}")]), "source": source, "read": read}


def explain_study_canopy(level: str, t: Texts | None = None) -> dict[str, str]:
    """`explain`, for the one canopy figure of the whole study area."""
    t = t or texts()
    return {
        "what": t("study_canopy.what"), "how": t("study_canopy.how", level=level),
        "source": t("source.canopy"), "read": t("study_canopy.read"),
    }


def present(metric: dict, spectral: dict | None, t3_metric: str | None, t: Texts) -> dict:
    """A metric as the store keeps it, with its label, heading and explanation in one language."""
    name, basis = metric["name"], metric["basis"]
    return metric | {
        "label": metric_label(name, t3_metric, t),
        "group": t(f"group.{metric['group']}"),
        "explain": explain(name, metric["module"], basis, spectral, t3_metric, t),
    }
