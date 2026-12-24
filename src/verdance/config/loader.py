"""Loading and validating a verdance YAML config into `VerdanceConfig`.

Unknown keys, missing required sections and a geographic CRS are rejected here,
so a typo fails in seconds rather than part-way through a long Spark run.
"""

import math
import re
from dataclasses import fields
from pathlib import Path

import yaml
from loguru import logger

from .schema import (
    VerdanceConfig,
    ColumnMapping,
    DataPaths,
    HeightSourceSpec,
    HeightsConfig,
    OSMConfig,
    OpenBuildingsConfig,
    OvertureConfig,
    OutputPaths,
    TileSystemConfig,
    TerrainConfig,
    TreeSegmentationConfig,
    LocalTargetConfig,
    SpectralConfig,
    VisibilityConfig,
    CANOPY_PRODUCTS,
    TARGET_COMPARISONS,
    TREE_UNITS,
    WEIGHT_UNITS,
    WeightsConfig,
    building_source,
    is_open_buildings,
    is_osm,
    is_overture,
)

# osmnx 2.x network types
VALID_NETWORK_TYPES = {"walk", "bike", "drive", "drive_service", "all", "all_public"}


_SAFE_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _col_or_default(columns_raw: dict, key: str, default: str) -> str:
    """Return a non-empty string column/layer name from `columns`, falling back to `default` on null/absent."""
    val = columns_raw.get(key)
    if val is None:
        return default
    if not isinstance(val, str) or not val.strip():
        raise ValueError(f"columns.{key} must be a non-empty string or null, got {val!r}")
    return val


def _require_dict(value, name: str) -> dict:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"Config section '{name}' must be a mapping, got {type(value).__name__}")
    return value


def _reject_unknown(section: dict, valid: set[str], where: str) -> None:
    """Raise if a config section has keys outside `valid` — catches typos like `contex_buffer`."""
    unknown = set(section) - valid
    if unknown:
        raise ValueError(f"Unknown {where} keys {sorted(unknown)}; expected some of {sorted(valid)}")


