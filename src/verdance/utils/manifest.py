"""Per-module run manifests: which geo codes a process attempted, completed, and failed.

A module writes `_manifest.json` beside its CSV outputs after a run. Merge reads
these back and warns loudly when a module left regions unfinished, so a partial
run (e.g. 30 of 200 geo codes failed) is visible instead of silently
consolidating into an under-reporting merged table. The manifest also records
the config hash and timings, giving `--no-overwrite` resumes an auditable record
of what actually completed.
"""

import json
import os
import threading
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
from hashlib import sha1
from pathlib import Path

from loguru import logger

# Processing status of one criterion for one building or unit. `measured` is the
# only value that may be read as an observation; the other three say why there is
# no observation, so a reader never mistakes an unknown for a zero.
MEASURED = "measured"
UNREACHABLE = "unreachable"
INCOMPLETE = "incomplete"
FAILED = "failed"

STATUSES = (MEASURED, UNREACHABLE, INCOMPLETE, FAILED)


def config_hash(cfg) -> str:
    """Short stable hash of the resolved config, tying a manifest to the run that produced it."""
    try:
        payload = asdict(cfg) if is_dataclass(cfg) else cfg
        blob = json.dumps(payload, sort_keys=True, default=str)
    except TypeError:
        blob = repr(cfg)
    return sha1(blob.encode()).hexdigest()[:10]


def write_run_manifest(
    output_dir: Path,
    process: str,
    attempted,
    succeeded,
    failed,
    *,
    cfg=None,
    duration_s: float | None = None,
    extra: dict | None = None,
    merge_existing: bool = False,
) -> Path:
    """Write `<output_dir>/_manifest.json` atomically and log an error if any region failed.

    When `merge_existing=True` (e.g. a single-`--geo_code` retry), results for
    the attempted codes are merged into the existing manifest rather than
    erasing previously recorded failures for other regions.

    Returns the manifest path. Codes are stringified so numeric census codes
    round-trip through JSON unchanged.
    """
    attempted = [str(c) for c in attempted]
    succeeded = [str(c) for c in succeeded]
    failed = [str(c) for c in failed]

    output_dir = Path(output_dir)
    if merge_existing:
        prev = read_run_manifest(output_dir)
        if isinstance(prev, dict) and prev.get("process") == process:
            new_ok = set(succeeded)
            new_fail = set(failed)
            prev_attempted = [str(c) for c in prev.get("attempted", [])]
            prev_ok = [str(c) for c in prev.get("succeeded", []) if str(c) not in new_fail]
            prev_fail = [str(c) for c in prev.get("failed", []) if str(c) not in new_ok]
            attempted = list(dict.fromkeys(prev_attempted + attempted))
            succeeded = list(dict.fromkeys(prev_ok + succeeded))
            failed = list(dict.fromkeys(prev_fail + failed))

    manifest = {
        "process": process,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "config_hash": config_hash(cfg) if cfg is not None else None,
        "n_attempted": len(attempted),
        "n_succeeded": len(succeeded),
        "n_failed": len(failed),
        "attempted": attempted,
        "succeeded": succeeded,
        "failed": failed,
    }
    if duration_s is not None:
        manifest["duration_s"] = round(duration_s, 2)
    if extra:
        # Never let extra metadata clobber core manifest fields
        for k, v in extra.items():
            if k not in manifest:
                manifest[k] = v

    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / "_manifest.json"
    tmp = output_dir / f"._manifest.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        tmp.write_text(json.dumps(manifest, indent=2))
        tmp.replace(path)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)

    if failed:
        logger.error(f"{process}: {len(failed)}/{len(attempted)} regions FAILED: {failed} (see {path})")
    else:
        logger.info(f"{process}: {len(succeeded)}/{len(attempted)} regions succeeded (manifest: {path.name})")
    return path


def read_run_manifest(output_dir: Path) -> dict | None:
    """The `_manifest.json` in output_dir, or None when it is absent or unreadable."""
    path = Path(output_dir) / "_manifest.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict):
            logger.warning(f"Manifest {path} is not a JSON object — ignoring")
            return None
        return data
    except (json.JSONDecodeError, OSError) as e:
        logger.warning(f"Could not read manifest {path}: {e}")
        return None


def warn_on_incomplete_runs(base_dir: Path, module_dirs: dict[str, Path]) -> list[str]:
    """Warn for each module whose manifest records failed regions. Returns modules with failures.

    `module_dirs` maps a display name to the directory holding that module's
    outputs (and manifest). Modules with no manifest (run before manifests
    existed, or never run) are skipped silently — the merge already reports
    missing outputs separately.
    """
    incomplete = []
    for name, directory in module_dirs.items():
        manifest = read_run_manifest(directory)
        if manifest and manifest.get("n_failed"):
            incomplete.append(name)
            logger.warning(
                f"{name}: {manifest['n_failed']} of {manifest['n_attempted']} regions failed in the last run "
                f"({manifest.get('failed')}) — the merged table will under-report them. "
                "Re-run that module before trusting the output."
            )
    return incomplete


