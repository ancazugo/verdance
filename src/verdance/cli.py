#!/usr/bin/env python3
"""
verdance CLI — measure the 3-30-300 rule of urban greening.
"""

import inspect
import concurrent.futures
import json
import math
import time
from datetime import date
from pathlib import Path
from typing import Optional

import typer
from loguru import logger
from tqdm import tqdm

from .config.loader import load_config
from .dggs import RESOLUTION_RANGES, SYSTEM_NAMES, get_system
from .utils.logging_config import setup_logger
from .utils import provenance
from .utils.manifest import read_module_status, write_run_manifest

app = typer.Typer(help="verdance: 3-30-300 urban greening metrics")


def _print_version(value: bool) -> None:
    if value:
        from . import __version__
        typer.echo(f"verdance {__version__}")
        raise typer.Exit()


def _load_config_or_exit(config: Path):
    """Load the config, turning a bad/malformed config into a one-line error instead of a traceback."""
    import yaml

    try:
        return load_config(config)
    except (ValueError, yaml.YAMLError, OSError) as e:
        typer.echo(f"Error: invalid config {config}: {e}", err=True)
        raise typer.Exit(1)


@app.callback()
def _callback(
    version: bool = typer.Option(False, "--version", callback=_print_version, is_eager=True, help="Show the version and exit"),
):
    """verdance: 3-30-300 urban greening metrics."""


# Flags that tune a per-geo-code module; warned about when the chosen process ignores them
_TUNABLE_FLAGS = {"buffer", "tree_area", "tree_height", "low_threshold", "high_threshold", "gee_scale", "query_method", "max_snap_distance"}
# Flags forwarded via cfg rather than as direct process_geo_code kwargs
_EXTRA_ACCEPTED_FLAGS: dict[str, set[str]] = {"T300": {"max_snap_distance"}}


def _warn_ignored_flags(process: str, process_fns: dict) -> None:
    """Warn once when the user set --flags the chosen process silently ignores (dispatch drops them)."""
    import sys

    if process not in process_fns:
        return
    passed = {arg[2:].split("=")[0].replace("-", "_") for arg in sys.argv if arg.startswith("--")}
    accepted = set(inspect.signature(process_fns[process]).parameters) | _EXTRA_ACCEPTED_FLAGS.get(process, set())
    ignored = (passed & _TUNABLE_FLAGS) - accepted
    if ignored:
        logger.warning(f"{process} ignores these flags you set: {sorted('--' + f for f in ignored)}")


# The satellite options, the same for `run` and `run-all`. Unset, the config's `spectral` section
# decides, and then the source's own default.
_SPECTRAL = {
    "source": typer.Option(None, "--spectral_source", help="Satellite images from aws (the open archive on Amazon, no account; the default) or earth_engine; overrides spectral.source"),
    "years": typer.Option([], "--years", help="Satellite images of this calendar year; repeat per year"),
    "months": typer.Option([], "--months", help="Satellite images of this month only, 1 to 12, in each year or in the period; repeat per month"),
    "season_start": typer.Option(None, "--season_start", help="First day of the season to use in each of --years, as MM-DD; after --season_end it runs into the next year"),
    "season_end": typer.Option(None, "--season_end", help="Last day of the season, as MM-DD"),
    "start_date": typer.Option(None, "--start_date", help="Satellite images from this day on, when no years are chosen (default: 2024-01-01)"),
    "end_date": typer.Option(None, "--end_date", help="Satellite images up to the day before this one (default: 2025-01-01, or 2024-12-31 with earth_engine)"),
    "max_cloud": typer.Option(None, "--max_cloud", "--cloud_coverage", help="Leave out satellite images with more than this percentage of cloud (default: 60 for aws, 10 for earth_engine)"),
    "cloud_mask": typer.Option(None, "--cloud_mask", help="How cloudy pixels are found: scl (Sentinel-2's own classification, default for aws), cloud_score_plus (earth_engine only, its default) or none"),
    "min_observations": typer.Option(None, "--min_observations", help="Fewest clear satellite images an area may be measured from; with fewer it is unknown"),
    "composite": typer.Option(None, "--composite", help="What each pixel keeps of its clear values: median (default for aws), max (default for earth_engine), mean, or a percentile such as p90"),
    "indexes": typer.Option([], "--spectral_indexes", help="Satellite index to compute; repeat per index (default: NDVI, NDWI and NDBI)"),
}


