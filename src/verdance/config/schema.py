from dataclasses import dataclass, field


# Remote sources accepted by data.buildings instead of a file path
BUILDING_SOURCE_SENTINELS = ("osm", "overture", "open_buildings")


def _sentinel(source: str | None) -> str | None:
    return source.strip().lower() if isinstance(source, str) else None


def is_osm(source: str | None) -> bool:
    """True when a config data path requests the OSM source instead of a file."""
    return _sentinel(source) == "osm"


def is_overture(source: str | None) -> bool:
    """True when `data.buildings` or `data.parks_sites` requests Overture Maps."""
    return _sentinel(source) == "overture"


def is_open_buildings(source: str | None) -> bool:
    """True when data.buildings requests Google Open Buildings v3 polygons (via GEE)."""
    return _sentinel(source) == "open_buildings"


def building_source(source: str | None) -> str | None:
    """Sentinel name when data.buildings names a remote source, else None (file path)."""
    s = _sentinel(source)
    return s if s in BUILDING_SOURCE_SENTINELS else None


@dataclass
class ColumnMapping:
    """Which column of each input layer holds each value verdance needs."""

    building_id: str | None = None
    """Unique building identifier column. Required only when buildings come from a file."""
    building_layer: str | None = None
    """Layer name to read from a multi-layer buildings file."""
    building_height_col: str | None = None
    """Building height in metres (file sources) — read by the "native" height source."""
    building_use_col: str | None = None
    """Keep only buildings whose value here matches `building_use_value`. File-based
    sources only; OSM uses `osm.building_types` instead."""
    building_use_value: str | list[str] | None = None
    """Value, or list of values, of `building_use_col` to keep."""

    road_node_id: str = "id"
    """Unique road-node identifier column."""
    road_edge_start: str = "start_node"
    """Road-edge column holding the id of the node the edge starts at."""
    road_edge_end: str = "end_node"
    """Road-edge column holding the id of the node the edge ends at."""
    road_edge_length: str = "length"
    """Road-edge column holding the edge length in metres."""
    road_edge_layer: str = "road_link"
    """Layer name holding the road edges."""
    road_node_layer: str = "road_node"
    """Layer name holding the road nodes."""

    park_id: str = "id"
    """Unique park identifier column."""
    park_function_col: str | None = None
    """Park column naming the site's function, used to keep only public green space."""
    park_function_value: str | list[str] | None = None
    """Value, or list of values, of `park_function_col` to keep. A list is how a study
    names the green spaces that qualify locally — what counts as public green space
    differs between cities, and the 3-30-300 measurement guidance asks that the choice
    be stated rather than assumed."""
    park_access_ref_col: str | None = None
    """Access-point column referencing the park it belongs to (joins to `park_id`)."""

    tree_height_col: str = "height"
    """Tree column holding crown height in metres."""
    tree_area_col: str = "area"
    """Tree column holding crown area in square metres."""
    tree_id_col: str = "treeID"
    """Unique tree identifier column."""
    tree_layer: str = "trees"
    """Layer name holding the tree crowns."""

    geo_levels: list[str] = field(default_factory=list)
    """Census geography columns, ordered coarsest to finest,
    e.g. `["RGN22CD", "LAD22CD", "LSOA21CD", "OA21CD"]`."""
    geo_level_labels: dict[str, str] = field(default_factory=dict)
    """Display names for the levels, e.g. `{ADM3_code: Ward}` — used by the dashboard."""
    geo_level_names: dict[str, str] = field(default_factory=dict)
    """Per level, a `census_boundaries` column holding each area's name,
    e.g. `{ADM3_code: ADM3_name}` — used by the dashboard."""


