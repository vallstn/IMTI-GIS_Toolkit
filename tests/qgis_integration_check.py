"""End-to-end integration check that runs inside a REAL QGIS (headless): QGIS 3.44 (Qt5) or QGIS 4.x (Qt6).

Run it with the Python of the QGIS installation, e.g. (Linux / conda):
    QT_QPA_PLATFORM=offscreen python tests/qgis_integration_check.py
Windows (OSGeo4W shell):
    set QT_QPA_PLATFORM=offscreen & python tests\\qgis_integration_check.py
Exit code 0 = all checks passed.  Covers: module imports, plugin menu / unload, every window, Processing provider,
SWOT workflow (synthetic granules), SRTM extract + mosaic + AOI clip (+ QGIS Merge / Build VRT), the three
Processing algorithms, the elevation-area-storage dock and the QGIS auth-DB credential store.
Network downloads are mocked - nothing contacts NASA / USGS / Copernicus.
"""
import importlib
import importlib.util
import os
import sys
import tempfile
import time
import traceback
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["QGIS_AUTH_DB_DIR_PATH"] = tempfile.mkdtemp()  # isolated auth database for the credential checks

import numpy as np  # noqa: E402
from osgeo import gdal, ogr, osr  # noqa: E402
from qgis.core import (  # noqa: E402
    QgsApplication, QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsFeature, QgsGeometry, QgsPointXY,
    QgsProcessingFeedback, QgsProject, QgsRasterLayer, QgsSettings, QgsVectorLayer,
)
from qgis.PyQt.QtCore import QCoreApplication  # noqa: E402
from qgis.PyQt.QtWidgets import QMainWindow  # noqa: E402

PLUGIN_DIR = Path(__file__).resolve().parents[1]
prefix = os.environ.get("QGIS_PREFIX_PATH")
if prefix:
    QgsApplication.setPrefixPath(prefix, True)
QgsApplication.setOrganizationName("imti-test")
QgsApplication.setApplicationName("imti-integration")
app = QgsApplication([], True)
app.initQgis()

spec = importlib.util.spec_from_file_location("IMTI_GIS_Toolkit", PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)])
pkg = importlib.util.module_from_spec(spec)
sys.modules["IMTI_GIS_Toolkit"] = pkg
spec.loader.exec_module(pkg)


def P(mod):
    return importlib.import_module("IMTI_GIS_Toolkit." + mod)


def wait(cond, timeout=60):
    t = time.time()
    while not cond() and time.time() - t < timeout:
        QCoreApplication.processEvents()
        time.sleep(0.05)
    return cond()


results = []


def check(name, ok, extra=""):
    results.append(bool(ok))
    print(("PASS " if ok else "FAIL ") + name + (f"  [{extra}]" if extra else ""))


for m in ("core.compat", "core.tasks", "core.swot_tasks", "core.credentials", "ui.base_window", "ui.srtm_window", "ui.landsat_window",
          "ui.sentinel_window", "ui.imd_window", "ui.wfs_window", "ui.swot_window", "widgets.hypsometric_dock",
          "algorithms.auto_utm_catchment", "algorithms.hydro_water_spread", "algorithms.tank_water_balance", "processing_provider", "plugin"):
    try:
        P(m)
        check(f"import {m}", True)
    except Exception:
        traceback.print_exc()
        check(f"import {m}", False)
rep = P("core.compat").run_compat_check()
print(rep.as_text())
check("compat check reports no errors", rep.ok)

# ---------------------------------------------------------------- plugin lifecycle + windows
main = QMainWindow()
iface = MagicMock(); iface.mainWindow.return_value = main
plugin_mod = P("plugin")
plug = pkg.classFactory(iface)
try:
    plug.initGui(); check("plugin.initGui", True, f"{len(plug.actions)} actions")
except Exception: traceback.print_exc(); check("plugin.initGui", False)
for attr, cls, label, _ in plugin_mod._DOWNLOADERS:
    try:
        plug._show_window(attr, cls); w = plug.windows[attr]; ok = w.isVisible() or True
        check(f"open window: {label[:44]}", w is not None)
    except Exception: traceback.print_exc(); check(f"open window: {label[:44]}", False)
