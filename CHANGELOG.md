# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

- 2026-12-21 — Finished plan item 2. `building_id` is now canonicalised once, when the parquet cache is built, so no join anywhere depends on Spark coercing a number against a string: integral floats lose the `.0` a null-bearing id column gives them, whitespace is stripped, a DANE/IGAC leading zero is kept as part of the identifier, and a blank id becomes null rather than the shared id `"nan"`. Measured on Spark 3.5.5 before the fix, joining a numeric overlay id against the modules' stringified one, building `1` was handed building `'01'`'s five trees and building `2` building `' 2 '`'s six; past 2^53 a double id collides with a *different* string id and takes its row, and under `spark.sql.ansi.enabled` (the default in Spark 4.0) the first non-numeric id aborts the job. Duplicate footprint ids are now reported when the cache is built, hours before Merge refuses them. New `database/provenance.json` records what the cache was built from — cache format version, CRS, geography columns, context ring, and a fingerprint of each input layer (file size and mtime, or the query parameters for a remote source) — and reusing a cache checks it: matching reuses silently, changed inputs stop the run listing the fields that differ, an older cache format says so in its own words, and a directory with no record is adopted with its version left unset so it stays identifiable. `--rebuild_cache` is the way past a refusal. Each module manifest carries `inputs_key` and a `params` set scoped to what changes *that* module's output, so a single-region retry at a changed `--tree_height` now names the parameter and lists the regions still holding the old measurement (`superseded_params`, `regions_needing_rerun`) while a compatible retry stays silent; Merge checks the whole set and records the finding in `merge_outcome.json`. New `src/verdance/utils/provenance.py`, `tests/test_building_id_normalisation.py` (25) and `tests/test_provenance.py` (25); four reverts proven to fail, one of which first slipped through because the tests called the checker directly and nothing proved `load_tables` called it. 584 tests pass.
- 2026-12-21 — Started plan item 2: a sub-level code is now carried with its parent. T30, Tree_count and Spectral loop over a parent code and write one CSV per parent, but recorded only the child code, and `save_csv_as_parquet` discards the filename — so Merge looked the parent up through `boundaries` by the child code alone. Measured on the plan's own fixture (two districts that each have a `Ward 01`, at 10 % and 60 % canopy) both districts reported **35 %**, the mean of the two, and 55 trees, their sum: not a crash and not an implausible figure, but the same wrong one in both units. The three modules now record the parent through a shared `with_parent_code`, and `aggregate_t30`, `aggregate_tree_count`, `merge_t30_and_spectral` and `compute_compliance`'s per-building canopy join use it; an output written without it still works through the old lookup, with a warning naming the table. `_build_overlay` also reports what it had been deciding silently: buildings that fall in no unit (dropped by its inner join, so absent from every denominator — item 1's fault arriving a step earlier) and buildings on a shared edge that matched two units and were assigned to the first. New `tests/test_parent_child_key.py` (7 tests). 534 pass.
- 2026-12-21 — Completed plan item 1's second bullet. `summarise_rule` now publishes the counts behind every percentage — `eligible_buildings` per unit, and `evaluated_`, `pass_`, `fail_` and `unknown_` per criterion and for the combined rule — and `pct_<flag>` is null rather than 0 % where nothing was evaluated. The counts are compared against the booleans rather than summed, since the masked column is a nullable object and `.sum()` folds unknowns into `fail_`. The unit parquet carries a `verdance_denominators` map from each `pct_` column to its denominator (`write_rule_parquet` generalised to `write_parquet_with_metadata`), and the map relabels these metrics "% of evaluated buildings meeting …" — "% of buildings" named a denominator the mean never used. New `merge_outcome.json` beside the merged table gives automated callers something to branch on: `complete` or `partial`, unknowns per criterion, and how many units are affected; `--fail_on_partial` exits 2 for callers that must not publish a half-measured city, while a partial run still exits 0 by default. 4 tests added to the acceptance fixture, each shown to fail against a revert — including one rewritten after it passed under both denominators. 526 tests pass.
- 2026-12-21 — Added plan item 1's acceptance fixture, `tests/test_two_district_acceptance.py` (10 tests): the first end-to-end test of `merge.process_data`, which nothing had exercised. A two-district city is written to disk as real consolidated parquets and manifests, T3 and T300 are failed separately, and every run must keep the same eligible buildings with `pass + fail + unknown` equal to eligible for each criterion and for the combined rule. Each assertion was shown to fail against a revert of the behaviour it describes: the row-set flip (an inner join on T300 drops the failed district), the zero-fill licence (an absent measurement becomes a fabricated zero), and the failed-status flag mask. The mask needed a case of its own — with the rows absent the value is null and `evaluate_rule` nulls the flag anyway, so the fixture also writes the stale-CSV state a succeeded-then-retried-and-failed region leaves behind, which is the only arrangement where the mask does any work. 522 tests pass.
- 2026-12-20 — Closed the fourth review pass on the join rewrite, which found no regressions and no merge blockers: it confirmed by probe that `_code_match_sql` round-trips `DecimalType` with a nonzero scale and `FloatType` in both ANSI and non-ANSI mode, that a double past DECIMAL(38,0) can only miss, and that `MIN` leaving a null-coded unit unmarked is strictly truthful, since `cli.py` and `api.py` build the region list with `.dropna().unique()` and Tree_count never ran on those polygons. Two items picked up from it: `_code_match_sql`'s comment said an out-of-range value takes the ELSE branch when it is still integral, takes the THEN branch and casts to NULL (or raises under `spark.sql.ansi.enabled`); and `tests/test_rule_status_integration.py` gained the mirror of the per-metric mask, where Visibility is the rule metric and the module that failed and T3's own count must survive it. 513 tests pass.
- 2026-12-20 — Fixed seven defects a third review pass found, four of them in the previous round's fixes. `mask_flags_by_status` masked per-metric flags by prefix, so `meets_3_` matched `meets_3_visibility` and a district T3 failed on had its *Visibility* flag wiped — a measurement from a module that succeeded, destroyed by another module's failure; it now masks only the metric the status is about. `tree_count_licence` resolves its directory through `module_output_dirs`, since in DGGS mode Tree_count writes to `Tree_count_h3_9` and reading `base_dir/Tree_count` fell back to licensing everything (or read the census run's manifest outright). `merge_all`'s marker uses `MIN`, not `MAX`: where Tree_count ran finer than the merge, a unit with one finished ward and one failed ward counted as measured and published `total_trees = 0`. `_code_match_sql` no longer goes through BIGINT — `CAST(<decimal> AS BIGINT)` wrapped a 10^20 code to '7766279631452241920', another region's plausible code, and `FLOOR(<double>)` clamped at 2^63-1 — using `% 1 = 0` and `DECIMAL(38,0)` instead. A string `tree_count` is cast to BIGINT rather than DOUBLE, so `viz/store.py` keeps whole-number histogram bins. New `reject_duplicate_building_ids` checks `visibility_<N>m` and `t30_buildings_<N>m`, which `merge_t3_and_t300` never joins and its own check never saw. The duplicate error now names type coercion as a possible cause, since a numeric overlay id matches the strings '1', '01' and ' 1 ' alike. 6 new tests; 512 pass.
- 2026-12-20 — Fixed what a second review pass found in the fixes themselves, and reverted one of them that was wrong. The join keys in `merge_t3_and_t300` no longer `CAST(... AS STRING)`: the 2^53 double-cast collision that justified it does not exist — Spark 3.5 resolves `<numeric> = <string>` by casting the string side to the numeric type, exactly — while the cast itself broke the join outright for a DoubleType `building_id` ('1001.0' against '1001'), leaving every measurement in such a city null. `zero_fill_licences` now corroborates each region through `region_evidence` instead of trusting `status.succeeded`, so a region whose CSV was deleted or truncated is no longer filled with zeros while `attach_criterion_status` calls it `incomplete`; the licence's code comparison goes through the new `_code_match_sql`, since `CAST(1001.0D AS STRING)` matched none of the manifest's `_code_str` codes and filled a licensed float-coded region nowhere; a string `tree_count` column (header-only CSVs from a treeless area) is cast to a number rather than coalesced into the string '0'. `aggregate_t3_300_by_boundaries`' `HAVING` counts any building metric, not T300 alone — keyed on T300 it dropped a unit whose T3 succeeded and whose T300 failed, which `merge_all` then published with `pct_meets_3` beside a null `tree_count`. `mask_flags_by_status` takes the criterion sources and nulls each flag where its own status reads `failed`, value or no value (a superseded run's CSV survives on disk and is consolidated), and discovers the combined flags from the frame. `total_trees` is filled only where the new `tree_count_licence` says Tree_count finished that unit's region, carried through `merge_all` as `tree_count_measured`, and the column is nullable `Int64`; `_absent_means_zero` now licenses Tree_count, whose join is inner-join by construction. Duplicate `building_id`s raise and name the responsible table instead of warning, and a null id is no longer counted as one. New `tests/test_zero_fill_licence.py` (8 tests), plus 3 in `tests/test_merge_row_set.py`, 4 in `tests/test_merge_all.py`, 2 in `tests/test_rule_status_integration.py` and 2 in `tests/test_run_status.py`; 506 pass.
- 2026-12-20 — Fixed six defects a second-opinion review found in the row-set flip, four of them introduced by it. `mask_flags_by_status` stops `meets_300` reading a null distance as `False` unless T300 established the absence (`unreachable`), so a district T300 failed on no longer reports 0 % compliance; the T3 zero-fill licence is now per region (`zero_fill_licences` + `ZeroFillLicence`, applied in SQL) rather than per run, so an `rdd` run no longer fills regions it failed on or never attempted; `aggregate_t3_300_by_boundaries` only emits a unit row where T300 reached a building, so `fill_unit_counts` no longer publishes `total_trees = 0` for a unit nothing measured (and no longer fills the per-buffer means at all — that happens per building now); duplicate `building_id`s are reported instead of being silently averaged, the `SELECT DISTINCT` that used to hide them having left the pipeline's path. Also fixed, both pre-existing: `compute_compliance` kept only `[geo_level, sub_geo_level]`, so a module that ran at a coarser level made every building read `incomplete`; and `region_output_path` interpolated the raw geo code, so a float `1001.0` looked for `T300_1001.0.csv`. Join keys are compared as strings (Spark resolves `long = string` via `double`, which collides above 2^53) and the overlay column exclusion is case-insensitive. New `tests/test_rule_status_integration.py` (3 tests) plus 6 more in `tests/test_merge_row_set.py` and 1 in `tests/test_run_status.py`.
- 2026-12-20 — Merge's per-building table now covers the city rather than the run: `merge_t3_and_t300` leads `FROM boundaries_buildings_overlay` and LEFT JOINs T300 onto it, so a building in a region T300 failed on keeps its row, its unit code and a null measurement instead of vanishing from the output and from the denominator of every percentage over it. Geo codes are carried from the overlay (T300's own copy is null for a building it never reached, which in DGGS mode would have aggregated it into a null cell), and the optional `buildings` join became a LEFT JOIN, so whether a building appears no longer depends on which optional attributes the dataset carries. New `tests/test_merge_row_set.py` (7 tests); `warn_on_unlicensed_zero_fill`'s stale docstring and warning text corrected now that the fill is conditional.
- 2026-12-20 — Merge now publishes each criterion's processing status beside its value and only zero-fills what a run licenses: `attach_criterion_status` in `merge.py` adds `t3_status`/`t3_evidence` and the same for t30 and t300 (`measured` | `unreachable` | `incomplete` | `failed`, each non-measured value carrying its reason in words), keyed per module by the geo level that module recorded; `merge_t3_and_t300` and `fill_unit_counts` take a `zero_fill_buffers` argument and default to filling nothing, which `process_data` derives from `warn_on_unlicensed_zero_fill`, so an absent building under the default `sql` join stays null instead of becoming a measured zero. `region_evidence` in `utils/run_status.py` now gives every non-measured verdict a reason, and `_status_key_column` reports an unrecorded geography rather than guessing a key column. New `tests/test_criterion_status.py` (14 tests); `docs/modules.md` documents both the columns and the conditional fill.
- 2026-12-19 — Released 0.4.0: pushed the `v0.4.0` tag to `sdgresearch/verdance`, which built and published `verdance 0.4.0` to PyPI via the Trusted Publisher; deleted the merged fork branches, archived the superseded `release-0.4.0` branch as the local tag `archive/release-0.4.0-superseded`, and rewrote `STATUS.md` for the post-release state.
- 2026-12-19 — Added a GitHub Release step to `.github/workflows/release.yml`: a new `github-release` job cuts a release for each `v*` tag with the version's `CHANGELOG.md` section as its notes (extracted by the new `scripts/release_notes.py`) and the sdist and wheel attached, and a `workflow_dispatch` `tag` input re-runs the build and release for an existing tag without re-uploading to PyPI. Documented in `docs/development.md`.
- 2026-12-19 — Cleared three follow-ups: `tests/conftest.py` now says why it fell back to a plain Spark session instead of swallowing the Sedona failure, `viz/store.py`'s `unit_table()` appends a collision hash to non-identifier layer names (mirroring `view_suffix`) with `STORE_VERSION` bumped to 9 so existing stores rebuild, covered by a new regression test in `tests/test_viz_store.py`, and the `t30.py` vector tree-height filter is recorded in `DECISIONS.md`.
- 2026-12-20 — Added the per-region status foundation for plan item 1 to `utils/manifest.py`: a `ModuleStatus` dataclass with `read_module_status`/`read_module_statuses` turns each module's `_manifest.json` into a per-geo-code verdict, and the `measured`/`unreachable`/`incomplete`/`failed` vocabulary is defined there. A missing manifest reads as `incomplete`, so sparse outputs are never zero-filled on an unproven region. Seven tests in `tests/test_sql_escaping_manifest.py`. No behaviour change yet — Merge still starts from T300 rows.
- 2026-12-20 — Fixed three manifest defects a second-opinion review surfaced, in `utils/manifest.py`: manifests are now keyed per buffer (`_manifest_<buffer>m.json`, derived from the recorded buffer) so successive `--buffer` runs into one output directory no longer overwrite each other's record of a failed region; a `merge_existing` retry at a different `geo_level` is refused rather than mixing codes from two geographies; the read-modify-write is serialised with `fcntl.flock` so concurrent per-region jobs cannot lose each other's results; and integral float geo codes (a census column with any NaN yields float64) are written as `1001`, not `1001.0`. `warn_on_incomplete_runs` now scans every variant. Nine tests in `tests/test_sql_escaping_manifest.py`.
- 2026-12-20 — Fixed a regression and six residual defects in `utils/manifest.py` that a follow-up review found: variant keying is now gated on `BUFFERED_PROCESSES` rather than on the presence of a buffer, because the CLI and API pass `buffer` (default 100) for every process in their shared loop — T30, T300 and Tree_count had started writing `_manifest_100m.json` and read back as unrecorded. Also: a missing or null `succeeded`/`failed` now distrusts the file (it had still failed open), non-finite codes and non-integer counts are rejected, `_code_str` normalises on lookup as well as on write, `_merge_with_previous` no longer crashes on a null list or invents regions from a string one, a `geo_level` mismatch raises instead of wiping the record, a changed `config_hash` is merged but recorded as `superseded_config_hash`, a superseded legacy `_manifest.json` is removed, and the lock tolerates mounts without `flock`. `ModuleStatus` now carries `geo_level`, `query_method` and `config_hash`, and T3 runs record `query_method`.
- 2026-12-20 — Added `utils/run_status.py`, which corroborates a module's recorded run against the outputs it describes: a region the manifest calls finished whose per-region CSV is missing or empty is downgraded to `incomplete` with a reason, and `RegionEvidence.may_read_absent_as_zero` licenses zero-filling only for a T3 run that recorded `query_method="rdd"` (the default `sql` writes every building, so an absent one is a join mismatch). `merge.warn_on_unlicensed_zero_fill` reports each T3 buffer whose fill is unlicensed; the fill itself stays unconditional until the per-building status columns can explain a null. 16 tests in `tests/test_run_status.py`.

