"""Build and open `<base_dir>/database/viz.duckdb`, the dashboard's tile store.

Geometry is reprojected to Web Mercator once, rows are Hilbert-sorted so the
bbox filters in tile queries prune whole row groups, and per-metric stats
(quantiles, histograms) are precomputed so the UI never scans a full table.
The store is rebuilt whenever an input file changes.
"""

import hashlib
import json
import math
import os
import re
import threading
from dataclasses import asdict
from pathlib import Path

import duckdb
from loguru import logger

from .catalog import BUILDING_KEY, CRITERIA_MET, RULE_FLAGS, T3_METRICS, Catalog, Source, UnitLayer, describe
from .explain import SATELLITE, explain, explain_study_canopy, is_bookkeeping, metric_basis, metric_group

STORE_VERSION = 13  # 13: explanations, groups and the satellite layer; 12: scoped/normalised zero-fill, park function filter, tree layer/CRS/units; 11: unit key & observed_area canopy
# building columns holding a census unit's name, e.g. "name:ADM3_code"
NAME_PREFIX = "name:"
N_CLASSES = 7
N_BINS = 40
# (max zoom, simplification tolerance in Web Mercator metres) for unit geometry columns
UNIT_SIMPLIFY = (("geom_z9", 9, 300.0), ("geom_z12", 12, 40.0))