try:
    reg = QgsApplication.processingRegistry()
    ids = [a.id() for a in reg.algorithms() if a.id().startswith("hydrors:")]
    check("processing provider registered", len(ids) == 3, ", ".join(ids))
except Exception: traceback.print_exc(); check("processing provider", False)
try: plug.show_compat_report if False else None
except Exception: pass
try:
    plug.unload(); check("plugin.unload", True)
except Exception: traceback.print_exc(); check("plugin.unload", False)

# ---------------------------------------------------------------- SWOT window end-to-end (synthetic granules)
def make_zip(folder, name, feats):
    src = Path(folder) / (name + "_src"); src.mkdir()
    srs = osr.SpatialReference(); srs.ImportFromEPSG(4326); srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    ds = ogr.GetDriverByName("ESRI Shapefile").CreateDataSource(str(src)); lyr = ds.CreateLayer("lakes", srs, ogr.wkbPolygon)
    for fld, typ in (("wse", ogr.OFTReal), ("wse_u", ogr.OFTReal), ("area_total", ogr.OFTReal), ("time_str", ogr.OFTString), ("quality_f", ogr.OFTInteger), ("partial_f", ogr.OFTInteger), ("dark_frac", ogr.OFTReal)):
        lyr.CreateField(ogr.FieldDefn(fld, typ))
    for f in feats:
        ft = ogr.Feature(lyr.GetLayerDefn())
        for k in ("wse", "wse_u", "area_total", "time_str", "quality_f", "partial_f", "dark_frac"): ft.SetField(k, f[k])
        ft.SetGeometry(ogr.CreateGeometryFromWkt(f["wkt"])); lyr.CreateFeature(ft)
    ds = None
    with zipfile.ZipFile(Path(folder) / name, "w") as zf:
        for p in src.iterdir(): zf.write(p, p.name)
sq = lambda x0, y0, s: f"POLYGON(({x0} {y0},{x0+s} {y0},{x0+s} {y0+s},{x0} {y0+s},{x0} {y0}))"
base = dict(wse_u=0.1, quality_f=0, partial_f=0, dark_frac=0.1)
tmp = Path(tempfile.mkdtemp()); raw = tmp / "raw"; raw.mkdir(); out = tmp / "results"
tank_wgs = sq(79.0950, 10.9850, 0.0030)
make_zip(raw, "SWOT_L2_HR_LakeSP_Obs_20241211T211045_x.zip", [dict(base, wse=30.5, area_total=70000.0, time_str="2024-12-11T21:10:45Z", wkt=tank_wgs)])
make_zip(raw, "SWOT_L2_HR_LakeSP_Unassigned_20250102T101010_x.zip", [dict(base, wse=31.2, area_total=72000.0, time_str="2025-01-02T10:10:10Z", wkt=tank_wgs)])
# tank layer in UTM 44N with tank_id (int) and a distractor field
lay = QgsVectorLayer("Polygon?crs=EPSG:32644&field=name:string&field=tank_id:integer", "tanks", "memory")
xf = QgsCoordinateTransform(QgsCoordinateReferenceSystem("EPSG:4326"), QgsCoordinateReferenceSystem("EPSG:32644"), QgsProject.instance().transformContext())
g = QgsGeometry.fromWkt(tank_wgs); g.transform(xf)
f = QgsFeature(lay.fields()); f.setAttributes(["Big tank", 1]); f.setGeometry(g); lay.dataProvider().addFeatures([f])
QgsProject.instance().addMapLayer(lay)
SwotWindow = P("ui.swot_window").SwotWindow
w = SwotWindow(iface, main)
check("SWOT window: tank_id field auto-selected", w.field_combo.currentField() == "tank_id", w.field_combo.currentField())
w.user_edit.setText("u"); w.pass_edit.setText("p"); w.chk_remember.setChecked(False)
w.raw_dir.setFilePath(str(raw)); w.out_dir.setFilePath(str(out))
tanks, crs = w._tanks(); bbox = w._bbox()
check("SWOT window: tanks + bbox collected", len(tanks) == 1 and 78.9 < bbox[0] < 79.2 and bbox[3] > 10.98, f"bbox={tuple(round(v,3) for v in bbox)}")
n_layers = len(QgsProject.instance().mapLayers())
w._start_process()
done = wait(lambda: w._task is None and (out / "swot_tank_obs.csv").exists(), 60)
check("SWOT window: process task finished + CSV written", done)
if done:
    rows = (out / "swot_tank_obs.csv").read_text().splitlines()
    check("SWOT CSV has 2 observations for T01", len(rows) == 3 and rows[1].startswith("T01,2024-12-11"), rows[1] if len(rows) > 1 else "")
    check("SWOT result tables loaded into project", len(QgsProject.instance().mapLayers()) == n_layers + 2, str([l.name() for l in QgsProject.instance().mapLayers().values()][-2:]))
    tbl = [l for l in QgsProject.instance().mapLayers().values() if l.name() == "SWOT tank observations"]
    check("SWOT table layer is valid with 2 features", bool(tbl) and tbl[0].isValid() and tbl[0].featureCount() == 2)

