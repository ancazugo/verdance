"""Shared helpers for moving data between Spark, GeoPandas and disk.

Includes the SQL literal quoting every module uses to build Sedona queries
safely, geometry filtering helpers, and the single-part file writers.
"""

import hashlib
import os
import re
import tempfile
import threading
import pandas as pd
from loguru import logger
import geopandas as gpd
from pathlib import Path
from pyspark.sql.session import SparkSession
from pyspark.sql.dataframe import DataFrame

from ..config.schema import TREE_UNITS


def view_suffix(geo_code: str) -> str:
    """Sanitise a geo code into a valid, collision-free ASCII Spark temp-view suffix.

    Per-geo views are suffixed with this so parallel workers processing
    different geo codes never overwrite each other's views. Non-ASCII or
    punctuation-containing codes append a short hash so distinct codes like
    `"A-1"` and `"A 1"` or accented names like `"Bogotá"` stay valid and unique.
    """
    raw = str(geo_code)
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", raw)
    if cleaned != raw:
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
        return f"{cleaned}_{digest}"
    return cleaned


def write_csv_atomic(df: pd.DataFrame, path: Path) -> None:
    """Write a DataFrame to CSV via a unique sibling temp file and atomic rename."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.part")
    try:
        df.to_csv(tmp, index=False)
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def sql_str(value) -> str:
    """Quote a value as a Spark SQL string literal, safe against quotes in the value.

    Census codes can contain apostrophes (e.g. `L'Hospitalet`, `King's Cross`);
    interpolating them raw into `WHERE col = '...'` would break or distort the
    query. Backslash and single quote are both escaped because Spark SQL treats
    backslash as an escape character in string literals by default.
    """
    escaped = str(value).replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def drop_geo_views(sedona: SparkSession, geo_code: str) -> None:
    """Drop all per-geo temp views created while processing geo_code."""
    sfx = view_suffix(geo_code)
    for name in (
        f"geo_boundary_{sfx}",
        f"geo_sub_boundaries_{sfx}",
        f"geo_buildings_{sfx}",
        f"buildings_buffers_{sfx}",
        f"geo_trees_{sfx}",
        f"raw_tiles_{sfx}",
        f"binary_tiles_{sfx}",
        f"buildings_partitioned_{sfx}",
        f"t30b_trees_{sfx}",
        f"vis_rays_{sfx}",
        f"vis_obstacles_{sfx}",
        f"vis_crowns_{sfx}",
    ):
        sedona.catalog.dropTempView(name)


def rename_tree_columns(gdf: gpd.GeoDataFrame, cfg) -> gpd.GeoDataFrame:
    """Rename user-configured tree columns to canonical tree_height/tree_area/tree_id."""
    col = cfg.columns
    mapping = {
        col.tree_height_col: "tree_height",
        col.tree_area_col: "tree_area",
        col.tree_id_col: "tree_id",
    }
    renames = {k: v for k, v in mapping.items() if k and k in gdf.columns and k != v}
    if not renames:
        return gdf
    collisions = [v for v in renames.values() if v in gdf.columns and v not in renames]
    if collisions:
        logger.warning(f"Dropping pre-existing tree column(s) {collisions} that collide with rename targets {renames}")
        gdf = gdf.drop(columns=collisions)
    return gdf.rename(columns=renames)


def tree_file_layers(path: Path) -> list[str]:
    """Layer names in a vector tree file, or an empty list when it has none to name."""
    try:
        import pyogrio

        return [str(name) for name in pyogrio.list_layers(path)[:, 0]]
    except Exception:  # a format with no layer concept, or an unreadable file
        return []


def read_tree_file(path: Path, cfg) -> gpd.GeoDataFrame:
    """Read one tree file, from the configured layer, with its own CRS honoured.

    A survey GeoPackage holds more than crowns — the points it was derived from,
    hedges, a metadata table — and reading whichever layer comes first measures
    whatever happens to be at the top of the file. `columns.tree_layer` says
    which one holds the crowns, and is enforced rather than attempted: a file
    whose layers do not include it is refused with its layers named, because the
    alternative is a plausible-looking run over the wrong geometry. A file with a
    single layer is read whatever that layer is called, since there is nothing to
    choose between.
    """
    if path.suffix.lower() in (".parquet", ".geoparquet"):
        return gpd.read_parquet(path)
    layers = tree_file_layers(path)
    layer = cfg.columns.tree_layer
    if len(layers) > 1 and layer not in layers:
        if cfg.data.trees_layer_required:
            raise ValueError(
                f"{path} holds {len(layers)} layers {sorted(layers)} and none is named "
                f"{layer!r} (columns.tree_layer). Name the layer holding the crowns, or set "
                "data.trees_layer_required: false to read the first layer as before."
            )
        logger.warning(
            f"{path} has no layer {layer!r} ({sorted(layers)}); reading {layers[0]!r} because "
            "data.trees_layer_required is false"
        )
        return gpd.read_file(path, layer=layers[0])
    if len(layers) > 1:
        logger.debug(f"Reading tree layer {layer!r} of {path}")
        return gpd.read_file(path, layer=layer)
    return gpd.read_file(path)


def _with_tree_crs(gdf: gpd.GeoDataFrame, cfg, path: Path) -> gpd.GeoDataFrame:
    """Put `gdf` in `cfg.crs`, insisting that an unreferenced file declare its own CRS.

    Coordinates with no CRS are not in the study's CRS; they are in an unknown
    one, and labelling them with the study's puts every crown wherever those
    numbers happen to land — plausibly, since a run then measures trees that are
    simply somewhere else.
    """
    if gdf.crs is not None:
        return gdf.to_crs(cfg.crs)
    if not cfg.data.trees_crs:
        raise ValueError(
            f"{path} has no CRS. Set data.trees_crs to the CRS its coordinates are in "
            f"(data.crs is {cfg.crs}, which is what the study measures in, not necessarily "
            "what the file holds)."
        )
    return gdf.set_crs(cfg.data.trees_crs).to_crs(cfg.crs)


def convert_tree_units(gdf: gpd.GeoDataFrame, cfg) -> gpd.GeoDataFrame:
    """Convert canonical tree_height / tree_area to metres and square metres.

    Declared, never guessed: a 60 ft crown and a 60 m one are the same number,
    and read as metres a survey in feet makes every crown three times too tall
    and every canopy area ten times too large — which passes a height band and a
    canopy percentage without ever looking wrong.
    """
    unit = getattr(cfg.data, "tree_units", "m")
    factor = TREE_UNITS.get(unit, 1.0)
    if factor == 1.0:
        return gdf
    out = gdf.copy()
    if "tree_height" in out.columns:
        out["tree_height"] = pd.to_numeric(out["tree_height"], errors="coerce") * factor
    if "tree_area" in out.columns:
        out["tree_area"] = pd.to_numeric(out["tree_area"], errors="coerce") * factor**2
    logger.info(f"Tree heights and areas converted from {unit} to metres (x{factor:g}, areas x{factor**2:g})")
    return out


_SEARCHED_AREA_KEY = b"verdance_searched_area"


def stamp_searched_area(path: Path, area, crs: str) -> None:
    """Record in a parquet file's metadata the ground that was searched for trees."""
    import json
    import pyarrow.parquet as pq

    table = pq.read_table(path)
    record = json.dumps({"wkt": area.wkt, "crs": str(crs)}).encode()
    tmp = path.with_name(f".{path.name}.stamp.part")
    try:
        pq.write_table(table.replace_schema_metadata({**(table.schema.metadata or {}), _SEARCHED_AREA_KEY: record}), tmp)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _empty_file_searching(geo_boundary_gdf: gpd.GeoDataFrame, trees_dir: Path) -> Path | None:
    """The tree file with no rows whose recorded search area holds the boundary, if any.

    Tested at a point inside the boundary rather than by containment, because
    callers pass it buffered by the distance they look beyond it.
    """
    import json
    import pyarrow.parquet as pq
    import shapely

    boundary = shapely.union_all(geo_boundary_gdf.geometry.values)
    if boundary is None or boundary.is_empty:
        return None
    inside = gpd.GeoSeries([boundary.representative_point()], crs=geo_boundary_gdf.crs)
    for path in sorted(p for pattern in ("*.parquet", "*.geoparquet") for p in trees_dir.glob(pattern)):
        try:
            meta = pq.read_metadata(path)
            record = (meta.metadata or {}).get(_SEARCHED_AREA_KEY)
            if meta.num_rows or not record:
                continue
            searched = json.loads(record)
            if shapely.from_wkt(searched["wkt"]).intersects(inside.to_crs(searched["crs"]).iloc[0]):
                return path
        except Exception as e:
            logger.warning(f"Could not read what {path.name} covers: {e}")
    return None