def load_config(path: str | Path) -> VerdanceConfig:
    """Load and validate a verdance YAML config into a `VerdanceConfig`.

    Unknown keys, missing required sections and a geographic `crs` are rejected
    here rather than part-way through a long Spark run.
    """
    with open(path) as f:
        raw = yaml.safe_load(f)

    if not isinstance(raw, dict):
        kind = "empty" if raw is None else f"a {type(raw).__name__}"
        raise ValueError(f"Config file {path} is {kind}; expected a YAML mapping of settings")

    _require(raw, "study_area_name", "crs", "data", "columns", "output")
    _reject_unknown(raw, {f.name for f in fields(VerdanceConfig)}, "top-level config")
    if not isinstance(raw["study_area_name"], str) or not raw["study_area_name"].strip():
        raise ValueError("study_area_name must be a non-empty string")

    if not isinstance(raw["data"], dict):
        raise ValueError(f"Config section 'data' must be a mapping, got {type(raw['data']).__name__}")
    data_raw = raw["data"]
    # Only the boundaries are required of every study: they define the study
    # area. Footprints, parks, entrances and roads are required by the processes
    # that read them (`verdance.config.requirements`), so a neighbourhood-canopy
    # run needs no buildings, no network and no park layer — and does not have
    # to name a file it will never open to get past the loader.
    _require_section(data_raw, "data", "census_boundaries")
    _reject_unknown(data_raw, {f.name for f in fields(DataPaths)}, "data")
    for key in ("buildings", "parks_sites", "parks_access", "roads", "census_boundaries"):
        value = data_raw.get(key)
        if value is None and key != "census_boundaries":
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"data.{key} must be a non-empty string or left out")

    if not isinstance(raw["columns"], dict):
        raise ValueError(f"Config section 'columns' must be a mapping, got {type(raw['columns']).__name__}")
    columns_raw = raw["columns"]
    _require_section(columns_raw, "columns", "geo_levels")
    _reject_unknown(columns_raw, {f.name for f in fields(ColumnMapping)}, "columns")
    geo_levels = columns_raw.get("geo_levels")
    if (
        not isinstance(geo_levels, list)
        or not geo_levels
        or not all(isinstance(g, str) and g.strip() for g in geo_levels)
    ):
        raise ValueError("columns.geo_levels must be a non-empty list of strings")
    if len(set(geo_levels)) != len(geo_levels):
        raise ValueError(f"columns.geo_levels must not contain duplicate entries: {geo_levels}")
    if data_raw.get("buildings") and building_source(data_raw["buildings"]) is None and not columns_raw.get("building_id"):
        raise ValueError("columns.building_id is required when data.buildings is a file path")

    _validate_osm_sources(data_raw, columns_raw)
    osm_cfg = _parse_osm_section(_require_dict(raw.get("osm"), "osm"))
    open_buildings_cfg = _parse_open_buildings_section(_require_dict(raw.get("open_buildings"), "open_buildings"))
    overture_cfg = _parse_overture_section(_require_dict(raw.get("overture"), "overture"))
    tree_seg_cfg = _parse_tree_segmentation_section(_require_dict(raw.get("tree_segmentation"), "tree_segmentation"))
    heights_cfg = _parse_heights_section(_require_dict(raw.get("heights"), "heights"))
    visibility_cfg = _parse_visibility_section(_require_dict(raw.get("visibility"), "visibility"))
    terrain_cfg = _parse_terrain_section(raw["terrain"] if "terrain" in raw else {})
    weights_cfg = _parse_weights_section(_require_dict(raw.get("weights"), "weights"))
    spectral_cfg = _parse_spectral_section(_require_dict(raw.get("spectral"), "spectral"))
    target_cfg = _parse_local_target_section(_require_dict(raw.get("local_target"), "local_target"))
    context_buffer = raw.get("context_buffer", 100.0)
    if not _is_num(context_buffer) or context_buffer < 0:
        raise ValueError(f"context_buffer must be a non-negative number (metres), got {context_buffer!r}")

    max_snap_distance = raw.get("max_snap_distance", 100.0)
    if not _is_num(max_snap_distance) or max_snap_distance < 0:
        raise ValueError(f"max_snap_distance must be a non-negative number (metres), got {max_snap_distance!r}")

    if not isinstance(raw["output"], dict):
        raise ValueError(f"Config section 'output' must be a mapping, got {type(raw['output']).__name__}")
    output_raw = raw["output"]
    _require_section(output_raw, "output", "base_dir")
    _reject_unknown(output_raw, {f.name for f in fields(OutputPaths)}, "output")
    if not isinstance(output_raw["base_dir"], str) or not output_raw["base_dir"].strip():
        raise ValueError("output.base_dir must be a non-empty string")

    tile_raw = _require_dict(raw.get("tile_system"), "tile_system")

    try:
        from pyproj import CRS
        crs_obj = CRS.from_user_input(raw["crs"])
    except Exception as e:
        raise ValueError(f"Invalid CRS '{raw['crs']}': {e}")
    if crs_obj.is_geographic:
        raise ValueError(
            f"crs '{raw['crs']}' is geographic (degrees). verdance measures areas in m² and buffers in "
            "metres, so a projected/metric CRS is required — e.g. the local UTM zone or a national grid."
        )
    if not crs_obj.is_projected:
        raise ValueError(
            f"crs '{raw['crs']}' is not a projected CRS. verdance requires a projected metric CRS."
        )
    if crs_obj.axis_info and any(abs((ax.unit_conversion_factor or 0.0) - 1.0) > 1e-6 for ax in crs_obj.axis_info[:2]):
        units = [ax.unit_name for ax in crs_obj.axis_info[:2]]
        raise ValueError(
            f"crs '{raw['crs']}' uses non-metric units ({units}). verdance measures areas in m² and "
            "buffers in metres, so a projected CRS in metres is required."
        )

    dggs, dggs_resolution = _parse_dggs(raw)

    return VerdanceConfig(
        study_area_name=raw["study_area_name"],
        crs=raw["crs"],
        data=DataPaths(
            buildings=data_raw.get("buildings"),
            parks_sites=data_raw.get("parks_sites"),
            parks_access=data_raw.get("parks_access"),
            roads=data_raw.get("roads"),
            census_boundaries=data_raw["census_boundaries"],
            road_nodes=data_raw.get("road_nodes"),
            trees_dir=data_raw.get("trees_dir"),
            trees_layer_required=_parse_optional_bool(
                data_raw.get("trees_layer_required"), "data.trees_layer_required"
            ) is not False,
            tree_units=_parse_tree_units(data_raw.get("tree_units")),
            trees_crs=data_raw.get("trees_crs"),
            tree_survey_extent=data_raw.get("tree_survey_extent"),
            tree_survey_includes_private=_parse_optional_bool(
                data_raw.get("tree_survey_includes_private"), "data.tree_survey_includes_private"
            ),
            chm_tiles_dir=data_raw.get("chm_tiles_dir"),
            canopy_product=_parse_canopy_product(data_raw.get("canopy_product")),
            canopy_fraction_max=_parse_fraction_max(data_raw),
            canopy_nodata=_parse_canopy_nodata(data_raw.get("canopy_nodata")),
            chm_pattern=data_raw.get("chm_pattern") or "*.tif",
            chm_overlap=_parse_chm_overlap(data_raw.get("chm_overlap")),
            chm_cache_dir=data_raw.get("chm_cache_dir"),
            canopy_height_ee_path=data_raw.get("canopy_height_ee_path"),
            meta_chm=_parse_meta_chm(data_raw.get("meta_chm")),
        ),
        columns=ColumnMapping(
            building_id=columns_raw.get("building_id"),
            building_layer=columns_raw.get("building_layer"),
            building_height_col=columns_raw.get("building_height_col"),
            building_use_col=columns_raw.get("building_use_col"),
            building_use_value=columns_raw.get("building_use_value"),
            road_node_id=_col_or_default(columns_raw, "road_node_id", "id"),
            road_edge_start=_col_or_default(columns_raw, "road_edge_start", "start_node"),
            road_edge_end=_col_or_default(columns_raw, "road_edge_end", "end_node"),
            road_edge_length=_col_or_default(columns_raw, "road_edge_length", "length"),
            road_edge_layer=columns_raw.get("road_edge_layer", "road_link"),
            road_node_layer=columns_raw.get("road_node_layer", "road_node"),
            park_id=_col_or_default(columns_raw, "park_id", "id"),
            park_function_col=columns_raw.get("park_function_col"),
            park_function_value=columns_raw.get("park_function_value"),
            park_access_ref_col=columns_raw.get("park_access_ref_col"),
            tree_height_col=_col_or_default(columns_raw, "tree_height_col", "height"),
            tree_area_col=_col_or_default(columns_raw, "tree_area_col", "area"),
            tree_id_col=_col_or_default(columns_raw, "tree_id_col", "treeID"),
            tree_layer=_col_or_default(columns_raw, "tree_layer", "trees"),
            geo_levels=columns_raw["geo_levels"],
            geo_level_labels=_level_mapping(columns_raw, "geo_level_labels"),
            geo_level_names=_level_mapping(columns_raw, "geo_level_names"),
        ),
        output=OutputPaths(base_dir=output_raw["base_dir"]),
        gee_project=raw.get("gee_project"),
        gee_boundaries_asset=raw.get("gee_boundaries_asset"),
        park_min_area_ha=_parse_park_min_area(raw.get("park_min_area_ha")),
        dggs=dggs,
        dggs_resolution=dggs_resolution,
        grids=_parse_grids(raw),
        tile_system=TileSystemConfig(
            enabled=tile_raw.get("enabled", False),
            tile_name_pattern=tile_raw.get("tile_name_pattern"),
        ),
        osm=osm_cfg,
        overture=overture_cfg,
        open_buildings=open_buildings_cfg,
        tree_segmentation=tree_seg_cfg,
        heights=heights_cfg,
        visibility=visibility_cfg,
        terrain=terrain_cfg,
        weights=weights_cfg,
        spectral=spectral_cfg,
        local_target=target_cfg,
        context_buffer=float(context_buffer),
        max_snap_distance=float(max_snap_distance),
    )