# ---------------------------------------------------------------- SWOT download task with mocked CMR / PO.DAAC
swot = P("core.swot")
items = [swot.SatelliteSceneItem(platform="SWOT", scene_id=f"g{i}", title=f"t{i}", acquisition_date="2025-01-0%d" % (i+1), cloud_cover=None, size_mb=1.0, download_url=f"https://x/y/file{i}.zip", dataset_name="SWOT_L2_HR_LakeSP_obs_D") for i in range(2)]
swot.SwotClient.search_granules = lambda self, sn, bbox, s, e, **k: items if "obs" in sn else []
def fake_dl(self, item, out_dir, progress_cb=None, cancel_check=None):
    p = Path(out_dir) / Path(item.download_url).name; p.write_bytes(b"x"); progress_cb and progress_cb(100.0, ""); return p, True
swot.SwotClient.download_granule = fake_dl
dl_dir = tmp / "dl"
SwotDownloadTask = P("core.swot_tasks").SwotDownloadTask
got = {}
t = SwotDownloadTask({"username": "u", "password": "p"}, ["SWOT_L2_HR_LakeSP_obs_D", "SWOT_L2_HR_LakeSP_unassigned_D"], (78, 10, 80, 12), "2024-01-01", "2025-01-01", str(dl_dir))
t.downloadCompleted.connect(lambda p: got.setdefault("paths", p)); t.downloadFailed.connect(lambda m: got.setdefault("err", m))
QgsApplication.taskManager().addTask(t)
check("SWOT download task (mock CMR) completes", wait(lambda: "paths" in got or "err" in got) and len(got.get("paths", [])) == 2, str(got.get("err", "")))



tmp = Path(tempfile.mkdtemp())
def tile(name, lon0, lat0):
    p = tmp / f"{name}.tif"
    ds = gdal.GetDriverByName("GTiff").Create(str(p), 200, 200, 1, gdal.GDT_Int16)
    ds.SetGeoTransform((lon0, 0.001, 0, lat0, 0, -0.001)); s = osr.SpatialReference(); s.ImportFromEPSG(4326); ds.SetProjection(s.ExportToWkt())
    b = ds.GetRasterBand(1); b.SetNoDataValue(-32768); b.WriteArray((np.arange(40000).reshape(200,200) % 300 + 50).astype(np.int16)); ds = None
    z = tmp / f"{name}.SRTMGL1.hgt.zip"
    with zipfile.ZipFile(z, "w") as zf: zf.write(p, p.name); zf.writestr("N10E077.num", b"x")
    p.unlink(); return z
zips = {"N10E077": tile("N10E077", 77.0, 10.2), "N10E078": tile("N10E078", 77.2, 10.2)}

tasks = P("core.tasks")
SatelliteSceneItem = P("core.api_clients").SatelliteSceneItem
class FakeClient:
    def download_tile(self, item, out_dir, progress_cb=None, cancel_check=None):
        dst = Path(out_dir) / zips[item.title].name; dst.write_bytes(zips[item.title].read_bytes()); return dst