def load_trees_gdf(
    trees_dir: Path,
    geo_boundary_gdf: gpd.GeoDataFrame,
    cfg,
) -> gpd.GeoDataFrame:
    """Read tree vector files for a boundary into one GeoDataFrame in cfg.crs.

    Reads either a single tree file or the .gpkg/.parquet files in trees_dir
    (e.g. written by the Trees process) whose extent overlaps the boundary,
    taking the configured layer of a multi-layer file (`read_tree_file`).
    Callers that look beyond the boundary (e.g. building buffers) must pass
    the boundary buffered accordingly, or trees in neighbouring tiles are
    missed. Columns are renamed to the canonical tree_height/tree_area/tree_id
    names and converted to metres from `data.tree_units`; original geometries
    are kept.
    """
    if trees_dir.is_file():
        trees_gdf = _with_tree_crs(read_tree_file(trees_dir, cfg), cfg, trees_dir)
    elif not trees_dir.exists():
        raise FileNotFoundError(f"Tree path does not exist: {trees_dir}")
    else:
        layer = cfg.columns.tree_layer
        fallback_crs = cfg.data.trees_crs
        paths = find_overlapping_files(
            geo_boundary_gdf, trees_dir, pattern="*.gpkg", layer=layer, fallback_crs=fallback_crs
        )
        paths += find_overlapping_files(
            geo_boundary_gdf, trees_dir, pattern="*.parquet", layer=layer, fallback_crs=fallback_crs
        )
        paths += find_overlapping_files(
            geo_boundary_gdf, trees_dir, pattern="*.geoparquet", layer=layer, fallback_crs=fallback_crs
        )
        logger.debug(f"Found {len(paths)} tree vector files")
        if not paths:
            # A treeless region segmented by `-p Trees` is a file with no rows, and
            # so with no extent to overlap anything. It counts as an answer only for
            # the ground it records having searched: taking any empty file in the
            # directory published 0 trees for regions whose own file was missing.
            searched = _empty_file_searching(geo_boundary_gdf, trees_dir)
            if searched is not None:
                trees_gdf = _with_tree_crs(read_tree_file(searched, cfg), cfg, searched)
            else:
                raise FileNotFoundError(f"No tree .gpkg/.parquet files in {trees_dir} overlap the boundary")
        else:
            norm_parts = []
            for path in paths:
                g = _with_tree_crs(read_tree_file(path, cfg), cfg, path)
                if g.geometry.name != "geometry":
                    g = g.rename_geometry("geometry")
                norm_parts.append(g)
            trees_gdf = gpd.GeoDataFrame(pd.concat(norm_parts, ignore_index=True), geometry="geometry", crs=cfg.crs)

    if trees_gdf.geometry.name != "geometry":
        trees_gdf = trees_gdf.rename_geometry("geometry")
    trees_gdf = convert_tree_units(rename_tree_columns(trees_gdf, cfg), cfg)
    return trees_gdf if trees_gdf.crs is not None else trees_gdf.set_crs(cfg.crs)


