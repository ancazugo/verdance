"""
Final aggregation pipeline: merges T3, T30, T300, spectral, and tree count outputs.

Spectral, T30_buildings and Visibility are optional throughout — when their
outputs don't exist the merged table simply omits the corresponding columns.
Besides the per-unit means, the 3-30-300 rule is evaluated per building
(compute_compliance) and summarised as the share of buildings meeting it.
"""

import re
from pathlib import Path

from collections import namedtuple

import numpy as np
import pandas as pd
from loguru import logger
from pyspark.sql.dataframe import DataFrame
from pyspark.sql.session import SparkSession

from .config.schema import VerdanceConfig
from .optional.spectral import OBSERVATIONS_COLUMN
from .optional.spectral_settings import sensor_name
from .pipeline import (
    WEIGHT_COLUMN,
    build_buildings_overlay,
    canopy_provenance,
    ensure_dggs_files,
    t3_method,
    park_eligibility,
    unit_output_name,
)
from .utils.canopy import BOUND_COLUMNS, with_coverage_bounds
from .utils.data_processing import save_temp_file, sql_str
from .utils.manifest import (
    FAILED,
    INCOMPLETE,
    MEASURED,
    UNREACHABLE,
    read_module_status,
    warn_on_incomplete_runs,
)
from .utils.run_status import (
    NO_ACCESS_IN_RANGE,
    ROUTE_COLUMNS,
    SPARSE_QUERY_METHOD,
    region_evidence,
    region_output_path,
    regions_with_output,
)


def module_output_dirs(
    base_dir: Path, dggs: str | None = None, dggs_resolution: int | None = None
) -> dict[str, Path]:
    """Directory holding each module's per-region CSVs and its manifest.

    In DGGS mode the unit-level modules sit under grid-suffixed names so grid
    and census-unit results coexist. Shared by the partial-run warning and the
    per-criterion status columns, so the two cannot disagree about where a
    module's record lives.
    """
    dirs = {
        "T3": base_dir / "T3",
        "T30_buildings": base_dir / "T30_buildings",
        "Visibility": base_dir / "Visibility",
    }
    for module in ("T30", "T300", "Tree_count", "Spectral"):
        dirs[module] = base_dir / unit_output_name(module, dggs, dggs_resolution)
    return dirs


def _region_csvs(directory: Path, process: str, buffer: int | None = None) -> tuple[list[Path], list[Path]]:
    """`(usable, superseded)` per-region CSVs of one module run.

    A module writes a region's CSV only on success, so a region that succeeded
    once and failed on a later run keeps the earlier file. Its manifest says the
    region failed; the file is a number the latest run does not stand behind.
    Only regions recorded as *failed* are set aside. One the manifest does not
    mention keeps its file, or a study from before manifests would lose every
    output it has.
    """
    pattern = f"*_{buffer}m.csv" if buffer is not None else "*.csv"
    # A zero-byte file is a truncated write: no header, nothing to read
    files = sorted(f for f in Path(directory).glob(pattern) if f.stat().st_size)
    status = read_module_status(directory, f"{buffer}m" if buffer is not None else None)
    failed = {region_output_path(directory, process, code, buffer) for code in status.failed}
    superseded = [f for f in files if f in failed]
    if superseded:
        logger.warning(
            f"{process}: leaving out {len(superseded)} output file(s) from an earlier run of regions that have "
            f"since failed: {[f.name for f in superseded]}. Their values are unknown until the module is re-run."
        )
    return [f for f in files if f not in failed], superseded


def _spark_path(path: Path) -> str:
    """`path` with Hadoop's glob characters escaped, so a geo code holding one names a file and not a pattern."""
    return re.sub(r"([\\*?\[\]{}])", r"\\\1", str(path))


def _read_region_csvs(sedona: SparkSession, files: list[Path], id_cols: set[str]) -> DataFrame:
    """Read per-region CSVs into one frame, matching columns by name and keeping `id_cols` as strings.

    Spark reads a list of CSVs by *position*, under whichever file's header it
    met first. Files of different versions share a directory as soon as one
    region is re-run after an upgrade, and then a column added in the middle
    shifts every one after it: a unit's pixel count was published as its canopy
    area. So files are grouped by header, and the groups joined by name.
    """
    from pyspark.sql import functions as F
    from pyspark.sql.types import StringType, StructField, StructType

    by_header: dict[str, list[str]] = {}
    for file in files:
        with open(file, encoding="utf-8-sig") as handle:
            by_header.setdefault(handle.readline().strip(), []).append(_spark_path(file))

    def _read(paths: list[str]) -> DataFrame:
        # Read once with inferSchema for numeric metrics, then force ID/code columns to StringType if needed
        inferred = sedona.read.format("csv").option("header", True).option("inferSchema", True).load(paths)
        # Only re-read if an ID column was inferred as non-string
        if any(f.name in id_cols and not isinstance(f.dataType, StringType) for f in inferred.schema.fields):
            schema = StructType([
                StructField(f.name, StringType() if f.name in id_cols else f.dataType, True)
                for f in inferred.schema.fields
            ])
            return sedona.read.format("csv").option("header", True).schema(schema).load(paths)
        return inferred

    frames = [_read(paths) for paths in by_header.values()]
    if len(frames) == 1:
        return frames[0]

    logger.info(f"{files[0].parent.name}: outputs of {len(frames)} different formats, combined by column name")
    # A column with no value anywhere in one group is inferred as a string there,
    # and would drag the other groups' numbers to strings with it.
    numeric = {
        f.name: f.dataType for frame in frames for f in frame.schema.fields if not isinstance(f.dataType, StringType)
    }
    combined = None
    for frame in frames:
        for f in frame.schema.fields:
            if (
                isinstance(f.dataType, StringType) and f.name in numeric and f.name not in id_cols
                and not frame.filter(F.col(f"`{f.name}`").isNotNull()).head(1)
            ):
                frame = frame.withColumn(f.name, F.col(f"`{f.name}`").cast(numeric[f.name]))
        combined = frame if combined is None else combined.unionByName(frame, allowMissingColumns=True)
    return combined


def merge_output_csv(
    sedona: SparkSession, cfg: VerdanceConfig, t3_buffer_lst: list[int], file_format: str = "parquet",
    dggs: str | None = None, dggs_resolution: int | None = None,
) -> None:
    """Consolidate the per-geo CSV files of each module into one parquet per module.

    Modules with no CSV output (e.g. Spectral when it was never run) are
    skipped with a warning instead of failing. With a DGGS, T30, Tree_count and
    Spectral are read from (and written to) their grid-suffixed names, e.g. T30_h3_9.

    A region its module's manifest records as failed contributes nothing, even
    where an earlier run left a CSV for it (see `_region_csvs`).
    """
    logger.info("Merging module CSV outputs into parquet")

    db_dir = Path(cfg.output.base_dir) / "database"
    base = Path(cfg.output.base_dir)

    # Surface partial runs before consolidating: a module that failed on some
    # geo codes would otherwise merge cleanly into an under-reporting table
    module_dirs = module_output_dirs(base, dggs, dggs_resolution)
    warn_on_incomplete_runs(base, module_dirs)

    # Columns that carry IDs or geo codes and must stay strings so leading zeros are never stripped
    id_cols = set(cfg.columns.geo_levels) | {
        "building_id", "closest_park_access_id", "closest_park_site_id",
    }
    if dggs is not None and dggs_resolution is not None:
        from .dggs import get_system
        id_cols.add(get_system(dggs).column_name(dggs_resolution))

    def _consolidate(directory: Path, process: str, out_path: Path, buffer: int | None = None) -> bool:
        """Write one module run's parquet; False when it left no output at all."""
        usable, superseded = _region_csvs(directory, process, buffer)
        if not usable and not superseded:
            return False
        # Every region failed on its latest run: publish the columns and no rows,
        # rather than leave the previous merge's parquet there to be read as current.
        sdf = _read_region_csvs(sedona, usable or superseded, id_cols)
        if not usable:
            sdf = sdf.limit(0)
        save_temp_file(sdf, out_path, coalesce=1, file_format=file_format, return_df=False)
        return True

    for buffer in t3_buffer_lst:
        if not _consolidate(base / "T3", "T3", db_dir / f"T3_{buffer}m.parquet", buffer):
            logger.warning(f"No T3 CSV outputs found for buffer {buffer}m — skipping")

    for module in ["T30", "T300", "Spectral", "Tree_count"]:
        name = unit_output_name(module, dggs, dggs_resolution)
        if not _consolidate(base / name, module, db_dir / f"{name}.parquet"):
            logger.warning(f"No {name} CSV outputs found — skipping")

    # per-buffer modules: one consolidated parquet per buffer radius
    for name in ["T30_buildings", "Visibility"]:
        for buffer in _buffers_in(base / name, name, "csv"):
            _consolidate(base / name, name, db_dir / f"{name}_{buffer}m.parquet", buffer)


def _buffers_in(directory: Path, prefix: str, extension: str) -> list[int]:
    """Buffer radii for which `<prefix>_*<buffer>m.<extension>` outputs exist in directory."""
    if not directory.exists():
        return []
    return sorted({
        int(m.group(1))
        for f in directory.glob(f"{prefix}_*m.{extension}")
        if (m := re.search(rf"_(\d+)m\.{extension}$", f.name))
    })


def read_parquet_files(
    sedona: SparkSession, cfg: VerdanceConfig, t3_buffer_lst: list[int],
    dggs: str | None = None, dggs_resolution: int | None = None,
) -> dict:
    """Register available consolidated parquet files as Spark temp views.

    Returns a dict with a boolean per optional table ('spectral') and raises
    if a required module output is missing. Rebuilds the buildings overlay
    lookup if the parquet cache predates it. When a DGGS is given, the
    boundaries and overlay views use the grid cells.
    """
    db_dir = Path(cfg.output.base_dir) / "database"

    missing = []
    for module in ["T30", "T300", "Tree_count"]:
        name = unit_output_name(module, dggs, dggs_resolution)
        p = db_dir / f"{name}.parquet"
        if not p.exists():
            missing.append(name)
            continue
        sedona.read.format("parquet").load(str(p)).createOrReplaceTempView(module.lower())

    for buffer in t3_buffer_lst:
        p = db_dir / f"T3_{buffer}m.parquet"
        if not p.exists():
            missing.append(f"T3 ({buffer}m)")
            continue
        sedona.read.format("parquet").load(str(p)).createOrReplaceTempView(f"t3_{buffer}m")

    if missing:
        raise FileNotFoundError(
            f"Missing consolidated outputs for: {missing}. Run those modules before Merge."
        )

    spectral_name = unit_output_name("Spectral", dggs, dggs_resolution)
    spectral_parquet = db_dir / f"{spectral_name}.parquet"
    has_spectral = spectral_parquet.exists()
    if has_spectral:
        sedona.read.format("parquet").load(str(spectral_parquet)).createOrReplaceTempView("spectral")
    else:
        logger.warning(f"No {spectral_name} output found — merged table will omit spectral indices")

    t30_buildings_buffers = _buffers_in(db_dir, "T30_buildings", "parquet")
    for buffer in t30_buildings_buffers:
        sedona.read.format("parquet").load(
            str(db_dir / f"T30_buildings_{buffer}m.parquet")
        ).createOrReplaceTempView(f"t30_buildings_{buffer}m")
    if not t30_buildings_buffers:
        logger.warning("No T30_buildings output found — merged table will omit per-building canopy cover")

    visibility_buffers = _buffers_in(db_dir, "Visibility", "parquet")
    for buffer in visibility_buffers:
        sedona.read.format("parquet").load(
            str(db_dir / f"Visibility_{buffer}m.parquet")
        ).createOrReplaceTempView(f"visibility_{buffer}m")

    sedona.read.format("geoparquet").load(str(db_dir / "buildings.parquet")).createOrReplaceTempView("buildings")

    if dggs is not None:
        boundaries_parquet, overlay_parquet = ensure_dggs_files(sedona, db_dir, cfg, dggs, dggs_resolution)
    else:
        boundaries_parquet = db_dir / "census_boundaries.parquet"
        overlay_parquet = db_dir / "census_buildings_overlay.parquet"
        if not overlay_parquet.exists():
            build_buildings_overlay(db_dir, cfg)

    sedona.read.format("geoparquet").load(str(boundaries_parquet)).createOrReplaceTempView("boundaries")
    sedona.read.format("parquet").load(str(overlay_parquet)).createOrReplaceTempView("boundaries_buildings_overlay")

    return {
        "has_spectral": has_spectral,
        "t30_buildings_buffers": t30_buildings_buffers,
        "visibility_buffers": visibility_buffers,
    }


def _sub_to_geo_join(geo_level: str, sub_geo_level: str) -> str:
    """SQL fragment joining a sub_geo_level table alias `t` up to geo_level via boundaries.

    Correct only where a sub_geo_level code identifies its unit on its own. Where
    it does not — two districts that both have a `Ward 01` — the lookup returns
    both parents and multiplies the row. Prefer `_sub_level_parent`, which uses
    the table's own parent code when the module recorded one.
    """
    return f"""
    LEFT JOIN (SELECT DISTINCT {sub_geo_level}, {geo_level} FROM boundaries) b
    ON t.{sub_geo_level} = b.{sub_geo_level}
    """


_PARENT_KEY_WARNED: set[tuple[str, str]] = set()


def _sub_level_parent(sedona: SparkSession, table: str, geo_level: str, sub_geo_level: str) -> tuple[str, str]:
    """`(parent_expr, join_sql)` for rolling a sub_geo_level `table` up to geo_level.

    A sub-level code is unique only within its parent. Two districts that each
    have a `Ward 01` are ordinary in census hierarchies, and looking the parent
    up through `boundaries` by the child code alone then matches both: the
    measured 10 % of one district's Ward 01 and the 60 % of the other's are
    joined to both districts, and each reports 35 % — not merely wrong but
    identically wrong for both, so nothing in the output looks out of place.

    T30, Tree_count and Spectral loop over a parent code and write one CSV per
    parent, so they know the parent; they now record it as a column, and this
    returns it. A table written before that lands has only the child code, and
    the lookup is the best that can be done with it — so the fallback stays,
    with a warning naming the table, because a silently halved canopy figure is
    worse than a noisy one.
    """
    cols_by_lower = {c.lower(): c for c in sedona.table(table).columns}
    if geo_level.lower() in cols_by_lower:
        return f"t.{cols_by_lower[geo_level.lower()]}", ""
    # When a module ran at a coarser level (e.g. geo_levels[0]) than the merge
    # (e.g. geo_levels[-2]), the table carries that coarser parent alongside
    # sub_geo_level. Joining through `boundaries` on BOTH the recorded parent
    # column(s) and sub_geo_level keeps duplicate child codes across parents
    # separated instead of collapsing them.
    if sedona.catalog.tableExists("boundaries"):
        skip = {"geometry", "area", geo_level.lower(), sub_geo_level.lower()}
        b_cols = [c for c in sedona.table("boundaries").columns if c.lower() not in skip]
        shared = [(cols_by_lower[c.lower()], c) for c in b_cols if c.lower() in cols_by_lower]
        if shared:
            sel_cols = ", ".join(dict.fromkeys([*(b for _, b in shared), sub_geo_level, geo_level]))
            on_clause = " AND ".join(
                [*(f"t.{t_col} = b.{b_col}" for t_col, b_col in shared), f"t.{sub_geo_level} = b.{sub_geo_level}"]
            )
            return (
                f"b.{geo_level}",
                f"\n    LEFT JOIN (SELECT DISTINCT {sel_cols} FROM boundaries) b\n    ON {on_clause}\n    ",
            )
    if (table, geo_level) not in _PARENT_KEY_WARNED:
        _PARENT_KEY_WARNED.add((table, geo_level))
        logger.warning(
            f"{table} carries no {geo_level} column, so its {sub_geo_level} codes are matched to a parent "
            f"through boundaries. Any {sub_geo_level} code used in more than one {geo_level} will be counted "
            f"in each of them. Re-run that module to record the parent code."
        )
    return f"b.{geo_level}", _sub_to_geo_join(geo_level, sub_geo_level)