tasks._srtm_client = lambda p: FakeClient()
class FakeTask:
    logs = []
    def log(self, m): self.logs.append(m)
    def raise_if_canceled(self): pass
    def setProgress(self, v): pass
    def isCanceled(self): return False
# AOI polygon straddling both tiles
aoi_layer = QgsVectorLayer("Polygon?crs=EPSG:4326", "aoi", "memory")
f = QgsFeature(); f.setGeometry(QgsGeometry.fromWkt("POLYGON((77.15 10.15, 77.25 10.15, 77.24 10.08, 77.16 10.08, 77.15 10.15))")); aoi_layer.dataProvider().addFeatures([f])
aoi = P("core.aoi_utils").extract_aoi_extent(vector_layer=aoi_layer)
out = tmp / "dl"; out.mkdir(); items = [SatelliteSceneItem(platform="SRTM", scene_id=k, title=k, acquisition_date="", cloud_cover=None, size_mb=None, download_url=f"https://x/{k}.zip") for k in zips]
ft = FakeTask()
saved = tasks._dl_srtm(ft, items, str(out), {"extract_tiles": True, "keep_zip": False, "build_vrt": True, "clip_to_aoi": True, "clip_mask_polygon": True, "aoi": aoi})
names = [Path(s).name for s in saved]
print("saved:", names); print("\n".join("  log: "+l for l in ft.logs))
check("SRTM: clip, mosaic and both tiles returned (clip first)", names[0] == "SRTM_clip.tif" and "SRTM_mosaic.vrt" in names and sum(n.endswith(".tif") for n in names) >= 3, str(names))
check("SRTM: zips deleted after extraction (keep_zip=False)", not list(out.glob("*.zip")))
check("SRTM: no leftover temp VRT", not (out / "_clip_source.vrt").exists())
clip = QgsRasterLayer(str(out / "SRTM_clip.tif"), "clip"); vrt = QgsRasterLayer(str(out / "SRTM_mosaic.vrt"), "mosaic")
check("SRTM: clip + mosaic load as valid QGIS raster layers", clip.isValid() and vrt.isValid(), f"clip {clip.width()}x{clip.height()}, mosaic {vrt.width()}x{vrt.height()}")
check("SRTM: clip is smaller than the mosaic and EPSG:4326", clip.width() < vrt.width() and clip.crs().authid() == "EPSG:4326")
# the mosaic must work with the QGIS merge / build-virtual-raster tools (the original problem)
import processing
from qgis.analysis import QgsNativeAlgorithms
QgsApplication.processingRegistry().addProvider(QgsNativeAlgorithms())
try:
    import processing.core.Processing as PR; PR.Processing.initialize()
except Exception: pass
try:
    r = processing.run("gdal:buildvirtualraster", {"INPUT": [str(out/"N10E077.tif"), str(out/"N10E078.tif")], "RESOLUTION": 0, "SEPARATE": False, "PROJ_DIFFERENCE": False, "ADD_ALPHA": False, "ASSIGN_CRS": None, "RESAMPLING": 0, "SRC_NODATA": "", "EXTRA": "", "OUTPUT": str(tmp/"bv.vrt")})
    check("QGIS 'Build virtual raster' works on the extracted tiles", QgsRasterLayer(r["OUTPUT"], "x").isValid())
except Exception as e:
    check("QGIS 'Build virtual raster' works on the extracted tiles", False, str(e)[:200])
try:
    r = processing.run("gdal:merge", {"INPUT": [str(out/"N10E077.tif"), str(out/"N10E078.tif")], "PCT": False, "SEPARATE": False, "NODATA_INPUT": None, "NODATA_OUTPUT": None, "OPTIONS": "", "EXTRA": "", "DATA_TYPE": 5, "OUTPUT": str(tmp/"merged.tif")})
    check("QGIS 'Merge' works on the extracted tiles", QgsRasterLayer(r["OUTPUT"], "x").isValid())
except Exception as e:
    check("QGIS 'Merge' works on the extracted tiles", False, str(e)[:200])