def _parse_local_target_section(t_raw: dict) -> LocalTargetConfig:
    """Parse and validate the `local_target` block.

    A target is three things at once — a column, a threshold and a name — and
    any one of them alone describes nothing that can be published, so the three
    are required together or not at all.
    """
    _reject_unknown(t_raw, {f.name for f in fields(LocalTargetConfig)}, "local_target")
    cfg = LocalTargetConfig(**t_raw)
    declared = [name for name in ("name", "column", "threshold") if getattr(cfg, name) is not None]
    if declared and len(declared) < 3:
        raise ValueError(
            "local_target needs name, column and threshold together (a threshold with no column cannot be "
            f"tested, and a column with no name cannot be labelled); got only {declared}"
        )
    if cfg.threshold is not None and not _is_num(cfg.threshold):
        raise ValueError(f"local_target.threshold must be a number, got {cfg.threshold!r}")
    if cfg.comparison not in TARGET_COMPARISONS:
        raise ValueError(
            f"local_target.comparison must be 'ge' (reach the threshold) or 'le' (stay under it), "
            f"got {cfg.comparison!r}"
        )
    for name in ("name", "column", "adopted_by", "units", "note"):
        value = getattr(cfg, name)
        if value is not None and not isinstance(value, str):
            raise ValueError(f"local_target.{name} must be text, got {value!r}")
        if isinstance(value, str) and name in ("name", "column") and not value.strip():
            raise ValueError(f"local_target.{name} must not be empty")
    return cfg