#: What a canopy row holds about the area it was measured over, when the module
#: that wrote it recorded them (an output from before plan item 4 does not).
CANOPY_AREA_COLUMNS = ("canopy_area_m2", "canopy_modelled_m2", "observed_area_m2", "eligible_area_m2")


def _canopy_areas_recorded(sedona: SparkSession, table: str) -> bool:
    """Whether this canopy output says what area it was measured over."""
    cols = {c.lower() for c in sedona.table(table).columns}
    return all(c in cols for c in CANOPY_AREA_COLUMNS)


def _canopy_area_rollup(prefix: str = "", unknown: bool = False) -> str:
    """SQL summing a canopy output's areas and re-deriving the whole-area bounds.

    The bounds cannot be averaged — a district is not the mean of its wards'
    uncertainty — so they are recomputed from the summed areas: the low end
    assumes none of the unobserved ground is canopy, the high end all of it.
    Aggregating this way keeps a district whose wards were each half observed
    reading as half observed, rather than as a confident average of two
    half-known figures.

    `unknown` says the output records `canopy_unknown_m2`, the crowns of no
    recorded height, which belong in the high end too.
    """
    canopy, observed, eligible = (
        f"SUM({prefix}canopy_area_m2)", f"SUM({prefix}observed_area_m2)", f"SUM({prefix}eligible_area_m2)"
    )
    unobserved = f"SUM(GREATEST(0, {prefix}eligible_area_m2 - {prefix}observed_area_m2))"
    denom = f"({observed} + {unobserved})"
    heightless = f"COALESCE(SUM({prefix}canopy_unknown_m2), 0)" if unknown else "0"
    return f"""
        , ROUND({canopy}, 3) AS canopy_area_m2
        , ROUND(SUM({prefix}canopy_modelled_m2), 3) AS canopy_modelled_m2
        , ROUND({observed}, 3) AS observed_area_m2
        , ROUND({eligible}, 3) AS eligible_area_m2
        , ROUND(LEAST(100, GREATEST(0, 100 * {canopy} / NULLIF({denom}, 0))), 3) AS canopy_cover_min
        , ROUND(LEAST(100, GREATEST(0, 100 * ({canopy} + {heightless} + {unobserved})
                / NULLIF({denom}, 0))), 3) AS canopy_cover_max
    """


def aggregate_t30(sedona: SparkSession, geo_level: str, sub_geo_level: str) -> DataFrame:
    """Aggregate sub_geo_level canopy cover to geo_level, weighted by observed area.

    The weight is `observed_area_m2` where T30 recorded it and `total_pixels`
    otherwise — the same quantity under two names for a fully observed unit, and
    the right one where part of a unit was never surveyed: weighting a barely
    surveyed unit by its whole area lets the strip that was surveyed speak for
    ground nobody looked at. The observed and eligible areas are carried up
    alongside, so the district says how much of itself was measured.
    """
    areas = _canopy_areas_recorded(sedona, "t30")
    unknown = "canopy_unknown_m2" in {c.lower() for c in sedona.table("t30").columns}
    if geo_level == sub_geo_level:
        weight = "observed_area_m2" if areas else "total_pixels"
        query = f"""
        SELECT {geo_level},
        ROUND(
            SUM(CASE WHEN canopy_cover IS NOT NULL THEN canopy_cover * {weight} END)
            / NULLIF(SUM(CASE WHEN canopy_cover IS NOT NULL THEN {weight} END), 0),
            2
        ) AS canopy_cover
        {_canopy_area_rollup(unknown=unknown) if areas else ""}
        FROM t30
        GROUP BY {geo_level}
        """
    else:
        parent, join = _sub_level_parent(sedona, "t30", geo_level, sub_geo_level)
        weight = "t.observed_area_m2" if areas else "t.total_pixels"
        query = f"""
        SELECT {parent} AS {geo_level},
        ROUND(
            SUM(CASE WHEN t.canopy_cover IS NOT NULL THEN t.canopy_cover * {weight} END)
            / NULLIF(SUM(CASE WHEN t.canopy_cover IS NOT NULL THEN {weight} END), 0),
            2
        ) AS canopy_cover
        {_canopy_area_rollup("t.", unknown=unknown) if areas else ""}
        FROM t30 t
        {join}
        GROUP BY {parent}
        """
    t30_agg = sedona.sql(query)
    t30_agg.createOrReplaceTempView("t30_agg")
    return t30_agg


def aggregate_tree_count(sedona: SparkSession, geo_level: str, sub_geo_level: str) -> DataFrame:
    """Sum sub_geo_level tree counts up to geo_level."""
    if geo_level == sub_geo_level:
        query = f"SELECT {geo_level}, SUM(tree_count) AS total_trees FROM tree_count GROUP BY {geo_level}"
    else:
        parent, join = _sub_level_parent(sedona, "tree_count", geo_level, sub_geo_level)
        query = f"""
        SELECT {parent} AS {geo_level}, SUM(t.tree_count) AS total_trees
        FROM tree_count t
        {join}
        GROUP BY {parent}
        """
    tree_count_agg = sedona.sql(query)
    tree_count_agg.createOrReplaceTempView("tree_count_agg")
    return tree_count_agg


def _aggregate_building_buffers(
    sedona: SparkSession, geo_level: str, buffers: list[int], view_prefix: str,
    columns: list[tuple[str, str]], agg_view: str, ratios: list[tuple[str, str, str]] = (),
) -> DataFrame | None:
    """Average per-building metrics up to geo_level via the buildings overlay, one column per metric and buffer.

    columns holds (value_col, out_prefix) pairs; ratios holds (numerator_col,
    denominator_col, out_prefix) triples, aggregated as 100 * SUM / SUM (null
    where the denominator sums to 0). Columns missing from a buffer's table are
    skipped. Output columns are `<out_prefix>_<buffer>m`. Returns None when no
    buffer exists.
    """
    if not buffers:
        return None

    def select(buffer: int) -> str:
        present = set(sedona.table(f"{view_prefix}_{buffer}m").columns)
        return ", ".join([
            *(f"ROUND(AVG(t.{value_col}), 2) AS {out_prefix}_{buffer}m"
              for value_col, out_prefix in columns if value_col in present),
            *(f"ROUND(100 * SUM(t.{num}) / NULLIF(SUM(t.{den}), 0), 2) AS {out_prefix}_{buffer}m"
              for num, den, out_prefix in ratios if {num, den} <= present),
        ])

    per_buffer = [
        sedona.sql(f"""
        SELECT bbo.{geo_level}, {select(buffer)}
        FROM {view_prefix}_{buffer}m t
        LEFT JOIN boundaries_buildings_overlay bbo ON t.building_id = bbo.building_id
        GROUP BY bbo.{geo_level}
        """)
        for buffer in buffers
    ]
    # full outer join: buffers may have run over different geo code sets
    agg = per_buffer[0]
    for sdf in per_buffer[1:]:
        agg = agg.join(sdf, on=geo_level, how="full")
    agg.createOrReplaceTempView(agg_view)
    return agg


def aggregate_t30_buildings(sedona: SparkSession, geo_level: str, buffers: list[int]) -> DataFrame | None:
    """Average per-building canopy cover up to geo_level via the buildings overlay.

    One `building_canopy_cover_<buffer>m` column per buffer (named to avoid
    clashing with T30's per-area `canopy_cover`). Returns None when no
    T30_buildings output exists.
    """
    return _aggregate_building_buffers(
        sedona, geo_level, buffers, "t30_buildings", [("canopy_cover", "building_canopy_cover")], "t30_buildings_agg"
    )


def aggregate_visibility(sedona: SparkSession, geo_level: str, buffers: list[int]) -> DataFrame | None:
    """Average per-building visible tree counts up to geo_level (`visible_trees_<buffer>m`, from any
    floor, and `visible_trees_ground_<buffer>m`, from the ground floor), and `share_visible_<buffer>m`:
    the % of the unit's building-tree pairs within the buffer where the tree is in view."""
    return _aggregate_building_buffers(
        sedona, geo_level, buffers, "visibility",
        [("visible_trees", "visible_trees"), ("visible_trees_ground", "visible_trees_ground")], "visibility_agg",
        ratios=[("visible_trees", "candidate_trees", "share_visible")],
    )


# 3-30-300 thresholds (Konijnendijk 2023)
RULE_MIN_TREES = 3
RULE_MIN_CANOPY = 30.0
RULE_MAX_DISTANCE = 300.0


def evaluate_rule(
    buildings_df: pd.DataFrame, tree_col: str | None, canopy_col: str | None, distance_col: str,
    tree_cols_by_metric: dict[str, str | None] | None = None,
    null_distance_fails: bool = False,
    canopy_bounds: tuple[str, str] | None = None,
) -> pd.DataFrame:
    """Add per-building 3-30-300 pass/fail columns (nullable booleans).

    meets_3: tree count >= 3; meets_30: canopy cover >= 30 %; meets_300:
    park distance <= 300 m. A missing input (or tree_col/canopy_col None)
    leaves that criterion null; meets_3_30_300 is null unless all three are known.
    When `null_distance_fails=True` (used by Merge when T300's search buffer
    is >= 300 m), a null park distance means no park was reachable within the
    search buffer and evaluates to False rather than unknown.
    tree_cols_by_metric (e.g. {"proximity": "tree_count_50m", "visibility":
    "visible_trees_50m"}) adds a meets_3_<metric> flag per tree count, and the
    combined meets_3_30_300_<metric> it gives, so the metrics not chosen for
    meets_3 stay comparable.

    `canopy_bounds` names the whole-area bounds T30 published (min, max). Where
    they straddle 30 %, the criterion is left unknown: a unit a fifth observed
    with canopy over half of what was observed reports 50 % cover, and its
    whole-unit share is anywhere from 10 % to 90 % — the run cannot say which
    side of the threshold it falls, and publishing a pass asserts that it can.
    Where the whole area was observed both bounds equal the observed cover, so
    a fully surveyed study reads exactly as before.
    """
    df = buildings_df.copy()

    def _flag(col: str | None, ok) -> pd.Series:
        if col is None:
            return pd.Series(pd.NA, index=df.index, dtype="boolean")
        values = pd.to_numeric(df[col], errors="coerce")
        return ok(values).astype("boolean").mask(values.isna())

    df["meets_3"] = _flag(tree_col, lambda v: v >= RULE_MIN_TREES)
    for metric, col in (tree_cols_by_metric or {}).items():
        df[f"meets_3_{metric}"] = _flag(col, lambda v: v >= RULE_MIN_TREES)
    df["meets_30"] = _flag(canopy_col, lambda v: v >= RULE_MIN_CANOPY)
    if canopy_bounds and set(canopy_bounds) <= set(df.columns):
        lo = pd.to_numeric(df[canopy_bounds[0]], errors="coerce")
        hi = pd.to_numeric(df[canopy_bounds[1]], errors="coerce")
        bounded = lo.notna() & hi.notna()
        decided = pd.Series(pd.NA, index=df.index, dtype="boolean")
        decided = decided.mask(bounded & (lo >= RULE_MIN_CANOPY), True)
        decided = decided.mask(bounded & (hi < RULE_MIN_CANOPY), False)
        # Rows with no bounds keep the observed-cover reading; the rest are
        # decided by the bounds, which leaves the straddling ones unknown.
        df["meets_30"] = decided.where(bounded, df["meets_30"])
    if null_distance_fails and distance_col is not None:
        dist_vals = pd.to_numeric(df[distance_col], errors="coerce")
        df["meets_300"] = (dist_vals.notna() & (dist_vals <= RULE_MAX_DISTANCE)).astype("boolean")
    else:
        df["meets_300"] = _flag(distance_col, lambda v: v <= RULE_MAX_DISTANCE)

    def _all_known(cols: list[str]) -> pd.Series:
        # Kleene AND would make "False & NA" False; the combined rule needs all three known
        parts = df[cols]
        return parts.all(axis=1).astype("boolean").mask(parts.isna().any(axis=1))

    df["meets_3_30_300"] = _all_known(["meets_3", "meets_30", "meets_300"])
    for metric in tree_cols_by_metric or {}:
        df[f"meets_3_30_300_{metric}"] = _all_known([f"meets_3_{metric}", "meets_30", "meets_300"])
    return df


#: One criterion of the rule: which module measured it, at which buffer, and
#: which column of the per-building frame carries its value.
CriterionSource = namedtuple("CriterionSource", "name process buffer value_col")