def _vector_bounds_and_crs(
    path: Path, layer: str | None = None
) -> tuple[tuple[float, float, float, float], object | None]:
    """File 2D extent and CRS without reading features: GeoParquet metadata or pyogrio.read_info."""
    if path.suffix.lower() in (".parquet", ".geoparquet"):
        import json
        import pyarrow.parquet as pq

        meta = pq.read_schema(path).metadata or {}
        if b"geo" in meta:
            geo = json.loads(meta[b"geo"])
            col_meta = geo["columns"][geo["primary_column"]]
            # GeoParquet spec: omitted "crs" defaults to OGC:CRS84 (EPSG:4326),
            # whereas an explicit `"crs": null` means unknown/missing CRS (None).
            crs = col_meta["crs"] if "crs" in col_meta else "EPSG:4326"
            bbox = col_meta.get("bbox")
            if bbox:
                if len(bbox) == 6:
                    return (float(bbox[0]), float(bbox[1]), float(bbox[3]), float(bbox[4])), crs
                return (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3])), crs
        gdf = gpd.read_parquet(path)
        return tuple(gdf.total_bounds), gdf.crs

    import pyogrio

    layers = tree_file_layers(path)
    read_layer = layer if (layer and layer in layers) else (layers[0] if layers else None)
    read_kwargs = {"layer": read_layer} if read_layer else {}
    info = pyogrio.read_info(path, force_total_bounds=True, **read_kwargs)
    bounds = info.get("total_bounds")
    if bounds is not None and len(bounds) >= 4:
        return (float(bounds[0]), float(bounds[1]), float(bounds[2]), float(bounds[3])), info.get("crs")
    gdf = gpd.read_file(path, **read_kwargs)
    return tuple(gdf.total_bounds), gdf.crs


