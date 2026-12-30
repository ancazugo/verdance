"""What a result was computed from, so two results can be known to be comparable.

Verdance writes its outputs into one directory and reuses whatever it finds
there. Nothing recorded *what* those files were computed from, so a directory
could accumulate results from different footprints, a different CRS, a changed
boundary file or a changed method parameter, and the merge would consolidate
them into one table with no sign that they do not describe the same city. This
module records that identity and compares it.

Two records are kept, because they answer different questions.

`database/provenance.json` identifies the **parquet input cache**: the cache
format version, the CRS, the geography columns, and a fingerprint of each input
layer (a file's size and modification time, or the query parameters when the
layer comes from OSM, Overture or Open Buildings). Rebuilding the cache from
changed inputs at the same path is the case that silently mixes observations:
the existing per-region CSVs reference the old footprints' identifiers.

Each module's `_manifest.json` carries its own `inputs_key` (a short hash of
that same record) and `params` (the effective parameters that actually change
*that* module's output, CLI overrides included). A retry can then be told apart
from a re-measurement: a retry whose parameters match merges into the manifest
as before, while one whose parameters differ is named, parameter by parameter,
along with the regions still holding the superseded values — which is the list
of what needs re-running.

The existing height-cache fingerprinting (`heights/enrich.py`) is the pattern
this follows: a sorted-JSON sha1, truncated, with the inputs it covers named in
the payload rather than hashed opaquely, so a mismatch can be explained and not
merely detected.
"""

import json
import os
from hashlib import sha1
from pathlib import Path

from loguru import logger

#: Format version of the parquet input cache. Bumped whenever a cache built by
#: an older version cannot be reused as-is, so an existing directory is
#: identified rather than silently mixed with new results.
#:
#: 1 — provenance recording introduced; cache contents unchanged.
#: 2 — `building_id` is normalised at cache-build time (see
#:     `utils.data_processing.normalise_building_ids`). A version-1 cache holds
#:     raw identifiers, whose joins rely on Spark's implicit coercion.
CACHE_VERSION = 2

PROVENANCE_FILENAME = "provenance.json"

#: Parameters that change a module's output, per process. Everything a run
#: passes that is *not* listed here leaves that module's numbers untouched, so
#: including it would make every unrelated flag look like an incompatibility —
#: which is why the whole-config `config_hash` could only ever warn.
PROCESS_PARAMS: dict[str, tuple[str, ...]] = {
    "T3": ("buffer", "tree_area", "tree_height", "query_method"),
    "T30": (
        "low_threshold", "high_threshold", "gee_scale",
        "canopy_source", "canopy_product", "canopy_fraction_max", "canopy_nodata",
    ),
    "T30_buildings": (
        "buffer", "low_threshold", "high_threshold", "gee_scale",
        "canopy_source", "canopy_product", "canopy_fraction_max", "canopy_nodata",
    ),
    "T300": ("max_snap_distance", "fetch_buffer", "park_min_area_ha", "park_function_col", "park_function_value"),
    "Tree_count": (),
    "Visibility": ("buffer", "tree_area", "tree_height"),
    "Spectral": (
        "source", "windows", "imagery_ee_path", "cloud_coverage", "spectral_indexes", "composite",
        "cloud_mask", "cloud_score_band", "cloud_score_threshold", "mask_shadows", "min_observations",
    ),
}


def _key(payload) -> str:
    """Short stable hash of a JSON-serialisable payload (the heights-cache convention)."""
    return sha1(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:10]


def file_fingerprint(path: str | Path) -> dict | None:
    """Size and modification time of one input file, or None when it is not a readable file.

    Size and mtime rather than a content hash: an input footprint file can be
    tens of gigabytes, and hashing it on every run would cost more than the
    analysis. The pair is recorded unhashed so a mismatch can say *which*
    changed — a file whose size is identical but whose timestamp moved is
    usually a copy or a re-download, which is worth distinguishing from an edit
    when a user has to decide whether to rebuild.
    """
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _layer_fingerprint(cfg, source: str | None, extra: dict | None = None) -> dict:
    """Identity of one input layer: its remote query parameters, or its file on disk.

    A layer fetched from OSM, Overture or Open Buildings has no file to stat, so
    the query that produced it stands in for its content. That is weaker — the
    upstream data can change under an unchanged query — but it does catch the
    case this exists for, a user changing the query and reusing the directory.
    """
    from ..config.schema import building_source

    remote = building_source(source)
    if remote is not None:
        return {"kind": remote, "query": dict(extra or {})}
    return {"kind": "file", "path": str(source), **({"file": file_fingerprint(source)} if source else {})}


