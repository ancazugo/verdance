# Status

## Current state

- **0.4.0 is released and has a GitHub Release.** `v0.4.0` is tagged on `upstream` at `89c3c76`, PyPI serves `verdance 0.4.0`, and the release carries the changelog notes plus both artefacts. Every later `v*` tag is automatic.
- `master` is synced with `upstream/master` at `28e914f`, which merged plan item 6 (PR #29). PRs #19–#29 are all merged.
- `feat/plan-9-spectral` (item 9) is the working branch, off that `master`. Otherwise only `master` and `gh-pages` exist locally and on `origin`. The superseded release branch is kept as the local tag `archive/release-0.4.0-superseded` (`806ca9a`) and nowhere else — delete it once you are sure nothing on it is wanted.
- Docs are deployed; <https://sdgresearch.github.io/verdance/> serves 200.
- The worldwide 3-30-300 review plan is at [docs/superpowers/plans/2026-11-28-global-3-30-300-review.md](docs/superpowers/plans/2026-11-28-global-3-30-300-review.md). Sections 1 to 6, 8 and 9 are done; only 7 (independent field validation) is left.
- Local verification on this HPC: `pytest` 815 passed, `ruff check .` clean, `mkdocs build --strict` clean.

## What's broken / watch out for

- **Nothing exercises the Overture reader.** `_read_overture` needs live S3, so neither the suite nor CI covers the `overturemaps` 2.x path — compatibility rests on a signature check against the 2.2.0 wheel.
- **Nothing exercises the real Earth Engine Spectral path either.** The screening, compositing and counting code is tested against a numpy-backed stand-in for `ee`; `linkCollection` against the live Cloud Score+ collection, and eemont's index formulas, have never run here.
- **`merge_output_csv` consolidates per-region CSVs for regions the manifest records as failed.** A region that succeeded once and failed on a retry keeps the earlier CSV, so its stale values enter the parquet. The rule flags now null themselves on a `failed` status, but the stale `tree_count_<N>m` and `park_distance_*` are still published, and they satisfy the unit-row guard. The fix is to filter consolidation by the manifest.
- **`total_trees` undercounts a partially measured unit.** Where Tree_count ran finer than the merge and some sub-units failed, a unit whose finished sub-units had trees gets their partial sum with nothing marking it partial. The fabricated-zero case is fixed; this one needs the per-unit completeness column from plan item 1.
- **Spectral screening changes published index values**, by design: an existing Spectral output was composited from unscreened pixels, so re-running a study will move its indices (measured on a fixture, NDBI from +0.011 to −0.25 for a pixel cloudy on one of two dates) and may report units as unknown where `clear_observations` falls below `min_observations`. `spectral.cloud_mask: none` reproduces the old numbers.
- `viz/catalog.py` still sets `src.zero_fill` from CSV filenames regardless of `query_method`, so `verdance viz` zero-fills `sql` runs where Merge now leaves null — the dashboard contradicts the parquet. Its own follow-up.
- A building whose `building_id` is null survives into `t3_300` but is dropped by `compute_compliance`'s overlay join, since SQL `NULL = NULL` is false. Pre-existing, and arguably right — a building with no identifier cannot be reported. No longer silent at the input end (`normalise_building_ids` counts the ids it had to null and says they will be dropped), but still silent at the join.
- **A use filter writes a second footprint layer, and an existing output directory has none.** `database/excluded_buildings.parquet` holds the buildings the filter dropped so they can still block views; a run whose cache predates it has no such file, and Visibility warns rather than guessing. `--rebuild_cache` writes it.
- **The loader no longer requires buildings, parks, entrances or roads.** Each process asks for its own inputs instead, so a config that omits a layer now loads and fails (by name, before Spark) only for the processes that read it. A config that pointed an unused layer at a placeholder path still works; one that pointed it at an *empty string* is now refused.
- **A canopy raster's product must be declared.** `data.canopy_product` defaults to `height`, which is what every existing config meant, but a `mask` or fractional tile read as a height model reports 0 % or a thresholded nonsense.
- **A multi-layer tree file without `columns.tree_layer` is now refused** instead of falling back to its first layer, and an unreferenced tree file must declare `data.trees_crs`. Both were silent before; `data.trees_layer_required: false` restores the old layer behaviour.
- **A weights block added after the cache was built publishes nothing until `--rebuild_cache`.** Merge warns and reports buildings only. Watch `unweighted_buildings` and `verdance_weights`'s `coverage_pct`: a weight file reaching a third of the footprints still publishes a confident-looking weighted percentage over that third.
- **With OSM buildings, `osm.building_types` cannot be undone.** It decides what is fetched, so a residential-only OSM run has no warehouses to obstruct anything and its visible-tree counts are optimistic. A study that needs the obstacles must fetch `[all]` and filter with `data.building_use_col` instead.
- **T300 refuses a straight-line approach longer than `max_snap_distance` (100 m by default), which changes published distances.** It is the fix for walking into a fenced park through the fence, but it will also null genuinely remote rural buildings: raise it, or set `0`, where homes stand a long way off any mapped way.
- **A canopy figure can be published as unknown.** Where only part of a unit was observed and the bounds straddle 30 %, `meets_30` is null with `t30_status = incomplete`. Watch `unknown_meets_30`; a raster with wide nodata will move units into it.
- **Park eligibility is by type, never by quality.** The parquets declare `quality_assessed: false`, and each access point declares its tier. A city whose parks mostly fall back to `interior_point` is measuring guesses bounded by `max_snap_distance` — the run logs the per-tier counts, so check them before comparing cities.
- **A changed input at the same path stops the run.** `load_tables` compares `database/provenance.json` with what the current config would build and raises `IncompatibleCacheError`. A directory with no record is adopted with a warning. `--rebuild_cache` is the way past it.
- **Duplicate `building_id`s still abort the merge**, but they are reported when the parquet cache is built. The consolidation-time dedupe is still unwritten.
- T30's vector path excludes crowns of unknown `tree_height` (recorded in DECISIONS.md). The decision to mark the affected unit `incomplete` and record the share of heightless crowns is made but **not yet implemented**.
- `/home` is a shared 212 G volume that other users keep filling. Always `source /scratch/acz25/greenpy_env.sh`; caches and temp files belong under `/scratch/acz25`, never `/home` or the repo.
- `mkdocs` is not on the env's PATH: `uvx --with mkdocs-material --with mkdocstrings-python mkdocs build --strict`.
- Untracked local study files, keep out of commits (never `git add -A`): `chm_processing.R`, `requests_wms.py`, `examples/{bogota,cambridge_local,cambridge_local_residential,cambridge_osm,cambridge_osm_residential,kolkata}.yaml`, `scripts/prepare_{bogota_boundaries,booth_trees,kolkata_wards}.py`.

## Next steps

1. **Plan items 1 to 6, 8 and 9 are done.** Items 1–6 and 8 are merged (PRs #19–#29); item 9 is on `feat/plan-9-spectral`, awaiting a PR into `sdgresearch/verdance`.
2. Plan item 7, the last section: an independent held-out validation of all three decisions — sampling protocol, reserved cities, comparison against observed window views, interpreted imagery or lidar, and verified entrances, with false passes, false failures and uncertainty per city.
3. Implement the T30 heightless-crown decision: mark the unit `incomplete` and record the share of crowns with no recorded height. Item 4's bounds machinery is the natural vehicle — a heightless crown is canopy of unknown eligibility.
4. Give the Overture reader a test with a mocked `record_batch_reader` — nothing exercises that path today.
5. Org-repo settings on `sdgresearch/verdance` are still unset: Pages source -> `gh-pages`, Actions write access, and a social preview image. `v0.3.0` has no GitHub Release and cannot be backfilled — it predates `CITATION.cff`, so the build job's citation gate fails on the missing file.