def attach_criterion_status(
    buildings_df: pd.DataFrame,
    base_dir: Path,
    sources: list[CriterionSource],
    *,
    dggs: str | None = None,
    dggs_resolution: int | None = None,
    null_distance_fails: bool = False,
) -> pd.DataFrame:
    """Add `<name>_status` and `<name>_evidence` beside each criterion's value.

    The status says whether the value may be read as an observation, which the
    value alone cannot: a zero can be a measurement, a filled placeholder, or a
    building whose identifier failed to join, and all three look identical in
    the column. Four values, from `utils.manifest`:

    - `measured` — the region finished, its output is on disk, and a value is
      present (or absent in a way the run licenses, i.e. a sparse `rdd` zero).
    - `unreachable` — the region finished and genuinely found no park inside a
      search buffer wide enough to settle the question.
    - `incomplete` — the region was never attempted, was cut short, its output
      has gone, or it finished but this building has no value for a reason the
      run does not license reading as zero.
    - `failed` — the module recorded this region as failed.

    Each module is keyed by the geo level *it* ran at, taken from its own
    manifest, because a module can run at a coarser level than Merge aggregates
    at — looking a code up in the wrong column would report every region as
    unattempted.
    """
    df = buildings_df.copy()
    dirs = module_output_dirs(base_dir, dggs, dggs_resolution)

    for source in sources:
        status_col, evidence_col = f"{source.name}_status", f"{source.name}_evidence"
        if source.value_col is None or source.value_col not in df.columns:
            # No output for this criterion at all; evaluate_rule leaves its flag
            # null, and the status says why rather than leaving a bare null.
            df[status_col] = INCOMPLETE
            df[evidence_col] = f"no {source.process} output for this part of the rule"
            continue

        module_dir = dirs[source.process]
        module_status = read_module_status(
            module_dir, f"{source.buffer}m" if source.buffer is not None else None
        )
        code_col = _status_key_column(module_status, df)
        if code_col is None:
            # Nothing can be looked up, so no region verdict is possible. Say
            # which of the two reasons it is: an absent record and a record
            # keyed by an unknown geography need different fixes.
            df[status_col] = INCOMPLETE
            df[evidence_col] = (
                f"{source.process} recorded geo_level={module_status.geo_level!r}, "
                "which is not a column of this output"
                if module_status.geo_level
                else f"{source.process} has no run manifest recording which geography it ran at"
            )
            continue

        # One disk check per region, not per building.
        per_region = {
            code: region_evidence(module_status, module_dir, source.process, code, source.buffer)
            for code in df[code_col].dropna().unique()
        }
        region_status = df[code_col].map(lambda c: per_region[c].status if c in per_region else INCOMPLETE)
        region_reason = df[code_col].map(
            lambda c: per_region[c].reason if c in per_region else "not covered by the recorded run"
        )
        licensed = df[code_col].map(
            lambda c: per_region[c].may_read_absent_as_zero if c in per_region else False
        )

        has_value = df[source.value_col].notna()
        df[status_col], df[evidence_col] = _resolve_status(
            source, region_status, region_reason, licensed, has_value,
            module_status, null_distance_fails=null_distance_fails,
            route_status=df["route_status"] if "route_status" in df.columns else None,
        )
    return df


def _status_key_column(module_status, df: pd.DataFrame) -> str | None:
    """The column of `df` holding the codes this module's manifest is keyed by.

    `None` when the question cannot be answered: either the module recorded a
    geography this output has no column for, or it recorded none at all. Both
    are reported as `incomplete` rather than guessed at — picking "some string
    column" would silently key the lookup by `map_use` or a building ID and
    dress the resulting verdicts up as evidence.
    """
    recorded = module_status.geo_level
    if recorded and recorded in df.columns:
        return recorded
    return None


def _resolve_status(
    source: CriterionSource, region_status, region_reason, licensed, has_value,
    module_status, *, null_distance_fails: bool, route_status: "pd.Series | None" = None,
) -> tuple[pd.Series, pd.Series]:
    """Refine a region's verdict with whether this building actually has a value.

    `route_status` is T300's own account of why a building has no walking
    distance (`t300.ROUTE_STATUSES`). Only one of its values licenses reading a
    null distance as "no park within reach": the others say the walk could not
    be measured, which is a different finding and must not become a `False`.
    """
    status = region_status.copy()
    reason = region_reason.copy()

    measured = region_status == MEASURED
    status = status.mask(measured & has_value, MEASURED)
    reason = reason.mask(measured & has_value, None)

    # Measured region, no value for this building: why there is none decides.
    absent = measured & ~has_value
    if source.name == "t300" and null_distance_fails:
        # The search buffer reached at least 300 m, so "no distance" *can* mean
        # no park was reachable rather than nothing was looked for. Whether it
        # does is what `route_status` answers: of the four ways a walk ends with
        # no number, only one is a finding about the city. The other three are
        # findings about the data — a footprint nowhere near a mapped way, a
        # park with no entrance on the network, a network that does not join the
        # two — and turning those into "this building has no park within 300 m"
        # would publish a failure the run never established. Before T300
        # recorded the reason there was no way to tell them apart, so all four
        # were read as unreachable.
        unreachable = absent
        if route_status is not None:
            searched = route_status.reindex(absent.index) == NO_ACCESS_IN_RANGE
            unmeasurable = absent & ~searched
            unreachable = absent & searched
            status = status.mask(unmeasurable, INCOMPLETE)
            reason = reason.mask(
                unmeasurable,
                "T300 could not establish a walk: " + route_status.reindex(absent.index).astype(str),
            )
        status = status.mask(unreachable, UNREACHABLE)
        reason = reason.mask(unreachable, "no park within a search buffer of at least 300 m")
    elif source.process == "T3":
        why = (
            f"{source.process} ran with query_method={module_status.query_method!r}, "
            "which writes every building, so an absent one is an identifier mismatch"
            if module_status.query_method and module_status.query_method != SPARSE_QUERY_METHOD
            else f"{source.process} did not record which join it used, so an absent building is not a measured zero"
        )
        status = status.mask(absent & ~licensed, INCOMPLETE)
        reason = reason.mask(absent & ~licensed, why)
        # A licensed sparse run omits exactly the buildings it measured as zero.
        status = status.mask(absent & licensed, MEASURED)
        reason = reason.mask(absent & licensed, None)
    else:
        status = status.mask(absent, INCOMPLETE)
        reason = reason.mask(absent, f"{source.process} finished but recorded no value for this building")

    return status, reason


def t3_method_record(
    cfg: VerdanceConfig,
    *,
    process: str,
    metric: str,
    buffer: float | None,
    dggs: str | None = None,
    dggs_resolution: int | None = None,
) -> dict:
    """`t3_method` filled in from the module's own run manifest."""
    module_dir = module_output_dirs(Path(cfg.output.base_dir), dggs, dggs_resolution)[process]
    status = read_module_status(module_dir, f"{buffer}m" if buffer is not None else None)
    return t3_method(cfg, metric=metric, buffer=buffer, params=status.params)


def canopy_record(
    cfg: VerdanceConfig,
    *,
    process: str,
    buffer: float | None,
    sub_geo_level: str | None,
    dggs: str | None = None,
    dggs_resolution: int | None = None,
) -> dict:
    """`canopy_provenance` filled in from the canopy module's own run manifest.

    The height band and sampling scale come from the manifest rather than from
    the config in hand, because the config can have moved since: a figure
    describes the run that produced it.
    """
    module_dir = module_output_dirs(Path(cfg.output.base_dir), dggs, dggs_resolution)[process]
    status = read_module_status(module_dir, f"{buffer}m" if buffer is not None else None)
    return canopy_provenance(
        cfg, process=process, params=status.params, sub_geo_level=sub_geo_level, buffer=buffer
    )


def spectral_record(
    cfg: VerdanceConfig,
    *,
    dggs: str | None = None,
    dggs_resolution: int | None = None,
) -> dict | None:
    """`verdance_spectral` filled in from the Spectral module's own run manifest.

    What a spectral index means depends entirely on how it was measured: which
    sensor, which weeks of which years, whether a cloudy pixel was thrown out
    or averaged in, and how many clear looks each number rests on. None of that
    is recoverable from the number itself, and the config in hand can have
    moved since — so it is read back from the run that produced the figure, and
    is None where that run predates the record.
    """
    status = read_module_status(module_output_dirs(Path(cfg.output.base_dir), dggs, dggs_resolution)["Spectral"])
    params = status.params
    if not params:
        return None
    record = spectral_facts(params)
    if status.observed_dates:
        record["observed_dates"] = status.observed_dates
    return record


def spectral_facts(params: dict) -> dict:
    """What a Spectral run's own parameters say about its images, under the names results publish."""
    return {
        "source": params.get("source", "earth_engine"),  # runs from before there was a choice
        "sensor": sensor_name(params),
        "indexes": params.get("spectral_indexes"),
        "windows": params.get("windows"),
        "composite": params.get("composite"),
        "cloud_mask": params.get("cloud_mask"),
        "cloud_score_band": params.get("cloud_score_band"),
        "cloud_score_threshold": params.get("cloud_score_threshold"),
        "mask_shadows": params.get("mask_shadows"),
        "scene_cloud_coverage": params.get("cloud_coverage"),
        "min_observations": params.get("min_observations"),
        "observations_col": OBSERVATIONS_COLUMN,
    }


def _canopy_area_select(sedona: SparkSession, table: str, alias: str) -> str:
    """SQL selecting the areas a canopy row was measured over, or "" if it has none.

    The bounds themselves are not selected: they are re-derived from these
    areas by `with_coverage_bounds` once the join is in pandas, so the
    arithmetic lives in exactly one place and an output that recorded the areas
    but not the bounds is still bounded. An output written before the areas
    existed has neither, and the rule reads its observed cover as it always did
    — refusing to evaluate a legacy study would assert an uncertainty nobody
    measured.
    """
    cols = {c.lower() for c in sedona.table(table).columns}
    wanted = [c for c in ("canopy_area_m2", "canopy_unknown_m2", "observed_area_m2", "eligible_area_m2") if c in cols]
    return "".join(f", {alias}.{c}" for c in wanted)


def mark_partial_canopy(
    df: pd.DataFrame,
    bounds: tuple[str, str] = ("canopy_cover_min", "canopy_cover_max"),
    status_col: str = "t30_status",
    evidence_col: str = "t30_evidence",
) -> pd.DataFrame:
    """Say why a canopy criterion is unknown where what was seen cannot settle it.

    Two things leave it open: ground nobody observed, and crowns whose height
    was never recorded, so nothing says they clear the height band.

    `evaluate_rule` leaves `meets_30` null when the bounds straddle 30 %, which
    on its own is indistinguishable from a module that never ran. The value is
    present and the region finished, so the status would otherwise read
    `measured` beside a null flag — a measurement that settles nothing,
    published as though it settled something. The status becomes `incomplete`
    and the evidence names the two ends and the share of the area behind them.
    """
    if not set(bounds) <= set(df.columns) or status_col not in df.columns:
        return df
    df = df.copy()
    lo = pd.to_numeric(df[bounds[0]], errors="coerce")
    hi = pd.to_numeric(df[bounds[1]], errors="coerce")
    straddles = lo.notna() & hi.notna() & (lo < RULE_MIN_CANOPY) & (hi >= RULE_MIN_CANOPY)
    # Never overwrite a failed region's status with `incomplete` (e.g. a stale
    # CSV from an earlier run had straddling bounds while the latest run failed).
    straddles &= df[status_col] != FAILED
    if not straddles.any():
        return df

    observed = pd.to_numeric(df.get("observed_area_m2"), errors="coerce")
    eligible = pd.to_numeric(df.get("eligible_area_m2"), errors="coerce")
    share = (100 * observed / eligible.where(eligible > 0)).round(1) if observed is not None else None
    reason = (
        "canopy observed over "
        + (share.fillna(0).astype(str) if share is not None else pd.Series("part of", index=df.index))
        + "% of the area; "
    )
    if "canopy_unknown_m2" in df.columns:
        unknown = pd.to_numeric(df["canopy_unknown_m2"], errors="coerce").fillna(0)
        heightless = "crowns with no recorded height cover a further " + unknown.round(1).astype(str) + " m²; "
        reason = reason + heightless.where(unknown > 0, "")
    reason = (
        reason + "the whole-area share is between "
        + lo.round(1).astype(str) + "% and " + hi.round(1).astype(str) + "%"
    )
    df[status_col] = df[status_col].mask(straddles, INCOMPLETE)
    df[evidence_col] = df[evidence_col].mask(straddles, reason)
    logger.warning(
        f"{int(straddles.sum())} buildings have a canopy measurement that cannot settle the 30: "
        "too little of the area was observed, or crowns have no recorded height. meets_30 is left unknown for them"
    )
    return df


#: The rule flag each criterion's status column stands behind.
CRITERION_FLAGS = {"t3": "meets_3", "t30": "meets_30", "t300": "meets_300"}


def mask_flags_by_status(df: pd.DataFrame, sources: "list[CriterionSource]") -> pd.DataFrame:
    """Null any rule flag the recorded run does not stand behind.

    `evaluate_rule` leaves a criterion null when its value is null, with one
    deliberate exception: under `null_distance_fails` a null park distance
    becomes `meets_300 = False`, because T300 searched at least 300 m and found
    nothing. That reasoning holds only where T300 actually searched. Once the
    row set came from the buildings overlay rather than from T300's own output,
    buildings in a region T300 failed on — or never attempted — arrived with a
    null distance too, and were published as `meets_300 = False`: a district
    T300 crashed on reported 0 % compliance instead of "not measured".

    So a *null* distance keeps `meets_300 = False` only where `t300_status` is
    `unreachable` — the documented absence. A null distance on a failed or
    unattempted region becomes null again.

    A value that is *present* is trusted, with one exception: a region whose
    recorded status is `failed`. Modules write their per-region CSV only on
    success, and the manifest moves a region out of `succeeded` when a retry
    fails it, so a region that succeeded once and failed on a later run keeps
    the earlier run's CSV on disk — which the merge consolidates. The building
    then carries a real number measured under a configuration the run has since
    superseded, beside a status saying the latest attempt failed. Publishing a
    pass or fail from it asserts more than the run knows, so every criterion's
    flag is nulled where its own status reads `failed`.

    `incomplete` is deliberately not masked. A run from before manifests existed
    records nothing, so every region reads `incomplete`, and masking on that
    would strip the flags off a whole legacy study whose measurements are
    perfectly good.

    The combined flags are recomputed afterwards, since they are only meaningful
    where all three criteria are known. Which combined flags exist is read off
    the frame rather than passed in: a caller that omitted the per-metric map
    left `meets_3_30_300_proximity` stale while its components had changed.
    """
    df = df.copy()
    for source in sources:
        flag = CRITERION_FLAGS.get(source.name)
        status_col = f"{source.name}_status"
        if flag is None or flag not in df.columns or status_col not in df.columns:
            continue
        mask = df[status_col] == FAILED
        if source.value_col and source.value_col in df.columns:
            mask |= pd.to_numeric(df[source.value_col], errors="coerce").isna() & (df[status_col] != UNREACHABLE)
        df[flag] = df[flag].mask(mask)
        # Only the metric this status is actually about. `startswith("meets_3_")`
        # matched `meets_3_visibility` as readily as `meets_3_proximity`, so a
        # district T3 failed on had its *Visibility* flag wiped too — a
        # measurement from a module that succeeded, destroyed by another
        # module's failure, which is the exact inversion of this function's
        # purpose. The other metric's module has no status column of its own, so
        # its flag is left to `evaluate_rule`'s null handling.
        if source.name == "t3":
            metric = "visibility" if source.process == "Visibility" else "proximity"
            metric_flag = f"meets_3_{metric}"
            if metric_flag in df.columns:
                df[metric_flag] = df[metric_flag].mask(df[status_col] == FAILED)

    def _all_known(cols: list[str]) -> pd.Series:
        parts = df[cols]
        return parts.all(axis=1).astype("boolean").mask(parts.isna().any(axis=1))

    if {"meets_3", "meets_30", "meets_300"} <= set(df.columns):
        df["meets_3_30_300"] = _all_known(["meets_3", "meets_30", "meets_300"])
    for combined in [c for c in df.columns if c.startswith("meets_3_30_300_")]:
        metric = combined[len("meets_3_30_300_"):]
        parts = [f"meets_3_{metric}", "meets_30", "meets_300"]
        if set(parts) <= set(df.columns):
            df[combined] = _all_known(parts)
    return df