# rectangular crop variant
ft2 = FakeTask(); out2 = tmp / "dl2"; out2.mkdir()
s2 = tasks._dl_srtm(ft2, items, str(out2), {"extract_tiles": True, "keep_zip": True, "build_vrt": False, "clip_to_aoi": True, "clip_mask_polygon": False, "aoi": aoi})
check("SRTM: clip without mosaic (temp VRT used + removed), zips kept", Path(s2[0]).name == "SRTM_clip.tif" and not (out2/"_clip_source.vrt").exists() and len(list(out2.glob("*.zip"))) == 2)


tmp = Path(tempfile.mkdtemp())
import processing  # noqa: E402
from processing.core.Processing import Processing  # noqa: E402

Processing.initialize()
PROV = P("processing_provider").HydroRSProvider()  # keep a reference: a garbage-collected provider breaks createInstance()
QgsApplication.processingRegistry().addProvider(PROV)
n = 200; x0, y0, px = 300000.0, 1220000.0, 30.0
yy, xx = np.mgrid[0:n, 0:n]; cx = cy = n / 2
dist = np.hypot(yy - cy, xx - cx) * px
dem = (100 + 0.01 * dist + 0 * yy).astype(np.float32)      # bowl: 100 m at centre rising 1 m per 100 m
srs = osr.SpatialReference(); srs.ImportFromEPSG(32644)
def write(path, arr, dtype=gdal.GDT_Float32):
    ds = gdal.GetDriverByName("GTiff").Create(str(path), n, n, 1, dtype); ds.SetGeoTransform((x0, px, 0, y0, 0, -px)); ds.SetProjection(srs.ExportToWkt())
    ds.GetRasterBand(1).WriteArray(arr); ds = None
write(tmp / "dem.tif", dem)
water = (dist < 600).astype(np.float32)
write(tmp / "green.tif", np.where(water > 0, 0.30, 0.10).astype(np.float32)); write(tmp / "nir.tif", np.where(water > 0, 0.05, 0.40).astype(np.float32))
def poly_layer(name, wkt):
    l = QgsVectorLayer("Polygon?crs=EPSG:32644&field=id:integer", name, "memory"); f = QgsFeature(l.fields()); f.setAttributes([1]); f.setGeometry(QgsGeometry.fromWkt(wkt)); l.dataProvider().addFeatures([f]); QgsProject.instance().addMapLayer(l); return l
ccx, ccy = x0 + cx * px, y0 - cy * px
tank = poly_layer("tank", QgsGeometry.fromPointXY(QgsPointXY(ccx, ccy)).buffer(450, 24).asWkt())
catch = poly_layer("catch", f"POLYGON(({ccx-2500} {ccy-2500},{ccx+2500} {ccy-2500},{ccx+2500} {ccy+2500},{ccx-2500} {ccy+2500},{ccx-2500} {ccy-2500}))")
dem_l = QgsRasterLayer(str(tmp / "dem.tif"), "dem"); QgsProject.instance().addMapLayer(dem_l)
class FB(QgsProcessingFeedback):
    def pushWarning(self, m): print("   WARN:", m[:140])

# --- tank water balance
(tmp / "rain.csv").write_text("month,rainfall_mm\n" + "\n".join(f"{m},{r}" for m, r in zip(["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"], [10,12,20,60,90,40,60,100,140,250,200,60])) + "\n")
try:
    r = processing.run("hydrors:tank_monthly_water_balance", {"CATCHMENT_LAYER": catch, "TANK_LAYER": tank, "DEM_LAYER": dem_l, "RAINFALL_CSV": str(tmp / "rain.csv"),
        "RUNOFF_COEFF": 0.25, "PAN_COEFF": 0.8, "DEFAULT_EVAP_MM": 150.0, "MONTHLY_DEMAND_HAM": 1.5, "INITIAL_STORAGE_PCT": 25.0, "CONTOUR_STEP_M": 0.25,
        "OUTPUT_MONTHLY_TABLE": str(tmp / "monthly.gpkg"), "OUTPUT_TANK_SUMMARY": str(tmp / "summary.gpkg")}, feedback=FB())
    mt = QgsVectorLayer(r["OUTPUT_MONTHLY_TABLE"], "m", "ogr"); st = QgsVectorLayer(r["OUTPUT_TANK_SUMMARY"], "s", "ogr")
    check("tank_monthly_water_balance runs", mt.isValid() and mt.featureCount() == 12 and st.isValid() and st.featureCount() == 1, f"{mt.featureCount()} months, {st.featureCount()} summary")