def input_provenance(cfg) -> dict:
    """What `database/`'s parquet cache was built from, as a comparable record.

    Covers the cache format version, the CRS everything is projected to, the
    geography columns the overlay is keyed by, the context ring width, and a
    fingerprint of every input layer including the column names the layer is
    read through — renaming `columns.building_id` to a different source column
    changes which identifiers the cache holds just as surely as swapping the
    file does.
    """
    from .. import __version__

    col = cfg.columns
    osm = cfg.osm
    return {
        "cache_version": CACHE_VERSION,
        "verdance_version": __version__,
        "crs": cfg.crs,
        "geo_levels": list(col.geo_levels),
        "context_buffer": cfg.context_buffer,
        "layers": {
            "census_boundaries": _layer_fingerprint(cfg, cfg.data.census_boundaries),
            "buildings": {
                **_layer_fingerprint(cfg, cfg.data.buildings, {
                    "building_types": osm.building_types,
                    "confidence_threshold": cfg.open_buildings.confidence_threshold,
                }),
                "columns": {
                    "building_id": col.building_id, "building_layer": col.building_layer,
                    "building_height_col": col.building_height_col,
                    "building_use_col": col.building_use_col, "building_use_value": col.building_use_value,
                },
            },
            "parks_sites": {
                **_layer_fingerprint(cfg, cfg.data.parks_sites, {
                    "park_tags": osm.park_tags, "exclude_private": osm.exclude_private,
                    "fetch_buffer": osm.fetch_buffer, "park_land_use": cfg.overture.park_land_use,
                }),
                "columns": {"park_id": col.park_id},
            },
            "parks_access": {
                **_layer_fingerprint(cfg, cfg.data.parks_access, {"fetch_buffer": osm.fetch_buffer}),
                "columns": {"park_id": col.park_id, "park_access_ref_col": col.park_access_ref_col},
            },
            "roads": {
                **_layer_fingerprint(cfg, cfg.data.roads, {
                    "network_type": osm.network_type, "fetch_buffer": osm.fetch_buffer,
                }),
                "road_nodes": _layer_fingerprint(cfg, cfg.data.road_nodes) if cfg.data.road_nodes else None,
                "columns": {
                    "road_node_id": col.road_node_id, "road_edge_start": col.road_edge_start,
                    "road_edge_end": col.road_edge_end, "road_edge_length": col.road_edge_length,
                    "road_edge_layer": col.road_edge_layer, "road_node_layer": col.road_node_layer,
                },
            },
            **(
                {
                    "weights": {
                        "column": cfg.weights.column,
                        "unit": cfg.weights.unit,
                        "id_column": cfg.weights.id_column,
                        **(
                            {"file": _layer_fingerprint(cfg, cfg.weights.path)}
                            if cfg.weights.path
                            else {}
                        ),
                    }
                }
                if cfg.weights.column
                else {}
            ),
        },
    }


def inputs_key(cfg) -> str:
    """Short hash of `input_provenance`, for stamping a module manifest."""
    return _key(input_provenance(cfg))


def _canopy_source_id(cfg) -> str | None:
    """Identify which canopy source T30 / T30_buildings reads from `cfg`."""
    d = cfg.data
    if d.chm_tiles_dir:
        return f"chm_tiles:{d.chm_tiles_dir}"
    if d.meta_chm:
        return f"meta_chm:{d.meta_chm}"
    if d.canopy_height_ee_path:
        return f"gee:{d.canopy_height_ee_path}"
    if d.trees_dir:
        return f"trees:{d.trees_dir}"
    return None


def module_params(cfg, process: str, run_params: dict) -> dict:
    """The effective parameters that change `process`'s output, from this run's values.

    `run_params` is the run's resolved parameter set (the CLI's or the API's
    arguments after defaults and overrides are applied), so a value the user
    overrode on the command line is what gets recorded — the config file alone
    would not show it. Parameters the process does not read are left out; see
    `PROCESS_PARAMS`.
    """
    names = PROCESS_PARAMS.get(process)
    if names is None:
        return {}
    resolved = dict(run_params)
    if cfg is not None:
        if process in ("T30", "T30_buildings"):
            resolved.setdefault("canopy_source", _canopy_source_id(cfg))
            resolved.setdefault("canopy_product", cfg.data.canopy_product)
            if cfg.data.canopy_product == "fraction":
                resolved.setdefault("canopy_fraction_max", cfg.data.canopy_fraction_max)
            resolved.setdefault("canopy_nodata", cfg.data.canopy_nodata)
        elif process == "T300":
            resolved.setdefault("fetch_buffer", cfg.osm.fetch_buffer)
            resolved.setdefault("park_min_area_ha", cfg.park_min_area_ha)
            resolved.setdefault("park_function_col", cfg.columns.park_function_col)
            resolved.setdefault("park_function_value", cfg.columns.park_function_value)
    return {name: resolved[name] for name in names if name in resolved}