#: A locally adopted vegetation target's flag. Summarised like a rule flag and
#: kept out of the rule itself — see `attach_local_target`.
LOCAL_TARGET_FLAG = "meets_local_target"


def rule_flag_columns(df: pd.DataFrame) -> list[str]:
    """The rule flags present in `df`: the three criteria, the combined rule, and each per-metric variant.

    A locally adopted target is summarised alongside them, so a study that has
    one gets its pass rate and its denominators published the same way — but it
    is listed last and never enters `meets_3_30_300`.
    """
    flags = ["meets_3", "meets_30", "meets_300", "meets_3_30_300"]
    # per-metric flags: meets_3_<metric> and meets_3_30_300_<metric>
    flags += [c for c in df.columns if c.startswith("meets_3_") and c != "meets_3_30_300"]
    flags.append(LOCAL_TARGET_FLAG)
    return [f for f in dict.fromkeys(flags) if f in df.columns]


def attach_local_target(df: pd.DataFrame, cfg: VerdanceConfig) -> pd.DataFrame:
    """Add `meets_local_target` where the config declares one, beside the rule's flags.

    Deliberately not part of `evaluate_rule`: the target is not a fourth
    criterion of the rule, and a building meeting it has not met the rule's
    "30". Keeping the two apart is the whole point — a dry city's vegetation
    target and a temperate city's canopy share are both worth publishing and
    are not the same measurement.
    """
    target = cfg.local_target
    if not (target.name and target.column and target.threshold is not None):
        return df
    if target.column not in df.columns:
        logger.warning(
            f"local_target '{target.name}' tests {target.column!r}, which this run does not publish — "
            f"{LOCAL_TARGET_FLAG} is left out"
        )
        return df
    values = pd.to_numeric(df[target.column], errors="coerce")
    met = values >= target.threshold if target.comparison == "ge" else values <= target.threshold
    flag = met.astype("boolean").mask(values.isna())
    # When the local target tests canopy cover, respect coverage-bound
    # uncertainty and failed-module status the same way `meets_30` does so a
    # partially surveyed or failed unit is never reported as decided.
    if target.column == "canopy_cover" or target.column.startswith("building_canopy_cover_"):
        lo_col, hi_col = BOUND_COLUMNS
        if lo_col in df.columns and hi_col in df.columns:
            lo = pd.to_numeric(df[lo_col], errors="coerce")
            hi = pd.to_numeric(df[hi_col], errors="coerce")
            has_bounds = lo.notna() & hi.notna()
            if target.comparison == "ge":
                straddles = has_bounds & (lo < target.threshold) & (hi >= target.threshold)
                bounded = (lo >= target.threshold).astype("boolean").mask(straddles)
            else:
                straddles = has_bounds & (lo <= target.threshold) & (hi > target.threshold)
                bounded = (hi <= target.threshold).astype("boolean").mask(straddles)
            flag = flag.where(~has_bounds, bounded)
        if "t30_status" in df.columns:
            flag = flag.mask(df["t30_status"] == FAILED)
    df = df.copy()
    df[LOCAL_TARGET_FLAG] = flag
    logger.info(
        f"local_target '{target.name}': {int((df[LOCAL_TARGET_FLAG] == True).sum())} of "  # noqa: E712
        f"{int(df[LOCAL_TARGET_FLAG].notna().sum())} buildings with a result meet it "
        "(reported beside the rule, not inside it)"
    )
    return df


def local_target_record(cfg: VerdanceConfig) -> dict | None:
    """`verdance_local_target`: what the target is, who adopted it, and that it is not the rule's 30."""
    target = cfg.local_target
    if not (target.name and target.column and target.threshold is not None):
        return None
    return {
        "name": target.name,
        "column": target.column,
        "threshold": target.threshold,
        "comparison": target.comparison,
        "units": target.units or None,
        "adopted_by": target.adopted_by,
        "note": target.note or None,
        "flag": LOCAL_TARGET_FLAG,
        "part_of_rule": False,
    }


def summarise_rule(
    evaluated_df: pd.DataFrame,
    geo_level: str,
    weight_col: str | None = None,
    weight_unit: str = "dwellings",
) -> pd.DataFrame:
    """Per geo_level unit, each criterion's pass rate and the counts behind it.

    `pct_<flag>` is the share of buildings meeting the criterion **among those
    where it is known** — a mean over the flag skips nulls. That denominator is
    the right one (a district half of which failed to process should not report
    a pass rate diluted by buildings nobody measured) but it is not the one a
    reader assumes from a percentage, and until now nothing published said which
    it was. Two runs over the same city could report the same 40% with 1,000 and
    with 12 buildings behind it.

    So every percentage now ships with its own denominator:

    - `eligible_buildings` — buildings of the unit in the overlay. One per unit;
      the same for every criterion, since eligibility is a property of the city.
    - `evaluated_<flag>` — where the criterion is known. The denominator of
      `pct_<flag>`.
    - `pass_<flag>` / `fail_<flag>` — the two measured outcomes.
    - `unknown_<flag>` — eligible minus evaluated: a module that failed on the
      region, or a value no run stands behind.

    `evaluated` and `unknown` are both derivable from the other three, and are
    published anyway: the point of the exercise is that a reader does not have
    to do arithmetic to find out what a percentage is over.

    Given `weight_col` — a per-building dwelling or resident count — every one of
    those columns gets a twin counted in `weight_unit` rather than in buildings:
    `pct_<unit>_<flag>`, `evaluated_<unit>_<flag>`, and so on, over
    `eligible_<unit>`. A building is one building whatever its size, so the
    unweighted figures answer a question about the building stock; the rule is
    about people, and a tower of 100 flats beside a bungalow makes the two
    answers diverge by almost everything. Neither replaces the other, so both are
    published side by side.

    A building whose weight is unknown is absent from the weighted figures
    entirely — not counted as zero, which would quietly dilute every percentage
    by the share of the stock nobody counted. `unweighted_buildings` says how
    many were left out, so the weighted reading carries its own coverage.
    """
    flags = rule_flag_columns(evaluated_df)
    grouped = evaluated_df.groupby(geo_level, dropna=False)
    weights = None
    if weight_col and weight_col in evaluated_df.columns:
        weights = pd.to_numeric(evaluated_df[weight_col], errors="coerce")
        weights = weights.where(np.isfinite(weights) & (weights >= 0))
    weighted_cols: list[str] = []

    out = grouped.size().to_frame("eligible_buildings")
    if weights is not None:
        known = weights.where(weights.notna(), 0.0)
        totals = pd.DataFrame({
            geo_level: evaluated_df[geo_level],
            f"eligible_{weight_unit}": known,
            "unweighted_buildings": weights.isna().astype("int64"),
        }).groupby(geo_level, dropna=False).sum()
        out[f"eligible_{weight_unit}"] = totals[f"eligible_{weight_unit}"]
        out["unweighted_buildings"] = totals["unweighted_buildings"]
        weighted_cols.append(f"eligible_{weight_unit}")
    for f in flags:
        col = evaluated_df[f]
        # Compared to the booleans rather than summed: the column is a nullable
        # object after masking, so `.sum()` would count a null as falsy and fold
        # the unknowns into `fail_`, which is the distinction this exists for.
        counts = pd.DataFrame({
            geo_level: evaluated_df[geo_level],
            f"pass_{f}": (col == True),  # noqa: E712
            f"fail_{f}": (col == False),  # noqa: E712
            f"evaluated_{f}": col.notna(),
        }).groupby(geo_level, dropna=False).sum()
        out[f"pct_{f}"] = (
            100 * counts[f"pass_{f}"] / counts[f"evaluated_{f}"].replace(0, pd.NA)
        ).astype("Float64").round(2)
        out[f"evaluated_{f}"] = counts[f"evaluated_{f}"]
        out[f"pass_{f}"] = counts[f"pass_{f}"]
        out[f"fail_{f}"] = counts[f"fail_{f}"]
        out[f"unknown_{f}"] = out["eligible_buildings"] - counts[f"evaluated_{f}"]

        if weights is None:
            continue
        # `known` zeroes the unweighted buildings, so they add nothing to any
        # weighted total; the flag masks then split the weight that is known
        # exactly as the counts above split the buildings.
        w_counts = pd.DataFrame({
            geo_level: evaluated_df[geo_level],
            f"pass_{weight_unit}_{f}": known.where(col == True, 0.0),  # noqa: E712
            f"fail_{weight_unit}_{f}": known.where(col == False, 0.0),  # noqa: E712
            f"evaluated_{weight_unit}_{f}": known.where(col.notna(), 0.0),
        }).groupby(geo_level, dropna=False).sum()
        out[f"pct_{weight_unit}_{f}"] = (
            100 * w_counts[f"pass_{weight_unit}_{f}"]
            / w_counts[f"evaluated_{weight_unit}_{f}"].replace(0, pd.NA)
        ).astype("Float64").round(2)
        for stat in ("evaluated", "pass", "fail"):
            out[f"{stat}_{weight_unit}_{f}"] = w_counts[f"{stat}_{weight_unit}_{f}"]
        out[f"unknown_{weight_unit}_{f}"] = (
            out[f"eligible_{weight_unit}"] - w_counts[f"evaluated_{weight_unit}_{f}"]
        )
        weighted_cols += [f"{stat}_{weight_unit}_{f}" for stat in ("evaluated", "pass", "fail", "unknown")]

    # A weight can be fractional — residents apportioned from a census block are
    # not whole people per building — so the weighted totals stay floats while
    # the building counts remain exact integers.
    count_cols = [
        c for c in out.columns if not c.startswith("pct_") and c not in set(weighted_cols)
    ]
    out[count_cols] = out[count_cols].astype("int64")
    for c in weighted_cols:
        out[c] = out[c].astype(float).round(2)
    for c in (c for c in out.columns if c.startswith("pct_")):
        out[c] = out[c].astype(float)
    return out.reset_index()


def weight_record(cfg: VerdanceConfig, df: pd.DataFrame) -> dict | None:
    """What the weighted percentages are percentages of, or None when nothing is weighted.

    A dwelling-weighted pass rate is only as meaningful as the counts behind it,
    and three things decide that: what one unit counts, when it was counted, and
    how much of the building stock it reached. None of the three can be read off
    the figure, and the third is the one that misleads — a city whose counts
    cover a third of its footprints can publish a confident-looking percentage
    over that third. So the coverage is recorded beside the provenance, in the
    same parquet, rather than left to a methods note nobody exports.

    `df` is either the per-building frame or the per-unit summary — both carry
    the same totals, by the column or by the sum of the units — so the building
    and unit parquets can state identical provenance without one of them having
    to re-read the other.
    """
    w = cfg.weights
    if not w.column:
        return None
    if WEIGHT_COLUMN in df.columns:  # the per-building frame
        weights = pd.to_numeric(df[WEIGHT_COLUMN], errors="coerce")
        total, counted, represented = len(df), int(weights.notna().sum()), float(weights.sum())
    elif f"eligible_{w.unit}" in df.columns:  # the per-unit summary, which carries the same totals
        total = int(df["eligible_buildings"].sum())
        counted = total - int(df["unweighted_buildings"].sum())
        represented = float(df[f"eligible_{w.unit}"].sum())
    else:
        total, counted, represented = len(df), 0, 0.0
    return {
        "unit": w.unit,
        "column": w.column,
        "read_from": w.path or "the buildings layer",
        "source": w.source,
        "reference_year": w.year,
        "represented": round(represented, 2) if counted else 0.0,
        "buildings_counted": counted,
        "buildings_total": total,
        "coverage_pct": round(100 * counted / total, 2) if total else None,
        "note": (
            "a building with no count is absent from every weighted figure, not counted as zero; "
            f"`represented` is the {w.unit} the weighted percentages are over"
        ),
    }


def rule_denominators(summary_cols: "list[str] | pd.Index") -> dict[str, str]:
    """Which count column is the denominator of each `pct_` column.

    Recorded in the unit parquet's metadata so an export or a map can label a
    percentage without re-deriving the convention from column names.
    """
    return {
        c: f"evaluated_{c[len('pct_'):]}"
        for c in summary_cols
        if c.startswith("pct_") and f"evaluated_{c[len('pct_'):]}" in set(summary_cols)
    }