@app.command()
def run(
    config: Path = typer.Option(..., "--config", "-c", exists=True, dir_okay=False, readable=True, help="Path to study-area YAML config file"),
    process: str = typer.Option(..., "--process", "-p", help="Module to run: Trees, Heights, T3, T30, T30_buildings, T300, Tree_count, Visibility, Spectral, Merge"),
    geo_level: str = typer.Option(None, "--geo_level", help="Geography column to process (must be in config.columns.geo_levels)"),
    sub_geo_level: str = typer.Option(None, "--sub_geo_level", help="Sub-geography column results are reported at (default: finest level in config.columns.geo_levels)"),
    dggs: Optional[str] = typer.Option(None, "--dggs", help="Aggregate to DGGS cells instead of the finest census level: h3, s2, geohash, a5 or rhealpix; overrides config, and none ignores the grid it names"),
    dggs_resolution: Optional[int] = typer.Option(None, "--dggs_resolution", help="Cell resolution for --dggs (h3 0-15, s2 0-30, geohash 1-12, a5 0-30, rhealpix 0-15)"),
    h3_resolution: Optional[int] = typer.Option(None, "--h3_resolution", help="[deprecated] Alias for --dggs h3 --dggs_resolution N"),
    geo_code: Optional[str] = typer.Option(None, "--geo_code", help="Single geography code to process; omit to process all"),
    query_method: str = typer.Option("sql", "--query_method", help="Sedona join strategy for T3: sql (default; indexed join, counts every building) or rdd (omits buildings with no tree in range)"),
    buffer: int = typer.Option(100, "--buffer", help="Buffer radius in metres around each building (T3, T30_buildings, Visibility; 0 = footprint only)"),
    tree_area: int = typer.Option(10, "--tree_area", help="Trees count only if canopy area (m²) is strictly greater than this (T3, Visibility)"),
    tree_height: int = typer.Option(3, "--tree_height", help="Trees count only if height (m) is strictly greater than this (T3, Visibility)"),
    vis_engine: Optional[str] = typer.Option(None, "--vis_engine", help="Visibility engine: raster (DSM ray casting, default) or vector (exact Sedona geometry, small areas); overrides visibility.engine"),
    observer_mode: Optional[str] = typer.Option(None, "--observer_mode", help="[deprecated, ignored] Visibility observers are facade points at every floor (see the visibility config section)"),
    low_threshold: int = typer.Option(3, "--low_threshold", help="Min canopy height in metres for T30 / T30_buildings binarisation"),
    high_threshold: int = typer.Option(60, "--high_threshold", help="Max canopy height in metres for T30 / T30_buildings binarisation"),
    gee_scale: float = typer.Option(1.0, "--gee_scale", help="Download scale in metres for the T30 / T30_buildings Earth Engine canopy source (coarser scales store canopy fraction per pixel)"),
    spectral_source: Optional[str] = _SPECTRAL["source"],
    years: list[int] = _SPECTRAL["years"],
    months: list[int] = _SPECTRAL["months"],
    season_start: Optional[str] = _SPECTRAL["season_start"],
    season_end: Optional[str] = _SPECTRAL["season_end"],
    start_date: Optional[str] = _SPECTRAL["start_date"],
    end_date: Optional[str] = _SPECTRAL["end_date"],
    cloud_coverage: Optional[float] = _SPECTRAL["max_cloud"],
    cloud_mask: Optional[str] = _SPECTRAL["cloud_mask"],
    min_observations: Optional[int] = _SPECTRAL["min_observations"],
    composite: Optional[str] = _SPECTRAL["composite"],
    spectral_indexes: list[str] = _SPECTRAL["indexes"],
    imagery_ee_path: Optional[str] = typer.Option(None, "--imagery_ee_path", help="Spectral: Earth Engine image collection, e.g. a Landsat one; chooses Earth Engine as the source"),
    spectral_raster: bool = typer.Option(True, "--spectral_raster/--no-spectral_raster", help="Spectral: also save the composite as a 10 m raster (database/spectral_raster.tif) for the dashboard's satellite maps and the grid cells"),
    t3_buffers: list[int] = typer.Option([10, 25, 50, 75, 100], "--t3_buffers", help="T3 buffer sizes for Merge step"),
    rule_t3_buffer: int = typer.Option(50, "--rule_t3_buffer", help="Merge: T3 buffer (m) whose count must be >= 3 for the rule's '3'"),
    rule_t30_buffer: Optional[int] = typer.Option(None, "--rule_t30_buffer", help="Merge: use T30_buildings canopy within this buffer (m) for the rule's '30' instead of the canopy of the building's census area"),
    rule_distance: str = typer.Option("euclidean", "--rule_distance", help="Merge: park distance for the rule's '300': euclidean (straight line, WHO) or network"),
    rule_t3_metric: str = typer.Option("proximity", "--rule_t3_metric", help="Merge: the rule's '3' counts T3 trees within --rule_t3_buffer (proximity) or trees in view from some floor (visibility, needs Visibility at that buffer); both flags are reported"),
    fail_on_partial: bool = typer.Option(False, "--fail_on_partial", help="Merge: exit 2 if any part of the rule has unmeasured buildings, for callers that must not publish a partial run (the merged table and database/merge_outcome.json are written either way)"),
    max_snap_distance: Optional[float] = typer.Option(None, "--max_snap_distance", help="T300: how far (m) a footprint or park entrance may be from the pedestrian network and still be attached to it; beyond it the walk is refused and the reason recorded (0 = no limit); overrides max_snap_distance"),
    rebuild_cache: bool = typer.Option(False, "--rebuild_cache", help="Rebuild database/ from the current inputs instead of reusing the cache; also the way past an inputs-changed refusal (every module then has to be re-run)"),
    parallel: bool = typer.Option(False, "--parallel", help="Run regions in parallel"),
    n_workers: int = typer.Option(2, "--n_workers", help="Number of parallel workers"),
    log_level: str = typer.Option("INFO", "--log_level", help="Logging level"),
    overwrite: bool = typer.Option(True, "--overwrite/--no-overwrite", help="Overwrite existing output files (--no-overwrite resumes, returning cached CSVs)"),
):
    """Run one verdance module over a study area.

    Heights attaches a height to every building from the heights.sources chain
    (database/building_heights_<key>.parquet; Visibility builds it when missing).
    T3, T30, T30_buildings, T300, Tree_count and Visibility iterate over every
    code of --geo_level (default: the coarsest level in config.columns.geo_levels)
    and write one CSV per code, aggregated at --sub_geo_level (default: the
    finest level; T30_buildings reports per building instead).
    Spectral does the same from satellite images. Merge consolidates all
    module CSVs into `<output.base_dir>/database/T3_30_300_spectral.parquet`
    and must run last.
    """
    cfg = _load_config_or_exit(config)
    geo_levels = cfg.columns.geo_levels

    valid_processes = {"Trees", "Heights", "T3", "T30", "T30_buildings", "T300", "Tree_count", "Visibility", "Spectral", "Merge"}
    if process not in valid_processes:
        typer.echo(f"Error: --process must be one of {sorted(valid_processes)}", err=True)
        raise typer.Exit(1)

    # Only the boundaries are required of every config; this process's own
    # inputs are checked here, before Spark starts, and named with the process
    # that wants them.
    from .config.requirements import missing_inputs

    if missing := missing_inputs(cfg, process):
        typer.echo("Error: " + "; ".join(f"this config does not set {m}" for m in missing), err=True)
        raise typer.Exit(1)

    if query_method not in ("sql", "rdd"):
        typer.echo(f"Error: --query_method must be 'sql' or 'rdd', got '{query_method}'", err=True)
        raise typer.Exit(1)

    if rule_distance not in ("euclidean", "network"):
        typer.echo(f"Error: --rule_distance must be 'euclidean' or 'network', got '{rule_distance}'", err=True)
        raise typer.Exit(1)

    if rule_t3_metric not in ("proximity", "visibility"):
        typer.echo(f"Error: --rule_t3_metric must be 'proximity' or 'visibility', got '{rule_t3_metric}'", err=True)
        raise typer.Exit(1)

    if n_workers < 1:
        typer.echo(f"Error: --n_workers must be >= 1, got {n_workers}", err=True)
        raise typer.Exit(1)

    if buffer < 0:
        typer.echo(f"Error: --buffer must be >= 0, got {buffer}", err=True)
        raise typer.Exit(1)

    if low_threshold > high_threshold:
        typer.echo(
            f"Error: --low_threshold ({low_threshold}) must be <= --high_threshold ({high_threshold})",
            err=True,
        )
        raise typer.Exit(1)

    if not math.isfinite(gee_scale) or gee_scale <= 0:
        typer.echo(f"Error: --gee_scale must be a finite number > 0, got {gee_scale}", err=True)
        raise typer.Exit(1)

    if any(b < 0 for b in t3_buffers):
        typer.echo(f"Error: --t3_buffers must all be >= 0, got {list(t3_buffers)}", err=True)
        raise typer.Exit(1)

    if rule_t3_buffer < 0:
        typer.echo(f"Error: --rule_t3_buffer must be >= 0, got {rule_t3_buffer}", err=True)
        raise typer.Exit(1)

    if rule_t30_buffer is not None and rule_t30_buffer < 0:
        typer.echo(f"Error: --rule_t30_buffer must be >= 0, got {rule_t30_buffer}", err=True)
        raise typer.Exit(1)

    if observer_mode is not None:
        logger.warning("--observer_mode is deprecated and ignored: observers are facade points at every floor")
    if max_snap_distance is not None:
        if not math.isfinite(max_snap_distance) or max_snap_distance < 0:
            typer.echo(f"Error: --max_snap_distance must be a finite number >= 0, got {max_snap_distance}", err=True)
            raise typer.Exit(1)
        cfg.max_snap_distance = max_snap_distance
    vis_engine = vis_engine or cfg.visibility.engine
    if vis_engine not in ("raster", "vector"):
        typer.echo(f"Error: --vis_engine must be 'raster' or 'vector', got '{vis_engine}'", err=True)
        raise typer.Exit(1)

    if geo_level and geo_level not in geo_levels:
        typer.echo(f"Error: --geo_level '{geo_level}' not in config.columns.geo_levels: {geo_levels}", err=True)
        raise typer.Exit(1)

    if h3_resolution is not None:
        if dggs is not None or dggs_resolution is not None:
            typer.echo("Error: --h3_resolution cannot be combined with --dggs/--dggs_resolution — use only the latter", err=True)
            raise typer.Exit(1)
        logger.warning("--h3_resolution is deprecated; use --dggs h3 --dggs_resolution N instead")
        dggs, dggs_resolution = "h3", h3_resolution

    dggs_from_cli = dggs is not None or dggs_resolution is not None
    if dggs == "none":
        dggs = None
    elif dggs is None:
        dggs = cfg.dggs
        if dggs_resolution is None:
            dggs_resolution = cfg.dggs_resolution
    elif dggs_resolution is None and dggs == cfg.dggs:
        dggs_resolution = cfg.dggs_resolution
    if (dggs is None) != (dggs_resolution is None):
        typer.echo("Error: --dggs and --dggs_resolution must be provided together (or via config)", err=True)
        raise typer.Exit(1)
    # A grid set in the config adds cells to a Spectral run, which measures the census units first
    adds_cells = process == "Spectral" and not dggs_from_cli
    if dggs is not None:
        if dggs not in SYSTEM_NAMES:
            typer.echo(f"Error: --dggs must be one of {SYSTEM_NAMES}, got '{dggs}'", err=True)
            raise typer.Exit(1)
        lo, hi = RESOLUTION_RANGES[dggs]
        if not lo <= dggs_resolution <= hi:
            typer.echo(f"Error: --dggs_resolution for {dggs} must be between {lo} and {hi}, got {dggs_resolution}", err=True)
            raise typer.Exit(1)
        if sub_geo_level and not adds_cells:
            typer.echo("Error: --sub_geo_level cannot be combined with --dggs (grid cells replace the sub-geography)", err=True)
            raise typer.Exit(1)
        if not adds_cells:
            sub_geo_level = get_system(dggs).column_name(dggs_resolution)
    if (dggs is None or adds_cells) and sub_geo_level and sub_geo_level not in geo_levels:
        typer.echo(f"Error: --sub_geo_level '{sub_geo_level}' not in config.columns.geo_levels: {geo_levels}", err=True)
        raise typer.Exit(1)

    log_dir = Path(cfg.output.base_dir) / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    setup_logger(log_dir / f"{process}_processing.log", log_level)

    if process == "Merge":
        from .merge import merge_output_csv, process_data
        from .utils.sedona_config import get_spark

        sedona = get_spark()
        merge_output_csv(sedona, cfg, t3_buffers, dggs=dggs, dggs_resolution=dggs_resolution)
        if dggs is not None:
            # one output row per cell unless the user aggregates up to a census level
            merge_geo_level = geo_level or sub_geo_level
        else:
            merge_geo_level = geo_level or (geo_levels[-2] if len(geo_levels) > 1 else geo_levels[0])
        result = process_data(
            sedona, cfg, merge_geo_level, sub_geo_level or geo_levels[-1], t3_buffers,
            dggs=dggs, dggs_resolution=dggs_resolution,
            rule_t3_buffer=rule_t3_buffer, rule_t30_buffer=rule_t30_buffer, rule_distance=rule_distance,
            rule_t3_metric=rule_t3_metric,
        )
        # Exit 2 only on request. A partial run is the ordinary case — one
        # district of forty fails and the rest are worth having — so failing by
        # default would break every pipeline that currently treats merge's 0 as
        # "the table is written", which it still is. Callers that must not
        # publish a half-measured city opt in; the rest read merge_outcome.json.
        if fail_on_partial:
            from .merge import PARTIAL, run_outcome
            from .pipeline import unit_output_name

            if run_outcome(result)["outcome"] == PARTIAL:
                outcome_name = f"{unit_output_name('merge_outcome', dggs, dggs_resolution)}.json"
                logger.error(f"Merge was partial and --fail_on_partial is set; see database/{outcome_name}")
                raise typer.Exit(2)
        return

    if process == "Trees":
        _run_trees(cfg, geo_level or geo_levels[0], geo_code, n_workers if parallel else 1, overwrite)
        return

    if process == "Heights":
        _run_heights(cfg, overwrite, rebuild_cache=rebuild_cache)
        return

    if process == "Visibility" and vis_engine == "raster":
        _run_visibility_raster(
            cfg, geo_level or geo_levels[0], sub_geo_level or geo_levels[-1], geo_code,
            buffer, tree_area, tree_height, dggs, dggs_resolution, n_workers if parallel else None, overwrite,
            rebuild_cache=rebuild_cache,
        )
        return

    if process == "Spectral":
        from .optional.spectral_settings import resolve

        chosen = {
            "source": spectral_source, "years": years, "months": months, "season_start": season_start, "season_end": season_end,
            "start_date": start_date, "end_date": end_date, "max_cloud": cloud_coverage, "cloud_mask": cloud_mask,
            "min_observations": min_observations, "composite": composite, "indexes": spectral_indexes,
        }
        try:
            settings = resolve(cfg.spectral, imagery_ee_path=imagery_ee_path, **chosen)
        except ValueError as e:
            typer.echo(f"Error: {e}", err=True)
            raise typer.Exit(1)
        if dggs is not None and not adds_cells:
            problem = _other_raster(cfg, settings, given=bool(imagery_ee_path or _spectral_args(chosen))) or _run_spectral_cells(
                cfg, dggs, dggs_resolution, geo_level or geo_levels[0], geo_code, rebuild_cache
            )
            if problem:
                typer.echo(f"Error: {problem}", err=True)
                raise typer.Exit(1)
            return

        succeeded, failed = _run_spectral(
            cfg, settings, geo_level or geo_levels[0], sub_geo_level or geo_levels[-1], geo_code, spectral_raster, overwrite
        )
        if dggs is not None:
            if problem := _run_spectral_cells(cfg, dggs, dggs_resolution, geo_level or geo_levels[0], geo_code, rebuild_cache):
                logger.warning(f"Spectral: no values for the config's {dggs} cells: {problem}")
        _exit_if_all_failed(process, succeeded, failed)
        return

    from .api import PROCESS_FNS as _PROCESS_FNS, run_process_code as _run_process
    from .config.requirements import needs_buildings
    from .pipeline import load_tables, unit_output_name
    from .utils.sedona_config import get_spark

    sedona = get_spark()
    # only T300 walks the road network and parks; the rest skip ~900 MB of reads
    tables = load_tables(sedona, cfg, dggs=dggs, dggs_resolution=dggs_resolution,
                         load_roads_parks=(process == "T300"),
                         load_buildings=needs_buildings(process), rebuild_cache=rebuild_cache)
    dirs = tables["output_dirs"]

    output_dir_map = {"T3": dirs["t3"], "T30": dirs["t30"], "T30_buildings": dirs["t30_buildings"], "T300": dirs["t300"], "Tree_count": dirs["tree_count"], "Visibility": dirs["visibility_vector"]}
    output_dir = output_dir_map[process]
    if dggs is not None and process in ("T30", "Tree_count"):
        # grid runs sit beside the census-unit outputs instead of overwriting them
        output_dir = dirs["base"] / unit_output_name(process, dggs, dggs_resolution)
        output_dir.mkdir(parents=True, exist_ok=True)

    args_dict = {
        "sedona": sedona,
        "geo_level": geo_level or geo_levels[0],
        "sub_geo_level": sub_geo_level or (geo_levels[-1] if len(geo_levels) > 1 else geo_levels[0]),
        "cfg": cfg,
        "output_dir": output_dir,
        "overlay_path": tables.get("overlay_path"),
        "query_method": query_method,
        "buffer": buffer,
        "tree_area": tree_area,
        "tree_height": tree_height,
        "low_threshold": low_threshold,
        "high_threshold": high_threshold,
        "gee_scale": gee_scale,
        "overwrite": overwrite,
        "road_nodes_gdf": tables.get("road_nodes_gdf"),
        "road_edges_gdf": tables.get("road_edges_gdf"),
        # already filtered by load_tables; passing them keeps T300 from re-reading
        # and re-filtering the parks datasets once per geo code
        "parks_sites_gdf": tables.get("parks_sites_gdf"),
        "parks_access_gdf": tables.get("parks_access_gdf"),
    }

    _warn_ignored_flags(process, _PROCESS_FNS)
    codes = list([geo_code] if geo_code is not None else tables["census_boundaries_gdf"][geo_level or geo_levels[0]].dropna().unique())
    logger.info(f"Running {process} for {len(codes)} regions")

    start = time.time()
    succeeded, failed = [], []

    def _record(code, result) -> None:
        # process_geo_code catches its own errors and returns None; a cached CSV
        # (no-overwrite resume) is a DataFrame, so it counts as success
        (succeeded if result is not None else failed).append(code)

    if parallel:
        with concurrent.futures.ThreadPoolExecutor(max_workers=n_workers) as executor:
            future_to_code = {executor.submit(_run_process, process, args_dict, code): code for code in codes}
            for future in tqdm(concurrent.futures.as_completed(future_to_code), total=len(codes), desc="Regions"):
                code = future_to_code[future]
                try:
                    _record(code, future.result())
                except Exception:
                    logger.exception(f"{process}: error processing {code}")
                    failed.append(code)
    else:
        for code in tqdm(codes, desc="Regions"):
            try:
                _record(code, _run_process(process, args_dict, code))
            except Exception:
                logger.exception(f"{process}: error processing {code}")
                failed.append(code)

    write_run_manifest(
        output_dir, process, codes, succeeded, failed, cfg=cfg, duration_s=time.time() - start,
        extra={
            "geo_level": args_dict["geo_level"], "sub_geo_level": args_dict["sub_geo_level"], "buffer": buffer,
            # Decides whether an absent T3 building is a sparse zero or a bug.
            **({"query_method": query_method} if process == "T3" else {}),
            # What this run measured against, and with which effective parameters,
            # so a later retry into this directory can be told apart from a
            # re-measurement under different settings (plan item 2).
            "inputs_key": provenance.inputs_key(cfg),
            "params": provenance.module_params(cfg, process, {
                "buffer": buffer, "tree_area": tree_area, "tree_height": tree_height,
                "query_method": query_method, "low_threshold": low_threshold,
                "high_threshold": high_threshold, "gee_scale": gee_scale,
                "max_snap_distance": cfg.max_snap_distance,
            }),
        },
        merge_existing=(geo_code is not None),
    )
    logger.info(f"{process} completed: {len(succeeded)}/{len(codes)} regions")
    _exit_if_all_failed(process, succeeded, failed)


