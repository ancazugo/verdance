"""Identifying which results are comparable: input-cache provenance and per-module parameters.

Plan item 2's second bullet and its acceptance. Each test states the mixing it
prevents, because a provenance check that fires on nothing worth firing on is
only a nuisance:

- Changing the footprints at the same path leaves the per-region CSVs measuring
  identifiers the new cache no longer holds. The merge consolidates them
  anyway, into one table describing two cities.
- Changing a method parameter and retrying one region leaves the other regions
  measured at the old threshold, with nothing in the manifest saying which.
- An output written before any of this was recorded cannot be shown to match
  *or* to differ, which is not the same as matching.
"""

import json

import geopandas as gpd
import pandas as pd
import pytest
from loguru import logger
from shapely.geometry import LineString, Point, box

from verdance.config.schema import ColumnMapping, DataPaths, OutputPaths, VerdanceConfig
from verdance.pipeline import check_input_cache
from verdance.utils import provenance as prov
from verdance.utils.manifest import read_module_status, stale_regions, write_run_manifest

CRS = "EPSG:27700"


@pytest.fixture
def warnings_during():
    from contextlib import contextmanager

    @contextmanager
    def _collect():
        captured: list[str] = []
        sink = logger.add(captured.append, level="WARNING", format="{message}")
        try:
            yield captured
        finally:
            logger.remove(sink)

    return _collect


def _write_inputs(tmp_path, *, buildings=("b1", "b2"), crs=CRS, network_type="walk"):
    """Real input files plus a config pointing at them."""
    gpd.GeoDataFrame({"district": ["D1"]}, geometry=[box(0, 0, 100, 100)], crs=CRS) \
        .to_parquet(tmp_path / "census.parquet")
    gpd.GeoDataFrame(
        {"id": list(buildings)},
        geometry=[Point(10 + 10 * i, 10) for i in range(len(buildings))], crs=CRS,
    ).to_parquet(tmp_path / "buildings.parquet")
    gpd.GeoDataFrame({"id": ["p1"]}, geometry=[box(60, 60, 90, 90)], crs=CRS) \
        .to_parquet(tmp_path / "parks.parquet")
    gpd.GeoDataFrame({"id": ["p1"]}, geometry=[Point(60, 60)], crs=CRS) \
        .to_parquet(tmp_path / "access.parquet")
    gpd.GeoDataFrame(geometry=[LineString([(0, 0), (100, 100)])], crs=CRS) \
        .to_parquet(tmp_path / "roads.parquet")
    from verdance.config.schema import OSMConfig
    return VerdanceConfig(
        study_area_name="t", crs=crs,
        data=DataPaths(
            buildings=str(tmp_path / "buildings.parquet"),
            parks_sites=str(tmp_path / "parks.parquet"),
            parks_access=str(tmp_path / "access.parquet"),
            roads=str(tmp_path / "roads.parquet"),
            census_boundaries=str(tmp_path / "census.parquet"),
        ),
        columns=ColumnMapping(geo_levels=["district"], building_id="id", park_id="id"),
        output=OutputPaths(base_dir=str(tmp_path / "out")),
        osm=OSMConfig(network_type=network_type),
        context_buffer=0,
    )


def _build_cache(cfg, tmp_path):
    from verdance.pipeline import _setup_parquet_files

    db_dir = tmp_path / "out" / "database"
    db_dir.mkdir(parents=True, exist_ok=True)
    _setup_parquet_files(cfg, db_dir)
    return db_dir


# --------------------------------------------------------- the record itself


def test_a_fresh_cache_records_what_it_was_built_from(tmp_path):
    cfg = _write_inputs(tmp_path)
    db_dir = _build_cache(cfg, tmp_path)

    record = prov.read_provenance(db_dir)
    assert record["cache_version"] == prov.CACHE_VERSION
    assert record["crs"] == CRS
    assert record["geo_levels"] == ["district"]
    # The footprints are identified, not just named
    assert record["layers"]["buildings"]["file"]["size"] > 0
    assert record["layers"]["buildings"]["columns"]["building_id"] == "id"


def test_an_unchanged_cache_is_reused(tmp_path):
    cfg = _write_inputs(tmp_path)
    db_dir = _build_cache(cfg, tmp_path)
    assert check_input_cache(cfg, db_dir) == prov.COMPATIBLE


