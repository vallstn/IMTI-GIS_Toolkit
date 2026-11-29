from qgis.gui import QgsFileWidget
from qgis.PyQt.QtCore import QDate
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QLabel,
    QSpinBox,
)

from ..core.aoi_utils import AoiExtent
from ..core.api_clients import SatelliteSceneItem
from .base_window import BaseDownloaderWindow


class ImdRainfallWindow(BaseDownloaderWindow):
    """
    Dedicated window for downloading IMD Pune daily gridded rainfall timeseries (1901–present)
    clipped to an AOI shapefile/layer and converting each requested day into an individual
    EPSG:4326 GeoTIFF (.tif) file + summary CSV.
    """

    PROVIDER_KEY = "IMD"
    WINDOW_TITLE = "IMD Gridded Daily Rainfall Downloader & GeoTIFF Exporter (IMD Pune)"
    REQUIRES_LOGIN = False
    SHOW_TEMPORAL_FILTERS = True
    SHOW_CLOUD_FILTER = False
    CRED_GROUP_TITLE = "IMD Pune Gridded Rainfall Data Source & Spatial Clipping"
    SEARCH_BUTTON_TEXT = "Preview Daily GeoTIFF Schedule for AOI & Period"
    DOWNLOAD_BUTTON_TEXT = "Download & Convert Selected Days to Individual GeoTIFFs (.tif)"
    DEFAULT_SELECT_ALL_ON_SEARCH = True

    def __init__(self, iface, parent=None) -> None:
        super().__init__(iface, parent)
        self.date_from_edit.setDate(QDate(2024, 6, 1))
        self.date_to_edit.setDate(QDate(2024, 6, 30))

    def _get_table_headers(self) -> list[str]:
        return [
            "Select",
            "Output Daily GeoTIFF Filename",
            "IMD Dataset Resolution",
            "Date (YYYY-MM-DD)",
            "AOI Subset Grid (Rows × Cols)",
            "Raw Float32 Size (MB)",
        ]

    def _format_row_cells(self, item: SatelliteSceneItem) -> tuple[str, str, str, str, str]:
        n_rows = item.extra.get("n_rows", "?")
        n_cols = item.extra.get("n_cols", "?")
        grid_dim = f"{n_rows} × {n_cols} cells"
        size_str = f"{item.size_mb:.4f}" if item.size_mb is not None else "0.001"
        return (
            item.title,
            item.dataset_name,
            item.acquisition_date,
            grid_dim,
            size_str,
        )

    def _build_credentials_ui(self, form: QFormLayout) -> None:
        info_lbl = QLabel(
            "Open-access IMD Pune CMPG Gridded Daily Rainfall (1901–present, mm/day, EPSG:4326). "
            "No login required; yearly .grd files are cached in <Download Folder>/raw_imd_grd/.",
            self.cred_box,
        )
        info_lbl.setWordWrap(True)
        form.addRow("Portal Access:", info_lbl)

        self.imd_buffer_spin = QSpinBox(self.cred_box)
        self.imd_buffer_spin.setRange(0, 5)
        self.imd_buffer_spin.setValue(self.settings.value("eo_downloader/imd_buffer_cells", 1, type=int))
        self.imd_buffer_spin.setSuffix(" grid cell(s)")
        self.imd_buffer_spin.setToolTip(
            "Adds surrounding grid cells around the AOI bounding box (recommended: 1 cell so small watersheds include neighboring grid centers)."
        )
        form.addRow("AOI Grid Margin:", self.imd_buffer_spin)

        self.imd_mask_poly_chk = QCheckBox(
            "Mask cells outside AOI polygon boundary to NoData (-999.0)",
            self.cred_box,
        )
        self.imd_mask_poly_chk.setChecked(self.settings.value("eo_downloader/imd_mask_poly", False, type=bool))
        form.addRow("Polygon Clipping:", self.imd_mask_poly_chk)

        self.imd_local_cache_widget = QgsFileWidget(self.cred_box)
        self.imd_local_cache_widget.setStorageMode(QgsFileWidget.StorageMode.GetDirectory)
        self.imd_local_cache_widget.setFilePath(
            self.settings.value("eo_downloader/imd_local_cache", "")
        )
        form.addRow("Local .grd Folder (Optional):", self.imd_local_cache_widget)

    def _build_provider_filters_ui(self, form: QFormLayout) -> None:
        self.imd_dataset_combo = QComboBox(self.params_box)
        self.imd_dataset_combo.addItem(
            "0.25° × 0.25° High-Resolution Daily Rainfall (Pai et al., 1901–present)",
            "rain_0p25",
        )
        self.imd_dataset_combo.addItem(
            "1.0° × 1.0° Long-Period Daily Rainfall (Rajeevan et al., 1901–present)",
            "rain_1p0",
        )
        saved_ds = self.settings.value("eo_downloader/imd_dataset", "rain_0p25")
        idx = self.imd_dataset_combo.findData(saved_ds)
        if idx >= 0:
            self.imd_dataset_combo.setCurrentIndex(idx)
        form.addRow("IMD Rainfall Grid:", self.imd_dataset_combo)

    def _save_provider_settings(self) -> None:
        self.settings.setValue("eo_downloader/imd_dataset", self.imd_dataset_combo.currentData())
        self.settings.setValue("eo_downloader/imd_buffer_cells", int(self.imd_buffer_spin.value()))
        self.settings.setValue("eo_downloader/imd_mask_poly", self.imd_mask_poly_chk.isChecked())
        self.settings.setValue(
            "eo_downloader/imd_local_cache",
            self.imd_local_cache_widget.filePath().strip(),
        )

    def _collect_auth_params(self) -> dict[str, object]:
        aoi = self._resolve_aoi()
        return {
            "aoi": aoi,
            "dataset_key": str(self.imd_dataset_combo.currentData()),
            "buffer_cells": int(self.imd_buffer_spin.value()),
            "mask_to_polygon": bool(self.imd_mask_poly_chk.isChecked()),
            "local_cache_dir": self.imd_local_cache_widget.filePath().strip(),
        }

    def _collect_search_params(self, aoi: AoiExtent) -> dict[str, object]:
        start_str = self.date_from_edit.date().toString("yyyy-MM-dd")
        end_str = self.date_to_edit.date().toString("yyyy-MM-dd")
        if start_str > end_str:
            raise ValueError("'From' date must be earlier than or equal to 'To' date.")

        return {
            "aoi": aoi,
            "start_date": start_str,
            "end_date": end_str,
            "dataset_key": str(self.imd_dataset_combo.currentData()),
            "buffer_cells": int(self.imd_buffer_spin.value()),
            "mask_to_polygon": bool(self.imd_mask_poly_chk.isChecked()),
            "local_cache_dir": self.imd_local_cache_widget.filePath().strip(),
        }