def _exit_if_all_failed(process: str, succeeded: list, failed: list) -> None:
    """Exit 1 when no region worked. Some failing is a partial result, which the manifest records."""
    if failed and not succeeded:
        typer.echo(f"Error: {process} failed for every region ({len(failed)}); the reasons are in the log above", err=True)
        raise typer.Exit(1)


def _spectral_args(chosen: dict) -> tuple[str, ...]:
    """The satellite options given to `run-all`, as arguments for its Spectral step."""
    flags = {"source": "--spectral_source", "max_cloud": "--max_cloud", "indexes": "--spectral_indexes"}
    args = []
    for name, value in chosen.items():
        for one in value if isinstance(value, list) else [] if value is None else [value]:
            args += [flags.get(name, f"--{name}"), str(one)]
    return tuple(args)


def _images_to_use(cfg, settings) -> str:
    """How many images the filters leave, asked of the open archive before anything is downloaded."""
    if settings.source != "aws":
        return "counted by Earth Engine during the run"
    from .optional.spectral_archive import observed
    from .optional.spectral_raster import find_scenes

    try:
        found = observed(find_scenes(_current_boundaries(cfg, Path(cfg.output.base_dir) / "database"), settings.params()))
    except Exception as e:
        return f"could not be counted ({e})"
    if not found["scenes"]:
        return "none match; widen the dates or raise spectral.max_cloud"
    return (
        f"{found['scenes']} from {found['days']} days, {found['first']} to {found['last']}, "
        f"at most {settings.max_cloud:g}% cloudy"
    )


def _other_raster(cfg, settings, given: bool) -> str | None:
    """Why a grid run cannot follow the settings, when the raster it reads was made with others.

    Settings `given` on the command are refused rather than ignored; a config
    changed since only gets a warning.
    """
    from .optional.spectral_raster import RASTER_NAME, raster_params

    made = raster_params(Path(cfg.output.base_dir) / "database" / RASTER_NAME)
    if made is None or made == json.loads(json.dumps(settings.params())):
        return None
    differs = f"database/{RASTER_NAME}, which grid cells are measured from, was made with other satellite settings"
    if given:
        return f"{differs}. Run Spectral with these settings without --dggs first"
    logger.warning(f"Spectral: {differs} than the config's, and the cells follow the raster")
    return None


