# Status

## Current state

- The worldwide 3-30-300 review is saved as a [prioritized implementation plan](docs/superpowers/plans/2026-11-28-global-3-30-300-review.md) on `plan/global-scientific-review`, based on `upstream/master` at `e598f98`.
- The plan records the review of `806ca9a`, its three synthetic regression cases, and acceptance criteria. All implementation and independent field validation are pending.
- PR #8 merged the package audit into master. The CI startup fix and the 0.4.0 release work are on `ci-runner-temp-fix` and `release-0.4.0`. The last local full-suite result recorded for the audit was 396 passing tests. The scientific review ran 20 targeted tests.
- The modified Booth example and untracked local study files belong to ongoing city studies. Keep them out of planning and release commits.

## Open issues

- Master’s CI workflow uses the runner context in job-level environment settings. The fix moves these settings to a workflow step. Check the Python 3.12 and 3.13 jobs before tagging.
- Earlier engineering follow-ups include the silent Sedona fallback in the test fixture, visualization table-name collisions, the conditional building join in Merge, the vector T30 threshold decision record, a raster-mosaic lifetime test, and the GDAL development pin.
- On the HPC, source `/scratch/acz25/greenpy_env.sh` and use scratch for the Ivy and Ruff caches. A full home volume can prevent Sedona from loading its SQL functions.

## Next steps

1. For the scientific work, start with plan item 1 and verify that a failed regional job preserves the eligible-building denominator.
2. For the release, verify the CI fix on master, then reconcile the 0.4.0 release branch and confirm PyPI Trusted Publisher configuration before tagging.
- `master` is synced with `upstream/master` at `e598f98` — PR #8 merged the three audit commits cleanly (merge tree identical to the branch tip, nothing dropped). Docs are deployed and <https://sdgresearch.github.io/verdance/> serves 200.
- Branch: `ci-runner-temp-fix`, off `master`, one commit: `ci.yml` had been an **invalid workflow file** since `159b1a4` (`${{ runner.temp }}` in the job-level `env:` block — the `runner` context is not available there), so every CI run failed at startup with zero jobs and **the test suite has never run on GitHub**. A startup failure produces no check run, which is why PRs looked green with only the `docs` check.
- `v0.4.0` is not tagged; PyPI still has only `0.3.0`. `CITATION.cff` is correct (`0.4.0`, `2026-11-26`).
- `examples/booth_london.yaml` is deliberately left uncommitted (local Booth study edits), as are the untracked local study files listed below.
- Local verification (this HPC only): `pytest` 396 passed, `ruff check .` clean, `mkdocs build --strict` clean, `uv build --sdist` clean.

## What's broken / watch out for
- The first green CI run has not happened yet. The 3.13 leg of the matrix has never executed anywhere, and the runner has to download the Sedona jars itself, so expect the first run on the PR to surface genuine failures rather than none.
- `mkdocs` is not on the env's PATH; build the site with `uvx --with mkdocs-material --with mkdocstrings-python mkdocs build --strict`.
- `/home` is a shared 212 G volume that other users keep filling (it hit 0 bytes free on 2026-11-25). Always `source /scratch/acz25/greenpy_env.sh`, and set `VERDANCE_IVY_DIR=/scratch/acz25/ivy` and `RUFF_CACHE_DIR=/scratch/acz25/tmp/ruff-cache`. Without the Ivy dir, `tests/test_t3_join.py` fails with `Cannot resolve function ST_Buffer` — that is the disk, not the code.
- `tests/conftest.py` swallows the Sedona session failure (`except Exception: return None`) and falls back to a plain Spark session, which is what turns the above into a confusing unresolved-function error. Should log instead.
- `viz/store.py`'s `unit_table()` sanitises layer names with `[^a-z0-9_]` but without the collision hash that `view_suffix()` got, so distinct names can still collide.
- `merge_t3_and_t300` drops the inner `JOIN buildings` when there are no extra columns, which also drops that join's row-filtering side effect.
- `t30.py` now filters vector trees by `low_threshold`/`high_threshold` — results-changing, and not recorded in DECISIONS.md.
- `binarise_tiles` closes the source arrays in `finally` before `binary` is computed, relying on `merge_arrays` having materialised the data. No test covers it.
- `pyproject.toml` still pins `gdal==3.10.0` in `[dependency-groups] dev`; removing it needs a `uv lock` refresh in its own commit.
- Advisory only: the docs run warns that `actions/cache@v4`, `actions/checkout@v4` and `setup-uv@v5` target Node 20 and are forced onto Node 24.
- Untracked local study files, keep out of commits: `chm_processing.R`, `requests_wms.py`, `tree-data-2024-11.csv`, `examples/{bogota,cambridge_local,cambridge_local_residential,cambridge_osm,cambridge_osm_residential,kolkata}.yaml`, `scripts/prepare_{bogota_boundaries,booth_trees,kolkata_wards}.py`.

## Next steps
1. Merge the `ci-runner-temp-fix` PR and get CI green on `master` — including the 3.13 leg — before tagging anything.
2. Then release 0.4.0 from `sdgresearch/verdance`: decide how the `[Unreleased]` CHANGELOG entries fold under `## [0.4.0]` (its heading still says `2026-11-16` while `CITATION.cff` says `2026-11-26`), confirm the PyPI Trusted Publisher exists (project `verdance`, owner `sdgresearch`, workflow `release.yml`, environment `pypi`) or the publish job fails after a successful build, then `git tag -a v0.4.0 -m "verdance 0.4.0" && git push upstream v0.4.0`.
3. Follow-up commits for the small items above: the `conftest.py` fallback, `unit_table()` collisions, the `t30.py` threshold decision entry, and the `gdal` dev pin with a refreshed `uv.lock`.
