# Status

## Current state

- **0.4.0 is released and has a GitHub Release.** `v0.4.0` is tagged on `upstream` at `89c3c76`, PyPI serves `verdance 0.4.0`, and the release carries the changelog notes plus both artefacts. Every later `v*` tag is automatic.
- `master` is synced with `upstream/master` at `5215704`. CI is green there on all four checks (`test (py3.12)`, `test (py3.13)`, `lint (ruff)`, `docs`).
- Only `master` and `gh-pages` exist locally and on `origin`. The superseded release branch is kept as the local tag `archive/release-0.4.0-superseded` (`806ca9a`) and nowhere else — delete it once you are sure nothing on it is wanted.
- Docs are deployed; <https://sdgresearch.github.io/verdance/> serves 200.
- The worldwide 3-30-300 review plan is at [docs/superpowers/plans/2026-11-28-global-3-30-300-review.md](docs/superpowers/plans/2026-11-28-global-3-30-300-review.md). Section 1 of 9 is most of the way done; the remaining eight sections and independent field validation are pending.
- Local verification on this HPC: `pytest` 487 passed, `ruff check .` clean, `mkdocs build --strict` clean.

## What's broken / watch out for

- **Nothing exercises the Overture reader.** `_read_overture` needs live S3, so neither the suite nor CI covers the `overturemaps` 2.x path — compatibility rests on a signature check against the 2.2.0 wheel.
- **Duplicate `building_id`s are reported, not fixed.** Two runs at different `--geo_level`s leaving their per-region CSVs in the same module directory, or a buildings file with repeated ids, double-weights those buildings in every unit average. Merge now warns; the upstream fix (dedupe or reject at consolidation time) is not written.
- A building whose `building_id` is null survives into `t3_300` but is dropped by `compute_compliance`'s overlay join, since SQL `NULL = NULL` is false. Pre-existing, and arguably right — a building with no identifier cannot be reported — but it is silent.
- If a treeless study area's T3 CSVs are all header-only, `inferSchema` makes `tree_count_<N>m` a string column and the `COALESCE(..., 0)` licensed fill coerces rather than filling cleanly. Untested edge case.
- T30's vector path excludes crowns of unknown `tree_height` (recorded in DECISIONS.md). The decision to mark the affected unit `incomplete` and record the share of heightless crowns is made but **not yet implemented** — the status plumbing exists, T30 does not use it.
- `binarise_tiles` closes the source arrays in `finally` before `binary` is computed, relying on `merge_arrays` having materialised the data. No test covers it.
- `/home` is a shared 212 G volume that other users keep filling. Always `source /scratch/acz25/greenpy_env.sh`; caches and temp files belong under `/scratch/acz25`, never `/home` or the repo.
- `mkdocs` is not on the env's PATH: `uvx --with mkdocs-material --with mkdocstrings-python mkdocs build --strict`.
- Advisory only: the docs run warns that `actions/cache@v4`, `actions/checkout@v4` and `setup-uv@v5` target Node 20 and are forced onto Node 24.
- Untracked local study files, keep out of commits (never `git add -A`): `chm_processing.R`, `requests_wms.py`, `examples/{bogota,cambridge_local,cambridge_local_residential,cambridge_osm,cambridge_osm_residential,kolkata}.yaml`, `scripts/prepare_{bogota_boundaries,booth_trees,kolkata_wards}.py`.

## Next steps

1. **The join rewrite is on `feat/plan-1-join-rewrite`, reviewed once and fixed.** The review found six defects, four of them introduced by the flip: `meets_300` reading a null distance as `False` (a failed district reported 0 % compliance), `total_trees` fabricated as 0 for units nothing measured, the `rdd` zero-fill reaching never-run districts, and the lost `SELECT DISTINCT`. Two were pre-existing but broke the status feature: `compute_compliance` dropping the coarser geo levels, and `region_output_path` not normalising float codes. All six are fixed with tests; the branch wants a second review pass before merging, since this round changed the fill, the flags and the unit row set.
2. Then the rest of plan item 1: eligible/evaluated/pass/fail/unknown summary counts, denominator labelling in the exports and the map, a detectable partial-run outcome for automated callers, and the two-district acceptance fixture.
3. Implement the T30 heightless-crown decision: mark the unit `incomplete` and record the share of crowns with no recorded height.
4. Give the Overture reader a test with a mocked `record_batch_reader` — nothing exercises that path today.
5. Org-repo settings on `sdgresearch/verdance` are still unset: Pages source -> `gh-pages`, Actions write access, and a social preview image. `v0.3.0` has no GitHub Release and cannot be backfilled — it predates `CITATION.cff`, so the build job's citation gate fails on the missing file.