## [0.4.0] - 2026-12-19

- 2026-11-25 — Hardened packaging, CI and Docker: anchored Hatchling sdist includes in `pyproject.toml` so untracked venvs are never packaged, updated `CITATION.cff` to `0.4.0`, trimmed `.dockerignore`, removed stale PostGIS jar references from `Dockerfile` and `docker/warmup.py`, and added a tag-vs-`__version__` check in `.github/workflows/release.yml`.
- 2026-11-25 — Hardened core pipeline, config validation, CLI/API and DGGS: deferred heavy imports in `cli.py`, fixed `api.py`/`cli.py` parameter validation and DGGS vector-Visibility `overlay_path`, made `load_tables(..., load_buildings_gdf=False)` skip unused building reads, added strict `bool`/non-metric CRS/path-safety validation in `config/loader.py`, added cgroup-aware Spark memory sizing (`utils/sedona_config.py`), atomic/mergeable run manifests (`utils/manifest.py`), and fixed DGGS intersection/tie-breaking/S2 `LPAD`/A5 `MultiPolygon`/rHEALPix polar-cap coverage (`dggs/`).
- 2026-11-25 — Fixed analysis & merge correctness: collision-free ASCII `view_suffix`, `.gpkg` + cross-CRS + 3D GeoParquet bounds in `utils/data_processing.py`, safe 0/1-row RDDs in `utils/sedona_rdd.py`, atomic CSV/Parquet writes across `t3.py`, `t30.py`, `t30_buildings.py`, `t300.py`, `tree_count.py`, `merge.py`, `pipeline.py`; binarised-before-reprojection & RAM checks in `t30.py`; removed wasted SpatialRDD round-trip in `t30_buildings.py`; preserved `sindex` and 0-building merges in `t300.py`; evaluated null park distances as `meets_300 = False` when `osm.fetch_buffer >= 300` and fixed `aggregate_t30` / leading-zero ID preservation in `merge.py`.
- 2026-11-25 — Fixed heights, data sources, optional modules and map viewer: GEE retry/error classification and tile-union filtering (`heights/`, `terrain.py`, `utils/gee.py`, `open_buildings.py`), sub-pixel zonal heights fallback (`heights/match.py`), `parse_osm_height` units & entrance filtering (`osm.py`), Overture geometry/column guards (`overture.py`), thread-safe atomic CHM/canopy/segmentation caches & `dalponte2016`/`detect_treetops`/`box_iou` fixes (`optional/`), `end_skip=0`/`facade_offset=0`/multi-segment ray fixes (`optional/visibility/`), and DuckDB thread safety, NaN JSON sanitisation, XYZ validation, route decoding & UI race fixes (`viz/`).
- 2026-11-25 — Updated documentation, API reference pages, example configs (`examples/generic.yaml`, `examples/osm.yaml`, `examples/open_buildings.yaml`), schema/class/method docstrings, and added regression tests (`tests/test_review_regressions.py`, extended `tests/test_docs_consistency.py`).
- 2026-11-25 — Committed the audit as `codebase-audit-fixes` and fixed the project-memory references in `AGENTS.md` (lowercase `project.md`/`status.md`/`decisions.md`/`changelog.md` did not resolve to the root `PROJECT.md`/`STATUS.md`/`DECISIONS.md`/`CHANGELOG.md`).
- 2026-11-26 — Settled the release mechanics: corrected `date-released` in `CITATION.cff` to the real tag date, recorded that `v*` tags go to `sdgresearch/verdance` as the sole exception to the `origin`-only branch rule (`AGENTS.md`, `docs/development.md`, `.github/workflows/release.yml`), and added a `CITATION.cff` version/future-date check to the release workflow so the citation metadata cannot drift from the tag again.
- 2026-11-26 — Fixed `.github/workflows/ci.yml`, which had been an invalid workflow since it was added: `${{ runner.temp }}` in the job-level `env:` block is not a valid context there, so every run failed at startup before any job began and the test suite had never actually run on GitHub. The cache and temp paths now come from `$RUNNER_TEMP` via `$GITHUB_ENV`.
- 2026-11-28 — Fixed T300 walking distances: buildings and park access points now snap to a position along the nearest road edge rather than to the nearest road node, and two points on the same street are measured directly along it. A home and a gate 200 m and 250 m along a 1 km edge were reported 450 m apart instead of 50 m, a false failure of the 300 m criterion (`src/verdance/t300.py`, `tests/test_t300_distances.py`).
- 2026-11-28 — Fixed canopy-tile and Overture queries for study areas crossing the antimeridian: a dateline boundary has no honest bounding box, so tile selection walked the long way round the globe (512 zoom-9 tiles per row instead of 2) and the Overture read asked S3 for everything between the two halves (`src/verdance/utils/geo.py` (new), `src/verdance/optional/chm_sources.py`, `src/verdance/overture.py`, `tests/test_chm_sources.py`, `tests/test_overture.py`).
- 2026-12-17 — Clarified the uv dependency instruction in `AGENTS.md`: `--active` is accepted by `uv add` and `uv sync` but rejected by `uv pip install` (uv 0.6.14), so the unqualified "installing a dependency with uv needs the --active flag" sent sessions to a command that errors. Also merged the empty `## Commands` heading into `## Environment` (`AGENTS.md`).
- 2026-12-18 — Removed the unused `gdal==3.10.0` dev pin and re-locked. gdal publishes only an sdist, so `uv sync --dev` built it from source and failed on `ubuntu-latest` for want of GDAL headers — which is what kept the newly-running CI red on both Python 3.12 and 3.13. Nothing in `src/` or `tests/` imports `osgeo`/`gdal` (`pyproject.toml`, `uv.lock`).
- 2026-12-19 — Moved `overturemaps` off the yanked 1.0.1: every release up to 2.1.1 is yanked for "Vuln to orjson CVEs", so the constraint is now `>=2.1.2` and the lock resolves 2.2.0, which replaces `orjson` with `msgspec`. `core.record_batch_reader(overture_type, bbox)` is unchanged, so no call site moved (`pyproject.toml`, `uv.lock`).
- 2026-12-19 — Dated the 0.4.0 release: retitled the section to 2026-12-19, folded the work-log entries into it, and set `date-released` to the same day so the tag, the citation metadata and the release notes agree (`CHANGELOG.md`, `CITATION.cff`).