def test_differences_name_the_field_that_changed():
    a = {"crs": "EPSG:27700", "layers": {"buildings": {"file": {"size": 1, "mtime_ns": 10}}}}
    b = {"crs": "EPSG:27700", "layers": {"buildings": {"file": {"size": 2, "mtime_ns": 10}}}}
    assert prov.describe_differences(a, b) == ["layers.buildings.file.size: 1 -> 2"]


def test_a_new_verdance_version_does_not_invalidate_a_cache():
    """Upgrading the package must not force an afternoon's re-download."""
    a = {"verdance_version": "0.4.0", "crs": CRS}
    b = {"verdance_version": "0.5.0", "crs": CRS}
    assert prov.describe_differences(a, b) == []


# ------------------------------------ acceptance: changed footprints, same path


def test_changed_footprints_at_the_same_path_are_refused_not_mixed(tmp_path):
    """The plan's second acceptance case.

    The per-region CSVs in this directory measured the old footprints. Rebuilding
    the cache under them, or reusing it against changed inputs, gives one merged
    table describing two different sets of buildings.
    """
    cfg = _write_inputs(tmp_path, buildings=("b1", "b2"))
    db_dir = _build_cache(cfg, tmp_path)

    # Same path, different footprints — the case a user hits by re-exporting
    _write_inputs(tmp_path, buildings=("b1", "b2", "b3"))

    with pytest.raises(prov.IncompatibleCacheError) as excinfo:
        check_input_cache(cfg, db_dir)
    message = str(excinfo.value)
    assert "layers.buildings.file.size" in message, message
    assert "--rebuild_cache" in message


def test_a_changed_crs_is_refused(tmp_path):
    """Two runs at different CRSs measure different distances; neither is wrong alone."""
    cfg = _write_inputs(tmp_path)
    db_dir = _build_cache(cfg, tmp_path)
    changed = _write_inputs(tmp_path, crs="EPSG:3857")
    with pytest.raises(prov.IncompatibleCacheError) as excinfo:
        check_input_cache(changed, db_dir)
    assert "crs" in str(excinfo.value)


def test_a_changed_remote_query_is_refused(tmp_path):
    """A layer fetched from OSM has no file to stat, so the query stands in for its content.

    The record is written directly rather than by building the cache: an `osm`
    source would send `_setup_parquet_files` to the network, and what is under
    test is the comparison, not the fetch.
    """
    cfg = _write_inputs(tmp_path)
    cfg.data.roads = "osm"
    db_dir = tmp_path / "out" / "database"
    db_dir.mkdir(parents=True)
    prov.write_provenance(db_dir, prov.input_provenance(cfg))
    # stat'ing nothing: the recorded identity is the query
    assert prov.read_provenance(db_dir)["layers"]["roads"]["kind"] == "osm"

    changed = _write_inputs(tmp_path, network_type="drive")
    changed.data.roads = "osm"
    with pytest.raises(prov.IncompatibleCacheError) as excinfo:
        check_input_cache(changed, db_dir)
    assert "network_type" in str(excinfo.value)


def test_rebuild_cache_says_what_changed_and_rebuilds(tmp_path, warnings_during):
    """The way past the refusal, and it names the module outputs it just invalidated."""
    cfg = _write_inputs(tmp_path, buildings=("b1", "b2"))
    db_dir = _build_cache(cfg, tmp_path)
    cfg = _write_inputs(tmp_path, buildings=("b1", "b2", "b3"))

    with warnings_during() as captured:
        assert check_input_cache(cfg, db_dir, rebuild=True) == prov.FRESH
    assert any("has to be re-run" in m for m in captured), captured
    assert len(gpd.read_parquet(db_dir / "buildings.parquet")) == 3
    assert check_input_cache(cfg, db_dir) == prov.COMPATIBLE


# -------------------------------- acceptance: legacy outputs are identifiable