@dataclass
class DataPaths:
    """Where each input layer is read from: a file path, or a remote source name."""

    buildings: str | None = None
    """Building footprints: a file path, or one of `osm`, `overture`, `open_buildings`.
    Needed by the processes that measure per building; an area-canopy study can
    leave it out, and whichever process needs it says so by name."""
    parks_sites: str | None = None
    """Park polygons: a file path, or `osm` / `overture`. Needed by T300."""
    parks_access: str | None = None
    """Park access points: a file path, or `osm`. Needed by T300."""
    roads: str | None = None
    """Road edges: a file path, or `osm`. Needed by T300."""
    census_boundaries: str | None = None
    """Census area boundaries, carrying every column named in `columns.geo_levels`.
    The one layer every process needs: it defines the study area."""
    road_nodes: str | None = None
    """Road nodes, when the road network is split across two files."""
    trees_dir: str | None = None
    """Single vector/parquet file or directory of segmented tree crowns — written by
    `Trees`, read by `T3`, `Tree_count`, `Visibility`, and as a fallback by `T30` /
    `T30_buildings` when no CHM source is configured."""
    trees_layer_required: bool = True
    """Whether a multi-layer tree file must contain `columns.tree_layer`. True refuses a
    file whose layers do not include it, rather than silently reading the first one —
    which in a survey GeoPackage is as likely to be the points, the hedges or the
    metadata table as the crowns."""
    tree_units: str = "m"
    """Linear unit of the tree inventory's height and area columns: `m` or `ft`. A
    survey in feet read as metres makes every crown three times too tall and every
    canopy ten times too large, and nothing in the file says which it is."""
    trees_crs: str | None = None
    """Source CRS of a tree file whose coordinates carry none, e.g. `EPSG:27700`.
    Required for such a file: coordinates with no CRS are not in the study's CRS by
    default, they are in an unknown one, and assuming otherwise silently puts every
    crown in the wrong place."""
    tree_survey_extent: str | None = None
    """Polygon file bounding what the tree inventory actually covers. A street-tree
    survey covers the highway, not the city: without this, every area is assumed to be
    fully surveyed, so an area the survey barely touches reports the cover of the strip
    that was surveyed as if it were the whole area's. With it, T30 publishes the
    observed ground beside the eligible ground and bounds the share of the whole area."""
    tree_survey_includes_private: bool | None = None
    """Whether the inventory represents trees on private land. `None` (the default)
    means the study has not said — which is recorded as not-said rather than read as
    either answer, since a public-realm-only survey understates canopy wherever gardens
    hold most of it."""
    chm_tiles_dir: str | None = None
    """Directory of canopy height model tiles. Suits survey tiles; globally-tiled
    models belong in `meta_chm`, which reads only the boundary window."""
    canopy_product: str = "height"
    """What `chm_tiles_dir`'s pixels hold: `height` (metres, binarised by the run's
    height band — the default, and what a CHM is), `mask` (0 = no canopy, 1 = canopy,
    already thresholded by whoever made it) or `fraction` (the share of the pixel under
    canopy, on 0..`canopy_fraction_max`). Reading a mask or a fractional product as a
    height model silently reports nonsense: a 0/1 mask measured against a 3-60 m band
    has no pixel in the band at all, so a fully wooded area reads 0% cover."""
    canopy_fraction_max: float = 100.0
    """The value a `fraction` product uses for full canopy: 100 for percentages, 1 for
    a 0-1 share. Checked against the data, so a percentage declared as a share is
    refused rather than read as a hundredfold canopy."""
    canopy_nodata: float | None = None
    """Nodata value of `chm_tiles_dir` tiles that do not declare one in the file. Many
    products ship 255 or -9999 as plain numbers; read as data those are canopy or a
    hole in the ground, never nothing. Refused when a tile declares a different value
    itself, since one of the two is then wrong."""
    chm_pattern: str = "*.tif"
    """Glob for CHM tiles under `chm_tiles_dir` (searched recursively), used by T30,
    T30_buildings and Trees. Defra VOM hillshades (`VOM_HS_*`) are always skipped."""
    chm_overlap: str = "latest"
    """How overlapping CHM tiles (e.g. survey years) combine, for T30, T30_buildings
    and Trees: `latest` takes the last path in sorted order (the latest year for
    `<dir>/<year>/` layouts); `max` takes the per-pixel maximum across them, so a
    tree seen in any survey counts."""
    chm_cache_dir: str | None = None
    """Where downloaded CHM tiles, raster index files, VRTs and overlap composites go.
    None uses `$VERDANCE_CACHE_DIR`, else `<output.base_dir>/database/chm_cache`."""
    canopy_height_ee_path: str | None = None
    """Google Earth Engine canopy-height asset, e.g.
    `projects/sat-io/open-datasets/facebook/meta-canopy-height`."""
    meta_chm: str | None = None
    """Meta/WRI global 1 m CHM release from the public AWS bucket, `v1` or `v2`.
    When set it is the canopy source of T30 and T30_buildings (after
    `chm_tiles_dir`, before `canopy_height_ee_path`), and the release used wherever
    the `meta` CHM source is read (Trees, raster Visibility); None there means v1."""


