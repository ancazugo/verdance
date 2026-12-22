"""Defects found reviewing the pre-0.5.0 fixes: answers taken from the wrong region, column, tree or band."""
import json
from pathlib import Path
from types import SimpleNamespace

import geopandas as gpd
import numpy as np
import pandas as pd
import pytest
import rasterio
import rasterio.features
from affine import Affine
from shapely.geometry import Point, box

CRS = "EPSG:27700"


def _cfg():
    return SimpleNamespace(
        crs=CRS,
        data=SimpleNamespace(trees_crs=None, tree_units="m", trees_layer_required=True),
        columns=SimpleNamespace(tree_layer="trees", tree_height_col="height", tree_area_col="area", tree_id_col="treeID"),
    )


def _tree_file(path: Path, geoms=(), searched=None):
    from verdance.utils.data_processing import stamp_searched_area

    n = len(geoms)
    gpd.GeoDataFrame(
        {"treeID": np.arange(n), "height": np.full(n, 9.0), "area": np.full(n, 20.0)},
        geometry=gpd.GeoSeries(list(geoms), crs=CRS), crs=CRS,
    ).to_parquet(path)
    if searched is not None:
        stamp_searched_area(path, searched, CRS)


def _area(*bounds):
    return gpd.GeoDataFrame(geometry=[box(*bounds)], crs=CRS)


# --- trees: an empty file answers only for the ground it searched -----------------------------------------------

def test_an_empty_tree_file_does_not_answer_for_another_region(tmp_path):
    """Region A was searched and has no trees; region C's file is missing. C is not treeless, it is unknown."""
    from verdance.utils.data_processing import load_trees_gdf

    _tree_file(tmp_path / "trees_A.parquet", searched=box(0, 0, 100, 100))
    _tree_file(tmp_path / "trees_B.parquet", [Point(150, 50).buffer(3)])

    assert load_trees_gdf(tmp_path, _area(0, 0, 100, 100), _cfg()).empty
    with pytest.raises(FileNotFoundError, match="overlap the boundary"):
        load_trees_gdf(tmp_path, _area(900, 0, 1000, 100), _cfg())


def test_a_searched_region_still_answers_when_the_caller_looks_past_its_edge(tmp_path):
    from verdance.utils.data_processing import load_trees_gdf

    _tree_file(tmp_path / "trees_A.parquet", searched=box(0, 0, 100, 100))
    assert load_trees_gdf(tmp_path, _area(-50, -50, 150, 150), _cfg()).empty


def test_an_empty_tree_file_that_does_not_say_what_it_searched_is_not_an_answer(tmp_path):
    from verdance.utils.data_processing import load_trees_gdf

    _tree_file(tmp_path / "trees_A.parquet")
    with pytest.raises(FileNotFoundError):
        load_trees_gdf(tmp_path, _area(0, 0, 100, 100), _cfg())


# --- visibility: a tree must not hide itself --------------------------------------------------------------------

def test_a_crown_keeps_its_own_cells_when_a_neighbour_shares_its_edge():
    """Segmented crowns share edges, so the later one touches cells whose centres are the earlier one's."""
    from verdance.optional.visibility.dsm import build_dsm

    crowns = np.array([box(2, 2, 5.7, 8), box(5.7, 2, 9, 8), box(10.05, 10.05, 10.35, 10.35)], dtype=object)
    dsm = build_dsm(
        (0, 0, 12, 12), 1.0, CRS, np.array([], dtype=object), np.array([]), crowns,
        veg_geoms=crowns, veg_h=np.array([10.0, 10.0, 10.0]),
    )
    transform = Affine(1, 0, dsm.x0, 0, -1, dsm.y0)
    for i, crown in enumerate(crowns[:2]):
        centres = rasterio.features.rasterize([(crown, 1)], out_shape=dsm.dsm.shape, transform=transform).astype(bool)
        assert centres.any()
        assert (dsm.crown_id == i + 1).any(axis=0)[centres].all()
    assert (dsm.crown_id == 3).any(), "a crown smaller than a cell is still marked"


# --- heights: a nodata tag the band cannot hold -----------------------------------------------------------------