def connect(path: Path | str, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    """DuckDB connection with the spatial extension loaded.

    VERDANCE_DUCKDB_EXTENSIONS overrides where DuckDB installs extensions
    (default ~/.duckdb), for machines with a full or read-only home.
    """
    con = duckdb.connect(str(path), read_only=read_only)
    ext_dir = os.environ.get("VERDANCE_DUCKDB_EXTENSIONS")
    if ext_dir:
        con.execute(f"SET extension_directory = {_sql_str(ext_dir)}")
    con.execute("INSTALL spatial; LOAD spatial;")
    return con


def _sanitize_json(obj):
    """Replace non-finite floats (NaN/Inf) with None recursively so strict JSON serialisation succeeds."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    return obj


def _dumps_json(obj) -> str:
    return json.dumps(_sanitize_json(obj), allow_nan=False, default=str)


def unit_table(layer_name: str) -> str:
    """DuckDB table name holding a geo level's units, derived from the layer name.

    Mirrors `utils.data_processing.view_suffix`: a name that is not already a
    lowercase ASCII identifier gets a short hash appended, so distinct layers
    cannot land on one table. Without it both the substitution (`"A-1"` and
    `"A 1"`, `"Bogotá"` and `"Bogotä"`) and the case fold (`"Ward"` and
    `"ward"`) collapse different names onto the same table, and the second
    layer written silently replaces the first.
    """
    raw = str(layer_name)
    cleaned = re.sub(r"[^a-z0-9_]", "_", raw.lower())
    if cleaned != raw:
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
        return f"units_{cleaned}_{digest}"
    return f"units_{cleaned}"


def fingerprint(catalog: Catalog, include_trees: bool) -> str:
    """Hash of the inputs and display/filter settings a store was built from, so a stale viz.duckdb is detected."""
    config_state = {
        "version": STORE_VERSION,
        "include_trees": include_trees,
        "crs": catalog.crs,
        "study_area_name": catalog.study_area_name,
        "t3_metric": catalog.t3_metric,
        "rule_gradients": catalog.rule_gradients,
        "unit_layers": [(u.name, u.label, u.name_col) for u in catalog.unit_layers],
        "parks": (
            (catalog.parks.min_area_ha, catalog.parks.function_col, catalog.parks.function_value)
            if catalog.parks else None
        ),
        "trees": (
            (catalog.trees.height_col, catalog.trees.area_col, catalog.trees.layer,
             catalog.trees.trees_crs, catalog.trees.tree_units)
            if (include_trees and catalog.trees) else None
        ),
        "zero_fill": [
            (s.path, s.zero_fill_level, s.zero_fill)
            for s in catalog.building_sources + [src for u in catalog.unit_layers for src in u.sources]
            if s.zero_fill
        ],
    }
    h = hashlib.sha256(json.dumps(config_state, sort_keys=True, default=str).encode())
    for p in catalog.fingerprint_paths():
        if not include_trees and catalog.trees and p in catalog.trees.paths:
            continue
        st = p.stat()
        h.update(f"{p}|{st.st_size}|{st.st_mtime_ns}".encode())
    return h.hexdigest()


def _sql_str(s: str | Path) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def _ident(s: str) -> str:
    return '"' + s.replace('"', '""') + '"'


def _reader(src: Source) -> str:
    if src.fmt == "parquet":
        return f"read_parquet({_sql_str(src.path)})"
    return f"read_csv({_sql_str(src.path)}, header = true, union_by_name = true)"


def _source_crs(con: duckdb.DuckDBPyConnection, relation: str, geom_col: str, fallback: str) -> str:
    """CRS stored on the geometry type (GeoParquet / GDAL sources), else the fallback."""
    for name, dtype, *_ in con.execute(f"DESCRIBE SELECT {_ident(geom_col)} FROM {relation}").fetchall():
        if m := re.fullmatch(r"GEOMETRY\('(.+)'\)", dtype):
            return m.group(1)
    return fallback


def _to_mercator(expr: str, crs: str) -> str:
    return f"ST_Transform({expr}, {_sql_str(crs)}, 'EPSG:3857', always_xy := true)"


def _hilbert_order(con: duckdb.DuckDBPyConnection, table: str) -> None:
    """Rewrite a table sorted along a Hilbert curve over its extent."""
    minx, miny, maxx, maxy = con.execute(f"SELECT min(minx), min(miny), max(maxx), max(maxy) FROM {table}").fetchone()
    if minx is None:
        return
    box = f"{{'min_x': {minx}, 'min_y': {miny}, 'max_x': {maxx}, 'max_y': {maxy}}}::BOX_2D"
    con.execute(f"CREATE OR REPLACE TABLE {table} AS SELECT * FROM {table} ORDER BY ST_Hilbert(geom, {box})")


_BBOX = "ST_XMin(geom) AS minx, ST_YMin(geom) AS miny, ST_XMax(geom) AS maxx, ST_YMax(geom) AS maxy"


def _metric_views(con: duckdb.DuckDBPyConnection, sources: list[Source], prefix: str) -> list[tuple[str, list[str]]]:
    """One temp table per source, deduplicated on its key (cast to VARCHAR)."""
    views = []
    for i, src in enumerate(sources):
        name = f"{prefix}_{i}"
        cols = ", ".join(
            [f"any_value({_ident(c)}) AS {_ident(m)}" for c, m in src.columns.items()]
            + [f"any_value({expr}) AS {_ident(m)}" for m, expr in src.expressions.items()]
        )
        con.execute(f"""
            CREATE TEMP TABLE {name} AS
            SELECT CAST({_ident(src.key)} AS VARCHAR) AS k, {cols}
            FROM {_reader(src)} WHERE {_ident(src.key)} IS NOT NULL GROUP BY 1
        """)
        views.append((name, src.metrics))
    return views


def _duckdb_code_expr(col: str, dtype: str) -> str:
    """Match a DuckDB geo-code column against `_code_str`-normalised manifest codes."""
    ident = _ident(col)
    t = dtype.upper()
    if any(k in t for k in ("DOUBLE", "FLOAT", "DECIMAL")):
        return (
            f"CASE WHEN {ident} % 1 = 0 AND TRY_CAST({ident} AS DECIMAL(38, 0)) IS NOT NULL "
            f"THEN CAST(CAST({ident} AS DECIMAL(38, 0)) AS VARCHAR) "
            f"ELSE CAST({ident} AS VARCHAR) END"
        )
    return f"CAST({ident} AS VARCHAR)"


def _zero_fill(con: duckdb.DuckDBPyConnection, table: str, sources: list[Source], ids_sql: str, levels: list[str]) -> None:
    """Set missing metrics to 0 for features inside the geo codes a module ran over.

    ids_sql selects `id` and the census level columns for every feature.
    When a source records which geography level its codes belong to
    (`src.zero_fill_level`), only that level is matched so codes shared across
    levels (e.g. District '01' vs Ward '01') cannot collide.
    """
    col_types = {
        name: str(dtype)
        for name, dtype, *_ in con.execute(f"DESCRIBE SELECT * FROM ({ids_sql}) LIMIT 0").fetchall()
    }
    for src in sources:
        if not src.zero_fill or not levels:
            continue
        if src.zero_fill_level:
            if src.zero_fill_level not in levels:
                continue
            target_levels = [src.zero_fill_level]
        else:
            target_levels = levels
        codes = ", ".join(_sql_str(c) for c in src.zero_fill)
        inside = " OR ".join(
            f"{_duckdb_code_expr(lv, col_types.get(lv, 'VARCHAR'))} IN ({codes})"
            for lv in target_levels
        )
        for m in src.columns.values():
            con.execute(f"""
                UPDATE {table} SET {_ident(m)} = 0
                WHERE {_ident(m)} IS NULL AND id IN (SELECT id FROM ({ids_sql}) WHERE {inside})
            """)


def _join_metrics(views: list[tuple[str, list[str]]]) -> tuple[str, str]:
    """Select every metric once; a metric several sources provide takes the first non-null, in source order."""
    by_metric: dict[str, list[str]] = {}
    for v, cols in views:
        for m in cols:
            by_metric.setdefault(m, []).append(f"{v}.{_ident(m)}")
    sel = "".join(
        f", {refs[0]} AS {_ident(m)}" if len(refs) == 1 else f", COALESCE({', '.join(refs)}) AS {_ident(m)}"
        for m, refs in by_metric.items()
    )
    joins = "".join(f" LEFT JOIN {v} ON {v}.k = g.id" for v, _ in views)
    return sel, joins


def _build_buildings(con: duckdb.DuckDBPyConnection, catalog: Catalog) -> list[str]:
    rel = f"read_parquet({_sql_str(catalog.buildings)})"
    crs = _source_crs(con, rel, "geometry", catalog.crs)
    views = _metric_views(con, catalog.building_sources, "bm")
    sel, joins = _join_metrics(views)
    # the census units each building belongs to, shown in its details
    overlay = catalog.base_dir / "database" / "census_buildings_overlay.parquet"
    if overlay.exists():
        levels = [u.name for u in catalog.unit_layers if u.overlay == overlay]
        sel += "".join(f", CAST(o.{_ident(c)} AS VARCHAR) AS {_ident(c)}" for c in levels)
        joins += f" LEFT JOIN read_parquet({_sql_str(overlay)}) o ON CAST(o.{BUILDING_KEY} AS VARCHAR) = g.id"
        # and their names, when columns.geo_level_names says where they are
        for i, u in enumerate(u for u in catalog.unit_layers if u.overlay == overlay and u.name_col):
            b_rel = f"read_parquet({_sql_str(u.boundaries)})"
            b_cols = set(con.sql(f"SELECT * FROM {b_rel} LIMIT 0").columns)
            if u.name_col not in b_cols:
                continue
            names = (
                f"(SELECT CAST({_ident(u.name)} AS VARCHAR) AS c, "
                f"any_value(CAST({_ident(u.name_col)} AS VARCHAR)) AS n "
                f"FROM {b_rel} WHERE {_ident(u.name)} IS NOT NULL GROUP BY 1)"
            )
            sel += f", nm{i}.n AS {_ident(NAME_PREFIX + u.name)}"
            joins += f" LEFT JOIN {names} nm{i} ON nm{i}.c = CAST(o.{_ident(u.name)} AS VARCHAR)"
    con.execute(f"""
        CREATE TABLE buildings AS
        SELECT g.id, g.geom, {_BBOX.replace('geom', 'g.geom')}{sel}
        FROM (SELECT CAST({BUILDING_KEY} AS VARCHAR) AS id, {_to_mercator('geometry', crs)} AS geom FROM {rel}) g
        {joins}
    """)
    if overlay.exists():
        _zero_fill(
            con, "buildings", catalog.building_sources,
            f"SELECT CAST({BUILDING_KEY} AS VARCHAR) AS id, * FROM read_parquet({_sql_str(overlay)})", levels,
        )
    metrics = list(dict.fromkeys(m for _, cols in views for m in cols))
    # how many of 3 / 30 / 300 a building meets, so the combined rule can be shown as a gradient;
    # once for the rule's own "3" and once per "3" metric Merge evaluated
    for col, three in [(CRITERIA_MET, "meets_3"), *((f"{CRITERIA_MET}_{m}", f"meets_3_{m}") for m in T3_METRICS)]:
        criteria = [three, "meets_30", "meets_300"]
        if all(f in metrics for f in criteria):
            con.execute(f"ALTER TABLE buildings ADD COLUMN {col} INTEGER")
            con.execute(f"UPDATE buildings SET {col} = " + " + ".join(f"CAST({_ident(f)} AS INTEGER)" for f in criteria))
            metrics.append(col)
    _hilbert_order(con, "buildings")
    con.execute("CREATE INDEX buildings_id ON buildings (id)")
    return metrics


def _build_parks(con: duckdb.DuckDBPyConnection, catalog: Catalog) -> dict:
    """Park polygons in Web Mercator, flagged `used` when T300 counts them (park_min_area_ha & park_function)."""
    parks = catalog.parks
    rel = f"read_parquet({_sql_str(parks.path)})"
    crs = _source_crs(con, rel, "geometry", catalog.crs)
    raw_cols = list(con.sql(f"SELECT * FROM {rel} LIMIT 0").columns)
    cols = {c.lower(): c for c in raw_cols}
    name = f"CAST({_ident(cols['name'])} AS VARCHAR)" if "name" in cols else "CAST(NULL AS VARCHAR)"
    pid = f"CAST({_ident(cols['park_id'])} AS VARCHAR)" if "park_id" in cols else "CAST(row_number() OVER () AS VARCHAR)"
    # areas in the study-area CRS (metres), as T300's filter measures them
    area = f"ST_Area(ST_Transform(geometry, {_sql_str(crs)}, {_sql_str(catalog.crs)}, always_xy := true)) / 10000"
    min_ha = parks.min_area_ha or 0
    func_pred = "TRUE"
    if parks.function_col and parks.function_value is not None and parks.function_value != []:
        fcol = parks.function_col if parks.function_col in raw_cols else cols.get(parks.function_col.lower())
        if fcol is not None:
            vals = parks.function_value if isinstance(parks.function_value, list) else [parks.function_value]
            quoted = ", ".join(_sql_str(str(v)) for v in vals)
            func_pred = f"CAST({_ident(fcol)} AS VARCHAR) IN ({quoted})"
    con.execute(f"""
        CREATE TABLE parks AS
        SELECT id, name, round(area_ha, 2) AS area_ha, (area_ha >= {min_ha} AND func_ok) AS used, geom, {_BBOX}
        FROM (
            SELECT {pid} AS id, {name} AS name, {area} AS area_ha, ({func_pred}) AS func_ok,
                   {_to_mercator('geometry', crs)} AS geom
            FROM {rel} WHERE geometry IS NOT NULL AND ST_Dimension(geometry) = 2
        )
    """)
    _hilbert_order(con, "parks")
    n, used = con.execute("SELECT count(*), count(*) FILTER (used) FROM parks").fetchone()
    return {"count": n, "used": used, "min_area_ha": parks.min_area_ha}


def _build_units(con: duckdb.DuckDBPyConnection, catalog: Catalog, layer: UnitLayer, building_metrics: list[str]) -> list[str]:
    table = unit_table(layer.name)
    rel = f"read_parquet({_sql_str(layer.boundaries)})"
    crs = _source_crs(con, rel, "geometry", catalog.crs)
    code = _ident(layer.name)
    n_rows, n_codes = con.execute(f"SELECT count(*), count(DISTINCT {code}) FROM {rel}").fetchone()
    # coarser census levels are dissolved from the finest-level polygons
    geom = "ST_Union_Agg(geometry)" if n_rows != n_codes else "any_value(geometry)"
    boundary_cols = con.sql(f"SELECT * FROM {rel} LIMIT 0").columns
    name = f", any_value(CAST({_ident(layer.name_col)} AS VARCHAR)) AS name" if layer.name_col in boundary_cols else ""
    con.execute(f"""
        CREATE TEMP TABLE {table}_geom AS
        SELECT CAST({code} AS VARCHAR) AS id, {_to_mercator(geom, crs)} AS geom{name}
        FROM {rel} WHERE {code} IS NOT NULL GROUP BY {code}
    """)

    views = _metric_views(con, layer.sources, f"{table}_m")
    metrics = list(dict.fromkeys(m for _, cols in views for m in cols))
    if layer.overlay is not None and not layer.merged and building_metrics:
        # averages of the per-building metrics; Merge's own table already has its means
        aggs = ["count(*) AS n_buildings"]
        for m in building_metrics:
            if describe(m).kind == "boolean":
                aggs.append(f"round(100 * avg(CAST(b.{_ident(m)} AS INTEGER)), 1) AS {_ident('pct_' + m)}")
            else:
                aggs.append(f"round(avg(b.{_ident(m)}), 2) AS {_ident('mean_' + m)}")
        con.execute(f"""
            CREATE TEMP TABLE {table}_bagg AS
            SELECT CAST(o.{code} AS VARCHAR) AS k, {', '.join(aggs)}
            FROM buildings b JOIN read_parquet({_sql_str(layer.overlay)}) o ON b.id = CAST(o.{BUILDING_KEY} AS VARCHAR)
            WHERE o.{code} IS NOT NULL GROUP BY 1
        """)
        bagg_cols = [c for c in con.table(f"{table}_bagg").columns if c != "k"]
        views.append((f"{table}_bagg", bagg_cols))
        metrics += bagg_cols

    sel, joins = _join_metrics(views)
    simplified = "".join(
        f", ST_SimplifyPreserveTopology(g.geom, {tol}) AS {col}" for col, _, tol in UNIT_SIMPLIFY
    )
    con.execute(f"""
        CREATE TABLE {table} AS
        SELECT g.id{', g.name' if name else ''}, g.geom{simplified}, {_BBOX.replace('geom', 'g.geom')}{sel}
        FROM {table}_geom g {joins}
    """)
    levels = [c for c in catalog.census_levels if c in boundary_cols]
    _zero_fill(con, table, layer.sources, f"SELECT CAST({code} AS VARCHAR) AS id, * FROM {rel}", levels)
    _hilbert_order(con, table)
    con.execute(f"CREATE INDEX {table}_id ON {table} (id)")
    return metrics


def _geom_column(con: duckdb.DuckDBPyConnection, relation: str, default: str) -> str:
    """Detect the GEOMETRY-typed column of a DuckDB relation, falling back to `default`."""
    for name, dtype, *_ in con.execute(f"DESCRIBE SELECT * FROM {relation}").fetchall():
        if str(dtype).upper().startswith("GEOMETRY"):
            return name
    return default


def _tree_crs(
    con: duckdb.DuckDBPyConnection,
    path: Path,
    fallback: str,
    geom_col: str | None = None,
    layer: str | None = None,
    trees_crs: str | None = None,
) -> str:
    is_parquet = path.suffix.lower() in (".parquet", ".geoparquet")
    if is_parquet:
        rel = f"read_parquet({_sql_str(path)})"
    elif layer:
        rel = f"ST_Read({_sql_str(path)}, layer := {_sql_str(layer)})"
    else:
        rel = f"ST_Read({_sql_str(path)})"
    geom_col = geom_col or _geom_column(con, rel, "geometry" if is_parquet else "geom")
    crs = _source_crs(con, rel, geom_col, "")
    if not crs and not is_parquet:
        import pyogrio

        info = pyogrio.read_info(path, layer=layer) if layer else pyogrio.read_info(path)
        crs = info.get("crs") or ""
    return crs or trees_crs or fallback


def _build_trees(con: duckdb.DuckDBPyConnection, catalog: Catalog) -> dict:
    """Tree points in Web Mercator with a crown radius (m) and height when known."""
    from ..utils.data_processing import TREE_UNITS, tree_file_layers

    trees = catalog.trees
    unit_factor = TREE_UNITS.get(trees.tree_units, 1.0)
    con.execute(
        "CREATE TABLE trees (geom GEOMETRY, minx DOUBLE, miny DOUBLE, maxx DOUBLE, maxy DOUBLE, radius_m DOUBLE, height DOUBLE)"
    )
    for path in trees.paths:
        is_parquet = path.suffix.lower() in (".parquet", ".geoparquet")
        chosen_layer = None
        if not is_parquet and trees.layer:
            layers = tree_file_layers(path)
            if len(layers) > 1 and trees.layer in layers:
                chosen_layer = trees.layer
        if is_parquet:
            rel = f"read_parquet({_sql_str(path)})"
        elif chosen_layer:
            rel = f"ST_Read({_sql_str(path)}, layer := {_sql_str(chosen_layer)})"
        else:
            rel = f"ST_Read({_sql_str(path)})"
        geom_col = _geom_column(con, rel, "geometry" if is_parquet else "geom")
        cols = {c.lower(): c for c in con.sql(f"SELECT * FROM {rel} LIMIT 0").columns}
        src_crs = _tree_crs(
            con, path, catalog.crs, geom_col=geom_col, layer=chosen_layer, trees_crs=trees.trees_crs
        )
        # areas are measured in the study-area CRS (metres) even when the file is geographic
        local = f"ST_Transform({_ident(geom_col)}, {_sql_str(src_crs)}, {_sql_str(catalog.crs)}, always_xy := true)"
        area_col = cols.get(trees.area_col.lower())
        if area_col:
            area = f"(TRY_CAST({_ident(area_col)} AS DOUBLE) * {unit_factor ** 2})"
        else:
            area = "CASE WHEN ST_Dimension(g) = 2 THEN ST_Area(g) END"
        height_col = cols.get(trees.height_col.lower())
        height = (
            f"(TRY_CAST({_ident(height_col)} AS DOUBLE) * {unit_factor})"
            if height_col
            else "CAST(NULL AS DOUBLE)"
        )
        con.execute(f"""
            INSERT INTO trees
            SELECT geom, ST_X(geom) AS minx, ST_Y(geom) AS miny, ST_X(geom) AS maxx, ST_Y(geom) AS maxy, radius_m, height
            FROM (
                SELECT {_to_mercator('ST_Centroid(g)', catalog.crs)} AS geom,
                       round(sqrt(CASE WHEN a > 0 THEN a END / pi()), 2) AS radius_m, {height} AS height
                FROM (SELECT *, {area} AS a FROM (SELECT {local} AS g, * EXCLUDE ({_ident(geom_col)}) FROM {rel}))
                WHERE g IS NOT NULL
            )
        """)
    _hilbert_order(con, "trees")
    has_radius, has_height = con.execute("SELECT count(radius_m) > 0, count(height) > 0 FROM trees").fetchone()
    return {"count": con.execute("SELECT count(*) FROM trees").fetchone()[0], "sized": bool(has_radius), "has_height": bool(has_height)}


def metric_stats(con: duckdb.DuckDBPyConnection, table: str, metric: str) -> dict:
    """Summary used by the legend: counts, class breaks and a histogram.

    The histogram and equal-interval breaks span the 0.5-99.5 percentile range
    so a few extreme values don't flatten the ramp; outliers fall in the end bins.
    """
    col = _ident(metric)
    if describe(metric).kind == "boolean":
        n, t, f = con.execute(f"SELECT count(*), count(*) FILTER ({col}), count(*) FILTER (NOT {col}) FROM {table}").fetchone()
        return {"kind": "boolean", "n": n, "true": t, "false": f, "null": n - t - f}

    finite = f"{col} IS NOT NULL AND isfinite(CAST({col} AS DOUBLE))"
    n, n_valid, vmin, vmax, lo, hi, qs = con.execute(f"""
        SELECT count(*), count(*) FILTER ({finite}),
               min({col}) FILTER ({finite}), max({col}) FILTER ({finite}),
               quantile_cont({col}, 0.005) FILTER ({finite}), quantile_cont({col}, 0.995) FILTER ({finite}),
               quantile_cont({col}, {[i / N_CLASSES for i in range(1, N_CLASSES)]}) FILTER ({finite})
        FROM {table}
    """).fetchone()
    stats = {"kind": "numeric", "n": n, "null": n - n_valid, "min": vmin, "max": vmax}
    if not n_valid:
        return stats | {"quantile": [], "equal": [], "hist": [], "domain": None}
    integer = "INT" in str(con.sql(f"SELECT {col} FROM {table} LIMIT 0").types[0])
    if hi <= lo:
        lo, hi = vmin, vmax if vmax > vmin else vmin + 1
    if integer:
        # whole-number bins; interpolated percentiles would label the axis "0.2 ... 9.5"
        lo, hi = math.floor(lo), math.ceil(hi)
        width = max(1, math.ceil((hi - lo + 1) / N_BINS))
        n_bins = math.ceil((hi - lo + 1) / width)
        hi = lo + n_bins * width
    else:
        width, n_bins = (hi - lo) / N_BINS, N_BINS
    rows = con.execute(f"""
        SELECT CAST(least(greatest(floor((CAST({col} AS DOUBLE) - {lo}) / {width}), 0), {n_bins - 1}) AS INTEGER) AS bin, count(*)
        FROM {table} WHERE {finite} GROUP BY 1
    """).fetchall()
    hist = [0] * n_bins
    for b, c in rows:
        hist[b] = c
    quantiles = sorted(set(round(q, 4) for q in qs))
    if sum(q > vmin for q in quantiles) < 3:
        # one value (typically 0) is so common that the quantile breaks collapse onto
        # it: it keeps its own class and the remaining classes split the values above
        # it, starting at the smallest of them so they never share the tied value's colour;
        # the collapsed breaks are dropped so the classes still fit the N_CLASSES ramp
        rest_min, rest_qs = con.execute(f"""
            SELECT min({col}), quantile_cont({col}, {[i / (N_CLASSES - 2) for i in range(1, N_CLASSES - 2)]})
            FROM {table} WHERE {finite} AND {col} > {vmin}
        """).fetchone()
        if rest_min is not None:
            quantiles = sorted({round(q, 4) for q in [rest_min, *rest_qs]})
    # every percentile, so the client can draw any number of quantile classes, natural
    # breaks, log-spaced or rank-stretched colours without another round trip
    pcts = con.execute(f"SELECT quantile_cont({col}, {[i / 100 for i in range(101)]}) FROM {table} WHERE {finite}").fetchone()[0]
    stats |= {
        "integer": integer,
        "domain": [lo, hi],
        "quantile": quantiles,
        "equal": [round(lo + (hi - lo) * i / N_CLASSES, 4) for i in range(1, N_CLASSES)],
        "pcts": [round(p, 4) for p in pcts],
        "hist": hist,
    }
    return stats


def _load_satellite(con: duckdb.DuckDBPyConnection, path: Path) -> list[str]:
    """Load the raster's downloaded pixels as a temp table for the legend statistics; returns the band names.

    A pixel never seen clear keeps its count of 0 and null indices. Ground that
    was never downloaded, between the parts of a scattered study area, is left
    out: it is not missing data.
    """
    import pyarrow as pa
    import rasterio
    from rasterio.windows import Window

    from ..optional.spectral import OBSERVATIONS_COLUMN

    strip = 1024
    with rasterio.open(path) as src:
        bands = list(src.descriptions)
        clear = bands.index(OBSERVATIONS_COLUMN)
        cols = ", ".join(f"{_ident(b)} {'INTEGER' if i == clear else 'FLOAT'}" for i, b in enumerate(bands))
        con.execute(f"CREATE TEMP TABLE {SATELLITE} ({cols})")
        for row in range(0, src.height, strip):
            values = src.read(window=Window(0, row, src.width, min(strip, src.height - row)))
            values = values[:, values[clear] != src.nodata]
            chunk = pa.table({b: pa.array(v, mask=v == src.nodata) for b, v in zip(bands, values)})
            con.register("satellite_chunk", chunk)
            con.execute(f"INSERT INTO {SATELLITE} SELECT * FROM satellite_chunk")
            con.unregister("satellite_chunk")
    return bands


def _satellite_meta(catalog: Catalog, bands: list[str]) -> dict:
    """The satellite layer as the page reads it, explained with the raster's own dates and settings."""
    import rasterio
    from rasterio.warp import transform_bounds

    from ..optional.spectral_raster import raster_params

    params = raster_params(catalog.satellite) or {}
    spectral = params | {"sensor": params.get("imagery_ee_path")}
    with rasterio.open(catalog.satellite) as src:
        bounds = transform_bounds(src.crs, "EPSG:4326", *src.bounds)
    return {
        "path": str(catalog.satellite),
        "bounds": list(bounds),
        "metrics": [_metric_meta(b, "Spectral", catalog, SATELLITE, bands, spectral) for b in bands],
    }


def study_summary(con: duckdb.DuckDBPyConnection, catalog: Catalog, layers: dict, trees: dict | None, parks: dict | None) -> dict:
    """Whole-study-area figures for the dashboard's summary card.

    Rule criteria are counted over buildings; medians use the metric each
    criterion tests (Merge's --rule_* choices) when known; canopy cover is
    computed for the study area as a whole (see _study_canopy).
    """
    building_metrics = layers["buildings"]["metrics"]
    summary = {
        "buildings": con.execute("SELECT count(*) FROM buildings").fetchone()[0],
        "trees": trees["count"] if trees else None,
        "parks": parks,
        "rule": {},
        # which "3" Merge's meets_3 used (proximity / visibility), when its metadata says
        "t3_metric": _rule_t3_metric(catalog),
        "medians": [],
        "canopy_cover": None,
    }
    for flag in RULE_FLAGS:
        if flag in building_metrics:
            summary["rule"][flag] = metric_stats(con, "buildings", flag)

    tested = [catalog.rule_gradients.get(f) for f in RULE_FLAGS[:3]]
    fallbacks = [
        next((m for m in building_metrics if m.startswith("tree_count_")), None),
        next((m for m in building_metrics if m.startswith("building_canopy_cover_")), None),
        "distance_euclidean" if "distance_euclidean" in building_metrics else None,
    ]
    medians = [t if t in building_metrics else f for t, f in zip(tested, fallbacks)]
    # both "3" metrics when Merge kept both: trees nearby and trees in view
    medians[1:1] = [catalog.rule_gradients.get(f"meets_3_{m}") for m in T3_METRICS]
    for metric in dict.fromkeys(m for m in medians if m in building_metrics):
        if metric:
            col = _ident(metric)
            median = con.execute(
                f"SELECT median({col}) FILTER (WHERE {col} IS NOT NULL AND isfinite(CAST({col} AS DOUBLE))) FROM buildings"
            ).fetchone()[0]
            summary["medians"].append(
                _metric_meta(metric, "", catalog, "buildings", building_metrics) | {"value": _sanitize_json(median)}
            )

    summary["canopy_cover"] = _study_canopy(con, catalog)
    return summary


def _rule_t3_metric(catalog: Catalog) -> str | None:
    from ..merge import read_rule_metadata
    from .catalog import _rule_parquet

    rule = _rule_parquet(catalog.base_dir / "database")
    meta = read_rule_metadata(rule) if rule is not None else None
    return (meta or {}).get("t3_metric")


def _study_canopy(con: duckdb.DuckDBPyConnection, catalog: Catalog) -> dict | None:
    """Canopy cover of the whole study area: total canopy over total measured area.

    T30 records each unit's canopy_cover and the area it was measured over
    (total_pixels: valid CHM pixels, or the unit's area in m² for tree polygons),
    so canopy = canopy_cover / 100 * total_pixels and the study-area cover is
    Σ canopy / Σ total_pixels — nodata pixels never enter the denominator. Census
    units are preferred over DGGS cells (they tile exactly the study area), the
    finest level first.
    """
    census = [u for u in catalog.unit_layers if u.name in catalog.census_levels]
    grids = [u for u in catalog.unit_layers if u.name not in catalog.census_levels]
    for layer in [*reversed(census), *grids]:
        for src in layer.sources:
            if src.module != "T30":
                continue
            src_cols = _source_columns(con, src)
            weight_col = (
                "observed_area_m2" if "observed_area_m2" in src_cols
                else "total_pixels" if "total_pixels" in src_cols
                else None
            )
            if weight_col is None:
                continue
            key = _ident(src.key)
            wcol = _ident(weight_col)
            # Include any parent census level present in `src_cols` in the dedupe key
            # so sub-units sharing a child code across parents (e.g. Ward 01 in D1 & D2)
            # are not collapsed into one row.
            group_cols = [c for c in catalog.census_levels if c in src_cols and c != src.key] + [src.key]
            group_sql = ", ".join(_ident(c) for c in group_cols)
            row = con.execute(f"""
                SELECT 100 * sum(cc / 100 * w) / sum(w), count(*)
                FROM (SELECT {group_sql}, any_value(canopy_cover) AS cc, any_value({wcol}) AS w
                      FROM {_reader(src)} WHERE {key} IS NOT NULL GROUP BY {group_sql})
                WHERE cc IS NOT NULL AND isfinite(CAST(cc AS DOUBLE)) AND w > 0 AND isfinite(CAST(w AS DOUBLE))
            """).fetchone()
            if row[0] is not None and math.isfinite(row[0]):
                return {
                    "value": float(row[0]), "units": row[1], "layer": layer.label, "label": "Canopy cover",
                    "explain": explain_study_canopy(row[1], layer.label),
                }
    return None


def _source_columns(con: duckdb.DuckDBPyConnection, src: Source) -> list[str]:
    return con.sql(f"SELECT * FROM {_reader(src)} LIMIT 0").columns


def _lonlat_bounds(con: duckdb.DuckDBPyConnection) -> list[float]:
    minx, miny, maxx, maxy = con.execute("SELECT min(minx), min(miny), max(maxx), max(maxy) FROM buildings").fetchone()
    if minx is None:
        return [-180.0, -85.0, 180.0, 85.0]
    r = 6378137.0

    def lon(x):
        return math.degrees(x / r)

    def lat(y):
        return math.degrees(2 * math.atan(math.exp(y / r)) - math.pi / 2)

    return [lon(minx), lat(miny), lon(maxx), lat(maxy)]


def build_store(catalog: Catalog, path: Path, include_trees: bool = True) -> None:
    """Write the store to a temp file, then move it into place (a crashed build leaves no half store)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.building.duckdb")
    tmp.unlink(missing_ok=True)
    con = connect(tmp)
    ok = False
    try:
        logger.info("viz: loading buildings and building metrics")
        building_metrics = _build_buildings(con, catalog)
        layers = {"buildings": {"label": "Buildings", "table": "buildings", "metrics": building_metrics}}
        for layer in catalog.unit_layers:
            logger.info(f"viz: loading unit layer {layer.name}")
            metrics = _build_units(con, catalog, layer, building_metrics)
            layers[layer.name] = {"label": layer.label, "table": unit_table(layer.name), "metrics": metrics}

        parks = None
        if catalog.parks:
            logger.info("viz: loading parks")
            parks = _build_parks(con, catalog)

        trees = None
        if include_trees and catalog.trees:
            logger.info(f"viz: loading trees from {len(catalog.trees.paths)} file(s)")
            trees = _build_trees(con, catalog)

        logger.info("viz: computing metric statistics")
        con.execute("CREATE TABLE metric_stats (layer VARCHAR, metric VARCHAR, stats JSON)")
        for name, info in layers.items():
            for m in info["metrics"]:
                con.execute("INSERT INTO metric_stats VALUES (?, ?, ?)", [name, m, _dumps_json(metric_stats(con, info["table"], m))])

        satellite = None
        if catalog.satellite:
            logger.info("viz: loading the satellite raster")
            bands = _load_satellite(con, catalog.satellite)
            for m in bands:
                con.execute("INSERT INTO metric_stats VALUES (?, ?, ?)", [SATELLITE, m, _dumps_json(metric_stats(con, SATELLITE, m))])
            con.execute(f"DROP TABLE {SATELLITE}")
            satellite = _satellite_meta(catalog, bands)

        # per layer: Merge's unit table reuses building metric names (tree_count_50m, ...)
        module_of = {"buildings": {m: s.module for s in catalog.building_sources for m in s.metrics}}
        for layer in catalog.unit_layers:
            module_of[layer.name] = {}
            for s in layer.sources:  # the first source of a metric (Merge's table) names its module
                for m in s.metrics:
                    module_of[layer.name].setdefault(m, s.module)
        meta = {
            "fingerprint": fingerprint(catalog, include_trees),
            "study_area_name": catalog.study_area_name,
            "bounds": _lonlat_bounds(con),
            "layers": {
                name: info | {"metrics": [_metric_meta(m, module_of[name].get(m, ""), catalog, name, info["metrics"]) for m in info["metrics"]]}
                for name, info in layers.items()
            },
            "trees": trees,
            "parks": parks,
            "satellite": satellite,
            "summary": study_summary(con, catalog, layers, trees, parks),
        }
        con.execute("CREATE TABLE meta (key VARCHAR PRIMARY KEY, value JSON)")
        con.executemany("INSERT INTO meta VALUES (?, ?)", [[k, _dumps_json(v)] for k, v in meta.items()])
        con.execute("CHECKPOINT")
        ok = True
    finally:
        con.close()
        if not ok:
            tmp.unlink(missing_ok=True)
            tmp.with_suffix(".duckdb.wal").unlink(missing_ok=True)
    os.replace(tmp, path)
    tmp.with_suffix(".duckdb.wal").unlink(missing_ok=True)


def _metric_meta(
    metric: str, module: str, catalog: Catalog, layer: str, layer_metrics: list[str], spectral: dict | None = None
) -> dict:
    """What the page needs to list, colour and explain one metric of one layer."""
    basis = metric_basis(metric, layer)
    meta = asdict(describe(metric, module, catalog.t3_metric)) | {
        "basis": basis,
        "group": metric_group(metric, basis),
        "hidden": is_bookkeeping(metric, catalog.t3_metric),
        "explain": explain(metric, module, basis, spectral or catalog.spectral, catalog.t3_metric),
    }
    if layer == "buildings" and catalog.rule_gradients.get(metric) in layer_metrics:
        meta["gradient"] = catalog.rule_gradients[metric]
    return meta


def read_meta(con: duckdb.DuckDBPyConnection) -> dict:
    """The store's metadata table, decoded from JSON."""
    return {k: json.loads(v) for k, v in con.execute("SELECT key, value FROM meta").fetchall()}


def ensure_store(catalog: Catalog, rebuild: bool = False, include_trees: bool = True) -> Path:
    """Path to an up-to-date viz.duckdb, building it when missing, stale or forced."""
    path = catalog.base_dir / "database" / "viz.duckdb"
    if path.exists() and not rebuild:
        try:
            con = connect(path, read_only=True)
            try:
                current = read_meta(con).get("fingerprint")
            finally:
                con.close()
            if current == fingerprint(catalog, include_trees):
                logger.info(f"viz: using cached store {path}")
                return path
            logger.info("viz: outputs changed since the store was built — rebuilding")
        except (duckdb.Error, KeyError) as e:
            logger.warning(f"viz: unreadable store ({e}) — rebuilding")
    build_store(catalog, path, include_trees)
    logger.info(f"viz: store written to {path}")
    return path
