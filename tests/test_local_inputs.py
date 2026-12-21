"""Plan item 6, bullets 2 and 3: what a local file says it holds, and where it is.

A tree inventory is a file somebody else made. Which layer holds the crowns, what
unit the heights are in, and which CRS the coordinates are in are all things the
file may not say — and every wrong answer produces a run that finishes and
publishes numbers. The checks here are the ones whose absence is invisible:

- the first layer of a survey GeoPackage is as likely to be the trunks, the
  hedges or a metadata table as the crowns;
- a survey in feet read as metres makes every crown three times too tall;
- unreferenced coordinates labelled with the study's CRS put every tree
  somewhere plausible and wrong;
- a CRS made for another continent measures the rule's 300 m and 30 % on a
  stretched ruler.
"""


import pytest

gpd = pytest.importorskip("geopandas")
from shapely.geometry import LineString, Point, box

from verdance.config.schema import ColumnMapping, DataPaths, OutputPaths, VerdanceConfig
from verdance.utils.data_processing import convert_tree_units, load_trees_gdf, read_tree_file
from verdance.validation import (
    PROJECTION_TOLERANCE_PCT,
    check_park_access_references,
    check_projection,
    check_tree_inventory,
    projection_distortion,
)

CRS = "EPSG:27700"


def _cfg(tmp_path, **data) -> VerdanceConfig:
    crs = data.pop("crs", CRS)
    columns = data.pop("columns", {})
    return VerdanceConfig(
        study_area_name="t", crs=crs,
        data=DataPaths(**data),
        columns=ColumnMapping(building_id="id", geo_levels=["unit"], **columns),
        output=OutputPaths(str(tmp_path)),
    )


def _crowns(crs=CRS, height=12.0, area=20.0):
    return gpd.GeoDataFrame(
        {"treeID": [1, 2], "height": [height, height], "area": [area, area],
         "geometry": [box(0, 0, 4, 4), box(10, 10, 14, 14)]},
        crs=crs,
    )


def _boundary(tmp_path, name="units.gpkg", bounds=(0, 0, 100, 100)):
    path = tmp_path / name
    gpd.GeoDataFrame({"unit": ["A"], "geometry": [box(*bounds)]}, crs=CRS).to_file(
        path, driver="GPKG", layer="units"
    )
    return path


# ------------------------------------------------------------- the right layer

def _two_layer_file(tmp_path):
    """A survey GeoPackage whose first layer is not the crowns."""
    path = tmp_path / "survey.gpkg"
    gpd.GeoDataFrame(
        {"id": [1], "geometry": [Point(1, 1)]}, crs=CRS,
    ).to_file(path, driver="GPKG", layer="asurvey_points")
    _crowns().to_file(path, driver="GPKG", layer="crowns")
    return path


def test_the_configured_layer_is_the_one_read(tmp_path):
    path = _two_layer_file(tmp_path)
    cfg = _cfg(tmp_path, trees_dir=str(path), columns={"tree_layer": "crowns"})

    read = read_tree_file(path, cfg)
    assert set(read.geom_type) == {"Polygon"}, "the crowns, not the survey points"
    assert len(read) == 2


def test_a_file_whose_layers_do_not_include_the_configured_one_is_refused(tmp_path):
    """Reading the first layer instead would measure whatever is at the top of the file."""
    path = _two_layer_file(tmp_path)
    cfg = _cfg(tmp_path, trees_dir=str(path), columns={"tree_layer": "trees"})

    with pytest.raises(ValueError, match="none is named 'trees'"):
        read_tree_file(path, cfg)


def test_the_old_first_layer_behaviour_can_be_asked_for(tmp_path):
    path = _two_layer_file(tmp_path)
    cfg = _cfg(tmp_path, trees_dir=str(path), trees_layer_required=False, columns={"tree_layer": "trees"})

    assert set(read_tree_file(path, cfg).geom_type) == {"Point"}


def test_a_single_layer_file_is_read_whatever_the_layer_is_called(tmp_path):
    """Nothing to choose between, so the configured name is not imposed."""
    path = tmp_path / "crowns.gpkg"
    _crowns().to_file(path, driver="GPKG", layer="vom_crowns_2023")
    cfg = _cfg(tmp_path, trees_dir=str(path))

    assert len(read_tree_file(path, cfg)) == 2


def test_the_validator_names_the_layers_it_found(tmp_path):
    cfg = _cfg(tmp_path, trees_dir=str(_two_layer_file(tmp_path)),
               census_boundaries=str(_boundary(tmp_path)), columns={"tree_layer": "trees"})

    findings = check_tree_inventory(cfg)
    assert any(level == "error" and "crowns" in message for level, message in findings)


# -------------------------------------------------------------------- the units

