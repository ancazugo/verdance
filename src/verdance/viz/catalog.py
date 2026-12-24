"""Discover which verdance outputs exist and what the dashboard can show from them.

Pure filesystem logic: Merge parquets in `<base_dir>/database/` are preferred,
and each module falls back to its per-geo CSVs so the map works before Merge
has run. Nothing here touches DuckDB.
"""

import csv
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..config.schema import WEIGHT_UNITS, VerdanceConfig
from ..dggs import SYSTEM_NAMES
from ..merge import RULE_MAX_DISTANCE, RULE_MIN_CANOPY, RULE_MIN_TREES, _buffers_in, spectral_record
from ..utils.manifest import read_module_status
from ..utils.run_status import region_evidence, regions_with_output

BUILDING_KEY = "building_id"
# the three criteria first (store relies on RULE_FLAGS[:3]), then the combined rule and the
# per-metric flags Merge keeps beside meets_3 and meets_3_30_300 (see T3_METRICS)
T3_METRICS = ("proximity", "visibility")
RULE_FLAGS = (
    "meets_3", "meets_30", "meets_300", "meets_3_30_300",
    *(f"meets_3_{m}" for m in T3_METRICS), *(f"meets_3_30_300_{m}" for m in T3_METRICS),
    # last, and deliberately outside the rule: a locally adopted vegetation
    # target is published beside the three criteria, never as one of them
    "meets_local_target",
)
# per-building number of rule criteria met (0-3), derived in the store from the flags;
# criteria_met_<metric> counts the "3" of that metric instead of meets_3
CRITERIA_MET = "criteria_met"
GRID_NAME = re.compile(rf"({'|'.join(SYSTEM_NAMES)})_(\d+)")
"""A grid layer's name, such as `h3_9`: the system and its resolution."""
# columns that are bookkeeping, not metrics — the canopy areas in m² among them:
# they are what the cover percentage is computed from and what an audit reads,
# not another thing to map
_SKIP_COLUMNS = {
    "total_pixels", "tree_pixels", "area", "geometry",
    "canopy_area_m2", "canopy_modelled_m2", "canopy_unknown_m2", "observed_area_m2", "eligible_area_m2",
    "total_trees_min", "total_trees_status",
    "closest_park_access_id", "closest_park_site_id",
}


@dataclass(frozen=True)
class Metric:
    """One mappable column. `better` says which end of the ramp is the good (dark) end.

    It holds facts only: what a metric is called and how it is explained depends
    on the reader's language (see `explain`).
    """

    name: str
    module: str
    kind: str  # count, percent, distance, boolean, index, value
    threshold: float | None = None
    better: str | None = None  # "high", "low" or None
    # for a rule flag: the metric it tests, which the map shows as a gradient around the threshold
    gradient: str | None = None


@dataclass
class Source:
    """A table of metrics keyed on one column: a parquet file or a CSV glob."""

    path: str  # file path or glob
    fmt: str  # "csv" or "parquet"
    key: str  # join column in the file
    columns: dict[str, str]  # file column -> metric name
    module: str
    # geo codes the module ran over; rows missing within them mean 0, not unknown
    # (T3's rdd path omits tree-less buildings, Tree_count omits tree-less units)
    zero_fill: list[str] = field(default_factory=list)
    # geography column `zero_fill` codes belong to (from the run manifest);
    # None only for legacy manifest-less Tree_count runs
    zero_fill_level: str | None = None
    # metrics computed from the file's columns: metric name -> SQL expression
    expressions: dict[str, str] = field(default_factory=dict)

    @property
    def metrics(self) -> list[str]:
        """All metric names provided by this source (mapped columns plus computed expressions)."""
        return [*self.columns.values(), *self.expressions]


@dataclass
class UnitLayer:
    """An aggregation geography: a census level or a DGGS grid."""

    name: str  # code column, e.g. LSOA21CD or h3_9
    label: str | None  # from the study's settings; None for a grid, which is named in the reader's language
    boundaries: Path
    overlay: Path | None  # building_id -> code lookup, for building averages
    sources: list[Source] = field(default_factory=list)
    merged: bool = False  # metrics come from Merge, which already averages buildings
    name_col: str | None = None  # boundaries column with each unit's display name


