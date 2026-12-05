# Changelog

All notable changes to the IMTI-GIS Toolkit. Versions follow `metadata.txt`.

## [1.7.2] - 2026-12-04
- **SRTM on Windows:** downloading a tile that is still loaded in QGIS no longer fails with `[WinError 5] Access is denied`. A tile that already exists with identical content (size + CRC-32) is reused; a different tile with the same file name (SRTMGL1 vs NASADEM both use `n10e078.hgt`) is extracted into a sub-folder named after the archive (the `.hgt` name must stay unchanged because GDAL reads the position from it); a locked mosaic/clip output gets a free name such as `SRTM_clip_2.tif`.

## [1.7.1] - 2026-12-04
- **SRTM clip fix:** AOI polygons with self-intersections ("bow-ties", common in digitised boundaries) are repaired before the clip instead of being rejected by GDAL, so the DEM is now clipped to such AOIs. A failed clip is logged as `CLIP FAILED`. SWOT matching also repairs invalid tank and lake polygons.

## [1.7.0] - 2026-12-04
- **New: SWOT Tank Water Levels window** (PO.DAAC). Earthdata login stored in the QGIS authentication database; tank polygon layer from the project or an uploaded file with a selectable `tank_id` field; separate download and results folders. Searches CMR over the tank extent, downloads LakeSP granules (existing files are reused), matches them to the tanks with OGR (no `geopandas`/`pandas`/`earthaccess` needed) and writes `swot_tank_obs.csv` and `swot_tank_summary.csv`, optionally loaded into QGIS. Port of the stand-alone `swot_download.py`.
- **SRTM downloader:** optional clip to the AOI (polygon mask or bounding box) written as `SRTM_clip.tif` on the original pixel grid; when a clip exists only the clipped DEM is loaded.
- **Stability (QGIS 3.44 and 4.x):** the OGR `Memory` driver (deprecated since GDAL 3.11) is replaced by a `MEM`/`Memory` helper; GDAL, OGR and OSR exception modes are scoped together; `QgsCoordinateTransform` uses a transform context; closure/`zip` strictness lint fixes.
- **Tests:** new real-QGIS integration check `tests/qgis_integration_check.py` (50 checks, passes on QGIS 3.44.7 / Qt 5.15 and QGIS 4.4.0 / Qt 6.11), plus unit tests for SWOT matching and AOI clipping.

## [1.6.10]
- Landsat and Sentinel ARD preprocessing: automatic extraction, physical radiometric scaling, QA_PIXEL / SCL masking, AOI clipping, multi-band VRT stacks and companion QGIS styles.

## [1.6.9] - 2026-12-03
- SRTM: Earthdata Login handled like NASA's own download recipes: Basic credentials are sent pre-emptively and only to `urs.earthdata.nasa.gov`, redirects are followed manually, and the Authorization header is no longer forwarded to the storage host (pre-signed URLs reject it). 401/403 messages now name the host that refused. *Test Login* states that credentials are only verified when a download starts.

## [1.6.8] - 2026-11-30
- SRTM downloader: optional single mosaic `SRTM_mosaic.vrt` of all downloaded tiles (GDAL BuildVRT, nodata -32768); when built, only the mosaic is loaded into QGIS.

## [1.6.7] - 2026-11-30
- SRTM downloader: tiles are extracted after download and the `.hgt` rasters (not the `.zip`) are loaded into QGIS, so *Merge* and *Build Virtual Raster* work. New options *Extract tiles* and *Keep the original .zip*; extraction is zip-slip safe and skips auxiliary files.

## [1.6.6] - 2026-11-29
- SAGA: a `saga_cmd` already on `PATH` now competes on version with the ones bundled with QGIS, so a stale older SAGA can no longer win.

## [1.6.5] - 2026-11-29
- SAGA: the chosen (newest) SAGA is now the only SAGA on `PATH` and comes first, fixing batch scripts that ran an older `saga_cmd` than the one detected.

## [1.6.4] - 2026-11-29
- SAGA probe: a printed tool list counts as success (`saga_cmd <library>` exits with code 1); with several SAGA versions installed the newest is used.

## [1.6.3] - 2026-11-29
- SAGA probe reports the detected SAGA version and the real `saga_cmd` error text instead of a truncated banner.

## [1.6.2] - 2026-11-29
- Auto-UTM Catchment: the SAGA engine finds the `saga_cmd` bundled with QGIS on Windows (`apps/saga*`), says whether `saga_cmd` or the SAGA NextGen provider is missing, and labels fallback results `Native_D8`.

## [1.6.1] - 2026-11-29
- Fixed `AttributeError: Qgis has no attribute TaskFlag` on QGIS 4 (`QgsTask.Flag.CanCancel` is the correct spelling).

## [1.6.0] - 2026-11-29
- QGIS 4 / Qt6 compatibility using PyQGIS scoped enums (`Qgis.MessageLevel`, `Qgis.WkbType`, `Qgis.LayerFilter`, `Qgis.ProcessingSourceType`, `Qgis.ProcessingNumberParameterType`, `Qgis.ProcessingFileParameterBehavior`, `Qgis.ProcessingParameterFlag`); removed the Qt5/Qt6 try/except shim (`core/qt_compat.py`).
- New `core/compat.py` and menu entry *About / Compatibility Check*.
- Security: portal passwords/tokens are stored in the QGIS authentication database instead of clear text in `QgsSettings`; legacy values are migrated and deleted.
- TNWRIMS WFS: the unverified-TLS fallback is now an explicit, logged option.
- Processing: scoped GDAL exception mode, `context.ellipsoid()`, fail-fast parameter validation and cancel checks in Auto-UTM Catchment, post-processor keep-alive, shared `HydroAlgorithmBase`.
- Architecture: provider handler registries in `core/tasks.py`; D8 kernels in `core/hydro_d8.py`; SAGA/Flatpak bridge in `core/saga_bridge.py`; the Elevation-Area-Storage dock computes in a background `QgsTask`.
- Cancelling a search or download no longer shows an error dialog.

## [1.5.10] and earlier
- SAGA 9 / Flatpak bridging, Strahler consolidation into Auto-UTM Catchment, Landsat download fixes, merge of the HydroRS toolkit. See the git history.
