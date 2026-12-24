# Simpler Dashboard, Satellite Maps and Full Run: Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** One coloured layer at a time with self-explaining metrics, 10 m satellite maps, and one command that runs every step plus the grid results.

**Architecture:** Explanations and groupings are computed in Python and travel in the catalog the page already loads. Spectral additionally saves its composite as one GeoTIFF, which feeds both the dashboard's satellite tiles and the grid cells' indices. `run-all` plans the steps from the config and runs each as its own `verdance run` process.

**Tech Stack:** Python 3.12, Typer, rasterio, Earth Engine `computePixels`, DuckDB, stdlib HTTP server, plain JavaScript on MapLibre GL 5.24, pytest, Playwright (local browser tests only).

**Spec:** `docs/superpowers/specs/2026-12-22-viz-simplify-design.md`

## Global Constraints

- No change to how a published census-unit number is measured.
- No new runtime dependency. Playwright is not added to `pyproject.toml`; browser tests skip without it.
- Default basemap `osm`; default grids `["h3_8", "h3_9"]`; raster pixels 10 m; raster file `database/spectral_raster.tif`.
- Group names, verbatim: `Measured across the area`, `Average of its buildings`, `Share of its buildings`.
- Switch labels, verbatim: `Buildings`, `Areas`, `Satellite`.
- Metric text lives in Python only, never in JavaScript.
- Work in `/scratch/acz25/verdance-viz` with `PYTHONPATH=$PWD/src`; do not touch `/scratch/acz25/verdance-fix` while Bogotá runs. Stage named files only. Push to `origin` only.
- Commits end with `Co-Authored-By: Claude Opus 5.6 <noreply@anthropic.com>`.

## Review Focus

1. A config that sets `dggs`: a full run must still produce the census results, not grid results twice. (Task 5)
2. A `trees_dir` holding the user's own tree files: a full run must leave them alone. (Task 5)
3. A full run interrupted, then a setting or an upstream step changed: finished steps must not be reused if they are out of date. (Task 5)
4. Grid cells smaller than a 10 m pixel, or lying on the study edge: they get the value of the ground under them, not a blank. (Task 3)
5. Outputs made before this change, with no raster or no Spectral at all: the dashboard opens, and Satellite is disabled and says why. (Tasks 4 and 6)

---

### Task 1: Explanations, groups and hidden columns

**Files:**
- Create: `src/verdance/viz/explain.py`, `tests/test_viz_explain.py`
- Modify: `src/verdance/viz/store.py` (`_metric_meta`, `STORE_VERSION` + 1), `src/verdance/viz/catalog.py` (`describe`: NDVI gets `better="high"`)

**Interfaces:**
- Produces:
  - `metric_basis(name: str, layer: str) -> str`, one of `"building" | "area" | "building_mean" | "building_share" | "pixel"`
  - `metric_group(name: str, basis: str) -> str`
  - `is_bookkeeping(name: str, t3_metric: str | None) -> bool`
  - `explain(name: str, module: str, basis: str, spectral: dict | None = None) -> dict[str, str]` with keys `what`, `how`, `source`, `read`
  - each metric in `/api/catalog` gains `basis`, `group`, `hidden`, `explain`
- `spectral` is the dict `merge.spectral_record` returns (`sensor`, `windows`, `composite`, ...).

Rules: `layer == "buildings"` gives `building`; `"satellite"` gives `pixel`. On any other layer `pct_*` is a share. `mean_*` and bare per-building names (`tree_count_<n>m`, `visible_trees*_<n>m`, `share_visible_<n>m`, `building_canopy_cover_<n>m`, `park_distance_*`, `distance_*`, `water_distance`, `building_height`, `criteria_met*`) are averages. The rest is `area`. Building groups are `The rule`, `3 · Trees`, `30 · Canopy`, `300 · Parks`, `The building`.

- [ ] **Step 1: Write the failing tests**

