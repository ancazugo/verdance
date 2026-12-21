# Status

## Current state

- **0.4.0 is released and has a GitHub Release.** `v0.4.0` is tagged on `upstream` at `89c3c76`, PyPI serves `verdance 0.4.0`, and the release carries the changelog notes plus both artefacts. Every later `v*` tag is automatic.
- `master` is synced with `upstream/master` at `fe21a96`, which merged the provenance work (PR #24). PRs #19–#24 are all merged.
- `feat/plan-3-routing` carries all of plan item 3 and is pushed to `origin`, awaiting a PR into `sdgresearch/verdance`. Otherwise only `master` and `gh-pages` exist locally and on `origin`. The superseded release branch is kept as the local tag `archive/release-0.4.0-superseded` (`806ca9a`) and nowhere else — delete it once you are sure nothing on it is wanted.
- Docs are deployed; <https://sdgresearch.github.io/verdance/> serves 200.
- The worldwide 3-30-300 review plan is at [docs/superpowers/plans/2026-11-28-global-3-30-300-review.md](docs/superpowers/plans/2026-11-28-global-3-30-300-review.md). Sections 1, 2 and 3 are done. The remaining six sections and independent field validation are pending.
- Local verification on this HPC: `pytest` 623 passed, `ruff check .` clean, `mkdocs build --strict` clean.

## What's broken / watch out for

- **Nothing exercises the Overture reader.** `_read_overture` needs live S3, so neither the suite nor CI covers the `overturemaps` 2.x path — compatibility rests on a signature check against the 2.2.0 wheel.
- **`merge_output_csv` consolidates per-region CSVs for regions the manifest records as failed.** A region that succeeded once and failed on a retry keeps the earlier CSV, so its stale values enter the parquet. The rule flags now null themselves on a `failed` status, but the stale `tree_count_<N>m` and `park_distance_*` are still published, and they satisfy the unit-row guard. The fix is to filter consolidation by the manifest.
- **`total_trees` undercounts a partially measured unit.** Where Tree_count ran finer than the merge and some sub-units failed, a unit whose finished sub-units had trees gets their partial sum with nothing marking it partial. The fabricated-zero case is fixed; this one needs the per-unit completeness column from plan item 1.
- `viz/catalog.py` still sets `src.zero_fill` from CSV filenames regardless of `query_method`, so `verdance viz` zero-fills `sql` runs where Merge now leaves null — the dashboard contradicts the parquet. Its own follow-up.
- A building whose `building_id` is null survives into `t3_300` but is dropped by `compute_compliance`'s overlay join, since SQL `NULL = NULL` is false. Pre-existing, and arguably right — a building with no identifier cannot be reported. No longer silent at the input end (`normalise_building_ids` counts the ids it had to null and says they will be dropped), but still silent at the join.
- **T300 now refuses a straight-line approach longer than `max_snap_distance` (100 m by default), which changes published distances.** A building or a park entrance further than that from a mapped way is reported with a `route_status` instead of a number. It is the fix for walking into a fenced park through the fence, but it will also null genuinely remote rural buildings: raise `max_snap_distance`, or set it to `0`, where homes stand a long way off any mapped way.
- **Park eligibility is by type, never by quality.** The parquets now declare `quality_assessed: false` beside the area criterion and qualifying values, and each access point declares its tier (`mapped_entrance`, `path_crossing`, `interior_point`, or `supplied` for a study's own file). A city whose parks mostly fall back to `interior_point` is measuring guesses bounded by `max_snap_distance`, not surveyed entrances — the run logs the per-tier counts, so check them before comparing cities.
- **A changed input at the same path now stops the run, which is new behaviour.** `load_tables` compares `database/provenance.json` with what the current config would build and raises `IncompatibleCacheError` when they differ. It can only fire on a cache stamped by this change or later; a directory with no record is adopted with a warning and its `cache_version` left unset. `--rebuild_cache` is the way past it. If a touched mtime ever causes a false positive, the message names the field and offers three ways forward.
- **Duplicate `building_id`s still abort the merge**, but they are now reported when the parquet cache is built, so the fault surfaces before the modules run instead of after. The consolidation-time dedupe is still unwritten.
- T30's vector path excludes crowns of unknown `tree_height` (recorded in DECISIONS.md). The decision to mark the affected unit `incomplete` and record the share of heightless crowns is made but **not yet implemented** — the status plumbing exists, T30 does not use it.
- `binarise_tiles` closes the source arrays in `finally` before `binary` is computed, relying on `merge_arrays` having materialised the data. No test covers it.
- `/home` is a shared 212 G volume that other users keep filling. Always `source /scratch/acz25/greenpy_env.sh`; caches and temp files belong under `/scratch/acz25`, never `/home` or the repo.
- `mkdocs` is not on the env's PATH: `uvx --with mkdocs-material --with mkdocstrings-python mkdocs build --strict`.
- Advisory only: the docs run warns that `actions/cache@v4`, `actions/checkout@v4` and `setup-uv@v5` target Node 20 and are forced onto Node 24.
- Untracked local study files, keep out of commits (never `git add -A`): `chm_processing.R`, `requests_wms.py`, `examples/{bogota,cambridge_local,cambridge_local_residential,cambridge_osm,cambridge_osm_residential,kolkata}.yaml`, `scripts/prepare_{bogota_boundaries,booth_trees,kolkata_wards}.py`.

## Next steps

1. **Plan items 1, 2 and 3 are done.** Items 1 and 2 are merged (PRs #19–#24); item 3 is on `feat/plan-3-routing`, pushed to `origin` and awaiting a PR. Open it from <https://github.com/sdgresearch/verdance/compare/master...ancazugo:verdance:feat/plan-3-routing?expand=1>.
2. Plan item 4, canopy cover that is physically meaningful: clip and union polygon crowns so two 60 m² crowns in a 100 m² unit cannot report 120 % cover; handle mixed point/polygon inventories; export observed canopy area, valid mapped area and total eligible area in m²; bound the whole-unit share from the uncovered area and mark the decision unknown where the bounds straddle 30 %.
3. Implement the T30 heightless-crown decision: mark the unit `incomplete` and record the share of crowns with no recorded height. Plan item 4 touches the same code, so do it there.
4. Give the Overture reader a test with a mocked `record_batch_reader` — nothing exercises that path today.
5. Org-repo settings on `sdgresearch/verdance` are still unset: Pages source -> `gh-pages`, Actions write access, and a social preview image. `v0.3.0` has no GitHub Release and cannot be backfilled — it predates `CITATION.cff`, so the build job's citation gate fails on the missing file.
