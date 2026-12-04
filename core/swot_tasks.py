"""Background QgsTasks for the SWOT tank-level workflow (download granules / extract + match to tanks)."""

from __future__ import annotations

from pathlib import Path

from qgis.PyQt.QtCore import pyqtSignal

from .swot import SwotClient, SwotFilters, SwotResult, TankGeom, process_swot
from .tasks import BaseTask, _Canceled


class SwotDownloadTask(BaseTask):
    """Search PO.DAAC LakeSP granules over the tank extent and download them (existing files are reused)."""

    downloadCompleted = pyqtSignal(list)
    downloadFailed = pyqtSignal(str)

    def __init__(self, auth: dict, short_names: list[str], bbox: tuple[float, float, float, float],
                 start: str, end: str, raw_dir: str) -> None:
        super().__init__("SWOT LakeSP download")
        self.auth = dict(auth)
        self.short_names = list(short_names)
        self.bbox = bbox
        self.start, self.end = start, end
        self.raw_dir = raw_dir
        self.paths: list[str] = []

    def run(self) -> bool:
        try:
            client = SwotClient(
                username=str(self.auth.get("username", "")),
                password=str(self.auth.get("password", "")),
                bearer_token=str(self.auth.get("bearer_token", "")),
            )
            if not client.bearer_token and (not client.username or not client.password):
                raise ValueError("Enter your NASA Earthdata username and password.")
            Path(self.raw_dir).mkdir(parents=True, exist_ok=True)
            items = []
            seen: set[str] = set()
            for sn in self.short_names:
                self.raise_if_canceled()
                self.log(f"Searching CMR for {sn} ({self.start} to {self.end})...")
                found = client.search_granules(sn, self.bbox, self.start, self.end, cancel_check=self.isCanceled)
                self.log(f"  {sn}: {len(found)} granule(s)")
                for it in found:
                    if it.scene_id not in seen:
                        seen.add(it.scene_id)
                        items.append(it)
            if not items:
                self.log("No granules found. Check the collection names, dates and tank extent.")
            total = len(items)
            new = 0
            for idx, item in enumerate(items):
                self.raise_if_canceled()

                def _cb(pct: float, _msg: str, i: int = idx) -> None:
                    self.setProgress(((i + pct / 100.0) / total) * 100.0)

                path, downloaded = client.download_granule(item, self.raw_dir, progress_cb=_cb, cancel_check=self.isCanceled)
                new += int(downloaded)
                self.log(f"[{idx + 1}/{total}] {'downloaded' if downloaded else 'already present'}: {path.name}")
                self.paths.append(str(path))
            self.log(f"{total} granule(s) available in {self.raw_dir} ({new} newly downloaded).")
            self.setProgress(100.0)
            return True
        except (_Canceled, InterruptedError):
            return False
        except Exception as exc:  # noqa: BLE001 - reported to the user
            self.error_msg = str(exc)
            self.log(f"Download error: {self.error_msg}")
            return False

    def finished(self, result: bool) -> None:
        if result:
            self.downloadCompleted.emit(self.paths)
        elif self.isCanceled():
            self.canceledByUser.emit()
        else:
            self.downloadFailed.emit(self.error_msg or "SWOT download failed.")


class SwotProcessTask(BaseTask):
    """Read the downloaded LakeSP files and write the matched tank observations."""

    processCompleted = pyqtSignal(object)
    processFailed = pyqtSignal(str)

    def __init__(self, raw_dir: str, tanks: list[TankGeom], tank_crs: str, results_dir: str, filters: SwotFilters) -> None:
        super().__init__("SWOT tank matching")
        self.raw_dir, self.tanks, self.tank_crs = raw_dir, list(tanks), tank_crs
        self.results_dir, self.filters = results_dir, filters
        self.result: SwotResult | None = None

    def run(self) -> bool:
        try:
            self.result = process_swot(
                self.raw_dir, self.tanks, self.tank_crs, self.results_dir, self.filters,
                progress_cb=lambda pct, _m: self.setProgress(pct),
                cancel_check=self.isCanceled,
                log=self.log,
            )
            for msg in self.result.messages:
                self.log(msg)
            return True
        except InterruptedError:
            return False
        except Exception as exc:  # noqa: BLE001
            self.error_msg = str(exc)
            self.log(f"Processing error: {self.error_msg}")
            return False

    def finished(self, result: bool) -> None:
        if result:
            self.processCompleted.emit(self.result)
        elif self.isCanceled():
            self.canceledByUser.emit()
        else:
            self.processFailed.emit(self.error_msg or "SWOT processing failed.")