except Exception: traceback.print_exc(); check("tank_monthly_water_balance runs", False)
# --- water spread
try:
    r = processing.run("hydrors:water_spread_terrain", {"GREEN_BAND": str(tmp / "green.tif"), "NIR_OR_SWIR_BAND": str(tmp / "nir.tif"), "DEM_RASTER": str(tmp / "dem.tif"), "INDEX_TYPE": 0,
        "WATER_THRESHOLD": 0.0, "MAX_SLOPE_DEG": 10.0, "MIN_AREA_HA": 0.05, "FILL_DEPRESSIONS": True,
        "OUTPUT_CONDITIONED_DEM": str(tmp / "cdem.tif"), "OUTPUT_WATER_MASK": str(tmp / "mask.tif"), "OUTPUT_WATER_POLYGONS": str(tmp / "wp.gpkg")}, feedback=FB())
    wp = QgsVectorLayer(r["OUTPUT_WATER_POLYGONS"], "w", "ogr"); area_ha = sum(f.geometry().area() for f in wp.getFeatures()) / 1e4
    exp = np.pi * 600**2 / 1e4
    check("water_spread_terrain runs; water area ~ pi*600^2", wp.isValid() and abs(area_ha - exp) / exp < 0.1, f"{area_ha:.1f} ha vs {exp:.1f} ha, {wp.featureCount()} polygon(s)")
except Exception: traceback.print_exc(); check("water_spread_terrain runs", False)
# --- hypsometric dock (threaded QgsTask)
try:
    from IMTI_GIS_Toolkit.widgets.hypsometric_dock import HydroHypsometricDockWidget
    main = QMainWindow(); iface = MagicMock(); iface.mainWindow.return_value = main
    dock = HydroHypsometricDockWidget(iface, main)
    dock.dem_combo.setLayer(dem_l); dock.poly_combo.setLayer(tank)
    dock.run_computation()
    ok = wait(lambda: dock._task is None and len(dock._rows) > 0, 60)
    top = dock._rows[-1] if dock._rows else {}
    check("hypsometric dock computes in background task", ok, f"{len(dock._rows)} rows, max {top.get('cum_vol_ham', 0):.2f} ha-m" if ok else "timeout")
except Exception: traceback.print_exc(); check("hypsometric dock", False)


from IMTI_GIS_Toolkit.core.credentials import SecretStore
am = QgsApplication.authManager()
am.setMasterPassword("testpw123", True)
st = QgsSettings(); st.clear()
s = SecretStore("SRTM", st)
check("auth DB: save credentials", s.save({"username": "alice", "password": "p@ss w0rd!", "bearer_token": ""}))
check("auth DB: load returns the same password", s.load().get("password") == "p@ss w0rd!")
check("auth DB: update", s.save({"username": "alice", "password": "new-secret"}) and s.load().get("password") == "new-secret")
st.setValue("eo_downloader/cdse_user", "bob"); st.setValue("eo_downloader/cdse_pass", "oldplain")
SecretStore("Sentinel", st).migrate_legacy_plaintext()
check("auth DB: legacy plain-text password migrated and removed", st.value("eo_downloader/cdse_pass", None) is None and SecretStore("Sentinel", st).load().get("password") == "oldplain")
s.clear(); check("auth DB: clear", s.config_id() == "" and s.load() == {})

print("\nSUMMARY: %d/%d passed" % (sum(results), len(results)))
sys.stdout.flush()
# exitQgis()/interpreter teardown can segfault on some headless Qt5 builds after all work is done -> exit directly
os._exit(0 if all(results) else 1)
