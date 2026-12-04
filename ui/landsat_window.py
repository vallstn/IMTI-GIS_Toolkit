from pathlib import Path
from qgis.PyQt.QtWidgets import QCheckBox, QComboBox, QFormLayout, QLabel, QLineEdit

from ..core.aoi_utils import AoiExtent
from .base_window import BaseDownloaderWindow


class LandsatDownloaderWindow(BaseDownloaderWindow):
    """Dedicated window for searching & downloading Landsat Collection 2 scenes via USGS EarthExplorer."""

    PROVIDER_KEY = "Landsat"
    WINDOW_TITLE = "Landsat Imagery Downloader (USGS EarthExplorer)"
    SHOW_TEMPORAL_FILTERS = True
    SHOW_CLOUD_FILTER = True

    def _build_credentials_ui(self, form: QFormLayout) -> None:
        self.usgs_auth_mode_combo = QComboBox(self.cred_box)
        self.usgs_auth_mode_combo.addItem(
            "EarthExplorer Web Login (Username + Website Password)",
            "web_login",
        )
        self.usgs_auth_mode_combo.addItem(
            "USGS M2M API Application Token (Username + 64-char Token)",
            "m2m_token",
        )
        saved_mode = self.settings.value("eo_downloader/usgs_auth_mode", "web_login")
        idx = self.usgs_auth_mode_combo.findData(saved_mode)
        if idx >= 0:
            self.usgs_auth_mode_combo.setCurrentIndex(idx)
        self.usgs_auth_mode_combo.currentIndexChanged.connect(self._on_auth_mode_changed)

        self.usgs_user_edit = QLineEdit(
            self._saved_secrets.get("username", ""),
            self.cred_box,
        )
        self.usgs_user_edit.setPlaceholderText("USGS EarthExplorer Username (e.g. vallstn)")

        self.usgs_secret_edit = QLineEdit(
            self._saved_secrets.get("secret", ""),
            self.cred_box,
        )
        self.usgs_secret_edit.setEchoMode(QLineEdit.EchoMode.Password)

        self.usgs_secret_label = QLabel("EarthExplorer Password:", self.cred_box)

        form.addRow("Auth Mode:", self.usgs_auth_mode_combo)
        form.addRow("USGS Username:", self.usgs_user_edit)
        form.addRow(self.usgs_secret_label, self.usgs_secret_edit)
        self._on_auth_mode_changed()

    def _on_auth_mode_changed(self) -> None:
        mode = str(self.usgs_auth_mode_combo.currentData())
        if mode == "m2m_token":
            self.usgs_secret_label.setText("M2M App Token:")
            self.usgs_secret_edit.setPlaceholderText(
                "Paste 64-char M2M Application Token from ers.cr.usgs.gov/profile/access"
            )
        else:
            self.usgs_secret_label.setText("EarthExplorer Password:")
            self.usgs_secret_edit.setPlaceholderText(
                "Enter your earthexplorer.usgs.gov website password"
            )

    def _build_provider_filters_ui(self, form: QFormLayout) -> None:
        self.landsat_dataset_combo = QComboBox(self.params_box)
        self.landsat_dataset_combo.addItem(
            "Landsat 8-9 OLI/TIRS Collection 2 Level-2 (Surface Reflectance)",
            "landsat_ot_c2_l2",
        )
        self.landsat_dataset_combo.addItem(
            "Landsat 8-9 OLI/TIRS Collection 2 Level-1 (TOA)",
            "landsat_ot_c2_l1",
        )
        self.landsat_dataset_combo.addItem(
            "Landsat 7 ETM+ Collection 2 Level-2",
            "landsat_etm_c2_l2",
        )
        self.landsat_dataset_combo.addItem(
            "Landsat 4-5 TM Collection 2 Level-2",
            "landsat_tm_c2_l2",
        )
        form.addRow("Landsat Dataset:", self.landsat_dataset_combo)

        self.landsat_dl_mode_combo = QComboBox(self.params_box)
        self.landsat_dl_mode_combo.addItem(
            "Full Scene Bundle (.tar) with Auto-Fallback to Band GeoTIFFs",
            "bundle_with_fallback",
        )
        self.landsat_dl_mode_combo.addItem(
            "Direct Individual Band GeoTIFFs + MTL Metadata (Fastest)",
            "stac_bands",
        )
        saved_dl = self.settings.value("eo_downloader/landsat_download_mode", "bundle_with_fallback")
        dl_idx = self.landsat_dl_mode_combo.findData(saved_dl)
        if dl_idx >= 0:
            self.landsat_dl_mode_combo.setCurrentIndex(dl_idx)
        form.addRow("Download Format:", self.landsat_dl_mode_combo)

        self.chk_preprocess = QCheckBox(
            "Prepare Analysis-Ready Data (extract, scale to SR/TOA/°C, mask clouds, build RGB stack)",
            self.params_box,
        )
        self.chk_preprocess.setChecked(self.settings.value("eo_downloader/landsat_preprocess", True, type=bool))
        form.addRow("ARD Preprocessing:", self.chk_preprocess)

        self.chk_clip_aoi = QCheckBox("Clip preprocessed bands to AOI boundary", self.params_box)
        self.chk_clip_aoi.setChecked(self.settings.value("eo_downloader/landsat_clip_aoi", True, type=bool))
        form.addRow("", self.chk_clip_aoi)

        self.chk_mask_clouds = QCheckBox("Mask clouds, cloud shadows & cirrus to NoData (QA_PIXEL)", self.params_box)
        self.chk_mask_clouds.setChecked(self.settings.value("eo_downloader/landsat_mask_clouds", True, type=bool))
        form.addRow("", self.chk_mask_clouds)

        self.chk_keep_raw = QCheckBox("Keep original downloaded .tar / raw files", self.params_box)
        self.chk_keep_raw.setChecked(self.settings.value("eo_downloader/landsat_keep_raw", True, type=bool))
        form.addRow("", self.chk_keep_raw)

        for child in (self.chk_clip_aoi, self.chk_mask_clouds, self.chk_keep_raw):
            self.chk_preprocess.toggled.connect(child.setEnabled)
            child.setEnabled(self.chk_preprocess.isChecked())

    def _save_provider_settings(self) -> None:
        self.settings.setValue("eo_downloader/usgs_auth_mode", self.usgs_auth_mode_combo.currentData())
        self.settings.setValue(
            "eo_downloader/landsat_download_mode",
            self.landsat_dl_mode_combo.currentData(),
        )
        self.settings.setValue("eo_downloader/landsat_preprocess", self.chk_preprocess.isChecked())
        self.settings.setValue("eo_downloader/landsat_clip_aoi", self.chk_clip_aoi.isChecked())
        self.settings.setValue("eo_downloader/landsat_mask_clouds", self.chk_mask_clouds.isChecked())
        self.settings.setValue("eo_downloader/landsat_keep_raw", self.chk_keep_raw.isChecked())

    def _paths_to_autoload(self, saved_paths: list[str]) -> list[str]:
        if not self.chk_preprocess.isChecked():
            return saved_paths
        preferred = [
            p for p in saved_paths
            if p.lower().endswith(".vrt") or Path(p).name.endswith("_Celsius.tif")
        ]
        return preferred or saved_paths

    def _secret_values(self) -> dict[str, str]:
        return {
            "username": self.usgs_user_edit.text().strip(),
            "secret": self.usgs_secret_edit.text().strip(),
        }

    def _collect_auth_params(self) -> dict[str, object]:
        user = self.usgs_user_edit.text().strip()
        secret = self.usgs_secret_edit.text().strip()
        mode = str(self.usgs_auth_mode_combo.currentData())
        if not user or not secret:
            raise ValueError("Enter your USGS EarthExplorer username and Password / Application Token.")
        dl_mode = (
            str(self.landsat_dl_mode_combo.currentData())
            if hasattr(self, "landsat_dl_mode_combo")
            else "bundle_with_fallback"
        )
        try:
            aoi = self._resolve_aoi()
        except Exception:
            aoi = getattr(self, "_last_search_aoi", None)

        return {
            "username": user,
            "secret": secret,
            "auth_mode": mode,
            "download_mode": dl_mode,
            "preprocess_ard": self.chk_preprocess.isChecked(),
            "clip_to_aoi": self.chk_preprocess.isChecked() and self.chk_clip_aoi.isChecked(),
            "mask_clouds": self.chk_mask_clouds.isChecked(),
            "keep_raw": self.chk_keep_raw.isChecked(),
            "aoi": aoi,
        }

    def _collect_search_params(self, aoi: AoiExtent) -> dict[str, object]:
        auth = self._collect_auth_params()
        start_str = self.date_from_edit.date().toString("yyyy-MM-dd")
        end_str = self.date_to_edit.date().toString("yyyy-MM-dd")
        if start_str > end_str:
            raise ValueError("'From' date must be earlier than or equal to 'To' date.")

        return {
            "aoi": aoi,
            "username": auth["username"],
            "secret": auth["secret"],
            "auth_mode": auth["auth_mode"],
            "download_mode": auth["download_mode"],
            "start_date": start_str,
            "end_date": end_str,
            "max_cloud_cover": int(self.cloud_spin.value()),
            "dataset_name": self.landsat_dataset_combo.currentData(),
        }