def _run_spectral(
    cfg, settings, geo_level: str, sub_geo_level: str, geo_code: str | None, save_raster: bool, overwrite: bool
) -> tuple[list, list]:
    """Measure the satellite indices of every area, one CSV per region. Returns the regions that worked and failed."""
    from .pipeline import setup_output_dirs

    dirs = setup_output_dirs(cfg)
    codes = [geo_code] if geo_code is not None else list(
        _current_boundaries(cfg, dirs["database"])[geo_level].dropna().unique()
    )
    params, start = settings.params(), time.time()
    logger.info(
        f"Spectral: source {settings.source}, " + ", ".join(f"{opens}..{closes}" for opens, closes in settings.windows)
        + f", at most {settings.max_cloud:g}% cloud, cloud mask '{settings.cloud_mask}', {settings.composite} composite"
    )
    if settings.source == "aws":
        if cfg.spectral.source is None and cfg.gee_boundaries_asset:
            logger.info(
                "Spectral: images now come from the open archive by default, so values differ from runs made with "
                "Earth Engine. Set spectral.source: earth_engine to measure as before"
            )
        if not save_raster:
            logger.warning("Spectral: --no-spectral_raster is ignored, since areas are measured from the raster with this source")
        measure = _spectral_from_archive
    else:
        measure = _spectral_from_earth_engine
    succeeded, failed, dates = measure(cfg, settings, codes, geo_level, sub_geo_level, dirs, overwrite, geo_code is not None)
    write_run_manifest(
        dirs["spectral"], "Spectral", codes, succeeded, failed, cfg=cfg, duration_s=time.time() - start,
        extra={
            "geo_level": geo_level, "sub_geo_level": sub_geo_level,
            "inputs_key": provenance.inputs_key(cfg),
            # The source, the windows and the compositing method, so a
            # published index can say what it was measured from (plan item 9).
            "params": provenance.module_params(cfg, "Spectral", params),
            # What came back, as opposed to what was asked for.
            "observed_dates": dates,
        },
        merge_existing=(geo_code is not None),
    )
    if settings.source == "earth_engine":
        if geo_code is not None:
            logger.info("Spectral: the satellite raster covers the whole study area, so a --geo_code run leaves it as it is")
        elif save_raster:
            _save_spectral_raster(cfg, dirs["database"], params, overwrite)
    return succeeded, failed


def _spectral_from_archive(cfg, settings, codes, geo_level, sub_geo_level, dirs, overwrite, one_region):
    """Save the raster from the open archive, then measure each region's areas from it."""
    from .optional.spectral_raster import RASTER_NAME, download_spectral_raster, measure_areas, raster_dates
    from .utils.data_processing import with_parent_code, write_csv_atomic
    from .utils.manifest import _code_str

    boundary = _current_boundaries(cfg, dirs["database"])
    try:
        # one region is measured from the raster of the whole study, made only if there is none like it
        raster = download_spectral_raster(
            boundary, dirs["database"] / RASTER_NAME, settings.params(), overwrite=overwrite and not one_region
        )
    except ValueError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)
    except Exception:
        logger.exception("Spectral: the satellite images could not be read, so nothing was measured. Run it again to retry")
        raise typer.Exit(1)
    succeeded, failed = [], []
    for code in tqdm(codes, desc="Regions"):
        key = _code_str(code)
        path = dirs["spectral"] / f"Spectral_{key}.csv"
        try:
            # Always from the raster at hand: it takes seconds, and an earlier file may be of other settings
            inside = boundary[boundary[geo_level].map(_code_str) == key]
            if inside.empty:
                raise ValueError(f"{geo_level} {code} is not in the boundary file")
            table = measure_areas(raster, inside, sub_geo_level, settings.min_observations)
            write_csv_atomic(with_parent_code(table, geo_level, code, sub_geo_level), path)
            succeeded.append(code)
        except Exception:
            logger.exception(f"Spectral: error processing {code}")
            failed.append(code)
    dates = raster_dates(raster)
    return succeeded, failed, {_code_str(c): dates for c in succeeded} if dates else {}


def _spectral_from_earth_engine(cfg, settings, codes, geo_level, sub_geo_level, dirs, overwrite, one_region):
    """Measure each region's areas inside Earth Engine."""
    from .optional.spectral import process_geo_code as process_spectral, setup_gee

    if not cfg.gee_boundaries_asset:
        typer.echo(
            "Error: Spectral requires gee_boundaries_asset in the config when it reads from Earth Engine. "
            "Set spectral.source: aws to use the open archive, which needs no account", err=True,
        )
        raise typer.Exit(1)
    earlier = read_module_status(dirs["spectral"]).params
    if not overwrite and earlier and {"source": "earth_engine"} | earlier != json.loads(json.dumps(settings.params())):
        logger.warning("Spectral: the earlier results are of other satellite settings, so --no-overwrite does not keep them")
        overwrite = True
    setup_gee(cfg.gee_project)
    succeeded, failed, observed = [], [], {}
    for code in tqdm(codes, desc="Regions"):
        try:
            res = process_spectral(
                code, geo_level, sub_geo_level, settings.imagery_ee_path, settings.windows, settings.max_cloud,
                settings.indexes, output_dir=dirs["spectral"], composite=settings.composite,
                gee_boundaries_asset=cfg.gee_boundaries_asset, overwrite=overwrite, cloud_mask=settings.cloud_mask,
                cloud_score_band=settings.cloud_score_band, cloud_score_threshold=settings.cloud_score_threshold,
                mask_shadows=settings.mask_shadows, min_observations=settings.min_observations, dates_out=observed,
            )
            (succeeded if res is not None else failed).append(code)
        except Exception:
            logger.exception(f"Spectral: error processing {code}")
            failed.append(code)
    return succeeded, failed, observed


def _save_spectral_raster(cfg, db_dir: Path, params: dict, overwrite: bool) -> None:
    """Save the Spectral composite as pixels, exiting 1 if it fails; the census averages are already written."""
    from .optional.spectral_raster import RASTER_NAME, download_spectral_raster

    boundary = _current_boundaries(cfg, db_dir)
    try:
        path = download_spectral_raster(boundary, db_dir / RASTER_NAME, params, overwrite=overwrite)
    except Exception:
        logger.exception(
            "Spectral: the 10 m satellite raster could not be downloaded. The area averages are kept; run Spectral "
            "again for the satellite maps and grid cells, or pass --no-spectral_raster to do without them"
        )
        raise typer.Exit(1)
    logger.info(f"Spectral: satellite raster written to {path}")


def _run_spectral_cells(
    cfg, dggs: str, dggs_resolution: int, geo_level: str, geo_code: str | None, rebuild_cache: bool = False
) -> str | None:
    """Measure grid cells from the satellite raster, one CSV per region as for census units.

    Needs no Earth Engine. Returns what is missing when the cells cannot be
    measured, else None.
    """
    import geopandas as gpd

    from .optional.spectral_raster import RASTER_NAME, aggregate_to_cells, raster_params
    from .pipeline import _setup_parquet_files, check_input_cache, ensure_dggs_files, setup_output_dirs, unit_output_name
    from .utils.data_processing import with_parent_code, write_csv_atomic
    from .utils.manifest import _code_str
    from .utils.sedona_config import get_spark

    dirs = setup_output_dirs(cfg)
    db_dir, raster = dirs["database"], dirs["database"] / RASTER_NAME
    params = raster_params(raster)
    if params is None:
        return f"grid cells are measured from database/{RASTER_NAME}, which does not exist yet. Run Spectral without --dggs first"
    system = get_system(dggs)
    if (db_dir / "census_boundaries.parquet").exists():
        check_input_cache(cfg, db_dir, rebuild=rebuild_cache)
    else:
        _setup_parquet_files(cfg, db_dir)
    cells_path = db_dir / f"{system.name}_boundaries_res{dggs_resolution}.parquet"
    if not cells_path.exists():
        cells_path, _ = ensure_dggs_files(get_spark(), db_dir, cfg, dggs, dggs_resolution, build_overlay=False)

    start, id_col = time.time(), system.column_name(dggs_resolution)
    cells = gpd.read_parquet(cells_path)
    codes = [geo_code] if geo_code is not None else list(cells[geo_level].dropna().unique())
    out_dir = dirs["base"] / unit_output_name("Spectral", dggs, dggs_resolution)
    out_dir.mkdir(parents=True, exist_ok=True)
    succeeded, failed = [], []
    for code in tqdm(codes, desc="Regions"):
        try:
            key = _code_str(code)
            inside = cells[cells[geo_level].map(_code_str) == key]
            if inside.empty:
                raise ValueError(f"no {id_col} cell has its centre in {code}")
            df = aggregate_to_cells(raster, inside, id_col, params.get("min_observations", 1))
            write_csv_atomic(with_parent_code(df, geo_level, code, id_col), out_dir / f"Spectral_{key}.csv")
            succeeded.append(code)
        except Exception:
            logger.exception(f"Spectral: error processing the {id_col} cells of {code}")
            failed.append(code)
    write_run_manifest(
        out_dir, "Spectral", codes, succeeded, failed, cfg=cfg, duration_s=time.time() - start,
        # the raster's own settings, not this command's: they are what the cells were measured with
        extra={"geo_level": geo_level, "sub_geo_level": id_col, "inputs_key": provenance.inputs_key(cfg), "params": params},
        merge_existing=(geo_code is not None),
    )
    logger.info(f"Spectral: {id_col} cells measured in {len(succeeded)}/{len(codes)} regions")
    return f"no region's {id_col} cells could be measured; the reasons are in the log above" if failed and not succeeded else None