@dataclass
class OSMConfig:
    """Options for layers sourced from OSM (data paths set to "osm")."""

    network_type: str = "walk"
    """osmnx network type for roads (walkable by default)."""
    building_types: list[str] | None = None
    """`building=*` tag values to fetch. None uses residential defaults;
    `["all"]` takes every building."""
    park_tags: dict[str, list[str]] | None = None
    """OSM tags identifying parks, e.g. `{leisure: [park], landuse: [village_green]}`.
    None uses public-park defaults."""
    exclude_private: bool = True
    """Drop parks tagged `access=private`, `no` or `customers`."""
    fetch_buffer: int = 2000
    """Buffer in metres around the census boundary when fetching OSM roads, parks and
    access points, and also the search distance used by `T300` for file-based layers,
    so the network can route to parks just outside the study area."""


@dataclass
class OpenBuildingsConfig:
    """Options for buildings sourced from Google Open Buildings v3 (data.buildings: open_buildings)."""

    confidence_threshold: float = 0.7
    """Minimum detection confidence to keep (dataset values lie roughly in [0.5, 1))."""


@dataclass
class OvertureConfig:
    """Options for layers sourced from Overture Maps (buildings or parks_sites set to "overture")."""

    park_land_use: list[str] = field(default_factory=lambda: ["park", "recreation_ground"])
    """`land_use` subtypes or classes kept as parks (an entry matches either).
    Protected areas such as national parks and reserves are left out by default:
    they are usually fenced or ticketed rather than open neighbourhood green space."""


@dataclass
class OutputPaths:
    """Where verdance writes its caches, intermediate CSVs and result tables."""

    base_dir: str
    """Root output directory. `database/` beneath it holds the cached inputs and
    the merged result tables."""


@dataclass
class TileSystemConfig:
    """Legacy UK VOM tile settings, parsed so older configs still load.

    Tree and CHM tile directories are always searched by file extent, so these
    no longer change which tiles are read.
    """

    enabled: bool = False
    """Ignored; retained so older configs still load."""
    tile_name_pattern: str | None = None
    """Ignored; retained so older configs still load."""


@dataclass
class TreeSegmentationConfig:
    """Options for the Trees process, which segments tree crowns from a CHM into data.trees_dir."""

    source: str | None = None
    """`chm_tiles` (from `data.chm_tiles_dir`) or `meta` (Meta/WRI global 1 m CHM
    from AWS). None uses `chm_tiles` when `data.chm_tiles_dir` is set, else `meta`."""
    preset: str = "legacy_vom"
    """`SegmentationParams` preset; `legacy_vom` reproduces the lidR
    `chm_processing.R` settings."""
    params: dict = field(default_factory=dict)
    """Per-field overrides applied on top of `preset`."""
    block_size: int = 2048
    """Block side in pixels. Each block is processed with a halo, in parallel when
    `--parallel --n_workers` is given."""
    geometry: str = "polygon"
    """`polygon` crowns, or `point` crown centroids — faster, and T3 and Tree_count
    use centroids only."""


@dataclass
class HeightSourceSpec:
    """One entry of heights.sources: a source name (see verdance.heights.SOURCE_NAMES) and its options."""

    source: str
    """Source name; see `verdance.heights.SOURCE_NAMES`."""
    options: dict = field(default_factory=dict)
    """Source-specific options."""
    name: str | None = None
    """Label written to `height_source`, e.g. `lidar` for a local nDSM.
    Defaults to the source name."""

    @property
    def label(self) -> str:
        """Display label for this height source (`name` if set, otherwise `source`)."""
        return self.name or self.source


