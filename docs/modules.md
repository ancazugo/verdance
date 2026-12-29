# Modules

| Process | What it computes | Output |
|---|---|---|
| `Trees` | Segments individual tree crowns from a canopy height model (local CHM tiles or the global Meta/WRI 1 m CHM) into `data.trees_dir`, for T3/Tree_count/Visibility | `trees_<geo_code>.parquet`: `treeID`, `height`, `area`, `top_x`, `top_y`, crown geometry |
| `T3` | Trees (height and area strictly above `--tree_height`/`--tree_area`) whose centroid lies within `--buffer` metres of each building | `building_id`, `tree_count_<buffer>m`, area code |
| `T30` | Canopy cover % per census area, from CHM raster tiles, the Meta canopy height model on AWS, an Earth Engine canopy-height asset, or tree polygons | area code, `canopy_cover`, `total_pixels` |
| `T30_buildings` | Canopy cover % within `--buffer` metres of each building (pixel counts distributed over Spark for raster sources), same canopy sources as T30 | `building_id`, `tree_pixels`, `total_pixels`, `canopy_cover` |
| `T300` | Road-network and Euclidean distance from each building to the nearest park | `building_id`, distances, closest park ids, area code |
| `Tree_count` | Total tree count per census area, each tree counted once in the area containing its centroid (no size filter, unlike T3) | area code, `tree_count` |
| `Heights` | A height for every building footprint from an ordered chain of sources (footprint attributes, GlobalBuildingAtlas, UT-GLOBUS, Open Buildings 2.5D Temporal, GHS-BUILT-H, local files) | `database/building_heights_<key>.parquet`: `building_id`, `building_height`, `height_source`, `height_quality`, `height_res_m` |
| `Visibility` *(optional)* | Trees within `--buffer` metres that can be seen from some window of each building, with buildings and trees blocking the view | `building_id`, `visible_trees`, `visible_trees_ground`, `candidate_trees`, `n_floors`, `building_height`, `height_source`, area code |
| `Spectral` *(optional)* | Spectral indices (NDVI, NDWI, …) per census area from Sentinel-2 images, read from the open archive on Amazon (no account) or Google Earth Engine: each 10 m pixel's cloud-free values over the period are combined into one (`--composite`, the median unless set), then the spatial median is taken over each area | area code, one column per index, `clear_observations`; the composite itself as `database/spectral_raster.tif` |
| `Merge` | Evaluates the 3-30-300 rule per building and consolidates all module outputs into `database/T3_30_300_buildings.parquet` and `database/T3_30_300_spectral.parquet` | one row per building and one row per area (see [Merge](#merge-and-the-3-30-300-rule)) |


## Usage

`verdance run-all` runs every step the config supports, for the census areas and then for each grid:

```bash
verdance run-all -c config.yaml --dry_run   # list the steps, run nothing
verdance run-all -c config.yaml
verdance viz -c config.yaml
```

It measures T3, T30_buildings and Visibility at 50 m and 100 m (`--buffers`), decides the "3" at 50 m (`--rule_t3_buffer`; the other rule options are `--rule_t30_buffer`, `--rule_t3_metric` and `--rule_distance`), and repeats T30, Tree_count, Spectral and Merge for every grid in the config's `grids` (H3 resolutions 8 and 9 unless set; `--grids h3_9` or `--grids none` for one run). The per-building steps are not repeated for a grid, since a building's own values do not depend on it.

- A step the config cannot support is skipped, with the reason. A step that fails does not stop the others, and the command then exits 1. The summary at the end names each step's outcome, and each step's log is in `logs/run_all/`.
- Running it again picks up where it left off. A step is measured again only if it did not finish, or if its settings, its inputs or a step before it changed. `--force` measures everything again.
- The first full run on a study made step by step with `verdance run` measures everything again, trees included, and replaces those results, because the settings that made them are only partly recorded. To only add grids to such a study, run `T30`, `Tree_count`, `Spectral` and `Merge` with `--dggs` instead (see below).
- If the inputs changed, `database/` is rebuilt without asking.
- Files of regions that are no longer measured, for example from a run split by another `--geo_level`, are moved to an `earlier` folder inside the module's own, so that they are not counted twice.
- `--geo_level` splits the work by a finer level when a region is too large for memory. Every satellite option of `Spectral` works here too (see [Choosing the images](#choosing-the-images)), and `--dry_run` says how many images match before anything is downloaded.

To run one module at a time instead, run `Merge` last. `verdance run --help` lists every option.

```bash
verdance run -c config.yaml -p Trees      # optional: segment trees from a CHM into trees_dir
verdance run -c config.yaml -p T3 --buffer 100
verdance run -c config.yaml -p T30
verdance run -c config.yaml -p T30_buildings --buffer 100
verdance run -c config.yaml -p T300
verdance run -c config.yaml -p Tree_count
verdance run -c config.yaml -p Heights         # building heights (Visibility builds them if missing)
verdance run -c config.yaml -p Visibility --buffer 50   # optional: trees in view
verdance run -c config.yaml -p Spectral        # optional, no account needed
verdance run -c config.yaml -p Merge --t3_buffers 100 --rule_t3_buffer 100
verdance viz -c config.yaml
```

See [Visualising results](visualising.md) for the map controls and output layout.

Useful options:

- `--geo_level` / `--sub_geo_level` — which levels of `columns.geo_levels` to iterate over / aggregate to (defaults: coarsest / finest); Merge's `--geo_level` defaults to the second-finest level instead
- `--dggs h3|s2|geohash|a5|rhealpix --dggs_resolution N` — aggregate to grid cells instead of the finest census level (also settable as `dggs`/`dggs_resolution` in the config). Grid runs sit beside census-area runs: T30, Tree_count, Spectral and Merge write grid-suffixed outputs (`T30_h3_9/`, `database/T3_30_300_spectral_h3_9.parquet`), and the per-building modules (T3, T300, …) need not be re-run — Merge aggregates them through the grid's buildings overlay. With a grid, the rule's "30" uses each building's cell canopy. To add H3 res 9 to an existing run: `-p T30`, `-p Tree_count`, `-p Spectral` (after a census `Spectral` run, whose raster it reads) and `-p Merge`, each with `--dggs h3 --dggs_resolution 9`; `verdance run-all` does this for you
- `--geo_code CODE` — process a single geography instead of all
- `--parallel --n_workers 4` — process regions concurrently (per-geo Spark views are isolated, so results match sequential runs)
- `--no-overwrite` — skip regions whose output CSV already exists (resume an interrupted run)
- `--rebuild_cache` — rebuild `database/` from the current inputs instead of reusing it; also the way past an *inputs changed* refusal (see [The parquet input cache](#the-parquet-input-cache))
- `--max_snap_distance` — how far (m) a footprint or park entrance may be from the pedestrian network and still be attached to it in T300 (default `100`; `0` = no limit); overrides the config key of the same name
- `--query_method sql|rdd` — Sedona join strategy for T3 (default `sql`). `sql` uses an indexed spatial join and returns a row for *every* building, with `tree_count` 0 where no tree is in range; `rdd` omits those buildings (Merge zero-fills them, so merged totals match, but its per-geo CSVs are incomplete on their own). On the London region (2.83M buildings × 2.58M trees) `sql` took 47 s against 74 s for `rdd`
- `--tree_area` / `--tree_height` — a tree counts in T3 and Visibility only if its canopy area (m²) and height (m) are *strictly greater* than these (defaults 10 and 3)
- `--vis_engine raster|vector` — Visibility engine (default `visibility.engine`, i.e. `raster`; see [Tree visibility](#tree-visibility-visibility-optional))
- `--low_threshold` / `--high_threshold` — canopy-height band in metres for T30/T30_buildings binarisation (default 3–60)
- `--gee_scale` — download resolution in metres for the T30/T30_buildings Earth Engine canopy source (default `1.0`; raise to e.g. `10` for faster, lighter downloads over large regions — canopy is still thresholded at native resolution and each coarse pixel stores its canopy fraction, so cover stays unbiased)
- `--spectral_source`, `--years`, `--months`, `--season_start`, `--season_end`, `--max_cloud`, `--cloud_mask`, `--composite`, … — which satellite images Spectral uses and how it combines them (see [Choosing the images](#choosing-the-images))
- `--rule_t3_buffer`, `--rule_t3_metric`, `--rule_t30_buffer`, `--rule_distance` — how Merge evaluates the rule per building (see [Merge](#merge-and-the-3-30-300-rule))
- `--log_level` — console log verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`)

## The parquet input cache

Every module reads `<output>/database/`, not the raw inputs: the first run converts the footprints, boundaries, parks and roads to parquet in the configured CRS, builds the buildings overlay, and every later run reuses them. Two things about that cache decide whether results from different runs can be put in one table.

### Building identifiers

`building_id` is canonicalised once, when the cache is built, and every output keys buildings by that string:

| Source value | Recorded as | Why |
|---|---|---|
| `1001`, `1001.0` | `"1001"` | One null anywhere in the id column makes pandas read the whole column as float64, so `1001` arrives as `1001.0`; a plain `str()` then writes `"1001"` in one file and `"1001.0"` in another |
| `" 1001 "` | `"1001"` | Whitespace is not part of an identifier |
| `"01"` | `"01"` | A leading zero **is** part of one. Colombian DANE and IGAC codes are fixed-width, so `"01"` and `"1"` stay different buildings |
| `""`, `"   "`, null | null | A building with no identifier cannot be reported per building; it is dropped by the per-building join and counted in no denominator |

This has to happen in the cache, before any module reads it. Measured on Spark 3.5.5 before it did: joining a numeric overlay `building_id` against the modules' stringified one, building `1` was handed building `'01'`'s five trees and building `2` building `' 2 '`'s six, because Spark resolves `<number> = <string>` by casting the *string* side. Past 2^53 a double id collides with a *different* string id and takes its row — a wrong value, not a missing one — and under `spark.sql.ansi.enabled` (optional in Spark 3.5, the default in Spark 4.0) the first non-numeric id aborts the job with `CAST_INVALID_INPUT`. Normalising only the overlay would have been worse than nothing, because T3 and T300 stringify with `.astype(str)`.

Footprints that share an id are reported when the cache is built, naming the count and some examples. Merge still refuses to consolidate them, but the warning now arrives before the modules run rather than after.

### Which results are comparable

`database/provenance.json` records what the cache was built from: the cache format version, the CRS, the geography columns, the context-ring width, and a fingerprint of every input layer — a file's size and modification time, or the query parameters for a layer fetched from OSM, Overture or Open Buildings, together with the column names each layer is read through.

Reusing a cache is checked against that record, and there are four outcomes:

- **Matching** — reused silently.
- **Changed inputs** — the run stops, listing the fields that differ (`layers.buildings.file.size: 418 -> 502`, `crs: 'EPSG:27700' -> 'EPSG:3857'`, …). This is the case that silently mixes observations: the per-region CSVs already in the directory measured the old footprints' identifiers, so consolidating them with a cache rebuilt from new ones produces one table describing two cities. Re-run with `--rebuild_cache`, use a fresh `output.base_dir`, or delete `provenance.json` to accept the cache as it stands.
- **An older cache format** — reported as such rather than as changed inputs, since it is the cache's own contents that differ.
- **No record at all** — every directory created before this existed. Its contents cannot be checked against anything, so the format version is left unset and the current inputs are recorded: the run warns that results from it are not known to be comparable with a fresh run, but a *later* change is still caught.

Each module's manifest carries the same two facts about its own run:

- `inputs_key` — a short hash of the record above, as it stood when that module ran.
- `params` — the effective parameters that change *that* module's output, CLI overrides included (`tree_height` and `query_method` for T3, the canopy height band for T30, nothing for T300). Scoped deliberately: the whole-config `config_hash` beside it moves whenever any unrelated setting does, which is why it can only ever be recorded and not acted on.

A single-region retry (`--geo_code`) compares both against the existing manifest:

- Same parameters, same inputs — merged into the manifest as before, silently.
- Changed parameters — the manifest records `superseded_params` and `regions_needing_rerun`, and the run names the parameter and lists the regions still holding the old measurement. Change `--tree_height` from 3 to 5 and retry one district of three, and the log says `tree_height: 3 -> 5` and `['D1', 'D3']`.
- A rebuilt cache since — `superseded_inputs_key`, and the same list of regions.

Merge checks the whole set before consolidating: modules recording different `inputs_key`s did not measure the same city, and modules whose manifests predate provenance recording cannot be shown to match *or* to differ. Both are reported and written into `merge_outcome.json` under `provenance`, so a published result carries the fact. Merge reports rather than refuses — it only consolidates, and refusing would strand finished work.

## Canopy cover source (T30, T30_buildings)

T30 and T30_buildings pick their canopy source by what's configured, in priority order:

1. **CHM raster tiles** (`chm_tiles_dir`) — local `.tif` tiles, binarised to a canopy/no-canopy mask between `--low_threshold` and `--high_threshold` metres.
2. **Meta/WRI canopy height from AWS** (`meta_chm: v1` or `v2`) — the tiles covering the area are downloaded once from Meta's public bucket into the CHM cache (`data.chm_cache_dir`, else `$VERDANCE_CACHE_DIR`), cropped, binarised at native ~1 m resolution and reprojected to the config CRS; masks are cached under `<base_dir>/database/meta_canopy/`, named by region, release and height band.

   ```yaml
   data:
     meta_chm: v2
   ```

   - `v1` — the original release (Tolan et al. 2024; `forests/v1/alsgedi_global_v6_float`, zoom-9 tiles of ~150–400 MB). The same data as the Earth Engine asset below: over a 600 m Cambridge square, v1 from AWS gives 7.63% cover and v1 through Earth Engine 7.62%. Like v2, v1 tiles declare **no nodata** — but v1 ships no imagery footprints, so there is nothing to mask with: unimaged pixels read 0 and count as mapped-but-treeless, which deflates cover wherever imagery is missing inside an area (open water, gaps). Prefer `v2` where that matters.
   - `v2` — `forests/v2/global/dinov3_global_chm_v2_ml3` (zoom-10 tiles of ~20–250 MB, heights in whole metres). The same Cambridge square gives 12.78%, so v1 and v2 results are not interchangeable. v2 tiles declare no nodata, so unimaged pixels (e.g. open sea) read 0 like bare ground; verdance masks pixels outside each tile's imagery footprints (`metadata/<quadkey>.geojson`) as nodata on download and keeps the footprints beside the tile. Footprints can include near-shore sea, which then still counts as no canopy — mostly relevant for T30_buildings buffers on the coast, since census areas are usually clipped to the coastline. Imagery dates differ by area (e.g. 2011–2018 in one Norfolk tile); each run logs the range for the area it reads.

   Both releases are tiled in EPSG:3857 at 1.1943 units/pixel, so the *ground* sampling is `1.1943 × cos(latitude)` m — about 0.74 m at Cambridge's 52°N but 1.19 m near the equator. Cover itself stays unbiased (tiles are binarised at native resolution, then reprojected to the config's metric CRS, so the counted pixels are equal-area), but the same config resolves narrow crowns better at higher latitudes — worth keeping in mind when comparing cities at very different latitudes.

   `meta_chm` also selects the release wherever the `meta` CHM source is read (`tree_segmentation.source: meta`, raster Visibility); unset, those use v1.
3. **Earth Engine canopy-height asset** (`canopy_height_ee_path`) — binarised *server-side* in Google Earth Engine and downloaded with [xee](https://github.com/google/Xee); no local canopy data required. Needs `gee_project` in the config. Example asset (global 1 m Meta/WRI canopy height):

   ```yaml
   data:
     canopy_height_ee_path: projects/sat-io/open-datasets/facebook/meta-canopy-height
   gee_project: my-gee-project
   ```

   Downloaded rasters are cached under `<base_dir>/database/gee_canopy/`, named by region, height band and scale. At the native 1 m scale large regions can be slow — use `--gee_scale 10` to trade detail for speed: the mask is binarised at the native 1 m and averaged to canopy fraction per 10 m pixel server-side, so cover estimates stay consistent with 1 m runs.
4. **Tree polygons** (`trees_dir`) — canopy cover as the area of the union of crowns clipped to each area, divided by its size; used when no raster or Earth Engine source is set. A point tree is given a crown first, from its `tree_area` — see [What the canopy area is](#what-the-canopy-area-is-t30-t30_buildings).

Where T30 reports canopy per census area, `T30_buildings` reports it per building, within `--buffer` metres of each footprint (`--buffer 0` for the footprint alone). For raster sources Spark shares the buildings out between its workers, which read the raster around them and count its pixels, so large CHM tile sets scale across cores; the vector source uses an `ST_Intersection` area ratio. CHM nodata pixels are excluded from `total_pixels` in both modules. Where CHM tiles overlap (e.g. several survey years), `data.chm_overlap` decides which heights are used — `latest` (default; the last path in sorted order, i.e. the latest year for `<dir>/<year>/` layouts) or `max` (per-pixel maximum) — in T30, T30_buildings and Trees alike; T30_buildings first composites overlapping tiles into non-overlapping chunks under the CHM cache, since it sums pixel counts per tile. One difference to keep in mind: T30_buildings counts every pixel *touching* a buffer while T30 counts pixels whose *centre* falls in the area. CHM tiles are searched recursively under `chm_tiles_dir`, matching `data.chm_pattern` (default `*.tif`); Defra VOM hillshades (`VOM_HS_*`, stored beside every height tile) are always skipped. In `Merge`, per-building canopy is averaged up to the geo level as `building_canopy_cover_<buffer>m` (included automatically when T30_buildings output exists).

### What the raster's pixels hold

A canopy height model, a canopy mask and a fractional-cover product are all "a canopy raster", and nothing in the numbers distinguishes them. Read as the wrong one the run still finishes: measured on fixtures, a 0/1 mask read as a height model has no pixel inside a 3–60 m band, so a fully wooded area reports **0%** cover, and a tile of 0/50/80/100% cover — truly 57.5% canopy — read the same way reports **25%**, keeping the pixels between 3% and 60% and dropping the densest ones. So `chm_tiles_dir` tiles say which they are:

```yaml
data:
  chm_tiles_dir: canopy/
  canopy_product: mask        # height (default) | mask | fraction
  canopy_fraction_max: 100    # fraction only: 100 for percentages, 1 for a 0-1 share
  canopy_nodata: 255          # applied only to tiles that declare none themselves
```

- `height` — metres, binarised by the run's `--low_threshold`/`--high_threshold` band. The default, and what a CHM is.
- `mask` — already thresholded by whoever made it: 1 is canopy, 0 is not. Refused if the tiles hold anything else, which is how a height model declared as a mask is caught.
- `fraction` — the share of each pixel under canopy, averaged over the area rather than thresholded. Values above `canopy_fraction_max` are refused: a percentage declared as a 0–1 share would otherwise read as a hundredfold canopy.

`canopy_nodata` covers the products that ship 255 or −9999 as plain numbers. Read as data those are canopy or a hole in the ground; declared, they leave the denominator, so the area reports cover over what was observed and the [coverage bounds](#how-much-of-the-area-was-observed) carry the rest. It applies only where the file itself is silent — a tile that declares a different value is refused rather than overridden, since one of the two is then wrong about this raster.

## What the canopy area is (T30, T30_buildings)

Canopy cover is a share of ground, so the canopy it is measured from has to be an area that exists. Both modules therefore clip and union before they divide: crowns are cut to the area or buffer, and the union of the pieces is taken, so a crown straddling a boundary contributes only its own part to each side, two records of the same overlapping canopy are counted once, and the canopy credited to an area can never exceed it.

### A point is not a crown

An inventory often records a trunk position and a crown area rather than a crown. Adding those areas up is not a measurement: before this was fixed, **two 60 m² point records in a 100 m² area reported 120% cover**, and in building buffers a single point among the crowns switched the whole calculation to summing recorded areas — a 20 m crown overlapping a 10 m buffer by a quarter went from 25% to **129.7%**.

Each point is now given a crown: a circle of the recorded `tree_area`, centred on the trunk, discretised as a 64-sided polygon whose area is exactly the recorded figure. The same clip-and-union arithmetic then runs over mapped and modelled crowns alike, and one point in a polygon inventory no longer changes how the polygons are treated.

The circle is an assumption, and it is reported as one. Beside `canopy_area_m2` — the measured canopy in square metres — every row carries `canopy_modelled_m2`, the part of that canopy coming from discs. An area whose canopy is mostly modelled is a different measurement from one resting on surveyed crowns, and the cover percentage alone does not say which it is. Where a disc overlaps a mapped crown the overlap counts in both figures, so the modelled number is an upper bound on what the assumption contributed. On a raster source nothing is modelled and the column is 0: a canopy pixel was observed as one.

A point with no positive `tree_area` gets no crown, since there is nothing to model it from, and the run says how many it dropped.

### How much of the area was observed

Cover is reported over the ground that was actually observed, which is the only honest reading of it — and not the number the 30 asks about. An area a fifth observed with canopy over half of what was observed observes 50% cover; its whole-area share is anywhere from 10% (the unobserved four fifths hold nothing) to 90% (they are all canopy). Published as "50%" the area meets the 30, and the run established nothing of the sort.

Every canopy row therefore carries four areas and the two ends they allow:

| Column | What it is |
|---|---|
| `canopy_area_m2` | the canopy measured, after clipping and unioning |
| `canopy_modelled_m2` | the part of it modelled from point records |
| `canopy_unknown_m2` | ground shaded only by crowns with no recorded height, left out of the cover |
| `observed_area_m2` | the area the source actually saw: valid (non-nodata) pixels, or the surveyed extent |
| `eligible_area_m2` | the ground in question: the area, or the building's buffer |
| `canopy_cover_min` | the whole-area share if none of the unobserved ground is canopy |
| `canopy_cover_max` | the whole-area share if all of it is, and every crown of unknown height counts |

Where the whole area was observed both bounds equal the observed cover, so a fully surveyed study reads exactly as it did before — including a treeless area, which reports 0% with both bounds at 0 rather than becoming unknown. Where the bounds straddle 30%, `meets_30` is left **unknown** and `t30_status` becomes `incomplete`, with `t30_evidence` naming the two ends and the share of the area behind them. The percentages in the area table then carry it in `unknown_meets_30`, as any other unmeasured part of the rule does.

Rolling up to a coarser geography re-derives the bounds from the summed areas rather than averaging them — a district is not the mean of its wards' uncertainty — and weights the cover by `observed_area_m2`, so a ward surveyed down one street does not speak for the ground nobody looked at.

#### Trees with no recorded height

A tree polygon counts as canopy only inside the height band, and an inventory often leaves some heights blank. Counting those crowns readmits the shrubs the band exists to exclude; dropping them understates canopy wherever heights are sparse. So they stay out of `canopy_cover`, and the ground only they shade is reported as `canopy_unknown_m2` and added to `canopy_cover_max`. An area at 20% with another 15% under crowns of unknown height is somewhere between 20% and 35%, so its `meets_30` is unknown; one at 40% meets it whatever those heights are. T30 also records `heightless_crown_pct`, the share of the area's mapped trees with no height. An output written before these columns is bounded as it was: re-run T30 or T30_buildings to get them.

#### Declaring what a tree inventory covers

A raster says what it did not see: nodata. A vector inventory does not, so without a declaration every area is taken to be fully surveyed — which is what the vector path has always assumed, and is wrong for the common case of a street-tree register covering the highway and nothing else. Two optional keys say otherwise:

```yaml
data:
  trees_dir: trees/
  tree_survey_extent: highway_boundary.gpkg   # what the survey covers
  tree_survey_includes_private: false         # whether garden trees are in it
```

`tree_survey_extent` bounds `observed_area_m2` to the area's intersection with it; canopy *outside* it is still measured, since the extent says what was looked at, not what may be counted. `tree_survey_includes_private` is recorded, not used: a public-realm-only survey understates canopy wherever gardens hold most of it, and left unset the record says the study has not said rather than reading it as a no. The guess verdance declines to make is the tempting one — deriving the extent from the trees' own convex hull would call a gap in the survey a gap in the canopy, or the reverse, with nothing to say which.

### What the figure was measured from

Two cities' canopy percentages are comparable only if they answered the same question, and the number carries none of that. The building and area parquets hold a `verdance_canopy` record:

- `source` / `release` — the canopy data. The same Cambridge square reads 7.63% under Meta CHM v1 and 12.78% under v2, so the release is part of the figure.
- `height_band_m` — what counted as a tree, read from the module's own run manifest rather than from the config in hand, which may have moved since.
- `pixel_size_m` — the sampling the cover was counted at where the run chose it (`--gee_scale`); null where it is the source's native grid.
- `imagery_dates` — the range across the tiles covering the area, from the sidecar written beside each cached Meta mask; null where the source declares no dates.
- `neighbourhood` — what "neighbourhood" meant: a census area at a named level, or a buffer of a given radius around each footprint.
- `pixel_edge_convention`, `crowns_clipped_and_unioned`, and for a vector inventory `point_crown_model`, `survey_extent` and `survey_includes_private`.

### Which pixels belong to which area

The two modules count raster pixels by different rules, and both are recorded in `utils.canopy.PIXEL_EDGE_CONVENTION`:

| Module | Convention |
|---|---|
| T30 | a pixel belongs to the area containing its **centre** — counted once, for one area |
| T30_buildings | every pixel **touching** the buffer counts, so a pixel can serve several buildings |

The difference is deliberate: areas tile the city and must not double-count, where buffers overlap by design. On a 20 m crown centred on an area boundary, the two paths agree — the vector path clips it to 200 m² a side, and at 1 m the pixel centres fall the same way — but they would not agree on a grid offset by half a pixel, which is why the convention is written down rather than inferred. At 1 m the discrepancy is smaller than the boundary itself is accurate to; at 10 m (`--gee_scale 10`) it is not, and an area smaller than a few pixels should be read with that in mind.

## Tree segmentation (Trees)

`Trees` derives the crowns T3 counts from a canopy height model, so the "3" can be measured anywhere a CHM exists:

```bash
verdance run -c config.yaml -p Trees --parallel --n_workers 32   # writes data.trees_dir/trees_<geo_code>.parquet
verdance run -c config.yaml -p T3 --buffer 50
```

The CHM is smoothed, treetops are found with a height-dependent circular local-maximum window, and crowns are grown from them with Dalponte & Coomes (2016) region growing — a numpy/scipy port of the lidR pipeline used for the Defra VOM trees (`preset: legacy_vom` reproduces it: ~99.7% of crowns match lidR one-to-one, at ~6× lidR's speed on one core). Large areas are processed in blocks with a halo, in parallel; a tree belongs to the block and region containing its treetop, so blocks and neighbouring regions never duplicate or cut trees.

Sources (`tree_segmentation.source`): `chm_tiles` mosaics the tiles under `data.chm_tiles_dir` — where tiles overlap, e.g. several survey years, `data.chm_overlap: latest` keeps the last path in sorted order (the latest year for `<dir>/<year>/` layouts) and `max` takes the per-pixel maximum across them, so a tree seen in any survey counts (in London, Defra's December 2020 VOM shows canopy at 36–49% of surveyed street trees vs 49–77% in 2018; `max` raised the share of inventory trees visible in the CHM from 52% to 77%); `meta` downloads the [Meta/WRI global canopy height](https://registry.opendata.aws/dataforgood-fb-forests/) tiles covering the area from AWS (release set by `data.meta_chm`, default v1: ~240 MB per zoom-9 tile; v2: ~20–250 MB per zoom-10 tile; cached) and segments them on their native grid, with lengths converted to ground metres.

Presets (`tree_segmentation.preset`, individual values overridable under `params`) were tuned with `scripts/tune_tree_segmentation.py`, scoring only trees T3 would count (crown > 10 m², height > 3 m) against the London borough tree inventory (recall on surveyed trees visible in the CHM; precision inside surveyed crowns, since council inventories omit private trees) and NeonTreeEvaluation (full precision/recall), with London boroughs split into tuning and held-out sets. Held-out results:

| Preset | CHM | London F1 | London recall | NEON precision / recall |
|---|---|---|---|---|
| `legacy_vom` | Defra VOM (`chm_overlap: max`) | 0.48 | 0.32 | 0.84 / 0.19 |
| `vom` | Defra VOM (`chm_overlap: max`) | 0.58 | 0.46 | 0.87 / 0.46 |
| `legacy_vom` | Meta | 0.41 | 0.33 | — |
| `meta` | Meta | 0.48 | 0.43 | — |

On an independent check — Cambridge City Council's 2024 inventory (20,779 trees, not used in tuning; `scripts/evaluate_trees_survey.py`) — `vom` raised the share of surveyed trees matched within 3 m from 34% to 46% (F1 0.56 → 0.68), while `meta` matched 23%, little better than `legacy_vom` on Meta: the gain on Meta did not transfer beyond London.

Meta's smoother, whole-metre heights still split about one surveyed crown in two, so expect its T3 counts to run higher than LiDAR's (over Cambridge: 147k vs 120k T3-eligible trees with the tuned presets).

## Reading someone else's tree inventory

A tree inventory verdance did not produce is a file somebody else made, and the three things that decide what it measures are the three a file most often fails to say:

```yaml
data:
  trees_dir: survey.gpkg
  trees_crs: EPSG:27700    # required when the file's coordinates carry no CRS
  tree_units: ft           # m (default) | ft — heights and crown areas
columns:
  tree_layer: crowns       # which layer of a multi-layer file holds them
```

- **Which layer.** A survey GeoPackage holds more than crowns: the points it was derived from, hedges, a metadata table. Reading whichever layer comes first measures whatever happens to be at the top of the file, so a file with several layers is read at `columns.tree_layer` and refused, with its layers named, if it has no such layer (`data.trees_layer_required: false` restores the old first-layer behaviour). A single-layer file is read whatever that layer is called — there is nothing to choose between.
- **Which unit of length.** A 60 ft crown and a 60 m one are the same number. Read as metres, a survey in feet makes every crown three times too tall and every canopy area ten times too large — which passes a height band and reports a canopy percentage without ever looking wrong. `tree_units: ft` converts heights by 0.3048 and areas by its square, on read, and the conversion is logged.
- **Which CRS.** Coordinates with no CRS are not in the study's CRS; they are in an unknown one. Labelling them with the study's puts every crown somewhere plausible and wrong, so an unreferenced file must declare `data.trees_crs` and is refused without it.

`verdance validate` checks all three against the file itself, plus its geometry type (crowns or trunks, never lines), that the height and area columns exist, and that its extent reaches the study area at all — a layer that misses the city is the visible symptom of each of the faults above, and the run it produces is not empty-looking: T3 counts zero trees everywhere and publishes a city with no canopy. It also checks that park access points reference parks that exist, since `columns.park_access_ref_col` values matching no park id drop every entrance and fall back to interior points for the whole study.

**The projection.** The loader refuses a geographic or non-metric `crs`, which catches the obvious mistake; the quiet one is a metric CRS made for somewhere else. `verdance validate` measures it rather than inferring it from the zone: a kilometre east and north of the study area's centre, and the square kilometre they span, against the ellipsoid. A correct UTM zone or national grid sits near 0.01%; Fiji measured in UTM 32N is 1.5% short in every direction and 3.0% small in every area, and Bogotá in Web Mercator 1.0% and 1.3% — so the rule's 300 m and 30% are measured on a stretched ruler, and every figure still looks like a figure. Anything past 0.5% is reported.

Study areas crossing the antimeridian are handled where it matters: a dateline boundary has no honest bounding box (GeoPandas describes it as spanning almost the globe), so canopy-tile selection and Overture queries use the RFC 7946 west-greater-than-east form and split into two boxes rather than walking the long way round. A Pacific fixture selects the same two tiles whole as it does processed in halves.

## Building heights (Heights)

Visibility needs a height for every building. `Heights` attaches one from an ordered chain of sources — for each building the first source with a valid height wins (`heights.min_height`–`heights.max_height`, default 2–300 m), and buildings no source covers get `heights.default_height` (6 m), flagged `height_source: default`, so they still block views:

```yaml
heights:
  sources:                      # first valid height wins
    - native                    # the footprints' own height (Overture, OSM, columns.building_height_col),
                                #   else floor count x storey_height (num_floors, or options levels_col)
    - gba                       # GlobalBuildingAtlas polygons
    - {source: utglobus, city: bogota}
    - {source: open_buildings_temporal, year: 2023}
    - ghs_built_h               # coarse global fallback
    - {source: file, path: /data/ndsm.tif, stat: median, name: lidar}
  default_height: 6.0
  storey_height: 3.0            # metres per floor, also Visibility's floor spacing
  min_overlap: 0.3              # vector sources: share of the footprint they must cover
```


The sources themselves, with their coverage and licences, are listed under [data sources](data-sources.md#building-height-sources).

Vector sources lend each footprint the area-weighted height of the source polygons covering it (so a block the source splits into several buildings still matches), when they cover at least `min_overlap` of it. Raster sources give the median (GHS: mean) of the pixels whose centre lies inside the footprint, or of every touched pixel for footprints smaller than a pixel; GHS cells are sampled on a 10 m grid so the mean approximates an area-weighted mean. Remote sources come through Google Earth Engine (`gee_project`) and are cached under the CHM cache directory (`data.chm_cache_dir`, else `$VERDANCE_CACHE_DIR`): rasters as tiles aligned to a fixed grid, polygons as small lon/lat chunks, so reruns and neighbouring study areas reuse them. Each source's heights are cached per source (`database/heights/`), and the combined table is `database/building_heights_<key>.parquet`, keyed by the chain and the buildings cache — a new chain builds a new table rather than reusing a stale one. The run logs the share of buildings each source supplied.

`scripts/evaluate_heights.py` compares the cached sources against reference heights. Against Verisk heights in Cambridge (45,719 buildings; `--levels_col premise_floor_count`):

| Source | Coverage | MAE (m) | Bias (m) | Spearman |
|---|---|---|---|---|
| `ghs_built_h` | 95% | 3.3 | −2.9 | 0.29 |
| `gba` | 89% | 4.1 | −3.9 | 0.38 |
| floor count × 3 m | 99% | 2.6 | −2.5 | 0.30 |

Both global datasets run 3–4 m below Verisk, whose two-storey median of 8.9 m suggests it measures to the roof ridge, and rank buildings only weakly. Over Bogotá's 2.17 M Overture footprints the chain above took heights from GBA for 81%, Open Buildings Temporal 10%, GHS-BUILT-H 4%, UT-GLOBUS 1% and Overture 0.1%, leaving 4% at the default (16 min, 8 GB peak memory).

## Tree visibility (Visibility, optional)

Where T3 counts trees *near* a building, `Visibility` counts the ones that can be *seen* from it. It looks from the windows: observer points every `visibility.facade_spacing` metres (5) around each footprint, `facade_offset` (0.5 m) outside the wall, at the eye height of every floor (`floor i: i × heights.storey_height + eye_height`, 1.5 m up; at least one floor). Walls shared with a neighbour (terraced houses) have no windows. It looks at each tree's treetop (`top_x`, `top_y` from `Trees`, else a point inside the crown) and `crown_points` (4) points on its crown at `crown_point_height` (2/3) of its height. A tree is visible when some window sees some target point over every obstacle — every building, the observer's own included, at its `Heights` height, and the vegetation — as flat-topped prisms on flat ground (grazing contact blocks). Inside the target tree's own crown only buildings block, so a tree never hides itself, nor do crowns overlapping it. The candidates are the trees T3 counts — centroid within `--buffer` m, above `--tree_area`/`--tree_height` — with the distance measured exactly, whereas T3's polygonal `ST_Buffer` trims up to ~2% of the radius at the corners, so `candidate_trees` can exceed `tree_count_<b>m` by a tree or two (3% of Bogotá's buildings at 50 m, 11% at 100 m). Smaller trees still block views.

Since visibility only improves with height, each building–tree pair reduces to the lowest eye height from which the tree is visible. Per building the output has `visible_trees` (seen from some floor), `visible_trees_ground` (from the ground floor), `candidate_trees` (T3's count), `n_floors`, `building_height` and `height_source`.

Two engines share these definitions:

- **`raster`** (default) — casts the sightlines over a surface model on a `visibility.resolution` grid (1 m): buildings burned at their heights plus the vegetation, which is the canopy height model when one is configured (`data.chm_tiles_dir`, `data.meta_chm` or `tree_segmentation.source`; CHM pixels falling on roofs are cleared when `mask_chm_buildings` is true) and the tree crowns at their heights otherwise (`vegetation: auto|chm|crowns`). A numba kernel visits every pixel each sightline crosses, in parallel (`--parallel --n_workers N` sets the threads, default 16); buildings are processed in `tile_size` tiles (2 km). It needs no Spark. Edges are only as sharp as the grid: a sightline that clips a building corner by less than a pixel may be judged differently from exact geometry (set `resolution: 0.5` to tighten).
- **`vector`** (`--vis_engine vector`) — the exact computation in Sedona SQL, intersecting every sightline with every footprint and crown polygon; a reference for small areas, writing `Visibility_vector/` so Merge never mixes engines. On the synthetic city both engines agree on 47 of 48 buildings (the other differs by one ground-floor tree, a sightline grazing a building corner); on three Cambridge output areas (312 buildings) they agree on `meets_3` for 99.7% of buildings, with the raster engine seeing 2.5% fewer trees on average, at ~1 s per area against ~50 s.

Building heights come from the `Heights` chain (built on the first Visibility run when missing) and tree heights from `tree_height_col`. Visibility needs crowns in `data.trees_dir`, and by default reads terrain from Earth Engine (below): set `terrain.source: null` for flat ground without Earth Engine.

**Who looks, and what blocks.** A study selects its observers — `columns.building_use_col`/`building_use_value` keeps only the homes, or `osm.building_types` only the dwellings — and a building excluded from the study is excluded from the *study*, not from the *world*: a warehouse is not a home, but it is still in the way. So the selection is applied twice over. The footprints that fail the filter are written to `database/excluded_buildings.parquet`, get heights from the Heights chain like any other, and block sightlines; they are never observers, never enter the denominator, and appear in no output row. Visibility therefore tests every sightline against three footprint layers — `buildings.parquet` (the study), `excluded_buildings.parquet` (dropped by use) and `context_buildings.parquet` (the ring beyond the study area, below) — plus the vegetation and the terrain. Buildings whose use column is null are kept as observers, not discarded: an unrecorded use is not evidence of a non-residential one, and the run logs how many there were.

A file source carries its own excluded footprints, but OSM does not: `osm.building_types` decides which buildings are *fetched*, so the uses it leaves out were never downloaded and cannot obstruct anything. A Visibility run warns when that is the case, and when a use filter is set but no `excluded_buildings.parquet` was written, rather than silently reporting views through buildings that exist.

**What "three" measured.** Three trees per home means one thing counted as crowns standing within a radius and another as crowns a window can actually see, and the figure carries neither: in the 50 m Bogotá run below, 28.9% of buildings had three nearby and 10.7% three in view. The building and area parquets hold a `verdance_t3` record — the `metric` (`proximity` or `visibility`) and the `measure` in words, the `observer_definition` the filters amount to, the `radius_m`, the `tree_criteria` (minimum crown area and height, read from the module's own run manifest), and the `height_sources` in the order they were tried. For the modelled measure it adds the `observers` (facade spacing and offset, eye and storey height, and that every floor is tried while `visible_trees_ground` reports the ground floor alone), the `obstacles` (each of the three footprint layers, the ring width, and other trees' crowns) and `terrain`, which names what was *configured* rather than what was applied — only the raster engine reads terrain, the vector engine assumes flat ground whatever is set, and the record cannot see which engine ran. Map headings and the viz catalogue read the metric from that record, so a figure says "trees in view" or "trees nearby" rather than a bare "Meets 3".

**Terrain.** The raster engine stands everything on the ground: buildings sit flat at the ground under their representative point plus their height, vegetation on the ground, windows and targets on the ground under them (floors stay relative to it), and the bare ground itself — a hill, a ridge — blocks sightlines. The ground comes from `terrain.source`:

```yaml
terrain:
  source: fabdem      # fabdem (default) | copernicus | nasadem | /path/to/dtm.tif or directory | null (flat)
  resolution: 30      # Earth Engine download resolution (m), resampled bilinearly onto the visibility grid
```

The terrain sources and their licences are listed under [data sources](data-sources.md#terrain-sources).

Use a bare-earth model: surface models already contain rooftops and canopy in cities, so building and tree heights would be counted twice (in central Bogotá Copernicus reads 8 m above FABDEM). DEM tiles are cached under the CHM cache directory. The vector engine always assumes flat ground. In Cambridge (flat) terrain changed the visible-tree count of 1.2% of buildings and `meets_3` for 12 of 45,682.

**Study-area edges.** `context_buffer` (default 100 m, a top-level key; 0 disables) gathers context in a ring around the study area, so edge buildings are judged like any other:

- *Buildings* — with a remote building source (`osm`, `overture`, `open_buildings`) the ring's footprints are fetched once into `database/context_buildings.parquet`. They get heights from the Heights chain and block views, but belong to no area, so they are never observers and appear in no output. A building file is used whole, so extend it past the study area to cover the ring.
- *Trees* — a full `-p Trees` run also segments the ring into `trees_context.parquet` (`--geo_code context` does only the ring, e.g. for an existing run), so trees just across the boundary count for edge buildings in T3 and Visibility; Tree_count and T30 still count only trees inside each area. A tree file is used whole.
- The canopy height model and the DEM are read past the boundary anyway.

First results (raster engine, 16 threads):

| Study area | Buffer | Run time | Candidates | Visible (ground floor) | Meets 3: proximity → visibility |
|---|---|---|---|---|---|
| Cambridge — 45,682 buildings, Verisk heights, VOM crowns | 50 m | 1.5 min | 16.9 | 11.0 (9.9) | 96.9% → 92.2% |
| | 100 m | 1.8 min | 62.8 | 21.9 (17.1) | 99.5% → 97.2% |
| Cambridge, GBA heights instead | 50 m | 1.6 min | 16.9 | 10.8 (10.3) | 96.9% → 93.0% |
| Bogotá — 2.17 M buildings, global heights, Meta CHM | 50 m | 8 min | 4.7 | 1.2 (1.0) | 28.9% → 10.7% |
| | 100 m | 9 min | 20.9 | 2.8 (2.1) | 60.7% → 17.5% |

These runs used flat ground and no context ring. With FABDEM terrain and the 100 m ring (210 k ring trees, 10.6 k ring buildings), Bogotá took 13 min per buffer; the share meeting the 3 by visibility barely moved (10.7% → 10.7% at 50 m, 17.5% → 17.6% at 100 m) — most of the city sits on the flat Sabana — but terrain changed the visible-tree count of 27–34% of buildings on the eastern hillsides (Chapinero, La Candelaria, Santa Fe) against 6–8% on the plain, and the ring added candidates for 0.3% (50 m) and 0.9% (100 m) of buildings. Rerunning T3 with the ring trees raised the count of 6,328 edge buildings at 50 m (the share meeting the 3 by proximity went from 28.9% to 29.0%). After Merge, 0.2% of Bogotá's buildings meet 3-30-300 with 3 = trees nearby and 0.1% with 3 = trees in view — the 30 is what holds the rule back (0.3% of buildings have 30% canopy within 100 m) — and per UPZ 21–36% of the trees within 50 m of a building are in view from it (10–19% within 100 m). Peak memory was 0.6 GB (Cambridge) and 4.3 GB (Bogotá). Swapping Verisk for GBA heights in Cambridge changed `meets_3` for 1.6% of buildings. Where vegetation comes from the CHM, every canopy pixel blocks — street trees hide each other — so a smaller share of the candidates is visible than with crown polygons.

## Spectral indices (Spectral, optional)

A spectral index summarises what a satellite saw. What it means depends on where
the images come from, which part of the year they were taken in, and which
pixels were looking at the ground.

### Where the images come from

| `source` | What it is | What it needs |
| --- | --- | --- |
| `aws` *(default)* | The [open Sentinel-2 archive on Amazon](https://registry.opendata.aws/sentinel-2-l2a-cogs/): surface reflectance (Level-2A), found through the [Earth Search](https://element84.com/earth-search/) catalogue. Only the part of each image over the study area is downloaded | An internet connection. No account, and nothing to pay |
| `earth_engine` | Any Sentinel-2 or Landsat collection on Google Earth Engine (`--imagery_ee_path`; `COPERNICUS/S2_HARMONIZED` unless set) | `gee_project`, and the boundaries uploaded as `gee_boundaries_asset`. Free use has a [monthly quota](https://developers.google.com/earth-engine/guides/noncommercial_tiers) |

Set it as `spectral.source` or `--spectral_source`. A config that sets
`cloud_mask: cloud_score_plus` or a `cloud_score_*` value, or a run with `--imagery_ee_path`, uses Earth
Engine without being asked to, because only Earth Engine has those.

With their own defaults the two do not give the same numbers, so use one source for all the areas and
years you compare. They differ in three defaults, shown below, and in the images:
Amazon's are corrected for the atmosphere, while the default collection on Earth
Engine is not, which makes vegetation look less green.

With the same settings and the same kind of image they agree. Over Cambridge's
426 output areas in 2024, Amazon and Earth Engine's `COPERNICUS/S2_SR_HARMONIZED`
(both `scl`, median, at most 60% cloudy) differ by 0.001 NDVI at the median and by
less than 0.015 in nine areas out of ten. With each source's defaults for cloud
masking and compositing, Earth Engine's default collection, and images at most 60%
cloudy from both, Amazon's NDVI was
0.04 lower in Cambridge and 0.06 lower in Bogotá, with the areas in nearly the same
order (rank correlation 0.95 and 0.99).

`clear_observations` also counts differently: from Amazon, all images of one day
are one look; from Earth Engine, every image counts, so ground where two images
overlap counts twice. That also raises a `max` there: in Cambridge, over February
and July 2022, Earth Engine's maximum NDVI was 0.03 higher, and only 0.006 higher
once Amazon's overlapping images were counted separately too.

The archive on Amazon is good from 2018. In 2017 it has fewer images, and before
that next to none: six cities on six continents had 23 to 88 usable days in every
year since 2018, but 18 to 52 in 2017. A period with no image is an error that
says so.

### Choosing the images

Settings go in the config's `spectral` section or, where there is an option, on
the command line, for `verdance run -p Spectral` and `verdance run-all` alike.
The command line wins.

| Config | Option | What it does | Unless set |
| --- | --- | --- | --- |
| `years` | `--years 2023 --years 2024` | Whole calendar years, or the part of each that `months` or a season picks | — |
| `months` | `--months 6 --months 7` | Only these months of each year, or of the period | every month |
| `season_start`, `season_end` | `--season_start 10-01 --season_end 03-31` | A season in each of the `years`; it may cross the new year | — |
| `start_date`, `end_date` | `--start_date`, `--end_date` | One period, when no `years` are given. `end_date` is the day after the last one | 2024-01-01 to 2025-01-01 (`aws`) or 2024-12-31 (`earth_engine`) |
| `max_cloud` | `--max_cloud 40` | Leaves out images with more than this percentage of cloud | 60 (`aws`), 10 (`earth_engine`) |
| `cloud_mask` | `--cloud_mask scl` | How cloudy pixels are found in the images that are left | `scl` (`aws`), `cloud_score_plus` (`earth_engine`) |
| `mask_shadows` | — | Also leaves out cloud shadow | `true` |
| `composite` | `--composite p90` | What each pixel keeps of its clear values: `median`, `max`, `mean`, or a percentile such as `p90` | `median` (`aws`), `max` (`earth_engine`) |
| `min_observations` | `--min_observations 3` | Fewest clear images an area may be measured from | 1 |
| `indexes` | `--spectral_indexes EVI` | Any index of the [Awesome Spectral Indices](https://github.com/awesome-spectral-indices/awesome-spectral-indices) list that Sentinel-2 can give; repeat per index | NDVI, NDWI, NDBI |

For example, the summers of three years, from images at most 40% cloudy:

```yaml
spectral:
  years: [2022, 2023, 2024]
  months: [6, 7, 8]
  max_cloud: 40
```

`verdance run-all --dry_run` then says how many images match, before
downloading any.

A `median` or `mean` describes the period as a whole. A `max` keeps each pixel's
greenest moment, which one missed cloud or a flooded field can decide; a
percentile such as `p90` is close to it but steadier.

### Which pixels were looking at the ground

`max_cloud` keeps or drops a whole image. A scene
that is 6% cloudy passes a 10% filter and brings its clouds and their shadows
into the composite with it, pixel for pixel. So `spectral.cloud_mask` screens
each pixel instead:

| `cloud_mask` | What it reads | When to use it |
| --- | --- | --- |
| `cloud_score_plus` *(default for `earth_engine`)* | Google's [Cloud Score+](https://developers.google.com/earth-engine/datasets/catalog/GOOGLE_CLOUD_SCORE_PLUS_V1_S2_HARMONIZED) `cs_cdf` band, linked to each Sentinel-2 scene: a per-pixel clear-sky score that accounts for clouds and the shadows they cast. Only on Earth Engine | Anything Sentinel-2, top-of-atmosphere or surface reflectance |
| `scl` *(default for `aws`)* | Sentinel-2 L2A's own scene classification: medium and high cloud probability, cirrus, defective pixels, and (with `mask_shadows`) cloud shadow | Surface reflectance, from either source |
| `none` | Nothing — scene-level filtering only | Reproducing a study published before per-pixel screening existed |

`cloud_score_threshold` is the `cs_cdf` value at or above which a pixel counts
as clear (default `0.6`; Google documents 0.50–0.65 as the working range).
Higher keeps fewer, cleaner pixels.

What this changes is not subtle. Over a pixel of vegetation seen clear on one
date and under cloud on another, with both scenes inside a 10% cloud filter:

| | Scene filter only | Screened per pixel |
| --- | --- | --- |
| NDBI, max composite | **+0.011** (the cloud: bright in both bands, so `max` picks it) | **−0.25** (the vegetation) |
| NDVI, median composite | **0.256** (halved by the cloudy date) | **0.500** |

A pixel that was *never* seen clear is worse than wrong: the scene-level filter
published NDVI 0.091 and NDBI +0.011 for it — a reading of cloud tops,
indistinguishable in the output from bare ground.

### How many clear looks the number rests on

Every run writes `clear_observations` beside the indices: the number of
clear images behind each area's value, as the median over its pixels.
An area backed by forty clear days and one backed by a single lucky glimpse no
longer read alike, and an area whose count is `0` was never seen clear at all —
its indices are **unknown**, not low. `spectral.min_observations` sets the
fewest looks an area may be measured from; below it the indices are published as
null rather than as an average of too little. Aggregated to a region, the count
is the region's **lowest** area rather than its mean: a region's indices are
only as well observed as its worst-observed area, and a mean would let forty
clear days in one area cover for none in the next.

### Which part of the year

`years` with `months` picks parts of calendar years, so it cannot express a growing
season that crosses the new year — which is every growing season south of the
equator. `spectral.season_start` and `season_end` are written as `MM-DD` and
`spectral.years` lists the calendar years each season *begins* in:

```yaml
spectral:
  season_start: "10-01"   # Bogotá, Nairobi, Melbourne: a season that wraps
  season_end: "03-31"
  years: [2022, 2023]
```

That queries 1 October 2022 – 31 March 2023 and 1 October 2023 – 31 March 2024,
and nothing in between. Both boundaries are inclusive. Where the closing
boundary falls later in the year than the opening one the window stays inside
one calendar year, so a northern-hemisphere season needs no special handling.
A season or `years` on the command line replaces the dates in the config, and the
other way round.

### What the figure was measured from

The run manifest records the source and sensor, the resolved windows, the compositing
method, the cloud mask and its threshold, and `min_observations` — and, beside
them, the dates and scene count that actually came back, which is not the same
thing as the window that was asked for. `Merge` copies that record onto
`database/T3_30_300_spectral.parquet` as `verdance_spectral`, so a published
index can still say what it was measured from years later.

## Walking distance to a park (T300)

T300 reports two distances per building: `distance_euclidean`, the straight line from the footprint to the nearest qualifying park polygon, and `distance_manhattan`, the walk — a shortest path over the road network weighted by `road_edge_length`, between a park entrance and the footprint.

### What the walk is made of

A footprint and a park entrance are points; the network is a set of lines. Each end of the walk therefore has a **straight-line approach** onto the network, and both are included in the reported distance. Points are attached to a position *along* the nearest edge rather than to its nearest vertex: a home and a gate 200 m and 250 m along a 1 km street are 50 m apart, where snapping to vertices would send the walk out to the end of the street and back for 450 m — failing the 300 for no reason but where the graph happens to have a node.

Those approaches cross whatever lies between the point and the street — a fence, a railway cutting, a river. Past `max_snap_distance` metres (default 100) that is not a walk but a guess, so the point is not attached at all and the building is reported with the reason instead of a number. The case this is for: a park with no mapped entrance gets its own interior point as a stand-in access point, and before the limit a house 20 m off the street was reported **150 m** from a park it has no mapped way into — 20 m to the street, 50 m along it, and 80 m straight through the boundary. Set `max_snap_distance: 0` to lift the limit, and raise it for rural areas where homes genuinely stand a long way off any mapped way.

Each building publishes `building_snap_distance` and `park_access_snap_distance` — how much of the reported walk was straight-line, at each end — with the second belonging to the entrance actually used, not the nearest one.

### Which entrance, and how well it is known

Not every access point is an entrance. Three tiers are distinguished, and each access point carries its tier in `access_evidence`; the building row publishes the tier of the entrance the walk actually used, in `park_access_evidence`:

| `access_evidence` | What it is |
|---|---|
| `mapped_entrance` | A node tagged as an entrance or gate on the park. Someone surveyed a way in |
| `path_crossing` | A point where a mapped path or road crosses the park boundary. A way in is implied by the network, not stated |
| `interior_point` | No gate and no crossing: the park's own interior point stands in. Not evidence of a way in at all — a guess, and the reason `max_snap_distance` exists |

Each park is judged on its own evidence, so a surveyed park beside an unsurveyed one is not dragged down to the weaker tier. The tiers are a precedence, not a union: a park with a gate publishes only its gates, and the crossings and the interior point are not added as extra candidates. When the study supplies its own access-point file, every point is `supplied` — verdance has no basis to grade what it did not derive. A run logs the counts per tier and warns when any park fell back to its interior point.

### Which spaces count as a park

`park_min_area_ha` and `columns.park_function_col` / `park_function_value` decide which polygons are parks at all; everything downstream measures distance to that set. `park_function_value` accepts a list as well as a single value, because what counts as public green space is local — a study may need `["park", "garden", "recreation_ground"]` where another needs one tag. Each park keeps its measured `park_area_m2`, so the area filter can be audited after the fact rather than inferred from the geometry again.

The judgement is recorded with the results. The building and area parquets carry `verdance_park_eligibility` metadata naming the size limit, the qualifying column and values, and the access evidence tiers in play, plus `quality_assessed: false` — verdance filters on what the data says a space *is*, never on whether it is pleasant, safe or maintained, and the flag says so rather than letting a reader assume otherwise. A sibling `verdance_distances` key labels which distance each column holds, straight line or network walk, so an export does not have to know the column-naming convention.

### Why a building has no walk

Four different things end a route with no number, and `route_status` says which:

| `route_status` | Meaning |
|---|---|
| `routed` | A walk was found. `distance_manhattan` is it |
| `no_access_in_range` | No park access point anywhere in the search buffer. A finding about the city |
| `building_off_network` | The footprint is further than `max_snap_distance` from any mapped way |
| `access_off_network` | Park entrances exist, but none within `max_snap_distance` of the network — a fenced park, or a park whose only access point is an interior stand-in |
| `no_route` | Both ends are attached and the network does not join them: a genuine island, or a road layer that was never noded |

Only `no_access_in_range` licenses reading a missing distance as "this building has no park within 300 m". Merge enforces that: with a search buffer of at least 300 m, a null distance evaluates `meets_300` to `False` under that status alone, and leaves it unknown under the other three with the cause in `t300_evidence`. Before T300 recorded the reason, all four read as a documented absence, so a building whose walk simply could not be measured was published as non-compliant. A T300 output written before `route_status` existed keeps the old reading, since it cannot say why.

A region whose buildings end without a walk logs one line naming the counts, not one line per building.

### Networks that are genuinely apart

Disconnected components are kept, not bridged. A building on an island reaches its own island's park and not the mainland's, and a park across a river is reached over the bridge — 1.7 km where the straight line is 100 m. Both follow from seeding the search from a virtual node joined to *every* entrance rather than from one of them, and both are pinned as regressions.

## Merge and the 3-30-300 rule

`Merge` accepts `--t3_buffers`, repeated once per buffer (e.g. `--t3_buffers 50 --t3_buffers 100`; default 10, 25, 50, 75 and 100), and combines every requested T3 buffer (each listed buffer must already have T3 CSVs); Spectral, T30_buildings and Visibility outputs are included only if present. It aggregates to `--geo_level`, which for Merge defaults to the **second-finest** level of `columns.geo_levels` (or the DGGS cell level, e.g. `h3_9`, when a DGGS is configured), reading sub-geo results at `--sub_geo_level` (default: finest).

Per area it reports means — `tree_count_<b>m`, `canopy_cover` (area-weighted), `park_distance_manhattan` (road network) and `park_distance_euclidean`, plus `building_canopy_cover_<b>m`, `visible_trees_<b>m` and `visible_trees_ground_<b>m` when available — and `total_trees`. `total_trees` is filled with 0 for an area absent from Tree_count's output, whose spatial join is inner-join by construction so an absent area holds no tree — but only where Tree_count's manifest records that it finished that area's region. For an area in a region Tree_count failed on, or never attempted, the column is null rather than a zero that would read as a count. It is null too where Tree_count ran on finer regions than the merge and only some of an area's were counted: the partial sum is not the area's total. `total_trees_min` holds what was counted, a lower bound equal to `total_trees` wherever that is known, and `total_trees_status` says `measured` or `incomplete`. With Visibility it also reports `share_visible_<b>m`: the % of the area's building–tree pairs within the buffer where the tree is in view (Σ visible ÷ Σ candidates).

Because the rule is a test every home should pass, Merge also evaluates it **per building** and writes `database/T3_30_300_buildings.parquet` with `meets_3`, `meets_30`, `meets_300` and `meets_3_30_300`. The per-area table gains `pct_meets_3`, `pct_meets_30`, `pct_meets_300` and `pct_meets_3_30_300`, each with the counts behind it (see [Counts and denominators](#counts-and-denominators)):

- **3** — at least 3 trees within `--rule_t3_buffer` metres (default `50`): counted by T3 (`--rule_t3_metric proximity`, the default) or visible from some floor (`--rule_t3_metric visibility`, needs Visibility at that buffer). Whenever both outputs exist the table keeps `meets_3_proximity` and `meets_3_visibility` beside `meets_3`, and the combined rule under each, `meets_3_30_300_proximity` and `meets_3_30_300_visibility` (with `pct_` of all four per area), and the parquet's `verdance_rule` metadata records which metric and columns the rule used
- **30** — canopy cover of the building's census area (the neighbourhood reading of the rule) is ≥ 30%; with `--rule_t30_buffer N`, T30_buildings canopy within N metres of the building instead
- **300** — distance to the nearest park is ≤ 300 m, straight-line by default (`--rule_distance euclidean`, as in the WHO guideline) or `network`

A part of the rule with missing input is left null and excluded from that percentage; the combined rule only has a result where all three are known. A part of the rule whose region the run recorded as **failed** is left null too, value or no value: a region that succeeded once and failed on a later run keeps the earlier CSV on disk, and a number the latest run does not stand behind is not published. The one exception is the 300 m rule when `osm.fetch_buffer >= 300` (the 2 km default): a building with null park distance had no reachable park within the search buffer, so `meets_300` evaluates to `False` rather than null — but only where T300 actually searched that building's region (`t300_status` of `measured` or `unreachable`). Where T300 failed on the region or never ran it, the distance is null for an entirely different reason, and `meets_300` stays null rather than reporting a district as non-compliant because the run crashed on it. T3 and Visibility counts are proxies for "seeing" trees: T3 counts trees near the building, Visibility checks line of sight.

### Parent and child area codes

An area code identifies its area only within its parent. Two districts that each have a `Ward 01` are ordinary in census hierarchies, and until the parent code was carried through, Merge looked the parent up from the child code alone and matched both: on a fixture where one district's `Ward 01` had 10% canopy and the other's had 60%, **both districts reported 35%** — and 55 trees, the sum of the two. Not a crash, and not an implausible figure; the same wrong figure in both areas.

T30, Tree_count and Spectral each loop over a parent code and write one CSV per parent, so they know the parent. They now record it as a column, and Merge joins on the full parent–child key: `aggregate_t30`, `aggregate_tree_count`, the spectral roll-up, and the per-building canopy join all use it. An output written before this still works — the lookup through `census_boundaries.parquet` is all a bare child code supports — but Merge logs a warning naming the table, because a halved canopy figure nobody was told about is worse than a noisy one. Re-run the module to record the code.

### What the overlay decides

`census_buildings_overlay.parquet` maps each building to its areas and defines the row set of every per-building output. Two of its decisions used to be silent and are now reported:

- A building whose representative point falls in **no** area is dropped — the overlay is an inner join — so it appears in no output and in no denominator. That is usually a boundary file that does not cover the footprints' extent, or a CRS mismatch.
- A building on the edge two areas share matches both (the join uses `intersects`, so a point exactly on the line is kept) and is assigned to the first match. Merge needs exactly one area per building, so the choice stands, but it is arbitrary and the count is logged.

A footprint with no `building_id` is kept. When the parquet cache is built it is given an id derived from its geometry (`noid_…`), the same one on every rebuild, so it is measured and counted like any other home. A weights file cannot match it, so it appears in `unweighted_buildings`. A cache built before this drops such buildings and logs how many; `--rebuild_cache` brings them back.

### Which outputs are read

Merge reads each module's per-region CSVs, and leaves out those of a region whose latest run the manifest records as failed: the file is from an earlier run, and its values become unknown until the region is re-run. A region the manifest does not mention keeps its file. CSVs written by different versions of verdance can share a directory; their columns are matched by name.

### Counts and denominators

A percentage does not say what it is over, and this one is not over what a reader assumes. `pct_meets_3` is the share of buildings meeting the 3 **among those where it is known** — a district whose T3 run failed on half its buildings reports the rate of the half that survived. That is the right denominator (a run that crashed should not drag a district's score down as though it had been measured and failed) but reading it as "% of buildings in the district" overstates how much of the district was looked at, and two runs over the same city can report the same 40% with a thousand buildings behind it and with twelve.

So every percentage is published with its own denominator. Per area, for each part of the rule and for the combined rule:

| Column | Meaning |
|---|---|
| `eligible_buildings` | Buildings of the area in the overlay. One column, not one per part of the rule: eligibility is a property of the city, not of a module's run |
| `evaluated_<flag>` | Buildings where the part of the rule is known — **the denominator of `pct_<flag>`** |
| `pass_<flag>` / `fail_<flag>` | The two measured outcomes |
| `unknown_<flag>` | `eligible_buildings` − `evaluated_<flag>`: a module that failed on the region, a value no run stands behind, or an identifier that never joined |

`pass + fail + unknown` equals `eligible_buildings` for every part of the rule in every area, and `pct_<flag>` is null rather than 0% where no building has a result. The parquet's `verdance_denominators` metadata maps each `pct_` column to its denominator column, so an export or a map can label a percentage without re-deriving the convention. In the dashboard, the explanation of each percentage says it is over the buildings with a result, and **More figures** gives their number.

### Buildings, dwellings and residents

A building is one building whether it holds one household or a hundred, so a pass rate over buildings answers a question about the *building stock*. The rule is about people. The two readings part company wherever buildings differ in size: a tower of 100 flats that meets the rule beside a bungalow that does not is 50% of the buildings and 100 of 101 homes.

Where a study has per-building dwelling or resident counts, declare them and both readings are published:

```yaml
weights:
  column: dwellings        # nothing is weighted until this is set
  path: dwellings.csv      # CSV, parquet or vector, joined on id_column; null reads the column off the buildings layer
  id_column: toid          # which column of that file holds the building id (defaults to columns.building_id)
  unit: dwellings          # dwellings | residents — named in every weighted column
  year: 2021               # reference year of the counts
  source: ONS 2021 Census  # where they came from, in words
```

Every column in the table above gains a twin counted in `unit` rather than in buildings — `pct_dwellings_<flag>` over `eligible_dwellings`, with `evaluated_`, `pass_`, `fail_` and `unknown_` beside it — and `verdance_denominators` maps each one to its own denominator just as it does for the building counts. The weights ride with the footprint from the parquet cache (`building_weight`), so every reading of the rule is weighted by the same numbers; configure them after the cache was built and Merge says to rerun with `--rebuild_cache` rather than quietly publishing buildings only.

A building with no count is absent from the weighted figures entirely, rather than counted as zero, which would dilute every percentage by the share of the stock nobody counted — `unweighted_buildings` says how many were left out. A recorded zero is different: a shed with 0 dwellings was counted, and contributes nothing. A negative count is treated as unmeasured, and two rows for one building are refused outright rather than summed, since a file that merely repeats a footprint would otherwise invent homes. The counts stay fractional where they are fractional: residents apportioned from a census block are not whole people per building.

What the weighted figures represent is recorded with them, in a `verdance_weights` key on both parquets: the `unit`, the `column` and where it was `read_from`, the `source` and `reference_year` as the study stated them, the `represented` total, and `buildings_counted` / `buildings_total` / `coverage_pct`. The coverage is the figure that misleads if it is missing — a city whose dwelling file reaches a third of its footprints can publish a confident-looking percentage over that third — and a 2011 count over 2024 footprints represents the 2011 population, not today's.

### A locally adopted target beside the rule

In a dry city, tree canopy is the wrong thing to ask for: a municipality may
adopt a vegetation-cover target met by drought-adapted shrub, irrigated grass
or shade structures, and meeting it is a real achievement that is not a 30%
canopy share. The `local_target` config block declares one — its name, the
published column it is tested on, the threshold, and who adopted it — and Merge
publishes `meets_local_target` beside the rule's flags with its own pass rate
and denominators, plus a `verdance_local_target` record saying whose target it
is. It never enters `meets_30` or `meets_3_30_300`: folding the two together
would make two cities' "30" mean different things under the same name. See
[Assessing a run](assessment.md#a-locally-adopted-target-beside-the-rule).

### The 10 m raster

A `Spectral` run also saves the composite its averages are taken from, as `database/spectral_raster.tif`: one band per index plus `clear_observations`, at 10 m, in the UTM zone of the study area. The map shows it under **Satellite**. `--no-overwrite` keeps a file made with the same settings and boundary, and `--no-spectral_raster` skips the download.

With images from Amazon, areas and grid cells are both measured from this file: each gets the median of the pixels whose centre falls inside it. A run that finds no image, or cannot read them, leaves the last file and results as they were.

A grid run (`--dggs`) only reads the file, so it refuses satellite options that differ from those the file was made with.

With Earth Engine, the census averages come from Earth Engine itself, so saving the raster does not change them. Grid cells get the median of the raster's pixels, because sending tens of thousands of cells to Earth Engine is slow. The two ways give nearly the same value: over Bogotá's 112 UPZ areas they differ by 0.001 at the median and 0.004 at most, and over Cambridge's 426 much smaller output areas by 0.005 NDVI at the median and 0.03 at most. When a region is too large for Earth Engine to average in one request, its areas are sent in smaller groups. The values are the same.

### How far the settings move the answer

The rule fixes three numbers and leaves open what each is measured over. On a
400-building fixture the combined pass rate ran from **3.8% to 21.0%** across
the eight combinations of settings an ordinary run already publishes columns
for. `verdance assess` reports that span, with or without field observations —
see [Assessing a run](assessment.md).

### Detecting a partial run

A run that failed on one district writes the same full table as a clean one, with the same plausible percentages, so a script driving the pipeline needs something to branch on. Merge writes `database/merge_outcome.json` (`merge_outcome_<grid>.json` under a DGGS) beside the merged table:

```json
{
  "outcome": "partial",
  "eligible_buildings": 48213,
  "units": 112,
  "unknown": {"meets_3": 1840, "meets_30": 0, "meets_300": 1840, "meets_3_30_300": 1840},
  "units_with_unknowns": {"meets_3": 4, "meets_30": 0, "meets_300": 4, "meets_3_30_300": 4}
}
```

When the modules being merged disagree about what they measured, a `provenance` key records that too (see [Which results are comparable](#which-results-are-comparable)) — a complete run over incomparable inputs is worse than a partial one over consistent ones.

`outcome` is `complete` only when no part of the rule has an unknown anywhere. `units_with_unknowns` is there because one unmeasured building and half the city are both "partial" and a caller usually needs to tell them apart. A partial run still exits 0, since failing on one district of forty is ordinary and the rest of the table is worth having; `verdance run -c config.yaml -p Merge --fail_on_partial` exits 2 instead, for callers that must not publish a half-measured city. A module in which *every* region failed exits 1: it has nothing to show for the run.

### Status and evidence columns

A value alone cannot say whether it may be read as an observation — a zero can be a measurement, a placeholder Merge filled in, or a building whose identifier failed to join, and all three look identical in the column. So each part of the rule carries `t3_status`, `t30_status` and `t300_status` beside its value, with a `_evidence` column giving the reason in words whenever the status is not `measured`:

| Status | Meaning |
|---|---|
| `measured` | The region finished, its output is on disk, and a value is present (or absent in a way the run licenses — a sparse `rdd` zero) |
| `unreachable` | The region finished and genuinely found no park inside a search buffer wide enough to settle the question (≥ 300 m) |
| `incomplete` | The region was never attempted, was cut short, its output has gone, or it finished but this building has no value for a reason the run does not license reading as zero |
| `failed` | The module recorded this region as failed |

Each module's status is read from its own `_manifest.json` and keyed by the geo level *that module* ran at, which can be coarser than the level Merge aggregates at. A module that ran before manifests existed records no geography, so every one of its regions reads as `incomplete` rather than having a key column guessed for it. The parquet's `verdance_rule` metadata lists the status columns under `status_cols`.

## Per-building outputs

Each building belongs to exactly one census area — the one containing its representative point — and is output only by that area's run, including buildings that straddle area boundaries. Buildings whose representative point lies outside every area are skipped. Merge's per-building table has a row for **every** building assigned to an area, whether or not any module reached it: the row set comes from the buildings/boundaries overlay and the module outputs are joined onto it, so a region a module failed on leaves nulls with a status explaining them rather than removing its buildings from the table and from the denominator of every percentage computed over it. T3's default `sql` query path returns a row for every building, with `tree_count` 0 where no tree is in the buffer; `--query_method rdd` omits those buildings instead. Merge fills an absent building with 0 **only** where the run's manifest records that it used `rdd` *and* that it finished that building's region *and* that region's output is still on disk, because that is the only case in which absence is itself the measurement. Under `sql` an absent building is an identifier mismatch, and in a region the run failed on or never attempted there is no measurement to speak of; either way the count stays null and the status reads `incomplete`. The licence is checked per region, not per run: a run that used `rdd` and failed one district still fills the districts it finished, and leaves that one null. A region whose CSV was deleted or truncated after the run is not filled either — the manifest says what the run did, the file says whether its result is still there, and without it there is nothing that measured a zero. Merge logs which buffers it refused to fill and why. Merge **stops** if a building appears twice in the joined table: the overlay holds one row per building, so a repeat comes from a joined table — a buildings file with duplicate ids, or per-region CSVs from two different `--geo_level` runs left in one directory — and those rows double-weight every area average while the per-building table collapses them, so the two outputs would describe the same run differently. The error names which table repeats ids; clear the directory and re-run the merge. T300 keeps every building: when no park entrance lies within `osm.fetch_buffer` (`route_status = no_access_in_range`), its distances are null and Merge evaluates `meets_300 = False` whenever `osm.fetch_buffer >= 300`; when a walk fails for another reason (`building_off_network`, `access_off_network`, or `no_route`), `meets_300` stays null with the cause in `t300_evidence` (see [Why a building has no walk](#why-a-building-has-no-walk)).
