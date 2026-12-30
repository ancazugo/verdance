<!-- GitHub honours <picture> and swaps the logo with the colour scheme. PyPI's
     sanitiser drops the <source> but keeps the <img>, so the light logo shows
     there. Both need absolute URLs: relative paths break on PyPI. -->
<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/sdgresearch/verdance/master/assets/logo/verdance-logo-dark.png">
    <img src="https://raw.githubusercontent.com/sdgresearch/verdance/master/assets/logo/verdance-logo-light.png" alt="verdance" width="320">
  </picture>
</p>

<p align="center">
  <a href="https://pypi.org/project/verdance/"><img src="https://img.shields.io/pypi/v/verdance.svg" alt="PyPI"></a>
  <a href="https://pypi.org/project/verdance/"><img src="https://img.shields.io/pypi/pyversions/verdance.svg" alt="Python versions"></a>
  <a href="https://github.com/sdgresearch/verdance/actions/workflows/ci.yml"><img src="https://github.com/sdgresearch/verdance/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://sdgresearch.github.io/verdance/"><img src="https://img.shields.io/badge/docs-sdgresearch.github.io-2b8f4a" alt="Documentation"></a>
  <a href="https://github.com/sdgresearch/verdance/blob/master/LICENSE"><img src="https://img.shields.io/pypi/l/verdance.svg" alt="MIT licence"></a>
</p>

# verdance