@dataclass
class HeightsConfig:
    """Options for the Heights process, which attaches a height to every building footprint."""

    sources: list[HeightSourceSpec] = field(default_factory=lambda: [HeightSourceSpec("native")])
    """Ordered sources; for each building the first valid height wins."""
    default_height: float = 6.0
    """Height given to buildings no source covers (`height_source` becomes `default`)."""
    storey_height: float = 3.0
    """Metres per storey: converts floor counts to heights and spaces Visibility's
    observer floors."""
    min_overlap: float = 0.3
    """Vector sources only: the minimum share of a footprint's area a source polygon
    must cover before it lends the footprint its height."""
    min_height: float = 2.0
    """Heights below this are treated as missing and fall through to the next source."""
    max_height: float = 300.0
    """Heights above this are treated as missing and fall through to the next source."""


@dataclass
class VisibilityConfig:
    """Options for the Visibility process (line of sight from building windows to trees)."""

    engine: str = "raster"
    """`raster` casts rays over a DSM (the default, and what scales); `vector` uses
    exact Sedona geometry (a reference implementation, for small areas)."""
    facade_spacing: float = 5.0
    """Metres between observer windows around each footprint."""
    facade_offset: float = 0.5
    """Metres outside the wall at which observer windows sit."""
    eye_height: float = 1.5
    """Metres above each floor at which observer windows sit; floors are spaced by
    `heights.storey_height`."""
    crown_points: int = 4
    """Points placed on each crown, in addition to the treetop, as visibility targets."""
    crown_point_height: float = 2 / 3
    """Fraction of tree height at which those crown points sit."""
    resolution: float = 1.0
    """Raster engine: DSM pixel size in metres."""
    vegetation: str = "auto"
    """Raster engine vegetation surface: `auto` uses the CHM when one is configured
    and rasterised crowns otherwise; `chm` and `crowns` force the choice."""
    mask_chm_buildings: bool = True
    """Raster engine: drop CHM pixels that fall on roofs."""
    end_skip: float | None = None
    """Metres ignored at both ends of each sightline. None uses `resolution`."""
    tile_size: float = 2000.0
    """Raster engine: buildings are processed in square tiles of this side, in metres."""


@dataclass
class TerrainConfig:
    """Ground elevation under buildings and trees for Visibility (raster engine)."""

    source: str | None = "fabdem"
    """`fabdem` (bare-earth Copernicus with buildings and forests removed;
    CC BY-NC-SA 4.0, non-commercial), `copernicus` (GLO-30) or `nasadem` — the latter
    two are surface models, so in cities they include rooftops and canopy — or a local
    DTM raster file or directory, or null for flat ground."""
    resolution: float = 30.0
    """Download resolution in metres for the Earth Engine sources (native is about 30 m)."""


TREE_UNITS = {"m": 1.0, "ft": 0.3048}
"""Linear units a tree inventory's heights and areas may be supplied in, and the
metres per unit. Areas convert by the square, since verdance measures in m²."""


CANOPY_PRODUCTS = ("height", "mask", "fraction")
"""What a local canopy raster's pixels hold: metres of canopy height, a 0/1 canopy
mask, or the fraction of the pixel under canopy."""


WEIGHT_UNITS = ("dwellings", "residents")
"""What one unit of `weights.column` counts. Both are recorded with the results."""


@dataclass
class WeightsConfig:
    """Per-building dwelling or resident counts, for a population-weighted reading of the rule.

    Counting buildings answers "what share of the building stock meets the rule";
    counting the people or homes inside them answers "what share of residents live
    somewhere that meets it". The two part company wherever buildings differ in
    size — a tower of 100 flats and a bungalow are one building each — and the
    rule is about people, so a study with dwelling or population counts should
    publish both, with the weight's provenance attached so a reader can tell what
    the second figure represents.
    """

    column: str | None = None
    """Column holding each building's weight. Nothing is weighted until this is set."""
    path: str | None = None
    """File of per-building weights (CSV, parquet or vector), joined to the footprints on
    `id_column`. None reads `column` from the buildings layer itself."""
    id_column: str | None = None
    """Column of `path` holding the building id. Defaults to `columns.building_id`."""
    unit: str = "dwellings"
    """What one unit of `column` counts: `dwellings` or `residents`. Named in every
    weighted column, so an export says what it is a percentage of."""
    year: int | None = None
    """Reference year of the counts. A 2011 dwelling count over 2024 footprints
    represents the 2011 population, not today's, and the record says so."""
    source: str | None = None
    """Where the counts came from, in words, recorded with the results."""


