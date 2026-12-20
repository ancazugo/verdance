# Status

## Current state

- **0.4.0 is released.** `v0.4.0` is tagged on `upstream` at `89c3c76` and PyPI serves `verdance 0.4.0`; the published wheel was checked for `__version__ = "0.4.0"`, `Requires-Python <3.14,>=3.12` and the `verdance` console script. The release workflow's build and publish jobs both succeeded.
- `master` is synced with `upstream/master` at `89c3c76`. CI is green there on all four checks (`test (py3.12)`, `test (py3.13)`, `lint (ruff)`, `docs`), so the test suite now genuinely runs on GitHub, 3.13 leg included.
- Local verification on this HPC: `pytest` 404 passed, `ruff check .` clean, `uv build` clean, `twine check --strict` passed on both artefacts.
- Fork branches are cleaned up: only `master` remains locally and on `origin` (plus `gh-pages`). The superseded release branch is kept locally as the tag `archive/release-0.4.0-superseded` (`806ca9a`) and exists nowhere else — delete it once you are sure nothing on it is wanted.
- Docs are deployed; <https://sdgresearch.github.io/verdance/> serves 200.
- The worldwide 3-30-300 review plan is at [docs/superpowers/plans/2026-11-28-global-3-30-300-review.md](docs/superpowers/plans/2026-11-28-global-3-30-300-review.md). Section 1 of 9 is started; implementation and independent field validation are pending.

## What's broken / watch out for

- **Nothing exercises the Overture reader.** `_read_overture` needs live S3, so neither the suite nor CI covers the `overturemaps` 2.x path — compatibility rests on a signature check against the 2.2.0 wheel.
- `merge_t3_and_t300` drops the inner `JOIN buildings` when there are no extra columns, which also drops that join's row-filtering side effect.
- **Open question** in `t30.py`'s vector tree-height filter (now recorded in DECISIONS.md): a missing or non-numeric `tree_height` coerces to `NaN`, and `NaN >= 3` is `False`, so crowns of *unknown* height are dropped. That understates canopy where `tree_height` is sparse, and is asymmetric with the raster paths, which drop nodata from the denominator too. Needs a call on whether unknown-height crowns should count.
- `binarise_tiles` closes the source arrays in `finally` before `binary` is computed, relying on `merge_arrays` having materialised the data. No test covers it.
- `/home` is a shared 212 G volume that other users keep filling. Always `source /scratch/acz25/greenpy_env.sh`; caches and temp files belong under `/scratch/acz25`, never `/home` or the repo.
- `mkdocs` is not on the env's PATH: `uvx --with mkdocs-material --with mkdocstrings-python mkdocs build --strict`.
- Advisory only: the docs run warns that `actions/cache@v4`, `actions/checkout@v4` and `setup-uv@v5` target Node 20 and are forced onto Node 24.
- Untracked local study files, keep out of commits: `chm_processing.R`, `requests_wms.py`, `tree-data-2024-11.csv`, `examples/{bogota,cambridge_local,cambridge_local_residential,cambridge_osm,cambridge_osm_residential,kolkata}.yaml`, `scripts/prepare_{bogota_boundaries,booth_trees,kolkata_wards}.py`.

## Next steps

1. Plan item 1 is **unblocked and started**. Both schema decisions are recorded (2026-12-20 in DECISIONS.md): per-criterion `value`/`status`/`evidence` columns, one row per building; unknown-height crowns excluded but their unit marked `incomplete`. The status foundation is in `utils/manifest.py` and tested. A second-opinion review of it found a fail-open bug (an unparseable `failed` field promoted a failed region to `measured`) plus the multi-buffer manifest clobber, a `merge_existing` geo-level mix, a concurrent lost-update, and float geo-code drift — all five are fixed. A follow-up review then caught a regression that fix introduced (variant keying keyed off the buffer, which the CLI passes for every process, so T30/T300/Tree_count read back as unrecorded) plus six residual defects; all are fixed, and `ModuleStatus` now carries `geo_level`, `query_method` and `config_hash`. Corroboration against outputs and the zero-fill licence now live in `utils/run_status.py` (`region_evidence`), and `merge.warn_on_unlicensed_zero_fill` reports every T3 buffer whose fill is unvouched — the fill stays unconditional until the status columns can explain a null. **The rewrite is now unblocked.** **Next chunk is the join rewrite**: `merge_t3_and_t300` starts `FROM t300`, so a failed T300 region drops out of the denominator, and `fillna(tree_count=0)` makes a failed T3 region look treeless. It must start from `boundaries_buildings_overlay` instead, with status columns attached from `ModuleStatus`. Blast radius: the viz catalog/store fixtures assume the current row set, and `aggregate_t3_300_by_boundaries` branches on whether `geo_level` is already attached, which the rewrite changes. After that: the eligible/evaluated/pass/fail/unknown summary counts, denominator labelling, a detectable partial-run outcome, and the two-district acceptance fixture.
2. Give the Overture reader a test with a mocked `record_batch_reader` — nothing exercises that path today, so the `overturemaps` 2.x bump rests on a signature check alone.
3. `v0.4.0` has no GitHub Release yet. The automation is merged, so one manual run of **Actions -> Release -> Run workflow** against `v0.4.0` creates it (the PyPI job is skipped on a manual run); every later tag is automatic. `v0.3.0` cannot be backfilled this way — it predates `CITATION.cff`, so the build job's citation gate fails on the missing file.
4. Org-repo settings on `sdgresearch/verdance` are still unset: Pages source -> `gh-pages`, Actions write access, and a social preview image.