def _vector_bounds(path: Path, layer: str | None = None) -> tuple:
    """File extent without reading features: GeoParquet bbox metadata, or the OGR layer extent."""
    return _vector_bounds_and_crs(path, layer=layer)[0]


def find_overlapping_files(
    boundary_gdf: gpd.GeoDataFrame,
    files_dir: Path,
    pattern: str = "*.gpkg",
    *,
    layer: str | None = None,
    fallback_crs: str | None = None,
) -> list[Path]:
    """
    Returns paths from files_dir whose bounding box intersects boundary_gdf.
    Uses file extent metadata and transforms bounds to boundary_gdf.crs when
    a file is stored in another CRS — no tile naming convention required.
    """
    if boundary_gdf.empty:
        return []
    files = sorted(files_dir.glob(pattern))
    if not files:
        return []

    import math
    from pyproj import CRS, Transformer
    from shapely.geometry import box

    target_crs = CRS.from_user_input(boundary_gdf.crs) if boundary_gdf.crs is not None else None
    dissolved = boundary_gdf.geometry.union_all()
    if dissolved is None or dissolved.is_empty:
        return []

    hits: list[Path] = []
    for p in files:
        try:
            bbox, file_crs = _vector_bounds_and_crs(p, layer=layer)
            if any(math.isnan(v) for v in bbox):
                continue
            minx, miny, maxx, maxy = bbox
            effective_crs = file_crs if file_crs is not None else fallback_crs
            if target_crs is not None and effective_crs is not None:
                src_crs = CRS.from_user_input(effective_crs)
                if src_crs != target_crs:
                    minx, miny, maxx, maxy = Transformer.from_crs(
                        src_crs, target_crs, always_xy=True
                    ).transform_bounds(minx, miny, maxx, maxy)
            if box(minx, miny, maxx, maxy).intersects(dissolved):
                hits.append(p)
        except Exception as e:
            logger.warning(f"Could not read extent of {p}: {e}")

    return hits


# Rasters that sit beside CHM tiles but are not heights: Defra VOM ships a
# uint8 hillshade (VOM_HS_*) next to every height tile, and "*.tif" picks both up.
NON_CHM_PREFIXES = ("VOM_HS_",)


def is_chm_tile(path) -> bool:
    """False for known non-height rasters stored alongside CHM tiles (e.g. Defra VOM hillshades)."""
    return not Path(path).name.startswith(NON_CHM_PREFIXES)


def find_overlapping_rasters(boundary_gdf: gpd.GeoDataFrame, files_dir: Path, pattern: str = "*.tif") -> list[Path]:
    """Returns raster paths under files_dir (searched recursively) whose bounding box intersects boundary_gdf.

    Tile bounds are transformed to the boundary CRS before the test, so tiles
    stored in another CRS are still selected correctly. Known non-height
    rasters (see is_chm_tile) are skipped.
    """
    if boundary_gdf.empty:
        return []
    import rasterio
    from rasterio.warp import transform_bounds
    from shapely.geometry import box

    files = sorted(p for p in files_dir.rglob(pattern) if is_chm_tile(p))
    if not files:
        return []

    dissolved = boundary_gdf.geometry.union_all()
    if dissolved is None or dissolved.is_empty:
        return []

    result = []
    for p in files:
        try:
            with rasterio.open(p) as src:
                if src.crs is not None and boundary_gdf.crs is not None and src.crs != boundary_gdf.crs:
                    bounds = transform_bounds(src.crs, boundary_gdf.crs, *src.bounds)
                else:
                    bounds = tuple(src.bounds)
            if box(*bounds).intersects(dissolved):
                result.append(p)
        except Exception as e:
            logger.warning(f"Could not read bounds of {p}: {e}")
    return result