def test_a_cache_with_no_record_is_adopted_unverified_not_silently_trusted(tmp_path, warnings_during):
    """The plan's last acceptance clause, for the input cache.

    Every output directory in existence is in this state. Its contents cannot be
    checked against anything, so the version is left unclaimed — but the current
    inputs are recorded, so a *later* change is still caught.
    """
    cfg = _write_inputs(tmp_path)
    db_dir = _build_cache(cfg, tmp_path)
    (db_dir / prov.PROVENANCE_FILENAME).unlink()

    with warnings_during() as captured:
        assert check_input_cache(cfg, db_dir) == prov.UNVERIFIED
    assert any("no provenance record" in m for m in captured), captured

    stamped = prov.read_provenance(db_dir)
    assert stamped["cache_version"] is None, "an unverified cache must not claim a format version"
    assert "stamped" in stamped

    # Still unverified on the next run, and still honest about it
    with warnings_during() as again:
        assert check_input_cache(cfg, db_dir) == prov.UNVERIFIED
    assert any("adopted without verification" in m for m in again), again

    # ...but a change after adoption is caught
    _write_inputs(tmp_path, buildings=("b1", "b2", "b3"))
    with pytest.raises(prov.IncompatibleCacheError):
        check_input_cache(cfg, db_dir)


def test_an_unreadable_record_is_treated_as_absent_not_as_a_match(tmp_path, warnings_during):
    cfg = _write_inputs(tmp_path)
    db_dir = _build_cache(cfg, tmp_path)
    (db_dir / prov.PROVENANCE_FILENAME).write_text("{not json")
    with warnings_during():
        assert check_input_cache(cfg, db_dir) == prov.UNVERIFIED


# ------------------------- acceptance: a changed parameter, one region retried


def test_module_params_cover_only_what_that_module_reads():
    """Why the whole-config hash could only ever warn: it moves when anything does."""
    cfg = None
    run = {"buffer": 50, "tree_area": 10, "tree_height": 3, "query_method": "sql",
           "low_threshold": 3, "high_threshold": 60, "gee_scale": 1.0}
    assert prov.module_params(cfg, "T3", run) == {
        "buffer": 50, "tree_area": 10, "tree_height": 3, "query_method": "sql",
    }
    # T30 binarises a raster; the T3 buffer cannot change its canopy figure
    assert prov.module_params(cfg, "T30", run) == {
        "low_threshold": 3, "high_threshold": 60, "gee_scale": 1.0,
    }
    # T300 walks the road network; none of these flags reach it
    assert prov.module_params(cfg, "T300", run) == {}


def test_a_retry_at_a_changed_threshold_names_the_regions_still_on_the_old_one(tmp_path, warnings_during):
    """The plan's first acceptance case.

    Run every region at `tree_height=3`, then retry one at 5. The other regions'
    CSVs still hold the 3 m measurement, and the manifest now says so and lists
    them — that list is what needs re-running.
    """
    out = tmp_path / "T3"
    write_run_manifest(
        out, "T3", ["D1", "D2", "D3"], ["D1", "D2", "D3"], [],
        extra={"geo_level": "district", "buffer": 50, "inputs_key": "aaaaaaaaaa",
               "params": {"buffer": 50, "tree_area": 10, "tree_height": 3, "query_method": "sql"}},
    )

    with warnings_during() as captured:
        write_run_manifest(
            out, "T3", ["D2"], ["D2"], [],
            extra={"geo_level": "district", "buffer": 50, "inputs_key": "aaaaaaaaaa",
                   "params": {"buffer": 50, "tree_area": 10, "tree_height": 5, "query_method": "sql"}},
            merge_existing=True,
        )

    changed = [m for m in captured if "effective parameters" in m]
    assert changed, captured
    assert "tree_height: 3 -> 5" in changed[0]
    assert "'D1'" in changed[0] and "'D3'" in changed[0]
    assert "'D2'" not in changed[0], "the region just re-measured does not need re-running"

    manifest = json.loads((out / "_manifest_50m.json").read_text())
    assert manifest["regions_needing_rerun"] == ["D1", "D3"]
    assert manifest["superseded_params"]["tree_height"] == 3


def test_a_compatible_retry_is_silent_and_merges_as_before(tmp_path, warnings_during):
    """The plan's "a compatible retry matches a fresh run" clause.

    Same parameters, same inputs: nothing is superseded, nothing needs
    re-running, and the manifest is the union it always was.
    """
    out = tmp_path / "T3"
    params = {"buffer": 50, "tree_area": 10, "tree_height": 3, "query_method": "sql"}
    extra = {"geo_level": "district", "buffer": 50, "inputs_key": "aaaaaaaaaa", "params": params}
    write_run_manifest(out, "T3", ["D1", "D2"], ["D1"], ["D2"], extra=extra)

    with warnings_during() as captured:
        write_run_manifest(out, "T3", ["D2"], ["D2"], [], extra=extra, merge_existing=True)

    assert not [m for m in captured if "effective parameters" in m or "inputs_key" in m], captured
    manifest = json.loads((out / "_manifest_50m.json").read_text())
    assert "regions_needing_rerun" not in manifest
    assert "superseded_params" not in manifest
    assert sorted(manifest["succeeded"]) == ["D1", "D2"]
    assert manifest["failed"] == []