def test_a_survey_in_feet_is_converted_to_metres(tmp_path):
    """60 ft is 18.3 m, and 400 sq ft is 37.2 m² — not 60 and 400."""
    cfg = _cfg(tmp_path, tree_units="ft")
    out = convert_tree_units(
        _crowns().rename(columns={"height": "tree_height", "area": "tree_area"}), cfg
    )

    assert out["tree_height"].iloc[0] == pytest.approx(12 * 0.3048)
    assert out["tree_area"].iloc[0] == pytest.approx(20 * 0.3048**2)


def test_metres_are_left_exactly_alone(tmp_path):
    cfg = _cfg(tmp_path)
    frame = _crowns().rename(columns={"height": "tree_height", "area": "tree_area"})
    out = convert_tree_units(frame, cfg)

    assert out["tree_height"].tolist() == frame["tree_height"].tolist()
    assert out is frame, "no copy where there is nothing to convert"


def test_the_conversion_happens_on_read(tmp_path):
    path = tmp_path / "crowns.gpkg"
    _crowns(height=60.0).to_file(path, driver="GPKG", layer="crowns")
    cfg = _cfg(tmp_path, trees_dir=str(path), tree_units="ft")

    out = load_trees_gdf(path, _crowns(), cfg)
    assert out["tree_height"].iloc[0] == pytest.approx(60 * 0.3048)


def test_an_unknown_unit_is_refused(tmp_path):
    from verdance import load_config

    path = tmp_path / "c.yaml"
    path.write_text(
        "study_area_name: t\ncrs: EPSG:27700\n"
        "data: {census_boundaries: b.gpkg, tree_units: cubits}\n"
        "columns: {geo_levels: [unit]}\n"
        f"output: {{base_dir: {tmp_path}}}\n"
    )
    with pytest.raises(ValueError, match="data.tree_units must be one of"):
        load_config(path)


# ---------------------------------------------------------------------- the CRS

def test_unreferenced_coordinates_need_a_declared_crs(tmp_path):
    path = tmp_path / "crowns.parquet"
    _crowns().set_crs(None, allow_override=True).to_parquet(path)
    cfg = _cfg(tmp_path, trees_dir=str(path))

    with pytest.raises(ValueError, match="has no CRS"):
        load_trees_gdf(path, _crowns(), cfg)


def test_a_declared_source_crs_is_used_and_reprojected(tmp_path):
    """Declared as UTM 30N, the crowns land far from where EPSG:27700 would put them."""
    path = tmp_path / "crowns.parquet"
    _crowns().set_crs(None, allow_override=True).to_parquet(path)
    cfg = _cfg(tmp_path, trees_dir=str(path), trees_crs="EPSG:32630")

    out = load_trees_gdf(path, _crowns(), cfg)
    assert out.crs.to_string() == CRS
    assert abs(out.total_bounds[0]) > 100_000, "reprojected from the declared CRS, not relabelled"


def test_the_validator_reports_an_undeclared_crs(tmp_path):
    path = tmp_path / "crowns.parquet"
    _crowns().set_crs(None, allow_override=True).to_parquet(path)
    cfg = _cfg(tmp_path, trees_dir=str(path), census_boundaries=str(_boundary(tmp_path)))

    assert any(level == "error" and "no CRS" in m for level, m in check_tree_inventory(cfg))


def test_a_tree_layer_that_misses_the_city_is_an_error(tmp_path):
    path = tmp_path / "crowns.gpkg"
    gpd.GeoDataFrame({"treeID": [1], "height": [10.0], "area": [20.0],
                      "geometry": [box(500_000, 500_000, 500_004, 500_004)]}, crs=CRS).to_file(
        path, driver="GPKG", layer="crowns")
    cfg = _cfg(tmp_path, trees_dir=str(path), census_boundaries=str(_boundary(tmp_path)))

    assert any(level == "error" and "does not overlap" in m for level, m in check_tree_inventory(cfg))


def test_a_tree_layer_over_the_city_passes(tmp_path):
    path = tmp_path / "crowns.gpkg"
    _crowns().to_file(path, driver="GPKG", layer="crowns")
    cfg = _cfg(tmp_path, trees_dir=str(path), census_boundaries=str(_boundary(tmp_path)))

    assert [m for level, m in check_tree_inventory(cfg) if level == "error"] == []


def test_line_geometry_is_not_a_tree_inventory(tmp_path):
    path = tmp_path / "hedges.gpkg"
    gpd.GeoDataFrame({"treeID": [1], "height": [3.0], "area": [10.0],
                      "geometry": [LineString([(0, 0), (10, 10)])]}, crs=CRS).to_file(
        path, driver="GPKG", layer="crowns")
    cfg = _cfg(tmp_path, trees_dir=str(path), census_boundaries=str(_boundary(tmp_path)))

    assert any("LineString" in m for level, m in check_tree_inventory(cfg) if level == "error")


# --------------------------------------------------------- entrances and parks

