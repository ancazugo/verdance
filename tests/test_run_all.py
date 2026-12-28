"""`verdance run-all`: which steps a config gets, in what order, and which are reused next time."""

import json
import os
from types import SimpleNamespace

import pytest
import yaml
from typer.testing import CliRunner

from verdance import cli
from verdance.config.loader import load_config
from verdance.run_all import plan_steps, run_steps
from verdance.utils.manifest import write_run_manifest

CENSUS_STEPS = [
    "Trees", "Heights", "T300", "T3_50m", "T3_100m", "T30_buildings_50m", "T30_buildings_100m",
    "T30", "Tree_count", "Spectral", "Visibility_50m", "Visibility_100m", "Merge",
]


@pytest.fixture(autouse=True)
def _no_project(monkeypatch):
    monkeypatch.delenv("GEE_PROJECT_NAME", raising=False)


def _raw(tmp_path, **changes):
    raw = {
        "study_area_name": "Testville", "crs": "EPSG:27700",
        "data": {
            "buildings": "b.gpkg", "parks_sites": "p.gpkg", "parks_access": "p.gpkg", "roads": "r.gpkg",
            "census_boundaries": "c.gpkg", "trees_dir": str(tmp_path / "trees"), "meta_chm": "v2",
        },
        "columns": {"geo_levels": ["DIST", "TRACT"], "building_id": "id"},
        "output": {"base_dir": str(tmp_path / "out")},
        "gee_project": "a-project", "gee_boundaries_asset": "projects/x/assets/y",
    }
    for key, value in changes.items():
        raw[key] = {**raw.get(key, {}), **value} if isinstance(value, dict) else value
    return raw


def _config(tmp_path, **changes):
    path = tmp_path / "config.yaml"
    path.write_text(yaml.safe_dump(_raw(tmp_path, **changes)))
    return load_config(path), path


class Runner:
    """Stands in for `subprocess.run`, leaving the files each real step leaves."""

    def __init__(self, cfg, exit_codes=None, failed_regions=()):
        self.cfg, self.calls = cfg, []
        self.exit_codes, self.failed_regions = exit_codes or {}, failed_regions

    def __call__(self, command, **_):
        args = command[command.index("run") + 1:]
        option = lambda name: args[args.index(name) + 1] if name in args else None  # noqa: E731
        process, buffer = option("-p"), option("--buffer")
        grid = f"_{option('--dggs')}_{option('--dggs_resolution')}" if option("--dggs") != "none" else ""
        name = process + (f"_{buffer}m" if buffer else "") + grid
        self.calls.append(name)
        code = self.exit_codes.get(name, 0)
        base = self.cfg.output.base_dir
        db = os.path.join(base, "database")
        os.makedirs(db, exist_ok=True)
        if code == 0 and process == "Merge":
            open(os.path.join(db, f"T3_30_300_spectral{grid}.parquet"), "w").close()
        elif code == 0 and process == "Heights":
            open(os.path.join(db, "building_heights_abc.parquet"), "w").close()
        elif code == 0:
            failed = ["D1"] if name in self.failed_regions else []
            folder = self.cfg.data.trees_dir if process == "Trees" else os.path.join(base, process + grid)
            os.makedirs(folder, exist_ok=True)
            if process == "Trees":
                open(os.path.join(folder, "trees_D0.parquet"), "w").close()
            write_run_manifest(folder, process, ["D0", *failed], ["D0"], failed,
                               extra={"buffer": int(buffer)} if buffer else None)
        return SimpleNamespace(returncode=code)


def _run(cfg, path, runner=None, force=False, **options):
    runner = runner or Runner(cfg)
    runner.calls.clear()
    code = run_steps(plan_steps(cfg, **options), cfg, path, force=force, runner=runner)
    return code, runner.calls


def _plan(cfg, **options):
    return {s.name: s for s in plan_steps(cfg, **options)}