def test_a_retry_against_a_rebuilt_cache_is_named(tmp_path, warnings_during):
    """Changed footprints plus a region retry: the two halves of the acceptance together."""
    out = tmp_path / "T3"
    params = {"buffer": 50, "tree_area": 10, "tree_height": 3, "query_method": "sql"}
    write_run_manifest(
        out, "T3", ["D1", "D2"], ["D1", "D2"], [],
        extra={"geo_level": "district", "buffer": 50, "inputs_key": "aaaaaaaaaa", "params": params},
    )
    with warnings_during() as captured:
        write_run_manifest(
            out, "T3", ["D2"], ["D2"], [],
            extra={"geo_level": "district", "buffer": 50, "inputs_key": "bbbbbbbbbb", "params": params},
            merge_existing=True,
        )
    assert any("input cache was rebuilt" in m and "'D1'" in m for m in captured), captured
    manifest = json.loads((out / "_manifest_50m.json").read_text())
    assert manifest["superseded_inputs_key"] == "aaaaaaaaaa"


def test_stale_regions_excludes_the_ones_being_retried():
    prev = {"succeeded": ["D1", "D2", 1001.0]}
    assert stale_regions(prev, ["D2"]) == ["1001", "D1"]


def test_a_module_status_carries_what_it_measured_against(tmp_path):
    """Merge needs these off the manifest to compare modules with each other."""
    out = tmp_path / "T30"
    write_run_manifest(
        out, "T30", ["D1"], ["D1"], [],
        extra={"geo_level": "district", "inputs_key": "aaaaaaaaaa",
               "params": {"low_threshold": 3, "high_threshold": 60, "gee_scale": 1.0}},
    )
    status = read_module_status(out)
    assert status.inputs_key == "aaaaaaaaaa"
    assert status.params["low_threshold"] == 3


def test_a_legacy_manifest_reports_no_inputs_key_rather_than_a_false_one(tmp_path):
    out = tmp_path / "T30"
    write_run_manifest(out, "T30", ["D1"], ["D1"], [], extra={"geo_level": "district"})
    status = read_module_status(out)
    assert status.inputs_key is None
    assert status.params is None


def test_an_older_cache_format_is_named_as_such_not_as_changed_inputs(tmp_path):
    """A version bump means the cache's own contents changed, which needs its own message."""
    cfg = _write_inputs(tmp_path)
    db_dir = _build_cache(cfg, tmp_path)
    record = prov.read_provenance(db_dir)
    prov.write_provenance(db_dir, {**record, "cache_version": prov.CACHE_VERSION - 1})

    with pytest.raises(prov.IncompatibleCacheError) as excinfo:
        check_input_cache(cfg, db_dir)
    message = str(excinfo.value)
    assert "predates the current format" in message, message
    assert "identifiers are not normalised" in message


# ------------------------------------------ Merge: do these outputs agree?


def _manifest(directory, process, *, inputs_key, params=None, variant_buffer=None, codes=("D1",)):
    extra = {"geo_level": "district", "inputs_key": inputs_key, "params": params or {}}
    if variant_buffer is not None:
        extra["buffer"] = variant_buffer
    write_run_manifest(directory, process, list(codes), list(codes), [], extra=extra)


def test_merge_reports_modules_measured_against_different_caches(tmp_path, warnings_during):
    """T3 run before a cache rebuild and T300 after describe two different cities."""
    from verdance.merge import module_provenance_report

    cfg = _write_inputs(tmp_path)
    base = tmp_path / "out"
    current = prov.inputs_key(cfg)
    _manifest(base / "T3", "T3", inputs_key=current, variant_buffer=50)
    _manifest(base / "T300", "T300", inputs_key="stalekey01")

    with warnings_during() as captured:
        report = module_provenance_report(base, cfg)

    assert report["consistent"] is False
    assert any("do not all describe the same city" in m for m in captured), captured
    assert report["modules"]["T300"]["inputs_key"] == "stalekey01"
    assert report["modules"]["T3 (50m)"]["inputs_key"] == current