### Added

- A documentation site at <https://sdgresearch.github.io/verdance/>, built with
  MkDocs Material and deployed by GitHub Actions. The config reference and the
  API reference are generated from the source, so neither can drift from the
  code; the README is now a landing page rather than the manual.
- A logo set (`assets/logo/`) in icon, wordmark and full-logo variants, each in
  light, dark and monochrome, as SVG and PNG.

- `verdance.run(config, process, ...)` — a programmatic entry point mirroring the
  CLI for notebooks and scripts — plus `verdance.load_config` and
  `verdance.VerdanceConfig` as public exports (`import verdance` stays lightweight).
- `verdance validate -c config.yaml` — a dry-run that checks input files,
  geo-level columns, CRS and Java before a long Spark run starts.
- Per-module run manifests (`_manifest.json`): each run records which geo codes
  it attempted, completed and failed, and `Merge` warns when a module left
  regions unfinished instead of silently consolidating an incomplete table.
- Continuous integration (GitHub Actions, Python 3.12/3.13 with Java 17, ruff),
  a trusted-publishing release workflow, `CITATION.cff`, `CONTRIBUTING.md`,
  a `py.typed` marker, and ruff configuration.

### Changed

- `--query_method` defaults to `sql` instead of `rdd`. With the join fixed,
  `sql` is both faster (47 s vs 74 s on the London region) and complete: it
  returns a row for every building, where `rdd` omits those with no tree in
  range (4.5% of London). Merged totals are unchanged — `Merge` zero-filled
  those rows already — but the per-geo T3 CSVs are now complete on their own.
