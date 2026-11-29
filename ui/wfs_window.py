from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
)

from ..core.aoi_utils import AoiExtent
from ..core.api_clients import SatelliteSceneItem, TnwrimsWfsClient
from .base_window import BaseDownloaderWindow


class TnwrimsWfsWindow(BaseDownloaderWindow):
    """
    Dedicated window for listing Tamil Nadu WRIMS GeoServer WFS vector layers with live search
    and downloading selected layers filtered strictly to the user's Area of Interest (AOI).
    """

    PROVIDER_KEY = "WFS"
    WINDOW_TITLE = "Tamil Nadu WFS Vector Layers Downloader (TNWRIMS GeoServer)"
    REQUIRES_LOGIN = False
    SHOW_TEMPORAL_FILTERS = False
    SHOW_CLOUD_FILTER = False
    ENABLE_TABLE_FILTER = True
    CRED_GROUP_TITLE = "TNWRIMS GeoServer WFS Service Configuration (Open Access)"
    SEARCH_BUTTON_TEXT = "Fetch / List Available WFS Layers"
    DOWNLOAD_BUTTON_TEXT = "Download Selected Layers (AOI Features Only)"
    LOAD_QGIS_CHECKBOX_TEXT = "Load downloaded vector layers into QGIS map"
    DEFAULT_SELECT_ALL_ON_SEARCH = False

    def _get_table_headers(self) -> list[str]:
        return [
            "Select",
            "Layer Title",
            "WFS Layer Name (typeName)",
            "Native CRS",
            "Layer Extent (WGS84)",
            "AOI Overlap Status",
        ]

    def _format_row_cells(self, item: SatelliteSceneItem) -> tuple[str, str, str, str, str]:
        layer_name = str(item.extra.get("layer_name") or item.scene_id)
        native_crs = str(item.extra.get("native_crs") or item.acquisition_date or "EPSG:4326")
        bbox_disp = str(item.extra.get("bbox_display") or "Tamil Nadu")
        overlap_note = str(item.extra.get("overlap_note") or "Ready")
        return (
            item.title,
            layer_name,
            native_crs,
            bbox_disp,
            overlap_note,
        )

    def _build_credentials_ui(self, form: QFormLayout) -> None:
        url_row = QHBoxLayout()
        self.wfs_url_edit = QLineEdit(
            self.settings.value("eo_downloader/wfs_url", TnwrimsWfsClient.DEFAULT_WFS_URL),
            self.cred_box,
        )
        self.wfs_url_edit.setPlaceholderText(TnwrimsWfsClient.DEFAULT_WFS_URL)

        self.btn_reset_wfs_url = QPushButton("Reset Default", self.cred_box)
        self.btn_reset_wfs_url.clicked.connect(
            lambda: self.wfs_url_edit.setText(TnwrimsWfsClient.DEFAULT_WFS_URL)
        )
        url_row.addWidget(self.wfs_url_edit)
        url_row.addWidget(self.btn_reset_wfs_url)
        form.addRow("WFS Service URL:", url_row)

        access_lbl = QLabel(
            "Open-access OGC WFS endpoint (no login required). Queries use server-side BBOX spatial filtering "
            "and feature caps so only features within your AOI are pulled.",
            self.cred_box,
        )
        access_lbl.setWordWrap(True)
        form.addRow("Server Protection:", access_lbl)

        self.wfs_insecure_tls_chk = QCheckBox(
            "Allow unverified TLS fallback if the server's certificate chain is incomplete (public data only)",
            self.cred_box,
        )
        self.wfs_insecure_tls_chk.setChecked(
            self.settings.value("eo_downloader/wfs_allow_insecure_tls", True, type=bool)
        )
        self.wfs_insecure_tls_chk.setToolTip(
            "Some .gov.in servers omit their intermediate CA certificate. When ticked, the download continues "
            "without certificate verification and a warning is written to the log. Untick to refuse such servers."
        )
        form.addRow("TLS:", self.wfs_insecure_tls_chk)

    def _build_provider_filters_ui(self, form: QFormLayout) -> None:
        self.wfs_format_combo = QComboBox(self.params_box)
        self.wfs_format_combo.addItem("GeoPackage (.gpkg) — Recommended single-file vector format", "gpkg")
        self.wfs_format_combo.addItem("ESRI Shapefile (.shp) — Standard GIS shapefile bundle", "shp")
        self.wfs_format_combo.addItem("GeoJSON (.geojson) — Lightweight UTF-8 JSON vector file", "geojson")
        saved_fmt = self.settings.value("eo_downloader/wfs_output_format", "gpkg")
        idx = self.wfs_format_combo.findData(saved_fmt)
        if idx >= 0:
            self.wfs_format_combo.setCurrentIndex(idx)
        form.addRow("Output Vector Format:", self.wfs_format_combo)

        self.wfs_max_features_spin = QSpinBox(self.params_box)
        self.wfs_max_features_spin.setRange(100, 100000)
        self.wfs_max_features_spin.setSingleStep(500)
        self.wfs_max_features_spin.setValue(self.settings.value("eo_downloader/wfs_max_features", 5000, type=int))
        self.wfs_max_features_spin.setSuffix(" features / layer")
        self.wfs_max_features_spin.setToolTip(
            "Caps maximum features requested per layer inside the AOI bounding box to avoid GeoServer overload or refusal."
        )
        form.addRow("Max Features per Layer:", self.wfs_max_features_spin)

        self.wfs_clip_poly_chk = QCheckBox(
            "Clip downloaded features strictly to AOI polygon boundary (not just bounding box)",
            self.params_box,
        )
        self.wfs_clip_poly_chk.setChecked(self.settings.value("eo_downloader/wfs_clip_poly", True, type=bool))
        form.addRow("Polygon Clipping:", self.wfs_clip_poly_chk)

    def _save_provider_settings(self) -> None:
        wfs_url = self.wfs_url_edit.text().strip() or TnwrimsWfsClient.DEFAULT_WFS_URL
        self.settings.setValue("eo_downloader/wfs_url", wfs_url)
        self.settings.setValue("eo_downloader/wfs_output_format", self.wfs_format_combo.currentData())
        self.settings.setValue("eo_downloader/wfs_max_features", int(self.wfs_max_features_spin.value()))
        self.settings.setValue("eo_downloader/wfs_clip_poly", self.wfs_clip_poly_chk.isChecked())
        self.settings.setValue("eo_downloader/wfs_allow_insecure_tls", self.wfs_insecure_tls_chk.isChecked())

    def _collect_auth_params(self) -> dict[str, object]:
        aoi = self._resolve_aoi()
        wfs_url = self.wfs_url_edit.text().strip() or TnwrimsWfsClient.DEFAULT_WFS_URL
        return {
            "aoi": aoi,
            "wfs_url": wfs_url,
            "output_format": str(self.wfs_format_combo.currentData()),
            "max_features": int(self.wfs_max_features_spin.value()),
            "clip_to_polygon": bool(self.wfs_clip_poly_chk.isChecked()),
            "verify_ssl": True,
            "allow_insecure_fallback": bool(self.wfs_insecure_tls_chk.isChecked()),
        }

    def _collect_search_params(self, aoi: AoiExtent) -> dict[str, object]:
        wfs_url = self.wfs_url_edit.text().strip() or TnwrimsWfsClient.DEFAULT_WFS_URL
        return {
            "aoi": aoi,
            "wfs_url": wfs_url,
            "verify_ssl": True,
            "allow_insecure_fallback": bool(self.wfs_insecure_tls_chk.isChecked()),
        }
