"""Per-module run manifests: which geo codes a process attempted, completed, and failed.

A module writes `_manifest.json` beside its CSV outputs after a run. Merge reads
these back and warns loudly when a module left regions unfinished, so a partial
run (e.g. 30 of 200 geo codes failed) is visible instead of silently
consolidating into an under-reporting merged table. The manifest also records
the config hash and timings, giving `--no-overwrite` resumes an auditable record
of what actually completed.
"""

from decimal import Decimal
import errno
import json
import math
import os
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
from hashlib import sha1
from pathlib import Path

import numpy as np
from loguru import logger

from .provenance import describe_differences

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
    region that ran perfectly. Handles numpy floats (`float32`/`float64`),
    `Decimal`, and `np.integer` uniformly.
    """
    if isinstance(code, (float, np.floating)):
        f = float(code)
        if math.isfinite(f) and f.is_integer():
            return str(int(f))
        return str(f)
    if isinstance(code, Decimal):
        if code.is_finite() and code == code.to_integral_value():
            return str(int(code))
        return format(code.normalize(), "f") if code.is_finite() else str(code)
    if isinstance(code, np.integer):
        return str(int(code))
    return str(code)


def stale_regions(prev: dict, retried) -> list[str]:
    """Regions a previous manifest recorded as succeeded that this run did not re-measure.

    After a parameter change, these are exactly the regions whose files on disk
    were measured with the superseded values — the list of what needs
    re-running. A region being retried now is excluded: its result is about to
    be replaced.
    """
    retried = {_code_str(c) for c in retried}
    out = []
    for code in prev.get("succeeded") or []:
        if isinstance(code, (bool, np.bool_)) or not isinstance(code, (str, int, float, np.integer, np.floating, Decimal)):
            continue
        text = _code_str(code)
        if text not in retried:
            out.append(text)
    return sorted(out)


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


#: Processes whose outputs are per-buffer, so their manifests must be too. The
#: CLI and API pass `buffer` in `extra` for every process in their shared loop
#: (it defaults to 100), so the buffer alone cannot say whether a run is
#: buffered — T300 would get a `_manifest_100m.json` it never asked for and
#: would then read back as unrecorded. The process name is what decides.
BUFFERED_PROCESSES = frozenset({"T3", "T30_buildings", "Visibility"})


def _variant_for(process: str, extra: dict | None) -> str | None:
    """The variant key for a run, or None when the process is not buffered.

    Derived from the recorded buffer rather than passed separately, so the
    filename and the buffer inside the file cannot disagree.
    """
    if process not in BUFFERED_PROCESSES or not extra:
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
    # Appended, not truncated: "w" rewrites the file on every acquire, which is
    # needless metadata traffic on NFS and Lustre.
    with open(lock_path, "a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
        except OSError as e:
            # Lustre without `-o flock`, and some NFS mounts, have no locking.
            # Carrying on unlocked matches the old behaviour; saying so means a
            # lost update on such a mount is explicable rather than a mystery.
            if e.errno in (errno.ENOSYS, errno.ENOLCK, errno.EOPNOTSUPP):
                logger.warning(
                    f"No file locking on {lock_path.parent} ({e.strerror}) — concurrent "
                    "per-region retries may lose each other's results in this manifest."
                )
                yield
                return
            raise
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
    path = manifest_path(output_dir, _variant_for(process, extra))
    # Fields the merge discovers; kept separate so the caller's dict is not mutated.
    merged_extra: dict = {}

    def _prev_codes(prev: dict, key: str) -> list[str] | None:
        """Codes from a previous manifest, or None when the field is unusable.

        Iterating the raw value would split a string field character by
        character (`"AB"` -> `["A", "B"]`, inventing regions) and raise
        TypeError on a null one — crashing the run *after* every region had
        already been processed.
        """
        value = prev.get(key)
        if not isinstance(value, (list, tuple)):
            return None
        if any(isinstance(c, bool) or not isinstance(c, (str, int, float)) for c in value):
            return None
        return [_code_str(c) for c in value]

    def _merge_with_previous() -> None:
        nonlocal attempted, succeeded, failed, preserved_config_hash
        prev = read_run_manifest(output_dir, _variant_for(process, extra))
        if not isinstance(prev, dict) or prev.get("process") != process:
            return

        prev_level, new_level = prev.get("geo_level"), (extra or {}).get("geo_level")
        if new_level is not None and prev_level is not None and prev_level != new_level:
            # Raising rather than replacing. Merging would mix codes from two
            # geographies into one set; replacing would delete the record of
            # every region the earlier run covered, to record a single retried
            # one. Refusing loses only this retry's bookkeeping — the outputs
            # are on disk and the run can be repeated at the right level.
            raise ValueError(
                f"{path} records geo_level={prev_level!r}, but this retry ran at {new_level!r}. "
                "Re-run with the matching --geo_level, or move the existing manifest aside; "
                "merging would mix codes from two geographies and replacing would discard the "
                "earlier run's record."
            )

        prev_attempted = _prev_codes(prev, "attempted")
        prev_ok = _prev_codes(prev, "succeeded")
        prev_fail = _prev_codes(prev, "failed")
        if prev_attempted is None or prev_ok is None or prev_fail is None:
            logger.warning(
                f"{path} has unusable code lists — replacing it with this run instead of merging."
            )
            return

        new_extra = extra or {}
        new_ok = set(succeeded)
        new_fail = set(failed)
        remaining_prev_ok = [c for c in prev_ok if c not in new_ok and c not in new_fail]
        prev_stale_raw = prev.get("regions_needing_rerun")
        prev_stale = [_code_str(c) for c in prev_stale_raw] if isinstance(prev_stale_raw, list) else []

        # Preserve per-region observed_dates across Spectral retries instead of overwriting them.
        prev_dates = prev.get("observed_dates")
        new_dates = new_extra.get("observed_dates")
        if isinstance(prev_dates, dict) or isinstance(new_dates, dict):
            merged_dates = dict(prev_dates) if isinstance(prev_dates, dict) else {}
            if isinstance(new_dates, dict):
                merged_dates.update(new_dates)
            merged_extra["observed_dates"] = merged_dates

        # If this retry produced no successful outputs while prior regions remain
        # on disk, nothing on disk reflects the retry's params/inputs/query_method.
        # Keep the previous manifest's provenance fields intact so a later retry
        # still sees what the surviving outputs were actually measured with.
        if not new_ok and remaining_prev_ok:
            if prev.get("config_hash") is not None:
                preserved_config_hash = prev.get("config_hash")
            for k in (
                "params", "inputs_key", "query_method",
                "superseded_params", "superseded_inputs_key", "superseded_config_hash",
            ):
                if k in prev:
                    merged_extra[k] = prev[k]
            still_stale = [c for c in prev_stale if c in set(remaining_prev_ok)]
            if still_stale:
                merged_extra["regions_needing_rerun"] = still_stale
            attempted = list(dict.fromkeys(prev_attempted + attempted))
            succeeded = list(dict.fromkeys([c for c in prev_ok if c not in new_fail] + succeeded))
            failed = list(dict.fromkeys([c for c in prev_fail if c not in new_ok] + failed))
            return

        prev_hash, new_hash = prev.get("config_hash"), (config_hash(cfg) if cfg is not None else None)
        if prev_hash and new_hash and prev_hash != new_hash:
            # Recorded, not warned about. `config_hash` covers the whole config,
            # so it changes when any unrelated setting does; the parameters that
            # actually decide this module's numbers are compared below.
            merged_extra["superseded_config_hash"] = prev_hash

        # The scoped checks: did this retry measure the same thing the regions
        # already in the manifest were measured with?
        stale_now: list[str] = []
        prev_inputs, new_inputs = prev.get("inputs_key"), new_extra.get("inputs_key")
        if prev_inputs and new_inputs and prev_inputs != new_inputs:
            stale_now = stale_regions(prev, succeeded)
            logger.warning(
                f"{path} records inputs_key={prev_inputs} but this retry ran against {new_inputs} — the "
                "parquet input cache was rebuilt in between, so the regions already in this manifest "
                f"were measured against different inputs. Re-run them: {stale_now}"
            )
            merged_extra["superseded_inputs_key"] = prev_inputs

        prev_params, new_params = prev.get("params"), new_extra.get("params")
        if isinstance(prev_params, dict) and isinstance(new_params, dict):
            changed = describe_differences(prev_params, new_params)
            if changed:
                stale_now = stale_regions(prev, succeeded)
                logger.warning(
                    f"{path}: this retry changed {process}'s effective parameters —\n  "
                    + "\n  ".join(changed)
                    + f"\nThe {len(stale_now)} region(s) already recorded were measured with the previous "
                    f"values and need re-running: {stale_now}"
                )
                merged_extra["superseded_params"] = prev_params

        if stale_now:
            merged_extra["regions_needing_rerun"] = stale_now
        elif prev_stale:
            # Carry forward any still-stale regions from an earlier parameter/cache
            # change until every one of them has been re-run (or failed).
            still_stale = [c for c in prev_stale if c not in new_ok and c not in new_fail]
            if still_stale:
                merged_extra["regions_needing_rerun"] = still_stale
                for k in ("superseded_params", "superseded_inputs_key", "superseded_config_hash"):
                    if k in prev and k not in merged_extra:
                        merged_extra[k] = prev[k]

        # Never let a single-region `rdd` retry retroactively stamp `"rdd"` over
        # surviving regions that ran with `"sql"` (which would falsely license
        # Merge to zero-fill absent buildings in those `sql` regions).
        prev_qm, new_qm = prev.get("query_method"), new_extra.get("query_method")
        if remaining_prev_ok and prev_qm and new_qm and prev_qm != new_qm:
            logger.warning(
                f"{path}: regions in this manifest were run with different query_methods "
                f"({prev_qm!r} vs {new_qm!r}); recording query_method='mixed' so absent rows "
                "are not zero-filled across regions that ran under another join."
            )
            merged_extra["query_method"] = "mixed"
        elif remaining_prev_ok and prev_qm == "mixed" and merged_extra.get("regions_needing_rerun"):
            merged_extra["query_method"] = "mixed"

        attempted = list(dict.fromkeys(prev_attempted + attempted))
        succeeded = list(dict.fromkeys([c for c in prev_ok if c not in new_fail] + succeeded))
        failed = list(dict.fromkeys([c for c in prev_fail if c not in new_ok] + failed))

    output_dir.mkdir(parents=True, exist_ok=True)
    preserved_config_hash = None

    # The lock spans the read *and* the write: reading the previous manifest
    # outside it would let a concurrent job's rename land in between, and this
    # run would then write a merge that silently drops the other's result.
    with _manifest_lock(path):
        if merge_existing:
            _merge_with_previous()

        manifest = {
            "process": process,
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "config_hash": preserved_config_hash if preserved_config_hash is not None else (
                config_hash(cfg) if cfg is not None else None
            ),
            "n_attempted": len(attempted),
            "n_succeeded": len(succeeded),
            "n_failed": len(failed),
            "attempted": attempted,
            "succeeded": succeeded,
            "failed": failed,
        }
        if duration_s is not None:
            manifest["duration_s"] = round(duration_s, 2)
        core_keys = set(manifest)
        for source in (extra or {}, merged_extra):
            # Never let extra/merged metadata clobber core manifest fields,
            # while allowing merged_extra to override extra (e.g. preserving
            # previous params on a failed retry or marking query_method='mixed').
            for k, v in source.items():
                if k not in core_keys:
                    manifest[k] = v

        tmp = output_dir / f".{path.stem}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            tmp.write_text(json.dumps(manifest, indent=2))
            tmp.replace(path)
        finally:
            if tmp.exists():
                tmp.unlink(missing_ok=True)

        _supersede_legacy(output_dir, path, manifest.get("buffer"))

    if failed:
        logger.error(f"{process}: {len(failed)}/{len(attempted)} regions FAILED: {failed} (see {path})")
    else:
        logger.info(f"{process}: {len(succeeded)}/{len(attempted)} regions succeeded (manifest: {path.name})")
    return path


def _supersede_legacy(output_dir: Path, written: Path, buffer) -> None:
    """Remove an unsuffixed manifest that the freshly written variant replaces.

    A pre-variant `_manifest.json` recording the same buffer describes the same
    run. Left in place it is read a second time by `warn_on_incomplete_runs`,
    which then reports a region as failed forever even after a retry fixed it.
    Only removed when it names the same buffer, so a legacy file for a different
    buffer — the one case where it still carries unique information — survives.
    """
    legacy = manifest_path(output_dir)
    if written == legacy or buffer is None or not legacy.exists():
        return
    data = _load_manifest(legacy)
    if isinstance(data, dict) and data.get("buffer") == buffer:
        legacy.unlink(missing_ok=True)
        logger.debug(f"Removed {legacy}, superseded by {written.name}")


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
    #: The geography the codes belong to. Modules can run at different levels
    #: (T3 at a region, Merge aggregating at LSOA), so a consumer needs this to
    #: know which overlay column to look a code up by — the codes alone do not
    #: say what they are codes *of*.
    geo_level: str | None = None
    #: T3's join strategy. `sql` returns every building with `tree_count = 0`;
    #: only `rdd` omits buildings with no tree in range. So this decides whether
    #: an absent building in a finished region is a sparse zero or a bug.
    query_method: str | None = None
    #: Config fingerprint of the run, for comparability checks (plan item 2).
    config_hash: str | None = None
    #: Hash of the parquet input cache's provenance record as it stood when this
    #: module ran. Two modules sharing it measured the same footprints,
    #: boundaries, CRS and cache format; differing, they did not. `None` for a
    #: manifest written before provenance recording — unverifiable, not matching.
    inputs_key: str | None = None
    #: The effective parameters that decide this module's output (CLI overrides
    #: included), as `provenance.module_params` scoped them. `None` for a
    #: manifest written before they were recorded.
    params: dict | None = None
    #: When the observations behind a remotely-sensed module's numbers were
    #: actually taken, per region. A requested window is not the dates that came
    #: back — a season can be half missing and the average still look seasonal —
    #: so the outcome is recorded beside the parameters rather than inside them.
    observed_dates: dict | None = None

    def status_for(self, geo_code) -> str:
        """`MEASURED`, `FAILED` or `INCOMPLETE` for one geo code.

        `MEASURED` means only that the region finished — whether a particular
        building then has a value is a separate question, and the caller
        resolves an absent value on a finished region into a true zero or an
        `UNREACHABLE`.
        """
        if not self.recorded:
            return INCOMPLETE
        # Normalised exactly as the writer normalised it, or a float64 1001.0
        # would look up "1001.0" against a stored "1001" and miss.
        code = _code_str(geo_code)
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
            # Missing or null, not empty. write_run_manifest always writes all
            # three keys as lists, so their absence means a foreign or truncated
            # file. Treating it as an empty set failed *open* for `failed`: the
            # codes stayed in `succeeded` and a failed region read as MEASURED.
            logger.warning(f"Manifest {path} is missing '{key}' — distrusting the whole file")
            return None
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
            # json.loads accepts NaN and Infinity by default, and neither can
            # name a region.
            if isinstance(code, float) and not math.isfinite(code):
                logger.warning(f"Manifest {path} has a non-finite entry in '{key}' ({code!r}) — distrusting the whole file")
                return None
            out.add(_code_str(code))
        return frozenset(out)

    parsed = {key: codes(key) for key in ("succeeded", "failed", "attempted")}
    if any(value is None for value in parsed.values()):
        return UNRECORDED

    succeeded, failed, attempted = parsed["succeeded"], parsed["failed"], parsed["attempted"]

    # The counts are written from the same lists, so a disagreement means the
    # file was truncated or hand-edited. Cheap integrity check, and the only
    # signal that a list lost entries rather than being the wrong type.
    for count_key, list_key in (("n_succeeded", "succeeded"), ("n_failed", "failed"), ("n_attempted", "attempted")):
        if count_key not in manifest or manifest[count_key] is None:
            continue
        expected = manifest[count_key]
        # Against the raw list, not the deduplicated set: a manifest holding a
        # duplicate code is odd but not corrupt, and must not distrust itself.
        actual = len(manifest.get(list_key) or [])
        if isinstance(expected, bool) or not isinstance(expected, int):
            logger.warning(
                f"Manifest {path} has a non-integer {count_key} ({expected!r}) — distrusting the whole file"
            )
            return UNRECORDED
        if expected != actual:
            logger.warning(
                f"Manifest {path} says {count_key}={expected} but '{list_key}' holds {actual} — distrusting the whole file"
            )
            return UNRECORDED

    attempted = attempted | succeeded | failed
    # A code in both lists is contradictory; treat it as failed, the safer read.
    succeeded -= failed

    def text(key: str) -> str | None:
        value = manifest.get(key)
        return value if isinstance(value, str) else None

    recorded_params = manifest.get("params")
    recorded_dates = manifest.get("observed_dates")
    return ModuleStatus(
        succeeded, failed, attempted, recorded=True,
        geo_level=text("geo_level"),
        query_method=text("query_method"),
        config_hash=text("config_hash"),
        inputs_key=text("inputs_key"),
        params=recorded_params if isinstance(recorded_params, dict) else None,
        observed_dates=recorded_dates if isinstance(recorded_dates, dict) else None,
    )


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
