"""Background ``QgsTask`` wrappers (login test, catalogue search, batch download).

Provider-specific work lives in small handler functions registered in ``AUTH_HANDLERS`` /
``SEARCH_HANDLERS`` / ``DOWNLOAD_HANDLERS`` instead of long ``if provider == ...`` chains, so a new
data source is added by writing three functions and one registry entry.

Threading rules observed here: tasks only receive plain Python values (no widgets, no
``QgsProject``); results travel back through signals emitted from ``finished()`` which QGIS runs
on the GUI thread.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

from qgis.core import QgsTask
from qgis.PyQt.QtCore import pyqtSignal

from .aoi_utils import AoiExtent
from .api_clients import (
    CopernicusDataspaceClient,
    ImdRainfallClient,
    NasaEarthdataSrtmClient,
    SatelliteSceneItem,
    TnwrimsWfsClient,
    UsgsEarthExplorerClient,
    extract_dem_zip,
    writable_output_path,
)
from .gdal_utils import build_vrt_mosaic, clip_raster_to_aoi
from .landsat_preprocess import preprocess_landsat_scene
from .logging_utils import log
from .sentinel_preprocess import preprocess_sentinel_product

Params = dict[str, object]


class _Canceled(Exception):
    """Raised by handlers when the user cancelled the task."""


# ----------------------------------------------------------------------------
# Client factories (single place that maps UI parameter dicts -> API clients)
# ----------------------------------------------------------------------------
def _srtm_client(p: Params) -> NasaEarthdataSrtmClient:
    return NasaEarthdataSrtmClient(
        username=str(p.get("username", "")),
        password=str(p.get("password", "")),
        bearer_token=str(p.get("bearer_token", "")),
    )


def _usgs_client(p: Params) -> UsgsEarthExplorerClient:
    return UsgsEarthExplorerClient(
        username=str(p.get("username", "")),
        secret=str(p.get("secret", "")),
        auth_mode=str(p.get("auth_mode", "web_login")),
    )


def _cdse_client(p: Params) -> CopernicusDataspaceClient:
    return CopernicusDataspaceClient(
        username=str(p.get("username", "")),
        password=str(p.get("password", "")),
    )


def _imd_client(p: Params) -> ImdRainfallClient:
    return ImdRainfallClient(
        dataset_key=str(p.get("dataset_key", "rain_0p25")),
        buffer_cells=int(p.get("buffer_cells", 1)),
        mask_to_polygon=bool(p.get("mask_to_polygon", False)),
        local_cache_dir=str(p.get("local_cache_dir", "")),
    )


def _wfs_client(p: Params) -> TnwrimsWfsClient:
    return TnwrimsWfsClient(
        wfs_url=str(p.get("wfs_url", TnwrimsWfsClient.DEFAULT_WFS_URL)),
        verify_ssl=bool(p.get("verify_ssl", True)),
        allow_insecure_fallback=bool(p.get("allow_insecure_fallback", True)),
    )


# ----------------------------------------------------------------------------
# Login test handlers:  (params) -> message
# ----------------------------------------------------------------------------
def _auth_srtm(p: Params) -> str:
    return _srtm_client(p).test_connection()


def _auth_landsat(p: Params) -> str:
    client = _usgs_client(p)
    try:
        return client.login()
    finally:
        client.logout()


def _auth_sentinel(p: Params) -> str:
    return _cdse_client(p).test_connection()


def _auth_open_access(label: str) -> Callable[[Params], str]:
    return lambda _p: f"{label} is open-access (no login required)."


AUTH_HANDLERS: dict[str, Callable[[Params], str]] = {
    "SRTM": _auth_srtm,
    "Landsat": _auth_landsat,
    "Sentinel": _auth_sentinel,
    "IMD": _auth_open_access("IMD Pune Gridded Rainfall"),
    "WFS": _auth_open_access("TNWRIMS GeoServer WFS"),
}


# ----------------------------------------------------------------------------
# Search handlers:  (task, params) -> list[SatelliteSceneItem]
# ----------------------------------------------------------------------------
def _require_aoi(p: Params) -> AoiExtent:
    aoi = p.get("aoi")
    if not isinstance(aoi, AoiExtent):
        raise ValueError("An Area of Interest is required for this search.")
    return aoi


def _search_srtm(task: BaseTask, p: Params) -> list[SatelliteSceneItem]:
    aoi = _require_aoi(p)
    task.log(f"Searching NASA Earthdata CMR for SRTM tiles covering {aoi.bbox_csv}...")
    return _srtm_client(p).search_tiles(
        aoi=aoi,
        short_name=str(p.get("short_name", "SRTMGL1")),
        version=str(p.get("version", "003")),
    )


def _search_landsat(task: BaseTask, p: Params) -> list[SatelliteSceneItem]:
    aoi = _require_aoi(p)
    mode_label = "EarthExplorer Web Login" if str(p.get("auth_mode", "web_login")) == "web_login" else "USGS M2M Token"
    task.log(f"Authenticating ({mode_label}) & searching Landsat scenes ({aoi.bbox_csv})...")
    client = _usgs_client(p)
    try:
        return client.search_scenes(
            aoi=aoi,
            start_date=str(p.get("start_date", "")),
            end_date=str(p.get("end_date", "")),
            max_cloud_cover=int(p.get("max_cloud_cover", 20)),
            dataset_name=str(p.get("dataset_name", "landsat_ot_c2_l2")),
        )
    finally:
        client.logout()


def _search_sentinel(task: BaseTask, p: Params) -> list[SatelliteSceneItem]:
    aoi = _require_aoi(p)
    mission_choice = str(p.get("mission", "SENTINEL-2"))
    task.log(f"Querying Copernicus Data Space Ecosystem ({mission_choice})...")
    client = _cdse_client(p)
    missions = ["SENTINEL-1", "SENTINEL-2"] if mission_choice == "BOTH" else [mission_choice]
    combined: list[SatelliteSceneItem] = []
    for idx, mission in enumerate(missions):
        task.raise_if_canceled()
        combined.extend(
            client.search_products(
                aoi=aoi,
                start_date=str(p.get("start_date", "")),
                end_date=str(p.get("end_date", "")),
                mission=mission,
                product_type="" if mission_choice == "BOTH" else str(p.get("product_type", "")),
                max_cloud_cover=int(p.get("max_cloud_cover", 20)),
            )
        )
        task.setProgress(50.0 + (idx + 1) * 20.0)
    combined.sort(key=lambda x: x.acquisition_date, reverse=True)
    return combined


def _search_imd(task: BaseTask, p: Params) -> list[SatelliteSceneItem]:
    aoi = _require_aoi(p)
    task.log(f"Computing IMD Pune rainfall grid slice & daily GeoTIFF schedule for {aoi.bbox_csv}...")
    return _imd_client(p).build_daily_items(
        aoi=aoi,
        start_date=str(p.get("start_date", "")),
        end_date=str(p.get("end_date", "")),
    )


def _search_wfs(task: BaseTask, p: Params) -> list[SatelliteSceneItem]:
    client = _wfs_client(p)
    task.log(f"Fetching available WFS vector layers from {client.wfs_url}...")
    items = client.fetch_available_layers(aoi=p.get("aoi"), cancel_check=task.isCanceled)  # type: ignore[arg-type]
    for warning in client.last_download_warnings:
        task.log(f"[Warning] {warning}")
    return items


SEARCH_HANDLERS: dict[str, Callable[[BaseTask, Params], list[SatelliteSceneItem]]] = {
    "SRTM": _search_srtm,
    "Landsat": _search_landsat,
    "Sentinel": _search_sentinel,
    "IMD": _search_imd,
    "WFS": _search_wfs,
}


# ----------------------------------------------------------------------------
# Download handlers:  (task, items, out_dir, params) -> list[str]
# ----------------------------------------------------------------------------
def _overall_progress(task: BaseTask, idx: int, total: int) -> Callable[[float, str], None]:
    def _cb(pct: float, _msg: str) -> None:
        task.setProgress(((idx + pct / 100.0) / total) * 100.0)

    return _cb


def _dl_srtm(task: BaseTask, items, out_dir: str, p: Params) -> list[str]:
    """Download each tile and (by default) unpack it, so QGIS tools get plain .hgt rasters, not .zip files."""
    client = _srtm_client(p)
    extract = bool(p.get("extract_tiles", True))
    keep_zip = bool(p.get("keep_zip", True))

    def _fetch(it, cb):
        zip_path = client.download_tile(it, out_dir, progress_cb=cb, cancel_check=task.isCanceled)
        if not extract or Path(zip_path).suffix.lower() != ".zip":
            return [zip_path]
        try:
            rasters = extract_dem_zip(zip_path, out_dir, keep_zip=keep_zip)
        except RuntimeError as exc:
            task.log(f"[Warning] Could not extract {Path(zip_path).name}: {exc} - keeping the .zip.")
            return [zip_path]
        task.log("  -> extracted: " + ", ".join(r.name for r in rasters))
        return rasters

    saved: list[str] = []
    total = len(items)
    for idx, item in enumerate(items):
        task.raise_if_canceled()
        task.log(f"[{idx + 1}/{total}] Downloading SRTM tile {item.title}...")
        saved.extend(str(r) for r in _fetch(item, _overall_progress(task, idx, total)))

    if bool(p.get("build_vrt", True)):
        rasters = [s for s in saved if Path(s).suffix.lower() in {".hgt", ".tif", ".tiff"}]
        if len(rasters) >= 2:
            try:
                vrt_path = writable_output_path(Path(out_dir) / str(p.get("vrt_name", "SRTM_mosaic.vrt")))
                build_vrt_mosaic(rasters, vrt_path, nodata=-32768)
                task.log(f"Built mosaic of {len(rasters)} tile(s): {vrt_path.name}")
                saved.insert(0, str(vrt_path))
            except Exception as exc:  # noqa: BLE001 - the tiles themselves were downloaded fine
                task.log(f"[Warning] Could not build the mosaic VRT: {exc}")
        elif rasters:
            task.log("Only one raster tile downloaded - no mosaic needed.")

    if bool(p.get("clip_to_aoi", False)):
        aoi = p.get("aoi") if isinstance(p.get("aoi"), AoiExtent) else None
        rasters = [s for s in saved if Path(s).suffix.lower() in {".hgt", ".tif", ".tiff"}]
        vrts = [s for s in saved if s.lower().endswith(".vrt")]
        if aoi is None:
            task.log("[Warning] Clip requested but no AOI is available - skipped.")
        elif not rasters:
            task.log("[Warning] Clip requested but no extracted rasters exist (enable 'Extract tiles') - skipped.")
        else:
            temp_vrt = None
            try:
                task.raise_if_canceled()
                if vrts:
                    source = vrts[0]
                elif len(rasters) == 1:
                    source = rasters[0]
                else:
                    temp_vrt = str(Path(out_dir) / "_clip_source.vrt")
                    build_vrt_mosaic(rasters, temp_vrt, nodata=-32768)
                    source = temp_vrt
                clip_path = writable_output_path(Path(out_dir) / str(p.get("clip_name", "SRTM_clip.tif")))
                use_polygon = bool(p.get("clip_mask_polygon", True))
                task.log(f"Clipping DEM to AOI '{aoi.source_label}' ({'polygon mask' if use_polygon else 'bounding box'})...")
                clip_raster_to_aoi(source, clip_path, aoi.exact_wkt_polygon or aoi.wkt_polygon, cutline=use_polygon)
                task.log(f"Clipped DEM written: {clip_path.name}")
                saved.insert(0, str(clip_path))
            except _Canceled:
                raise
            except Exception as exc:  # noqa: BLE001 - tiles / mosaic are already on disk
                task.log(f"[Warning] CLIP FAILED - the DEM was NOT clipped to the AOI: {exc}")
            finally:
                if temp_vrt:
                    Path(temp_vrt).unlink(missing_ok=True)
    return saved


def _dl_landsat(task: BaseTask, items, out_dir: str, p: Params) -> list[str]:
    client = _usgs_client(p)
    mode = str(p.get("download_mode", "bundle_with_fallback"))
    do_ard = bool(p.get("preprocess_ard", True))
    clip_aoi = bool(p.get("clip_to_aoi", True))
    mask_clouds = bool(p.get("mask_clouds", True))
    keep_raw = bool(p.get("keep_raw", True))
    aoi = p.get("aoi") if isinstance(p.get("aoi"), AoiExtent) else None

    saved: list[str] = []
    total = len(items)
    try:
        client.login()
        for idx, item in enumerate(items):
            task.raise_if_canceled()
            task.log(f"[{idx + 1}/{total}] Downloading Landsat {item.title}...")

            def _dl_cb(pct: float, _msg: str, i: int = idx) -> None:
                weight = 0.6 if do_ard else 1.0
                task.setProgress(((i + (pct / 100.0) * weight) / total) * 100.0)

            raw_path = client.download_scene(
                item, out_dir, progress_cb=_dl_cb, cancel_check=task.isCanceled, download_mode=mode
            )
            if not do_ard:
                saved.append(str(raw_path))
                continue

            task.raise_if_canceled()
            task.log(f"[{idx + 1}/{total}] Preparing Landsat ARD (scale/mask/stack) for {item.title}...")

            def _ard_cb(pct: float, msg: str, i: int = idx) -> None:
                task.setProgress(((i + 0.6 + (pct / 100.0) * 0.4) / total) * 100.0)

            ard_paths = preprocess_landsat_scene(
                downloaded_path=raw_path,
                output_dir=out_dir,
                scene_title=item.title,
                aoi=aoi,
                clip_to_aoi=clip_aoi,
                mask_clouds=mask_clouds,
                keep_raw=keep_raw,
                progress_cb=_ard_cb,
                cancel_check=task.isCanceled,
            )
            task.log(f"  -> ARD stack: {ard_paths[0].name} ({len(ard_paths)} file(s))")
            saved.extend(str(ap) for ap in ard_paths)
        return saved
    finally:
        client.logout()


def _dl_sentinel(task: BaseTask, items, out_dir: str, p: Params) -> list[str]:
    client = _cdse_client(p)
    client.authenticate()

    do_ard = bool(p.get("preprocess_ard", True))
    clip_aoi = bool(p.get("clip_to_aoi", True))
    mask_clouds = bool(p.get("mask_clouds", True))
    speckle = bool(p.get("speckle_filter", False))
    keep_zip = bool(p.get("keep_zip", True))
    aoi = p.get("aoi") if isinstance(p.get("aoi"), AoiExtent) else None

    saved: list[str] = []
    total = len(items)
    for idx, item in enumerate(items):
        task.raise_if_canceled()
        task.log(f"[{idx + 1}/{total}] Downloading {item.platform} {item.title}...")

        def _dl_cb(pct: float, _msg: str, i: int = idx) -> None:
            weight = 0.6 if do_ard else 1.0
            task.setProgress(((i + (pct / 100.0) * weight) / total) * 100.0)

        zip_path = client.download_product(
            item, out_dir, progress_cb=_dl_cb, cancel_check=task.isCanceled
        )
        if not do_ard:
            saved.append(str(zip_path))
            continue

        task.raise_if_canceled()
        task.log(f"[{idx + 1}/{total}] Preparing {item.platform} ARD for {item.title}...")

        def _ard_cb(pct: float, _msg: str, i: int = idx) -> None:
            task.setProgress(((i + 0.6 + (pct / 100.0) * 0.4) / total) * 100.0)

        ard_paths = preprocess_sentinel_product(
            downloaded_path=zip_path,
            output_dir=out_dir,
            product_title=item.title,
            aoi=aoi,
            clip_to_aoi=clip_aoi,
            mask_clouds=mask_clouds,
            speckle_filter=speckle,
            keep_zip=keep_zip,
            progress_cb=_ard_cb,
            cancel_check=task.isCanceled,
        )
        task.log(f"  -> ARD stack: {ard_paths[0].name} ({len(ard_paths)} file(s))")
        saved.extend(str(ap) for ap in ard_paths)
    return saved


def _dl_imd(task: BaseTask, items, out_dir: str, p: Params) -> list[str]:
    aoi = _require_aoi(p)
    task.log(f"Fetching IMD Pune yearly binary rainfall grids & exporting {len(items)} daily GeoTIFF(s)...")

    def _cb(pct: float, msg: str) -> None:
        task.setProgress(pct)
        if pct in (0.0, 100.0) or msg.endswith(("0.tif", "5.tif")):
            task.log(msg)

    tifs = _imd_client(p).export_selected_to_geotiffs(
        aoi=aoi,
        items=items,
        output_dir=out_dir,
        progress_cb=_cb,
        cancel_check=task.isCanceled,
    )
    return [str(t) for t in tifs]


def _dl_wfs(task: BaseTask, items, out_dir: str, p: Params) -> list[str]:
    aoi = _require_aoi(p)
    client = _wfs_client(p)
    saved: list[str] = []
    total = len(items)
    for idx, item in enumerate(items):
        task.raise_if_canceled()
        layer_id = str(item.extra.get("layer_name") or item.scene_id)
        task.log(f"[{idx + 1}/{total}] Pulling WFS features for '{layer_id}' within AOI ({aoi.bbox_csv})...")
        path, count = client.download_layer_for_aoi(
            item=item,
            aoi=aoi,
            output_dir=out_dir,
            output_format=str(p.get("output_format", "gpkg")),
            max_features=int(p.get("max_features", 5000)),
            clip_to_polygon=bool(p.get("clip_to_polygon", True)),
            progress_cb=_overall_progress(task, idx, total),
            cancel_check=task.isCanceled,
        )
        for warning in client.last_download_warnings:
            task.log(f"  [Warning] {warning}")
        task.log(f"  -> {path.name}: extracted {count} feature(s) in AOI.")
        saved.append(str(path))
        if idx + 1 < total:
            time.sleep(0.35)
    return saved


DOWNLOAD_HANDLERS: dict[str, Callable[..., list[str]]] = {
    "SRTM": _dl_srtm,
    "Landsat": _dl_landsat,
    "Sentinel": _dl_sentinel,
    "IMD": _dl_imd,
    "WFS": _dl_wfs,
}


def _handler(registry: dict, provider: str):
    try:
        return registry[provider]
    except KeyError:
        raise ValueError(f"Unsupported provider: {provider}") from None


# ----------------------------------------------------------------------------
# QgsTask classes
# ----------------------------------------------------------------------------
class BaseTask(QgsTask):
    """Shared plumbing: logging to the QGIS log + UI, cancellation helper, error capture."""

    statusMessage = pyqtSignal(str)
    canceledByUser = pyqtSignal()

    def __init__(self, description: str) -> None:
        super().__init__(description, QgsTask.Flag.CanCancel)
        self.error_msg: str = ""

    def log(self, msg: str) -> None:
        log(msg)
        self.statusMessage.emit(msg)

    def raise_if_canceled(self) -> None:
        if self.isCanceled():
            raise _Canceled()


class AuthTestTask(BaseTask):
    """Verify portal credentials without blocking the QGIS UI."""

    testCompleted = pyqtSignal(str)
    testFailed = pyqtSignal(str)

    def __init__(self, provider: str, auth_params: Params) -> None:
        super().__init__(f"{provider} Login Verification")
        self.provider = provider
        self.auth_params = dict(auth_params)
        self.message = ""

    def run(self) -> bool:
        try:
            self.message = _handler(AUTH_HANDLERS, self.provider)(self.auth_params)
            return True
        except Exception as exc:  # noqa: BLE001 - surfaced to the user via signal
            self.error_msg = str(exc)
            return False

    def finished(self, result: bool) -> None:
        if result:
            self.testCompleted.emit(self.message)
        else:
            self.testFailed.emit(self.error_msg or "Credential check failed.")


class CatalogSearchTask(BaseTask):
    """Query NASA CMR, USGS EarthExplorer/STAC, Copernicus CDSE, IMD or WFS Capabilities."""

    searchCompleted = pyqtSignal(list)
    searchFailed = pyqtSignal(str)

    def __init__(self, provider: str, params: Params) -> None:
        super().__init__(f"{provider} Catalogue Search")
        self.provider = provider
        self.params = dict(params)
        self.results: list[SatelliteSceneItem] = []

    def run(self) -> bool:
        try:
            self.setProgress(20.0)
            self.results = _handler(SEARCH_HANDLERS, self.provider)(self, self.params)
            self.setProgress(100.0)
            return True
        except _Canceled:
            return False
        except Exception as exc:  # noqa: BLE001
            self.error_msg = str(exc)
            self.log(f"Search error: {self.error_msg}")
            return False

    def finished(self, result: bool) -> None:
        if result:
            self.searchCompleted.emit(self.results)
        elif self.isCanceled():
            self.canceledByUser.emit()
        else:
            self.searchFailed.emit(self.error_msg or "Search failed.")


class BatchDownloadTask(BaseTask):
    """Download SRTM, Landsat, Sentinel, IMD rainfall or WFS vector layers."""

    downloadCompleted = pyqtSignal(list)
    downloadFailed = pyqtSignal(str)

    def __init__(self, provider: str, items: list[SatelliteSceneItem], output_dir: str, auth_params: Params) -> None:
        super().__init__(f"{provider} Batch Download ({len(items)} item(s))")
        self.provider = provider
        self.items = list(items)
        self.output_dir = output_dir
        self.auth_params = dict(auth_params)
        self.downloaded_paths: list[str] = []

    def run(self) -> bool:
        try:
            if not self.items:
                raise ValueError("No items selected for download.")
            Path(self.output_dir).mkdir(parents=True, exist_ok=True)
            handler = _handler(DOWNLOAD_HANDLERS, self.provider)
            self.downloaded_paths = handler(self, self.items, self.output_dir, self.auth_params)
            self.setProgress(100.0)
            return True
        except (_Canceled, InterruptedError):
            return False
        except Exception as exc:  # noqa: BLE001
            self.error_msg = str(exc)
            self.log(f"Download error: {self.error_msg}")
            return False

    def finished(self, result: bool) -> None:
        if result:
            self.downloadCompleted.emit(self.downloaded_paths)
        elif self.isCanceled():
            self.canceledByUser.emit()
        else:
            self.downloadFailed.emit(self.error_msg or "Download failed.")
