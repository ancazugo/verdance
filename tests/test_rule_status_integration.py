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


def _run(base, process, *, geo_level, succeeded=(), failed=(), query_method=None, buffer=None):
    directory = base / process
    directory.mkdir(parents=True, exist_ok=True)
    extra = {"geo_level": geo_level}
    if query_method is not None:
        extra["query_method"] = query_method
    if buffer is not None:
        extra["buffer"] = buffer
    write_run_manifest(
        directory, process,
        attempted=list(succeeded) + list(failed), succeeded=list(succeeded), failed=list(failed), extra=extra,
    )
    for code in succeeded:
        region_output_path(directory, process, code, buffer).write_text("building_id,value\n1,1\n")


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


def test_a_superseded_measurement_does_not_publish_a_flag(spark, tmp_path):
    """A value can be present and still not be one the run stands behind.

    Modules write their per-region CSV only on success, and the manifest moves a
    region out of `succeeded` when a retry fails it — so a region that succeeded
    once and failed later keeps the earlier CSV on disk, which the merge
    consolidates. The building then carries a real number measured under a
    configuration the run has since superseded, beside a status saying the
    latest attempt failed. "The flag follows from the value" does not reach
    that case: the value is from a run that no longer stands.
    """
    _view(spark, "t3_300", pd.DataFrame({
        "building_id": ["a", "b"], "tree_count_50m": [5, 5],
        "distance_euclidean": [100.0, 100.0],  # b's distance is left over from an earlier run
    }))
    _view(spark, "boundaries_buildings_overlay", pd.DataFrame({
        "building_id": ["a", "b"], "unit": ["U", "V"],
    }))
    _view(spark, "t30", pd.DataFrame({"unit": ["U", "V"], "canopy_cover": [40.0, 40.0]}))
    _run(tmp_path, "T300", geo_level="unit", succeeded=["U"], failed=["V"])

    compute_compliance(spark, _cfg(tmp_path, ["unit"]), "unit", "unit", [50], [], rule_t3_buffer=50)
    out = pd.read_parquet(tmp_path / "database" / "T3_30_300_buildings.parquet").set_index("building_id")

    assert bool(out.loc["a", "meets_300"]), "the region that did finish is unaffected"
    assert out.loc["b", "t300_status"] == FAILED
    assert pd.isna(out.loc["b", "meets_300"]), "a failed region publishes no pass or fail, value or no value"
    assert pd.isna(out.loc["b", "meets_3_30_300"])


def test_a_failed_t3_region_does_not_publish_meets_3(spark, tmp_path):
    """The same reasoning, for the criterion whose value is a count."""
    _view(spark, "t3_300", pd.DataFrame({
        "building_id": ["a", "b"], "tree_count_50m": [5, 1],
        "distance_euclidean": [100.0, 100.0],
    }))
    _view(spark, "boundaries_buildings_overlay", pd.DataFrame({
        "building_id": ["a", "b"], "unit": ["U", "V"],
    }))
    _view(spark, "t30", pd.DataFrame({"unit": ["U", "V"], "canopy_cover": [40.0, 40.0]}))
    _run(tmp_path, "T3", geo_level="unit", succeeded=["U"], failed=["V"], query_method="sql", buffer=50)
    _run(tmp_path, "T300", geo_level="unit", succeeded=["U", "V"])

    compute_compliance(spark, _cfg(tmp_path, ["unit"]), "unit", "unit", [50], [], rule_t3_buffer=50)
    out = pd.read_parquet(tmp_path / "database" / "T3_30_300_buildings.parquet").set_index("building_id")

    assert bool(out.loc["a", "meets_3"]), "the region that did finish is unaffected"
    assert pd.isna(out.loc["b", "meets_3"]), "1 tree is not a measured failure if T3 failed on that region"
    assert pd.isna(out.loc["b", "meets_3_30_300"])


def test_a_failed_t3_does_not_wipe_the_visibility_flag(spark, tmp_path):
    """Masking the per-metric flags by prefix masked the wrong module's.

    `meets_3_` matched `meets_3_visibility` as readily as `meets_3_proximity`,
    so a district T3 failed on had its Visibility flag wiped too: a measurement
    from a module that succeeded, destroyed by another module's failure. That
    is the inversion of what the masking is for, and the 506 tests before this
    one never put both metrics in the frame at once.
    """
    _view(spark, "t3_300", pd.DataFrame({
        "building_id": ["a", "b"], "tree_count_50m": [5, 1],
        "distance_euclidean": [100.0, 100.0],
    }))
    _view(spark, "boundaries_buildings_overlay", pd.DataFrame({
        "building_id": ["a", "b"], "unit": ["U", "V"],
    }))
    _view(spark, "t30", pd.DataFrame({"unit": ["U", "V"], "canopy_cover": [40.0, 40.0]}))
    _view(spark, "visibility_50m", pd.DataFrame({
        "building_id": ["a", "b"], "visible_trees": [7, 7], "candidate_trees": [9, 9],
    }))
    _run(tmp_path, "T3", geo_level="unit", succeeded=["U"], failed=["V"], query_method="sql", buffer=50)
    _run(tmp_path, "T300", geo_level="unit", succeeded=["U", "V"])
    _run(tmp_path, "Visibility", geo_level="unit", succeeded=["U", "V"], buffer=50)

    compute_compliance(
        spark, _cfg(tmp_path, ["unit"]), "unit", "unit", [50], [], rule_t3_buffer=50,
        rule_t3_metric="proximity", visibility_buffers=[50],
    )
    out = pd.read_parquet(tmp_path / "database" / "T3_30_300_buildings.parquet").set_index("building_id")

    assert pd.isna(out.loc["b", "meets_3_proximity"]), "T3 failed on V, so its own count publishes no flag"
    assert bool(out.loc["b", "meets_3_visibility"]), "Visibility succeeded on V and is not T3's to wipe"
    assert bool(out.loc["b", "meets_3_30_300_visibility"])


