from pathlib import Path

from qgis.core import Qgis, QgsApplication, QgsProject, QgsSettings
from qgis.gui import QgsFileWidget, QgsMapLayerComboBox
from qgis.PyQt.QtCore import QDate, Qt
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QDateEdit,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QAbstractItemView,
    QHeaderView,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTextEdit,
    QVBoxLayout,
)

from ..core.aoi_utils import AoiExtent, extract_aoi_extent
from ..core.api_clients import SatelliteSceneItem
from ..core.credentials import SecretStore
from ..core.logging_utils import log_warning
from ..core.tasks import AuthTestTask, BatchDownloadTask, CatalogSearchTask


class BaseDownloaderWindow(QDialog):
    """
    Independent Qt5/Qt6 window providing AOI shapefile/layer selection, output folder picker,
    interactive checkable results table, optional live search filter, Login verification, and
    asynchronous QgsTask search & batch download.
    """

    PROVIDER_KEY: str = "BASE"
    WINDOW_TITLE: str = "EO Imagery Downloader"
    REQUIRES_LOGIN: bool = True
    SHOW_TEMPORAL_FILTERS: bool = True
    SHOW_CLOUD_FILTER: bool = True
    ENABLE_TABLE_FILTER: bool = False
    CRED_GROUP_TITLE: str = "Portal Login Credentials"
    SEARCH_BUTTON_TEXT: str = ""
    DOWNLOAD_BUTTON_TEXT: str = "Download Selected Scenes"
    LOAD_QGIS_CHECKBOX_TEXT: str = "Load downloaded layers into QGIS map"
    DEFAULT_SELECT_ALL_ON_SEARCH: bool = False
    MAX_AUTO_LOAD_LAYERS: int = 25

    def __init__(self, iface, parent=None) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        self.iface = iface
        self.settings = QgsSettings()
        self.setWindowTitle(self.WINDOW_TITLE)
        self.resize(960, 740)

        self.active_search_task: CatalogSearchTask | None = None
        self.active_download_task: BatchDownloadTask | None = None
        self.active_auth_task: AuthTestTask | None = None
        self._last_search_aoi: AoiExtent | None = None

        self.main_layout = QVBoxLayout(self)

        self.secrets = SecretStore(self.PROVIDER_KEY, self.settings)
        self._saved_secrets: dict[str, str] = {}
        if self.REQUIRES_LOGIN:
            self._saved_secrets = self.secrets.migrate_legacy_plaintext() or self.secrets.load()

        # 1. Credentials / Source Group
        self.cred_box = QGroupBox(self.CRED_GROUP_TITLE, self)
        self.cred_form = QFormLayout(self.cred_box)
        self._build_credentials_ui(self.cred_form)

        if self.REQUIRES_LOGIN:
            self.chk_remember = QCheckBox("Remember credentials (encrypted in the QGIS authentication database)", self.cred_box)
            self.chk_remember.setChecked(
                bool(self._saved_secrets)
                or self.settings.value(f"imti_gis_toolkit/remember_{self.PROVIDER_KEY.lower()}", True, type=bool)
            )
            self.cred_form.addRow("", self.chk_remember)

            test_row = QHBoxLayout()
            self.btn_test_login = QPushButton("Verify / Test Login", self.cred_box)
            self.btn_test_login.clicked.connect(self._on_test_login_clicked)
            self.auth_status_label = QLabel("", self.cred_box)
            test_row.addWidget(self.btn_test_login)
            test_row.addWidget(self.auth_status_label)
            test_row.addStretch(1)
            self.cred_form.addRow("", test_row)

        self.main_layout.addWidget(self.cred_box)

        # 2. AOI & Search Parameters Group
        self.params_box = QGroupBox("Area of Interest (aoi.shp) & Parameters", self)
        self.params_form = QFormLayout(self.params_box)

        aoi_source_row = QHBoxLayout()
        self.radio_aoi_file = QRadioButton("Shapefile / Vector File (aoi.shp):", self.params_box)
        self.radio_aoi_layer = QRadioButton("Active QGIS Vector Layer:", self.params_box)
        self.radio_aoi_file.setChecked(True)
        self.radio_aoi_file.toggled.connect(self._toggle_aoi_source)
        aoi_source_row.addWidget(self.radio_aoi_file)
        aoi_source_row.addWidget(self.radio_aoi_layer)
        self.params_form.addRow("AOI Input Mode:", aoi_source_row)

        self.aoi_file_widget = QgsFileWidget(self.params_box)
        self.aoi_file_widget.setFilter("Vector Files (*.shp *.gpkg *.geojson *.json);;All Files (*)")
        saved_aoi = self.settings.value("eo_downloader/last_aoi_shp", "")
        if not saved_aoi:
            proj_home = QgsProject.instance().homePath()
            if proj_home and (Path(proj_home) / "aoi.shp").is_file():
                saved_aoi = str(Path(proj_home) / "aoi.shp")
        if saved_aoi:
            self.aoi_file_widget.setFilePath(saved_aoi)
        self.params_form.addRow("AOI Shapefile:", self.aoi_file_widget)

        self.aoi_layer_combo = QgsMapLayerComboBox(self.params_box)
        self.aoi_layer_combo.setFilters(Qgis.LayerFilter.VectorLayer)
        self.aoi_layer_combo.setEnabled(False)
        self.params_form.addRow("QGIS Vector Layer:", self.aoi_layer_combo)

        if self.SHOW_TEMPORAL_FILTERS:
            date_row = QHBoxLayout()
            self.date_from_edit = QDateEdit(self.params_box)
            self.date_from_edit.setCalendarPopup(True)
            self.date_from_edit.setDisplayFormat("yyyy-MM-dd")
            self.date_from_edit.setDate(QDate.currentDate().addMonths(-3))

            self.date_to_edit = QDateEdit(self.params_box)
            self.date_to_edit.setCalendarPopup(True)
            self.date_to_edit.setDisplayFormat("yyyy-MM-dd")
            self.date_to_edit.setDate(QDate.currentDate())

            date_row.addWidget(QLabel("From:", self.params_box))
            date_row.addWidget(self.date_from_edit)
            date_row.addWidget(QLabel("To:", self.params_box))
            date_row.addWidget(self.date_to_edit)
            self.params_form.addRow("Time Period:", date_row)

        if self.SHOW_TEMPORAL_FILTERS and self.SHOW_CLOUD_FILTER:
            self.cloud_spin = QSpinBox(self.params_box)
            self.cloud_spin.setRange(0, 100)
            self.cloud_spin.setValue(self.settings.value("eo_downloader/max_cloud", 20, type=int))
            self.cloud_spin.setSuffix(" %")
            self.params_form.addRow("Max Cloud Cover:", self.cloud_spin)

        self._build_provider_filters_ui(self.params_form)

        self.output_dir_widget = QgsFileWidget(self.params_box)
        self.output_dir_widget.setStorageMode(QgsFileWidget.StorageMode.GetDirectory)
        default_out = self.settings.value(
            f"eo_downloader/{self.PROVIDER_KEY.lower()}_out_dir",
            str(Path.home() / "Downloads" / f"EO_{self.PROVIDER_KEY}"),
        )
        self.output_dir_widget.setFilePath(default_out)
        self.params_form.addRow("Download Folder:", self.output_dir_widget)

        self.main_layout.addWidget(self.params_box)

        # 3. Search & Selection Toolbar
        search_bar = QHBoxLayout()
        search_lbl = self.SEARCH_BUTTON_TEXT or f"Search Available {self.PROVIDER_KEY} Scenes"
        self.btn_search = QPushButton(search_lbl, self)
        self.btn_search.clicked.connect(self._on_search_clicked)

        self.btn_select_all = QPushButton("Select All Visible", self)
        self.btn_select_all.clicked.connect(lambda: self._set_all_rows_checked(True))

        self.btn_clear_sel = QPushButton("Clear Selection", self)
        self.btn_clear_sel.clicked.connect(lambda: self._set_all_rows_checked(False))

        self.count_label = QLabel("0 items listed", self)
        search_bar.addWidget(self.btn_search)
        search_bar.addWidget(self.btn_select_all)
        search_bar.addWidget(self.btn_clear_sel)
        search_bar.addStretch(1)
        search_bar.addWidget(self.count_label)
        self.main_layout.addLayout(search_bar)

        self.table_filter_edit: QLineEdit | None = None
        if self.ENABLE_TABLE_FILTER:
            filter_bar = QHBoxLayout()
            filter_bar.addWidget(QLabel("Search / Filter Layers:", self))
            self.table_filter_edit = QLineEdit(self)
            self.table_filter_edit.setPlaceholderText(
                "Type keyword to filter layers by title, name, or keyword (e.g. basin, tank, canal, district)..."
            )
            self.table_filter_edit.setClearButtonEnabled(True)
            self.table_filter_edit.textChanged.connect(self._apply_table_filter)
            filter_bar.addWidget(self.table_filter_edit)
            self.main_layout.addLayout(filter_bar)

        # 4. Results Table
        self.results_table = QTableWidget(0, 6, self)
        self.results_table.setHorizontalHeaderLabels(self._get_table_headers())
        self.results_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.results_table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.results_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.results_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self.main_layout.addWidget(self.results_table)

        # 5. Download Action Bar + Progress + Log
        dl_bar = QHBoxLayout()
        self.chk_load_qgis = QCheckBox(self.LOAD_QGIS_CHECKBOX_TEXT, self)
        self.chk_load_qgis.setChecked(self.PROVIDER_KEY in {"SRTM", "Landsat", "Sentinel", "IMD", "WFS"})

        self.btn_download = QPushButton(self.DOWNLOAD_BUTTON_TEXT, self)
        self.btn_download.setEnabled(False)
        self.btn_download.clicked.connect(self._on_download_clicked)

        self.btn_cancel = QPushButton("Cancel Task", self)
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self._on_cancel_clicked)

        dl_bar.addWidget(self.chk_load_qgis)
        dl_bar.addStretch(1)
        dl_bar.addWidget(self.btn_download)
        dl_bar.addWidget(self.btn_cancel)
        self.main_layout.addLayout(dl_bar)

        self.progress_bar = QProgressBar(self)
        self.progress_bar.setRange(0, 100)
        self.main_layout.addWidget(self.progress_bar)

        self.log_console = QTextEdit(self)
        self.log_console.setReadOnly(True)
        self.log_console.setMaximumHeight(115)
        self.main_layout.addWidget(self.log_console)

    # --- Subclass Hooks ---
    def _get_table_headers(self) -> list[str]:
        return [
            "Select",
            "Scene / Product ID",
            "Mission / Dataset",
            "Acquisition Date",
            "Cloud Cover (%)",
            "Approx. Size (MB)",
        ]

    def _format_row_cells(self, item: SatelliteSceneItem) -> tuple[str, str, str, str, str]:
        cloud_str = f"{item.cloud_cover:.1f}%" if item.cloud_cover is not None else "N/A"
        size_str = f"{item.size_mb:.1f}" if item.size_mb is not None else "Bundle"
        return (
            item.title,
            f"{item.platform} ({item.dataset_name})",
            item.acquisition_date,
            cloud_str,
            size_str,
        )

    def _build_credentials_ui(self, form: QFormLayout) -> None:
        raise NotImplementedError

    def _build_provider_filters_ui(self, form: QFormLayout) -> None:
        pass

    def _collect_search_params(self, aoi: AoiExtent) -> dict[str, object]:
        raise NotImplementedError

    def _collect_auth_params(self) -> dict[str, object]:
        raise NotImplementedError

    def _save_provider_settings(self) -> None:
        pass

    def _secret_values(self) -> dict[str, str]:
        """Credentials to persist in the auth DB (username/password/token...). Override per provider."""
        return {}

    # --- Login Test ---
    def _on_test_login_clicked(self) -> None:
        if self.active_auth_task is not None:
            return
        try:
            self._save_common_settings()
            auth_params = self._collect_auth_params()
        except Exception as exc:
            QMessageBox.warning(self, "Missing Credentials", str(exc))
            return

        self.btn_test_login.setEnabled(False)
        self.auth_status_label.setText("Verifying login...")
        task = AuthTestTask(self.PROVIDER_KEY, auth_params)
        self.active_auth_task = task
        task.testCompleted.connect(self._on_test_login_ok)
        task.testFailed.connect(self._on_test_login_fail)
        QgsApplication.taskManager().addTask(task)

    def _on_test_login_ok(self, msg: str) -> None:
        self.active_auth_task = None
        self.btn_test_login.setEnabled(True)
        self.auth_status_label.setText("Login OK")
        self.log_console.append(f"[Auth Success] {msg}")

    def _on_test_login_fail(self, err: str) -> None:
        self.active_auth_task = None
        self.btn_test_login.setEnabled(True)
        self.auth_status_label.setText("Login Failed")
        self.log_console.append(f"[Auth Error] {err}")
        QMessageBox.critical(self, f"{self.PROVIDER_KEY} Login Failed", err)

    # --- AOI & Persistence ---
    def _toggle_aoi_source(self, file_checked: bool) -> None:
        self.aoi_file_widget.setEnabled(file_checked)
        self.aoi_layer_combo.setEnabled(not file_checked)

    def _resolve_aoi(self) -> AoiExtent:
        if self.radio_aoi_file.isChecked():
            shp = self.aoi_file_widget.filePath().strip()
            aoi = extract_aoi_extent(shapefile_path=shp)
            self.settings.setValue("eo_downloader/last_aoi_shp", shp)
            return aoi
        lyr = self.aoi_layer_combo.currentLayer()
        return extract_aoi_extent(vector_layer=lyr)

    def _save_common_settings(self) -> None:
        out_dir = self.output_dir_widget.filePath().strip()
        if out_dir:
            self.settings.setValue(f"eo_downloader/{self.PROVIDER_KEY.lower()}_out_dir", out_dir)
        if self.SHOW_TEMPORAL_FILTERS and self.SHOW_CLOUD_FILTER:
            self.settings.setValue("eo_downloader/max_cloud", int(self.cloud_spin.value()))
        self._save_provider_settings()
        self._persist_secrets()

    def _persist_secrets(self) -> None:
        if not self.REQUIRES_LOGIN:
            return
        remember = self.chk_remember.isChecked()
        self.settings.setValue(f"imti_gis_toolkit/remember_{self.PROVIDER_KEY.lower()}", remember)
        if remember:
            if not self.secrets.save(self._secret_values()):
                log_warning(
                    f"{self.PROVIDER_KEY}: credentials were not stored (QGIS master password not provided "
                    "or authentication database unavailable). They remain valid for this session only."
                )
        else:
            self.secrets.clear()

    # --- Search Execution ---
    def _on_search_clicked(self) -> None:
        if self.active_search_task is not None or self.active_download_task is not None:
            self.log_console.append("A background task is already running...")
            return

        try:
            aoi = self._resolve_aoi()
            self._last_search_aoi = aoi
            self._save_common_settings()
            params = self._collect_search_params(aoi)
        except Exception as exc:
            QMessageBox.warning(self, "Invalid Search Input", str(exc))
            return

        self.results_table.setRowCount(0)
        self.btn_download.setEnabled(False)
        self.btn_search.setEnabled(False)
        self.btn_cancel.setEnabled(True)
        self.progress_bar.setValue(10)
        self.log_console.append(
            f"AOI '{aoi.source_label}' (WGS84 bbox: {aoi.bbox_csv}) -> Starting {self.PROVIDER_KEY} search..."
        )

        task = CatalogSearchTask(self.PROVIDER_KEY, params)
        self.active_search_task = task
        task.progressChanged.connect(lambda val: self.progress_bar.setValue(int(round(val))))
        task.statusMessage.connect(self.log_console.append)
        task.searchCompleted.connect(self._on_search_completed)
        task.searchFailed.connect(self._on_search_failed)
        task.canceledByUser.connect(self._on_task_canceled)
        QgsApplication.taskManager().addTask(task)

    def _on_search_completed(self, items: list[SatelliteSceneItem]) -> None:
        self.active_search_task = None
        self.btn_search.setEnabled(True)
        self.btn_cancel.setEnabled(False)
        self.progress_bar.setValue(100)

        init_state = Qt.CheckState.Checked if self.DEFAULT_SELECT_ALL_ON_SEARCH else Qt.CheckState.Unchecked
        self.results_table.setRowCount(len(items))
        for row, item in enumerate(items):
            chk_item = QTableWidgetItem()
            chk_item.setFlags(
                Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
            )
            chk_item.setCheckState(init_state)
            chk_item.setData(Qt.ItemDataRole.UserRole, item)

            c1, c2, c3, c4, c5 = self._format_row_cells(item)
            self.results_table.setItem(row, 0, chk_item)
            self.results_table.setItem(row, 1, QTableWidgetItem(c1))
            self.results_table.setItem(row, 2, QTableWidgetItem(c2))
            self.results_table.setItem(row, 3, QTableWidgetItem(c3))
            self.results_table.setItem(row, 4, QTableWidgetItem(c4))
            self.results_table.setItem(row, 5, QTableWidgetItem(c5))

        if self.table_filter_edit is not None and self.table_filter_edit.text().strip():
            self._apply_table_filter(self.table_filter_edit.text())
        else:
            self.count_label.setText(f"{len(items)} item(s) listed")

        self.btn_download.setEnabled(len(items) > 0)
        self.log_console.append(f"Listed {len(items)} {self.PROVIDER_KEY} item(s).")

    def _apply_table_filter(self, query_text: str) -> None:
        needle = query_text.strip().lower()
        total = self.results_table.rowCount()
        visible = 0
        for row in range(total):
            if not needle:
                self.results_table.setRowHidden(row, False)
                visible += 1
                continue

            row_blob_parts: list[str] = []
            for col in range(1, self.results_table.columnCount()):
                cell = self.results_table.item(row, col)
                if cell is not None:
                    row_blob_parts.append(cell.text().lower())
            chk = self.results_table.item(row, 0)
            if chk is not None:
                obj = chk.data(Qt.ItemDataRole.UserRole)
                if isinstance(obj, SatelliteSceneItem) and obj.extra:
                    abstract_txt = str(obj.extra.get("abstract", "")).lower()
                    if abstract_txt:
                        row_blob_parts.append(abstract_txt)

            matched = needle in " ".join(row_blob_parts)
            self.results_table.setRowHidden(row, not matched)
            if matched:
                visible += 1

        if needle:
            self.count_label.setText(f"Showing {visible} of {total} item(s)")
        else:
            self.count_label.setText(f"{total} item(s) listed")

    def _on_search_failed(self, err: str) -> None:
        self.active_search_task = None
        self.btn_search.setEnabled(True)
        self.btn_cancel.setEnabled(False)
        self.progress_bar.setValue(0)
        self.log_console.append(f"[ERROR] {err}")
        QMessageBox.critical(self, f"{self.PROVIDER_KEY} Search Failed", err)

    def _set_all_rows_checked(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for row in range(self.results_table.rowCount()):
            if checked and self.results_table.isRowHidden(row):
                continue
            cell = self.results_table.item(row, 0)
            if cell is not None:
                cell.setCheckState(state)

    def _get_checked_items(self) -> list[SatelliteSceneItem]:
        selected: list[SatelliteSceneItem] = []
        for row in range(self.results_table.rowCount()):
            cell = self.results_table.item(row, 0)
            if cell is not None and cell.checkState() == Qt.CheckState.Checked:
                scene_obj = cell.data(Qt.ItemDataRole.UserRole)
                if isinstance(scene_obj, SatelliteSceneItem):
                    selected.append(scene_obj)
        return selected

    # --- Batch Download Execution ---
    def _on_download_clicked(self) -> None:
        if self.active_search_task is not None or self.active_download_task is not None:
            self.log_console.append("Another task is already running...")
            return

        selected_items = self._get_checked_items()
        if not selected_items:
            QMessageBox.information(
                self,
                "No Items Selected",
                "Please check at least one row in the list before clicking Download.",
            )
            return

        out_dir = self.output_dir_widget.filePath().strip()
        if not out_dir:
            QMessageBox.warning(self, "Missing Download Folder", "Please select a destination folder.")
            return

        try:
            self._save_common_settings()
            auth_params = self._collect_auth_params()
            if auth_params.get("clip_to_aoi") and auth_params.get("aoi") is None:
                auth_params["aoi"] = self._resolve_aoi()
        except Exception as exc:
            QMessageBox.warning(self, "Invalid Parameters", str(exc))
            return

        self.btn_search.setEnabled(False)
        self.btn_download.setEnabled(False)
        self.btn_cancel.setEnabled(True)
        self.progress_bar.setValue(2)
        self.log_console.append(
            f"Processing {len(selected_items)} selected {self.PROVIDER_KEY} item(s) -> {out_dir}"
        )

        task = BatchDownloadTask(self.PROVIDER_KEY, selected_items, out_dir, auth_params)
        self.active_download_task = task
        task.progressChanged.connect(lambda val: self.progress_bar.setValue(int(round(val))))
        task.statusMessage.connect(self.log_console.append)
        task.downloadCompleted.connect(self._on_download_completed)
        task.downloadFailed.connect(self._on_download_failed)
        task.canceledByUser.connect(self._on_task_canceled)
        QgsApplication.taskManager().addTask(task)

    def _paths_to_autoload(self, saved_paths: list[str]) -> list[str]:
        """Which saved files to add to the QGIS project (override per provider)."""
        return saved_paths

    def _on_download_completed(self, saved_paths: list[str]) -> None:
        self.active_download_task = None
        self.btn_search.setEnabled(True)
        self.btn_download.setEnabled(True)
        self.btn_cancel.setEnabled(False)
        self.progress_bar.setValue(100)

        self.log_console.append(f"[Completed] Saved {len(saved_paths)} file(s):")
        for sp in saved_paths[:30]:
            self.log_console.append(f"  -> {sp}")
        if len(saved_paths) > 30:
            self.log_console.append(f"  ... and {len(saved_paths) - 30} more file(s).")

        if self.chk_load_qgis.isChecked() and self.iface is not None:
            loadable = self._paths_to_autoload(saved_paths)
            to_load = loadable[: self.MAX_AUTO_LOAD_LAYERS]
            if len(loadable) > self.MAX_AUTO_LOAD_LAYERS:
                self.log_console.append(
                    f"[Note] Auto-loaded first {self.MAX_AUTO_LOAD_LAYERS} of {len(loadable)} layers into QGIS map to prevent UI slowdown."
                )
            for sp in to_load:
                p = Path(sp)
                suf = p.suffix.lower()
                if suf in {".tif", ".tiff", ".hgt", ".vrt"}:
                    self.iface.addRasterLayer(str(p), p.stem)
                elif suf == ".zip" and not p.name.upper().endswith(".SAFE.ZIP"):
                    vsi_path = f"/vsizip/{p}"
                    self.iface.addRasterLayer(vsi_path, p.stem)
                elif suf in {".gpkg", ".shp", ".geojson", ".json"}:
                    self.iface.addVectorLayer(str(p), p.stem, "ogr")

        QMessageBox.information(
            self,
            f"{self.PROVIDER_KEY} Export Complete",
            f"Successfully created {len(saved_paths)} file(s) in:\n{self.output_dir_widget.filePath()}",
        )

    def _on_download_failed(self, err: str) -> None:
        self.active_download_task = None
        self.btn_search.setEnabled(True)
        self.btn_download.setEnabled(True)
        self.btn_cancel.setEnabled(False)
        self.progress_bar.setValue(0)
        self.log_console.append(f"[Download Error] {err}")
        QMessageBox.critical(self, f"{self.PROVIDER_KEY} Download Failed", err)

    def _on_task_canceled(self) -> None:
        """Reset the UI after a user cancellation (no error dialog - cancelling is not a failure)."""
        self.active_search_task = None
        self.active_download_task = None
        self.btn_search.setEnabled(True)
        self.btn_download.setEnabled(self.results_table.rowCount() > 0)
        self.btn_cancel.setEnabled(False)
        self.progress_bar.setValue(0)
        self.log_console.append("Task canceled.")

    def _on_cancel_clicked(self) -> None:
        if self.active_search_task:
            self.active_search_task.cancel()
        if self.active_download_task:
            self.active_download_task.cancel()
        self.log_console.append("Cancellation requested...")