def test_plan_order_and_grid_steps(tmp_path):
    cfg, _ = _config(tmp_path)
    steps = plan_steps(cfg)
    assert [s.name for s in steps] == CENSUS_STEPS + [
        f"{p}_{g}" for g in ("h3_8", "h3_9") for p in ("T30", "Tree_count", "Spectral", "Merge")
    ]
    assert not [s for s in steps if s.skip]
    for s in steps[:len(CENSUS_STEPS)]:
        assert s.args[s.args.index("--dggs") + 1] == "none", s.name
    grid = _plan(cfg)["Merge_h3_9"]
    assert "--dggs h3 --dggs_resolution 9" in " ".join(grid.args)
    assert "--t3_buffers 50 --t3_buffers 100" in " ".join(grid.args)


def test_every_step_runs_after_what_it_reads(tmp_path):
    cfg, _ = _config(tmp_path)
    steps = _plan(cfg)
    assert "Trees" in steps["T3_50m"].after and "Trees" in steps["Tree_count_h3_8"].after
    assert {"Trees", "Heights"} <= set(steps["Visibility_50m"].after)
    assert "Trees" not in steps["T30"].after  # canopy comes from meta_chm
    assert steps["Spectral_h3_8"].after == ("Spectral",)
    assert {"T300", "T3_50m", "T3_100m", "T30_h3_8", "Tree_count_h3_8", "Spectral_h3_8"} <= set(steps["Merge_h3_8"].after)
    assert "T30" not in steps["Merge_h3_8"].after
    names = list(steps)
    assert all(names.index(a) < names.index(s.name) for s in steps.values() for a in s.after)


def test_canopy_from_trees_waits_for_the_trees(tmp_path):
    cfg, _ = _config(tmp_path, data={"meta_chm": None})
    assert "Trees" in _plan(cfg)["T30"].after and "Trees" in _plan(cfg)["T30_buildings_50m"].after


def test_unsupported_steps_are_skipped_with_the_reason(tmp_path):
    cfg, path = _config(tmp_path, data={"roads": None}, gee_boundaries_asset=None, spectral={"source": "earth_engine"})
    steps = _plan(cfg)
    assert "data.roads" in steps["T300"].skip
    assert "T300" in steps["Merge"].skip and "T300" in steps["Merge_h3_8"].skip
    assert "gee_boundaries_asset" in steps["Spectral"].skip and "Spectral" in steps["Spectral_h3_8"].skip
    assert steps["T30"].skip is None
    code, calls = _run(cfg, path)
    assert code == 0 and not {"T300", "Merge", "Spectral"} & set(calls)


def test_steps_needing_earth_engine_are_skipped_without_a_project(tmp_path, monkeypatch):
    cfg, _ = _config(tmp_path, gee_project=None, spectral={"source": "earth_engine"})
    steps = _plan(cfg)
    assert "gee_project" in steps["Spectral"].skip
    assert "gee_project" in steps["Visibility_50m"].skip  # its default terrain is on Earth Engine
    assert steps["Merge"].skip is None
    monkeypatch.setenv("GEE_PROJECT_NAME", "a-project")
    assert _plan(cfg)["Spectral"].skip is None


def test_config_dggs_still_gets_census_results(tmp_path):
    cfg, _ = _config(tmp_path, dggs="s2", dggs_resolution=13)
    steps = _plan(cfg)
    assert "--dggs none" in " ".join(steps["T30"].args) and "--dggs none" in " ".join(steps["Spectral"].args)
    assert [n for n in steps if n.startswith("Merge")] == ["Merge", "Merge_h3_8", "Merge_h3_9", "Merge_s2_13"]
    cfg, _ = _config(tmp_path, dggs="h3", dggs_resolution=9)
    assert [n for n in _plan(cfg) if n.startswith("Merge")] == ["Merge", "Merge_h3_8", "Merge_h3_9"]


def test_no_grids_means_no_grids(tmp_path):
    cfg, _ = _config(tmp_path, dggs="s2", dggs_resolution=13)
    assert [n for n in _plan(cfg, grids=[]) if n.startswith("Merge")] == ["Merge"]


def test_rule_choices_reach_every_merge(tmp_path):
    cfg, _ = _config(tmp_path)
    steps = _plan(cfg, rule_t3_metric="visibility", rule_distance="network")
    for name in ("Merge", "Merge_h3_9"):
        assert "--rule_t3_metric visibility" in " ".join(steps[name].args)
        assert "--rule_distance network" in " ".join(steps[name].args)
    assert "--rule" not in " ".join(steps["T300"].args)


