"""Which absent measurements may be read as a zero, read from the manifests on disk.

`zero_fill_licences` and `tree_count_licence` decide this, and both used to
take the manifest's word for it. The manifest says what a run did; the CSV on
disk says whether its result is still there. An output that was deleted or
truncated after the run leaves the manifest saying `succeeded` while
`attach_criterion_status`, which does look, stamps the same rows `incomplete` —
so one output both measured a region at zero and reported the measurement
missing.
"""

from pathlib import Path

import pandas as pd
import pytest

pyspark = pytest.importorskip("pyspark")

from verdance.merge import merge_t3_and_t300, tree_count_licence, zero_fill_licences
from verdance.utils.manifest import write_run_manifest
from verdance.utils.run_status import region_output_path


def _run(base: Path, process: str, *, geo_level, succeeded=(), failed=(), buffer=None,
         query_method=None, write_outputs=True, subdir=None) -> Path:
    # `subdir` for DGGS mode, where the process is still "Tree_count" but its
    # directory (and so its CSV names) carry the grid suffix.
    directory = base / (subdir or process)
    directory.mkdir(parents=True, exist_ok=True)
    extra = {"geo_level": geo_level}
    if buffer is not None:
        extra["buffer"] = buffer
    if query_method is not None:
        extra["query_method"] = query_method
    write_run_manifest(
        directory, process,
        attempted=list(succeeded) + list(failed), succeeded=list(succeeded), failed=list(failed), extra=extra,
    )
    if write_outputs:
        for code in succeeded:
            region_output_path(directory, process, code, buffer).write_text("building_id,tree_count\n1,1\n")
    return directory


def test_a_region_whose_output_has_gone_is_not_licensed(tmp_path):
    """The manifest's word is not enough: without the CSV there is nothing to
    have measured a zero, and `attach_criterion_status` says so on the same
    rows."""
    _run(tmp_path, "T3", geo_level="unit", succeeded=["U", "V"], buffer=50, query_method="rdd")
    region_output_path(tmp_path / "T3", "T3", "V", 50).unlink()

    licences = zero_fill_licences(tmp_path, [50], {"unit"})

    assert licences[50].codes == frozenset({"U"})


def test_a_truncated_output_is_not_licensed_either(tmp_path):
    """A finished region's file always has at least a header, so an empty one is
    a half-written output, not a region with nothing in it."""
    _run(tmp_path, "T3", geo_level="unit", succeeded=["U", "V"], buffer=50, query_method="rdd")
    region_output_path(tmp_path / "T3", "T3", "V", 50).write_text("")

    assert zero_fill_licences(tmp_path, [50], {"unit"})[50].codes == frozenset({"U"})


def test_a_finished_rdd_region_is_still_licensed(tmp_path):
    """Non-vacuity: the corroboration must not refuse everything."""
    _run(tmp_path, "T3", geo_level="unit", succeeded=["U", "V"], buffer=50, query_method="rdd")

    assert zero_fill_licences(tmp_path, [50], {"unit"})[50].codes == frozenset({"U", "V"})


def test_tree_count_licenses_only_the_regions_it_finished(tmp_path):
    """Tree_count's join is inner-join by construction, so an absent unit is a
    zero — in a region it finished. `total_trees = 0` was published for every
    other unit too."""
    _run(tmp_path, "Tree_count", geo_level="unit", succeeded=["U"], failed=["V"])

    licence = tree_count_licence(tmp_path, {"unit"})

    assert licence is not None
    assert licence.codes == frozenset({"U"})


def test_tree_count_with_no_manifest_licenses_everything(tmp_path):
    """A run that recorded nothing says nothing about what it covered, and
    withholding the fill on that basis would empty the column for every study
    that predates manifests."""
    assert tree_count_licence(tmp_path, {"unit"}) is None


def test_tree_count_recorded_at_a_level_the_boundaries_lack_licenses_everything(tmp_path):
    """Its regions cannot be matched to units, so the fill stays as it was."""
    _run(tmp_path, "Tree_count", geo_level="ward", succeeded=["U"])

    assert tree_count_licence(tmp_path, {"unit"}) is None


# --- the licence applied, in SQL ------------------------------------------------

def _view(spark, name, df):
    spark.createDataFrame(df).createOrReplaceTempView(name)


def _building_views(spark, *, unit_codes, t3_ids=("a",)):
    """Two buildings, `a` measured by T3 and `b` absent from it."""
    _view(spark, "boundaries_buildings_overlay", pd.DataFrame({
        "building_id": ["a", "b"], "unit": list(unit_codes),
    }))
    _view(spark, "t300", pd.DataFrame({
        "building_id": ["a", "b"], "distance_euclidean": [100.0, 101.0],
        "distance_manhattan": [150.0, 151.0],
    }))
    _view(spark, "t3_50m", pd.DataFrame({
        "building_id": list(t3_ids), "tree_count_50m": [5 for _ in t3_ids],
    }))
    _view(spark, "buildings", pd.DataFrame({"building_id": ["a", "b"]}))


