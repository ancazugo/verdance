# Design: a simpler dashboard, satellite maps and a full-run command

**Date:** 2026-12-22
**Status:** approach and design approved in conversation; this is the write-up

## Intent and why

`verdance viz` shows everything a run produced, and that is now too much: an LSOA
offers 61 metrics, 35 of them bookkeeping counts, with buildings and areas coloured at
the same time by two sets of controls. Nothing says what a number is, and "Trees within
50 m" of an LSOA reads as something measured there when it is the average of its
buildings. The satellite indices exist only as area averages. A complete run takes about
a dozen commands, and the grid results take three more for each grid.

## Goals

1. One layer is coloured at a time: **Buildings**, **Areas** or **Satellite**.
2. Every metric name explains itself on hover, keyboard focus or tap: what it is, how it
   was measured, its source, and how to read it. This holds in the metric list, the
   legend, the summary card and the pop-ups.
3. Area metrics sit in three labelled groups: *Measured across the area*, *Average of
   its buildings*, *Share of its buildings*.
4. NDVI, NDWI, NDBI and the number of clear views can be shown as 10 m pixels.
5. OpenStreetMap is the default basemap.
6. One command runs every step a config supports, then repeats the area results on H3
   resolutions 8 and 9, or on the grids the config lists.

## Non-goals

- No change to how any published number is measured. In particular, census averages of
  the satellite indices still come from Earth Engine, so existing results do not move.
- No true-colour satellite scenes, and no maps of single dates.
- No parallel steps inside the full run.
- No front-end framework or build step: plain JavaScript and MapLibre, as now.

## What the user sees

```
Show    [ Buildings | Areas | Satellite ]
Level   LSOA ▾                 (Areas only)
Colour  Canopy cover (%) ▾  ⓘ
        ▦ Measured across the area
[legend]
▸ Colours and classes          (closed)
▸ Map layers: basemap, parks, trees, boundaries
```

- The map opens on Areas, at the finest census level, because buildings are not drawn
  below zoom 14 and a city opens further out than that. Without area results it opens
  on Buildings.
- The metric list is a custom control, because browsers do not show help on the options
  of a native `<select>`. It works by mouse, keyboard and touch.
- Bookkeeping columns (`evaluated_*`, `pass_*`, `fail_*`, `unknown_*`,
  `eligible_buildings`, `canopy_cover_min/max`, `heightless_crown_pct`) leave the list.
  So do the per-metric rule flags that repeat the run's own "3". Pop-ups keep them under
  a closed "More figures".
- On Satellite, clicking a pixel shows its values. Ground never seen clear is left
  transparent, not drawn as low.
- Browsers that remember the old view start afresh, so OpenStreetMap shows for everyone.

## How it is built

- **Explanations** live in one Python module and travel with the catalog, so the page
  holds no text about metrics. Satellite ones name the run's own dates and compositing.
- **Satellite raster.** Spectral also downloads the composite it already averages as one
  GeoTIFF, `database/spectral_raster.tif`: 10 m, the study area's UTM zone (Sentinel-2's
  own grid), one band per index plus `clear_observations`, covering the study area and
  1 km around it so that grid cells on the edge are whole. Its settings are stored in the
  file. A probe on 2026-12-22 fetched 512-pixel tiles in 16-27 s for both cities:
  Cambridge needs 4, Bogotá at most 45.
- **Map tiles** are drawn from that file by the local server. The page sends the colours
  and class breaks it computed, so palettes and classes work as for any other layer.
- **Grid cells** get the median of the raster's pixels, the reduction Earth Engine
  applies to census units. This needs no Earth Engine call.
- **Full run:** `verdance run-all -c config.yaml`. Each step is a separate `verdance run`
  process, so one failure cannot take down the rest and each keeps its own log. Steps the
  config cannot support are skipped with the reason. Finished steps are recorded and
  skipped next time unless the config, options or verdance version changed.

## Rules that matter

- A full run never segments trees into a `trees_dir` that already holds tree files it did
  not make.
- A step that fails, or that fails on every region, is reported as failed and the command
  exits non-zero. Merge still runs on what succeeded, as it does today.
- A district too large for one Earth Engine request is measured in smaller groups of units.
  Cambridge fails today for this reason, so a full run would too. The numbers are the same.
- `verdance run` exits 1 when every region failed. Today it exits 0.
- A failed raster download never leaves a raster from different settings in place, and
  does not discard the census averages already measured.

## Approaches

| | What | Trade-off |
|---|---|---|
| **A. One coloured layer, custom metric list (chosen)** | As above | Loses colouring buildings and areas together; boundary lines still overlay either |
| B. Keep both layers, add tooltips | Smallest change | Does not simplify, which was the request |
| C. Separate pages for each layer | Simplest pages | Loses the map position when switching |

For satellite pixels, live Earth Engine tiles were considered instead of a download. They
need a signed-in session whenever the map is open, and cannot feed the grid cells.

## Left to the builder

Wording of individual explanations, spacing and exact styling, within the existing paper
and ink look.