def _run_heights(cfg, overwrite: bool, rebuild_cache: bool = False) -> None:
    """Attach a height to every building from the heights.sources chain (no Spark needed)."""
    from .heights.enrich import build_building_heights
    from .pipeline import _setup_parquet_files, check_input_cache, ensure_context_buildings, setup_output_dirs

    db_dir = setup_output_dirs(cfg)["database"]
    if not (db_dir / "buildings.parquet").exists():
        if (db_dir / "census_boundaries.parquet").exists() and not rebuild_cache:
            check_input_cache(cfg, db_dir, rebuild=False)
        _setup_parquet_files(cfg, db_dir)
    else:
        check_input_cache(cfg, db_dir, rebuild=rebuild_cache)
    ensure_context_buildings(cfg)
    build_building_heights(cfg, overwrite=overwrite)


def _run_visibility_raster(
    cfg, geo_level: str, sub_geo_level: str, geo_code: str | None, buffer: int, tree_area: int, tree_height: int,
    dggs: str | None, dggs_resolution: int | None, n_threads: int | None, overwrite: bool,
    rebuild_cache: bool = False,
) -> None:
    """Visibility with the raster engine: geo codes in turn, each ray-cast on n_threads threads (no Spark
    unless a DGGS overlay has to be built)."""
    import os

    import numba
    import pandas as pd

    from .optional.visibility.inputs import VisibilityInputs
    from .optional.visibility.params import VisibilityParams
    from .optional.visibility.raster_engine import process_geo_code_raster
    from .pipeline import (
        _setup_parquet_files,
        build_buildings_overlay,
        check_input_cache,
        ensure_dggs_files,
        setup_output_dirs,
    )

    if not cfg.data.trees_dir:
        raise typer.BadParameter("Visibility needs data.trees_dir (tree crowns with heights)")
    dirs = setup_output_dirs(cfg)
    db_dir = dirs["database"]
    if not (db_dir / "buildings.parquet").exists():
        if (db_dir / "census_boundaries.parquet").exists() and not rebuild_cache:
            check_input_cache(cfg, db_dir, rebuild=False)
        _setup_parquet_files(cfg, db_dir)
    else:
        check_input_cache(cfg, db_dir, rebuild=rebuild_cache)
    boundaries_path, overlay_path = db_dir / "census_boundaries.parquet", db_dir / "census_buildings_overlay.parquet"
    if dggs is not None:
        from .utils.sedona_config import get_spark

        boundaries_path, overlay_path = ensure_dggs_files(get_spark(), db_dir, cfg, dggs, dggs_resolution)
    elif not overlay_path.exists():
        build_buildings_overlay(db_dir, cfg)

    numba.set_num_threads(min(n_threads or min(os.cpu_count() or 1, 16), numba.config.NUMBA_NUM_THREADS))
    params = VisibilityParams.from_cfg(cfg, buffer, tree_area, tree_height)
    inputs = VisibilityInputs.load(cfg, overlay_path)
    codes = list([geo_code] if geo_code is not None else pd.read_parquet(boundaries_path, columns=[geo_level])[geo_level].dropna().unique())
    logger.info(f"Visibility (raster): {len(codes)} regions, buffer {buffer} m, {numba.get_num_threads()} threads")
    start = time.time()
    succeeded, failed = [], []
    for code in tqdm(codes, desc="Regions"):
        try:
            res = process_geo_code_raster(geo_level, code, sub_geo_level, cfg, inputs, params, dirs["visibility"], overwrite)
            (succeeded if res is not None else failed).append(code)
        except Exception:
            logger.exception(f"Visibility: error processing {code}")
            failed.append(code)
    write_run_manifest(
        dirs["visibility"], "Visibility", codes, succeeded, failed,
        cfg=cfg, duration_s=time.time() - start,
        extra={
            "geo_level": geo_level,
            "sub_geo_level": sub_geo_level,
            "buffer": buffer,
            "engine": "raster",
            "inputs_key": provenance.inputs_key(cfg),
            "params": provenance.module_params(cfg, "Visibility", {
                "buffer": buffer, "tree_area": tree_area, "tree_height": tree_height,
            }),
        },
        merge_existing=(geo_code is not None),
    )
    _exit_if_all_failed("Visibility", succeeded, failed)


def _current_boundaries(cfg, db_dir: Path):
    """The census boundaries: from `database/` while it matches the config, else from the user's own file.

    Trees and Spectral use nothing else from `database/`, so they do not rebuild
    it, and must not take regions from one made from another boundary file.
    """
    import geopandas as gpd

    from .pipeline import _read_vector, cache_differences

    cached = db_dir / "census_boundaries.parquet"
    if cached.exists() and not cache_differences(cfg, db_dir):
        return gpd.read_parquet(cached)
    return _read_vector(cfg.data.census_boundaries)


def _run_trees(cfg, geo_level: str, geo_code: str | None, n_workers: int, overwrite: bool) -> None:
    """Segment CHM trees per geo_code into data.trees_dir (no Spark needed), then the context ring
    (`--geo_code context` segments only the ring)."""
    import geopandas as gpd
    import pandas as pd

    from .optional.tree_segmentation import chm_source, process_geo_code as process_trees
    from .pipeline import setup_output_dirs

    if not cfg.data.trees_dir:
        raise typer.BadParameter("Trees needs data.trees_dir (output directory for segmented trees)")
    boundaries = _current_boundaries(cfg, setup_output_dirs(cfg)["database"]).to_crs(cfg.crs)
    # "context" = the context_buffer ring around the study area, whose trees count for edge buildings
    codes = [geo_code] if geo_code is not None else list(boundaries[geo_level].dropna().unique()) + ["context"]
    if "context" in codes and cfg.context_buffer > 0:
        from .pipeline import context_ring
        ring = context_ring(boundaries.to_crs(cfg.crs), cfg.context_buffer)
        context = gpd.GeoDataFrame({geo_level: ["context"]}, geometry=[ring], crs=cfg.crs)
        boundaries = pd.concat([boundaries.to_crs(cfg.crs), context], ignore_index=True)
    elif "context" in codes:
        codes.remove("context")
    logger.info(f"Trees: segmenting {len(codes)} regions from {chm_source(cfg)} with {n_workers} workers")
    start = time.time()
    codes = list(codes)
    succeeded, failed = [], []
    for code in tqdm(codes, desc="Regions"):
        try:
            res = process_trees(geo_level, code, cfg, boundaries, n_workers=n_workers, overwrite=overwrite)
            (succeeded if res is not None else failed).append(code)
        except Exception:
            logger.exception(f"Trees: error processing {code}")
            failed.append(code)
    write_run_manifest(
        Path(cfg.data.trees_dir), "Trees", codes, succeeded, failed,
        cfg=cfg, duration_s=time.time() - start, extra={"geo_level": geo_level},
        merge_existing=(geo_code is not None),
    )
    # the ring outside the study area is not a region of it, unless it is all that was asked for
    inside = [c for c in succeeded if c != "context" or geo_code == "context"]
    _exit_if_all_failed("Trees", inside, failed)