def sql_ident(name: str) -> str:
    """Backtick-quote a Spark SQL column or table identifier."""
    return "`" + str(name).replace("`", "``") + "`"


def filter_buffer_geometries(
    sedona: SparkSession,
    geo_level: str,
    geo_code: str,
    table_name: str,
    buffer: int | None = None,
    id_col: str = "building_id",
) -> DataFrame:
    """Filter table_name features belonging to the geo_code, optionally buffered.

    Buildings are selected through the `boundaries_buildings_overlay` lookup
    (representative point in the unit), so a building straddling two geo codes
    is processed — and output — by exactly one of them, the same unit Merge
    aggregates it into. Other tables are selected by intersection with the
    `geo_boundary_<geo_code>` view created by get_geometries() or
    get_sub_geo_boundaries(). Registers `geo_<table_name>_<geo_code>` and, when a
    buffer is given, `<table_name>_buffers_<geo_code>` (geometry buffered by
    `buffer` metres plus id_col).
    """
    sfx = view_suffix(geo_code)
    q_geo = sql_ident(geo_level)
    q_table = sql_ident(table_name)
    q_id = sql_ident(id_col)
    if table_name == "buildings":
        query = f"""
        SELECT b.* FROM buildings b
        JOIN boundaries_buildings_overlay o ON b.building_id = o.building_id
        WHERE o.{q_geo} = {sql_str(geo_code)}
        """
    else:
        query = f"""
        SELECT b.* FROM {q_table} b, geo_boundary_{sfx} g
        WHERE ST_Intersects(b.geometry, g.geometry)
        """
    geo_sdf = sedona.sql(query)
    geo_sdf.createOrReplaceTempView(f"geo_{table_name}_{sfx}")

    if buffer is not None:
        geom_expr = f"ST_Buffer(b.geometry, {buffer})" if buffer else "b.geometry"
        geo_buffer_sdf = sedona.sql(
            f"""
            SELECT {geom_expr} AS geometry, b.{q_id}
            FROM geo_{table_name}_{sfx} b
            """
        )
        geo_buffer_sdf.createOrReplaceTempView(f"{table_name}_buffers_{sfx}")
        return geo_buffer_sdf

    return geo_sdf


def get_geometries(sedona: SparkSession, geo_level: str, geo_code: str, dissolve: bool = True) -> DataFrame:
    """Select boundary rows where geo_level = geo_code, optionally dissolved to one geometry.

    Registers the result as the `geo_boundary_<geo_code>` temp view used by
    filter_buffer_geometries().
    """
    query = "ST_Union_Aggr(geometry) AS geometry" if dissolve else "*"
    geo_boundary_sdf = sedona.sql(
        f"""
        SELECT {query}
        FROM boundaries
        WHERE {sql_ident(geo_level)} = {sql_str(geo_code)}
        """
    )
    geo_boundary_sdf.createOrReplaceTempView(f"geo_boundary_{view_suffix(geo_code)}")
    return geo_boundary_sdf


def get_sub_geo_boundaries(
    sedona: SparkSession, geo_level: str, geo_code: str, sub_geo_level: str
) -> DataFrame:
    """Return one dissolved geometry per sub_geo_level unit within geo_level = geo_code.

    Also refreshes the `geo_boundary_<geo_code>` temp view (whole-region
    dissolve) so that filter_buffer_geometries() continues to work correctly.
    """
    sfx = view_suffix(geo_code)
    q_geo = sql_ident(geo_level)
    q_sub = sql_ident(sub_geo_level)
    sdf = sedona.sql(
        f"""
        SELECT {q_sub}, ST_Union_Aggr(geometry) AS geometry
        FROM boundaries
        WHERE {q_geo} = {sql_str(geo_code)}
        GROUP BY {q_sub}
        """
    )
    sdf.createOrReplaceTempView(f"geo_sub_boundaries_{sfx}")

    sedona.sql(
        f"""
        SELECT ST_Union_Aggr(geometry) AS geometry
        FROM boundaries
        WHERE {q_geo} = {sql_str(geo_code)}
        """
    ).createOrReplaceTempView(f"geo_boundary_{sfx}")

    return sdf