def _parse_spectral_section(s_raw: dict) -> SpectralConfig:
    """Parse and validate the `spectral` block, including the seasonal window."""
    from ..optional.spectral import CLOUD_MASKS, parse_month_day

    _reject_unknown(s_raw, {f.name for f in fields(SpectralConfig)}, "spectral")
    cfg = SpectralConfig(**s_raw)
    if cfg.cloud_mask not in CLOUD_MASKS:
        raise ValueError(f"spectral.cloud_mask must be one of {list(CLOUD_MASKS)}, got {cfg.cloud_mask!r}")
    if not _is_num(cfg.cloud_score_threshold) or not 0.0 <= cfg.cloud_score_threshold <= 1.0:
        raise ValueError(
            f"spectral.cloud_score_threshold must be between 0 and 1, got {cfg.cloud_score_threshold!r}"
        )
    if cfg.cloud_score_band not in ("cs", "cs_cdf"):
        raise ValueError(f"spectral.cloud_score_band must be 'cs' or 'cs_cdf', got {cfg.cloud_score_band!r}")
    if not isinstance(cfg.mask_shadows, bool):
        raise ValueError(f"spectral.mask_shadows must be true or false, got {cfg.mask_shadows!r}")
    for name in ("season_start", "season_end"):
        if getattr(cfg, name) is not None:
            parse_month_day(getattr(cfg, name), f"spectral.{name}")
    if bool(cfg.season_start) != bool(cfg.season_end):
        raise ValueError("spectral.season_start and season_end must be set together (both MM-DD, or neither)")
    if cfg.season_start and not cfg.years:
        raise ValueError(
            "spectral.years must list the calendar years each season begins in, e.g. [2022, 2023] — "
            "a season window without a year is not a date range"
        )
    if not isinstance(cfg.years, list) or any(
        not isinstance(y, int) or isinstance(y, bool) for y in cfg.years
    ):
        raise ValueError(f"spectral.years must be a list of whole years, got {cfg.years!r}")
    if cfg.years and not cfg.season_start:
        raise ValueError("spectral.years needs spectral.season_start and season_end to say which part of each year")
    if not isinstance(cfg.min_observations, int) or isinstance(cfg.min_observations, bool) or cfg.min_observations < 1:
        raise ValueError(f"spectral.min_observations must be a whole number of observations >= 1, got {cfg.min_observations!r}")
    return cfg


def _parse_weights_section(w_raw: dict) -> WeightsConfig:
    """Parse and validate the `weights` block.

    A weight file with no column named, or a column with no file and no
    buildings layer to read it from, would silently publish nothing: the whole
    point of the block is a second set of percentages, and a reader cannot tell
    a study that chose not to weight from one whose weighting quietly failed.
    So an incomplete block is refused here rather than ignored later.
    """
    _reject_unknown(w_raw, {f.name for f in fields(WeightsConfig)}, "weights")
    cfg = WeightsConfig(**w_raw)
    for name in ("column", "path", "id_column", "source"):
        value = getattr(cfg, name)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"weights.{name} must be a non-empty string or null, got {value!r}")
    if cfg.path and not cfg.column:
        raise ValueError("weights.path needs weights.column: which column of the file holds the count")
    if cfg.id_column and not cfg.path:
        raise ValueError("weights.id_column only applies to weights.path; the buildings layer uses columns.building_id")
    if cfg.unit not in WEIGHT_UNITS:
        raise ValueError(f"weights.unit must be one of {list(WEIGHT_UNITS)}, got {cfg.unit!r}")
    if cfg.year is not None and (not isinstance(cfg.year, int) or isinstance(cfg.year, bool)):
        raise ValueError(f"weights.year must be a whole year or null, got {cfg.year!r}")
    return cfg


def _parse_tree_units(value) -> str:
    """Validate `data.tree_units` against the units verdance can convert from."""
    if value is None:
        return "m"
    unit = str(value).strip().lower()
    aliases = {"metre": "m", "metres": "m", "meter": "m", "meters": "m",
               "foot": "ft", "feet": "ft", "us-ft": "ft"}
    unit = aliases.get(unit, unit)
    if unit not in TREE_UNITS:
        raise ValueError(
            f"data.tree_units must be one of {sorted(TREE_UNITS)}, got {value!r}. "
            "Heights are metres and crown areas square metres throughout verdance; "
            "declare the file's own unit and it is converted on read."
        )
    return unit