@app.command("run-all")
def run_all(
    config: Path = typer.Option(..., "--config", "-c", exists=True, dir_okay=False, readable=True, help="Path to study-area YAML config file"),
    buffers: list[int] = typer.Option([50, 100], "--buffers", help="Distances (m) around each building for T3, T30_buildings and Visibility; repeat per distance"),
    rule_t3_buffer: int = typer.Option(50, "--rule_t3_buffer", help="Distance (m) whose tree count decides the rule's '3'; one of --buffers"),
    rule_t30_buffer: Optional[int] = typer.Option(None, "--rule_t30_buffer", help="Decide the rule's '30' by canopy within this distance (m) of each building, one of --buffers, instead of its area's canopy"),
    rule_t3_metric: str = typer.Option("proximity", "--rule_t3_metric", help="Decide the rule's '3' by trees nearby (proximity) or trees in view from a window (visibility)"),
    rule_distance: str = typer.Option("euclidean", "--rule_distance", help="Decide the rule's '300' by a straight line (euclidean) or by the walk along streets (network)"),
    grids: list[str] = typer.Option([], "--grids", help="Grids to add to the census results, e.g. h3_8; repeat per grid, or none for no grids (default: grids in the config, else h3_8 and h3_9)"),
    geo_level: Optional[str] = typer.Option(None, "--geo_level", help="Geography column the work is split by (default: the coarsest); choose a finer one when a region is too large for memory"),
    n_workers: int = typer.Option(1, "--n_workers", help="Parallel workers for tree segmentation"),
    spectral_source: Optional[str] = _SPECTRAL["source"],
    years: list[int] = _SPECTRAL["years"],
    months: list[int] = _SPECTRAL["months"],
    season_start: Optional[str] = _SPECTRAL["season_start"],
    season_end: Optional[str] = _SPECTRAL["season_end"],
    start_date: Optional[str] = _SPECTRAL["start_date"],
    end_date: Optional[str] = _SPECTRAL["end_date"],
    cloud_coverage: Optional[float] = _SPECTRAL["max_cloud"],
    cloud_mask: Optional[str] = _SPECTRAL["cloud_mask"],
    min_observations: Optional[int] = _SPECTRAL["min_observations"],
    composite: Optional[str] = _SPECTRAL["composite"],
    spectral_indexes: list[str] = _SPECTRAL["indexes"],
    force: bool = typer.Option(False, "--force", help="Run every step again, finished or not"),
    dry_run: bool = typer.Option(False, "--dry_run", help="List the steps and what would happen to each, and run nothing"),
):
    """Run every step this config supports, then the grids, then Merge for each.

    Steps the config cannot support are skipped, with the reason. A step that
    fails does not stop the rest, and the command then exits 1. Running it again
    picks up where it left off: only steps that did not finish, or whose
    settings, inputs or earlier steps changed, are measured again. Results made
    with `verdance run` are not recorded, so a first full run replaces them.
    Each step's log is in <output.base_dir>/logs/run_all/.
    """
    from .optional.spectral_settings import resolve
    from .run_all import UNRECORDED, plan_steps, preview, run_steps, unrecorded_results

    cfg = _load_config_or_exit(config)
    chosen = {
        "source": spectral_source, "years": years, "months": months, "season_start": season_start, "season_end": season_end,
        "start_date": start_date, "end_date": end_date, "max_cloud": cloud_coverage, "cloud_mask": cloud_mask,
        "min_observations": min_observations, "composite": composite, "indexes": spectral_indexes,
    }
    try:
        if n_workers < 1:
            raise ValueError(f"--n_workers must be at least 1, got {n_workers}")
        satellite = resolve(cfg.spectral, **chosen)
        steps = plan_steps(
            cfg, buffers=tuple(buffers), rule_t3_buffer=rule_t3_buffer, rule_t30_buffer=rule_t30_buffer,
            rule_t3_metric=rule_t3_metric, rule_distance=rule_distance,
            grids=[g for g in grids if g != "none"] if grids else None, geo_level=geo_level, n_workers=n_workers,
            spectral=satellite, spectral_args=_spectral_args(chosen),
        )
    except ValueError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)
    if dry_run:
        if unrecorded_results(steps, cfg):
            typer.echo(UNRECORDED)
        lines = preview(steps, cfg, force=force)
        for name, text in lines:
            typer.echo(f"  {name:<20}  {text}")
        if any(name == "Spectral" and text == "to run" for name, text in lines):
            typer.echo(f"\nSatellite images: {_images_to_use(cfg, satellite)}")
        return
    raise typer.Exit(run_steps(steps, cfg, config, force=force))


@app.command()
def viz(
    config: Path = typer.Option(..., "--config", "-c", exists=True, dir_okay=False, readable=True, help="Path to study-area YAML config file"),
    port: int = typer.Option(8765, "--port", help="Port to serve the map on (0 = pick a free port)"),
    host: str = typer.Option("127.0.0.1", "--host", help="Interface to bind (default: this machine only)"),
    rebuild: bool = typer.Option(False, "--rebuild", help="Rebuild the map store even if outputs are unchanged"),
    no_browser: bool = typer.Option(False, "--no-browser", help="Don't open a browser tab"),
    no_trees: bool = typer.Option(False, "--no-trees", help="Skip loading trees (faster first build)"),
    log_level: str = typer.Option("INFO", "--log_level", help="Logging level"),
):
    """Open an interactive map of the results in <output.base_dir>.

    Shows whatever has been computed so far — module CSVs are read directly, so
    Merge is optional. The first start builds `database/viz.duckdb` (rebuilt
    automatically when outputs change); over SSH, forward the port
    (`ssh -L 8765:localhost:8765 host`) and open http://localhost:8765.
    """
    from .viz.catalog import build_catalog
    from .viz.server import serve
    from .viz.store import connect, ensure_store, read_meta
    from .viz.tiles import TileStore

    cfg = _load_config_or_exit(config)
    log_dir = Path(cfg.output.base_dir) / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    setup_logger(log_dir / "viz.log", log_level)
    try:
        catalog = build_catalog(cfg)
    except FileNotFoundError as e:
        typer.echo(f"Error: {e}", err=True)
        raise typer.Exit(1)
    path = ensure_store(catalog, rebuild=rebuild, include_trees=not no_trees)
    con = connect(path, read_only=True)
    try:
        meta = read_meta(con)
    finally:
        con.close()
    serve(TileStore(path, meta), host=host, port=port, open_browser=not no_browser)


def _vector_columns(path: Path, layer: str | None = None) -> set[str] | None:
    """Column names of a vector file without reading its features; None if it can't be read."""
    try:
        p = Path(path)
        if p.suffix.lower() in (".parquet", ".geoparquet"):
            import pyarrow.parquet as pq
            return set(pq.read_schema(p).names)
        import geopandas as gpd
        kwargs = {"layer": layer} if layer else {}
        return set(gpd.read_file(p, rows=0, **kwargs).columns)
    except Exception:
        return None


@app.command()
def validate(
    config: Path = typer.Option(..., "--config", "-c", exists=True, dir_okay=False, readable=True, help="Path to study-area YAML config file"),
):
    """Dry-run a config: load it, check input files and columns exist, and print the resolved settings.

    Catches the common first-run failures (bad YAML, missing data files, a
    geo_level column that isn't in the census file, a geographic CRS, missing
    Java) before a long Spark run starts. Exits non-zero if anything is wrong.
    """
    from .config.schema import building_source, is_open_buildings, is_osm, is_overture
    from .terrain import DEM_SOURCES

    cfg = _load_config_or_exit(config)
    errors: list[str] = []
    warnings: list[str] = []

    # Input files that are real paths (not remote-source sentinels like osm/overture)
    file_paths: list[tuple[str, str]] = [("data.census_boundaries", cfg.data.census_boundaries)]
    for name, value, is_remote in [
        ("data.buildings", cfg.data.buildings, building_source(cfg.data.buildings) is not None),
        ("data.parks_sites", cfg.data.parks_sites, is_osm(cfg.data.parks_sites) or is_overture(cfg.data.parks_sites)),
        ("data.parks_access", cfg.data.parks_access, is_osm(cfg.data.parks_access)),
        ("data.roads", cfg.data.roads, is_osm(cfg.data.roads)),
    ]:
        if value and not is_remote:
            file_paths.append((name, value))
    if cfg.data.road_nodes:
        file_paths.append(("data.road_nodes", cfg.data.road_nodes))
    for name, value in file_paths:
        if not Path(value).exists():
            errors.append(f"{name}: file not found: {value}")

    if cfg.data.trees_dir and not Path(cfg.data.trees_dir).exists():
        warnings.append(f"data.trees_dir: path not found (needed by the processes that use it): {cfg.data.trees_dir}")
    if cfg.data.chm_tiles_dir and not Path(cfg.data.chm_tiles_dir).is_dir():
        warnings.append(f"data.chm_tiles_dir: directory not found (needed by the processes that use it): {cfg.data.chm_tiles_dir}")

    # Local height files and local terrain rasters
    for spec in cfg.heights.sources:
        if spec.source == "file" and not Path(spec.options["path"]).exists():
            warnings.append(f"heights.sources[{spec.label}]: path not found: {spec.options['path']}")
    if cfg.terrain.source and cfg.terrain.source.strip().lower() not in DEM_SOURCES:
        if not Path(cfg.terrain.source).exists():
            warnings.append(f"terrain.source: local raster/directory not found: {cfg.terrain.source}")

    # Census columns: every geo_level (and any geo_level_names value) must be present
    if cfg.data.census_boundaries and Path(cfg.data.census_boundaries).exists():
        cols = _vector_columns(cfg.data.census_boundaries)
        if cols is None:
            warnings.append(f"Could not read columns of data.census_boundaries: {cfg.data.census_boundaries}")
        else:
            for level in cfg.columns.geo_levels:
                if level not in cols:
                    errors.append(f"columns.geo_levels: '{level}' is not a column of the census file (has: {sorted(cols)})")
            for level, name_col in cfg.columns.geo_level_names.items():
                if name_col not in cols:
                    warnings.append(f"columns.geo_level_names[{level}]: '{name_col}' is not in the census file")

    # Buildings id column, when buildings come from a file
    if cfg.data.buildings and building_source(cfg.data.buildings) is None and Path(cfg.data.buildings).exists():
        cols = _vector_columns(cfg.data.buildings, cfg.columns.building_layer)
        if cols is None:
            warnings.append(
                f"Could not read columns of data.buildings: {cfg.data.buildings}"
                + (f" (layer={cfg.columns.building_layer!r})" if cfg.columns.building_layer else "")
            )
        elif cfg.columns.building_id and cfg.columns.building_id not in cols:
            errors.append(f"columns.building_id: '{cfg.columns.building_id}' is not a column of the buildings file")

    # What the inputs themselves say they hold (verdance.validation)
    from .validation import (
        check_park_access_references,
        check_projection,
        check_tree_inventory,
        runnable_processes,
    )

    for level, message in (
        check_tree_inventory(cfg) + check_park_access_references(cfg) + check_projection(cfg)
    ):
        (errors if level == "error" else warnings).append(message)

    # Java is needed for every Spark-based process
    import os
    import shutil
    from .utils.constants import get_java_home

    java_home = get_java_home()
    has_java = bool((java_home and (Path(java_home) / "bin" / "java").exists()) or shutil.which("java"))
    if not has_java:
        warnings.append("No Java found (JAVA_HOME unset/invalid and `java` not on PATH) — Spark processes will fail. Install JDK 17.")

    # Earth Engine sources need authentication and a project
    from .optional.spectral_settings import resolve

    gee_height_sources = {s.source for s in cfg.heights.sources} & {"gba", "utglobus", "open_buildings_temporal", "ghs_built_h"}
    gee_sources = [n for n, v in [
        ("data.buildings: open_buildings", is_open_buildings(cfg.data.buildings)),
        ("data.canopy_height_ee_path", bool(cfg.data.canopy_height_ee_path)),
        ("satellite images", resolve(cfg.spectral, loading=True).source == "earth_engine"),
        (f"heights.sources ({sorted(gee_height_sources)})", bool(gee_height_sources)),
    ] if v]
    if gee_sources and not (cfg.gee_project or os.getenv("GEE_PROJECT_NAME")):
        warnings.append(f"Earth Engine sources configured ({gee_sources}) but no gee_project set — run `earthengine authenticate` and set gee_project")

    typer.echo(f"\nResolved config for '{cfg.study_area_name}':")
    typer.echo(f"  crs:        {cfg.crs}")
    typer.echo(f"  geo_levels: {cfg.columns.geo_levels}")
    typer.echo(f"  buildings:  {cfg.data.buildings}")
    typer.echo(f"  output:     {cfg.output.base_dir}")
    typer.echo(f"  heights:    {[s.label for s in cfg.heights.sources]}")
    # Which processes this config can actually run: only the boundaries are
    # required of every study, so a canopy-only config is complete for T30 and
    # incomplete for T300 at the same time, and saying so beats a reader
    # inferring it from which paths happen to be set.
    ready = runnable_processes(cfg)
    typer.echo(f"  ready for:  {[p for p, missing in ready.items() if not missing] or 'nothing'}")
    for process, missing in ready.items():
        if missing:
            typer.echo(f"    {process}: needs {'; '.join(missing)}")
    if cfg.dggs:
        typer.echo(f"  dggs:       {cfg.dggs} @ res {cfg.dggs_resolution}")

    for w in warnings:
        typer.echo(f"  ! {w}", err=True)
    if errors:
        for e in errors:
            typer.echo(f"  ✗ {e}", err=True)
        typer.echo(f"\n{len(errors)} error(s) found.", err=True)
        raise typer.Exit(1)
    typer.echo(f"\nConfig OK ({len(warnings)} warning(s)).")


