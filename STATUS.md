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
- `tests/conftest.py` swallows the Sedona session failure (`except Exception: return None`) and falls back to a plain Spark session, turning a missing Ivy dir into a confusing `Cannot resolve function ST_Buffer`. Should log instead.
- `viz/store.py`'s `unit_table()` sanitises layer names with `[^a-z0-9_]` but without the collision hash `view_suffix()` got, so distinct names can still collide.
- `merge_t3_and_t300` drops the inner `JOIN buildings` when there are no extra columns, which also drops that join's row-filtering side effect.
- `t30.py` filters vector trees by `low_threshold`/`high_threshold` — results-changing, and still not recorded in DECISIONS.md.
- `binarise_tiles` closes the source arrays in `finally` before `binary` is computed, relying on `merge_arrays` having materialised the data. No test covers it.
- `/home` is a shared 212 G volume that other users keep filling. Always `source /scratch/acz25/greenpy_env.sh`; caches and temp files belong under `/scratch/acz25`, never `/home` or the repo.
- `mkdocs` is not on the env's PATH: `uvx --with mkdocs-material --with mkdocstrings-python mkdocs build --strict`.
- Advisory only: the docs run warns that `actions/cache@v4`, `actions/checkout@v4` and `setup-uv@v5` target Node 20 and are forced onto Node 24.
- Untracked local study files, keep out of commits: `chm_processing.R`, `requests_wms.py`, `tree-data-2024-11.csv`, `examples/{bogota,cambridge_local,cambridge_local_residential,cambridge_osm,cambridge_osm_residential,kolkata}.yaml`, `scripts/prepare_{bogota_boundaries,booth_trees,kolkata_wards}.py`.

## Next steps

1. Plan item 1 is **blocked on a decision**: what the output schema should carry (status/evidence columns, and how eligible denominators are reported when a regional job fails partway).
2. Small follow-up commits: the `conftest.py` Sedona fallback, `unit_table()` collisions, and a DECISIONS.md entry for the `t30.py` threshold filter.
3. `v0.4.0` has no GitHub Release yet. Once the release-step PR is merged, run **Actions -> Release -> Run workflow** against `v0.4.0` once to create it; every later tag is automatic.
4. Org-repo settings on `sdgresearch/verdance` are still unset: Pages source -> `gh-pages`, Actions write access, and a social preview image.