def _parse_canopy_product(value) -> str:
    """Validate `data.canopy_product` against the three kinds of canopy raster."""
    if value is None:
        return "height"
    product = str(value).strip().lower()
    if product not in CANOPY_PRODUCTS:
        raise ValueError(
            f"data.canopy_product must be one of {list(CANOPY_PRODUCTS)}, got {value!r}. "
            "`height` is a canopy height model in metres, `mask` a 0/1 canopy layer, "
            "`fraction` the share of each pixel under canopy."
        )
    return product


def _parse_fraction_max(data_raw: dict) -> float:
    value = data_raw.get("canopy_fraction_max", 100.0)
    if not _is_num(value) or value <= 0:
        raise ValueError(f"data.canopy_fraction_max must be a positive number, got {value!r}")
    product = _parse_canopy_product(data_raw.get("canopy_product"))
    if product != "fraction" and "canopy_fraction_max" in data_raw:
        logger.warning(
            f"data.canopy_fraction_max is ignored for canopy_product: {product} — "
            "it only scales a fractional-cover product"
        )
    return float(value)


def _parse_canopy_nodata(value) -> float | None:
    if value is None:
        return None
    if not _is_num(value):
        raise ValueError(f"data.canopy_nodata must be a number or null, got {value!r}")
    return float(value)


def _parse_meta_chm(value) -> str | None:
    from ..optional.chm_sources import META_VERSIONS

    if value is None:
        return None
    value = str(value).strip().lower()
    if value not in META_VERSIONS:
        raise ValueError(f"data.meta_chm must be one of {sorted(META_VERSIONS)}, got {value!r}")
    return value


def _parse_park_min_area(value) -> float | None:
    if value is None:
        return None
    if not _is_num(value) or value < 0:
        raise ValueError(f"park_min_area_ha must be a non-negative number (hectares), got {value!r}")
    return float(value)


def _parse_dggs(raw: dict) -> tuple[str | None, int | None]:
    """Normalize the DGGS options, mapping the deprecated h3_resolution onto them."""
    from ..dggs import RESOLUTION_RANGES, SYSTEM_NAMES

    dggs = raw.get("dggs")
    dggs_resolution = raw.get("dggs_resolution")
    h3_resolution = raw.get("h3_resolution")

    if h3_resolution is not None:
        if dggs is not None or dggs_resolution is not None:
            raise ValueError("h3_resolution cannot be combined with dggs/dggs_resolution — use only the latter")
        logger.warning("h3_resolution is deprecated; use dggs: h3 with dggs_resolution instead")
        dggs, dggs_resolution = "h3", h3_resolution

    if (dggs is None) != (dggs_resolution is None):
        raise ValueError("dggs and dggs_resolution must be provided together")
    if dggs is None:
        return None, None

    if dggs not in SYSTEM_NAMES:
        raise ValueError(f"dggs must be one of {SYSTEM_NAMES}, got {dggs!r}")
    lo, hi = RESOLUTION_RANGES[dggs]
    if not (_is_int(dggs_resolution) and lo <= dggs_resolution <= hi):
        raise ValueError(f"dggs_resolution for {dggs} must be an integer between {lo} and {hi}, got {dggs_resolution!r}")
    return dggs, dggs_resolution


def _parse_grids(raw: dict) -> list[str]:
    """The grids of a full run: h3_8 and h3_9 unless the config says otherwise."""
    from ..dggs import parse_grid

    if "grids" not in raw:
        return ["h3_8", "h3_9"]
    grids = raw["grids"] or []
    if not isinstance(grids, list):
        raise ValueError(f"grids must be a list such as [h3_8, h3_9], got {grids!r}")
    for name in grids:
        parse_grid(name)
    return grids