@pytest.mark.parametrize("nodata", [-9999, 255, 8.5])
def test_a_nodata_tag_outside_an_integer_band_matches_nothing(tmp_path, nodata):
    from verdance.heights.match import zonal_heights

    data = np.full((10, 10), 8, dtype=np.uint8)
    path = tmp_path / "h.tif"
    with rasterio.open(
        path, "w", driver="GTiff", height=10, width=10, count=1, dtype="uint8", crs=CRS, transform=Affine(1, 0, 0, 0, -1, 10),
    ) as dst:
        dst.write(data, 1)
    vrt = tmp_path / "h.vrt"
    vrt.write_text(
        '<VRTDataset rasterXSize="10" rasterYSize="10">'
        f'<SRS>{CRS}</SRS><GeoTransform>0, 1, 0, 10, 0, -1</GeoTransform>'
        f'<VRTRasterBand dataType="Byte" band="1"><NoDataValue>{nodata}</NoDataValue>'
        f'<SimpleSource><SourceFilename relativeToVRT="0">{path}</SourceFilename><SourceBand>1</SourceBand></SimpleSource>'
        "</VRTRasterBand></VRTDataset>"
    )
    footprint = gpd.GeoDataFrame({"building_id": ["b"]}, geometry=[box(2, 2, 8, 8)], crs=CRS)
    assert zonal_heights(footprint, [vrt])["height"].iloc[0] == pytest.approx(8.0)


# --- assessment: settings compared over the same buildings, bounds read against their own column ----------------

def _rdd_run(base: Path, succeeded=("D1",), query_method="rdd"):
    """Ten buildings, four with trees. The rdd join writes rows for those four only."""
    db = base / "database"
    db.mkdir(parents=True)
    (base / "T3").mkdir()
    ids = [f"b{i}" for i in range(10)]
    pd.DataFrame({"building_id": ids[:4], "tree_count_50m": [5] * 4}).to_csv(base / "T3" / "T3_D1_50m.csv", index=False)
    pd.DataFrame({"building_id": ids[:4], "tree_count_50m": [5] * 4}).to_parquet(db / "T3_50m.parquet")
    (base / "T3" / "_manifest_50m.json").write_text(json.dumps({
        "process": "T3", "geo_level": "District", "query_method": query_method, "buffer": 50,
        "attempted": list(succeeded), "succeeded": list(succeeded), "failed": [],
    }))
    frame = pd.DataFrame({"building_id": ids, "District": "D1", "tree_count_30m": [5] * 4 + [0] * 6})
    return frame, db


def test_a_second_t3_buffer_counts_the_buildings_the_sparse_join_left_out(tmp_path):
    from verdance.assess.sensitivity import sensitivity
    from verdance.cli import _enrich_assessment_settings

    frame, db = _rdd_run(tmp_path)
    rows = {r["column"]: r for r in sensitivity(_enrich_assessment_settings(frame, db))["per_criterion"]["3"]}
    assert rows["tree_count_30m"]["pass_rate"] == pytest.approx(40.0)
    assert rows["tree_count_50m"]["evaluated"] == 10
    assert rows["tree_count_50m"]["pass_rate"] == pytest.approx(40.0), "was 100 %: only buildings with trees were counted"


def test_a_sparse_setting_that_cannot_be_completed_is_left_out(tmp_path):
    from verdance.cli import _enrich_assessment_settings

    frame, db = _rdd_run(tmp_path, query_method="mixed")
    assert "tree_count_50m" not in _enrich_assessment_settings(frame, db).columns


def test_a_region_the_sparse_run_did_not_finish_stays_unknown(tmp_path):
    from verdance.cli import _enrich_assessment_settings

    frame, db = _rdd_run(tmp_path)
    frame.loc[9, "District"] = "D2"
    out = _enrich_assessment_settings(frame, db).set_index("building_id")["tree_count_50m"]
    assert out["b8"] == 0 and pd.isna(out["b9"])


