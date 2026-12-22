"""Creating the Spark session with Apache Sedona registered.

Resolves the Java runtime, sizes the driver heap, points Spark's temporary and
jar directories at the configured caches, and registers Sedona's spatial types
and functions.
"""

import getpass
import os
import sys
import tempfile
from pathlib import Path

from loguru import logger
from sedona.spark import SedonaContext
from pyspark.sql.session import SparkSession

from .constants import get_java_home


def _cgroup_memory_limit() -> int | None:
    """Linux cgroup v2/v1 memory limit in bytes, or None when unlimited / non-Linux."""
    for p in (Path("/sys/fs/cgroup/memory.max"), Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")):
        try:
            raw = p.read_text().strip()
        except OSError:
            continue
        if raw and raw != "max":
            try:
                val = int(raw)
                # cgroup v1 reports ~2^63 when unlimited; ignore anything >= 1 PB
                if 0 < val < 1 << 50:
                    return val
            except ValueError:
                continue
    return None


def _default_driver_memory() -> str:
    """Three quarters of available RAM (respecting Linux cgroup limits), capped at 64 GB."""
    try:
        total = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (AttributeError, OSError, ValueError):
        return "8g"
    limit = _cgroup_memory_limit()
    if limit is not None:
        total = min(total, limit)
    return f"{max(1, min(64, int(total * 0.75 / 2**30)))}g"


def _user() -> str:
    try:
        return getpass.getuser()
    except (KeyError, OSError):  # a container run with an arbitrary --user has no passwd entry
        return str(os.getuid())


# Sedona's jars and the repository holding the GeoTools wrapper. Module-level so
# anything else that has to build a Sedona session — notably the test suite,
# which needs its own tuning — resolves the same jars rather than a second copy
# of these coordinates that can drift.
SEDONA_PACKAGES = (
    "org.apache.sedona:sedona-spark-shaded-3.5_2.12:1.9.0,"
    "org.datasyslab:geotools-wrapper:1.9.0-33.5"
)
SEDONA_REPOSITORIES = "https://artifacts.unidata.ucar.edu/repository/unidata-all"


def get_spark() -> SparkSession:
    """Create (or reuse) a local Sedona-enabled SparkSession with the project's JAR packages.

    Memory comes from SPARK_DRIVER_MEMORY / SPARK_EXECUTOR_MEMORY when set.
    Spark's scratch files and the JVM's temp files go to the system temp
    directory (TMPDIR; SPARK_LOCAL_DIRS still wins for Spark's own). The
    Sedona jars are downloaded once into Spark's Ivy cache: ~/.ivy2, or
    $VERDANCE_IVY_DIR when that is set.
    """
    logger.debug("Setting up Apache Sedona")

    java_home = get_java_home()
    if java_home:
        os.environ["JAVA_HOME"] = java_home
    # Spark's Python workers default to the first `python3` on PATH, which outside an
    # activated environment (pipx, `uv tool`, a venv's bin/verdance) is a different interpreter
    os.environ.setdefault("PYSPARK_PYTHON", sys.executable)
    # Spark's shuffle and spill files: the system temp directory (honours TMPDIR) unless set
    os.environ.setdefault("SPARK_LOCAL_DIRS", tempfile.gettempdir())
    # Spark runs locally: bind to loopback instead of resolving the machine's hostname,
    # which fails offline, in containers without a network and on some VPNs
    os.environ.setdefault("SPARK_LOCAL_IP", "127.0.0.1")
    os.environ.setdefault("SPARK_LOCAL_HOSTNAME", "localhost")

    driver_mem = os.getenv("SPARK_DRIVER_MEMORY") or _default_driver_memory()
    executor_mem = os.getenv("SPARK_EXECUTOR_MEMORY", "32g")
    # Local master: all cores by default, overridable for small laptops or big servers
    # (e.g. VERDANCE_SPARK_MASTER="local[4]"). The old fixed "local[10,0]" oversubscribed
    # small machines and wasted most cores on large ones.
    master = os.getenv("VERDANCE_SPARK_MASTER") or os.getenv("SPARK_MASTER") or "local[*]"
    tmp = Path(tempfile.gettempdir())
    tmp_str = str(tmp)
    # Spark splits extraJavaOptions on whitespace unless quoted
    if any(c.isspace() for c in tmp_str):
        escaped = tmp_str.replace('"', '\\"')
        java_tmpdir_opt = f'"-Djava.io.tmpdir={escaped}"'
    else:
        java_tmpdir_opt = f"-Djava.io.tmpdir={tmp_str}"

    builder = (
        SedonaContext.builder()
        .config("spark.jars.packages", SEDONA_PACKAGES)
        .config("spark.jars.repositories", SEDONA_REPOSITORIES)
        .config("spark.sql.debug.maxToStringFields", 10000)
        .config("spark.default.parallelism", 200)
        .config("spark.sql.adaptive.coalescePartitions.enabled", False)
        .config("spark.executor.memory", executor_mem)
        .config("spark.driver.memory", driver_mem)
        .config("spark.driver.maxResultSize", "15g")
        # keep Spark's files out of the working directory
        .config("spark.driver.extraJavaOptions", java_tmpdir_opt)
        .config("spark.sql.warehouse.dir", str(tmp / f"verdance-{_user()}" / "spark-warehouse"))
        .master(master)
    )
    if ivy := os.getenv("VERDANCE_IVY_DIR"):
        builder = builder.config("spark.jars.ivy", ivy)

    return SedonaContext.create(builder.getOrCreate())