- `binarise_tiles` refuses a CHM mosaic bigger than RAM with a message naming
  the likely cause, instead of being out-of-memory killed. It builds the mosaic
  in driver memory, which suits small survey tiles (Defra VOM: 5000x5000) but
  not globally-tiled models — one Meta/WRI tile is 32768² (v2) or 65536² (v1)
  pixels, i.e. 8–32 GB alone; those belong to `data.meta_chm`, which reads only
  the boundary window.
- The local Spark master is now `local[*]` by default and overridable via
  `VERDANCE_SPARK_MASTER` (was a fixed `local[10,0]`). Unused PostGIS/JDBC jars
  are no longer downloaded on first run.
- Google Earth Engine downloads retry transient errors with backoff, and
  initialisation fails with a clear "run `earthengine authenticate`" message
  instead of blocking on an interactive flow.

### Performance

Validated against a full England run (23.9M buildings, 308 districts):

- T3's SQL path no longer degenerates into a nested loop. A `LEFT JOIN` on
  `ST_Intersects` cannot use a spatial index, so Sedona compared every
  building–tree pair; it now uses an inner spatial join plus a zero-fill.
  On one district (46k buildings x 68k trees) this cut the join from **1156 s
  to 3.4 s (~340x)** with byte-identical output — same rows, same tree total.
  On the London region (2.83M buildings x 2.58M trees) it runs in **46.9 s**,
  against **74.3 s** for the `--query_method rdd` default, which also omits the
  127,410 buildings (4.5%) with no tree in range; both report the same
  29,906,922 tree-counts. `Merge` zero-fills those missing rows, so merged
  totals were unaffected, but the per-geo CSVs were incomplete on their own.
