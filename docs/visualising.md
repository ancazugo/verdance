# Visualising results

`verdance viz` opens an interactive map of whatever has been computed so far:

```bash
verdance viz -c config.yaml            # opens http://localhost:8765
```

The map opens on OpenStreetMap with one coloured layer. The **Show** switch at the top of the sidebar decides which:

| Show | What gets a colour | Where the values come from |
|---|---|---|
| **Buildings** | Every building footprint | Measured at that building |
| **Areas** | Every census area or grid cell; **Level** picks which | Measured across the area, or averaged from its buildings |
| **Satellite** | Every 10 m square of ground | The satellite composite itself, before any averaging |

Satellite is greyed out until a `Spectral` run has saved `database/spectral_raster.tif` (see [Modules](modules.md#the-10-m-raster)). The grids are listed under Level once their results exist, which `verdance run-all` takes care of.

### Language

The dashboard speaks English, Spanish (Español), French (Français), Italian (Italiano) and Portuguese (Português). It opens in the first of your browser's languages that it has, or in English. Pick another from the menu under the title; the browser remembers it.

To send someone a link in a given language, add `?lang=` and its code: `http://localhost:8765/?lang=es` (`en`, `es`, `fr`, `it` or `pt`). The link does not change the language they chose from the menu.

Numbers follow the language too (8.5% or 8,5%). Names that come from your data, such as areas and levels, stay as they are, and so do the commands, their messages, the assessment report and these pages, which are in English.

Something reads badly in your language? The texts are plain files; see [Languages](development.md#languages).

### Choosing and understanding a metric

**Colour by** lists what the layer being shown can be coloured by. Hover over a name, tap it or reach it with the keyboard to read what it is, how it was measured, which data it came from and how to read it.

For Areas, the list is split by how the number came about, because an area's canopy and the average canopy around its buildings are different things:

- **Measured across the area**: one measurement of the whole area, such as its canopy cover, number of trees or greenness. Ground far from any building counts too.
- **Average of its buildings**: measured at each building, then averaged, such as the trees within 50 m or the distance to a park.
- **Share of its buildings**: tested at each building, then counted, such as the percentage meeting 3-30-300.

For Buildings, the list follows the rule: The rule, 3 · Trees, 30 · Canopy, 300 · Parks, The building.

The counts behind a percentage (buildings that meet it, do not meet it, or have no data) and the bounds of a canopy figure are not in the list. Click an area or a building and open **More figures** to see them. Clicking the map under Satellite shows every index at that spot.

### Colours

The legend shows the classes and a histogram; drag across it to show only part of the range. Rule results are drawn as a gradient of the value they test (trees nearby, canopy, distance to a park, or how many of the three parts are met) with how many buildings meet it beside them; switch to **Yes / no** for two colours.

**Opacity**, under the legend, sets how much of the basemap shows through the coloured layer. Buildings, Areas and Satellite each keep their own.

**Colours and classes** holds the palette and the classes. Every [ColorBrewer](https://colorbrewer2.org/) palette is there, plus Viridis, Magma and Cividis, and each can be reversed:

- **Sequential**: light to dark, for low to high.
- **Diverging**: two colours that meet in the middle, for values either side of the rule's threshold.
- **Qualitative**: colours with no order, to tell classes apart. Some have eight colours at most, which then limits the number of classes.

The rule's threshold colours remember a palette of their own, separate from the other ways to split values. The classes are: quantile, equal interval, natural breaks, logarithmic, continuous by rank, or **rule threshold**, which splits the colours at 3 trees, 30% or 300 m.

### Map layers

- **Basemap** (no keys needed): OpenStreetMap, OpenFreeMap Positron or Liberty, Esri World Imagery (Esri's terms expect an ArcGIS account beyond light non-commercial use), Sentinel-2 imagery (EOX, non-commercial), or none.
- **Parks**: those counted for the 300 m are solid, the others (too small, or of a kind that does not count) dashed. Click one for its name and area.
- **Trees** from `data.trees_dir`, drawn to scale, or as dots when only points are available.
- **Boundary lines** of any number of levels at once, for example ward borders over an H3 grid.

The card in the top-right corner sums up the study area: buildings, trees, parks counted, canopy cover (total canopy ÷ total measured area), medians, and the share of buildings meeting 3, 30, 300 and all three. When Merge kept both ways of counting the 3, it shows the rule for trees nearby and for trees in view.

The browser remembers your choices for each study area. Set `columns.geo_level_labels` and `columns.geo_level_names` to show levels and areas by name.

## The map store

Merge is optional: module CSVs are read directly when its parquets are missing. The first start builds `database/viz.duckdb` (geometry reprojected and indexed, statistics precomputed), and later starts reuse it until an output changes; `--rebuild` forces a rebuild and `--no-trees` skips the tree layer. Buildings and trees appear from zoom 14 (a view about 3.5 km across), which keeps whole-city datasets responsive; zoomed further out, show areas instead.

The server listens on `127.0.0.1:8765` by default (`--host`, `--port` and `--log_level` override these). On a remote machine, forward the port (`ssh -L 8765:localhost:8765 host`) and pass `--no-browser`. DuckDB downloads its spatial extension on first use; set `VERDANCE_DUCKDB_EXTENSIONS=/some/dir` if your home directory is full or read-only.

## Output layout

```
<output.base_dir>/
├── T3/            T3_<code>_<buffer>m.csv, _manifest.json
├── T30/           T30_<code>.csv, _manifest.json
├── T30_buildings/ T30_buildings_<code>_<buffer>m.csv, _manifest.json
├── T300/          T300_<code>.csv, _manifest.json
├── Tree_count/    Tree_count_<code>.csv, _manifest.json
├── Visibility/    Visibility_<code>_<buffer>m.csv, _manifest.json (Visibility_vector/ with --vis_engine vector)
├── Spectral/      Spectral_<code>.csv, _manifest.json
├── logs/          <module>_processing.log, viz.log
│   ├── run_all.json   ← what `verdance run-all` finished, and with which settings
│   └── run_all/       ← one log per step
├── T30_h3_9/, Tree_count_h3_9/, Spectral_h3_9/   same, per grid cell (runs with --dggs h3 --dggs_resolution 9)
└── database/      parquet cache + consolidated outputs
    ├── chm_cache/                   ← download cache (unless data.chm_cache_dir or VERDANCE_CACHE_DIR is set)
    ├── meta_canopy/, gee_canopy/    ← cached binary canopy masks for Meta / Earth Engine canopy runs
    ├── building_heights_<key>.parquet ← one height per building (Heights; per-source caches in heights/)
    ├── context_buildings.parquet    ← footprints in the context_buffer ring (remote building sources)
    ├── spectral_raster.tif          ← satellite indices at 10 m (Spectral)
    ├── T3_30_300_buildings.parquet  ← per-building 3-30-300 evaluation
    ├── T3_30_300_spectral.parquet   ← final merged table
    ├── h3_boundaries_res9.parquet   ← grid cells (+ T3_30_300_*_h3_9.parquet from a grid Merge)
    └── viz.duckdb                   ← map store built by `verdance viz`
```
