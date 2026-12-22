"""Which inputs each process actually reads.

The loader used to require footprints, parks, entrances and a road network of
every config, whatever the run was for. A study measuring neighbourhood canopy
from a boundary file and a canopy raster had to name four layers it would never
open, and a mistyped path in any of them failed a run that did not need it.

The requirement belongs to the process, not to the file format, so it is
declared here once and checked by both `verdance run` and `verdance validate`.
A missing input is then named with the process that wants it, before Spark
starts, instead of surfacing as a `FileNotFoundError` deep in a module.
"""

from ..config.schema import VerdanceConfig

# One canopy source is enough, and T30 can fall back to tree polygons; the
# per-process lists below name the group, and `_GROUPS` says what satisfies it.
CANOPY_SOURCES = ("chm_tiles_dir", "meta_chm", "canopy_height_ee_path", "trees_dir")

_GROUPS: dict[str, tuple[str, ...]] = {
    "canopy": CANOPY_SOURCES,
    "trees": ("trees_dir",),
}

PROCESS_INPUTS: dict[str, tuple[str, ...]] = {
    "Trees": ("census_boundaries", "trees_dir"),
    "Heights": ("census_boundaries", "buildings"),
    "T3": ("census_boundaries", "buildings", "trees"),
    "T30": ("census_boundaries", "canopy"),
    "T30_buildings": ("census_boundaries", "buildings", "canopy"),
    "T300": ("census_boundaries", "buildings", "parks_sites", "parks_access", "roads"),
    "Tree_count": ("census_boundaries", "trees"),
    "Visibility": ("census_boundaries", "buildings", "trees"),
    "Spectral": ("census_boundaries", "gee_boundaries_asset"),
    "Merge": ("census_boundaries", "buildings"),
}
"""Per process, the config keys it reads. A key naming a group in `_GROUPS` is
satisfied by any one of that group's keys."""


def needs_buildings(process: str) -> bool:
    """Whether `process` reads building footprints at all."""
    return "buildings" in PROCESS_INPUTS.get(process, ("buildings",))


def missing_inputs(cfg: VerdanceConfig, process: str) -> list[str]:
    """The inputs `process` needs and the config does not set, in words.

    Returns an empty list for an unknown process rather than inventing a
    requirement for it: a new module's inputs are declared above, deliberately,
    and a typo in a process name is the CLI's to report.
    """
    missing = []
    for key in PROCESS_INPUTS.get(process, ()):
        if key in _GROUPS:
            if not any(getattr(cfg.data, alt, None) for alt in _GROUPS[key]):
                alternatives = " or ".join(f"data.{alt}" for alt in _GROUPS[key])
                missing.append(f"{alternatives} (a canopy source for {process})" if "canopy" in key
                               else f"{alternatives} (needed by {process})")
        elif key == "gee_boundaries_asset":
            if not cfg.gee_boundaries_asset:
                missing.append(f"gee_boundaries_asset (needed by {process})")
        elif not getattr(cfg.data, key, None):
            missing.append(f"data.{key} (needed by {process})")

    if process == "Trees":
        # Trees segments local CHM tiles or Meta CHM (v1 by default even when
        # data.meta_chm is unset); it never reads canopy_height_ee_path.
        src = cfg.tree_segmentation.source
        if src == "chm_tiles" and not cfg.data.chm_tiles_dir:
            missing.append("data.chm_tiles_dir (needed when tree_segmentation.source is 'chm_tiles')")
    return missing


def require_inputs(cfg: VerdanceConfig, process: str) -> None:
    """Raise with every missing input named, or return quietly."""
    missing = missing_inputs(cfg, process)
    if missing:
        raise ValueError(
            f"{process} cannot run: this config does not set " + "; ".join(missing) + ". "
            "Only data.census_boundaries is required of every study — each process needs its own inputs."
        )
