"""Whether a recorded run still backs up a value for one region.

`manifest.ModuleStatus` answers what a module's run *recorded*. That is
necessary but not sufficient for reading an absent row as a measured zero, and
Merge must not treat it as sufficient. Two things stand between the two
questions, and this module answers both:

- **The record can outlive the output.** Nothing in a manifest is tied to the
  files it describes. A CSV deleted to free space, truncated by a full disk, or
  left behind by a re-run that was killed before it rewrote the file, all leave
  a manifest that still says the region finished. Merge would then read the
  absent rows as measured zeros — the silent under-reporting that per-region
  status exists to stop, just moved one level up.
- **Not every absent row means zero.** T3's default `query_method` is `sql`,
  which returns *every* building with `tree_count = 0`; only `rdd` omits
  buildings with no tree in range (4.5% of London, per `t3.count_trees`). So
  under the default an absent building is an identifier or join mismatch, and
  filling it with zero would invent a measurement.
"""

from dataclasses import dataclass
from pathlib import Path

from loguru import logger

from .manifest import BUFFERED_PROCESSES, FAILED, INCOMPLETE, MEASURED, ModuleStatus, _code_str

#: The `query_method` under which T3 legitimately omits zero-tree buildings.
SPARSE_QUERY_METHOD = "rdd"


def region_output_path(output_dir: Path, process: str, geo_code, buffer: int | None = None) -> Path:
    """Path of the per-region CSV a module writes for one geo code.

    Mirrors each module's own `out_path`. The buffered processes are the same
    set that keys their manifests, imported rather than restated so the two
    cannot drift — stating that rule twice is what produced the
    `_manifest_100m.json` regression.

    The code is normalised exactly as `ModuleStatus.status_for` normalises it.
    Interpolating it raw made a float64 `1001.0` look for `T300_1001.0.csv`
    while the module had written `T300_1001.csv`, so a finished region was
    reported as one whose output had gone. Census codes reach here as floats
    whenever the overlay carries numeric codes and any of them is null.
    """
    code = _code_str(geo_code)
    if process in BUFFERED_PROCESSES:
        if buffer is None:
            raise ValueError(f"{process} writes per-buffer outputs, so a buffer is required")
        return Path(output_dir) / f"{process}_{code}_{buffer}m.csv"
    return Path(output_dir) / f"{process}_{code}.csv"


@dataclass(frozen=True)
class RegionEvidence:
    """What a module's run and its outputs together establish for one region."""

    status: str
    #: True only when an absent row for this region is a measurement of zero
    #: rather than a missing observation. Never true on the strength of the
    #: manifest alone.
    may_read_absent_as_zero: bool
    output_path: Path
    #: Why the manifest's verdict was downgraded, for the evidence column.
    reason: str | None = None


def region_evidence(
    status: ModuleStatus, output_dir: Path, process: str, geo_code, buffer: int | None = None
) -> RegionEvidence:
    """Combine a module's recorded status with the output it should have written."""
    path = region_output_path(output_dir, process, geo_code, buffer)
    recorded = status.status_for(geo_code)

    if recorded != MEASURED:
        # A failed or unattempted region is not expected to have an output, so
        # its absence adds nothing to what the manifest already says. The reason
        # still comes from here: every non-measured status should carry one, or
        # the evidence column is blank exactly where a reader needs it most.
        if recorded == FAILED:
            reason = f"{process} recorded this region as failed"
        elif not status.recorded:
            reason = f"{process} has no run manifest, so nothing is known about this region"
        elif geo_code is not None and _code_str(geo_code) in status.attempted:
            reason = f"{process} attempted this region but never recorded an outcome"
        else:
            reason = f"{process} did not attempt this region"
        return RegionEvidence(recorded, False, path, reason)

    if not path.exists():
        reason = "recorded as finished but its output is missing"
        logger.warning(f"{process}: {geo_code} {reason} ({path}) — treating the region as incomplete")
        return RegionEvidence(INCOMPLETE, False, path, reason)

    if path.stat().st_size == 0:
        # Not a row count: a region with no buildings is recorded as failed, so
        # a finished region's file always has at least a header. An empty file
        # is a truncated write, which a header-only file is not.
        reason = "recorded as finished but its output is empty"
        logger.warning(f"{process}: {geo_code} {reason} ({path}) — treating the region as incomplete")
        return RegionEvidence(INCOMPLETE, False, path, reason)

    return RegionEvidence(MEASURED, _absent_means_zero(status, process), path)


def _absent_means_zero(status: ModuleStatus, process: str) -> bool:
    """Whether this module omits rows it measured as zero, rather than writing them.

    Two modules do. Tree_count always does: it counts through
    `utils.sedona_rdd.count_trees_rdd`, whose join is inner-join by
    construction, so a unit containing no tree is absent from its output rather
    than written as a zero — it has no `query_method` alternative that would
    write one. T3 does only when the run recorded that it used the sparse join.

    Every other process returns False: none of them is known to leave out a row
    it measured, so an absent row there is a missing observation and filling it
    would invent one.
    """
    if process == "Tree_count":
        return True
    if process != "T3":
        return False
    if status.query_method is None:
        # A run from before query_method was recorded. It may well have been
        # sparse, but "may well have been" is not grounds for writing a zero.
        return False
    return status.query_method == SPARSE_QUERY_METHOD