```python
@pytest.mark.parametrize("name,basis", [
    ("canopy_cover", "area"), ("total_trees", "area"), ("NDVI", "area"), ("n_buildings", "area"),
    ("tree_count_50m", "building_mean"), ("mean_tree_count_50m", "building_mean"),
    ("park_distance_euclidean", "building_mean"), ("share_visible_100m", "building_mean"),
    ("pct_meets_3_30_300", "building_share"), ("pct_dwellings_meets_30", "building_share"),
])
def test_basis_of_area_metrics(name, basis):
    assert metric_basis(name, "LSOA21CD") == basis

def test_bookkeeping_is_hidden_and_results_are_not():
    for n in ("evaluated_meets_3", "pass_meets_30", "fail_meets_300", "unknown_meets_3_30_300",
              "eligible_buildings", "canopy_cover_min", "canopy_cover_max", "heightless_crown_pct",
              "mean_unit_canopy_cover", "pct_meets_3_proximity", "meets_3_30_300_proximity"):
        assert is_bookkeeping(n, "proximity"), n
    for n in ("canopy_cover", "pct_meets_3", "pct_meets_3_visibility", "clear_observations"):
        assert not is_bookkeeping(n, "proximity"), n

def test_an_average_says_it_was_measured_at_each_building():
    e = explain("tree_count_50m", "Merge", "building_mean")
    assert "each building" in e["how"] and "average" in e["how"].lower()

def test_satellite_explanation_names_the_runs_dates_and_composite():
    e = explain("NDVI", "Spectral", "pixel", {"windows": [["2024-01-01", "2024-12-31"]], "composite": "max"})
    assert "2024-01-01" in e["how"] and "highest" in e["how"]

def test_every_metric_in_a_store_is_explained(tmp_path):   # make_outputs(merged=True), build_store, read_meta
    for m in all_metrics: assert all(m["explain"][k] for k in ("what", "how", "source", "read")), m["name"]

def test_an_unknown_column_still_gets_an_honest_explanation():
    e = explain("my_column", "Other", "area")
    assert "my column" in e["what"] and e["read"]
```

- [ ] **Step 2:** Run `pytest tests/test_viz_explain.py -q`. Expected: import error.
- [ ] **Step 3:** Implement. `explain` writes the metric's own text once, then `how` adds one sentence from the basis, so no metric is described three times. The `max` composite's `read` text says it shows the greenest moment, not the yearly average.
- [ ] **Step 4:** Run `pytest tests/test_viz_*.py -q`. Expected: PASS.
- [ ] **Step 5:** Commit `feat: Explain and group every dashboard metric`.

### Task 2: Save the satellite composite as a raster

**Files:**
- Create: `src/verdance/optional/spectral_raster.py`, `tests/test_spectral_raster.py`
- Modify: `src/verdance/optional/spectral.py` (`process_geo_code` reduces its units through `reduce_units`), `src/verdance/cli.py` (Spectral branch; new flag `--spectral_raster/--no-spectral_raster`, default on)

**Interfaces:**
- Consumes: `spectral.build_collection`, `composite_indices`, `observation_dates`, `OBSERVATIONS_COLUMN`; `provenance.module_params`
- Produces:
  - `RASTER_NAME = "spectral_raster.tif"`, `NODATA = -9999.0`
  - `raster_grid(boundary: gpd.GeoDataFrame, pad_m: float = 1000) -> RasterGrid` (`crs: str`, `transform: Affine`, `width: int`, `height: int`), UTM, origin on multiples of 10 m
  - `grid_windows(grid, boundary, tile_px=512, pad_m=1000) -> list[Window]`, only windows touching the padded study area
  - `fetch_window(image, grid, window, min_px=64) -> np.ndarray` of shape `(bands, h, w)`, float32
  - `download_spectral_raster(boundary, path, params: dict, n_workers: int = 4, overwrite: bool = True) -> Path`
  - `reduce_units(image, units: list, features_for, reduce) -> list[dict]` in `spectral.py`: all units in one request, halved and retried only on "User memory limit exceeded"
  - `raster_params(path) -> dict | None`, read from the GeoTIFF tag `verdance_spectral`

- [ ] **Step 1: Write the failing tests**, with `ee.data.computePixels` replaced by a fake returning a structured array:

```python
def test_grid_is_utm_ten_metre_and_covers_the_padded_area(): ...   # crs EPSG:32630 for the London fixture; transform.a == 10
def test_windows_far_from_the_study_area_are_not_requested(): ...  # two units 30 km apart: fewer windows than the full box
def test_a_window_over_the_memory_limit_is_split_and_reassembled(): # fake raises EEException("User memory limit exceeded.") above 256 px
    assert np.array_equal(fetch_window(img, grid, Window(0, 0, 512, 512)), expected)
def test_other_earth_engine_errors_are_raised(): ...
def test_never_seen_clear_differs_from_not_fetched(): # clear_observations 0 with NDVI nodata; outside: every band nodata
def test_matching_raster_is_reused_without_overwrite(): ...        # computePixels not called
def test_a_failed_download_removes_a_raster_from_other_settings_only(): ...
def test_a_district_over_the_memory_limit_is_measured_in_halves(): ... # every unit returned once, same values; a single unit over the limit raises
def test_bands_are_named_and_parameters_are_stored(): ...          # descriptions == ("NDVI","NDWI","NDBI","clear_observations")
```