def test_a_float_coded_region_is_filled(spark, tmp_path):
    """A census column holding any null comes back from pandas as float64, so
    the overlay stores 1001.0 while the manifest records "1001".
    `CAST(1001.0D AS STRING)` is '1001.0' and matched no code at all: the
    licensed region was filled nowhere, while `attach_criterion_status` — which
    normalises the same code through `_code_str` — called it measured.
    """
    _building_views(spark, unit_codes=[1001.0, 1001.0])
    _run(tmp_path, "T3", geo_level="unit", succeeded=["1001"], buffer=50, query_method="rdd")

    licences = zero_fill_licences(tmp_path, [50], {"unit"})
    out = merge_t3_and_t300(spark, [50], licences).toPandas().set_index("building_id")

    assert out.loc["b", "tree_count_50m"] == 0, "a licensed float-coded region must be filled"


def test_a_header_only_t3_output_still_yields_a_numeric_count(spark, tmp_path):
    """A treeless study area run with the sparse join writes header-only CSVs,
    from which `merge_output_csv` infers a string column — and
    `COALESCE(<string>, 0)` yields the string '0', publishing a text column
    where every consumer expects a number."""
    _building_views(spark, unit_codes=["U", "U"])
    # What inferSchema gives for a CSV that is nothing but its header.
    spark.createDataFrame([], "building_id STRING, tree_count_50m STRING").createOrReplaceTempView("t3_50m")
    _run(tmp_path, "T3", geo_level="unit", succeeded=["U"], buffer=50, query_method="rdd")

    licences = zero_fill_licences(tmp_path, [50], {"unit"})
    merged = merge_t3_and_t300(spark, [50], licences)

    dtype = dict(merged.dtypes)["tree_count_50m"]
    assert dtype != "string", f"tree_count_50m published as {dtype}"
    assert merged.toPandas().set_index("building_id").loc["a", "tree_count_50m"] == 0


def test_tree_count_licence_reads_the_dggs_directory(tmp_path):
    """In DGGS mode Tree_count writes to `Tree_count_h3_9`.

    Reading `base_dir / "Tree_count"` found no manifest on a DGGS-only run, fell
    back to "licence everything", and published `total_trees = 0` across the
    cells of every district Tree_count failed on. Where a census run shares the
    output directory it read the wrong module's manifest outright.
    """
    _run(tmp_path, "Tree_count", geo_level="unit", succeeded=["U"], failed=["V"], subdir="Tree_count_h3_9")
    # A census run in the same output directory, which must not be consulted.
    _run(tmp_path, "Tree_count", geo_level="unit", succeeded=["U", "V"])

    licence = tree_count_licence(tmp_path, {"unit"}, dggs="h3", dggs_resolution=9)

    assert licence is not None, "the DGGS manifest is there; falling back licenses the failed district"
    assert licence.codes == frozenset({"U"})


def test_a_code_too_large_for_bigint_is_not_matched_to_another_region(spark, tmp_path):
    """`CAST(<decimal> AS BIGINT)` wraps silently: a DECIMAL(38,0) code of 10^20
    came out as '7766279631452241920', which is not a near miss but another
    region's plausible code, and would have filled whichever region holds it.
    """
    from decimal import Decimal

    from pyspark.sql.types import DecimalType, StringType, StructField, StructType

    spark.createDataFrame(
        [("a", Decimal("100000000000000000000")), ("b", Decimal("7766279631452241920"))],
        StructType([StructField("building_id", StringType()), StructField("unit", DecimalType(38, 0))]),
    ).createOrReplaceTempView("boundaries_buildings_overlay")
    _view(spark, "t300", pd.DataFrame({
        "building_id": ["a", "b"], "distance_euclidean": [100.0, 101.0],
        "distance_manhattan": [150.0, 151.0],
    }))
    _view(spark, "t3_50m", pd.DataFrame({"building_id": ["x"], "tree_count_50m": [5]}))
    _view(spark, "buildings", pd.DataFrame({"building_id": ["a", "b"]}))
    # Only the 10^20 region finished.
    _run(tmp_path, "T3", geo_level="unit", succeeded=["100000000000000000000"], buffer=50, query_method="rdd")

    licences = zero_fill_licences(tmp_path, [50], {"unit"})
    out = merge_t3_and_t300(spark, [50], licences).toPandas().set_index("building_id")

    assert out.loc["a", "tree_count_50m"] == 0, "the licensed region is the one that gets filled"
    assert pd.isna(out.loc["b", "tree_count_50m"]), "the region a wrapped cast would have hit stays null"
