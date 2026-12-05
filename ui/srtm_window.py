from pathlib import Path

from qgis.PyQt.QtWidgets import QCheckBox, QComboBox, QFormLayout, QLineEdit

from ..core.aoi_utils import AoiExtent
from .base_window import BaseDownloaderWindow


class SrtmDownloaderWindow(BaseDownloaderWindow):
    """Dedicated window for searching & downloading SRTM 30m DEM tiles from NASA Earthdata."""

    PROVIDER_KEY = "SRTM"
    WINDOW_TITLE = "SRTM DEM Tile Downloader (NASA Earthdata Search)"
    REQUIRES_LOGIN = True
    SHOW_TEMPORAL_FILTERS = False
    SHOW_CLOUD_FILTER = False

    def _build_credentials_ui(self, form: QFormLayout) -> None:
        self.ed_user_edit = QLineEdit(
            self._saved_secrets.get("username", ""),
            self.cred_box,
        )
        self.ed_user_edit.setPlaceholderText("NASA Earthdata Login Username")

        self.ed_pass_edit = QLineEdit(
            self._saved_secrets.get("password", ""),
            self.cred_box,
        )
        self.ed_pass_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_pass_edit.setPlaceholderText("NASA Earthdata Login Password")

        self.ed_token_edit = QLineEdit(
            self._saved_secrets.get("bearer_token", ""),
            self.cred_box,
        )
        self.ed_token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.ed_token_edit.setPlaceholderText("Optional Earthdata Bearer Token (overrides password if set)")

        form.addRow("Earthdata Username:", self.ed_user_edit)
        form.addRow("Earthdata Password:", self.ed_pass_edit)
        form.addRow("Bearer Token (Optional):", self.ed_token_edit)

    def _build_provider_filters_ui(self, form: QFormLayout) -> None:
        self.srtm_product_combo = QComboBox(self.params_box)
        self.srtm_product_combo.addItem("SRTMGL1 v003 — NASA SRTM Global 1 arc-second (~30m .hgt.zip)", ("SRTMGL1", "003"))
        self.srtm_product_combo.addItem("NASADEM_HGT v001 — NASADEM Merged DEM 1 arc-second (~30m)", ("NASADEM_HGT", "001"))
        form.addRow("DEM Collection:", self.srtm_product_combo)

        self.chk_extract = QCheckBox("Extract tiles after download (load .hgt rasters, usable for Merge / Build VRT)", self.params_box)
        self.chk_extract.setChecked(self.settings.value("eo_downloader/srtm_extract", True, type=bool))
        form.addRow("", self.chk_extract)
        self.chk_keep_zip = QCheckBox("Keep the original .zip files after extraction", self.params_box)
        self.chk_keep_zip.setChecked(self.settings.value("eo_downloader/srtm_keep_zip", True, type=bool))
        self.chk_extract.toggled.connect(self.chk_keep_zip.setEnabled)
        self.chk_keep_zip.setEnabled(self.chk_extract.isChecked())
        form.addRow("", self.chk_keep_zip)

        self.chk_vrt = QCheckBox(
            "Build one mosaic (SRTM_mosaic.vrt) of all downloaded tiles", self.params_box
        )
        self.chk_vrt.setChecked(self.settings.value("eo_downloader/srtm_build_vrt", True, type=bool))
        self.chk_vrt.setToolTip(
            "Needs 'Extract tiles'. The individual .hgt tiles stay in the output folder; the .vrt references them, "
            "so keep them together. Clip, reproject or fill it like any DEM layer."
        )
        self.chk_extract.toggled.connect(self.chk_vrt.setEnabled)
        self.chk_vrt.setEnabled(self.chk_extract.isChecked())
        form.addRow("", self.chk_vrt)

        self.chk_clip = QCheckBox("Clip the DEM to the AOI and load the clipped DEM (SRTM_clip.tif)", self.params_box)
        self.chk_clip.setChecked(self.settings.value("eo_downloader/srtm_clip", True, type=bool))
        self.chk_clip.setToolTip("Needs 'Extract tiles'. Output keeps the original SRTM pixel grid; GeoTIFF, DEFLATE-compressed.")
        self.chk_extract.toggled.connect(self.chk_clip.setEnabled)
        self.chk_clip.setEnabled(self.chk_extract.isChecked())
        form.addRow("", self.chk_clip)
        self.chk_clip_polygon = QCheckBox("Mask cells outside the AOI polygon (untick = rectangular crop to its extent)", self.params_box)
        self.chk_clip_polygon.setChecked(self.settings.value("eo_downloader/srtm_clip_polygon", True, type=bool))
        self.chk_clip.toggled.connect(self.chk_clip_polygon.setEnabled)
        self.chk_clip_polygon.setEnabled(self.chk_extract.isChecked() and self.chk_clip.isChecked())
        self.chk_extract.toggled.connect(lambda on: self.chk_clip_polygon.setEnabled(on and self.chk_clip.isChecked()))
        form.addRow("", self.chk_clip_polygon)

    def _save_provider_settings(self) -> None:
        self.settings.setValue("eo_downloader/srtm_extract", self.chk_extract.isChecked())
        self.settings.setValue("eo_downloader/srtm_keep_zip", self.chk_keep_zip.isChecked())
        self.settings.setValue("eo_downloader/srtm_build_vrt", self.chk_vrt.isChecked())
        self.settings.setValue("eo_downloader/srtm_clip", self.chk_clip.isChecked())
        self.settings.setValue("eo_downloader/srtm_clip_polygon", self.chk_clip_polygon.isChecked())

    def _paths_to_autoload(self, saved_paths: list[str]) -> list[str]:
        clipped = [p for p in saved_paths if Path(p).name.lower().startswith("srtm_clip") and p.lower().endswith(".tif")]
        if clipped:
            return clipped
        vrts = [p for p in saved_paths if p.lower().endswith(".vrt")]
        return vrts or saved_paths

    def _secret_values(self) -> dict[str, str]:
        return {
            "username": self.ed_user_edit.text().strip(),
            "password": self.ed_pass_edit.text(),
            "bearer_token": self.ed_token_edit.text().strip(),
        }

    def _collect_auth_params(self) -> dict[str, object]:
        user = self.ed_user_edit.text().strip()
        pwd = self.ed_pass_edit.text()
        tok = self.ed_token_edit.text().strip()
        if not tok and (not user or not pwd):
            raise ValueError("Enter your NASA Earthdata username & password (or Bearer Token).")
        return {
            "username": user,
            "password": pwd,
            "bearer_token": tok,
            "extract_tiles": self.chk_extract.isChecked(),
            "keep_zip": self.chk_keep_zip.isChecked(),
            "build_vrt": self.chk_extract.isChecked() and self.chk_vrt.isChecked(),
            "clip_to_aoi": self.chk_extract.isChecked() and self.chk_clip.isChecked(),
            "clip_mask_polygon": self.chk_clip_polygon.isChecked(),
        }

    def _collect_search_params(self, aoi: AoiExtent) -> dict[str, object]:
        short_name, version = self.srtm_product_combo.currentData()
        return {
            "aoi": aoi,
            "short_name": short_name,
            "version": version,
            "username": self.ed_user_edit.text().strip(),
            "password": self.ed_pass_edit.text(),
            "bearer_token": self.ed_token_edit.text().strip(),
        }