def test_a_failed_visibility_does_not_wipe_the_proximity_flag(spark, tmp_path):
    """The same masking, with the rule metric the other way round.

    `mask_flags_by_status` picks the one flag to mask from `source.process`:
    `"Visibility" -> visibility, else proximity`. The proximity direction was
    covered; this is the mirror, where Visibility is the rule metric and the
    module that failed, and T3's own count must survive it. Without the
    `source.process` check both directions wipe both flags.
    """
    _view(spark, "t3_300", pd.DataFrame({
        "building_id": ["a", "b"], "tree_count_50m": [5, 5],
        "distance_euclidean": [100.0, 100.0],
    }))
    _view(spark, "boundaries_buildings_overlay", pd.DataFrame({
        "building_id": ["a", "b"], "unit": ["U", "V"],
    }))
    _view(spark, "t30", pd.DataFrame({"unit": ["U", "V"], "canopy_cover": [40.0, 40.0]}))
    _view(spark, "visibility_50m", pd.DataFrame({
        "building_id": ["a", "b"], "visible_trees": [7, 7], "candidate_trees": [9, 9],
    }))
    _run(tmp_path, "T3", geo_level="unit", succeeded=["U", "V"], query_method="sql", buffer=50)
    _run(tmp_path, "T300", geo_level="unit", succeeded=["U", "V"])
    _run(tmp_path, "Visibility", geo_level="unit", succeeded=["U"], failed=["V"], buffer=50)

    compute_compliance(
        spark, _cfg(tmp_path, ["unit"]), "unit", "unit", [50], [], rule_t3_buffer=50,
        rule_t3_metric="visibility", visibility_buffers=[50],
    )
    out = pd.read_parquet(tmp_path / "database" / "T3_30_300_buildings.parquet").set_index("building_id")

    assert pd.isna(out.loc["b", "meets_3_visibility"]), "Visibility failed on V, so it publishes no flag"
    assert bool(out.loc["b", "meets_3_proximity"]), "T3 succeeded on V and is not Visibility's to wipe"
    assert pd.isna(out.loc["b", "meets_3_30_300_visibility"])
    assert bool(out.loc["b", "meets_3_30_300_proximity"])


def test_a_partly_observed_unit_cannot_decide_the_30_in_the_pipeline(spark, tmp_path):
    """The wiring, not the arithmetic.

    `evaluate_rule` and `mark_partial_canopy` can both be right in isolation
    while `compute_compliance` never selects the bounds out of the T30 table —
    which is how an earlier round of this work passed its unit tests and
    published a pass rate that ignored them.
    """
    _view(spark, "t3_300", pd.DataFrame({
        "building_id": ["a", "b"], "tree_count_50m": [5, 5], "distance_euclidean": [100.0, 100.0],
    }))
    _view(spark, "boundaries_buildings_overlay", pd.DataFrame({
        "building_id": ["a", "b"], "unit": ["U", "V"],
    }))
    # U was a fifth observed with canopy over half of it; V was observed whole
    _view(spark, "t30", pd.DataFrame({
        "unit": ["U", "V"], "canopy_cover": [50.0, 40.0],
        "canopy_area_m2": [1000.0, 4000.0], "canopy_modelled_m2": [0.0, 0.0],
        "observed_area_m2": [2000.0, 10000.0], "eligible_area_m2": [10000.0, 10000.0],
        "total_pixels": [2000, 10000],
    }))
    _run(tmp_path, "T30", geo_level="unit", succeeded=["U", "V"])

    compute_compliance(spark, _cfg(tmp_path, ["unit"]), "unit", "unit", [50], [], rule_t3_buffer=50)
    out = pd.read_parquet(tmp_path / "database" / "T3_30_300_buildings.parquet").set_index("building_id")

    assert pd.isna(out.loc["a", "meets_30"]), "a unit a fifth observed cannot settle the 30 %"
    assert out.loc["a", "t30_status"] == "incomplete"
    assert "between 10.0% and 90.0%" in out.loc["a", "t30_evidence"]
    assert pd.isna(out.loc["a", "meets_3_30_300"])
    # the fully observed unit is unaffected: 40 % passes, as it always did
    assert bool(out.loc["b", "meets_30"]) and out.loc["b", "t30_status"] == MEASURED


def test_the_compliance_parquet_records_what_the_canopy_was_measured_from(spark, tmp_path):
    import json

    import pyarrow.parquet as pq

    _view(spark, "t3_300", pd.DataFrame({
        "building_id": ["a"], "tree_count_50m": [5], "distance_euclidean": [100.0],
    }))
    _view(spark, "boundaries_buildings_overlay", pd.DataFrame({"building_id": ["a"], "unit": ["U"]}))
    _view(spark, "t30", pd.DataFrame({"unit": ["U"], "canopy_cover": [40.0]}))
    cfg = _cfg(tmp_path, ["unit"])
    cfg.data.meta_chm = "v2"
    _run(tmp_path, "T30", geo_level="unit", succeeded=["U"])

    compute_compliance(spark, cfg, "unit", "unit", [50], [], rule_t3_buffer=50)
    meta = pq.read_schema(tmp_path / "database" / "T3_30_300_buildings.parquet").metadata
    record = json.loads(meta[b"verdance_canopy"])

    assert record["source"] == "meta_chm" and record["release"] == "v2"
    assert record["neighbourhood"] == {"definition": "census unit", "level": "unit"}