@dataclass
class TreeSource:
    """Tree crown files backing the map, with the columns holding height and area."""
    paths: list[Path]
    height_col: str
    area_col: str
    layer: str | None = None
    trees_crs: str | None = None
    tree_units: str = "m"


@dataclass
class ParkSource:
    """Park polygons backing the map, and the filter criteria T300 applied."""
    path: Path
    min_area_ha: float | None  # parks below this are ignored by T300 (park_min_area_ha)
    function_col: str | None = None
    function_value: object = None


@dataclass
class Catalog:
    """Everything the map viewer needs to find and interpret one study area's outputs."""
    study_area_name: str
    crs: str
    base_dir: Path
    buildings: Path
    building_sources: list[Source]
    unit_layers: list[UnitLayer]
    trees: TreeSource | None
    census_levels: list[str] = field(default_factory=list)
    parks: ParkSource | None = None
    # rule flag -> metric it tests (see Metric.gradient)
    rule_gradients: dict[str, str] = field(default_factory=dict)
    t3_metric: str | None = None
    """Which metric the run's `meets_3` followed, from Merge's `verdance_rule` record."""
    spectral: dict | None = None
    """How the satellite indices were measured, from the Spectral run's own record."""
    satellite: Path | None = None
    """The 10 m satellite raster Spectral saved, if there is a readable one."""

    def fingerprint_paths(self) -> list[Path]:
        """Every input file the viz store is built from, for staleness checks."""
        paths = [self.buildings] + ([self.parks.path] if self.parks else [])
        for src in self.building_sources + [s for u in self.unit_layers for s in u.sources]:
            paths += _expand(src.path)
        for u in self.unit_layers:
            paths += [u.boundaries] + ([u.overlay] if u.overlay else [])
        if self.trees:
            paths += self.trees.paths
        if self.satellite:
            paths.append(self.satellite)
        # Include module manifests so re-runs changing query_method or failed/succeeded
        # regions invalidate cached viz.duckdb stores.
        for mod_dir in sorted(self.base_dir.iterdir()) if self.base_dir.is_dir() else []:
            if mod_dir.is_dir():
                paths += sorted(mod_dir.glob("_manifest*.json"))
        return sorted(set(paths))


def describe(name: str, module: str = "") -> Metric:
    """A metric's facts inferred from its column name (kind, rule threshold, which end is good).

    `mean_<metric>` (a building metric averaged per area) inherits its metric's
    kind and threshold.
    """
    if name.startswith("mean_"):
        return replace(describe(name[len("mean_"):], module), name=name)
    if name in RULE_FLAGS:
        return Metric(name, module or "Rule", "boolean", better="high")
    if re.fullmatch(rf"pct_(({'|'.join(WEIGHT_UNITS)})_)?({'|'.join(RULE_FLAGS)})", name):
        return Metric(name, module or "Rule", "percent", better="high")
    if re.fullmatch(rf"{CRITERIA_MET}(_({'|'.join(T3_METRICS)}))?", name):
        return Metric(name, module or "Rule", "count", 3, "high")
    if re.fullmatch(r"tree_count_\d+m", name):
        return Metric(name, module or "T3", "count", RULE_MIN_TREES, "high")
    if re.fullmatch(r"visible_trees(_ground)?_\d+m", name):
        return Metric(name, module or "Visibility", "count", RULE_MIN_TREES, "high")
    if re.fullmatch(r"share_visible_\d+m", name):
        return Metric(name, module or "Visibility", "percent", better="high")
    if name == "canopy_cover":
        return Metric(name, module or "T30", "percent", RULE_MIN_CANOPY, "high")
    if name == "unit_canopy_cover":
        return Metric(name, module or "Rule", "percent", RULE_MIN_CANOPY, "high")
    if re.fullmatch(r"building_canopy_cover_\d+m", name):
        return Metric(name, module or "T30_buildings", "percent", RULE_MIN_CANOPY, "high")
    if name in ("distance_euclidean", "park_distance_euclidean", "distance_manhattan", "park_distance_manhattan"):
        return Metric(name, module or "T300", "distance", RULE_MAX_DISTANCE, "low")
    if name in ("distance_water", "water_distance"):
        return Metric(name, module or "T300", "distance", better="low")
    if name == "building_height":
        return Metric(name, module or "Heights", "value")
    if name == "clear_observations":
        return Metric(name, module or "Spectral", "count", better="high")
    if name == "n_buildings":
        return Metric(name, module or "Other", "count")
    if name in ("total_trees", "tree_count"):
        return Metric(name, module or "Tree_count", "count", better="high")
    if name in ("NDVI", "NDWI", "NDBI"):
        return Metric(name, module or "Spectral", "index", better="high" if name == "NDVI" else None)
    return Metric(name, module or "Other", "index" if module == "Spectral" else "value")