@app.command()
def sample(
    config: Path = typer.Option(..., "--config", "-c", exists=True, dir_okay=False, readable=True, help="Path to study-area YAML config file"),
    size: int = typer.Option(..., "--size", help="How many reference units to examine in total"),
    strata: list[str] = typer.Option(..., "--strata", help="Column(s) defining a stratum; repeat per column (e.g. --strata city --strata built_form)"),
    table: Optional[Path] = typer.Option(None, "--table", help="Published table to sample from (default: database/T3_30_300_buildings.parquet)"),
    id_column: str = typer.Option("building_id", "--id_column", help="Column identifying a unit in that table"),
    allocation: str = typer.Option("proportional", "--allocation", help="proportional, equal or neyman"),
    seed: int = typer.Option(0, "--seed", help="Any integer; the draw is reproducible from it"),
    min_per_stratum: int = typer.Option(30, "--min_per_stratum", help="Fewest units any populated stratum may get"),
    holdout: list[str] = typer.Option([], "--holdout", help="City reserved for evaluation, never used for tuning; repeat per city"),
    city_column: Optional[str] = typer.Option(None, "--city_column", help="Column naming the city, required with --holdout"),
    note: str = typer.Option("", "--note", help="What this sample is for, recorded in the protocol"),
    out_dir: Optional[Path] = typer.Option(None, "--out_dir", help="Where to write protocol.json and sample.csv (default: <output>/assessment)"),
    log_level: str = typer.Option("INFO", "--log_level", help="Logging level"),
):
    """Draw a reference sample from a finished run, and write the protocol it was drawn under.

    The protocol records the strata, the allocation, the seed and the cities
    held out, plus a fingerprint of the table sampled. `verdance assess` redraws
    from it and reports whether the units examined are the units it chose — so a
    sample reshaped after the results were seen no longer passes as a held-out
    one. Fill in the reference columns of `sample.csv` from the field work, then
    hand it back to `verdance assess`.
    """
    cfg = _load_config_or_exit(config)
    log_dir = Path(cfg.output.base_dir) / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    setup_logger(log_dir / "sample.log", log_level)
    import pandas as pd

    from .assess.sampling import SampleDesign, draw_sample, frame_fingerprint, split_holdout, write_protocol

    frame = _published_table(cfg, table)
    if id_column not in frame.columns:
        typer.echo(f"Error: the table has no column '{id_column}'", err=True)
        raise typer.Exit(1)
    design = SampleDesign(
        strata=list(strata), size=size, allocation=allocation, seed=seed,
        holdout=list(holdout), city_column=city_column, min_per_stratum=min_per_stratum,
        created=date.today().isoformat(), note=note,
    )
    try:
        design.validate()
        if design.holdout:
            _, frame = split_holdout(frame, design)
            typer.echo(f"Sampling within the held-out cities only: {len(frame)} units")
        drawn = draw_sample(frame, design, id_column)
    except ValueError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(1)

    directory = Path(out_dir) if out_dir else Path(cfg.output.base_dir) / "assessment"
    directory.mkdir(parents=True, exist_ok=True)
    protocol_path = directory / "protocol.json"
    write_protocol(protocol_path, design, frame_fingerprint(frame, id_column))
    # The reference columns are written empty, for the field work to fill in.
    from .assess.components import CRITERIA

    for spec in CRITERIA.values():
        drawn[spec.reference_column] = pd.NA
    for column in ("survey_date", "source", "completeness"):
        drawn[column] = pd.NA
    sample_path = directory / "sample.csv"
    drawn.to_csv(sample_path, index=False)
    typer.echo(f"Drew {len(drawn)} units across {drawn['stratum'].nunique()} strata")
    for stratum, count in drawn["stratum"].value_counts().sort_index().items():
        typer.echo(f"  {stratum}: {count}")
    typer.echo(f"Protocol: {protocol_path}")
    typer.echo(f"Sample:   {sample_path}  (fill in {[s.reference_column for s in CRITERIA.values()]})")


