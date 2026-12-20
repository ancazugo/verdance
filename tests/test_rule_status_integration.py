"""Merge's rule flags, end to end, against what the run actually measured.

These exercise `compute_compliance` with real manifests on disk, which is where
the per-criterion status columns are produced and where two earlier versions of
this work looked correct in isolation and wrong in the pipeline.
"""

import pandas as pd
import pytest

pyspark = pytest.importorskip("pyspark")

from verdance.merge import compute_compliance
from verdance.utils.manifest import FAILED, MEASURED, write_run_manifest
from verdance.utils.run_status import region_output_path


def _view(spark, name, df):
    spark.createDataFrame(df).createOrReplaceTempView(name)


def _cfg(tmp_path, geo_levels):
    from verdance.config.schema import ColumnMapping, DataPaths, OutputPaths, VerdanceConfig

    (tmp_path / "database").mkdir(exist_ok=True)
    return VerdanceConfig(study_area_name="t", crs="EPSG:32632", data=DataPaths("b", "p", "a", "r", "c"),
                          columns=ColumnMapping(geo_levels=geo_levels), output=OutputPaths(str(tmp_path)))


def _run(base, process, *, geo_level, succeeded=(), failed=(), query_method=None):
    directory = base / process
    directory.mkdir(parents=True, exist_ok=True)
    extra = {"geo_level": geo_level}
    if query_method is not None:
        extra["query_method"] = query_method
    write_run_manifest(
        directory, process,
        attempted=list(succeeded) + list(failed), succeeded=list(succeeded), failed=list(failed), extra=extra,
    )
    for code in succeeded:
        region_output_path(directory, process, code).write_text("building_id,value\n1,1\n")


def test_a_failed_t300_region_is_unknown_not_a_failure(spark, tmp_path):
    """The regression this round exists to fix.

    `null_distance_fails` turns a null park distance into `meets_300 = False`,
    on the reasoning that T300 searched at least 300 m and found nothing. That
    holds only where T300 searched. Once the row set came from the overlay,
    buildings in a region T300 *failed* on arrived with a null distance too and
    were published as `meets_300 = False` — a district T300 crashed on reported
    0 % compliance rather than "not measured".
    """
    _view(spark, "t3_300", pd.DataFrame({
        "building_id": ["a", "b"], "tree_count_50m": [5, 5],
        "distance_euclidean": [100.0, None],  # b is in the region T300 failed on
    }))
    _view(spark, "boundaries_buildings_overlay", pd.DataFrame({
        "building_id": ["a", "b"], "unit": ["U", "V"],
    }))
    _view(spark, "t30", pd.DataFrame({"unit": ["U", "V"], "canopy_cover": [40.0, 40.0]}))
    _run(tmp_path, "T300", geo_level="unit", succeeded=["U"], failed=["V"])

    compute_compliance(spark, _cfg(tmp_path, ["unit"]), "unit", "unit", [50], [], rule_t3_buffer=50)
    out = pd.read_parquet(tmp_path / "database" / "T3_30_300_buildings.parquet").set_index("building_id")

    assert out.loc["a", "t300_status"] == MEASURED
    assert bool(out.loc["a", "meets_300"]) and bool(out.loc["a", "meets_3_30_300"])
    assert out.loc["b", "t300_status"] == FAILED
    assert pd.isna(out.loc["b", "meets_300"]), "a region T300 failed on is unknown, not a failure"
    assert pd.isna(out.loc["b", "meets_3_30_300"])


def test_a_measured_building_keeps_its_flag_without_a_manifest(spark, tmp_path):
    """Masking by status alone was too broad.

    A run from before manifests existed records nothing, so every region reads
    `incomplete` — but a building with a 100 m distance still meets the 300,
    because the flag follows from the value and the value is there.
    """
    _view(spark, "t3_300", pd.DataFrame({
        "building_id": ["a"], "tree_count_50m": [5], "distance_euclidean": [100.0],
    }))
    _view(spark, "boundaries_buildings_overlay", pd.DataFrame({"building_id": ["a"], "unit": ["U"]}))
    _view(spark, "t30", pd.DataFrame({"unit": ["U"], "canopy_cover": [40.0]}))

    compute_compliance(spark, _cfg(tmp_path, ["unit"]), "unit", "unit", [50], [], rule_t3_buffer=50)
    out = pd.read_parquet(tmp_path / "database" / "T3_30_300_buildings.parquet").set_index("building_id")

    assert bool(out.loc["a", "meets_300"]) and bool(out.loc["a", "meets_3_30_300"])


def test_status_works_when_a_module_ran_at_a_coarser_level(spark, tmp_path):
    """T3/T300 per region, Merge per unit: the coarser column must survive.

    `compute_compliance` used to select only [geo_level, sub_geo_level], so the
    column `attach_criterion_status` needs to look a module's codes up by was
    dropped before it ran, and every building in the city read `incomplete` —
    in exactly the configuration the status columns were built for.
    """
    _view(spark, "t3_300", pd.DataFrame({
        "building_id": ["a"], "tree_count_50m": [5], "distance_euclidean": [100.0],
    }))
    _view(spark, "boundaries_buildings_overlay", pd.DataFrame({
        "building_id": ["a"], "region": ["R1"], "unit": ["U"],
    }))
    _view(spark, "t30", pd.DataFrame({"unit": ["U"], "canopy_cover": [40.0]}))
    _run(tmp_path, "T300", geo_level="region", succeeded=["R1"])

    compute_compliance(spark, _cfg(tmp_path, ["region", "unit"]), "unit", "unit", [50], [], rule_t3_buffer=50)
    out = pd.read_parquet(tmp_path / "database" / "T3_30_300_buildings.parquet").set_index("building_id")

    assert out.loc["a", "t300_status"] == MEASURED, "T300's region-level codes must still be resolvable"