def _expand(path: str) -> list[Path]:
    p = Path(path)
    return sorted(p.parent.glob(p.name)) if any(c in path for c in "*?[") else [p]


def _source(db: Path, module_dir: Path, parquet: str, csv_glob: str, key: str, columns: dict[str, str], module: str) -> Source | None:
    """Prefer the Merge parquet, else the module CSVs; None when neither exists."""
    if (db / parquet).exists():
        return Source(str(db / parquet), "parquet", key, columns, module)
    if list(module_dir.glob(csv_glob)):
        return Source(str(module_dir / csv_glob), "csv", key, columns, module)
    return None


def _zero_fill_codes(directory: Path, process: str, buffer: int | None = None) -> list[str]:
    """The regions where a feature absent from this module's output is a measured zero.

    The rule Merge applies, so the map and the parquets agree. It used to be
    every region with a CSV on disk, which drew a zero for a building the
    default `sql` join had failed to match, and for a whole district whose
    latest run had failed. Tree_count without a manifest is filled wherever it
    left an output, as Merge does; T3 without one is not filled at all.
    """
    status = read_module_status(directory, f"{buffer}m" if buffer is not None else None)
    present = regions_with_output(directory, process, buffer)
    if process == "Tree_count" and not status.recorded:
        return sorted(present)
    return sorted(
        code for code in present & status.succeeded
        if region_evidence(status, directory, process, code, buffer).may_read_absent_as_zero
    )


def _zero_fill_licence(directory: Path, process: str, buffer: int | None = None) -> tuple[list[str], str | None]:
    """`(codes, geo_level)` where absent rows mean 0; `geo_level` scopes the match to one column."""
    status = read_module_status(directory, f"{buffer}m" if buffer is not None else None)
    codes = _zero_fill_codes(directory, process, buffer)
    return codes, (status.geo_level if status.recorded else None)


def _csv_header(path: str) -> list[str]:
    files = _expand(path)
    if not files:
        return []
    with open(files[0], newline="") as f:
        return next(csv.reader(f), [])


def _parquet_columns(path: Path) -> list[str]:
    import pyarrow.parquet as pq

    return pq.read_schema(path).names


def _columns(src_path: str, fmt: str) -> list[str]:
    if fmt == "parquet":
        return _parquet_columns(Path(src_path))
    # the store reads a CSV glob with union_by_name = true, so a column present only in a
    # later file still matters; union the headers across all files, keeping first-seen order
    seen: list[str] = []
    for file in _expand(src_path):
        for col in _csv_header(str(file)):
            if col not in seen:
                seen.append(col)
    return seen


