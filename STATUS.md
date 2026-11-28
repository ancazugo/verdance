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
