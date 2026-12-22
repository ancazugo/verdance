"""T30_buildings counts every pixel its buffers touch, on any grid and across tiles."""

import geopandas as gpd
import numpy as np
import pytest
import rasterio
from affine import Affine
from rasterio.features import geometry_mask
from shapely.geometry import Point

from verdance.t30_buildings import get_canopy_cover_buildings_raster

SIZE = 1200
# The pixel size of a reprojected Meta raster: width and height differ in the
# 15th digit, which made RS_ZonalStats lose most of a buffer crossing a tile.
WARPED = Affine(0.7324802402673537, 0, 541248.7618665441, 0, -0.7324802402673573, 262248.010961281)
SQUARE = Affine(1.0, 0, 541000.0, 0, -1.0, 262000.0)


def _write(path, pixels, transform):
    with rasterio.open(
        path, "w", driver="GTiff", width=pixels.shape[1], height=pixels.shape[0], count=1,
        dtype="float32", crs="EPSG:27700", transform=transform, nodata=np.nan,
        tiled=True, blockxsize=512, blockysize=512,
    ) as dst:
        dst.write(pixels, 1)
    return path


@pytest.mark.parametrize("transform", [WARPED, SQUARE], ids=["warped", "square"])
@pytest.mark.parametrize("split", [False, True], ids=["one-tile", "two-tiles"])
def test_buffers_crossing_tiles_are_counted_whole(spark, tmp_path, transform, split):
    rng = np.random.default_rng(0)
    pixels = (rng.random((SIZE, SIZE)) < 0.3).astype("float32")
    pixels[500:540, 500:540] = np.nan
    if split:
        paths = [
            _write(tmp_path / "left.tif", pixels[:, :600], transform),
            _write(tmp_path / "right.tif", pixels[:, 600:], transform * Affine.translation(600, 0)),
        ]
    else:
        paths = [_write(tmp_path / "all.tif", pixels, transform)]

    # centres: inside one block, on 512 and 1024 borders and corners, on the
    # split, half off the raster; the last one lies wholly outside it
    centres = [(250, 250), (512, 250), (512, 512), (600, 700), (1024, 1024), (1024, 300), (5, 600), (-400, -400)]
    buffers = [Point(transform * c).buffer(100) for c in centres]
    ids = [f"b{i}" for i in range(len(centres))]
    spark.createDataFrame(
        gpd.GeoDataFrame({"building_id": ids}, geometry=buffers, crs="EPSG:27700")
    ).createOrReplaceTempView("buildings_buffers_Z1")
    try:
        res = get_canopy_cover_buildings_raster(spark, paths, "Z1", 27700, already_binary=True)
    finally:
        spark.catalog.dropTempView("buildings_buffers_Z1")

    res = res.set_index("building_id")
    assert sorted(res.index) == ids[:-1]
    for name, buffer in zip(ids[:-1], buffers):
        touched = geometry_mask([buffer], pixels.shape, transform, all_touched=True, invert=True)
        valid = touched & np.isfinite(pixels)
        # a pixel lying exactly on an edge may fall either way
        assert res.loc[name, "total_pixels"] == pytest.approx(valid.sum(), rel=1e-3)
        assert res.loc[name, "tree_pixels"] == pytest.approx(pixels[valid].sum(), rel=1e-3)
        assert res.loc[name, "eligible_area_m2"] == pytest.approx(buffer.area, abs=0.001)