def _building_sources(cfg: VerdanceConfig, base: Path, db: Path) -> list[Source]:
    sources: list[Source | None] = []

    buffers = sorted(set(_buffers_in(db, "T3", "parquet")) | set(_buffers_in(base / "T3", "T3", "csv")))
    for b in buffers:
        col = f"tree_count_{b}m"
        src = _source(db, base / "T3", f"T3_{b}m.parquet", f"*_{b}m.csv", BUILDING_KEY, {col: col}, "T3")
        if src:
            src.zero_fill, src.zero_fill_level = _zero_fill_licence(base / "T3", "T3", b)
        sources.append(src)

    t300 = _source(db, base / "T300", "T300.parquet", "*.csv", BUILDING_KEY, {}, "T300")
    if t300:
        cols = _columns(t300.path, t300.fmt)
        t300.columns = {c: c for c in ("distance_euclidean", "distance_manhattan") if c in cols}
        sources.append(t300)

    buffers = sorted(set(_buffers_in(db, "T30_buildings", "parquet")) | set(_buffers_in(base / "T30_buildings", "T30_buildings", "csv")))
    for b in buffers:
        sources.append(_source(
            db, base / "T30_buildings", f"T30_buildings_{b}m.parquet", f"*_{b}m.csv",
            BUILDING_KEY, {"canopy_cover": f"building_canopy_cover_{b}m"}, "T30_buildings",
        ))

    buffers = sorted(set(_buffers_in(db, "Visibility", "parquet")) | set(_buffers_in(base / "Visibility", "Visibility", "csv")))
    for b in buffers:
        src = _source(
            db, base / "Visibility", f"Visibility_{b}m.parquet", f"*_{b}m.csv",
            BUILDING_KEY, {}, "Visibility",
        )
        if src:
            vcols = _columns(src.path, src.fmt)
            src.columns = {
                c: f"{c}_{b}m"
                for c in ("visible_trees", "visible_trees_ground")
                if c in vcols
            }
            if "visible_trees" in vcols and "candidate_trees" in vcols:
                # how much obstruction costs: of the trees within the buffer, the share in view (none nearby -> null)
                src.expressions[f"share_visible_{b}m"] = (
                    "round(100.0 * visible_trees / NULLIF(candidate_trees, 0), 1)"
                )
        sources.append(src)

    heights = _heights_parquet(cfg, db)
    if heights is not None:
        sources.append(Source(str(heights), "parquet", BUILDING_KEY, {"building_height": "building_height"}, "Heights"))

    rule = _rule_parquet(db)
    if rule is not None:
        cols = _parquet_columns(rule)
        columns = {c: c for c in RULE_FLAGS if c in cols}
        # the unit canopy the rule's "30" used (T30_buildings canopy already has its own metric)
        if "canopy_cover" in cols:
            columns["canopy_cover"] = "unit_canopy_cover"
        sources.append(Source(str(rule), "parquet", BUILDING_KEY, columns, "Rule"))

    buildings_cols = _parquet_columns(db / "buildings.parquet")
    if "distance_water" in buildings_cols:
        sources.append(Source(str(db / "buildings.parquet"), "parquet", BUILDING_KEY, {"distance_water": "distance_water"}, "T300"))

    return [s for s in sources if s and s.columns]


def _grid_suffixes(db: Path) -> list[str]:
    """Grid columns (e.g. h3_9) of the DGGS boundaries built in the database."""
    out = []
    for path in sorted(db.glob("*_boundaries_res*.parquet")):
        m = re.fullmatch(r"(\w+?)_boundaries_res(\d+)\.parquet", path.name)
        if m and m.group(1) in SYSTEM_NAMES:
            out.append(f"{m.group(1)}_{m.group(2)}")
    return out


def _rule_parquet(db: Path) -> Path | None:
    """Published per-building rule parquet: census merge if present, else the first DGGS merge."""
    census_rule = db / "T3_30_300_buildings.parquet"
    if census_rule.exists():
        return census_rule
    for g in _grid_suffixes(db):
        grid_rule = db / f"T3_30_300_buildings_{g}.parquet"
        if grid_rule.exists():
            return grid_rule
    for grid_rule in sorted(db.glob("T3_30_300_buildings_*.parquet")):
        return grid_rule
    return None