def _park_layers(tmp_path, refs, ids):
    sites = tmp_path / "parks.gpkg"
    access = tmp_path / "gates.gpkg"
    gpd.GeoDataFrame({"id": ids, "geometry": [box(0, 0, 50, 50)] * len(ids)}, crs=CRS).to_file(
        sites, driver="GPKG")
    gpd.GeoDataFrame({"park_ref": refs, "geometry": [Point(0, 25)] * len(refs)}, crs=CRS).to_file(
        access, driver="GPKG")
    return sites, access


def test_entrances_that_reference_no_park_are_an_error(tmp_path):
    """Every entrance would be filtered out and T300 would fall back to interior points."""
    sites, access = _park_layers(tmp_path, refs=["PARK-9"], ids=["P1"])
    cfg = _cfg(tmp_path, parks_sites=str(sites), parks_access=str(access),
               columns={"park_access_ref_col": "park_ref", "park_id": "id"})

    assert any(level == "error" and "references a park id" in m
               for level, m in check_park_access_references(cfg))


def test_entrances_that_resolve_are_quiet(tmp_path):
    sites, access = _park_layers(tmp_path, refs=["P1"], ids=["P1", "P2"])
    cfg = _cfg(tmp_path, parks_sites=str(sites), parks_access=str(access),
               columns={"park_access_ref_col": "park_ref", "park_id": "id"})

    assert check_park_access_references(cfg) == []


def test_some_unmatched_references_are_a_warning(tmp_path):
    sites, access = _park_layers(tmp_path, refs=["P1", "P9"], ids=["P1"])
    cfg = _cfg(tmp_path, parks_sites=str(sites), parks_access=str(access),
               columns={"park_access_ref_col": "park_ref", "park_id": "id"})

    findings = check_park_access_references(cfg)
    assert findings and all(level == "warning" for level, _ in findings)


# ------------------------------------------------------------- the projection

@pytest.mark.parametrize("crs,lon,lat", [
    ("EPSG:32631", 0.12, 52.2),      # Cambridge in its own UTM zone
    ("EPSG:27700", 0.12, 52.2),      # Cambridge on the national grid
    ("EPSG:32618", -74.08, 4.7),     # Bogota in its own zone
    ("EPSG:32633", 18.95, 69.65),    # a high-latitude city in its own zone
])
def test_a_local_projection_measures_a_kilometre_as_a_kilometre(crs, lon, lat):
    d = projection_distortion(crs, lon, lat)
    assert max(abs(d["east"]), abs(d["north"]), abs(d["area"])) < PROJECTION_TOLERANCE_PCT


def test_the_wrong_zone_is_measurably_wrong():
    """Fiji measured in a European UTM zone: every kilometre short, every area small."""
    d = projection_distortion("EPSG:32632", 178.4, -18.1)
    assert abs(d["east"]) > 1.0 and abs(d["area"]) > 2.0


def test_web_mercator_is_measurably_wrong_too():
    d = projection_distortion("EPSG:3857", -74.08, 4.7)
    assert abs(d["north"]) > PROJECTION_TOLERANCE_PCT


def test_the_validator_warns_about_a_projection_from_elsewhere(tmp_path):
    path = tmp_path / "fiji.gpkg"
    gpd.GeoDataFrame({"unit": ["A"], "geometry": [box(178.4, -18.2, 178.5, -18.1)]},
                     crs="EPSG:4326").to_file(path, driver="GPKG")
    cfg = _cfg(tmp_path, census_boundaries=str(path), crs="EPSG:32632")

    findings = check_projection(cfg)
    assert findings and "stretched ruler" in findings[0][1]


def test_the_validator_is_quiet_about_the_right_projection(tmp_path):
    path = tmp_path / "fiji.gpkg"
    gpd.GeoDataFrame({"unit": ["A"], "geometry": [box(178.4, -18.2, 178.5, -18.1)]},
                     crs="EPSG:4326").to_file(path, driver="GPKG")
    cfg = _cfg(tmp_path, census_boundaries=str(path), crs="EPSG:32760")

    assert check_projection(cfg) == []


# --------------------------------------------------- the antimeridian, end to end

def test_the_two_halves_of_a_pacific_boundary_select_the_same_tiles_as_the_whole():
    """The plan's acceptance: splitting the query must change nothing but the query."""
    from verdance.optional.chm_sources import quadkeys_for_bounds
    from verdance.utils.geo import antimeridian_total_bounds

    pacific = gpd.GeoDataFrame(
        {"geometry": [box(179.9, -18.2, 180.0, -18.1), box(-180.0, -18.2, -179.9, -18.1)]},
        crs="EPSG:4326",
    )
    west, south, east, north = antimeridian_total_bounds(pacific)
    assert west > east, "a dateline extent is written west > east (RFC 7946 s. 5.2)"

    whole = quadkeys_for_bounds(west, south, east, north, zoom=9)
    halves = sorted(set(
        quadkeys_for_bounds(west, south, 180.0, north, zoom=9)
        + quadkeys_for_bounds(-180.0, south, east, north, zoom=9)
    ))
    assert sorted(whole) == halves
    assert len(whole) == 2, f"two tiles either side of the line, got {whole}"