def compute_compliance(
    sedona: SparkSession,
    cfg: VerdanceConfig,
    geo_level: str,
    sub_geo_level: str,
    t3_buffer_lst: list[int],
    t30_buildings_buffers: list[int],
    rule_t3_buffer: int = 50,
    rule_t30_buffer: int | None = None,
    rule_distance: str = "euclidean",
    out_name: str = "T3_30_300_buildings",
    rule_t3_metric: str = "proximity",
    visibility_buffers: list[int] | None = None,
    dggs: str | None = None,
    dggs_resolution: int | None = None,
) -> DataFrame:
    """Evaluate the 3-30-300 rule per building and aggregate the pass rates to geo_level.

    3: trees within rule_t3_buffer metres — counted by T3 (rule_t3_metric
    "proximity") or seen from some floor by Visibility ("visibility"); both
    flags are kept as meets_3_proximity / meets_3_visibility when their
    outputs exist. 30: canopy cover of the
    building's sub_geo_level unit (the neighbourhood reading of the rule), or
    T30_buildings canopy within rule_t30_buffer metres when given. 300: park
    distance, straight-line (`euclidean`, the WHO guideline) or road
    `network`. Writes database/<out_name>.parquet and registers the
    `compliance_agg` view with pct_meets_* columns.
    """
    if rule_distance not in ("euclidean", "network"):
        raise ValueError(f"rule_distance must be 'euclidean' or 'network', got {rule_distance!r}")
    distance_col = "distance_euclidean" if rule_distance == "euclidean" else "distance_manhattan"

    if rule_t3_metric not in ("proximity", "visibility"):
        raise ValueError(f"rule_t3_metric must be 'proximity' or 'visibility', got {rule_t3_metric!r}")
    tree_sel, prox_col, vis_col, vis_join = "", None, None, ""
    if rule_t3_buffer in t3_buffer_lst:
        prox_col = f"tree_count_{rule_t3_buffer}m"
        tree_sel = f", t.{prox_col}"
    elif rule_t3_metric == "proximity":
        logger.warning(f"No T3 output for --rule_t3_buffer {rule_t3_buffer}m in {t3_buffer_lst} — meets_3 left null")
    if rule_t3_buffer in (visibility_buffers or []):
        vis_col = f"visible_trees_{rule_t3_buffer}m"
        vis_cols = set(sedona.table(f"visibility_{rule_t3_buffer}m").columns)
        tree_sel += f", v.visible_trees AS {vis_col}"
        if "visible_trees_ground" in vis_cols:
            tree_sel += f", v.visible_trees_ground AS visible_trees_ground_{rule_t3_buffer}m"
        vis_join = f"LEFT JOIN visibility_{rule_t3_buffer}m v ON t.building_id = v.building_id"
    elif rule_t3_metric == "visibility":
        raise FileNotFoundError(
            f"--rule_t3_metric visibility needs Visibility output at --rule_t3_buffer {rule_t3_buffer}m "
            f"(found: {visibility_buffers or []})"
        )
    tree_col = vis_col if rule_t3_metric == "visibility" else prox_col
    by_metric = {m: c for m, c in (("proximity", prox_col), ("visibility", vis_col)) if c is not None}

    if rule_t30_buffer is None:
        canopy_col = "canopy_cover"
        canopy_sel = ", c.canopy_cover" + _canopy_area_select(sedona, "t30", "c")
        # The building's own unit, matched on the full parent-child key where
        # T30 recorded its parent. On the child code alone a building in D1's
        # Ward 01 also matches D2's Ward 01 row, which both duplicates the
        # building and can hand it the wrong district's canopy; the
        # `SELECT DISTINCT` below collapsed the duplicate rows but could not
        # choose between two different canopy values.
        canopy_keys = [sub_geo_level]
        if geo_level != sub_geo_level and geo_level.lower() in {
            c.lower() for c in sedona.table("t30").columns
        }:
            canopy_keys.append(geo_level)
        canopy_on = " AND ".join(f"o.{k} = c.{k}" for k in canopy_keys)
        canopy_join = f"LEFT JOIN t30 c ON {canopy_on}"
    else:
        if rule_t30_buffer not in t30_buildings_buffers:
            raise FileNotFoundError(
                f"--rule_t30_buffer {rule_t30_buffer} needs T30_buildings output at that buffer "
                f"(found: {t30_buildings_buffers})"
            )
        canopy_col = f"building_canopy_cover_{rule_t30_buffer}m"
        canopy_sel = f", c.canopy_cover AS {canopy_col}" + _canopy_area_select(
            sedona, f"t30_buildings_{rule_t30_buffer}m", "c"
        )
        canopy_join = f"LEFT JOIN t30_buildings_{rule_t30_buffer}m c ON t.building_id = c.building_id"

    # Every code column the overlay carries, not just the two Merge aggregates
    # at. A module can run at a coarser level than Merge (T3 per region, Merge
    # per LSOA), and `attach_criterion_status` looks its codes up by the level
    # the module recorded — dropping the coarser columns here made every
    # building in such a run read as `incomplete`.
    # The dwelling or resident count rides along with the footprint, so the
    # weighted percentages are over the same buildings the rule was evaluated on
    # — not over whatever a separate join would have matched.
    weight_sel, weight_join = "", ""
    if cfg.weights.column:
        if WEIGHT_COLUMN in sedona.table("buildings").columns:
            weight_sel = f", b.{WEIGHT_COLUMN}"
            weight_join = "LEFT JOIN buildings b ON t.building_id = b.building_id"
        else:
            logger.warning(
                f"weights.column {cfg.weights.column!r} is configured but database/buildings.parquet has no "
                f"{WEIGHT_COLUMN} column — it predates the weights block. Rerun with --rebuild_cache to "
                "publish the weighted figures; this run reports buildings only."
            )

    overlay_levels = [c for c in sedona.table("boundaries_buildings_overlay").columns if c != "building_id"]
    levels = list(dict.fromkeys([geo_level, sub_geo_level, *overlay_levels]))
    level_sel = ", ".join(f"o.{c}" for c in levels)
    t3_300_cols = set(sedona.table("t3_300").columns)
    route_sel = "".join(f", t.{c}" for c in ROUTE_COLUMNS if c in t3_300_cols)

    # If a local_target tests a Spectral index (e.g. NDVI, NDWI), join unit-level
    # Spectral values onto each building using all matching overlay geo columns.
    spectral_sel, spectral_join = "", ""
    lt_col = cfg.local_target.column
    selected_cols = {
        "building_id", *levels, distance_col, canopy_col,
        *(c for c in (prox_col, vis_col) if c),
        *(c for c in ROUTE_COLUMNS if c in t3_300_cols),
    }
    if lt_col and lt_col not in selected_cols and sedona.catalog.tableExists("spectral"):
        spec_cols = set(sedona.table("spectral").columns)
        if lt_col in spec_cols:
            spec_keys = [k for k in dict.fromkeys([sub_geo_level, geo_level, *overlay_levels]) if k in spec_cols]
            if spec_keys:
                spec_on = " AND ".join(f"o.{k} = sp.{k}" for k in spec_keys)
                spectral_sel = f", sp.{lt_col}"
                spectral_join = f"LEFT JOIN spectral sp ON {spec_on}"

    # The DISTINCT no longer guards against repeated building_ids
    # (`_reject_duplicate_buildings` rejects those outright); it still guards the
    # `t30` join, whose per-area rows can repeat a sub_geo_level when CSVs from
    # two runs sit in one directory.
    buildings_df = sedona.sql(f"""
        SELECT DISTINCT t.building_id, {level_sel}{tree_sel}, t.{distance_col}{route_sel}{canopy_sel}{spectral_sel}{weight_sel}
        FROM t3_300 t
        JOIN boundaries_buildings_overlay o ON t.building_id = o.building_id
        {canopy_join}
        {spectral_join}
        {vis_join}
        {weight_join}
    """).toPandas()

    # What share of each unit or buffer the canopy figure was measured over
    # decides what it can say about the 30 %, so the bounds are derived here
    # rather than trusted from whatever the module happened to write.
    if {"observed_area_m2", "eligible_area_m2", "canopy_area_m2"} <= set(buildings_df.columns):
        buildings_df = with_coverage_bounds(buildings_df)

    null_distance_fails = cfg.osm.fetch_buffer >= RULE_MAX_DISTANCE
    evaluated = evaluate_rule(
        buildings_df, tree_col, canopy_col, distance_col, by_metric,
        null_distance_fails=null_distance_fails,
        canopy_bounds=BOUND_COLUMNS,
    )

    # Which module stands behind each criterion, so the status columns describe
    # the run that actually produced the value the rule was evaluated on.
    sources = [
        CriterionSource(
            "t3",
            "Visibility" if rule_t3_metric == "visibility" else "T3",
            rule_t3_buffer,
            tree_col,
        ),
        CriterionSource(
            "t30",
            "T30" if rule_t30_buffer is None else "T30_buildings",
            rule_t30_buffer,
            canopy_col,
        ),
        CriterionSource("t300", "T300", None, distance_col),
    ]
    evaluated = attach_criterion_status(
        evaluated, Path(cfg.output.base_dir), sources,
        dggs=dggs, dggs_resolution=dggs_resolution,
        null_distance_fails=null_distance_fails,
    )
    evaluated = mark_partial_canopy(evaluated)
    evaluated = mask_flags_by_status(evaluated, sources)
    evaluated = attach_local_target(evaluated, cfg)

    db_dir = Path(cfg.output.base_dir) / "database"
    write_parquet_with_metadata(evaluated, db_dir / f"{out_name}.parquet", {
        "verdance_rule": {
            "t3_metric": rule_t3_metric, "t3_col": tree_col, "t30_col": canopy_col,
            "distance_col": distance_col, "status_cols": [f"{s.name}_status" for s in sources],
        },
        "verdance_distances": distance_labels(list(evaluated.columns)),
        "verdance_park_eligibility": park_eligibility(cfg),
        "verdance_canopy": canopy_record(
            cfg,
            process="T30" if rule_t30_buffer is None else "T30_buildings",
            buffer=rule_t30_buffer, sub_geo_level=sub_geo_level,
            dggs=dggs, dggs_resolution=dggs_resolution,
        ),
        "verdance_t3": t3_method_record(
            cfg,
            process="Visibility" if rule_t3_metric == "visibility" else "T3",
            metric=rule_t3_metric, buffer=rule_t3_buffer,
            dggs=dggs, dggs_resolution=dggs_resolution,
        ),
        "verdance_weights": weight_record(cfg, evaluated),
        "verdance_local_target": local_target_record(cfg),
    })

    summary = summarise_rule(
        evaluated, geo_level,
        weight_col=WEIGHT_COLUMN if cfg.weights.column else None,
        weight_unit=cfg.weights.unit,
    )
    if summary.empty:
        from pyspark.sql.types import DoubleType, StringType, StructField, StructType
        # Counts are integers and percentages are not, so the empty frame's
        # schema has to follow the summary's own dtypes rather than making
        # everything a double — `pass_meets_3` arriving as 1.0 would defeat
        # viz/store.py's integer histogram binning for every empty run.
        from pyspark.sql.types import LongType

        schema = StructType(
            [StructField(geo_level, StringType(), True)]
            + [
                StructField(c, DoubleType() if c.startswith("pct_") else LongType(), True)
                for c in summary.columns if c != geo_level
            ]
        )
        compliance_sdf = sedona.createDataFrame([], schema)
    else:
        compliance_sdf = sedona.createDataFrame(summary)
    compliance_sdf.createOrReplaceTempView("compliance_agg")
    logger.info(
        f"3-30-300 rule: 3 = {'trees in view within' if rule_t3_metric == 'visibility' else 'T3 trees within'} "
        f"{rule_t3_buffer}m, 30 = "
        f"{'canopy of the census area' if rule_t30_buffer is None else f'T30_buildings {rule_t30_buffer}m'}, "
        f"300 = {rule_distance} distance; {int(evaluated['meets_3_30_300'].sum())}/{len(evaluated)} buildings meet it"
    )
    return compliance_sdf


def module_provenance_report(
    base_dir: Path, cfg: VerdanceConfig, dggs: str | None = None, dggs_resolution: int | None = None
) -> dict:
    """Whether the module outputs about to be consolidated describe one city.

    Merge reads whatever CSVs it finds in the output directory. Each module's
    manifest records the `inputs_key` of the parquet cache it measured against,
    so two modules disagreeing about that key did not measure the same
    footprints, boundaries or CRS — consolidating them produces one table that
    describes two cities, with every percentage over it wrong and nothing in the
    output saying so.

    Reported rather than refused: Merge only consolidates, and refusing would
    strand finished work that a user may legitimately want to inspect. The
    report is written into `merge_outcome.json`, so a published result carries
    the fact.

    `unverifiable` names modules whose manifest predates provenance recording,
    or is missing. Those cannot be shown to match *or* to differ, which is a
    different thing from matching and is the state every output made before
    this check existed is in.
    """
    from .utils.provenance import inputs_key

    current = inputs_key(cfg)
    dirs = module_output_dirs(base_dir, dggs, dggs_resolution)
    modules: dict[str, dict] = {}
    unverifiable: list[str] = []
    for name, directory in sorted(dirs.items()):
        # Every variant: a buffered module keeps one manifest per buffer, and a
        # single buffer measured against a rebuilt cache taints the merge.
        dir_path = Path(directory)
        paths = sorted(dir_path.glob("_manifest*.json"))
        if not paths:
            if dir_path.is_dir() and any(dir_path.glob("*.csv")):
                unverifiable.append(name)
            continue
        for path in paths:
            variant = path.stem[len("_manifest"):].lstrip("_") or None
            status = read_module_status(directory, variant)
            label = f"{name} ({variant})" if variant else name
            if not status.recorded or status.inputs_key is None:
                unverifiable.append(label)
                continue
            modules[label] = {"inputs_key": status.inputs_key, "params": status.params}

    keys = {m["inputs_key"] for m in modules.values()}
    mismatched = sorted(label for label, m in modules.items() if m["inputs_key"] != current)
    report = {
        "inputs_key": current,
        "modules": modules,
        "unverifiable": sorted(unverifiable),
        "consistent": len(keys) <= 1 and not mismatched and not unverifiable,
    }

    if len(keys) > 1:
        grouped: dict[str, list[str]] = {}
        for label, m in sorted(modules.items()):
            grouped.setdefault(m["inputs_key"], []).append(label)
        logger.warning(
            "The module outputs being merged were measured against different parquet input caches, so "
            "they do not all describe the same city: "
            + "; ".join(f"{key} -> {mods}" for key, mods in sorted(grouped.items()))
            + ". Re-run the modules on the older key before trusting the merged table."
        )
    elif mismatched:
        logger.warning(
            f"{mismatched} were measured against input cache {sorted(keys)[0]}, but the current inputs "
            f"hash to {current} — the cache has been rebuilt since these ran. Re-run them before "
            "trusting the merged table."
        )
    if unverifiable:
        logger.warning(
            f"No input provenance recorded for {sorted(unverifiable)} — these outputs predate provenance "
            "recording, so they cannot be shown to describe the same city as the rest. Re-run them to "
            "record it."
        )
    return report


COMPLETE = "complete"
PARTIAL = "partial"


def run_outcome(result_df: pd.DataFrame) -> dict:
    """Whether the merged city was measured throughout, in a form a caller can test.

    A partial run is the normal case, not an error: a module fails on one
    district of forty and the other thirty-nine are worth publishing. The
    problem was that nothing said so. The percentages stayed plausible, the
    table stayed full, and a caller driving the pipeline from a script had
    nothing to branch on — which is how a half-measured city gets published as
    a finished one.

    `outcome` is "complete" only when no criterion has an unknown anywhere.
    `unknown` counts them per criterion, and `units_with_unknowns` says how much
    of the city is affected, because one unknown building and half the city are
    both "partial" and a caller usually wants to tell them apart.
    """
    def _count_total(series: pd.Series) -> int | float:
        total = float(series.fillna(0).sum())
        return int(total) if total.is_integer() else round(total, 3)

    all_criteria = sorted({
        c[len("unknown_"):] for c in result_df.columns if c.startswith("unknown_")
    })
    # Building-counted criteria are named `meets_*`; weighted twins carry the
    # unit prefix (`dwellings_meets_*`, `residents_meets_*`) and must not be
    # conflated with building counts in `unknown` or warning logs.
    criteria = [c for c in all_criteria if c.startswith("meets_")]
    weighted_criteria = [c for c in all_criteria if not c.startswith("meets_")]

    unknown = {c: _count_total(result_df[f"unknown_{c}"]) for c in criteria}
    units = {
        c: int((result_df[f"unknown_{c}"].fillna(0) > 0).sum()) for c in criteria
    }
    weighted_unknown = {c: _count_total(result_df[f"unknown_{c}"]) for c in weighted_criteria}
    weighted_units = {
        c: int((result_df[f"unknown_{c}"].fillna(0) > 0).sum()) for c in weighted_criteria
    }
    eligible = int(result_df["eligible_buildings"].fillna(0).sum()) if "eligible_buildings" in result_df else 0
    is_partial = any(v > 0 for v in unknown.values()) or any(v > 0 for v in weighted_unknown.values())
    out = {
        "outcome": PARTIAL if is_partial else COMPLETE,
        "eligible_buildings": eligible,
        "units": int(len(result_df)),
        "unknown": unknown,
        "units_with_unknowns": units,
    }
    if weighted_unknown:
        out["weighted_unknown"] = weighted_unknown
        out["weighted_units_with_unknowns"] = weighted_units
    return out


