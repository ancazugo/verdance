"""Every step a config supports, in order, with one command (`verdance run-all`).

Each step is its own `verdance run` process, so one that fails or runs out of
memory cannot take the others down. `<base_dir>/logs/run_all.json` records what
finished and under which settings; the next run reuses those steps and measures
the rest again.
"""

import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from .config.requirements import missing_inputs
from .config.schema import VerdanceConfig, is_open_buildings
from .dggs import parse_grid
from .optional.spectral_settings import SpectralSettings, resolve
from .utils import provenance
from .utils.manifest import BUFFERED_PROCESSES, manifest_path, read_module_status
from .utils.run_status import region_output_path

RECORD = "run_all.json"
UNRECORDED = (
    "There are results here but no record of a full run, so everything is measured again and replaces them, "
    "including segmented trees and a Merge made with other rule options."
)
GEE_HEIGHT_SOURCES = frozenset({"gba", "utglobus", "open_buildings_temporal", "ghs_built_h"})
# Settings that no census-unit result depends on: labels, and grids, which each grid step names itself
_COSMETIC = ("study_area_name", "grids", "dggs", "dggs_resolution", "h3_resolution")
_TREE_FILES = ("*.gpkg", "*.parquet", "*.geoparquet")


@dataclass(frozen=True)
class Step:
    """One `verdance run`: `after` names the steps whose results it reads, `skip` says why it cannot run."""

    name: str
    process: str
    args: tuple[str, ...]
    after: tuple[str, ...]
    skip: str | None = None

    def option(self, flag: str) -> str | None:
        """The value this step passes for `flag`, if it does."""
        return self.args[self.args.index(flag) + 1] if flag in self.args else None

    @property
    def grid(self) -> tuple[str, int] | None:
        """The grid system and resolution, or None for census units."""
        system = self.option("--dggs")
        return None if system in (None, "none") else (system, int(self.option("--dggs_resolution")))


def _canopy_from_trees(cfg: VerdanceConfig) -> bool:
    return str(provenance._canopy_source_id(cfg)).startswith("trees:")


def _tree_files(trees_dir: str | None) -> list[Path]:
    path = Path(trees_dir) if trees_dir else None
    if path is None or not path.exists():
        return []
    return [path] if path.is_file() else sorted(p for pattern in _TREE_FILES for p in path.glob(pattern))


def _records(cfg: VerdanceConfig) -> dict:
    try:
        records = json.loads((Path(cfg.output.base_dir) / "logs" / RECORD).read_text())
    except (OSError, ValueError):
        return {}
    return records if isinstance(records, dict) else {}


def _holds_other_trees(cfg: VerdanceConfig) -> bool:
    """Whether data.trees_dir holds tree files the Trees step did not write.

    Trees writes its manifest last, so a run stopped halfway leaves only its
    files; the record of having started there is what claims them.
    """
    files = _tree_files(cfg.data.trees_dir)
    if not files:
        return False
    if any(not f.name.startswith("trees_") for f in files) or Path(cfg.data.trees_dir).is_file():
        return True
    started_here = _records(cfg).get("Trees", {}).get("started_in") == str(cfg.data.trees_dir)
    return not started_here and not manifest_path(Path(cfg.data.trees_dir)).exists()


def _earth_engine_need(cfg: VerdanceConfig, process: str, spectral_source: str) -> str | None:
    """What `process` would read from Earth Engine under this config, or None."""
    from .terrain import DEM_SOURCES

    if process == "Trees":
        return None
    if process == "Spectral":
        return "spectral.source earth_engine" if spectral_source == "earth_engine" else None
    if is_open_buildings(cfg.data.buildings):
        return "data.buildings: open_buildings"
    if process in ("T30", "T30_buildings") and str(provenance._canopy_source_id(cfg)).startswith("gee:"):
        return "data.canopy_height_ee_path"
    if process in ("Heights", "Visibility"):
        if remote := sorted({s.source for s in cfg.heights.sources} & GEE_HEIGHT_SOURCES):
            return f"heights.sources {', '.join(remote)}"
    if process == "Visibility" and (cfg.terrain.source or "").strip().lower() in DEM_SOURCES:
        return f"terrain.source {cfg.terrain.source}"
    return None