- [ ] **Step 2:** Run them. Expected: import error.
- [ ] **Step 3:** Implement. The outline passed to `build_collection` must be an `ee.Geometry.Polygon` with its default geodesic edges: a planar rectangle fails with "Please specify a non-zero error margin". Write to a temporary file, build nearest-neighbour overviews (2, 4, 8, 16), then rename.
- [ ] **Step 4:** Wire the CLI. The raster is made after the census loop and its manifest are written. A `--geo_code` run leaves the raster alone and says so. A failed download logs an error and exits 1. Test: `test_raster_failure_keeps_census_outputs_and_exits_1`.
- [ ] **Step 5:** Run `pytest tests/test_spectral_raster.py tests/ -k "spectral or cli" -q`. Expected: PASS.
- [ ] **Step 6:** Commit `feat: Save the satellite composite as a 10 m raster`.

### Task 3: Satellite indices for grid cells

**Files:**
- Modify: `src/verdance/optional/spectral_raster.py`, `src/verdance/cli.py`, `src/verdance/pipeline.py` (`UNIT_LEVEL_OUTPUTS` gains `"Spectral"`), `src/verdance/merge.py` (`module_output_dirs`, `read_parquet_files`), `src/verdance/viz/catalog.py` (`_unit_sources`)
- Test: `tests/test_spectral_grid.py`, plus existing tests that expect Spectral to refuse `--dggs`

**Interfaces:**
- Consumes: the raster and `raster_params` from Task 2
- Produces: `aggregate_to_cells(raster: Path, cells: gpd.GeoDataFrame, id_col: str, min_observations: int = 1) -> pd.DataFrame` (cell id, one column per index, `clear_observations`); outputs `Spectral_<grid>/Spectral_<code>.csv` with a manifest carrying the raster's params

- [ ] **Step 1: Write the failing tests**

```python
def test_cell_value_is_the_median_of_its_pixels(): ...
def test_cell_smaller_than_a_pixel_takes_the_pixel_under_it(): ...
def test_cell_on_the_study_edge_uses_the_ground_outside_too(): ...
def test_cell_never_seen_clear_is_unknown_not_zero(): ...
def test_grid_spectral_without_a_raster_says_to_run_spectral_first(): ...  # exit 1
def test_grid_merge_table_carries_ndvi(): ...                             # Merge with dggs reads Spectral_h3_9
def test_config_dggs_runs_census_then_cells(): ...                        # today config dggs is ignored for Spectral
```

- [ ] **Step 2:** Run them. Expected: FAIL.
- [ ] **Step 3:** Implement. Start Spark only if the grid's boundary file is missing. Without grid Spectral output, Merge warns and omits the indices, as now.
- [ ] **Step 4:** Run `pytest tests -k "spectral or merge or dggs or catalog" -q`. Expected: PASS.
- [ ] **Step 5:** Commit `feat: Give grid cells their satellite indices`.

### Task 4: Serve satellite tiles

**Files:**
- Create: `src/verdance/viz/raster_tiles.py`, `tests/test_viz_raster.py`
- Modify: `src/verdance/viz/catalog.py` (`Catalog.satellite: Path | None`, included in `fingerprint_paths`), `src/verdance/viz/store.py` (statistics and meta), `src/verdance/viz/tiles.py` (`TileStore.raster`), `src/verdance/viz/server.py`

**Interfaces:**
- Produces:
  - `Ramp(colors: tuple[str, ...], breaks: tuple[float, ...], continuous: bool, keep: tuple[float | None, float | None] | None)`
  - `parse_ramp(query: str) -> Ramp`, `ValueError` on anything malformed
  - `RasterTiles(path).tile(band, z, x, y, ramp) -> bytes | None`, `.pixel(lon, lat) -> dict | None`, `.close()`
  - `GET /raster/<band>/<z>/<x>/<y>.png?c=<hex,hex>&b=<break,break>&m=step|linear&lo=&hi=`
  - `GET /api/pixel/<lon>/<lat>`; `GET /api/stats/satellite/<band>` in the shape `metric_stats` gives
  - catalog key `satellite`: `{"metrics": [...], "bounds": [...]}` or `null`

