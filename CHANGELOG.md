# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.4.0] - 2026-11-26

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
  a `py.typed` marker, and ruff configuration. The release workflow checks the
  tag against both `__version__` and `CITATION.cff`, and refuses a
  `date-released` in the future, so the citation metadata cannot drift from the
  release it describes.
- A regression test for every fix listed below
  (`tests/test_review_regressions.py`), plus docs-consistency tests that hold
  the documented config keys and CLI flags against the code.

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
- `load_tables` no longer reads the full buildings `GeoDataFrame` by default
  (`load_buildings_gdf=False`). Nothing in the package consumed it, and it cost
  roughly a gigabyte of driver memory on country-scale runs; pass
  `load_buildings_gdf=True` to get it back.
- The Spark driver heap is sized from the container's cgroup limit rather than
  the host's total memory, so a run inside Docker or under a scheduler no
  longer asks for memory it cannot have.
- `verdance --help` and `verdance validate` no longer import Spark, rasterio or
  geopandas, so they return immediately.
- Writes that could be observed half-finished — per-geo CSVs, Parquet tables,
  run manifests and the map-viewer store — now go to a temporary sibling file
  and are renamed into place, and Spark temporary views are dropped even when a
  module raises.
- `docs/development.md` states that version tags are pushed to the canonical
  repository, since that is where the release workflow and the PyPI trusted
  publisher are configured; a tag pushed to a fork publishes nothing.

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
- Weighted canopy averages in `aggregate_t30` were biased low: pixel counts were
  summed over rows whose `canopy_cover` was `NULL`, which `SUM` skipped in the
  numerator. Both sides now ignore the same rows.
- The DGGS grid builder ranked cell/unit pairs before filtering to the pairs
  that actually intersect, so a cell whose best-ranked unit did not intersect it
  was dropped from the grid altogether. S2 cell IDs are padded to a fixed width,
  A5 `MultiPolygon` cells are kept whole, and rHEALPix polar caps are covered.
- Zonal building heights read each axis's pixel size separately instead of
  deriving both from the x resolution, reject rotated rasters rather than
  sampling them incorrectly, and fall back to a per-footprint pass so
  footprints smaller than one coarse pixel no longer overwrite each other.
- Spark view names derived from geo codes are ASCII and collision-free; an
  accented code such as `Bogotá` previously produced an invalid view name.
- A buffer of `0` is a real buffer: `filter_buffer_geometries` treated it as "no
  buffer" and skipped creating the view its callers then queried.
- The vector visibility engine no longer divides by zero as a ray approaches its
  target, and `facade_offset = 0` and `end_skip = 0` work: an observer on the
  façade no longer registers its own building as the blocker, and a ray crossing
  several wall segments is followed to the end.
- A building with no park within the search radius evaluates as
  `meets_300 = False` rather than null, when `osm.fetch_buffer` is at least the
  300 m threshold and the absence is therefore conclusive.
- Leading zeros in geo identifiers survive the CSV round-trip.
- Config loading also rejects non-boolean values for boolean flags, and paths
  that resolve outside the configured output directory.
- `verdance.run` and the CLI require a DGGS system and resolution to be given
  together instead of silently ignoring one of them, and the vector visibility
  engine receives the overlay file on DGGS runs.
- Vector inputs in `.gpkg` files, inputs whose CRS differs from the project CRS,
  and GeoParquet files carrying 3-D bounding boxes are all discovered correctly;
  spatial RDDs built from zero or one row no longer fail.
- `t300` keeps its spatial index and merges correctly when a geo code contains no
  buildings, and `t30` binarises canopy before reprojecting it, so resampling
  cannot turn the 0/1 mask into intermediate values.
- OSM `height` tags carrying unit suffixes are parsed instead of discarded, and
  Overture reads guard against missing geometry and attribute columns.
- The canopy-height, canopy-cover and segmentation caches are written atomically
  and are safe to share between threads, and tree detection handles non-square
  pixels and zero-area boxes.
- In the map viewer, DuckDB connections are per-thread, `NaN` values no longer
  produce invalid JSON, tile coordinates are validated before use, encoded URL
  routes are decoded correctly, and a race in the UI is fixed.
- Source distributions no longer pick up untracked virtualenvs that happen to
  sit in the working tree, and the Docker image no longer references PostGIS
  jars it never used.
- `ci.yml` was an invalid workflow file — `${{ runner.temp }}` is not available
  in a job-level `env:` block — so every run failed at startup and the test
  suite had never actually run on GitHub.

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