def _validate_osm_sources(data_raw: dict, columns_raw: dict) -> None:
    """Check remote-sourced layers are consistent with the rest of the config."""
    for layer in ("parks_sites", "parks_access", "roads", "road_nodes", "census_boundaries"):
        val = data_raw.get(layer)
        if not isinstance(val, str):
            continue
        source = val.strip().lower()
        if source == "open_buildings" or (source == "overture" and layer != "parks_sites"):
            raise ValueError(
                f"data.{layer} cannot be '{val}' — 'open_buildings' is valid only for data.buildings, "
                "'overture' only for data.buildings and data.parks_sites"
            )
    if is_open_buildings(data_raw.get("buildings")) and columns_raw.get("building_height_col"):
        logger.warning(
            "Google Open Buildings has no height attribute — columns.building_height_col is ignored "
            "with buildings: open_buildings"
        )
    if building_source(data_raw.get("buildings")) is not None and columns_raw.get("building_use_col"):
        logger.warning(
            "columns.building_use_col is ignored for remote building sources — "
            "restrict OSM buildings with osm.building_types instead"
        )
    if is_osm(data_raw.get("census_boundaries")):
        raise ValueError("data.census_boundaries cannot be 'osm' — it defines the study area and must be a file")
    if is_osm(data_raw.get("roads")) and data_raw.get("road_nodes"):
        raise ValueError("data.road_nodes cannot be combined with roads: osm — nodes come from the OSM network")
    if is_overture(data_raw.get("parks_sites")):
        if columns_raw.get("park_function_col") or columns_raw.get("park_function_value"):
            raise ValueError(
                "columns.park_function_col/value cannot be combined with parks_sites: overture — "
                "Overture parks are already filtered by land use (see overture.park_land_use)"
            )
    if is_osm(data_raw.get("parks_sites")):
        if columns_raw.get("park_function_col") or columns_raw.get("park_function_value"):
            raise ValueError(
                "columns.park_function_col/value cannot be combined with parks_sites: osm — "
                "OSM parks are already filtered by tags (see osm.park_tags)"
            )
        if not is_osm(data_raw.get("parks_access")) and columns_raw.get("park_access_ref_col"):
            logger.warning(
                "parks_sites is 'osm' but parks_access is a file with park_access_ref_col set — "
                "its references will not match OSM park ids, so all access points may be filtered out"
            )


def _parse_osm_section(osm_raw: dict) -> OSMConfig:
    _reject_unknown(osm_raw, {f.name for f in fields(OSMConfig)}, "osm")
    network_type = osm_raw.get("network_type", "walk")
    if network_type not in VALID_NETWORK_TYPES:
        raise ValueError(f"osm.network_type must be one of {sorted(VALID_NETWORK_TYPES)}, got {network_type!r}")

    building_types = osm_raw.get("building_types")
    if building_types is not None and not (isinstance(building_types, list) and all(isinstance(t, str) for t in building_types)):
        raise ValueError("osm.building_types must be a list of strings (or 'all' as a list item)")

    park_tags = osm_raw.get("park_tags")
    if park_tags is not None and not isinstance(park_tags, dict):
        raise ValueError("osm.park_tags must be a mapping of OSM key -> list of values")

    fetch_buffer = osm_raw.get("fetch_buffer", 2000)
    if not _is_int(fetch_buffer) or fetch_buffer < 0:
        raise ValueError(f"osm.fetch_buffer must be a non-negative integer (metres), got {fetch_buffer!r}")

    exclude_private = osm_raw.get("exclude_private", True)
    if not isinstance(exclude_private, bool):
        raise ValueError(f"osm.exclude_private must be true or false, got {exclude_private!r}")

    return OSMConfig(
        network_type=network_type,
        building_types=building_types,
        park_tags=park_tags,
        exclude_private=exclude_private,
        fetch_buffer=fetch_buffer,
    )


def _parse_overture_section(ov_raw: dict) -> OvertureConfig:
    unknown = set(ov_raw) - {"park_land_use"}
    if unknown:
        raise ValueError(f"Unknown overture keys {sorted(unknown)}; expected ['park_land_use']")
    park_land_use = ov_raw.get("park_land_use", OvertureConfig().park_land_use)
    if not (isinstance(park_land_use, list) and park_land_use and all(isinstance(v, str) for v in park_land_use)):
        raise ValueError("overture.park_land_use must be a non-empty list of Overture land_use subtypes/classes")
    return OvertureConfig(park_land_use=park_land_use)


def _parse_open_buildings_section(ob_raw: dict) -> OpenBuildingsConfig:
    _reject_unknown(ob_raw, {f.name for f in fields(OpenBuildingsConfig)}, "open_buildings")
    confidence_threshold = ob_raw.get("confidence_threshold", 0.7)
    if not _is_num(confidence_threshold) or not (0 <= confidence_threshold < 1):
        raise ValueError(
            f"open_buildings.confidence_threshold must be a number in [0, 1), got {confidence_threshold!r}"
        )
    return OpenBuildingsConfig(confidence_threshold=float(confidence_threshold))