#: Which way a locally adopted target is met.
TARGET_COMPARISONS = ("ge", "le")


@dataclass
class LocalTargetConfig:
    """A locally adopted vegetation target, reported beside the rule and never inside it.

    The rule's "30" is tree canopy, and in a dry city tree canopy is the wrong
    thing to ask for: an arid-climate municipality may adopt a vegetation-cover
    target met by drought-adapted shrub, irrigated grass or shade structures,
    and meeting it is a real achievement that is not a 30 % canopy share. Both
    get published, labelled as what they are — folding the local target into
    `meets_30` would make two cities' "30" mean different things while carrying
    the same name.
    """

    name: str | None = None
    """What the target is called locally, e.g. "20% vegetation cover"."""
    column: str | None = None
    """The published column it is tested on (e.g. `NDVI`, `canopy_cover`, a local index)."""
    threshold: float | None = None
    comparison: str = "ge"
    """`ge` — the column must reach the threshold; `le` — it must stay under it."""
    units: str = ""
    """The threshold's units, for the label: `% cover`, `m²/person`, an index value."""
    adopted_by: str | None = None
    """Who adopted it — the body whose target this is, which is what makes it local."""
    note: str = ""
    """Anything a reader needs: the document it comes from, what vegetation it counts."""


@dataclass
class SpectralConfig:
    """Options for the optional Spectral process: where images come from, which count, and how they combine.

    A spectral index summarises whatever the satellite saw, so which pixels were
    looking at the ground, and in which part of the year, decide what it means.
    Most settings have a `verdance run` and `run-all` option, which wins over the
    config: `source` is `--spectral_source`, `indexes` is `--spectral_indexes`, and
    the others have their own name. `mask_shadows` and the two `cloud_score_*` are
    set here only. A setting left out takes its source's default.
    """

    source: str | None = None
    """Where images are read from. `aws`, the default, is the open Sentinel-2 archive
    on Amazon: free, with no account. `earth_engine` needs `gee_project` and
    `gee_boundaries_asset`, and is chosen by itself when `cloud_mask` is
    `cloud_score_plus` or a `cloud_score_*` setting is given, which only it has."""
    years: list[int] = field(default_factory=list)
    """Calendar years to use: whole, or only their `months` or season. With a season,
    the years each one *begins* in. Unset, `start_date` to `end_date` is used."""
    months: list[int] = field(default_factory=list)
    """Calendar months to use, 1 to 12, of the `years` or the period. For months across
    the new year, set a season instead."""
    season_start: str | None = None
    """Start of the growing season as `MM-DD`, e.g. `10-01`. With `season_end`
    earlier in the year the window wraps into the next calendar year, which is how a
    southern-hemisphere season is written."""
    season_end: str | None = None
    """End of the growing season as `MM-DD`, e.g. `03-31`."""
    start_date: str | None = None
    """First day of the period, as `YYYY-MM-DD` (default 2024-01-01). Not used with `years`."""
    end_date: str | None = None
    """The day after the last one, as `YYYY-MM-DD` (default 2025-01-01 for `aws`,
    2024-12-31 for `earth_engine`). Not used with `years`."""
    max_cloud: float | None = None
    """Leave out images with more than this percentage of cloud (default 60 for `aws`,
    10 for `earth_engine`)."""
    cloud_mask: str | None = None
    """How each pixel of an image is judged clear: `scl` (Sentinel-2's own classification:
    medium and high cloud, cirrus, defective pixels; the default for `aws`),
    `cloud_score_plus` (Google's Cloud Score+; the default for `earth_engine`, which
    alone has it) or `none` (only `max_cloud` applies)."""
    mask_shadows: bool = True
    """Also leave out pixels classified as cloud shadow, where images carry that classification."""
    min_observations: int = 1
    """Fewest clear images an area may be measured from. Below it the indices
    are published as unknown rather than as the summary of one lucky pixel."""
    composite: str | None = None
    """What each pixel keeps of its clear values: `median` (the default for `aws`), `max`
    (the default for `earth_engine`), `mean`, or a percentile such as `p90`."""
    indexes: list[str] = field(default_factory=lambda: ["NDVI", "NDWI", "NDBI"])
    """Indices to compute, by their name in the Awesome Spectral Indices list."""
    cloud_score_threshold: float | None = None
    """Cloud Score+ value at or above which a pixel counts as clear (default 0.6). Google's
    documented working range is 0.50-0.65; higher keeps less and cleaner."""
    cloud_score_band: str | None = None
    """Cloud Score+ band: `cs_cdf` (the default, a cumulative distribution score) or
    `cs` (the direct score)."""