def write_run_outcome(path: Path, result_df: pd.DataFrame, provenance: dict | None = None) -> dict:
    """Write `run_outcome` beside the merged table and log a warning when the run was partial.

    `provenance` is `module_provenance_report`'s finding, recorded alongside the
    counts: a caller that must not publish a mixed run needs the two facts
    together, since a complete run over incomparable inputs is worse than a
    partial one over consistent ones.
    """
    import json

    outcome = run_outcome(result_df)
    if provenance is not None:
        outcome["provenance"] = provenance
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(outcome, indent=2, sort_keys=True))
    if outcome["outcome"] == PARTIAL:
        if outcome["unknown"]:
            worst = max(outcome["unknown"], key=lambda c: outcome["unknown"][c])
            logger.warning(
                f"Merge completed with unmeasured buildings — {path.name} records the detail. "
                f"Worst part of the rule {worst}: {outcome['unknown'][worst]} of {outcome['eligible_buildings']} "
                f"buildings unknown, across {outcome['units_with_unknowns'][worst]} of {outcome['units']} areas. "
                "Percentages in the merged table are over buildings with a result, not eligible ones."
            )
        elif outcome.get("weighted_unknown"):
            worst = max(outcome["weighted_unknown"], key=lambda c: outcome["weighted_unknown"][c])
            logger.warning(
                f"Merge completed with unmeasured dwellings or residents — {path.name} records the detail. "
                f"Worst part of the rule {worst}: {outcome['weighted_unknown'][worst]} unknown across "
                f"{outcome['weighted_units_with_unknowns'][worst]} of {outcome['units']} areas."
            )
    return outcome


def write_parquet_with_metadata(df: pd.DataFrame, path: Path, metadata: dict[str, object]) -> None:
    """Atomic parquet write carrying JSON-encoded verdance keys in the schema metadata.

    Each key of `metadata` becomes one parquet metadata entry, so a reader can
    recover what the table means without inferring it from column names.
    """
    import json
    import os
    import threading

    import pyarrow as pa
    import pyarrow.parquet as pq

    table = pa.Table.from_pandas(df, preserve_index=False)
    meta = {
        **(table.schema.metadata or {}),
        **{k.encode(): json.dumps(v).encode() for k, v in metadata.items()},
    }
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.part")
    try:
        pq.write_table(table.replace_schema_metadata(meta), tmp)
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


#: What each published distance is a distance *between*. `distance_manhattan` is
#: not a Manhattan distance and never was — it is a network route — and
#: `euclidean` does not say that its two ends are a footprint and a park polygon
#: while the network one ends at an *access point*. The names are kept, because
#: renaming a published column breaks every existing study's exports and map
#: stores for no measurement gain; the definition travels with the table
#: instead, the way `verdance_rule` and `verdance_denominators` already do.
DISTANCE_LABELS = {
    "distance_euclidean": (
        "Straight line from the building footprint to the nearest qualifying park polygon, in metres. "
        "Not a walk: nothing between the two is accounted for."
    ),
    "distance_manhattan": (
        "Walk over the road network from the building footprint to the nearest reachable park access "
        "point, in metres, weighted by road_edge_length and including the straight-line approach at "
        "each end (see building_snap_distance and park_access_snap_distance). Despite the column name "
        "this is not a Manhattan distance. `route_status` says whether a walk was established at all, "
        "and `park_access_evidence` what the access point was."
    ),
}


def distance_labels(columns: "list[str] | pd.Index") -> dict[str, str]:
    """`DISTANCE_LABELS` for the distance columns a table actually has.

    Matches the unit-level `park_distance_*` names as well as the per-building
    `distance_*` ones, since both carry the same two measurements.
    """
    out = {}
    for column in columns:
        for base, label in DISTANCE_LABELS.items():
            if column in (base, f"park_{base}"):
                out[column] = label
                break
    return out


def write_rule_parquet(evaluated: pd.DataFrame, path: Path, rule: dict) -> None:
    """Per-building rule table with the columns behind each criterion in the `verdance_rule` metadata."""
    write_parquet_with_metadata(evaluated, path, {"verdance_rule": rule})


def read_rule_metadata(path: Path) -> dict | None:
    """The `verdance_rule` metadata of a per-building rule table (None for tables written before it existed)."""
    import json

    import pyarrow.parquet as pq

    meta = pq.read_schema(path).metadata or {}
    raw = meta.get(b"verdance_rule") or meta.get(b"greenpy_rule")  # greenpy_rule: written before the rename
    return json.loads(raw) if raw else None


def merge_t30_and_spectral(sedona: SparkSession, geo_level: str, sub_geo_level: str, has_spectral: bool) -> DataFrame:
    """Attach geo_level-averaged spectral indices to aggregated canopy cover.

    Returns canopy cover (plus any canopy area and coverage-bound columns) alone
    when no Spectral output is available.
    """
    t30_cols = [c for c in sedona.table("t30_agg").columns if c != geo_level]
    t30_sel = ", ".join(f"t.{c}" for c in t30_cols)
    if not has_spectral:
        t30_spectral = sedona.sql(f"SELECT t.{geo_level}, {t30_sel} FROM t30_agg t")
        t30_spectral.createOrReplaceTempView("t30_spectral")
        return t30_spectral

    geo_cols = {geo_level, sub_geo_level}
    if sedona.catalog.tableExists("boundaries"):
        geo_cols |= set(sedona.table("boundaries").columns) - {"geometry"}
    index_cols = [c for c in sedona.table("spectral").columns if c not in geo_cols]
    if not index_cols:
        t30_spectral = sedona.sql(f"SELECT t.{geo_level}, {t30_sel} FROM t30_agg t")
        t30_spectral.createOrReplaceTempView("t30_spectral")
        return t30_spectral
    # The indices are averaged over the region's units, skipping the units left
    # unknown for want of a clear observation. The observation count is not
    # averaged with them: a region's indices are only as well observed as its
    # least observed unit, and a mean would let forty clear days in one unit
    # cover for none in the next.
    avg_cols = ", ".join(
        f"MIN(t.{c}) AS {c}" if c == OBSERVATIONS_COLUMN else f"ROUND(AVG(t.{c}), 2) AS {c}"
        for c in index_cols
    )
    if geo_level == sub_geo_level:
        sedona.sql(
            f"SELECT t.{geo_level}, {avg_cols} FROM spectral t GROUP BY t.{geo_level}"
        ).createOrReplaceTempView("spectral_agg")
    else:
        parent, join = _sub_level_parent(sedona, "spectral", geo_level, sub_geo_level)
        sedona.sql(f"""
        SELECT {parent} AS {geo_level}, {avg_cols}
        FROM spectral t
        {join}
        GROUP BY {parent}
        """).createOrReplaceTempView("spectral_agg")

    sel = ", ".join(f"s.{c}" for c in index_cols)
    t30_spectral = sedona.sql(f"""
    SELECT COALESCE(t.{geo_level}, s.{geo_level}) AS {geo_level}, {t30_sel}, {sel}
    FROM t30_agg t
    FULL OUTER JOIN spectral_agg s ON t.{geo_level} = s.{geo_level}
    """)
    t30_spectral.createOrReplaceTempView("t30_spectral")
    return t30_spectral


def merge_t3_and_t300(
    sedona: SparkSession, t3_buffer_lst: list[int], zero_fill_regions: dict[int, "ZeroFillLicence"] | None = None,
) -> DataFrame:
    """One row per eligible building, with its T300 distances and T3 tree counts.

    The row set comes from `boundaries_buildings_overlay` — every building
    assigned to a unit — and T300 is joined onto it, not the other way round.
    Starting from T300 made the table describe *the run* rather than the city:
    a region T300 failed on contributed no rows at all, so its buildings
    vanished from the per-building output and from the denominator of every
    percentage computed over it, with nothing anywhere saying they had gone.
    They are now present, with null measurements and a status column that says
    why (see `attach_criterion_status`).

    The overlay holds exactly one row per building (both `_build_overlay` and
    the DGGS `build_buildings_overlay` drop duplicates on `building_id`), so
    leading with it cannot multiply rows. Its geo codes are carried through, so
    every building knows which unit it belongs to whether or not any module
    reached it — which is what lets an unmeasured building still count in its
    unit's denominator.

    Optional building attributes (distance_water, map_use, building_area) are
    included only when present in the buildings dataset, and that join is now a
    LEFT JOIN. As an inner join it also filtered the row set, so whether a
    building appeared in the output depended on which optional attributes the
    buildings dataset happened to carry.

    `zero_fill_regions` maps a buffer to the regions whose absent tree counts
    are a measurement of zero — a `ZeroFillLicence` of the level column to look
    up and the codes that buffer's run finished, as
    `merge.zero_fill_licences` reads them from the manifests. A buffer left out,
    or a region left out of its codes, keeps its nulls: under the default `sql`
    join T3 writes every building with `tree_count = 0`, so an absent building
    is an identifier mismatch and filling it would invent a measurement.
    Defaults to filling none, because nothing may be filled on the strength of
    an assumption.
    """
    licences = dict(zero_fill_regions or {})
    extra_cols = [c for c in ("distance_water", "map_use", "building_area") if c in sedona.table("buildings").columns]
    extra_sel = "".join(f", b.{c}" for c in extra_cols)
    # Join keys are compared as Spark resolves them, with no cast of our own.
    # On a cache built by `utils.provenance.CACHE_VERSION` 2 or later there is
    # nothing to resolve: `normalise_building_ids` canonicalises building_id to
    # a string once, at cache-build time, so the overlay, the buildings view and
    # every module parquet carry identically normalised strings and the
    # comparison is string-to-string.
    #
    # On an older cache (and `check_input_cache` says so, loudly) the comparison
    # is still `<numeric> = <string>`, which Spark resolves by casting the
    # *string side* to the numeric type — exact past 2^53 for a long (verified
    # on Spark 3.5: the plan reads `bid#29L = cast(bid#31 as bigint)`), but
    # colliding when the numeric side is a double, and aborting the job under
    # `spark.sql.ansi.enabled` on the first non-numeric id.
    #
    # `CAST(... AS STRING)` on both sides looked safer and was worse: a buildings
    # file with numeric ids and any null gives the overlay a DoubleType
    # building_id, whose cast is '1001.0' against the module's '1001', and the
    # join then matches nothing at all — every measurement in the city null.
    # That asymmetry is exactly what normalisation removes at source.
    bldg_join = (
        "LEFT JOIN buildings b ON o.building_id = b.building_id"
        if extra_cols else ""
    )
    # Geo codes come from the overlay, which has one for every building. Taking
    # them from T300 (as `t300.*` did) left them null for any building T300 did
    # not reach, which would then aggregate into a null unit instead of its own.
    overlay_cols = [c for c in sedona.table("boundaries_buildings_overlay").columns if c != "building_id"]
    overlay_sel = "".join(f", o.{c}" for c in overlay_cols)
    # Spark resolves names case-insensitively, so a `t300` column differing only
    # in case would survive the exclusion below and make the reference ambiguous.
    overlay_lower = {c.lower() for c in overlay_cols}
    # Every column T300 measured, minus the join key and anything the overlay
    # already supplies. Named rather than `t300.*` because the row set no longer
    # comes from T300.
    t300_sel = "".join(
        f", t300.{c}" for c in sedona.table("t300").columns
        if c.lower() != "building_id" and c.lower() not in overlay_lower
    )
    # Dtypes decide how the licence compares codes and whether the count needs a
    # numeric cast; see `_code_match_sql` and `_tree_count_select`.
    overlay_float = {
        f.name for f in sedona.table("boundaries_buildings_overlay").schema.fields
        if f.dataType.typeName() in ("double", "float", "decimal")
    }
    tree_sel = "".join(
        _tree_count_select(
            b, licences.get(b),
            level_is_float=(licences.get(b) is not None and licences[b].level in overlay_float),
            count_is_string=_is_string_column(sedona, f"t3_{b}m", f"tree_count_{b}m"),
        )
        for b in t3_buffer_lst
    )
    joins = "\n".join([
        f"LEFT JOIN t3_{b}m ON o.building_id = t3_{b}m.building_id"
        for b in t3_buffer_lst
    ])
    query = f"""
    SELECT o.building_id{overlay_sel}{t300_sel}{extra_sel}{tree_sel},
           t300.building_id IS NOT NULL AS t300_reached
    FROM boundaries_buildings_overlay o
    LEFT JOIN t300 ON o.building_id = t300.building_id
    {bldg_join}
    {joins}
    """
    t3_300 = sedona.sql(query)
    t3_300.createOrReplaceTempView("t3_300")
    _reject_duplicate_buildings(sedona, t3_buffer_lst, joined_buildings=bool(extra_cols))
    return t3_300


def _is_string_column(sedona: SparkSession, table: str, column: str) -> bool:
    """Whether `table.column` is a string type (absent columns are not)."""
    return any(f.name == column and f.dataType.typeName() == "string" for f in sedona.table(table).schema.fields)


def _code_match_sql(col_expr: str, is_float: bool) -> str:
    """`col_expr` as the string the manifest records its codes by.

    `manifest._code_str` strips the trailing `.0` from an integral float, so a
    census code stored as float64 `1001.0` is recorded as `"1001"`. Spark's
    `CAST(1001.0D AS STRING)` gives `'1001.0'`, which matches none of them: a
    licensed region was then filled nowhere while `attach_criterion_status`,
    which normalises the same code through `_code_str`, reported it `measured`.

    Only floating-point columns get the normalisation. Applied to a string
    column it would turn the code `'001'` into `'1'`.
    """
    if not is_float:
        return f"CAST({col_expr} AS STRING)"
    # Neither test goes through BIGINT. `CAST(<decimal> AS BIGINT)` wraps
    # silently — a DECIMAL(38,0) code of 10^20 came out as
    # '7766279631452241920', which is not a near miss but another region's
    # plausible code — and `FLOOR(<double>)` clamps at 2^63-1, so a double of
    # 2^63 matched a region genuinely coded 9223372036854775807. `% 1 = 0`
    # tests integrality without a conversion, and DECIMAL(38,0) carries
    # 38 digits. A value past that is still integral, so it takes the THEN
    # branch and the DECIMAL cast returns NULL (under `spark.sql.ansi.enabled`
    # it raises NUMERIC_VALUE_OUT_OF_RANGE instead); either way it can only
    # miss, never match the wrong region.
    return (
        f"CASE WHEN {col_expr} % 1 = 0 THEN CAST(CAST({col_expr} AS DECIMAL(38,0)) AS STRING)"
        f" ELSE CAST({col_expr} AS STRING) END"
    )