def test_counting_trees_in_view_needs_visibility(tmp_path, monkeypatch):
    monkeypatch.setattr("verdance.run_all._why_unsupported", lambda cfg, p, source: "no heights" if p == "Visibility" else None)
    cfg, _ = _config(tmp_path)
    assert "Visibility_50m" in _plan(cfg, rule_t3_metric="visibility")["Merge"].skip
    assert _plan(cfg)["Merge"].skip is None


def test_results_made_by_hand_are_announced_before_they_are_replaced(tmp_path, capsys):
    cfg, path = _config(tmp_path)
    assert _run(cfg, path)[0] == 0
    assert "measured again" not in capsys.readouterr().out  # nothing there before
    (tmp_path / "out" / "logs" / "run_all.json").unlink()
    result = _invoke("run-all", "-c", str(path), "--dry_run")
    assert "no record of a full run" in result.output and "measured again" in result.output
    assert _run(cfg, path)[0] == 0
    assert "measured again" in capsys.readouterr().out
    assert "measured again" not in _invoke("run-all", "-c", str(path), "--dry_run").output


def test_users_own_trees_are_never_resegmented(tmp_path):
    cfg, path = _config(tmp_path)
    (tmp_path / "trees").mkdir()
    (tmp_path / "trees" / "register.gpkg").write_text("mine")
    assert "already holds" in _plan(cfg)["Trees"].skip
    assert _plan(cfg)["T3_50m"].skip is None
    _, calls = _run(cfg, path)
    assert "Trees" not in calls and "T3_50m" in calls


def test_a_tree_file_is_never_resegmented(tmp_path):
    (tmp_path / "trees.gpkg").write_text("mine")
    cfg, _ = _config(tmp_path, data={"trees_dir": str(tmp_path / "trees.gpkg")})
    assert "already holds" in _plan(cfg)["Trees"].skip


def test_interrupted_trees_are_finished_not_taken_for_the_users_own(tmp_path):
    """Trees writes its manifest last, so a stopped run leaves files and no manifest."""
    cfg, path = _config(tmp_path)

    class Stopped(Runner):
        def __call__(self, command, **_):
            (tmp_path / "trees").mkdir()
            (tmp_path / "trees" / "trees_D0.parquet").write_text("half")
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _run(cfg, path, Stopped(cfg))
    assert _plan(cfg)["Trees"].skip is None
    assert _run(cfg, path)[1][0] == "Trees"


def test_finished_steps_are_skipped_on_the_second_run(tmp_path):
    cfg, path = _config(tmp_path)
    code, calls = _run(cfg, path)
    assert code == 0 and len(calls) == 21
    assert _run(cfg, path) == (0, [])
    assert len(_run(cfg, path, force=True)[1]) == 21


def test_changed_setting_reruns_and_new_grid_does_not_rerun_census(tmp_path):
    cfg, path = _config(tmp_path)
    _run(cfg, path)
    cfg, path = _config(tmp_path, grids=["h3_8", "h3_9", "h3_7"], study_area_name="Renamed")
    assert _run(cfg, path)[1] == ["T30_h3_7", "Tree_count_h3_7", "Spectral_h3_7", "Merge_h3_7"]
    cfg, path = _config(tmp_path, park_min_area_ha=1.0)
    assert "T300" in _run(cfg, path)[1]


def test_changed_option_reruns_only_the_steps_that_take_it(tmp_path):
    cfg, path = _config(tmp_path)
    _run(cfg, path)
    calls = _run(cfg, path, spectral_args=("--cloud_coverage", "60.0"))[1]
    assert calls == ["Spectral", "Merge", "Spectral_h3_8", "Merge_h3_8", "Spectral_h3_9", "Merge_h3_9"]


def test_more_workers_do_not_rerun_anything(tmp_path):
    cfg, path = _config(tmp_path)
    _run(cfg, path)
    assert "--n_workers 8" in " ".join(_plan(cfg, n_workers=8)["Trees"].args)
    assert _run(cfg, path, n_workers=8) == (0, [])


def test_step_reruns_when_what_it_reads_finished_later(tmp_path):
    cfg, path = _config(tmp_path)
    _run(cfg, path)
    record = tmp_path / "out" / "logs" / "run_all.json"
    steps = json.loads(record.read_text())
    del steps["T300"]
    record.write_text(json.dumps(steps))
    assert _run(cfg, path)[1] == ["T300", "Merge", "Merge_h3_8", "Merge_h3_9"]