def _why_unsupported(cfg: VerdanceConfig, process: str, spectral_source: str) -> str | None:
    from .utils.constants import get_gee_project_name

    if missing := missing_inputs(cfg, process):
        return "the config does not set " + "; ".join(missing)
    if process == "Spectral" and spectral_source == "earth_engine" and not cfg.gee_boundaries_asset:
        return "the config does not set gee_boundaries_asset, which Spectral needs with Earth Engine"
    need = _earth_engine_need(cfg, process, spectral_source)
    if need and not (cfg.gee_project or get_gee_project_name()):
        return f"{need} needs Google Earth Engine, and gee_project is not set"
    if process == "Trees" and _holds_other_trees(cfg):
        return f"data.trees_dir already holds tree files ({cfg.data.trees_dir}), and they are used as they are"
    return None


def plan_steps(
    cfg: VerdanceConfig,
    *,
    buffers: tuple[int, ...] = (50, 100),
    rule_t3_buffer: int = 50,
    rule_t30_buffer: int | None = None,
    rule_t3_metric: str = "proximity",
    rule_distance: str = "euclidean",
    grids: list[str] | None = None,
    spectral: SpectralSettings | None = None,
    spectral_args: tuple[str, ...] = (),
    geo_level: str | None = None,
    n_workers: int = 1,
) -> list[Step]:
    """The steps of a full run in order, census units first and then each grid.

    `grids` defaults to the config's, with any grid the config names with
    `dggs` added. `spectral` is what the config and `spectral_args` together
    come to. Raises ValueError for options that cannot produce the rule.
    """
    spectral_source = (spectral or resolve(cfg.spectral)).source
    buffers = tuple(dict.fromkeys(buffers))
    if not buffers or min(buffers) < 0:
        raise ValueError(f"buffers must be one or more distances >= 0, got {list(buffers)}")
    for name, value in (("rule_t3_buffer", rule_t3_buffer), ("rule_t30_buffer", rule_t30_buffer)):
        if value is not None and value not in buffers:
            raise ValueError(f"{name} {value} must be one of the buffers measured, {list(buffers)}")
    if geo_level and geo_level not in cfg.columns.geo_levels:
        raise ValueError(f"geo_level '{geo_level}' is not in columns.geo_levels: {cfg.columns.geo_levels}")
    for name, value, known in (
        ("rule_t3_metric", rule_t3_metric, ("proximity", "visibility")), ("rule_distance", rule_distance, ("euclidean", "network")),
    ):
        if value not in known:
            raise ValueError(f"{name} must be {' or '.join(known)}, got {value!r}")
    if grids is None:
        grids = [*cfg.grids, *([f"{cfg.dggs}_{cfg.dggs_resolution}"] if cfg.dggs else [])]

    steps: dict[str, Step] = {}

    def add(process, *args, after=(), grid=None, buffer=None, suffix="", skip=None):
        name = process + (f"_{buffer}m" if buffer is not None else "") + suffix
        level = ("--geo_level", geo_level) if geo_level and process not in ("Merge", "Heights") else ()
        cells = ("--dggs", grid[0], "--dggs_resolution", str(grid[1])) if grid else ("--dggs", "none")
        distance = ("--buffer", str(buffer)) if buffer is not None else ()
        steps[name] = Step(name, process, ("-p", process, *level, *distance, *cells, *args), tuple(after),
                           skip or _why_unsupported(cfg, process, spectral_source))
        return name

    canopy_after = ("Trees",) if _canopy_from_trees(cfg) else ()
    add("Trees", *(("--parallel", "--n_workers", str(n_workers)) if n_workers > 1 else ()))
    add("Heights")
    per_building = [add("T300")]
    per_building += [add("T3", buffer=b, after=("Trees",)) for b in buffers]
    per_building += [add("T30_buildings", buffer=b, after=canopy_after) for b in buffers]

    def unit_steps(grid=None, suffix=""):
        """The steps measured per unit: once for the census units and once per grid."""
        add("T30", after=canopy_after, grid=grid, suffix=suffix)
        add("Tree_count", after=("Trees",), grid=grid, suffix=suffix)
        if grid:  # cells are measured from the raster the census step saves
            add("Spectral", after=("Spectral",), grid=grid, suffix=suffix, skip="Spectral is skipped" if steps["Spectral"].skip else None)
        else:
            add("Spectral", *spectral_args)
        return [f"{process}{suffix}" for process in ("T30", "Tree_count", "Spectral")]

    def merge(units, grid=None, suffix=""):
        reads = [*per_building, *units]
        # Visibility, Spectral and canopy around buildings are optional in Merge; the rest are not
        needed = {"T300", "T3", "T30", "Tree_count"} | ({"Visibility"} if rule_t3_metric == "visibility" else set())
        absent = [s for s in reads if steps[s].skip and steps[s].process in needed]
        add("Merge", *(a for b in buffers for a in ("--t3_buffers", str(b))), "--rule_t3_buffer", str(rule_t3_buffer),
            "--rule_t3_metric", rule_t3_metric, "--rule_distance", rule_distance,
            *(("--rule_t30_buffer", str(rule_t30_buffer)) if rule_t30_buffer is not None else ()),
            after=reads, grid=grid, suffix=suffix, skip=f"it needs {', '.join(absent)}, skipped" if absent else None)

    units = unit_steps()
    per_building += [add("Visibility", buffer=b, after=("Trees", "Heights")) for b in buffers]
    merge(units)
    for name in dict.fromkeys(grids):
        grid, suffix = parse_grid(name), f"_{name}"
        merge(unit_steps(grid, suffix), grid, suffix)
    return list(steps.values())


