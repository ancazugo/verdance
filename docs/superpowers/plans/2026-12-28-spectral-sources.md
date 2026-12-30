# Satellite sources and filters: plan

Spec: `docs/superpowers/specs/2026-12-28-spectral-sources-design.md`. Each task is test-first.

1. **Settings** (`optional/spectral_settings.py`, `config/schema.py`, `config/loader.py`):
   `resolve(spec, **options) -> SpectralSettings` with the source, windows, defaults and
   validation; `date_windows` learns `months` and whole `years`. Tests: `test_spectral_settings.py`.
2. **Archive** (`optional/spectral_archive.py`): `search_scenes`, `index_function`, `composite`,
   `read_block`. Tests on small local GeoTIFFs, no network: `test_spectral_archive.py`.
3. **Raster** (`optional/spectral_raster.py`): one writer for both sources; areas measured from it.
4. **Commands** (`cli.py`, `run_all.py`, `config/requirements.py`, `utils/provenance.py`): options,
   no Earth Engine needed for `aws`, image count in `--dry_run`, and changing a satellite filter
   repeats only `Spectral` and `Merge`.
5. **Earth Engine**: `mean` and percentiles.
6. **Results and dashboard** (`merge.py`, `viz/`): source, cloud limit and composite in five languages.
7. **Docs**, changelog, decisions; live check on Cambridge and Bogotá against Earth Engine.

## Review focus

- Boundary on a UTM zone edge; tiles in another projection.
- A window that wraps the year, and months over several years, never include days outside them.
- A period with no image; one unreadable image; an area never seen clear (unknown, not zero).
- An old config with Earth Engine settings keeps its earlier values.
- Memory with many years.