def test_step_reruns_when_its_output_was_replaced_or_deleted(tmp_path):
    """A `verdance run` by hand with other flags leaves other results in the same place."""
    cfg, path = _config(tmp_path)
    _run(cfg, path)
    os.utime(tmp_path / "out" / "T3" / "_manifest_50m.json", ns=(1, 1))
    (tmp_path / "out" / "T30" / "_manifest.json").unlink()
    calls = _run(cfg, path)[1]
    assert [c for c in calls if not c.startswith("Merge")] == ["T3_50m", "T30"]


def test_step_reruns_when_the_users_tree_files_change(tmp_path):
    cfg, path = _config(tmp_path)
    (tmp_path / "trees").mkdir()
    (tmp_path / "trees" / "register.gpkg").write_text("mine")
    _run(cfg, path)
    (tmp_path / "trees" / "register.gpkg").write_text("mine, corrected")
    calls = _run(cfg, path)[1]
    assert {"T3_50m", "T3_100m", "Tree_count", "Visibility_50m", "Merge"} <= set(calls)
    assert not {"T300", "Heights", "T30", "Spectral"} & set(calls)


def test_changed_inputs_rebuild_the_cache_once(tmp_path):
    """`verdance run` refuses a cache made from other inputs; here every result is measured again anyway."""
    from verdance.utils import provenance

    cfg, path = _config(tmp_path)
    db = tmp_path / "out" / "database"
    provenance.write_provenance(db, {**provenance.input_provenance(cfg), "context_buffer": 1})
    rebuilt = []

    class Rebuilding(Runner):
        def __call__(self, command, **kwargs):
            result = super().__call__(command, **kwargs)
            if "--rebuild_cache" in command:
                rebuilt.append(self.calls[-1])
                provenance.write_provenance(db, provenance.input_provenance(self.cfg))
            return result

    _run(cfg, path, Rebuilding(cfg))
    assert rebuilt == ["Heights"]


def test_partial_step_is_not_recorded_as_finished(tmp_path, capsys):
    cfg, path = _config(tmp_path)
    code, calls = _run(cfg, path, Runner(cfg, failed_regions=["T300"]))
    assert code == 1 and "Merge" in calls
    assert "T300" in capsys.readouterr().out
    code, calls = _run(cfg, path)
    assert code == 0 and calls == ["T300", "Merge", "Merge_h3_8", "Merge_h3_9"]


def _old_file(folder, name):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text("old")


def test_files_of_an_earlier_split_are_set_aside(tmp_path):
    """Merge reads a whole folder, so files split by another level would count every area twice."""
    cfg, path = _config(tmp_path)
    out = tmp_path / "out"
    _old_file(out / "Tree_count", "Tree_count_T1.csv")
    _old_file(out / "T3", "T3_T1_50m.csv")
    _old_file(out / "T3", "T3_T1_200m.csv")  # a distance this run does not measure
    runner = Runner(cfg)

    def measure(command, **kwargs):
        done = runner(command, **kwargs)
        if "Tree_count" in command and "none" in command:
            (out / "Tree_count" / "Tree_count_D0.csv").write_text("new")
            # a file server's clock can run behind this machine's
            os.utime(out / "Tree_count" / "Tree_count_D0.csv", (1_600_000_000, 1_600_000_000))
        return done

    assert run_steps(plan_steps(cfg), cfg, path, runner=measure) == 0
    assert [f.name for f in (out / "Tree_count").glob("*.csv")] == ["Tree_count_D0.csv"]
    assert (out / "Tree_count" / "earlier" / "Tree_count_T1.csv").read_text() == "old"
    assert [f.name for f in (out / "T3").glob("*.csv")] == ["T3_T1_200m.csv"]


def test_trees_of_an_earlier_split_are_set_aside(tmp_path):
    cfg, path = _config(tmp_path)
    _old_file(tmp_path / "trees", "trees_T1.parquet")
    write_run_manifest(tmp_path / "trees", "Trees", ["T1"], ["T1"], [])
    assert _run(cfg, path)[0] == 0
    assert [f.name for f in (tmp_path / "trees").glob("*.parquet")] == ["trees_D0.parquet"]