- [ ] **Step 1: Write the failing tests**

```python
def test_tile_pixels_take_the_class_colours_sent(): ...     # value 0.6, breaks [0.5], colours [red, blue] -> blue
def test_break_value_falls_in_the_upper_class(): ...        # same rule as colorForValue in app.js
def test_nodata_is_transparent(): ...
def test_range_filter_fades_the_rest(): ...                 # #e4dfd3 outside lo/hi
def test_bad_queries_are_400(): ...                         # no colours, "zzz", len(b) != len(c)-1, breaks out of order, nan
def test_unknown_band_is_404_and_tile_outside_is_204(): ...
def test_pixel_returns_every_band(): ...
def test_catalog_without_a_raster_has_satellite_null(): ...
def test_new_raster_makes_the_store_stale(): ...
```

- [ ] **Step 2:** Run them. Expected: FAIL.
- [ ] **Step 3:** Implement with a rasterio `WarpedVRT` to EPSG:3857, nearest resampling, 256 px, one lock per dataset. Cache values, not coloured images, so changing a palette rereads nothing. Encode PNG with rasterio. Get statistics by loading the pixels into a temporary DuckDB table and calling `metric_stats`.
- [ ] **Step 4:** Run `pytest tests/test_viz_*.py -q`. Expected: PASS.
- [ ] **Step 5:** Commit `feat: Serve the satellite raster as map tiles`.

### Task 5: `verdance run-all`

**Files:**
- Create: `src/verdance/run_all.py`, `tests/test_run_all.py`
- Modify: `src/verdance/cli.py` (command `run-all`; `--dggs none`; exit 1 when every region failed), `src/verdance/config/schema.py` and `loader.py` (`grids: list[str]`), `examples/generic.yaml`

**Interfaces:**
- Consumes: `requirements.missing_inputs`, `provenance.inputs_key`, `manifest.read_module_status`
- Produces:
  - `Step(name: str, process: str, args: tuple[str, ...], after: tuple[str, ...], skip: str | None)`
  - `plan_steps(cfg, *, buffers=(50, 100), rule_t3_buffer=50, rule_t30_buffer=None, grids=None, spectral_args=()) -> list[Step]`
  - `run_steps(steps, cfg, config_path, *, force=False, runner=subprocess.run) -> int`, the exit code
  - record `<base_dir>/logs/run_all.json`: per step `signature`, `finished_at`
  - CLI options `--buffers`, `--rule_t3_buffer`, `--rule_t30_buffer`, `--grids`, `--cloud_coverage`, `--start_date`, `--end_date`, `--force`, `--dry_run`

Order: Trees, Heights, T300, T3 per buffer, T30_buildings per buffer, Tree_count, T30, Spectral, Visibility per buffer, Merge; then T30, Tree_count, Spectral, Merge per grid. Census steps pass `--dggs none`.

A step is skipped as finished only if its signature matches and nothing in `after` finished later than it did. The signature hashes the config (without `grids`, `study_area_name` and the label columns), the step's arguments, the inputs key and the verdance version. A step is recorded as finished only if it exits 0 and its manifest lists no failed region. An unfinished step reruns whole: reusing its files could mix in results from older settings.

- [ ] **Step 1: Write the failing tests**, with a fake `runner`:

```python
def test_plan_order_and_grid_steps(): ...
def test_unsupported_steps_are_skipped_with_the_reason(): ...      # no roads -> T300 and Merge skipped, both say why
def test_config_dggs_still_gets_census_results(): ...              # census steps carry ("--dggs", "none"); that grid is added once
def test_users_own_trees_are_never_resegmented(): ...              # .gpkg in trees_dir, no Trees manifest -> Trees skipped
def test_finished_steps_are_skipped_on_the_second_run(): ...
def test_changed_setting_reruns_and_new_grid_does_not_rerun_census(): ...
def test_step_reruns_when_what_it_reads_finished_later(): ...
def test_partial_step_is_not_recorded_as_finished(): ...
def test_failure_continues_and_exits_1(): ...
def test_rule_t3_buffer_must_be_one_of_the_buffers(): ...
def test_run_exits_1_when_every_region_failed(): ...
@pytest.mark.parametrize("bad", ["h3", "h3_99", "hex_8", 8])
def test_grids_are_validated(bad): ...
```