@app.command()
def assess(
    config: Path = typer.Option(..., "--config", "-c", exists=True, dir_okay=False, readable=True, help="Path to study-area YAML config file"),
    reference: Optional[Path] = typer.Option(None, "--reference", exists=True, dir_okay=False, readable=True, help="Reference observations (CSV/parquet) with one row per examined unit"),
    protocol: Optional[Path] = typer.Option(None, "--protocol", exists=True, dir_okay=False, readable=True, help="The sampling protocol the sample was drawn under"),
    table: Optional[Path] = typer.Option(None, "--table", help="Published table to assess (default: database/T3_30_300_buildings.parquet)"),
    id_column: str = typer.Option("building_id", "--id_column", help="Column identifying a unit in both tables"),
    city_column: Optional[str] = typer.Option(None, "--city_column", help="Column naming the city, for per-city results"),
    min_examined: int = typer.Option(30, "--min_examined", help="Fewest reference units a comparable figure may rest on"),
    max_half_width: float = typer.Option(5.0, "--max_half_width", help="Widest half-interval, in percentage points, a comparable figure may carry"),
    out_dir: Optional[Path] = typer.Option(None, "--out_dir", help="Where to write assessment.json and assessment.md (default: <output>/assessment)"),
    log_level: str = typer.Option("INFO", "--log_level", help="Logging level"),
):
    """Assess a finished run against reference observations, and report where its evidence runs out.

    Without `--reference` it still runs: the settings-sensitivity half of the
    assessment needs no field work at all, and is the part that applies to every
    study — the same buildings read under the settings the rule leaves open.
    With reference observations it adds the component errors, the pass rate
    corrected for them, and a verdict for each part of the rule on whether the
    figure can carry a comparison between cities.
    """
    cfg = _load_config_or_exit(config)
    log_dir = Path(cfg.output.base_dir) / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    setup_logger(log_dir / "assess.log", log_level)
    import pandas as pd

    from .assess.report import EvidenceRule, assess_run, write_report
    from .assess.sampling import frame_fingerprint, read_protocol, split_holdout
    from .merge import local_target_record
    from .pipeline import WEIGHT_COLUMN

    table_path = Path(table) if table else _default_published_table_path(cfg)
    frame = _published_table(cfg, table_path, id_column=id_column)
    if table is None and id_column == "building_id" and id_column in frame.columns:
        frame = _enrich_assessment_settings(frame, Path(cfg.output.base_dir) / "database")
    design = None
    protocol_fp = None
    if protocol is not None:
        design, protocol_fp = read_protocol(protocol)
        if protocol_fp and id_column in frame.columns:
            fp_frame = (
                split_holdout(frame, design)[1]
                if (design is not None and design.holdout and design.city_column and design.city_column in frame.columns)
                else frame
            )
            current_fp = frame_fingerprint(fp_frame, id_column)
            if protocol_fp.get("digest") and current_fp.get("digest") != protocol_fp.get("digest"):
                msg = (
                    f"Published table fingerprint ({current_fp.get('digest')}, {current_fp.get('units')} units) "
                    f"differs from protocol ({protocol_fp.get('digest')}, {protocol_fp.get('units')} units) — "
                    "the run may have been re-executed since the sample was drawn"
                )
                logger.warning(msg)
                typer.echo(f"  ! {msg}", err=True)
    sample = frame.iloc[:0].copy()
    raw_examined_ids = None
    if reference is not None:
        observations = (
            pd.read_parquet(reference) if reference.suffix.lower() in (".parquet", ".geoparquet")
            else pd.read_csv(reference, dtype={id_column: "string"})
        )
        if id_column not in observations.columns:
            typer.echo(f"Error: the reference file has no column '{id_column}'", err=True)
            raise typer.Exit(1)
        raw_examined_ids = observations[id_column].astype("string")
        keep = [c for c in observations.columns if c not in frame.columns or c == id_column]
        merged = frame.assign(**{id_column: frame[id_column].astype("string")}).merge(
            observations[keep].assign(**{id_column: observations[id_column].astype("string")}),
            on=id_column, how="inner",
        )
        missed = len(observations) - len(merged)
        if missed:
            typer.echo(f"  ! {missed} reference unit(s) are not in the published table and were left out", err=True)
        sample = merged

    report = assess_run(
        frame, sample, design=design, id_column=id_column, city_column=city_column,
        weight_col=WEIGHT_COLUMN if cfg.weights.column else None,
        value_columns=_assessment_value_columns(frame.columns, table_path),
        rule=EvidenceRule(min_examined=min_examined, max_half_width=max_half_width / 100),
        local_target=local_target_record(cfg),
        examined_ids=raw_examined_ids,
    )
    paths = write_report(Path(out_dir) if out_dir else Path(cfg.output.base_dir) / "assessment", report)
    span = report["sensitivity"]["span"]
    if span.get("points") is not None:
        typer.echo(
            f"Pass rate across {span['combinations']} setting combinations: "
            f"{span['lowest']:.1f}% to {span['highest']:.1f}% ({span['points']:.1f} points)"
        )
    if len(sample):
        for flag, result in report["criteria"].items():
            if not result.get("available"):
                continue
            verdict = "comparable" if result["evidence"]["sufficient"] else "not comparable"
            typer.echo(f"  {result['label']}: {result['examined']} examined, {verdict}")
    else:
        typer.echo("  ! No reference observations given: component accuracy was not assessed", err=True)
    typer.echo(f"Report: {paths['markdown']}")


def _default_published_table_path(cfg) -> Path:
    """Resolve the default per-building published table, falling back to DGGS merges when present."""
    from .pipeline import unit_output_name

    db = Path(cfg.output.base_dir) / "database"
    if cfg.dggs and cfg.dggs_resolution is not None:
        dggs_path = db / f"{unit_output_name('T3_30_300_buildings', cfg.dggs, cfg.dggs_resolution)}.parquet"
        if dggs_path.exists():
            return dggs_path
    census_path = db / "T3_30_300_buildings.parquet"
    if census_path.exists():
        return census_path
    dggs_candidates = sorted(db.glob("T3_30_300_buildings_*.parquet"))
    if dggs_candidates:
        return dggs_candidates[0]
    return census_path


def _published_table(cfg, table: Optional[Path], *, id_column: str = "building_id"):
    """The run's published per-building table, or whichever table was named."""
    import pandas as pd

    path = Path(table) if table else _default_published_table_path(cfg)
    if not path.exists():
        typer.echo(f"Error: no published table at {path} — run Merge first, or pass --table", err=True)
        raise typer.Exit(1)
    if path.suffix.lower() in (".parquet", ".geoparquet"):
        return pd.read_parquet(path)
    return pd.read_csv(path, dtype={id_column: "string"})


def _enrich_assessment_settings(frame, db_dir: Path):
    """Attach sibling module measurement columns from `database/` for multi-setting sensitivity.

    `T3_30_300_buildings.parquet` carries only the single setting chosen for the
    rule (one distance metric, one canopy source, one T3 buffer), whereas Merge
    consolidates every available buffer/distance/visibility/building-canopy
    parquet beside it. Joining those missing measurement columns lets
    `verdance assess` measure the true span across every setting the run
    produced.

    T3's `rdd` join writes no row for a building with no tree in range, so those
    absences are filled with 0 exactly where Merge fills them. Left null they
    would read as unknown, and the setting's pass rate would be taken over the
    buildings that have trees.
    """
    import re
    import pandas as pd

    from .merge import zero_fill_licences
    from .utils.manifest import _code_str, read_module_status

    out = frame.copy()
    out["building_id"] = out["building_id"].astype("string")

    def _left_join(path: Path, rename: dict[str, str] | None = None, want: tuple[str, ...] | None = None) -> None:
        nonlocal out
        if not path.exists():
            return
        try:
            other = pd.read_parquet(path)
        except Exception:
            return
        if "building_id" not in other.columns:
            return
        if rename:
            other = other.rename(columns={k: v for k, v in rename.items() if k in other.columns})
        cols = [
            c for c in other.columns
            if c != "building_id" and c not in out.columns and (want is None or c in want)
        ]
        if not cols:
            return
        other = other[["building_id", *cols]].assign(building_id=other["building_id"].astype("string"))
        other = other.drop_duplicates(subset=["building_id"])
        out = out.merge(other, on="building_id", how="left")

    _left_join(db_dir / "T300.parquet", want=("distance_euclidean", "distance_manhattan"))
    for p in sorted(db_dir.glob("T3_*m.parquet")):
        m = re.fullmatch(r"T3_(\d+)m\.parquet", p.name)
        if m:
            column = f"tree_count_{m.group(1)}m"
            if column in out.columns:
                continue
            _left_join(p, want=(column,))
            if column not in out.columns or not out[column].isna().any():
                continue
            buffer = int(m.group(1))
            licence = zero_fill_licences(db_dir.parent, [buffer], set(out.columns)).get(buffer)
            if licence is not None:
                codes = out[licence.level].map(lambda v: _code_str(v) if pd.notna(v) else None)
                counts = pd.to_numeric(out[column], errors="coerce")
                out[column] = counts.mask(counts.isna() & codes.isin(licence.codes), 0)
            elif read_module_status(db_dir.parent / "T3", f"{buffer}m").query_method not in (None, "sql"):
                logger.warning(
                    f"T3 at {buffer} m left out the buildings with no tree in range and does not record which "
                    "regions that covers, so this setting is left out of the assessment"
                )
                out = out.drop(columns=column)
    for p in sorted(db_dir.glob("T30_buildings_*m.parquet")):
        m = re.fullmatch(r"T30_buildings_(\d+)m\.parquet", p.name)
        if m:
            b = m.group(1)
            _left_join(p, rename={"canopy_cover": f"building_canopy_cover_{b}m"}, want=(f"building_canopy_cover_{b}m",))
    for p in sorted(db_dir.glob("Visibility_*m.parquet")):
        m = re.fullmatch(r"Visibility_(\d+)m\.parquet", p.name)
        if m:
            b = m.group(1)
            _left_join(
                p,
                rename={"visible_trees": f"visible_trees_{b}m", "visible_trees_ground": f"visible_trees_ground_{b}m"},
                want=(f"visible_trees_{b}m", f"visible_trees_ground_{b}m"),
            )
    return out


def _assessment_value_columns(columns, table_path: Path | None = None) -> dict[str, str]:
    """Which published column holds each criterion's own measurement, for the error table.

    Reads `verdance_rule` metadata from the parquet first so the measurement
    error table matches the exact columns `meets_3`/`meets_30`/`meets_300` were
    evaluated against, falling back to `available_settings` only when metadata
    is absent (e.g. a CSV table).
    """
    from .assess.sensitivity import available_settings
    from .merge import read_rule_metadata

    col_set = set(columns)
    chosen: dict[str, str] = {}
    if table_path is not None and table_path.exists() and table_path.suffix.lower() in (".parquet", ".geoparquet"):
        meta = read_rule_metadata(table_path) or {}
        for meta_key, flag in (("t3_col", "meets_3"), ("t30_col", "meets_30"), ("distance_col", "meets_300")):
            col = meta.get(meta_key)
            if col and col in col_set:
                chosen[flag] = col

    settings = available_settings(columns)
    for criterion, flag in (("3", "meets_3"), ("30", "meets_30"), ("300", "meets_300")):
        if flag not in chosen and settings.get(criterion):
            chosen[flag] = next(iter(settings[criterion].values()))
    return chosen


def main():
    app()


if __name__ == "__main__":
    main()