def _unit_sources(base: Path, db: Path, census_levels: list[str] | None = None) -> list[Source]:
    """Native unit-level outputs keyed on the finest geography column they carry.

    Census-unit runs use the plain names; DGGS runs of T30, Tree_count, Spectral and
    Merge use grid-suffixed ones (T30_h3_9/, T3_30_300_spectral_h3_9.parquet).
    T30, Tree_count and Spectral record the parent `geo_level` beside
    `sub_geo_level` via `with_parent_code()` (and Spectral's GEE properties
    arrive alphabetically), so the unit key cannot be assumed to sit at column 0:
    for a grid suffix we pick the grid column when present, otherwise the finest
    configured census level present in the file, and exclude every parent level
    from the metric columns.
    """
    level_order = list(census_levels or [])
    grid_cols = _grid_suffixes(db)
    all_geo_cols = set(level_order) | set(grid_cols)

    def _pick_key(cols: list[str], grid_col: str | None) -> str:
        if grid_col and grid_col in cols:
            return grid_col
        # Finest configured census level present in the output (level_order is coarsest -> finest)
        present = [lv for lv in level_order if lv in cols]
        if present:
            return present[-1]
        return cols[0]

    sources = []
    for grid_col in [None, *grid_cols]:
        suffix = "" if grid_col is None else f"_{grid_col}"
        merged = db / f"T3_30_300_spectral{suffix}.parquet"
        if merged.exists():
            cols = _parquet_columns(merged)
            if cols:
                key = grid_col if (grid_col and grid_col in cols) else cols[0]
                exclude = _SKIP_COLUMNS | {key} | all_geo_cols
                sources.append(Source(str(merged), "parquet", key, {c: c for c in cols if c not in exclude}, "Merge"))
        for module in ("T30", "Tree_count", "Spectral"):
            name = f"{module}{suffix}"
            src = _source(db, base / name, f"{name}.parquet", "*.csv", "", {}, module)
            if not src:
                continue
            cols = _columns(src.path, src.fmt)
            if not cols:
                continue
            key = _pick_key(cols, grid_col)
            exclude = _SKIP_COLUMNS | {key} | all_geo_cols
            src.key = key
            src.columns = {c: c for c in cols if c not in exclude}
            if module == "Tree_count":
                src.zero_fill, src.zero_fill_level = _zero_fill_licence(base / name, "Tree_count")
            sources.append(src)
    return [s for s in sources if s.columns]


def _unit_layers(cfg: VerdanceConfig, db: Path, unit_sources: list[Source]) -> list[UnitLayer]:
    layers = []
    overlay = db / "census_buildings_overlay.parquet"
    for level in cfg.columns.geo_levels:
        layers.append(UnitLayer(
            level, cfg.columns.geo_level_labels.get(level, level), db / "census_boundaries.parquet",
            overlay if overlay.exists() else None, name_col=cfg.columns.geo_level_names.get(level),
        ))
    for path in sorted(db.glob("*_boundaries_res*.parquet")):
        m = re.fullmatch(r"(\w+?)_boundaries_res(\d+)\.parquet", path.name)
        if not m or m.group(1) not in SYSTEM_NAMES:
            continue
        system, res = m.group(1), int(m.group(2))
        grid_overlay = db / f"{system}_buildings_overlay_res{res}.parquet"
        layers.append(UnitLayer(
            f"{system}_{res}", None, path, grid_overlay if grid_overlay.exists() else None,
        ))

    by_name = {u.name: u for u in layers}
    for src in unit_sources:
        layer = by_name.get(src.key)
        if layer is None:
            continue
        if src.module == "Merge":
            layer.merged = True
        # a metric in both Merge's table and a module's output takes Merge's value
        # where it has one, else the module's (see store._join_metrics)
        if src.columns:
            layer.sources.append(src)
    return layers


def _heights_parquet(cfg: VerdanceConfig, db: Path) -> Path | None:
    """The building heights table of the configured heights chain, if built (`-p Heights` / Visibility)."""
    from ..heights.enrich import heights_cache_path

    if not (db / "buildings.parquet").exists():
        return None
    path = heights_cache_path(cfg)
    return path if path.exists() else None


