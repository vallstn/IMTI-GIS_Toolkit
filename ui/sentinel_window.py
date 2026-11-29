from qgis.PyQt.QtWidgets import QComboBox, QFormLayout, QLineEdit

from ..core.aoi_utils import AoiExtent
from .base_window import BaseDownloaderWindow


class SentinelDownloaderWindow(BaseDownloaderWindow):
    """Dedicated window for searching & downloading Sentinel-1 & Sentinel-2 imagery via Copernicus Data Space."""

    PROVIDER_KEY = "Sentinel"
    WINDOW_TITLE = "Sentinel-1 & Sentinel-2 Downloader (Copernicus Data Space Ecosystem)"
    SHOW_TEMPORAL_AND_CLOUD = True

    def _build_credentials_ui(self, form: QFormLayout) -> None:
        self.cdse_user_edit = QLineEdit(
            self._saved_secrets.get("username", ""),
            self.cred_box,
        )
        self.cdse_user_edit.setPlaceholderText("Copernicus Data Space Email / Username")

        self.cdse_pass_edit = QLineEdit(
            self._saved_secrets.get("password", ""),
            self.cred_box,
        )
        self.cdse_pass_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.cdse_pass_edit.setPlaceholderText("Copernicus Data Space Password")

        form.addRow("CDSE Email / User:", self.cdse_user_edit)
        form.addRow("CDSE Password:", self.cdse_pass_edit)

    def _build_provider_filters_ui(self, form: QFormLayout) -> None:
        self.sentinel_mission_combo = QComboBox(self.params_box)
        self.sentinel_mission_combo.addItem("Sentinel-2 (Optical MSI — Cloud Filter Applied)", "SENTINEL-2")
        self.sentinel_mission_combo.addItem("Sentinel-1 (SAR Radar — All-Weather)", "SENTINEL-1")
        self.sentinel_mission_combo.addItem("Both Sentinel-1 & Sentinel-2", "BOTH")
        self.sentinel_mission_combo.currentIndexChanged.connect(self._on_mission_changed)

        self.sentinel_ptype_combo = QComboBox(self.params_box)
        self._populate_product_types("SENTINEL-2")

        form.addRow("Sentinel Mission:", self.sentinel_mission_combo)
        form.addRow("Product Level / Type:", self.sentinel_ptype_combo)

    def _on_mission_changed(self) -> None:
        mission = str(self.sentinel_mission_combo.currentData())
        self._populate_product_types(mission)
        self.cloud_spin.setEnabled(mission in {"SENTINEL-2", "BOTH"})

    def _populate_product_types(self, mission: str) -> None:
        self.sentinel_ptype_combo.clear()
        if mission == "SENTINEL-2":
            self.sentinel_ptype_combo.addItem("S2MSI2A — Level-2A Surface Reflectance (BOA)", "S2MSI2A")
            self.sentinel_ptype_combo.addItem("S2MSI1C — Level-1C Top-of-Atmosphere (TOA)", "S2MSI1C")
            self.sentinel_ptype_combo.addItem("All Sentinel-2 Products", "")
        elif mission == "SENTINEL-1":
            self.sentinel_ptype_combo.addItem("GRD — Ground Range Detected (IW/EW)", "GRD")
            self.sentinel_ptype_combo.addItem("SLC — Single Look Complex", "SLC")
            self.sentinel_ptype_combo.addItem("All Sentinel-1 Products", "")
        else:
            self.sentinel_ptype_combo.addItem("All Sentinel-1 & Sentinel-2 Products", "")

    def _secret_values(self) -> dict[str, str]:
        return {
            "username": self.cdse_user_edit.text().strip(),
            "password": self.cdse_pass_edit.text(),
        }

    def _collect_auth_params(self) -> dict[str, object]:
        user = self.cdse_user_edit.text().strip()
        pwd = self.cdse_pass_edit.text()
        if not user or not pwd:
            raise ValueError("Enter your Copernicus Data Space Ecosystem email/username and password.")
        return {"username": user, "password": pwd}

    def _collect_search_params(self, aoi: AoiExtent) -> dict[str, object]:
        start_str = self.date_from_edit.date().toString("yyyy-MM-dd")
        end_str = self.date_to_edit.date().toString("yyyy-MM-dd")
        if start_str > end_str:
            raise ValueError("'From' date must be earlier than or equal to 'To' date.")

        return {
            "aoi": aoi,
            "username": self.cdse_user_edit.text().strip(),
            "password": self.cdse_pass_edit.text(),
            "start_date": start_str,
            "end_date": end_str,
            "max_cloud_cover": int(self.cloud_spin.value()),
            "mission": self.sentinel_mission_combo.currentData(),
            "product_type": self.sentinel_ptype_combo.currentData(),
        }