def with_parent_code(df, geo_level: str, geo_code, sub_geo_level: str):
    """Record the parent code a module looped over as a column of its per-region output.

    A sub-level code identifies its unit only within its parent: two districts
    that each have a `Ward 01` are ordinary, and a child code alone cannot say
    which one a row belongs to. The module knows — it is processing one parent
    and writing one CSV for it — but until now that knowledge lived only in the
    filename, which `save_csv_as_parquet` discards when it concatenates.

    Inserted first so the key reads parent-then-child, and skipped when the two
    levels are the same (the code is already there) or the column already
    exists.
    """
    if geo_level == sub_geo_level or geo_level in df.columns:
        return df
    out = df.copy()
    out.insert(0, geo_level, geo_code)
    return out


def canonical_building_id(value) -> str | None:
    """One building identifier as the string every verdance output keys it by.

    - Integral numbers lose the decimal tail: a footprints column holding any
      null comes back from pandas as float64, so id `1001` arrives as `1001.0`
      and a plain `str()` writes `"1001"` in one place and `"1001.0"` in
      another. (Same reason as `manifest._code_str`, for the same kind of harm.)
    - Surrounding whitespace is stripped, so `" 1 "` and `"1"` are one building
      rather than two rows that each hold half the measurements.
    - Leading zeros are kept. `"01"` and `"1"` stay *different* buildings:
      Colombian DANE and IGAC codes are fixed-width strings where the zero is
      part of the identifier, and a run that folded them together would merge
      two buildings' measurements into one row.
    - Null, empty, or whitespace-only becomes None — a building with no
      identifier cannot be reported, and saying so is better than inventing the
      id `"nan"` or `""` and joining every such building to every other.
    """
    from decimal import Decimal
    import math
    import numpy as np

    if value is None or value is pd.NA or value is pd.NaT:
        return None
    if isinstance(value, (bool, np.bool_)):
        # bool is an int subclass; True would canonicalise to "1" and collide
        # with a real id. Nothing sane produces it, so it is not a valid id.
        return None
    if isinstance(value, (float, np.floating)):
        f = float(value)
        if not math.isfinite(f):
            return None
        if f.is_integer():
            return str(int(f))
        return str(f)
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        if value == value.to_integral_value():
            return str(int(value))
        return format(value.normalize(), "f")
    if isinstance(value, np.integer):
        return str(int(value))
    text = str(value).strip()
    return text or None


def normalise_building_ids(df, column: str = "building_id"):
    """Return `df` with `column` canonicalised to strings, reporting what that changed.

    Applied once, at parquet-cache build time, so every module reads already
    canonical identifiers and no join anywhere depends on Spark's implicit
    coercion. That coercion was the problem: comparing a numeric `building_id`
    with a string one casts the *string* side to the numeric type, which makes
    `1`, `'1'`, `'01'` and `' 1 '` all the same building; collides past 2^53
    when the numeric side is a double; and, under `spark.sql.ansi.enabled`
    (optional in Spark 3.5, the default in Spark 4.0), aborts the whole job with
    `CAST_INVALID_INPUT` on the first non-numeric id.

    Normalising only the overlay would have been worse than doing nothing: T3
    and T300 stringify their ids with `.astype(str)`, so the two sides would
    disagree in a new way. Hence the cache, before any module reads it, and the
    cache format version that goes with it (`utils.provenance.CACHE_VERSION`).

    Two things are reported rather than silently fixed, because each means the
    footprints cannot be measured per building as they stand: ids that
    canonicalise to nothing, and distinct source values that canonicalise to the
    same string.
    """
    if column not in df.columns:
        return df
    out = df.copy()
    raw = out[column]
    canonical = pd.Series([canonical_building_id(v) for v in raw], index=raw.index, dtype="object")

    lost = int(canonical.isna().sum()) - int(pd.isna(raw).sum())
    if lost > 0:
        logger.warning(
            f"{lost} buildings have a {column} that is blank or unusable; they are treated as having none."
        )

    # A collision created *here* — two different source values becoming one id —
    # is not the same as duplicate ids already in the file, and only this check
    # can see it.
    present = canonical.notna()
    distinct_before = raw[present].astype(str).nunique()
    distinct_after = canonical[present].nunique()
    if distinct_after < distinct_before:
        logger.warning(
            f"Normalising {column} merged {distinct_before - distinct_after} distinct source values into "
            "shared identifiers (whitespace or a decimal tail told them apart). Those buildings' "
            "measurements will be attributed to one row each; fix the identifiers at source."
        )

    out[column] = canonical
    return out