def test_merge_is_quiet_when_every_module_agrees(tmp_path, warnings_during):
    from verdance.merge import module_provenance_report

    cfg = _write_inputs(tmp_path)
    base = tmp_path / "out"
    current = prov.inputs_key(cfg)
    _manifest(base / "T3", "T3", inputs_key=current, variant_buffer=50)
    _manifest(base / "T300", "T300", inputs_key=current)

    with warnings_during() as captured:
        report = module_provenance_report(base, cfg)

    assert report["consistent"] is True
    assert report["unverifiable"] == []
    assert captured == []


def test_merge_names_outputs_that_predate_provenance_recording(tmp_path, warnings_during):
    """The last acceptance clause, for module outputs: unverifiable is not the same as matching."""
    from verdance.merge import module_provenance_report

    cfg = _write_inputs(tmp_path)
    base = tmp_path / "out"
    write_run_manifest(base / "T300", "T300", ["D1"], ["D1"], [], extra={"geo_level": "district"})

    with warnings_during() as captured:
        report = module_provenance_report(base, cfg)

    assert report["unverifiable"] == ["T300"]
    assert report["modules"] == {}
    assert any("No input provenance recorded" in m for m in captured), captured


def test_merge_names_modules_left_behind_by_a_cache_rebuild(tmp_path, warnings_during):
    """Every module agrees with every other, but all of them predate the current cache."""
    from verdance.merge import module_provenance_report

    cfg = _write_inputs(tmp_path)
    base = tmp_path / "out"
    _manifest(base / "T3", "T3", inputs_key="stalekey01", variant_buffer=50)
    _manifest(base / "T300", "T300", inputs_key="stalekey01")

    with warnings_during() as captured:
        report = module_provenance_report(base, cfg)

    assert report["consistent"] is False
    assert any("cache has been rebuilt since these ran" in m for m in captured), captured


def test_the_merge_outcome_file_carries_the_provenance_finding(tmp_path):
    """A complete run over incomparable inputs is worse than a partial one over consistent ones."""
    from verdance.merge import write_run_outcome

    result = pd.DataFrame({"district": ["D1"], "eligible_buildings": [2], "unknown_meets_3": [0]})
    path = tmp_path / "merge_outcome.json"
    outcome = write_run_outcome(path, result, provenance={"consistent": False, "inputs_key": "abc"})

    assert outcome["outcome"] == "complete"
    assert json.loads(path.read_text())["provenance"]["consistent"] is False


# ------------------------------------------- the check has to be on the path


def test_reusing_a_cache_through_load_tables_is_what_checks_it(spark, tmp_path):
    """`load_tables` is the only way a module reaches an existing cache.

    The checker passing its own tests proves nothing if nothing calls it: every
    module reads the cache through here, so this is where a changed input has to
    be caught.
    """
    from verdance.pipeline import load_tables

    cfg = _write_inputs(tmp_path, buildings=("b1", "b2"))
    load_tables(spark, cfg, load_roads_parks=False)
    assert prov.read_provenance(tmp_path / "out" / "database")["cache_version"] == prov.CACHE_VERSION

    # Reusing an unchanged cache is the ordinary case and must stay silent
    load_tables(spark, cfg, load_roads_parks=False)

    # Same paths, different footprints
    _write_inputs(tmp_path, buildings=("b1", "b2", "b3"))
    with pytest.raises(prov.IncompatibleCacheError):
        load_tables(spark, cfg, load_roads_parks=False)


def test_rebuild_cache_through_load_tables_gets_past_the_refusal(spark, tmp_path):
    from verdance.pipeline import load_tables

    cfg = _write_inputs(tmp_path, buildings=("b1", "b2"))
    load_tables(spark, cfg, load_roads_parks=False)
    _write_inputs(tmp_path, buildings=("b1", "b2", "b3"))

    load_tables(spark, cfg, load_roads_parks=False, rebuild_cache=True)
    assert len(gpd.read_parquet(tmp_path / "out" / "database" / "buildings.parquet")) == 3
    load_tables(spark, cfg, load_roads_parks=False)