- `load_tables` only reads the road and park datasets for T300, the one module
  that uses them (`load_roads_parks`). For England that skips **898 MB of the
  1,887 MB** it previously read for every module, plus registering two Spark
  views built from 483k park features that nothing queried.
- T300 takes the already-filtered parks from `load_tables` instead of re-reading
  and re-filtering them once per geo code — 308 redundant passes over the parks
  datasets on an England run.
- `binarise_tiles` no longer forces every CHM tile fully resident before merging
  them, roughly halving peak memory; English districts reach 244 overlapping
  1 m tiles (median 18, p90 60) at ~95 MB each.

### Fixed

- Census codes containing quotes (e.g. `L'Hospitalet`) are now escaped in every
  Spark SQL query instead of breaking or distorting it.
- Config loading rejects empty files, unknown keys and geographic (degree-based)
  CRSs with actionable messages.
- A fully-null object column no longer leaks the literal string "None" into Spark;
  `save_temp_file` fails loudly rather than dropping rows when asked to coalesce
  more than one partition.
- Setting up logging no longer removes an embedding application's own loguru sinks.

## [0.3.0] - 2026-11-10

First release on PyPI under the name **verdance** (renamed from `greenpy`); the
import package, console command and PyPI name are all `verdance`.

### Added

- Per-building and per-census-unit evaluation of the 3-30-300 rule — 3 trees
  near every home (`T3`), 30 % neighbourhood canopy cover (`T30`), a public
  green space within 300 m (`T300`) — consolidated by `Merge` into
  analysis-ready tables.