def _t3_metric(db: Path) -> str | None:
    """Which metric the run counted the rule's "3" by, from Merge's own record."""
    from ..merge import read_rule_metadata

    rule = _rule_parquet(db)
    meta = read_rule_metadata(rule) if rule is not None else None
    return (meta or {}).get("t3_metric")


def _rule_gradients(db: Path) -> dict[str, str]:
    """Which metric each rule flag tests: Merge's verdance_rule metadata, else the columns beside the flags."""
    from ..merge import read_rule_metadata

    rule = _rule_parquet(db)
    if rule is None:
        return {}
    cols = _parquet_columns(rule)
    out = {}
    if t := next((c for c in cols if re.fullmatch(r"tree_count_\d+m", c)), None):
        out["meets_3"] = out["meets_3_proximity"] = t
    if v := next((c for c in cols if re.fullmatch(r"visible_trees_\d+m", c)), None):
        out["meets_3_visibility"] = v
    meta = read_rule_metadata(rule)
    if meta and meta.get("t3_col") in cols:
        out["meets_3"] = meta["t3_col"]
    if c := next((c for c in cols if re.fullmatch(r"building_canopy_cover_\d+m", c)), None):
        out["meets_30"] = c
    elif "canopy_cover" in cols:
        out["meets_30"] = "unit_canopy_cover"
    if d := next((c for c in ("distance_euclidean", "distance_manhattan") if c in cols), None):
        out["meets_300"] = d
    if "meets_3_30_300" in cols:
        out["meets_3_30_300"] = CRITERIA_MET
    for metric in T3_METRICS:
        if f"meets_3_30_300_{metric}" in cols:
            out[f"meets_3_30_300_{metric}"] = f"{CRITERIA_MET}_{metric}"
    return out


def _park_source(cfg: VerdanceConfig, db: Path) -> ParkSource | None:
    path = db / "parks_sites.parquet"
    if not path.exists():
        return None
    return ParkSource(
        path,
        cfg.park_min_area_ha,
        function_col=cfg.columns.park_function_col,
        function_value=cfg.columns.park_function_value,
    )


def _tree_source(cfg: VerdanceConfig) -> TreeSource | None:
    if not cfg.data.trees_dir:
        return None
    p = Path(cfg.data.trees_dir)
    # same files T3 reads: a single file, or the .gpkg/.parquet tiles of a directory (e.g. from -p Trees)
    paths = [p] if p.is_file() else sorted([*p.glob("*.gpkg"), *p.glob("*.parquet"), *p.glob("*.geoparquet")])
    if not paths:
        return None
    return TreeSource(
        paths,
        cfg.columns.tree_height_col,
        cfg.columns.tree_area_col,
        layer=cfg.columns.tree_layer,
        trees_crs=cfg.data.trees_crs,
        tree_units=cfg.data.tree_units,
    )


def _satellite_raster(db: Path) -> Path | None:
    from ..optional.spectral_raster import RASTER_NAME, raster_params

    path = db / RASTER_NAME
    return path if raster_params(path) is not None else None


def build_catalog(cfg: VerdanceConfig) -> Catalog:
    """Inspect `<output.base_dir>` and list every layer and metric that can be mapped."""
    base = Path(cfg.output.base_dir)
    db = base / "database"
    buildings = db / "buildings.parquet"
    if not buildings.exists():
        raise FileNotFoundError(
            f"{buildings} not found — run at least one verdance module (e.g. `verdance run -p T3`) first"
        )
    unit_sources = _unit_sources(base, db, list(cfg.columns.geo_levels))
    return Catalog(
        study_area_name=cfg.study_area_name,
        crs=cfg.crs,
        base_dir=base,
        buildings=buildings,
        building_sources=_building_sources(cfg, base, db),
        unit_layers=_unit_layers(cfg, db, unit_sources),
        trees=_tree_source(cfg),
        census_levels=list(cfg.columns.geo_levels),
        parks=_park_source(cfg, db),
        rule_gradients=_rule_gradients(db),
        t3_metric=_t3_metric(db),
        spectral=spectral_record(cfg),
        satellite=_satellite_raster(db),
    )
