# Satellite images without an account, and filters for which ones count

Approved 2026-12-28, with Amazon's archive as the default.

## Why

`Spectral` needs a Google account, a Cloud project and the study's boundaries uploaded as an
Earth Engine asset, and it uses up the project's monthly allowance. Its filters are split
between the config and the command line, and months cannot be chosen.

## Goals

- Satellite indices for any study with no account, key or upload.
- One `spectral:` section with every filter, and a command option for each.
- The number of matching images shown before anything is downloaded.
- The source and filters stated in the results and in the dashboard.

Not goals: comparing years side by side, sensors other than Sentinel-2 in the open archive,
and a second open archive as a fallback.

## Approaches

1. **Read the images from the open archive and build the composite here (chosen).** No account.
   Costs some download and memory. The 10 m raster comes first, and areas and grid cells are
   both measured from it.
2. Keep Earth Engine and only add filters. Smaller, but leaves the account and the allowance.
3. Copernicus Data Space processing. Free, but needs an account and has its own allowance.

## Decisions

- `source: aws` (default) or `earth_engine`. A config that names no source but asks for
  `cloud_mask: cloud_score_plus`, or a command with `--imagery_ee_path`, means Earth Engine,
  since only it has those.
- Settings left out take the source's own default. `earth_engine` keeps those of 0.6.0, so an
  earlier study can be reproduced; `aws` uses `max_cloud: 60`, `cloud_mask: scl`,
  `composite: median`. Pixels are screened one by one, so a half-cloudy image is still useful,
  and a median is not decided by one missed cloud as a maximum is.
- When: `years`, optionally with `months`; or `season_start`/`season_end` with `years`; or
  `start_date`/`end_date`, optionally with `months`. A command option replaces the config's
  choice of when.
- `composite`: `max`, `median`, `mean`, or a percentile such as `p90`.
- One image per day: neighbouring tiles of one pass are joined, so `clear_observations` counts
  days and not overlapping tiles.
- Collection 1 of the archive is used first, and the older collection for tiles and days it
  lacks (most of 2022, and 2017). The older one's metadata lists a brightness offset that its
  pixels already have, so it is not applied again.
- An image that cannot be read is left out with a warning; more than 5% unreadable is an error.