def test_a_step_that_crashes_leaves_earlier_files_alone(tmp_path):
    cfg, path = _config(tmp_path)
    _old_file(tmp_path / "out" / "T30", "T30_T1.csv")
    assert _run(cfg, path, Runner(cfg, exit_codes={"T30": 1}))[0] == 1
    assert (tmp_path / "out" / "T30" / "T30_T1.csv").exists()


def test_failure_continues_and_exits_1(tmp_path, capsys):
    cfg, path = _config(tmp_path)
    code, calls = _run(cfg, path, Runner(cfg, exit_codes={"Visibility_50m": 3}))
    assert code == 1 and calls[-1] == "Merge_h3_9"
    line = next(x for x in capsys.readouterr().out.splitlines() if "Visibility_50m" in x and "failed" in x)
    assert "Visibility_50m.log" in line
    assert _run(cfg, path)[1] == ["Visibility_50m", "Merge", "Merge_h3_8", "Merge_h3_9"]


def test_steps_read_the_config_as_it_was_at_the_start(tmp_path):
    """Editing the config during an hours-long run must not mix two settings in one set of results."""
    cfg, path = _config(tmp_path)
    seen = []

    class Editing(Runner):
        def __call__(self, command, **kwargs):
            seen.append(open(command[command.index("-c") + 1]).read())
            path.write_text("changed: true")
            return super().__call__(command, **kwargs)

    _run(cfg, path, Editing(cfg))
    assert len(set(seen)) == 1 and "Testville" in seen[0]


def test_rule_buffers_must_be_among_the_buffers(tmp_path):
    cfg, _ = _config(tmp_path)
    with pytest.raises(ValueError, match="rule_t3_buffer"):
        plan_steps(cfg, buffers=(100,))
    with pytest.raises(ValueError, match="rule_t30_buffer"):
        plan_steps(cfg, rule_t30_buffer=75)
    assert "--rule_t30_buffer 100" in " ".join(_plan(cfg, rule_t30_buffer=100)["Merge"].args)


def test_geo_level_reaches_the_steps_that_split_the_work(tmp_path):
    cfg, _ = _config(tmp_path)
    steps = _plan(cfg, geo_level="TRACT")
    assert "--geo_level TRACT" in " ".join(steps["T3_50m"].args)
    assert "--geo_level" not in steps["Merge"].args and "--geo_level" not in steps["Heights"].args


@pytest.mark.parametrize("bad", ["h3", "h3_99", "hex_8", 8])
def test_grids_are_validated(tmp_path, bad):
    with pytest.raises(ValueError, match="grids"):
        _config(tmp_path, grids=[bad])


def test_grids_default_and_none(tmp_path):
    assert _config(tmp_path)[0].grids == ["h3_8", "h3_9"]
    cfg, _ = _config(tmp_path, grids=[])
    assert list(_plan(cfg)) == CENSUS_STEPS
    assert [n for n in _plan(cfg, grids=["s2_13"]) if n.startswith("Merge")] == ["Merge", "Merge_s2_13"]


def _invoke(*args):
    return CliRunner().invoke(cli.app, [str(a) for a in args])


def test_dry_run_lists_the_steps_and_runs_none(tmp_path):
    _, path = _config(tmp_path, data={"roads": None})
    res = _invoke("run-all", "-c", path, "--dry_run", "--grids", "none", "--cloud_coverage", "60")
    assert res.exit_code == 0, res.output
    assert "data.roads" in res.output and "T30_buildings_50m" in res.output and "h3_8" not in res.output
    assert not (tmp_path / "out" / "logs" / "run_all.json").exists()


@pytest.mark.parametrize("option, value", [
    ("--grids", "h3_99"), ("--rule_t3_buffer", "75"), ("--geo_level", "WARD"), ("--cloud_coverage", "200"),
    ("--buffers", "-5"),
])
def test_bad_options_are_one_line_errors(tmp_path, option, value):
    _, path = _config(tmp_path)
    res = _invoke("run-all", "-c", path, option, value, "--dry_run")
    assert res.exit_code == 1 and "Error" in res.output


