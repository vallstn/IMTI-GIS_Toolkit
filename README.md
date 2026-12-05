# IMTI-GIS Toolkit (`IMTI-GIS_Toolkit` v1.7.2)

Unified QGIS 3.44 LTR (Qt5) and QGIS 4 (Qt6) compatible (`>= 3.44`) and QGIS 4 (`<= 4.99`) plugin combining **six Earth Observation, meteorological, TNWRIMS WFS and SWOT data downloader windows**, **three HydroRS hydrological & remote sensing Processing algorithms**, and an **interactive Elevation-Area-Storage & Hypsometric Curve dock panel**:

## Part I — Data Acquisition Windows (`Plugins -> IMTI-GIS Toolkit`)
1. **SRTM DEM Downloader (NASA Earthdata Search)** — Searches NASA CMR (`SRTMGL1 v003` / `NASADEM_HGT v001`) and downloads 30 m `.hgt.zip` tiles via Earthdata Login / Bearer Token.
2. **Landsat Imagery Downloader (USGS EarthExplorer)** — Authenticates via EarthExplorer Web Login or USGS M2M API Token, queries Landsat Collection 2 Level-2/Level-1 scenes, and downloads bundles/GeoTIFFs.
3. **Sentinel-1 & Sentinel-2 Downloader (Copernicus Data Space Ecosystem)** — Authenticates via CDSE Keycloak OAuth2, searches OData catalogues for `SENTINEL-1` and `SENTINEL-2`, and downloads `.SAFE.zip` products.
4. **IMD Gridded Daily Rainfall Downloader -> Daily GeoTIFFs (IMD Pune)** — Open-access downloader for IMD Pune CMPG daily gridded rainfall (`0.25° × 0.25°` and `1.0° × 1.0°`, 1901–present) exporting individual daily `EPSG:4326` GeoTIFFs (`.tif`) and an AOI summary CSV.
5. **Tamil Nadu WFS Vector Layers Downloader (TNWRIMS GeoServer)** — Open-access WFS client pre-configured for `https://tnwrims.tn.gov.in/geoserver/tamilnadu/wfs` with live keyword search, server-side `BBOX` spatial filtering, recursive quadtree topology recovery, polygon clipping, and `.gpkg`/`.shp`/`.geojson` export.

6. **SWOT Tank Water Levels (PO.DAAC)** — enter your Earthdata login (kept in the QGIS authentication database), pick a tank polygon layer from the project or upload a file, choose the **tank id** field, a **download folder** for the LakeSP granules and a **results folder**. *Download granules* searches CMR over the tank extent and downloads `SWOT_L2_HR_LakeSP_obs_D` / `_unassigned_D` shapefile archives; *Extract & match to tanks* keeps good-quality observations that fall on the tanks (buffer, share-inside, quality, partial, dark-water and height-uncertainty filters) and writes `swot_tank_obs.csv` (`tank_id, date, wse_m, wse_u_m, area_ha, quality, partial, dark_frac, inside, source, granule`) plus `swot_tank_summary.csv`. SWOT only resolves water bodies of roughly 6 ha or more; heights are metres above the EGM2008 geoid. This replaces the stand-alone `swot_download.py` script and needs neither `earthaccess` nor `geopandas`.

SRTM downloader extras: *Extract tiles* (loads `.hgt`, not `.zip`), *Mosaic* (`SRTM_mosaic.vrt`) and *Clip to AOI* (`SRTM_clip.tif`, polygon mask or bounding box, original pixel grid, DEFLATE) - when a clip exists only the clipped DEM is loaded into QGIS.

## Part II — HydroRS Hydrology & Remote Sensing Tools (`Processing Toolbox -> HydroRS Water & Terrain`)
6. **Sentinel-2 Water Spread & DEM Hydrological Conditioning** (`hydrors:water_spread_terrain`) — NDWI/MNDWI surface water extraction with Priority-Flood DEM depression filling and terrain shadow filtering.
7. **Auto-UTM Catchment Delineation (CSV / Point Layer)** (`hydrors:auto_utm_catchment`) — Automatic UTM zone detection, pour-point snapping, upstream catchment polygon delineation (output in both Projected UTM and Geographic WGS 84), and integrated Strahler stream ordering & vector drainage network extraction supporting Built-in Native D8, GRASS GIS, and SAGA GIS engines.
8. **Tank Monthly Water Balance & Storage Yield Simulation** (`hydrors:tank_monthly_water_balance`) — Month-by-month reservoir water balance combining delineated catchment runoff, direct tank rainfall, dynamic-area open-water evaporation, demand satisfaction, deficits, and spills.
9. **Elevation-Area-Storage & Hypsometric Curve Dock Panel** — Interactive dockable panel computing conic-frustum Elevation-Area-Storage capacity tables, dual-axis hypsometric curves, and CSV exports.