- [ ] **Step 2:** Run them. Expected: FAIL.
- [ ] **Step 3:** Implement. Steps run as `[sys.executable, "-m", "verdance.cli", "run", ...]`. The end of the run prints one line per step: done, already done, skipped (why) or failed (which log).
- [ ] **Step 4:** Run `pytest tests/test_run_all.py tests -k "cli or config or run_all" -q`. Expected: PASS.
- [ ] **Step 5:** Commit `feat: Run every step and the grids with one command`.

### Task 6: The new sidebar

**Files:**
- Create: `src/verdance/viz/static/metric-picker.js`, `tests/test_viz_browser.py`
- Modify: `src/verdance/viz/static/index.html`, `app.js`, `style.css`

**Interfaces:**
- Consumes: metric fields from Task 1; `/raster`, `/api/pixel` and catalog `satellite` from Task 4
- Produces: `metricPicker(container, metrics, current, onPick)` and `explained(element, metric)`, which attaches the shared tooltip; `state.show` is `"buildings" | "areas" | "satellite"`

Behaviour:
- `metricPicker` is a button plus a `listbox` with group headings. Arrow keys, Enter and Escape work, hidden metrics are left out, and the highlighted option shows its explanation beside the list.
- `explained` opens on hover, focus and tap, closes on Escape or a tap elsewhere, and stays inside the window.
- Only the shown layer has a colour fill and only its panel is drawn. "Outline only" goes, because Boundary lines already does it.
- Satellite recolours by changing its tile URL. The legend counts pixels.
- Without a raster the Satellite button is disabled, with the note `Run Spectral to add satellite maps`.
- Storage key becomes `verdance-viz-view-2`.

- [ ] **Step 1: Write the failing browser tests.** `pytest.importorskip("playwright")`; serve the merged fixture plus a small synthetic raster on port 0; block every non-local request.

```python
def test_opens_on_areas_with_openstreetmap(page): ...
def test_only_the_shown_layer_is_coloured(page): ...               # visibility of gp-buildings, gp-units-fill, gp-satellite
def test_area_metrics_are_in_three_groups(page): ...               # the exact headings, in order
def test_bookkeeping_is_not_offered_but_is_under_more_figures(page): ...
@pytest.mark.parametrize("how", ["hover", "focus", "tap"])
def test_metric_name_explains_itself(page, how): ...
def test_picker_works_by_keyboard(page): ...
def test_satellite_palette_change_requests_new_colours(page): ...
def test_clicking_a_satellite_pixel_shows_its_values(page): ...
def test_without_a_raster_satellite_is_disabled_and_says_why(page): ...
def test_no_console_errors_while_switching_everything(page): ...
```

- [ ] **Step 2:** Run with `PYTHONPATH=$PWD/src:/scratch/acz25/envs/playwright/lib/python3.12/site-packages PLAYWRIGHT_BROWSERS_PATH=/scratch/acz25/ms-playwright pytest tests/test_viz_browser.py -q`. Expected: FAIL.
- [ ] **Step 3:** Implement. Pop-ups for areas list metrics under the same three headings.
- [ ] **Step 4:** Rerun Step 2. Expected: PASS. Also take screenshots at 1440x900 and 390x844 and look at them.
- [ ] **Step 5:** Commit `feat: Show one layer at a time with metrics that explain themselves`.

### Task 7: Docs, both cities, and the pull request

**Files:**
- Modify: `docs/visualising.md`, `docs/modules.md` (Spectral, usage), `docs/configuration.md`, `README.md` (usage), `CHANGELOG.md`, `DECISIONS.md`, `STATUS.md`

- [ ] **Step 1:** Update the docs. `CHANGELOG` gets one line per feature plus the exit-code change. `DECISIONS` gets: one coloured layer; saved raster over live tiles; census averages still from Earth Engine; whole-step reruns.
- [ ] **Step 2:** Run the full suite in parallel shards, `uvx ruff check .`, and `mkdocs build --strict`. Expected: all clean.
- [ ] **Step 3:** Cambridge: `run -p Spectral --cloud_coverage 60` at the default district level, which failed on memory before Task 2, then for h3 8 and 9: T30, Tree_count, Spectral, Merge. Expected: census NDVI unchanged from the current table, and the median difference between raster and Earth Engine LSOA medians reported.
- [ ] **Step 4:** Bogotá, after its current run ends: the same steps with its own levels.
- [ ] **Step 5:** Open both dashboards in the browser test's Chromium: every Show option, both grids, no console errors. Screenshots checked by eye.
- [ ] **Step 6:** Push `feature/viz-simplify` to `origin` and hand over the compare link and the two `verdance viz` commands.
