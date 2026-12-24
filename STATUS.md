# Status

## Current state

- **0.5.0 is released** (2026-12-22). `master` also has the `T30_buildings` fix (PR #38), which is not in a release yet.
- The dashboard redesign and `verdance run-all` are merged (PR #39), also not in a release yet.
- **Branch `feature/viz-opacity-palettes`** (pull request to open): an opacity slider and every ColorBrewer palette in the dashboard.
- The languages are merged (PR #40), not in a release yet: the dashboard in English, Spanish, French, Italian and Portuguese, and one word per idea in all English text. Design: `docs/superpowers/specs/2026-12-24-viz-languages-design.md`; word list and how to add a language: `docs/development.md`.
- Cambridge and Bogotá have run end to end on live data (Meta CHM v2, Overture, Earth Engine), so the Overture and Earth Engine readers are no longer untested. Both now have satellite maps and H3 8 and 9 results; `run-all` itself was run in full on Cambridge (21 steps, 35 minutes), not on Bogotá.
- All nine sections of the [review plan](docs/superpowers/plans/2026-11-28-global-3-30-300-review.md) are merged. Section 7's boxes stay open: the apparatus is built, the field observations are not collected.

## What's broken / watch out for

- **The translations have not been read by native speakers.** Ask one per language before relying on them; the texts are in `src/verdance/viz/locales/`.
- **`T30_buildings` in 0.5.0 and earlier can miss part of a buffer** on reprojected rasters. Any study using canopy around buildings needs `T30_buildings` and `Merge` run again on `master`, including the runs made in October.
- **No study has been validated against field observations.** `verdance assess` without `--reference` says how far the settings move a pass rate, not whether it is right.
- **T3 and Visibility drop trees with no recorded height silently.** T30 bounds them; the "3" does not, so its counts are low wherever heights are sparse and `t3_status` reads `measured`.
- **Before Merge has run, `verdance viz` reads module CSVs directly** and still shows the earlier values of a region that has since failed.
- Merge still reads `T30_buildings` and Visibility files left from buffers no longer in use.
- With the default yearly-maximum composite, NDVI and NDWI or NDBI can all be high at one spot, each from a different date. The dashboard says so.
- With OSM buildings, `osm.building_types` (default residential tags when unset) decides what is fetched, so a residential-only run has no other buildings to block views. Fetch `[all]` and filter with `columns.building_use_col`.
- `max_snap_distance` (100 m) nulls the walk of remote rural homes; raise it or set `0` there.
- Park eligibility is by type, never by quality, and `interior_point` entrances are guesses: check the per-tier counts before comparing cities.
- `/home` is shared and fills up: `source /scratch/acz25/greenpy_env.sh` first. `mkdocs` runs through `uvx` (see `docs/development.md`).
- Untracked local study files, keep out of commits (never `git add -A`): `chm_processing.R`, `requests_wms.py`, `examples/{bogota,cambridge_local,cambridge_local_residential,cambridge_osm,cambridge_osm_residential,kolkata}.yaml`, `scripts/prepare_{bogota_boundaries,booth_trees,kolkata_wards}.py`.

## Next steps

1. Merge `feature/viz-opacity-palettes`, then release it with the languages, the redesign and the `T30_buildings` fix.
2. Run the October studies again with `verdance run-all`.
3. Bound T3 and Visibility for trees with no recorded height, as T30 now is, and collect field observations with `verdance sample`.