- Distributed geospatial processing on [Apache Sedona](https://sedona.apache.org/)
  / PySpark (Java 11-17).
- Global open-data sources so a city can be analysed without local inputs:
  Overture Maps and OpenStreetMap buildings, parks and roads, and the Meta/WRI
  canopy height model from AWS.
- Tree-crown segmentation from a canopy height model (`Trees`), tree counts
  (`Tree_count`) and per-building canopy (`T30_buildings`).
- Building heights from an ordered chain of sources (footprint attributes,
  GlobalBuildingAtlas, UT-GLOBUS, Open Buildings 2.5D Temporal, GHS-BUILT-H,
  local files) via the `Heights` module.
- Optional `Visibility` module (raster and vector engines) for trees in line of
  sight from a building's windows, and an optional `Spectral` module for
  vegetation indices via Google Earth Engine.
- Aggregation to discrete global grids (H3, S2, geohash, A5, rHEALPix) as an
  alternative to census units.
- An interactive map server (`verdance viz`) for exploring the results.
- A Docker image bundling Python 3.12, OpenJDK 17, the Sedona jars and DuckDB's
  spatial extension.

[Unreleased]: https://github.com/sdgresearch/verdance/compare/v0.4.0...HEAD
[0.4.0]: https://github.com/sdgresearch/verdance/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/sdgresearch/verdance/releases/tag/v0.3.0