def test_dggs_none_overrides_the_config(tmp_path, monkeypatch):
    """The census half of a full run, on a config that names a grid."""
    seen = {}
    monkeypatch.setattr("verdance.utils.sedona_config.get_spark", lambda: None)
    monkeypatch.setattr("verdance.merge.merge_output_csv", lambda *a, **k: seen.update(k))
    monkeypatch.setattr("verdance.merge.process_data", lambda *a, **k: None)
    _, path = _config(tmp_path, dggs="h3", dggs_resolution=9)
    assert _invoke("run", "-c", path, "-p", "Merge", "--dggs", "none").exit_code == 0
    assert seen["dggs"] is None and seen["dggs_resolution"] is None
    res = _invoke("run", "-c", path, "-p", "Merge", "--dggs", "none", "--dggs_resolution", "8")
    assert res.exit_code == 1


def _stale_cache(tmp_path):
    """A study whose boundary file was replaced after `database/` was built from the old one."""
    import geopandas as gpd
    from shapely.geometry import box

    from verdance.utils import provenance

    source = tmp_path / "c.gpkg"
    old = gpd.GeoDataFrame({"DIST": ["OLD"], "TRACT": ["T"]}, geometry=[box(0, 0, 10, 10)], crs="EPSG:27700")
    new = gpd.GeoDataFrame({"DIST": ["NEW"], "TRACT": ["T"]}, geometry=[box(50, 0, 60, 10)], crs="EPSG:27700")
    old.to_file(source)
    cfg, _ = _config(tmp_path, data={"census_boundaries": str(source)})
    db = tmp_path / "out" / "database"
    db.mkdir(parents=True)
    old.to_parquet(db / "census_boundaries.parquet")
    provenance.write_provenance(db, provenance.input_provenance(cfg))
    assert list(cli._current_boundaries(cfg, db)["DIST"]) == ["OLD"]
    source.unlink()
    new.to_file(source)
    return cfg, db


def test_trees_follow_a_replaced_boundary_file(tmp_path, monkeypatch):
    """Trees runs before the step that rebuilds the cache, so it must not take the old regions from it."""
    cfg, db = _stale_cache(tmp_path)
    seen = []
    monkeypatch.setattr("verdance.optional.tree_segmentation.process_geo_code",
                        lambda level, code, cfg, boundaries, **_: seen.append(code) or boundaries)
    cli._run_trees(cfg, "DIST", None, 1, True)
    assert [c for c in seen if c != "context"] == ["NEW"]


def test_satellite_raster_follows_a_replaced_boundary_file(tmp_path, monkeypatch):
    cfg, db = _stale_cache(tmp_path)
    seen = []
    monkeypatch.setattr("verdance.optional.spectral_raster.download_spectral_raster",
                        lambda boundary, path, params, **_: seen.extend(boundary["DIST"]) or path)
    cli._save_spectral_raster(cfg, db, {}, True)
    assert seen == ["NEW"]


@pytest.mark.parametrize("fails, code", [({"D0"}, 0), ({"D0", "D1"}, 1)])
def test_run_exits_1_when_every_region_failed(tmp_path, monkeypatch, fails, code):
    import geopandas as gpd
    import shapely

    census = gpd.GeoDataFrame({"DIST": ["D0", "D1"], "TRACT": ["T0", "T1"]},
                              geometry=[shapely.box(0, 0, 1, 1), shapely.box(1, 0, 2, 1)], crs=27700)
    base = tmp_path / "out"
    dirs = {k: base / k for k in ("t3", "t30", "t30_buildings", "t300", "tree_count", "visibility_vector")}
    monkeypatch.setattr("verdance.utils.sedona_config.get_spark", lambda: None)
    monkeypatch.setattr("verdance.pipeline.load_tables",
                        lambda *a, **k: {"output_dirs": {**dirs, "base": base}, "census_boundaries_gdf": census})
    monkeypatch.setattr("verdance.api.run_process_code",
                        lambda process, args, region: None if region in fails else object())
    _, path = _config(tmp_path)
    assert _invoke("run", "-c", path, "-p", "T3", "--buffer", "50").exit_code == code
    # what did and did not work is on record either way
    assert set(json.loads((base / "t3" / "_manifest_50m.json").read_text())["failed"]) == fails
