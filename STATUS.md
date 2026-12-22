# Status

## Current state

- **0.5.0 is ready to release.** PR #33 (`fix/pre-0.5.0-wrong-numbers`) and PR #35 (`fix/pre-0.5.0-review`, resolving all `C1`–`C17`, `H1`–`H29`, `M1`–`M10`, and `L1`–`L7` review findings) are merged on `upstream/master` (`a4c7a03`). PR #34 (`release-0.5.0`) is rebased on `master` and ready to merge. Nothing is tagged; PyPI serves 0.4.0.
- To release once PR #34 is merged: tag the merge commit `v0.5.0` and push the tag to `upstream` (`docs/development.md`). If that is not on 2026-12-22, update the date in `CITATION.cff` and `CHANGELOG.md` first.
- All nine sections of the [review plan](docs/superpowers/plans/2026-11-28-global-3-30-300-review.md) are merged. Section 7's boxes stay open: the apparatus is built, the field observations are not collected.
- Local checks on `release-0.5.0`: `pytest` 982 passed (0 Typer deprecation warnings), `ruff` clean, `mkdocs build --strict` clean.

## What's broken / watch out for

- **No study has been validated against field observations.** `verdance assess` without `--reference` says how far the settings move a pass rate, not whether it is right.
- **T3 and Visibility still drop trees with no recorded height silently.** T30 now bounds them; the "3" does not, so its counts are low wherever heights are sparse and `t3_status` reads `measured`.
- **Never run here against the live service:** the Overture reader (`_read_overture`) and the Earth Engine Spectral path (`linkCollection` on Cloud Score+, `scaleAndOffset`/`spectralIndices`). Tests use stand-ins or nothing.
- **Before Merge has run, `verdance viz` reads module CSVs directly** and still shows the earlier values of a region that has since failed. After Merge it reads the parquets, which leave them out.
- The heightless-crown, partial-total and null-id fixes need the module (or `--rebuild_cache`) re-run; older outputs are read as they were.
- A weights block added after the cache was built now invalidates input provenance and needs `--rebuild_cache`; check `unweighted_buildings` and `coverage_pct` in `verdance_weights`.
- With OSM buildings, `osm.building_types` (default residential tags when unset) decides what is fetched, so a residential-only run has no other buildings to block views. Fetch `[all]` and filter with `columns.building_use_col`.
- `max_snap_distance` (100 m) nulls the walk of remote rural homes; raise it or set `0` there.
- Park eligibility is by type, never by quality, and `interior_point` entrances are guesses: check the per-tier counts before comparing cities.
- Duplicate `building_id`s abort the merge; they are reported when the cache is built.
- `/home` is shared and fills up: `source /scratch/acz25/greenpy_env.sh` first. `mkdocs` runs through `uvx` (see `docs/development.md`).
- Untracked local study files, keep out of commits (never `git add -A`): `chm_processing.R`, `requests_wms.py`, `examples/{bogota,cambridge_local,cambridge_local_residential,cambridge_osm,cambridge_osm_residential,kolkata}.yaml`, `scripts/prepare_{bogota_boundaries,booth_trees,kolkata_wards}.py`.

## Next steps

1. Merge PR #34 (`release-0.5.0`) into `sdgresearch/verdance:master`, then tag `v0.5.0` and push the tag to `upstream`.
2. Run Cambridge end to end on 0.5.0 with one Overture layer and a Spectral run, which exercises both untested live paths and gives the first settings span for a real city.
3. Bound T3 and Visibility for trees with no recorded height, as T30 now is, and plan item 7's field observations with `verdance sample`.