def _tree_count_select(buffer: int, licence, level_is_float: bool = False, count_is_string: bool = False) -> str:
    """SELECT fragment for one buffer's tree count, filling only licensed regions.

    An absent building is a measured zero only where the run both used a join
    that omits zero-tree buildings *and* finished that building's region. A
    whole-run licence filled the regions the run failed on too, and — once the
    row set came from the overlay rather than from T300 — every region the run
    never attempted, publishing zeros across an unrun city.

    `count_is_string` casts the count to a number first. A study area with no
    trees at all, run with the sparse join, writes header-only per-region CSVs,
    and `merge_output_csv` infers a string column from those — whereupon
    `COALESCE(<string>, 0)` yields the *string* `'0'` and the published column
    is text. The cast is applied whether or not the region is filled: a tree
    count is a number either way.
    """
    col = f"tree_count_{buffer}m"
    value = f"t3_{buffer}m.{col}"
    if count_is_string:
        # BIGINT rather than DOUBLE: a tree count is whole, and `viz/store.py`
        # picks whole-number histogram bins by testing for "INT" in the column
        # type — a treeless city whose counts are all filled would otherwise get
        # fractional bins in the map legend.
        value = f"CAST({value} AS BIGINT)"
    if licence is None or not licence.codes:
        return f", {value} AS {col}"
    codes = ", ".join(sql_str(c) for c in sorted(licence.codes))
    return (
        f", CASE WHEN {_code_match_sql(f'o.{licence.level}', level_is_float)} IN ({codes})"
        f" THEN COALESCE({value}, 0) ELSE {value} END AS {col}"
    )


def _duplicate_building_ids(sedona: SparkSession, table: str) -> int:
    """How many rows of `table` repeat a building_id another row already has.

    `COUNT(building_id)`, not `COUNT(*)`: `COUNT(DISTINCT col)` ignores nulls
    while `COUNT(*)` counts them, so the difference reported a lone null
    building_id as a duplicate.
    """
    row = sedona.sql(
        f"SELECT COUNT(building_id) AS n, COUNT(DISTINCT building_id) AS d FROM {table}"
    ).collect()[0]
    return row["n"] - row["d"]


def reject_duplicate_building_ids(sedona: SparkSession, tables: list[str]) -> None:
    """Raise if any of `tables` holds a building_id twice.

    For the per-building tables `merge_t3_and_t300` does not join, and which its
    own check therefore never sees: `visibility_<N>m` and
    `t30_buildings_<N>m`. Duplicates there double-weight
    `aggregate_visibility` and `aggregate_t30_buildings` while
    `compute_compliance`'s `SELECT DISTINCT` collapses the identical ones — the
    same disagreement between the unit table and the per-building table that
    rejecting duplicates in `t3_300` removed for T3 and T300.
    """
    culprits = {name: n for name in tables if (n := _duplicate_building_ids(sedona, name))}
    if not culprits:
        return
    named = ", ".join(f"{name} ({n} duplicate ids)" for name, n in culprits.items())
    raise ValueError(
        f"a building appears more than once in: {named}. Area averages would double-weight those buildings "
        "while the per-building output collapses them. Check for per-region CSVs from two different "
        "--geo_level runs left in the same module directory, then re-run the merge."
    )


def _reject_duplicate_buildings(sedona: SparkSession, t3_buffer_lst: list[int], joined_buildings: bool) -> None:
    """Raise if `t3_300` holds a building more than once, naming the tables responsible.

    The overlay leads and holds one row per building, so a duplicate can only
    come from a joined table: a `buildings` file with repeated ids, or module
    CSVs consolidated from runs at two different geo levels (both
    `T300_<district>.csv` and `T300_<region>.csv` left in the directory). Those
    rows double-weight every unit average.

    This used to warn. Warning was not enough, for a reason that only appeared
    once the row set came from the overlay: `compute_compliance` still selects
    `DISTINCT`, so the per-building table collapses identical duplicates to one
    row while `aggregate_t3_300_by_boundaries` averages over both — the two
    published parquets then describe the same run differently, and a log line
    under `logs/Merge_processing.log` is invisible to anyone reading them. A
    repeated id on a one-to-one join key is a breached invariant, so merge
    stops. It stops cheaply: every module has already run, and re-running merge
    after clearing the directory costs minutes.

    Null building_ids are a separate fault and only warned about: they are
    dropped downstream by `compute_compliance`'s overlay join (SQL `NULL = NULL`
    is false) rather than miscounted.
    """
    row = sedona.sql("""
        SELECT COUNT(building_id) AS n, COUNT(DISTINCT building_id) AS d,
               SUM(CASE WHEN building_id IS NULL THEN 1 ELSE 0 END) AS nulls
        FROM t3_300
    """).collect()[0]
    if row["nulls"]:
        logger.warning(
            f"t3_300 holds {row['nulls']} buildings with a null building_id. They carry no measurements that "
            "can be joined and are dropped from the per-building rule output; check the buildings dataset."
        )
    extra = row["n"] - row["d"]
    if not extra:
        return

    candidates = ["boundaries_buildings_overlay", "t300", *(f"t3_{b}m" for b in t3_buffer_lst)]
    if joined_buildings:
        candidates.append("buildings")
    culprits = {t: n for t in candidates if (n := _duplicate_building_ids(sedona, t))}
    named = ", ".join(f"{t} ({n} duplicate ids)" for t, n in culprits.items()) or (
        "no single joined table — so the join itself matched one building to several rows, which happens when "
        "the overlay's building_id is numeric and a module's is a string: Spark casts the string side to the "
        "number, and '1', '01' and ' 1 ' all equal 1"
    )
    raise ValueError(
        f"t3_300 holds {row['n']} rows for {row['d']} buildings ({extra} duplicates), from: {named}. "
        "Area averages would double-weight those buildings while the per-building output collapses them, so "
        "the two outputs would disagree about the same run. Check for duplicate ids in buildings.parquet, or "
        "for per-region CSVs from two different --geo_level runs left in the same module directory, then "
        "re-run the merge."
    )


def aggregate_t3_300_by_boundaries(sedona: SparkSession, geo_level: str, t3_buffer_lst: list[int]) -> DataFrame:
    """Average per-building T3/T300 metrics up to geo_level via the buildings overlay."""
    if geo_level in sedona.table("t3_300").columns:
        # The usual path since `merge_t3_and_t300` leads with the overlay: every
        # building already carries its codes, and they are non-null even where no
        # module reached it. The join below remains for a `t3_300` built without
        # them.
        t3_300_boundaries = sedona.table("t3_300")
    else:
        t3_300_boundaries = sedona.sql(f"""
        SELECT DISTINCT bbo.{geo_level}, t3_300.* FROM t3_300
        LEFT JOIN boundaries_buildings_overlay bbo ON t3_300.building_id = bbo.building_id
        """)
    t3_300_boundaries.createOrReplaceTempView("t3_300_boundaries")

    avg_tree_sel = "".join(f", ROUND(AVG(tree_count_{b}m), 2) as tree_count_{b}m" for b in t3_buffer_lst)
    water_col = (
        ",\n    ROUND(AVG(distance_water), 2) as water_distance"
        if "distance_water" in t3_300_boundaries.columns else ""
    )
    # A unit earns a row here only if *some* module reached at least one of its
    # buildings, which is what this table meant before the per-building row set
    # came from the overlay. Without it a unit no module ever ran on arrives
    # with every average null and is published as a measured unit.
    #
    # Keyed on T300 alone, this dropped a unit whose T3 run succeeded and whose
    # T300 run failed — and `merge_all` still gave that unit a row through
    # `t30_spectral` and `compliance_agg`, so it was published with
    # `pct_meets_3 = 95%` beside `tree_count_50m` null: the pass rate computed
    # over buildings whose mean had just been withheld. Every building metric
    # counts as reaching the unit, so a unit keeps the averages it has.
    # Counting eligible-but-unmeasured units is a separate column, not a row.
    reached = [
        f"CASE WHEN {c} IS NOT NULL THEN 1 ELSE 0 END"
        for c in (f"tree_count_{b}m" for b in t3_buffer_lst)
        if c in t3_300_boundaries.columns
    ]
    having = (
        "\n    HAVING SUM(CASE WHEN t300_reached THEN 1 ELSE 0 END"
        + "".join(f" + {r}" for r in reached)
        + ") > 0"
        if "t300_reached" in t3_300_boundaries.columns else ""
    )
    t3_300_agg = sedona.sql(f"""
    SELECT {geo_level}{avg_tree_sel},
    ROUND(AVG(distance_manhattan), 2) as park_distance_manhattan,
    ROUND(AVG(distance_euclidean), 2) as park_distance_euclidean{water_col}
    FROM t3_300_boundaries
    GROUP BY {geo_level}{having}
    """)
    t3_300_agg.createOrReplaceTempView("t3_300_agg")
    return t3_300_agg


def merge_all(
    sedona: SparkSession, geo_level: str,
    t30_buildings_buffers: list[int] | None = None,
    visibility_buffers: list[int] | None = None,
    tree_licence: "ZeroFillLicence | None" = None,
) -> DataFrame:
    """Join the building-level aggregates with canopy cover, spectral indices, tree totals and rule pass rates.

    One row per geo_level unit that has buildings, canopy cover or trees: a unit
    without buildings (a forest, a park) still reports its canopy and tree
    total, with the building metrics left null. `has_buildings` marks units
    with building aggregates.

    `tree_licence` says which units Tree_count finished, as
    `merge.tree_count_licence` reads them from its manifest, and is carried
    through as the `tree_count_measured` marker for `fill_unit_counts` to fill
    `total_trees` by. None — no Tree_count manifest — marks every unit, which is
    what the fill assumed unconditionally before. The marker is computed as an
    aggregate over `boundaries` rather than selected from it, because
    Tree_count's geo level may be finer than this one and selecting it would
    multiply the unit rows.
    """
    if tree_licence is None:
        tree_measured = "TRUE AS tree_count_measured, TRUE AS tree_count_complete"
    else:
        boundaries_float = {
            f.name for f in sedona.table("boundaries").schema.fields
            if f.dataType.typeName() in ("double", "float", "decimal")
        }
        code_expr = _code_match_sql(tree_licence.level, tree_licence.level in boundaries_float)
        # MIN, not MAX. Where Tree_count ran finer than this merge, MAX is a
        # logical OR: a district whose ward W1 finished with no trees and whose
        # ward W2 failed was marked measured, and the district published
        # `total_trees = 0` with W2's trees never counted. A unit's absent total
        # is a measured zero only if *every* part of it was measured.
        def _every_part_in(regions) -> str:
            codes = ", ".join(sql_str(c) for c in sorted(regions)) or "NULL"
            return f"MIN(CASE WHEN {code_expr} IN ({codes}) THEN 1 ELSE 0 END) = 1"

        # The same question of a total that is present: did every part of the
        # unit put its trees into the sum? Asked of the outputs rather than of
        # the finished regions, so that counts from before manifests, beside one
        # region re-run since, are still whole totals.
        counted = tree_licence.codes if tree_licence.counted is None else tree_licence.counted
        tree_measured = (
            f"{_every_part_in(tree_licence.codes)} AS tree_count_measured, "
            f"{_every_part_in(counted)} AS tree_count_complete"
        )
    ts_cols = [c for c in sedona.table("t30_spectral").columns if c != geo_level]
    sel = "".join(f", ts.{c}" for c in ts_cols)
    agg_cols = [c for c in sedona.table("t3_300_agg").columns if c != geo_level]
    agg_sel = "".join(f", t3_300_agg.{c}" for c in agg_cols)
    extra_sel, extra_join = "", ""
    if t30_buildings_buffers:
        extra_sel += "".join(f", tb.building_canopy_cover_{b}m" for b in t30_buildings_buffers)
        extra_join += f"LEFT JOIN t30_buildings_agg tb ON u.{geo_level} = tb.{geo_level}\n"
    if visibility_buffers:
        va_cols = [c for c in sedona.table("visibility_agg").columns if c != geo_level]
        extra_sel += "".join(f", va.{c}" for c in va_cols)
        extra_join += f"LEFT JOIN visibility_agg va ON u.{geo_level} = va.{geo_level}\n"
    comp_cols = [c for c in sedona.table("compliance_agg").columns if c != geo_level]
    comp_sel = "".join(f", ca.{c}" for c in comp_cols)
    present_checks = [
        f"t3_300_agg.{geo_level} IS NOT NULL",
        f"ts.{geo_level} IS NOT NULL",
        f"tca.{geo_level} IS NOT NULL",
        f"ca.{geo_level} IS NOT NULL",
    ]
    if t30_buildings_buffers:
        present_checks.append(f"tb.{geo_level} IS NOT NULL")
    if visibility_buffers:
        present_checks.append(f"va.{geo_level} IS NOT NULL")
    where_clause = " OR ".join(present_checks)
    result = sedona.sql(f"""
    SELECT u.{geo_level}{agg_sel}{sel}{extra_sel}, tca.total_trees{comp_sel},
           (t3_300_agg.{geo_level} IS NOT NULL OR ca.{geo_level} IS NOT NULL) AS has_buildings,
           u.tree_count_measured, u.tree_count_complete
    FROM (SELECT {geo_level}, {tree_measured} FROM boundaries WHERE {geo_level} IS NOT NULL
          GROUP BY {geo_level}) u
    LEFT JOIN t3_300_agg ON u.{geo_level} = t3_300_agg.{geo_level}
    LEFT JOIN t30_spectral ts ON u.{geo_level} = ts.{geo_level}
    LEFT JOIN tree_count_agg tca ON u.{geo_level} = tca.{geo_level}
    LEFT JOIN compliance_agg ca ON u.{geo_level} = ca.{geo_level}
    {extra_join}
    WHERE {where_clause}
    """)
    result.createOrReplaceTempView("t3_30_300_spectral")
    return result


