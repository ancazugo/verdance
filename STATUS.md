# Status

## Current state

- **0.4.0 is released and has a GitHub Release.** `v0.4.0` is tagged on `upstream` at `89c3c76`, PyPI serves `verdance 0.4.0`, and the release carries the changelog notes plus both artefacts. Every later `v*` tag is automatic.
- `master` is synced with `upstream/master` at `a4e7df0`, which merged the join rewrite (PR #19). CI is green there on all four checks (`test (py3.12)`, `test (py3.13)`, `lint (ruff)`, `docs`).
- Only `master` and `gh-pages` exist locally and on `origin`. The superseded release branch is kept as the local tag `archive/release-0.4.0-superseded` (`806ca9a`) and nowhere else — delete it once you are sure nothing on it is wanted.
- Docs are deployed; <https://sdgresearch.github.io/verdance/> serves 200.
- The worldwide 3-30-300 review plan is at [docs/superpowers/plans/2026-11-28-global-3-30-300-review.md](docs/superpowers/plans/2026-11-28-global-3-30-300-review.md). Section 1 of 9 is most of the way done; the remaining eight sections and independent field validation are pending.
- Local verification on this HPC: `pytest` 513 passed, `ruff check .` clean, `mkdocs build --strict` clean.

## What's broken / watch out for

- **Nothing exercises the Overture reader.** `_read_overture` needs live S3, so neither the suite nor CI covers the `overturemaps` 2.x path — compatibility rests on a signature check against the 2.2.0 wheel.
- **Duplicate `building_id`s now abort the merge.** Two runs at different `--geo_level`s leaving their per-region CSVs in the same module directory, or a buildings file with repeated ids, raises a `ValueError` naming the table. The upstream fix (dedupe or reject at consolidation time) is still not written, so the user has to clear the directory and re-run merge.
- **`merge_output_csv` consolidates per-region CSVs for regions the manifest records as failed.** A region that succeeded once and failed on a retry keeps the earlier CSV, so its stale values enter the parquet. The rule flags now null themselves on a `failed` status, but the stale `tree_count_<N>m` and `park_distance_*` are still published, and they satisfy the unit-row guard. The fix is to filter consolidation by the manifest.
- **`total_trees` undercounts a partially measured unit.** Where Tree_count ran finer than the merge and some sub-units failed, a unit whose finished sub-units had trees gets their partial sum with nothing marking it partial. The fabricated-zero case is fixed; this one needs the per-unit completeness column from plan item 1.
- `viz/catalog.py` still sets `src.zero_fill` from CSV filenames regardless of `query_method`, so `verdance viz` zero-fills `sql` runs where Merge now leaves null — the dashboard contradicts the parquet. Its own follow-up.
- A building whose `building_id` is null survives into `t3_300` but is dropped by `compute_compliance`'s overlay join, since SQL `NULL = NULL` is false. Pre-existing, and arguably right — a building with no identifier cannot be reported — but it is silent.
- **`building_id` is not normalised, and Spark's implicit join coercion is wrong in two measured cases.** It casts the string side to the numeric type, which is exact for a long and fixes the common float overlay — but `DoubleType = StringType` does collide past 2^53, and under `spark.sql.ansi.enabled=true` (optional in Spark 3.5, the **default in Spark 4.0**) a non-integer string id aborts the job with `CAST_INVALID_INPUT`. It also makes `1` match `'1'`, `'01'` and `' 1 '` alike, which matters for Colombian DANE/IGAC codes. The fix is one normalisation at cache-build time, applied before any module reads `buildings.parquet` — T3 and T300 stringify with `.astype(str)`, so normalising only the overlay would break the join. Needs a cache-version bump; see DECISIONS.md.
- T30's vector path excludes crowns of unknown `tree_height` (recorded in DECISIONS.md). The decision to mark the affected unit `incomplete` and record the share of heightless crowns is made but **not yet implemented** — the status plumbing exists, T30 does not use it.
- `binarise_tiles` closes the source arrays in `finally` before `binary` is computed, relying on `merge_arrays` having materialised the data. No test covers it.
- `/home` is a shared 212 G volume that other users keep filling. Always `source /scratch/acz25/greenpy_env.sh`; caches and temp files belong under `/scratch/acz25`, never `/home` or the repo.
- `mkdocs` is not on the env's PATH: `uvx --with mkdocs-material --with mkdocstrings-python mkdocs build --strict`.
- Advisory only: the docs run warns that `actions/cache@v4`, `actions/checkout@v4` and `setup-uv@v5` target Node 20 and are forced onto Node 24.
- Untracked local study files, keep out of commits (never `git add -A`): `chm_processing.R`, `requests_wms.py`, `examples/{bogota,cambridge_local,cambridge_local_residential,cambridge_osm,cambridge_osm_residential,kolkata}.yaml`, `scripts/prepare_{bogota_boundaries,booth_trees,kolkata_wards}.py`.

## Next steps

1. **The join rewrite is merged** — PR #19, `a4e7df0`, reviewed four times. Round one found six defects, round two seven, round three seven more — four of those in round two's own fixes, including a per-metric flag mask that wiped Visibility's flag when T3 failed, and a `MAX` that should have been `MIN`. Round four found no regressions and no merge blockers. The round-two revert was the important one: the `CAST(... AS STRING)` join keys were written against a 2^53 collision Spark does not produce, and broke the join outright for a DoubleType `building_id`. The reviewer confirmed both points by probe and conceded its original claim. The PR merged at `e8ef66b`, one commit short, so the fourth pass's two leftovers (the `_code_match_sql` comment and the mirror of the per-metric mask test) are on `fix/fourth-pass-leftovers` and still need a PR. What else is left is recorded above as known-unfixed, not pending.
2. Then the rest of plan item 1: eligible/evaluated/pass/fail/unknown summary counts, denominator labelling in the exports and the map, a detectable partial-run outcome for automated callers, and the two-district acceptance fixture.
3. Implement the T30 heightless-crown decision: mark the unit `incomplete` and record the share of crowns with no recorded height.
4. Give the Overture reader a test with a mocked `record_batch_reader` — nothing exercises that path today.
5. Org-repo settings on `sdgresearch/verdance` are still unset: Pages source -> `gh-pages`, Actions write access, and a social preview image. `v0.3.0` has no GitHub Release and cannot be backfilled — it predates `CITATION.cff`, so the build job's citation gate fails on the missing file.
