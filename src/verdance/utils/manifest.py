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
from contextlib import contextmanager
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
from hashlib import sha1
from pathlib import Path

from loguru import logger

try:
    import fcntl
except ImportError:  # pragma: no cover - not POSIX; locking degrades to none
    fcntl = None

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


def _code_str(code) -> str:
    """A geo code as the string Merge will look it up by.

    A census column holding any NaN comes back from pandas as float64 — and
    `dropna()` does not downcast — so a code arrives here as `1001.0` and a
    plain `str()` would write `"1001.0"`. Merge reads codes as strings
    (`"1001"`), so every lookup would miss and report a false unknown for a
    region that ran perfectly. numpy's float64 subclasses float, so this
    catches it too.
    """
    if isinstance(code, float) and code.is_integer():
        return str(int(code))
    return str(code)


def manifest_path(output_dir: Path, variant: str | None = None) -> Path:
    """Path of the manifest for one module output directory and variant.

    Buffered modules (T3, T30_buildings, Visibility) write every buffer's CSVs
    into one directory, so a single `_manifest.json` there is overwritten by
    each successive `--buffer` run: a run that failed a region at 50 m is
    erased by a later run that succeeded at 100 m, and the surviving manifest
    then vouches for the region at *both* buffers. Keying the file by variant
    keeps them independent.
    """
    suffix = f"_{variant}" if variant else ""
    return Path(output_dir) / f"_manifest{suffix}.json"


def _variant_for(extra: dict | None) -> str | None:
    """The variant key implied by a run's `extra` metadata, or None.

    Derived from the recorded buffer rather than passed separately, so the
    filename and the buffer inside the file cannot disagree.
    """
    if not extra:
        return None
    buffer = extra.get("buffer")
    return f"{buffer}m" if buffer is not None else None


@contextmanager
def _manifest_lock(path: Path):
    """Hold an exclusive lock for a read-modify-write of `path`.

    The lock lives in a sibling file, not in the manifest itself: the write
    ends with an atomic rename, which swaps the inode, so a lock taken on the
    manifest would not be seen by the next writer. Atomic rename alone prevents
    a torn file, not a lost update — two concurrent `--geo_code` jobs (a SLURM
    array) can otherwise each read the same manifest and the second rename
    erases the first's recorded failure.
    """
    if fcntl is None:
        yield
        return
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with open(lock_path, "w") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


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
    """Write this run's manifest atomically and log an error if any region failed.

    The file is `_manifest.json`, or `_manifest_<buffer>m.json` when `extra`
    records a buffer, so successive `--buffer` runs into one output directory
    do not overwrite each other (see `manifest_path`).

    When `merge_existing=True` (e.g. a single-`--geo_code` retry), results for
    the attempted codes are merged into the existing manifest rather than
    erasing previously recorded failures for other regions. The merge is
    refused, and the previous file replaced instead, when the earlier run
    recorded a different `process` or `geo_level`: merging results keyed to a
    different geography would mix district and ward codes into one set.
    The read-modify-write is serialised with a lock so concurrent per-region
    jobs cannot lose each other's results.

    Returns the manifest path. Codes are stringified so numeric census codes
    round-trip through JSON unchanged.
    """
    attempted = [_code_str(c) for c in attempted]
    succeeded = [_code_str(c) for c in succeeded]
    failed = [_code_str(c) for c in failed]

    output_dir = Path(output_dir)
    path = manifest_path(output_dir, _variant_for(extra))

    def _merge_with_previous() -> None:
        nonlocal attempted, succeeded, failed
        prev = read_run_manifest(output_dir, _variant_for(extra))
        if not isinstance(prev, dict) or prev.get("process") != process:
            return
        prev_level, new_level = prev.get("geo_level"), (extra or {}).get("geo_level")
        if new_level is not None and prev_level is not None and prev_level != new_level:
            logger.warning(
                f"{path} was written at geo_level={prev_level!r} but this run is {new_level!r} — "
                "replacing it instead of merging, so codes from the two geographies are not mixed."
            )
            return
        new_ok = set(succeeded)
        new_fail = set(failed)
        prev_attempted = [_code_str(c) for c in prev.get("attempted", [])]
        prev_ok = [_code_str(c) for c in prev.get("succeeded", []) if _code_str(c) not in new_fail]
        prev_fail = [_code_str(c) for c in prev.get("failed", []) if _code_str(c) not in new_ok]
        attempted = list(dict.fromkeys(prev_attempted + attempted))
        succeeded = list(dict.fromkeys(prev_ok + succeeded))
        failed = list(dict.fromkeys(prev_fail + failed))

    output_dir.mkdir(parents=True, exist_ok=True)

    # The lock spans the read *and* the write: reading the previous manifest
    # outside it would let a concurrent job's rename land in between, and this
    # run would then write a merge that silently drops the other's result.
    with _manifest_lock(path):
        if merge_existing:
            _merge_with_previous()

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

        tmp = output_dir / f".{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp"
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


def read_run_manifest(output_dir: Path, variant: str | None = None) -> dict | None:
    """The manifest in output_dir for `variant`, or None when absent or unreadable.

    When a variant is asked for and its own file does not exist, an unsuffixed
    `_manifest.json` left by a run from before variant keying is accepted only
    if it records the same buffer. A legacy file written for a different buffer
    answers for the wrong one, which is the bug variant keying exists to fix,
    so it is ignored rather than trusted.
    """
    path = manifest_path(output_dir, variant)
    if not path.exists() and variant is not None:
        legacy = manifest_path(output_dir)
        legacy_data = _load_manifest(legacy) if legacy.exists() else None
        if isinstance(legacy_data, dict):
            buffer = legacy_data.get("buffer")
            if buffer is not None and f"{buffer}m" == variant:
                return legacy_data
            logger.debug(
                f"Ignoring {legacy}: it records buffer={buffer!r}, not the requested {variant!r}"
            )
        return None
    if not path.exists():
        return None
    return _load_manifest(path)


def _load_manifest(path: Path) -> dict | None:
    """Parse one manifest file, or None when it is unreadable or not an object."""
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
        # Every variant, not just the unsuffixed file: a buffered module keeps
        # one manifest per buffer, and a failure at any buffer under-reports.
        for path in sorted(Path(directory).glob("_manifest*.json")):
            manifest = _load_manifest(path)
            if manifest and manifest.get("n_failed"):
                label = f"{name} ({manifest['buffer']}m)" if manifest.get("buffer") is not None else name
                if name not in incomplete:
                    incomplete.append(name)
                logger.warning(
                    f"{label}: {manifest['n_failed']} of {manifest['n_attempted']} regions failed in the last run "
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


def read_module_status(output_dir: Path, variant: str | None = None) -> ModuleStatus:
    """Read one module's manifest into a `ModuleStatus`.

    `variant` selects a buffered module's run (e.g. `"50m"`); without it the
    unsuffixed manifest is read. A manifest that exists but lists no codes
    still counts as recorded: the module ran and attempted nothing, which is a
    fact, unlike a missing file.
    """
    manifest = read_run_manifest(output_dir, variant)
    if manifest is None:
        return UNRECORDED

    path = manifest_path(output_dir, variant)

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


def read_module_statuses(
    module_dirs: dict[str, Path], variants: dict[str, str | None] | None = None
) -> dict[str, ModuleStatus]:
    """`read_module_status` for each named module directory.

    `variants` gives the buffer key to read per module name, for the buffered
    modules whose directory holds one manifest per buffer.
    """
    variants = variants or {}
    return {
        name: read_module_status(directory, variants.get(name))
        for name, directory in module_dirs.items()
    }