@dataclass(frozen=True)
class ModuleStatus:
    """What a module's last run did to each geo code, as its manifest recorded it.

    `recorded` is False when no manifest was found at all — a module that ran
    before manifests existed, or never ran. That is deliberately not the same as
    an empty manifest: without a record we cannot claim a region completed, so
    every code reads as `INCOMPLETE` and nothing is zero-filled on its behalf.
    """

    succeeded: frozenset[str]
    failed: frozenset[str]
    attempted: frozenset[str]
    recorded: bool

    def status_for(self, geo_code) -> str:
        """`MEASURED`, `FAILED` or `INCOMPLETE` for one geo code.

        `MEASURED` means only that the region finished — whether a particular
        building then has a value is a separate question, and the caller
        resolves an absent value on a finished region into a true zero or an
        `UNREACHABLE`.
        """
        if not self.recorded:
            return INCOMPLETE
        code = str(geo_code)
        if code in self.failed:
            return FAILED
        if code in self.succeeded:
            return MEASURED
        # Listed as attempted but in neither result list. The writer cannot
        # currently produce this: it records attempts only after the whole
        # region loop finishes, so a killed run leaves the *previous* manifest
        # in place rather than a half-written one. Handled anyway, because a
        # hand-edited or future incrementally-written manifest can show it.
        return INCOMPLETE

    def completed(self, geo_code) -> bool:
        """True when this region's last recorded run finished.

        Necessary but *not* sufficient for reading an absent value as a real
        zero, and callers must not use it alone for that. Three things it does
        not establish:

        - **Which outputs exist.** Nothing here corroborates the manifest
          against the files it describes, so a deleted or truncated CSV in a
          finished region still reads as finished.
        - **Whether absent rows are meaningful.** T3's default `query_method`
          is `sql`, which returns every building with `tree_count = 0`; only
          the `rdd` path omits buildings with no tree in range. So in the
          default mode an absent building is an ID or join mismatch, not a
          measured zero. This type does not record `query_method`.
        - **Coverage.** A region can finish with most of its canopy raster as
          nodata, or with crowns of unknown height, and still be recorded as
          succeeded.
        """
        return self.status_for(geo_code) == MEASURED


#: A module whose manifest is missing entirely — nothing is known, nothing is filled.
UNRECORDED = ModuleStatus(frozenset(), frozenset(), frozenset(), recorded=False)


def read_module_status(output_dir: Path) -> ModuleStatus:
    """Read one module's manifest into a `ModuleStatus`.

    A manifest that exists but lists no codes still counts as recorded: the
    module ran and attempted nothing, which is a fact, unlike a missing file.
    """
    manifest = read_run_manifest(output_dir)
    if manifest is None:
        return UNRECORDED

    path = Path(output_dir) / "_manifest.json"

    def codes(key: str) -> frozenset[str] | None:
        """The codes under `key`, or None when the field is unusable.

        None propagates to UNRECORDED rather than to an empty set. Returning an
        empty set here would fail *open* for `failed`: the codes would stay in
        `succeeded`, so a region that failed would read as MEASURED and license
        zero-filling. A manifest we cannot parse has to prove nothing at all.
        """
        value = manifest.get(key)
        if value is None:
            return frozenset()
        if not isinstance(value, (list, tuple, set)):
            logger.warning(f"Manifest {path} has a non-list '{key}' ({type(value).__name__}) — distrusting the whole file")
            return None
        out = set()
        for code in value:
            # bool is an int subclass, and a dict/list code means a different
            # schema than the one this reads.
            if isinstance(code, bool) or not isinstance(code, (str, int, float)):
                logger.warning(f"Manifest {path} has a non-scalar entry in '{key}' ({code!r}) — distrusting the whole file")
                return None
            out.add(str(code))
        return frozenset(out)

    parsed = {key: codes(key) for key in ("succeeded", "failed", "attempted")}
    if any(value is None for value in parsed.values()):
        return UNRECORDED

    succeeded, failed, attempted = parsed["succeeded"], parsed["failed"], parsed["attempted"]

    # The counts are written from the same lists, so a disagreement means the
    # file was truncated or hand-edited. Cheap integrity check, and the only
    # signal that a list lost entries rather than being the wrong type.
    for count_key, list_key in (("n_succeeded", "succeeded"), ("n_failed", "failed"), ("n_attempted", "attempted")):
        expected = manifest.get(count_key)
        # Against the raw list, not the deduplicated set: a manifest holding a
        # duplicate code is odd but not corrupt, and must not distrust itself.
        actual = len(manifest.get(list_key) or [])
        if isinstance(expected, int) and not isinstance(expected, bool) and expected != actual:
            logger.warning(
                f"Manifest {path} says {count_key}={expected} but '{list_key}' holds {actual} — distrusting the whole file"
            )
            return UNRECORDED

    attempted = attempted | succeeded | failed
    # A code in both lists is contradictory; treat it as failed, the safer read.
    succeeded -= failed
    return ModuleStatus(succeeded, failed, attempted, recorded=True)


def read_module_statuses(module_dirs: dict[str, Path]) -> dict[str, ModuleStatus]:
    """`read_module_status` for each named module directory."""
    return {name: read_module_status(directory) for name, directory in module_dirs.items()}