def _level_mapping(columns_raw: dict, key: str) -> dict[str, str]:
    """A {geo_level: string} mapping from columns.<key>, checked against columns.geo_levels."""
    value = columns_raw.get(key) or {}
    if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
        raise ValueError(f"columns.{key} must map geo_levels to strings, e.g. {{ADM3_code: Ward}}")
    unknown = set(value) - set(columns_raw["geo_levels"])
    if unknown:
        raise ValueError(f"columns.{key} has levels not in columns.geo_levels: {sorted(unknown)}")
    return dict(value)


def _parse_optional_bool(value, name: str) -> bool | None:
    """A declared yes/no, or None for "the study has not said" — never a guess."""
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in {"true", "false", "yes", "no"}:
        return value.strip().lower() in {"true", "yes"}
    raise ValueError(f"{name} must be true or false (or left unset), got {value!r}")


def _parse_chm_overlap(value) -> str:
    value = value or "latest"
    if value not in ("latest", "max"):
        raise ValueError(f"data.chm_overlap must be 'latest' or 'max', got {value!r}")
    return value


def _parse_tree_segmentation_section(ts_raw: dict) -> TreeSegmentationConfig:
    from ..optional.tree_segmentation import PRESETS, SegmentationParams

    _reject_unknown(ts_raw, {f.name for f in fields(TreeSegmentationConfig)}, "tree_segmentation")
    cfg = TreeSegmentationConfig(**ts_raw)

    if cfg.source not in (None, "chm_tiles", "meta"):
        raise ValueError(f"tree_segmentation.source must be 'chm_tiles' or 'meta', got {cfg.source!r}")
    if cfg.preset not in PRESETS:
        raise ValueError(f"tree_segmentation.preset must be one of {sorted(PRESETS)}, got {cfg.preset!r}")
    if cfg.geometry not in ("polygon", "point"):
        raise ValueError(f"tree_segmentation.geometry must be 'polygon' or 'point', got {cfg.geometry!r}")
    if not _is_int(cfg.block_size) or cfg.block_size < 64:
        raise ValueError(f"tree_segmentation.block_size must be an integer >= 64, got {cfg.block_size!r}")
    param_names = {f.name for f in fields(SegmentationParams)}
    bad = set(cfg.params or {}) - param_names
    if bad:
        raise ValueError(f"Unknown tree_segmentation.params {sorted(bad)}; expected some of {sorted(param_names)}")
    cfg.params = dict(cfg.params or {})
    return cfg


def _parse_height_source(entry, i: int) -> HeightSourceSpec:
    """A heights.sources entry: a source name, or a mapping {source, name?, <options>}."""
    from ..heights import REQUIRED_OPTIONS, SOURCE_NAMES, SOURCE_OPTIONS

    where = f"heights.sources[{i}]"
    if isinstance(entry, str):
        entry = {"source": entry}
    if not isinstance(entry, dict) or not isinstance(entry.get("source"), str):
        raise ValueError(f"{where} must be a source name or a mapping with a 'source' key, got {entry!r}")
    options = dict(entry)
    source = options.pop("source").strip().lower()
    name = options.pop("name", None)
    if source not in SOURCE_NAMES:
        raise ValueError(f"{where}: unknown height source {source!r}; expected one of {list(SOURCE_NAMES)}")
    if name is not None:
        if not (isinstance(name, str) and name and _SAFE_LABEL_RE.match(name) and name not in (".", "..")):
            raise ValueError(
                f"{where}.name must be a non-empty filename-safe identifier ([A-Za-z0-9._-]+), got {name!r}"
            )
    unknown = set(options) - SOURCE_OPTIONS[source]
    if unknown:
        raise ValueError(
            f"{where}: unknown options {sorted(unknown)} for source {source!r}; "
            f"expected some of {sorted(SOURCE_OPTIONS[source])}"
        )
    missing = REQUIRED_OPTIONS.get(source, set()) - set(options)
    if missing:
        raise ValueError(f"{where}: source {source!r} requires {sorted(missing)}")
    for req_opt in REQUIRED_OPTIONS.get(source, set()):
        if not isinstance(options[req_opt], str) or not options[req_opt].strip():
            raise ValueError(f"{where}.{req_opt} must be a non-empty string, got {options[req_opt]!r}")
    if source == "file" and options.get("stat", "median") not in ("median", "mean", "max"):
        raise ValueError(f"{where}.stat must be 'median', 'mean' or 'max', got {options['stat']!r}")
    return HeightSourceSpec(source=source, options=options, name=name)