---

## Compatibility approach (QGIS 3.44 LTR / Qt5  <->  QGIS 4.x / Qt6)

Compatibility is handled **with the PyQGIS API**, not with Qt5/Qt6 imports or `try/except AttributeError` shims:

* All enumerations are the scoped PyQGIS ones that exist in both generations (`Qgis.MessageLevel.*`, `Qgis.WkbType.*`, `Qgis.LayerFilter.*`, `Qgis.ProcessingSourceType.*`, `Qgis.ProcessingNumberParameterType.*`,
  `Qgis.ProcessingFileParameterBehavior.*`, `Qgis.ProcessingParameterFlag.*`) and fully-qualified Qt enums
  (`Qt.ItemDataRole.UserRole`, `QLineEdit.EchoMode.Password`, ...). Qt classes are only imported from `qgis.PyQt`.
* `core/compat.py` decides at runtime using `Qgis.versionInt()`, `qgis.PyQt.QtCore.QT_VERSION_STR` and `hasattr`
  probes of every `Qgis.*` enum the plugin needs. **Plugins -> IMTI-GIS Toolkit -> About / Compatibility Check** shows the
  report and it is also written to the *Log Messages* panel (tag `IMTI-GIS Toolkit`) at start-up.
* `tests/pyqgis_compat_scan.py` is a static scanner for removed / deprecated PyQGIS and Qt spellings
  (`python tests/pyqgis_compat_scan.py .`); the unit-test suite runs it so regressions fail CI.

## Testing

* `python -m unittest discover -s tests` - pure-Python / GDAL unit tests (QGIS is stubbed; GDAL-dependent tests are skipped when `osgeo` is missing).
* `python tests/qgis_integration_check.py` - runs inside a **real QGIS** (headless, set `QT_QPA_PLATFORM=offscreen`): imports, plugin menu/unload, every window, the Processing provider and algorithms, the SWOT and SRTM workflows (network mocked), the dock and the auth-DB credential store. Verified 50/50 on QGIS 3.44.7 (Qt 5.15) and QGIS 4.4.0 (Qt 6.11).

## Architecture (v1.7.2)

```
plugin.py                 menu / toolbar / lifecycle (data-driven action tables)
processing_provider.py    HydroRS provider
algorithms/base.py        HydroAlgorithmBase (tr, group, scoped GDAL exceptions)
algorithms/*.py           the three Processing algorithms (implement _process)
core/compat.py            PyQGIS version / enum / environment check
core/credentials.py       QGIS auth-DB secret storage (+ legacy plain-text migration)
core/swot.py              SWOT CMR client + OGR matching of lakes to tanks
core/swot_tasks.py        SWOT download / processing QgsTasks
core/tasks.py             QgsTask wrappers + per-provider handler registries
core/api_clients.py       HTTP clients for NASA / USGS / Copernicus / IMD / TNWRIMS
core/hydro_d8.py          pure-NumPy D8 flow direction / accumulation / watershed / Strahler
core/saga_bridge.py       saga_cmd discovery, Flatpak bridge, cached probe
core/gdal_utils.py        gdal_exceptions() context manager
ui/                       downloader dialogs (BaseDownloaderWindow + one subclass per provider)
widgets/                  Elevation-Area-Storage dock (computes in a background QgsTask)
styles/                   QML templates + post-processor keep-alive
```

## Upgrade notes 1.5.10 -> 1.6.0

* Saved passwords / tokens from earlier versions are moved into the QGIS authentication database the first time a
  downloader window is opened (QGIS may ask for its master password) and the clear-text copies are deleted from
  `QGIS3.ini`. If you cancel the master-password prompt the old values are still removed - retype them once.
* WFS downloader: the automatic "ignore bad certificate chain" behaviour is now the visible checkbox
  *Allow unverified TLS fallback* (ticked by default to keep TNWRIMS working) and every use is logged.