#: Prefix of the identifiers `assign_missing_building_ids` makes up.
DERIVED_ID_PREFIX = "noid_"


def assign_missing_building_ids(gdf: gpd.GeoDataFrame, column: str = "building_id") -> gpd.GeoDataFrame:
    """Give every footprint without an identifier one derived from its geometry.

    A building with no id is still a home. Left null it could not be joined to
    any measurement (SQL `NULL = NULL` is false), and because the overlay keeps
    one row per id, *all* such buildings collapsed into one null row that Merge
    then dropped: they left the output and every denominator together.

    The id is a hash of the footprint, so rebuilding the cache from the same
    file gives the same building the same id whatever order the rows are in.
    Footprints sharing one geometry are told apart by a counter, since a
    repeated id would abort the merge. Applied after `normalise_building_ids`.
    """
    if column not in gdf.columns:
        return gdf
    missing = gdf[column].isna()
    if not missing.any():
        return gdf
    out = gdf.copy()
    digests = pd.Series(
        [hashlib.sha1(g or b"").hexdigest()[:16] for g in out.geometry[missing].normalize().to_wkb()],
        index=out.index[missing],
    )
    repeat = digests.groupby(digests).cumcount()
    ids = DERIVED_ID_PREFIX + digests + repeat.map(lambda n: f"_{n}" if n else "")
    out[column] = out[column].astype("object")
    out.loc[missing, column] = ids
    logger.warning(
        f"{int(missing.sum())} of {len(out)} buildings have no {column}. They are measured like any other, "
        f"under an id derived from their footprint ({DERIVED_ID_PREFIX}...); a weights file cannot match them."
    )
    return out


def save_csv_as_parquet(in_directory: Path, path_pattern: str, out_path: Path) -> pd.DataFrame:
    """Concatenate all CSVs matching path_pattern into a single parquet file."""
    csv_files = list(in_directory.glob(path_pattern))
    dataframes_lst = [pd.read_csv(file) for file in csv_files]
    concatenated_df = pd.concat(dataframes_lst, ignore_index=True)
    concatenated_df.to_parquet(out_path, index=False)
    return concatenated_df


def save_temp_file(
    spark_df: DataFrame,
    output_path: Path,
    coalesce: int = 1,
    file_format: str = "csv",
    return_df: bool = True,
) -> pd.DataFrame | None:
    """
    Saves a Spark DataFrame to a single named file (atomically) and optionally returns a Pandas DataFrame.
    Workaround for Spark writing to a directory instead of a single file.
    """
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output_path.parent) as temp_dir:
        temp_path = Path(temp_dir)
        spark_df.coalesce(coalesce) \
            .write \
            .option("header", "true") \
            .mode("overwrite") \
            .format(file_format) \
            .save(str(temp_path))

        part_files = list(temp_path.glob(f"part-*.{file_format}*"))
        if not part_files:
            raise FileNotFoundError(f"No part file found with format '{file_format}' in {temp_dir}")
        if len(part_files) > 1:
            # moving one part would silently drop the rest; the single-file contract needs coalesce=1
            raise ValueError(
                f"save_temp_file expected one part file but Spark wrote {len(part_files)} "
                f"(coalesce={coalesce}); pass coalesce=1 so no rows are dropped"
            )
        part_files[0].replace(output_path)

    if not return_df:
        return None
    if file_format == "parquet":
        return pd.read_parquet(output_path)
    elif file_format == "csv":
        return pd.read_csv(output_path)
    else:
        raise ValueError(f"Unsupported file format: {file_format}")
