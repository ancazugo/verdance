# Status

## Current state

- **0.6.0 is the current release** (2026-12-24): the dashboard redesign with explanations, opacity and all ColorBrewer palettes; five languages; `verdance run-all`; satellite maps at 10 m; the `T30_buildings` fix. Everything on `master` is in it.
- **On branch `feature/spectral-sources`, not released:** `Spectral` reads Sentinel-2 images from the open archive on Amazon by default, with no account, and years, months, cloud cover and compositing can be chosen in the config or on the command. Checked live on Cambridge (62 s) and Bogotá (74 s).
- The full test suite also passes on the newest library versions (DuckDB 2.0, pandas 3.1, NumPy 2.5); live downloads with those versions were not tried.
- Word list and how to add a language: `docs/development.md`.
- Cambridge and Bogotá have run end to end on live data (Meta CHM v2, Overture, Earth Engine), so the Overture and Earth Engine readers are no longer untested. Both now have satellite maps and H3 8 and 9 results; both were run in full with `run-all` from 0.6.0 (21 steps each).
- All nine sections of the [review plan](docs/superpowers/plans/2026-11-28-global-3-30-300-review.md) are merged. Section 7's boxes stay open: the apparatus is built, the field observations are not collected.

## What's broken / watch out for

- **The translations have not been read by native speakers.** Ask one per language before relying on them; the texts are in `src/verdance/viz/locales/`.
- **`T30_buildings` in 0.5.0 and earlier can miss part of a buffer** on reprojected rasters. Any study using canopy around buildings needs `T30_buildings` and `Merge` run again with 0.6.0; Cambridge and Bogotá have been.
- **No study has been validated against field observations.** `verdance assess` without `--reference` says how far the settings move a pass rate, not whether it is right.
- **T3 and Visibility drop trees with no recorded height silently.** T30 bounds them; the "3" does not, so its counts are low wherever heights are sparse and `t3_status` reads `measured`.
- **Before Merge has run, `verdance viz` reads module CSVs directly** and still shows the earlier values of a region that has since failed.
- Merge still reads `T30_buildings` and Visibility files left from buffers no longer in use.
- Satellite indices from Amazon and from Earth Engine are not comparable with each other; use one source for all areas and years compared.
- With a yearly-maximum composite (Earth Engine's default), NDVI and NDWI or NDBI can all be high at one spot, each from a different date. The dashboard says so.
- With OSM buildings, `osm.building_types` (default residential tags when unset) decides what is fetched, so a residential-only run has no other buildings to block views. Fetch `[all]` and filter with `columns.building_use_col`.
- `max_snap_distance` (100 m) nulls the walk of remote rural homes; raise it or set `0` there.
- Park eligibility is by type, never by quality, and `interior_point` entrances are guesses: check the per-tier counts before comparing cities.
- `/home` is shared and fills up: `source /scratch/acz25/greenpy_env.sh` first. `mkdocs` runs through `uvx` (see `docs/development.md`).
- Untracked local study files, keep out of commits (never `git add -A`): `chm_processing.R`, `requests_wms.py`, `examples/{bogota,cambridge_local,cambridge_local_residential,cambridge_osm,cambridge_osm_residential,kolkata}.yaml`, `scripts/prepare_{bogota_boundaries,booth_trees,kolkata_wards}.py`.

## Next steps

1. Merge `feature/spectral-sources` and release it; the changed default for `Spectral` needs saying in the release notes.
2. Have a native speaker read each translation; corrections can go in a patch release.
3. Bound T3 and Visibility for trees with no recorded height, as T30 now is, and collect field observations with `verdance sample`.
