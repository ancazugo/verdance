"""Inputs the raster engine loads once per run: footprints with heights, the ownership overlay, a spatial index."""

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd
import shapely
from loguru import logger

from ...config.schema import VerdanceConfig


def _warn_on_incomplete_obstacles(cfg: VerdanceConfig, db: Path, n_buildings: int, n_observers: int) -> None:
    """Say so when the obstacle set is known to be missing buildings that exist.

    A sightline is only as good as the things it was tested against, and two
    configurations leave buildings out without any sign in the result: a cache
    built before the excluded layer existed, and an OSM fetch narrowed by
    `osm.building_types`. Both produce views that are clear because nothing was
    there to block them.
    """
    from ...config.schema import is_osm

    col = cfg.columns
    if col.building_use_col and col.building_use_value is not None:
        if not (db / "excluded_buildings.parquet").exists():
            logger.warning(
                "Visibility: a building use filter is configured but there is no excluded_buildings.parquet, "
                "so the buildings it excludes cannot obstruct any sightline — a warehouse between a house "
                "and a tree will not block the view. Rebuild the input cache (`--rebuild_cache`) to record "
                "them as obstacles."
            )
    if is_osm(cfg.data.buildings) and (cfg.osm.building_types is None or "all" not in cfg.osm.building_types):
        which = (
            "the default residential building tags (osm.building_types is unset)"
            if cfg.osm.building_types is None
            else f"osm.building_types={cfg.osm.building_types}"
        )
        logger.warning(
            f"Visibility: {which} decided which buildings were fetched, "
            "so nothing outside those tags can obstruct a sightline. Set `osm: {building_types: [all]}` and "
            "rebuild the cache for a complete obstacle set."
        )
    if n_observers < n_buildings:
        logger.info(
            f"Visibility: {n_observers} of {n_buildings} footprints are observers; the rest "
            "(context ring, buildings excluded from the study) are obstacles only"
        )


@dataclass
class VisibilityInputs:
    building_id: np.ndarray  # str
    geoms: np.ndarray  # footprints in cfg.crs
    height: np.ndarray  # metres (every building has one: the heights chain fills defaults)
    height_source: np.ndarray
    tree: shapely.STRtree  # over geoms
    overlay: pd.DataFrame  # building_id, pos (index into the arrays above) + geo level columns
    _codes: dict = field(default_factory=dict)  # geo level -> codes as str, per overlay row

    @classmethod
    def load(cls, cfg: VerdanceConfig, overlay_path: Path | None = None) -> "VisibilityInputs":
        from ...heights.enrich import load_building_heights
        from ...pipeline import all_buildings, ensure_context_buildings

        db = Path(cfg.output.base_dir) / "database"
        ensure_context_buildings(cfg)
        # context-ring buildings have no overlay row: obstacles only, never observers
        buildings = all_buildings(cfg, columns=["building_id", "geometry"])
        heights = load_building_heights(cfg).drop_duplicates("building_id").set_index("building_id")
        h = heights.reindex(buildings["building_id"])
        if h["building_height"].isna().any():
            raise ValueError("Building heights do not match database/buildings.parquet — rerun `-p Heights`")
        overlay = pd.read_parquet(overlay_path or db / "census_buildings_overlay.parquet")
        overlay["building_id"] = overlay["building_id"].astype(str)
        # each overlay row's index into the footprint arrays, so owned() is a plain filter
        pos = pd.Series(np.arange(len(buildings)), index=buildings["building_id"].to_numpy())
        overlay["pos"] = overlay["building_id"].map(pos[~pos.index.duplicated()])
        overlay = overlay[overlay["pos"].notna()].astype({"pos": np.int64})
        geoms = shapely.make_valid(buildings.geometry.values)
        logger.info(f"Visibility: {len(buildings)} buildings; heights from {h['height_source'].value_counts().to_dict()}")
        _warn_on_incomplete_obstacles(cfg, db, len(buildings), len(overlay))
        return cls(
            building_id=buildings["building_id"].to_numpy(),
            geoms=np.asarray(geoms),
            height=h["building_height"].to_numpy(dtype=float),
            height_source=h["height_source"].to_numpy(),
            tree=shapely.STRtree(geoms),
            overlay=overlay,
        )

    def owned(self, geo_level: str, geo_code: str) -> np.ndarray:
        """Indices of the buildings that geo_code owns (overlay: representative point in the unit)."""
        from ...utils.manifest import _code_str

        if geo_level not in self._codes:
            self._codes[geo_level] = np.array(
                [_code_str(v) if pd.notna(v) else None for v in self.overlay[geo_level].tolist()],
                dtype=object,
            )
        return np.sort(self.overlay["pos"].to_numpy()[self._codes[geo_level] == _code_str(geo_code)])