def _listing(files: list[Path]) -> list:
    return [(str(f), provenance.file_fingerprint(f)) for f in files]


class _Finished:
    """Decides which recorded steps still stand."""

    def __init__(self, cfg: VerdanceConfig, steps: list[Step]):
        from . import __version__

        self.cfg, self.records = cfg, _records(cfg)
        self.active = {s.name for s in steps if not s.skip}
        settings = asdict(cfg)
        for name in _COSMETIC:
            settings.pop(name, None)
        for name in ("geo_level_labels", "geo_level_names"):
            settings["columns"].pop(name, None)
        # read by the Spectral step alone, so another satellite filter does not repeat the rest
        self._satellite = [settings.pop("spectral"), settings.pop("gee_boundaries_asset")]
        self._common = [settings, provenance.inputs_key(cfg), __version__]
        self._chm: list | None = None

    def _files(self, process: str) -> list:
        """Input files the shared input record does not cover, by size and date."""
        d, files = self.cfg.data, []
        canopy = process in ("T30", "T30_buildings")
        if process in ("T3", "Tree_count", "Visibility") or (canopy and _canopy_from_trees(self.cfg)):
            files += _listing(_tree_files(d.trees_dir))
        if d.chm_tiles_dir and (canopy or process in ("Trees", "Visibility")):
            if self._chm is None:
                self._chm = _listing(sorted(Path(d.chm_tiles_dir).rglob(d.chm_pattern)))
            files += self._chm
        if process in ("Heights", "Visibility"):
            files += _listing([Path(s.options["path"]) for s in self.cfg.heights.sources if s.source == "file"])
        if process == "Visibility" and self.cfg.terrain.source:
            files += _listing([Path(self.cfg.terrain.source)])
        if d.tree_survey_extent:
            files += _listing([Path(d.tree_survey_extent)])
        return files

    def signature(self, step: Step) -> str:
        """What this step's results depend on. Taken as it starts, once the steps it reads are done."""
        args = list(step.args)
        if "--n_workers" in args:  # speed, not results
            i = args.index("--n_workers")
            args = [a for a in args[:i] + args[i + 2:] if a != "--parallel"]
        satellite = self._satellite if step.process == "Spectral" and not step.grid else []
        return provenance._key([*self._common, *satellite, args, self._files(step.process)])

    def output(self, step: Step) -> Path | None:
        """The file a step writes last, or None if it is not there."""
        from .pipeline import unit_output_name

        base = Path(self.cfg.output.base_dir)
        if step.process == "Merge":
            path = base / "database" / f"{unit_output_name('T3_30_300_spectral', *(step.grid or ()))}.parquet"
        elif step.process == "Heights":
            path = max((base / "database").glob("building_heights_*.parquet"), default=base / "missing")
        else:
            path = manifest_path(*self._manifest(step))
        return path if path.exists() else None

    def _manifest(self, step: Step) -> tuple[Path, str | None]:
        from .pipeline import unit_output_name

        base = Path(self.cfg.output.base_dir)
        if step.process == "Trees":
            return Path(self.cfg.data.trees_dir), None
        if step.process == "Visibility" and self.cfg.visibility.engine == "vector":
            return base / "Visibility_vector", f"{step.option('--buffer')}m"
        variant = f"{step.option('--buffer')}m" if step.process in BUFFERED_PROCESSES else None
        return base / unit_output_name(step.process, *(step.grid or ())), variant

    def failed_regions(self, step: Step) -> list[str]:
        """Regions the step's own manifest records as failed."""
        if step.process in ("Merge", "Heights"):
            return []
        return sorted(read_module_status(*self._manifest(step)).failed)

    def replaces_unrecorded(self, steps: list[Step]) -> bool:
        """Whether results are here that no full run made, which this one would measure again."""
        return not self.records and any(self.output(s) for s in steps if not s.skip)

    def set_aside_earlier(self, step: Step) -> None:
        """Move files of regions this step did not measure into an `earlier` folder beside the new ones.

        A step measures every region, so any other file comes from another
        --geo_level or boundary. Readers take every file in the folder, and
        would count its areas a second time.
        """
        if step.process in ("Merge", "Heights"):
            return
        folder, variant = self._manifest(step)
        pattern = "trees_*.parquet" if step.process == "Trees" else f"*_{variant}.csv" if variant else "*.csv"
        regions = read_module_status(folder, variant).attempted
        if not regions:
            return
        buffer = int(step.option("--buffer")) if step.process in BUFFERED_PROCESSES else None
        current = {
            f"trees_{r}.parquet" if step.process == "Trees" else region_output_path(folder, step.process, r, buffer).name
            for r in regions
        }
        old = [f for f in folder.glob(pattern) if f.name not in current]
        for file in old:
            (folder / "earlier").mkdir(exist_ok=True)
            file.replace(folder / "earlier" / file.name)
        if old:
            print(f"          moved {len(old)} file(s) of an earlier run to {folder / 'earlier'}", flush=True)

    def stands(self, step: Step) -> bool:
        """Whether the recorded result can be used: same settings and inputs, untouched, and newer than all it reads."""
        record = self.records.get(step.name, {})
        if not record.get("finished_at") or record.get("signature") != self.signature(step):
            return False
        output = self.output(step)
        if output is None or (step.process != "Heights" and output.stat().st_mtime_ns != record.get("output")):
            return False
        read = [self.records.get(name, {}).get("finished_at") for name in step.after if name in self.active]
        return all(at and at <= record["finished_at"] for at in read)

    def start(self, step: Step) -> str:
        """Forget the previous result before it is replaced; returns the signature to finish with."""
        self.records[step.name] = {"started_in": str(self.cfg.data.trees_dir)} if step.process == "Trees" else {}
        self._save()
        return self.signature(step)

    def finish(self, step: Step, signature: str) -> None:
        """Record a step whose every region succeeded."""
        self.records[step.name] |= {
            "signature": signature, "finished_at": time.time(), "output": self.output(step).stat().st_mtime_ns,
        }
        self._save()

    def _save(self) -> None:
        path = Path(self.cfg.output.base_dir) / "logs" / RECORD
        tmp = path.with_name(f".{RECORD}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(self.records, indent=2))
        tmp.replace(path)


def unrecorded_results(steps: list[Step], cfg: VerdanceConfig) -> bool:
    """Whether a full run here would replace results made step by step."""
    return _Finished(cfg, steps).replaces_unrecorded(steps)


def preview(steps: list[Step], cfg: VerdanceConfig, *, force: bool = False) -> list[tuple[str, str]]:
    """Per step, what `run_steps` would do with it now."""
    finished, lines, running = _Finished(cfg, steps), [], set()
    for step in steps:
        if step.skip:
            lines.append((step.name, f"skipped: {step.skip}"))
        elif force or running & set(step.after) or not finished.stands(step):
            running.add(step.name)
            lines.append((step.name, "to run"))
        else:
            lines.append((step.name, "already done"))
    return lines


def _duration(seconds: float) -> str:
    minutes, seconds = divmod(round(seconds), 60)
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min {seconds} s" if minutes else f"{seconds} s"


def run_steps(
    steps: list[Step], cfg: VerdanceConfig, config_path: Path, *, force: bool = False, runner: Callable = subprocess.run
) -> int:
    """Run the steps that have no up-to-date result, carrying on past failures. Returns the exit code.

    A step that did not finish is measured again from the start: reusing the
    files it left could mix in results from other settings.
    """
    from .pipeline import cache_differences

    logs = Path(cfg.output.base_dir) / "logs" / "run_all"
    logs.mkdir(parents=True, exist_ok=True)
    # the steps read a copy, so editing the config during a long run cannot split it between two settings
    snapshot = logs / "config.yaml"
    shutil.copyfile(config_path, snapshot)

    finished, outcome = _Finished(cfg, steps), {}
    if finished.replaces_unrecorded(steps):
        print(UNRECORDED, flush=True)
    db_dir = Path(cfg.output.base_dir) / "database"
    for step in steps:
        if step.skip:
            outcome[step.name] = f"skipped: {step.skip}"
            continue
        if not force and finished.stands(step):
            outcome[step.name] = "already done"
            continue
        args = list(step.args)
        # Changed inputs also change every signature, so all results are measured again and the
        # cached inputs can be replaced; `verdance run` alone has to refuse, as others may remain.
        reads_cache = step.process not in ("Trees", "Spectral", "Merge") or (step.process == "Spectral" and step.grid)
        if reads_cache and cache_differences(cfg, db_dir):
            args.append("--rebuild_cache")
        log = logs / f"{step.name}.log"
        print(f"{time.strftime('%H:%M:%S')}  {step.name} ...", flush=True)
        began, signature = time.time(), finished.start(step)
        with open(log, "w") as out:
            done = runner([sys.executable, "-m", "verdance.cli", "run", "-c", str(snapshot), *args],
                          stdout=out, stderr=subprocess.STDOUT)
        if done.returncode == 0:
            finished.set_aside_earlier(step)
        failed = finished.failed_regions(step)
        took = _duration(time.time() - began)
        if done.returncode != 0 or finished.output(step) is None:
            outcome[step.name] = f"failed after {took}, see {log}"
        elif failed:
            regions = ", ".join(failed[:5]) + (", ..." if len(failed) > 5 else "")
            outcome[step.name] = f"failed for {len(failed)} region(s) ({regions}), see {log}"
        else:
            finished.finish(step, signature)
            outcome[step.name] = f"done in {took}"
        print(f"{time.strftime('%H:%M:%S')}  {step.name} {outcome[step.name]}", flush=True)

    print("\nFull run:")
    width = max(len(name) for name in outcome)
    for name, text in outcome.items():
        print(f"  {name:<{width}}  {text}")
    if all(s.skip for s in steps):
        print("This config supports none of the steps.")
        return 1
    return int(any(text.startswith("failed") for text in outcome.values()))