Measure the **3-30-300 rule** of urban greening for any city, powered by [Apache Sedona](https://sedona.apache.org/).

The 3-30-300 rule ([Konijnendijk, 2023](https://doi.org/10.1007/s11676-022-01523-z)) states that every home should:

1. **See at least 3 trees** — measured here as the number of trees within a buffer of each building (**T3**), or the number visible from its windows (**Visibility**),
2. **Sit in a neighbourhood with at least 30% canopy cover** (**T30**),
3. **Be within 300 m of a public green space** (**T300**).

verdance computes each metric per building and per census area from standard geospatial inputs — or from global open data (Overture Maps, OpenStreetMap, the Meta/WRI canopy height model) where local data is missing — evaluates the rule for every building, merges everything into one analysis-ready table, and serves an interactive map of the results, in English, Spanish, French, Italian or Portuguese.

Every figure it publishes carries the evidence behind it: the count each percentage is over, whether a part of the rule was measured or merely absent, and — where dwelling counts exist — the same rule counted in homes rather than in buildings.

## 📖 Documentation

**[sdgresearch.github.io/verdance](https://sdgresearch.github.io/verdance/)** — installation, every config key, what each module does, and the Python API.

## Install

```bash
pip install verdance
```

Needs **Python 3.12 or 3.13** and **Java 11–17** (Spark 3.5 runs on Java 17 at most). A [Docker image](https://sdgresearch.github.io/verdance/installation/#docker) bundles both. See [Installation](https://sdgresearch.github.io/verdance/installation/) for the details.

## Quick start

A study area is described by one YAML file. The smallest useful config needs only census boundaries of your own and takes everything else from global open data:

```yaml
# mycity.yaml
study_area_name: MyCity
crs: EPSG:32630                   # a projected CRS in metres covering the city

data:
  census_boundaries: /path/to/wards.gpkg   # one polygon per area
  buildings: overture             # Overture Maps footprints
  parks_sites: overture           # Overture parks and recreation grounds
  parks_access: osm               # OSM entrances
  roads: osm                      # OSM walking network
  meta_chm: v1                    # Meta/WRI 1 m canopy height from AWS: the "30"
  trees_dir: /path/to/output/trees   # filled by `-p Trees`: the "3"

tree_segmentation:
  source: meta
  preset: meta

park_min_area_ha: 0.5             # ignore green spaces under 0.5 ha (WHO guidance)

columns:
  geo_levels: [district_code, ward_code]   # coarsest → finest

output:
  base_dir: /path/to/output
```

Then run every step and open the map:

```bash
verdance validate -c mycity.yaml                      # check the config, and which modules it can run
verdance run-all -c mycity.yaml                       # every step, per ward and per H3 cell; safe to re-run
verdance assess -c mycity.yaml                        # how far the open settings move the answer
verdance viz -c mycity.yaml                           # interactive map at localhost:8765
```

`verdance run -c mycity.yaml -p T3 --buffer 50` runs one module on its own; `Merge` goes last.

The results are `database/T3_30_300_buildings.parquet` (one row per building, with `meets_3`, `meets_30`, `meets_300` and `meets_3_30_300`, each beside the status of the module that produced it) and `database/T3_30_300_spectral.parquet` (one row per area, with the share of buildings meeting each part of the rule and the counts that share is over).

[`examples/generic.yaml`](https://github.com/sdgresearch/verdance/blob/master/examples/generic.yaml) documents every config key.

## Modules

| Process | What it computes |
|---|---|
| `Trees` | Segments individual tree crowns from a canopy height model |
| `T3` | Trees within `--buffer` metres of each building |
| `T30` | Canopy cover % per census area |
| `T30_buildings` | Canopy cover % within `--buffer` metres of each building |
| `T300` | Road-network and Euclidean distance from each building to the nearest park |
| `Tree_count` | Total tree count per census area |
| `Heights` | A height for every building footprint, from an ordered chain of sources |
| `Visibility` *(optional)* | Trees in line of sight from each building's windows |
| `Spectral` *(optional)* | Spectral indices (NDVI, NDWI, …) per area from Sentinel-2 images: the open archive on Amazon, with no account, or Google Earth Engine |
| `Merge` | Evaluates the rule per building and consolidates every module's output |

Full details under [Modules](https://sdgresearch.github.io/verdance/modules/).

## What a result says about itself

A pass rate on its own hides two things: how much of the city it rests on, and which of the rule's open settings produced it. verdance publishes both.

- **A status beside every value.** Each part of the rule ships `<name>_status` — `measured`, `unreachable`, `incomplete` or `failed` — and `<name>_evidence` giving the reason. A building nobody could measure is not a building that failed, and only what a run actually licenses is filled with a zero.
- **The count behind every percentage.** `pct_<flag>` comes with `eligible_buildings`, `evaluated_<flag>`, `pass_<flag>`, `fail_<flag>` and `unknown_<flag>`, so a reader never has to guess which denominator a share is over.
- **The rule counted in homes, not buildings.** Give `weights:` a per-building dwelling or resident count and every figure gains a twin — `pct_dwellings_meets_3_30_300` beside `pct_meets_3_30_300`. A tower of 100 flats and a bungalow are one building each, and the rule is about people.
- **How far the open settings move the answer.** `verdance assess` needs no field data at all: it re-reads the same buildings under every combination of the choices the rule leaves open — trees nearby or trees in view, straight line or walked route, canopy over the area or over a buffer around each building — and reports the span. On a synthetic 400-building fixture that span was 17 percentage points.

Given reference observations — trees counted from the windows, canopy interpreted from imagery or lidar, a walk to a verified entrance — `verdance sample` draws a stratified sample and records the protocol it was drawn under, and `verdance assess` adds false passes, false failures, a pass rate corrected for classification error after [Olofsson et al. (2014)](https://doi.org/10.1016/j.rse.2014.02.015), and a verdict on whether each figure can carry a comparison between cities. See [Assessing a run](https://sdgresearch.github.io/verdance/assessment/).

## Using it as a library

```python
import verdance

cfg = verdance.load_config("mycity.yaml")
verdance.run(cfg, "T3", buffer=50)
merged = verdance.run(cfg, "Merge", t3_buffers=[50])
```

See the [API reference](https://sdgresearch.github.io/verdance/api/).

## Contributing

See [CONTRIBUTING.md](https://github.com/sdgresearch/verdance/blob/master/CONTRIBUTING.md) and the [development guide](https://sdgresearch.github.io/verdance/development/).

## Citation

If verdance contributes to your research, please cite it — see [CITATION.cff](https://github.com/sdgresearch/verdance/blob/master/CITATION.cff).

## Licence

verdance is released under the [MIT licence](https://github.com/sdgresearch/verdance/blob/master/LICENSE). The data it downloads keeps its own licence — notably GlobalBuildingAtlas heights (`gba`) are CC BY-NC 4.0 and FABDEM terrain is CC BY-NC-SA 4.0, both **non-commercial only**. Every source's licence is listed under [data sources](https://sdgresearch.github.io/verdance/data-sources/). The bundled dashboard includes [MapLibre GL JS](https://maplibre.org/) (BSD-3-Clause) and the ColorBrewer palettes: this product includes color specifications and designs developed by Cynthia Brewer (<http://colorbrewer.org/>), under an Apache-style licence.