def _parse_heights_section(h_raw: dict) -> HeightsConfig:
    _reject_unknown(h_raw, {f.name for f in fields(HeightsConfig)}, "heights")
    defaults = HeightsConfig()
    sources_raw = h_raw.get("sources", ["native"])
    if not isinstance(sources_raw, list) or not sources_raw:
        raise ValueError("heights.sources must be a non-empty list")
    sources = [_parse_height_source(e, i) for i, e in enumerate(sources_raw)]
    labels = [s.label for s in sources]
    if len(set(labels)) != len(labels):
        raise ValueError(f"heights.sources labels must be unique (set `name` to tell repeated sources apart): {labels}")

    values = {}
    for key in ("default_height", "storey_height", "min_height", "max_height", "min_overlap"):
        v = h_raw.get(key, getattr(defaults, key))
        if not _is_num(v) or v < 0:
            raise ValueError(f"heights.{key} must be a non-negative number, got {v!r}")
        values[key] = float(v)
    if values["storey_height"] <= 0:
        raise ValueError("heights.storey_height must be positive")
    if not values["min_height"] < values["max_height"]:
        raise ValueError("heights.min_height must be below heights.max_height")
    if not 0 < values["min_overlap"] <= 1:
        raise ValueError(f"heights.min_overlap must be in (0, 1], got {values['min_overlap']!r}")
    return HeightsConfig(sources=sources, **values)


def _parse_visibility_section(v_raw: dict) -> VisibilityConfig:
    _reject_unknown(v_raw, {f.name for f in fields(VisibilityConfig)}, "visibility")
    cfg = VisibilityConfig(**v_raw)
    if cfg.engine not in ("raster", "vector"):
        raise ValueError(f"visibility.engine must be 'raster' or 'vector', got {cfg.engine!r}")
    if cfg.vegetation not in ("auto", "chm", "crowns"):
        raise ValueError(f"visibility.vegetation must be 'auto', 'chm' or 'crowns', got {cfg.vegetation!r}")
    for key in ("facade_spacing", "resolution", "tile_size"):
        v = getattr(cfg, key)
        if not _is_num(v) or v <= 0:
            raise ValueError(f"visibility.{key} must be a positive number, got {v!r}")
    for key in ("facade_offset", "eye_height"):
        v = getattr(cfg, key)
        if not _is_num(v) or v < 0:
            raise ValueError(f"visibility.{key} must be a non-negative number, got {v!r}")
    if not (_is_int(cfg.crown_points) and cfg.crown_points >= 0):
        raise ValueError(f"visibility.crown_points must be a non-negative integer, got {cfg.crown_points!r}")
    if not (_is_num(cfg.crown_point_height) and 0 < cfg.crown_point_height <= 1):
        raise ValueError(f"visibility.crown_point_height must be in (0, 1], got {cfg.crown_point_height!r}")
    if cfg.end_skip is not None and not (_is_num(cfg.end_skip) and cfg.end_skip >= 0):
        raise ValueError(f"visibility.end_skip must be null or a non-negative number, got {cfg.end_skip!r}")
    if not isinstance(cfg.mask_chm_buildings, bool):
        raise ValueError("visibility.mask_chm_buildings must be true or false")
    return cfg


def _parse_terrain_section(t_raw) -> TerrainConfig:
    from ..terrain import DEM_SOURCES

    if t_raw is None:  # `terrain:` left empty or null: flat ground
        return TerrainConfig(source=None)
    if not isinstance(t_raw, dict):
        raise ValueError("terrain must be a mapping, e.g. {source: fabdem}")
    unknown = set(t_raw) - {"source", "resolution"}
    if unknown:
        raise ValueError(f"Unknown terrain keys {sorted(unknown)}; expected ['resolution', 'source']")
    cfg = TerrainConfig(**t_raw)
    if cfg.source is not None and (not isinstance(cfg.source, str) or not cfg.source.strip()):
        raise ValueError(f"terrain.source must be one of {sorted(DEM_SOURCES)}, a non-empty raster path or null")
    if not _is_num(cfg.resolution) or cfg.resolution <= 0:
        raise ValueError(f"terrain.resolution must be a positive number (metres), got {cfg.resolution!r}")
    return cfg


def _require(d: dict, *keys: str) -> None:
    missing = [k for k in keys if k not in d]
    if missing:
        raise ValueError(f"Config is missing required fields: {missing}")


def _require_section(d: dict, section: str, *keys: str) -> None:
    missing = [k for k in keys if k not in d]
    if missing:
        raise ValueError(f"Config section '{section}' is missing required fields: {missing}")