@dataclass
class VerdanceConfig:
    """A complete verdance study-area configuration, loaded from YAML by
    `verdance.load_config`.

    `examples/generic.yaml` is a fully commented template of every key below.
    """

    study_area_name: str
    """Name of the study area, shown by `verdance validate` and used as the viz title."""
    crs: str
    """Projected CRS in metres that every layer is reprojected to, e.g. `EPSG:32632`.
    A geographic CRS is rejected: the buffers and areas verdance computes are metric."""
    data: DataPaths
    """Input layers: where each one is read from."""
    columns: ColumnMapping
    """Which column of each input layer holds each value verdance needs."""
    output: OutputPaths
    """Where results and caches are written."""
    gee_project: str | None = None
    """Google Earth Engine project, required by the sources read from it (Spectral,
    canopy and building heights, and terrain for Visibility). Authenticate once
    with `earthengine authenticate`."""
    gee_boundaries_asset: str | None = None
    """Earth Engine table asset of the census boundaries — Spectral only."""
    park_min_area_ha: float | None = None
    """Drop parks smaller than this many hectares before T300; None keeps all. The WHO
    guideline behind the 300 rule uses green spaces of at least 0.5-1 ha."""
    max_snap_distance: float = 100.0
    """How far a footprint or a park entrance may be from the pedestrian network and
    still be attached to it, in metres (T300). The walk verdance reports includes a
    straight-line approach at each end; past this distance that line is not a walk but
    a guess across whatever lies between, so the route is refused and the reason
    recorded instead. Raise it for rural study areas where homes genuinely stand a long
    way off any mapped way; 0 means no limit."""
    dggs: str | None = None
    """Aggregate to discrete global grid cells instead of the finest geo level:
    `h3`, `s2`, `geohash`, `a5` or `rhealpix`."""
    dggs_resolution: int | None = None
    """Resolution of the `dggs` grid; its meaning depends on the system chosen."""
    grids: list[str] = field(default_factory=lambda: ["h3_8", "h3_9"])
    """Grids `verdance run-all` adds to the census-area results, each a system and
    a resolution (`h3_8`). Empty for none. Other commands ignore it."""
    h3_resolution: int | None = None
    """Deprecated: use `dggs: h3` with `dggs_resolution`. The loader normalises it there."""
    tile_system: TileSystemConfig = field(default_factory=TileSystemConfig)
    """Legacy UK VOM tile settings, parsed so older configs still load."""
    osm: OSMConfig = field(default_factory=OSMConfig)
    """Options for layers with their data path set to `osm`."""
    open_buildings: OpenBuildingsConfig = field(default_factory=OpenBuildingsConfig)
    """Options for buildings set to `open_buildings`."""
    overture: OvertureConfig = field(default_factory=OvertureConfig)
    """Options for layers set to `overture`."""
    tree_segmentation: TreeSegmentationConfig = field(default_factory=TreeSegmentationConfig)
    """Options for the Trees process."""
    heights: HeightsConfig = field(default_factory=HeightsConfig)
    """Options for the Heights process, and the building heights Visibility uses."""
    visibility: VisibilityConfig = field(default_factory=VisibilityConfig)
    """Options for the Visibility process."""
    terrain: TerrainConfig = field(default_factory=TerrainConfig)
    """Ground elevation under buildings and trees, for raster Visibility."""
    weights: WeightsConfig = field(default_factory=WeightsConfig)
    """Per-building dwelling or resident counts, for a population-weighted reading."""
    spectral: SpectralConfig = field(default_factory=SpectralConfig)
    """Options for the optional Spectral process."""
    local_target: LocalTargetConfig = field(default_factory=LocalTargetConfig)
    """A locally adopted vegetation target, published beside the rule."""
    context_buffer: float = 100.0
    """Metres around the study area from which context is gathered: buildings that
    block views (Visibility) and trees that count for edge buildings (Trees, so T3
    and Visibility)."""