def fill_unit_counts(result_df: pd.DataFrame, t3_buffer_lst: list[int]) -> pd.DataFrame:
    """Zero-fill total_trees where it is missing because it is zero, and drop merge_all's marker columns.

    Units with no tree at all are absent from Tree_count's output — its spatial
    join is inner-join by construction — so a null total_trees there is a
    measured zero. Only where Tree_count finished that unit's region, which is
    what `merge_all`'s `tree_count_measured` marker records. A unit in a region
    Tree_count failed on, or never attempted, keeps its null and the column is
    nullable `Int64` rather than `int64`: filling it published a hard
    `total_trees = 0` for districts nothing had counted, beside a canopy figure
    that made the row look measured.

    A total that is present is still not one where Tree_count ran finer than the
    merge and lost part of the unit: it is the sum of the parts that finished.
    It used to be published as the unit's total with nothing marking it. Now
    `total_trees` is null there, `total_trees_min` keeps what was counted — a
    lower bound, equal to the total everywhere else — and `total_trees_status`
    reads `incomplete`.

    `t3_buffer_lst` is accepted for a stable signature and no longer used: the
    per-buffer tree means are not filled here at all. They used to be. The fill
    now happens per building in `merge_t3_and_t300`, where the licence can be
    checked against the region the building is in, and the unit mean follows
    from the filled building values. Repeating it here would fill the mean of a
    unit whose region was never measured, which is exactly what the per-region
    licence exists to prevent.
    """
    result_df = result_df.copy()
    measured = result_df.pop("tree_count_measured") if "tree_count_measured" in result_df.columns else True
    total = result_df["total_trees"].astype("Int64")
    total = total.mask(total.isna() & measured, 0)
    result_df["total_trees_min"] = total
    if "tree_count_complete" in result_df.columns:
        partial = total.notna() & ~result_df.pop("tree_count_complete").astype(bool)
        if partial.any():
            logger.warning(
                f"{int(partial.sum())} areas have trees counted in only part of them, because Tree_count did not "
                "finish the rest. total_trees is left unknown there; total_trees_min holds the partial count."
            )
        total = total.mask(partial)
    result_df["total_trees"] = total
    result_df["total_trees_status"] = total.notna().map({True: MEASURED, False: INCOMPLETE})
    result_df.pop("has_buildings")
    return result_df


#: The regions one T3 buffer's run licenses reading an absent building as a
#: measured zero: the overlay column holding its codes, and the codes it
#: finished. Both are needed — the codes alone do not say what they are codes of.
#: `counted` is Tree_count's alone: the regions with an output in the merge,
#: finished or predating the record. None means the same regions as `codes`.
ZeroFillLicence = namedtuple("ZeroFillLicence", "level codes counted", defaults=(None,))


def zero_fill_licences(
    base_dir: Path, t3_buffer_lst: list[int], overlay_cols: set[str],
) -> dict[int, ZeroFillLicence]:
    """Per buffer, the regions whose absent tree counts may be read as zero.

    A buffer earns a licence only if its run used a join that omits zero-tree
    buildings (`query_method="rdd"`), recorded a geo level the overlay carries,
    and finished at least one region — and then only for the regions it finished.
    Everything else is left out, so `merge_t3_and_t300` leaves those counts null.

    "Finished" is `region_evidence`, not the manifest's word alone. The manifest
    says what the run did; the CSV on disk says whether its result is still
    there. Reading `status.succeeded` raw filled every building in a region
    whose output had since been deleted or truncated with a zero, while
    `attach_criterion_status` — which does consult the disk — stamped those same
    rows `t3_status = incomplete`. One output cannot both measure a region at
    zero and report that its measurement is missing.
    """
    licences = {}
    for buffer in t3_buffer_lst:
        status = read_module_status(base_dir / "T3", f"{buffer}m")
        if status.query_method != SPARSE_QUERY_METHOD:
            continue
        if not status.geo_level or status.geo_level not in overlay_cols:
            logger.warning(
                f"T3 ({buffer}m) ran with query_method={SPARSE_QUERY_METHOD!r}, which omits the buildings it "
                f"measured as zero, but it recorded geo_level={status.geo_level!r}, which is not a column of the "
                "buildings overlay. Its absent counts are left null rather than filled for regions that cannot "
                "be identified."
            )
            continue
        codes = frozenset(
            code for code in status.succeeded
            if region_evidence(status, base_dir / "T3", "T3", code, buffer).may_read_absent_as_zero
        )
        licences[buffer] = ZeroFillLicence(status.geo_level, codes)
    return licences


def tree_count_licence(
    base_dir: Path, boundary_cols: set[str], dggs: str | None = None, dggs_resolution: int | None = None,
) -> "ZeroFillLicence | None":
    """The regions whose absent `total_trees` may be read as zero, or None for "all of them".

    Tree_count counts through an inner spatial join, so a unit containing no
    tree is absent from its output rather than written as a zero — which is why
    `fill_unit_counts` fills it. That is a measurement only for a region the run
    actually finished: a unit in a region Tree_count failed on, or never
    attempted, was published as `total_trees = 0` for want of anyone asking.

    None means no Tree_count manifest was found, and the fill falls back to what
    it did before manifests existed. A run that recorded nothing says nothing
    about which regions it covered, and withholding the fill on that basis would
    empty the column for every pre-manifest study. An empty `codes` is the
    opposite case and means exactly what it says: a run was recorded and
    finished nothing.
    """
    # Through `module_output_dirs`, because in DGGS mode Tree_count writes to
    # `Tree_count_h3_9`. Reading `base_dir / "Tree_count"` found no manifest on a
    # DGGS-only run, fell back to "licence everything", and published
    # `total_trees = 0` across the cells of every district Tree_count failed on —
    # the precise fabrication this licence exists to stop. Worse where a census
    # run shares the directory: it then read the *wrong* module's manifest.
    directory = module_output_dirs(base_dir, dggs, dggs_resolution)["Tree_count"]
    status = read_module_status(directory)
    if not status.recorded:
        return None
    if not status.geo_level or status.geo_level not in boundary_cols:
        logger.warning(
            f"Tree_count recorded geo_level={status.geo_level!r}, which is not a column of the boundaries. "
            "Areas absent from its output are filled with total_trees = 0 as before, because the regions it "
            "finished cannot be matched to areas."
        )
        return None
    codes = frozenset(
        code for code in status.succeeded
        if region_evidence(status, directory, "Tree_count", code).may_read_absent_as_zero
    )
    return ZeroFillLicence(status.geo_level, codes, regions_with_output(directory, "Tree_count") - status.failed)


def warn_on_unlicensed_zero_fill(base_dir: Path, t3_buffer_lst: list[int]) -> list[int]:
    """Warn for each T3 buffer whose run does not license reading absent rows as zero.

    `merge_t3_and_t300` and `fill_unit_counts` both fill a missing tree count
    with zero. That is only a measurement when the run omitted the rows it
    measured as zero, which is true of `query_method="rdd"` and false of the
    default `sql` — `sql` returns every building with `tree_count = 0`, so an
    absent building there is an identifier or join mismatch and a zero invents a
    measurement for it.

    Returns the buffers whose zero-filling is unlicensed; `process_data` passes
    the complement to `merge_t3_and_t300` and `fill_unit_counts`, which fill
    only those. The warning therefore says what was *not* filled and why.

    Known limitation: the licence is per run, not per region. A run that used
    `rdd` licenses the fill for every region it covers, including one it failed
    on, whose buildings are then filled with a zero their per-building
    `t3_status` simultaneously reports as `failed`.
    """
    unlicensed = []
    for buffer in t3_buffer_lst:
        status = read_module_status(base_dir / "T3", f"{buffer}m")
        if status.query_method == SPARSE_QUERY_METHOD:
            continue
        unlicensed.append(buffer)
        if not status.recorded:
            why = "its run was never recorded in a manifest"
        elif status.query_method is None:
            why = "its run predates query_method being recorded"
        else:
            why = f"it ran with query_method={status.query_method!r}, which writes every building"
        logger.warning(
            f"T3 ({buffer}m): absent tree counts are left null rather than filled with zero, because {why}. "
            "A building missing from that run is an unknown rather than a measured zero. "
            f"tree_count_{buffer}m is null for those buildings and their t3_status reads 'incomplete'."
        )
    return unlicensed


def process_data(
    sedona: SparkSession,
    cfg: VerdanceConfig,
    geo_level: str,
    sub_geo_level: str,
    t3_buffer_lst: list[int] | None = None,
    dggs: str | None = None,
    dggs_resolution: int | None = None,
    rule_t3_buffer: int = 50,
    rule_t30_buffer: int | None = None,
    rule_distance: str = "euclidean",
    rule_t3_metric: str = "proximity",
) -> pd.DataFrame:
    """Run the full merge pipeline and write database/T3_30_300_spectral.parquet.

    With a DGGS the tables get the grid suffix (T3_30_300_spectral_h3_9.parquet,
    T3_30_300_buildings_h3_9.parquet) so they sit beside the census-unit run.

    Produces one row per geo_level unit with total trees, mean T3 tree counts
    per buffer, canopy cover, park distances, the % of buildings meeting each
    3-30-300 criterion and all three (pct_meets_*), and (when available)
    per-building canopy, visible trees, water distance and spectral indices.
    The per-building rule evaluation is written to
    database/T3_30_300_buildings.parquet.
    """
    if t3_buffer_lst is None:
        t3_buffer_lst = [10, 25, 50, 75, 100]

    logger.info("Starting merge pipeline")

    tables = read_parquet_files(sedona, cfg, t3_buffer_lst, dggs=dggs, dggs_resolution=dggs_resolution)
    warn_on_unlicensed_zero_fill(Path(cfg.output.base_dir), t3_buffer_lst)
    overlay_cols = set(sedona.table("boundaries_buildings_overlay").columns)
    zero_fill_regions = zero_fill_licences(Path(cfg.output.base_dir), t3_buffer_lst, overlay_cols)
    tree_licence = tree_count_licence(
        Path(cfg.output.base_dir), set(sedona.table("boundaries").columns), dggs, dggs_resolution,
    )
    try:
        reject_duplicate_building_ids(sedona, [
            *(["buildings"] if sedona.catalog.tableExists("buildings") else []),
            *(f"visibility_{b}m" for b in tables["visibility_buffers"]),
            *(f"t30_buildings_{b}m" for b in tables["t30_buildings_buffers"]),
        ])
        aggregate_t30(sedona, geo_level, sub_geo_level)
        aggregate_t30_buildings(sedona, geo_level, tables["t30_buildings_buffers"])
        aggregate_tree_count(sedona, geo_level, sub_geo_level)
        merge_t30_and_spectral(sedona, geo_level, sub_geo_level, tables["has_spectral"])
        merge_t3_and_t300(sedona, t3_buffer_lst, zero_fill_regions)
        aggregate_t3_300_by_boundaries(sedona, geo_level, t3_buffer_lst)
        aggregate_visibility(sedona, geo_level, tables["visibility_buffers"])
        compute_compliance(
            sedona, cfg, geo_level, sub_geo_level, t3_buffer_lst, tables["t30_buildings_buffers"],
            rule_t3_buffer=rule_t3_buffer, rule_t30_buffer=rule_t30_buffer, rule_distance=rule_distance,
            out_name=unit_output_name("T3_30_300_buildings", dggs, dggs_resolution),
            rule_t3_metric=rule_t3_metric, visibility_buffers=tables["visibility_buffers"],
            dggs=dggs, dggs_resolution=dggs_resolution,
        )
        result_sdf = merge_all(
            sedona, geo_level, tables["t30_buildings_buffers"], tables["visibility_buffers"],
            tree_licence=tree_licence,
        )

        result_df = fill_unit_counts(result_sdf.toPandas(), t3_buffer_lst)
        tree_cols = [f"tree_count_{b}m" for b in t3_buffer_lst]

        leading = [geo_level, "total_trees", "total_trees_min", "total_trees_status"] + tree_cols + ["canopy_cover"] + [
            f"building_canopy_cover_{b}m" for b in tables["t30_buildings_buffers"]
        ] + ["park_distance_manhattan", "park_distance_euclidean", "water_distance",
             "pct_meets_3", "pct_meets_30", "pct_meets_300", "pct_meets_3_30_300",
             "pct_meets_3_proximity", "pct_meets_3_visibility", "pct_meets_3_30_300_proximity",
             "pct_meets_3_30_300_visibility"]
        # Each weighted percentage sits beside the building-counted one it
        # answers differently, so a reader meets the pair rather than finding the
        # second half of it thirty columns later.
        paired: list[str] = []
        for col in leading:
            paired.append(col)
            if col.startswith("pct_"):
                paired.append(f"pct_{cfg.weights.unit}_{col[len('pct_'):]}")
        leading = paired
        ordered = [c for c in leading if c in result_df.columns]
        ordered += [c for c in result_df.columns if c not in ordered]
        result_df = result_df[ordered]

        db_dir = Path(cfg.output.base_dir) / "database"
        write_parquet_with_metadata(
            result_df,
            db_dir / f"{unit_output_name('T3_30_300_spectral', dggs, dggs_resolution)}.parquet",
            {
                "verdance_denominators": rule_denominators(list(result_df.columns)),
                "verdance_distances": distance_labels(list(result_df.columns)),
                "verdance_park_eligibility": park_eligibility(cfg),
                "verdance_canopy": canopy_record(
                    cfg, process="T30", buffer=None, sub_geo_level=sub_geo_level,
                    dggs=dggs, dggs_resolution=dggs_resolution,
                ),
                "verdance_t3": t3_method_record(
                    cfg,
                    process="Visibility" if rule_t3_metric == "visibility" else "T3",
                    metric=rule_t3_metric, buffer=rule_t3_buffer,
                    dggs=dggs, dggs_resolution=dggs_resolution,
                ),
                "verdance_weights": weight_record(cfg, result_df),
                "verdance_spectral": spectral_record(cfg, dggs=dggs, dggs_resolution=dggs_resolution),
                "verdance_local_target": local_target_record(cfg),
            },
        )
        write_run_outcome(
            db_dir / f"{unit_output_name('merge_outcome', dggs, dggs_resolution)}.json", result_df,
            provenance=module_provenance_report(Path(cfg.output.base_dir), cfg, dggs, dggs_resolution),
        )
    finally:
        for view in (
            "t30", "t300", "tree_count", "spectral", "buildings", "boundaries",
            "boundaries_buildings_overlay", "t30_agg", "tree_count_agg", "spectral_agg",
            "t30_spectral", "t3_300", "t3_300_boundaries", "t3_300_agg",
            "t30_buildings_agg", "visibility_agg", "compliance_agg", "t3_30_300_spectral",
            *(f"t3_{b}m" for b in t3_buffer_lst),
            *(f"t30_buildings_{b}m" for b in tables["t30_buildings_buffers"]),
            *(f"visibility_{b}m" for b in tables["visibility_buffers"]),
        ):
            sedona.catalog.dropTempView(view)

    logger.info("Merge pipeline completed")
    return result_df