def write_provenance(db_dir: Path, record: dict) -> Path:
    """Write `database/provenance.json` atomically. Returns the path."""
    db_dir = Path(db_dir)
    db_dir.mkdir(parents=True, exist_ok=True)
    path = db_dir / PROVENANCE_FILENAME
    tmp = db_dir / f".{PROVENANCE_FILENAME}.{os.getpid()}.tmp"
    try:
        tmp.write_text(json.dumps(record, indent=2, default=str))
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def read_provenance(db_dir: Path) -> dict | None:
    """The recorded input provenance, or None when absent or unreadable.

    Absent is the ordinary case for a cache built before this existed, and the
    caller treats it as unverifiable rather than as a mismatch — see
    `describe_differences`, which is never reached without a record to compare.
    """
    path = Path(db_dir) / PROVENANCE_FILENAME
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError) as e:
        logger.warning(f"Could not read {path}: {e} — treating the cache as unverifiable")
        return None
    if not isinstance(data, dict):
        logger.warning(f"{path} is not a JSON object — treating the cache as unverifiable")
        return None
    return data


#: Fields that differ without making two results incomparable. The package
#: version is recorded for the audit trail but not compared: upgrading verdance
#: must not invalidate an input cache that took an afternoon to download, and
#: `cache_version` is what speaks for the cache's format. `stamped` is the note
#: an unverified cache carries, not an input.
NON_BLOCKING_FIELDS = frozenset({"verdance_version", "stamped"})


def describe_differences(
    recorded: dict, current: dict, ignore: "frozenset[str] | set[str]" = NON_BLOCKING_FIELDS, _path: str = ""
) -> list[str]:
    """Every field where two provenance records differ, as `field: old -> new` lines.

    Recursive over nested dicts so a changed footprint reads
    `layers.buildings.file.mtime_ns: 1 -> 2` rather than a whole-record dump.
    Reported rather than counted: a user deciding whether to rebuild a cache
    that took an afternoon to download needs to know it was the road network's
    `network_type` and not the footprints.

    `ignore` holds dotted field paths that are recorded but not compared.
    """
    differences: list[str] = []
    for name in sorted(set(recorded) | set(current)):
        field = f"{_path}{name}"
        if field in ignore or name in ignore:
            continue
        old, new = recorded.get(name, None), current.get(name, None)
        if isinstance(old, dict) and isinstance(new, dict):
            differences.extend(describe_differences(old, new, ignore, f"{field}."))
        elif old != new:
            differences.append(f"{field}: {old!r} -> {new!r}")
    return differences


class IncompatibleCacheError(ValueError):
    """The parquet cache in this output directory was built from different inputs.

    Raised rather than warned because the failure it prevents is silent: the
    per-region CSVs already in the directory were measured against the cache as
    it was, so consolidating them with a cache rebuilt from new footprints
    produces one table describing two different cities, and every percentage
    over it is wrong without anything in the output saying so.
    """

    def __init__(self, db_dir: Path, differences: list[str]) -> None:
        self.differences = differences
        listed = "\n  ".join(differences)
        super().__init__(
            f"{db_dir} holds a parquet cache built from different inputs:\n  {listed}\n"
            "Results already in this directory were measured against the cache as it was, so mixing "
            "them with one rebuilt from the current inputs would describe two different cities in one "
            "table. Either run with --rebuild_cache to rebuild the cache (every module then has to be "
            f"re-run), use a fresh --output_dir, or delete {db_dir / PROVENANCE_FILENAME} to accept the "
            "existing cache as it stands."
        )


#: What `check_input_cache` found. `fresh` — no cache existed, so this run built
#: it. `unverified` — a cache was there but predates provenance recording, or its
#: record was unreadable; its contents cannot be checked against the current
#: inputs. `compatible` — the record matches. `incompatible` — it does not, and
#: the differences say how.
FRESH = "fresh"
UNVERIFIED = "unverified"
COMPATIBLE = "compatible"
INCOMPATIBLE = "incompatible"
