# Status

## Current state

- **0.4.0 is released and has a GitHub Release.** `v0.4.0` is tagged on `upstream` at `89c3c76`, PyPI serves `verdance 0.4.0`, and the release carries the changelog notes plus both artefacts. Every later `v*` tag is automatic.
- `master` is synced with `upstream/master` at `c2bc23d`, which merged plan item 4 (PR #26). PRs #19–#26 are all merged.
- `feat/plan-5-visibility` carries all of plan item 5 and is pushed to `origin`, awaiting a PR into `sdgresearch/verdance`. Otherwise only `master` and `gh-pages` exist locally and on `origin`. The superseded release branch is kept as the local tag `archive/release-0.4.0-superseded` (`806ca9a`) and nowhere else — delete it once you are sure nothing on it is wanted.
- Docs are deployed; <https://sdgresearch.github.io/verdance/> serves 200.
- The worldwide 3-30-300 review plan is at [docs/superpowers/plans/2026-11-28-global-3-30-300-review.md](docs/superpowers/plans/2026-11-28-global-3-30-300-review.md). Sections 1 to 5 are done. The remaining four sections and independent field validation are pending.
- Local verification on this HPC: `pytest` 684 passed, `ruff check .` clean, `mkdocs build --strict` clean.

## What's broken / watch out for

- **Nothing exercises the Overture reader.** `_read_overture` needs live S3, so neither the suite nor CI covers the `overturemaps` 2.x path — compatibility rests on a signature check against the 2.2.0 wheel.
- **`merge_output_csv` consolidates per-region CSVs for regions the manifest records as failed.** A region that succeeded once and failed on a retry keeps the earlier CSV, so its stale values enter the parquet. The rule flags now null themselves on a `failed` status, but the stale `tree_count_<N>m` and `park_distance_*` are still published, and they satisfy the unit-row guard. The fix is to filter consolidation by the manifest.
- **`total_trees` undercounts a partially measured unit.** Where Tree_count ran finer than the merge and some sub-units failed, a unit whose finished sub-units had trees gets their partial sum with nothing marking it partial. The fabricated-zero case is fixed; this one needs the per-unit completeness column from plan item 1.
- `viz/catalog.py` still sets `src.zero_fill` from CSV filenames regardless of `query_method`, so `verdance viz` zero-fills `sql` runs where Merge now leaves null — the dashboard contradicts the parquet. Its own follow-up.
- A building whose `building_id` is null survives into `t3_300` but is dropped by `compute_compliance`'s overlay join, since SQL `NULL = NULL` is false. Pre-existing, and arguably right — a building with no identifier cannot be reported. No longer silent at the input end (`normalise_building_ids` counts the ids it had to null and says they will be dropped), but still silent at the join.
- **A use filter now writes a second footprint layer, and an existing output directory has none.** `database/excluded_buildings.parquet` holds the buildings the filter dropped so they can still block views; a run whose cache predates this change has no such file, and Visibility warns rather than guessing. `--rebuild_cache` writes it. The observers and the denominator are unchanged by the fix — only the sightlines are.
- **With OSM buildings, `osm.building_types` cannot be undone.** It decides what is fetched, so a residential-only OSM run has no warehouses to obstruct anything and its visible-tree counts are optimistic. The run says so; a study that needs the obstacles must fetch `[all]` and filter with `data.building_use_col` instead.
- **T300 refuses a straight-line approach longer than `max_snap_distance` (100 m by default), which changes published distances.** A building or a park entrance further than that from a mapped way is reported with a `route_status` instead of a number. It is the fix for walking into a fenced park through the fence, but it will also null genuinely remote rural buildings: raise `max_snap_distance`, or set it to `0`, where homes stand a long way off any mapped way.
- **A canopy figure can be published as unknown.** Where only part of a unit was observed and the bounds straddle 30 %, `meets_30` is null with `t30_status = incomplete`. Watch `unknown_meets_30` in the unit table; a raster with wide nodata (Meta v2 over water, a CHM with gaps) will move units into it.
- **Park eligibility is by type, never by quality.** The parquets declare `quality_assessed: false` beside the area criterion and qualifying values, and each access point declares its tier (`mapped_entrance`, `path_crossing`, `interior_point`, or `supplied`). A city whose parks mostly fall back to `interior_point` is measuring guesses bounded by `max_snap_distance` — the run logs the per-tier counts, so check them before comparing cities.
- **A changed input at the same path stops the run.** `load_tables` compares `database/provenance.json` with what the current config would build and raises `IncompatibleCacheError` when they differ. A directory with no record is adopted with a warning. `--rebuild_cache` is the way past it.
- **Duplicate `building_id`s still abort the merge**, but they are reported when the parquet cache is built, so the fault surfaces before the modules run. The consolidation-time dedupe is still unwritten.
- T30's vector path excludes crowns of unknown `tree_height` (recorded in DECISIONS.md). The decision to mark the affected unit `incomplete` and record the share of heightless crowns is made but **not yet implemented**.
- `binarise_tiles` closes the source arrays in `finally` before `binary` is computed, relying on `merge_arrays` having materialised the data. No test covers it.
- `/home` is a shared 212 G volume that other users keep filling. Always `source /scratch/acz25/greenpy_env.sh`; caches and temp files belong under `/scratch/acz25`, never `/home` or the repo.
- `mkdocs` is not on the env's PATH: `uvx --with mkdocs-material --with mkdocstrings-python mkdocs build --strict`.
- Untracked local study files, keep out of commits (never `git add -A`): `chm_processing.R`, `requests_wms.py`, `examples/{bogota,cambridge_local,cambridge_local_residential,cambridge_osm,cambridge_osm_residential,kolkata}.yaml`, `scripts/prepare_{bogota_boundaries,booth_trees,kolkata_wards}.py`.

## Next steps

1. **Plan items 1 to 5 are done.** Items 1–4 are merged (PRs #19–#26); item 5 is on `feat/plan-5-visibility`, pushed to `origin` and awaiting a PR. Open it from <https://github.com/sdgresearch/verdance/compare/master...ancazugo:verdance:feat/plan-5-visibility?expand=1>.
2. Plan item 6, local datasets and geographic edge cases: make input requirements specific to the selected process, enable an offline neighbourhood T30 from a boundary and a canopy raster (declared binary mask or fractional cover, units and nodata validated, no buildings/roads/parks/credentials), honour the configured tree layer in multilayer files, and handle unit conversions and the antimeridian.
3. Implement the T30 heightless-crown decision: mark the unit `incomplete` and record the share of crowns with no recorded height. Item 4's bounds machinery is the natural vehicle — a heightless crown is canopy of unknown eligibility.
4. Give the Overture reader a test with a mocked `record_batch_reader` — nothing exercises that path today.
5. Org-repo settings on `sdgresearch/verdance` are still unset: Pages source -> `gh-pages`, Actions write access, and a social preview image. `v0.3.0` has no GitHub Release and cannot be backfilled — it predates `CITATION.cff`, so the build job's citation gate fails on the missing file.