def test_coverage_bounds_are_read_only_against_the_column_they_describe():
    """The unit is 10-90 % canopy; the building's own buffer was fully measured at 50 and 12 %."""
    from verdance.assess.sensitivity import flag_under, sensitivity

    frame = pd.DataFrame({
        "tree_count_50m": [5, 5], "distance_euclidean": [100.0, 100.0],
        "canopy_cover": [40.0, 40.0], "canopy_cover_min": [10.0, 10.0], "canopy_cover_max": [90.0, 90.0],
        "building_canopy_cover_100m": [50.0, 12.0],
    })
    assert flag_under(frame, "30", "canopy_cover", bounds_column="canopy_cover").isna().all()
    assert flag_under(frame, "30", "building_canopy_cover_100m", bounds_column="canopy_cover").tolist() == [True, False]
    rows = {r["column"]: r for r in sensitivity(frame, bounds_column="canopy_cover")["per_criterion"]["30"]}
    assert rows["canopy_cover"]["evaluated"] == 0
    assert rows["building_canopy_cover_100m"]["evaluated"] == 2


def test_the_report_names_the_column_the_rule_was_read_from():
    from verdance.assess.report import assess_run

    frame = pd.DataFrame({
        "building_id": ["a", "b"], "meets_30": [pd.NA, pd.NA],
        "canopy_cover": [40.0, 40.0], "canopy_cover_min": [10.0, 10.0], "canopy_cover_max": [90.0, 90.0],
        "building_canopy_cover_100m": [50.0, 12.0],
    })
    report = assess_run(frame, frame.iloc[:0], value_columns={"meets_30": "canopy_cover"})
    rows = {r["column"]: r for r in report["sensitivity"]["per_criterion"]["30"]}
    assert (rows["canopy_cover"]["evaluated"], rows["building_canopy_cover_100m"]["evaluated"]) == (0, 2)


# --- T30_buildings: the declared raster product reaches the calculation -----------------------------------------

@pytest.mark.parametrize("product, fraction_max, nodata, fill, expected", [
    ("mask", 100.0, 255, 1, 50.0),       # 1 = canopy; read as metres it is below the 3 m threshold
    ("fraction", 100.0, 255, 40, 20.0),  # 40 % cover; read as metres it is a 40 m tree
])
def test_t30_buildings_reads_the_canopy_product_the_config_declares(
    sedona, tmp_path, product, fraction_max, nodata, fill, expected,
):
    from verdance.config.schema import ColumnMapping, DataPaths, OutputPaths, VerdanceConfig
    from verdance.t30_buildings import process_geo_code

    data = np.zeros((8, 8), dtype=np.uint8)
    data[:, :4] = fill
    data[:4, :] = 255  # half the tile unobserved, by a value the file does not declare
    chm = tmp_path / "chm"
    chm.mkdir()
    with rasterio.open(
        chm / "c.tif", "w", driver="GTiff", height=8, width=8, count=1, dtype="uint8", crs=CRS,
        transform=Affine(1, 0, 0, 0, -1, 8),
    ) as dst:
        dst.write(data, 1)
    cfg = VerdanceConfig(
        study_area_name="t", crs=CRS,
        data=DataPaths(
            census_boundaries="unused", chm_tiles_dir=str(chm), canopy_product=product,
            canopy_fraction_max=fraction_max, canopy_nodata=nodata,
        ),
        columns=ColumnMapping(geo_levels=["d", "u"]), output=OutputPaths(base_dir=str(tmp_path / "out")),
    )
    views = {
        "boundaries": gpd.GeoDataFrame({"d": ["D"], "u": ["U"]}, geometry=[box(0, 0, 8, 8)], crs=CRS),
        "buildings": gpd.GeoDataFrame({"building_id": ["b"]}, geometry=[box(0.1, 0.1, 7.9, 7.9)], crs=CRS),
        "boundaries_buildings_overlay": pd.DataFrame({"building_id": ["b"], "d": ["D"], "u": ["U"]}),
    }
    for name, frame in views.items():
        sedona.createDataFrame(frame).createOrReplaceTempView(name)
    try:
        out = process_geo_code(sedona, "d", "D", cfg, tmp_path / "t30b", buffer=0)
    finally:
        for name in views:
            sedona.catalog.dropTempView(name)
    assert out is not None
    assert out.loc[0, "canopy_cover"] == pytest.approx(expected)
    assert out.loc[0, "observed_area_m2"] == pytest.approx(32.0)
