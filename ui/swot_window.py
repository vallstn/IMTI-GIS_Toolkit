"""SWOT lake observations for tanks: login, tank layer (with tank_id field), download folder, results folder."""

from __future__ import annotations


from qgis.core import (
    NULL,
    Qgis,
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsProject,
    QgsVectorLayer,
)
from qgis.gui import QgsFieldComboBox, QgsFileWidget, QgsMapLayerComboBox
from qgis.PyQt.QtCore import QDate, Qt, QUrl
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QDateEdit,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..core.credentials import SecretStore
from ..core.logging_utils import log_warning
from ..core.swot import SWOT_SHORT_NAMES, SwotFilters, TankGeom
from ..core.swot_tasks import SwotDownloadTask, SwotProcessTask

_KEY = "imti_gis_toolkit/swot"
_VECTOR_FILTER = "Vector files (*.shp *.gpkg *.geojson *.json *.fgb *.kml *.gml);;All files (*)"


class SwotWindow(QDialog):
    """Two-step workflow: (1) download LakeSP granules, (2) match them to the tank polygons."""

    PROVIDER_KEY = "SWOT"

    def __init__(self, iface, parent=None) -> None:
        super().__init__(parent, Qt.WindowType.Window)
        self.iface = iface
        self.setWindowTitle("IMTI-GIS Toolkit - SWOT Tank Water Levels (PO.DAAC)")
        self.resize(780, 860)
        from qgis.core import QgsSettings

        self.settings = QgsSettings()
        self.secrets = SecretStore(self.PROVIDER_KEY, self.settings)
        saved = self.secrets.load() if self.secrets.config_id() else {}
        self._task = None
        self._chain = False

        outer = QVBoxLayout(self)
        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        body = QWidget()
        lay = QVBoxLayout(body)
        scroll.setWidget(body)
        outer.addWidget(scroll, 1)

        # 1. credentials ---------------------------------------------------------------
        box = QGroupBox("1. NASA Earthdata login (free account, PO.DAAC access)")
        form = QFormLayout(box)
        self.user_edit = QLineEdit(saved.get("username", ""), box)
        self.pass_edit = QLineEdit(saved.get("password", ""), box)
        self.pass_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.chk_remember = QCheckBox("Remember credentials (encrypted in the QGIS authentication database)", box)
        self.chk_remember.setChecked(bool(saved) or self.settings.value(f"{_KEY}/remember", True, type=bool))
        form.addRow("Username:", self.user_edit)
        form.addRow("Password:", self.pass_edit)
        form.addRow("", self.chk_remember)
        hint = QLabel(
            'Authorize the "PO.DAAC Data Pool" application once in your profile at '
            "urs.earthdata.nasa.gov (Applications -> Authorized Apps).",
            box,
        )
        hint.setWordWrap(True)
        form.addRow("", hint)
        lay.addWidget(box)

        # 2. tanks ------------------------------------------------------------------------
        box = QGroupBox("2. Tank layer (polygons with a tank_id field)")
        form = QFormLayout(box)
        self.tank_combo = QgsMapLayerComboBox(box)
        self.tank_combo.setFilters(Qgis.LayerFilter.PolygonLayer)
        self.tank_file = QgsFileWidget(box)
        self.tank_file.setStorageMode(QgsFileWidget.StorageMode.GetFile)
        self.tank_file.setFilter(_VECTOR_FILTER)
        self.field_combo = QgsFieldComboBox(box)
        self.chk_format_ids = QCheckBox("Format numeric ids as T01, T02 ... (as expected by tank_levels.py)", box)
        self.chk_format_ids.setChecked(self.settings.value(f"{_KEY}/format_ids", True, type=bool))
        self.pad_spin = QDoubleSpinBox(box)
        self.pad_spin.setRange(0.0, 1.0)
        self.pad_spin.setDecimals(3)
        self.pad_spin.setSingleStep(0.005)
        self.pad_spin.setValue(self.settings.value(f"{_KEY}/pad", 0.02, type=float))
        self.pad_spin.setSuffix(" deg")
        form.addRow("Project layer:", self.tank_combo)
        form.addRow("...or upload file:", self.tank_file)
        form.addRow("Tank id field:", self.field_combo)
        form.addRow("", self.chk_format_ids)
        form.addRow("Search padding around tanks:", self.pad_spin)
        lay.addWidget(box)
        self.tank_combo.layerChanged.connect(self._on_layer_changed)
        self.tank_file.fileChanged.connect(self._on_tank_file)
        self._on_layer_changed(self.tank_combo.currentLayer())

        # 3. folders ----------------------------------------------------------------------
        box = QGroupBox("3. Folders")
        form = QFormLayout(box)
        home = QgsProject.instance().homePath() or ""
        self.raw_dir = QgsFileWidget(box)
        self.raw_dir.setStorageMode(QgsFileWidget.StorageMode.GetDirectory)
        self.raw_dir.setFilePath(self.settings.value(f"{_KEY}/raw_dir", f"{home}/swot/raw" if home else ""))
        self.out_dir = QgsFileWidget(box)
        self.out_dir.setStorageMode(QgsFileWidget.StorageMode.GetDirectory)
        self.out_dir.setFilePath(self.settings.value(f"{_KEY}/out_dir", f"{home}/swot" if home else ""))
        form.addRow("Download folder (granules):", self.raw_dir)
        form.addRow("Results folder (CSV):", self.out_dir)
        lay.addWidget(box)

        # 4. search + filters -------------------------------------------------------------
        box = QGroupBox("4. Search period and quality filters")
        form = QFormLayout(box)
        self.start_edit = QDateEdit(box)
        self.end_edit = QDateEdit(box)
        for w in (self.start_edit, self.end_edit):
            w.setCalendarPopup(True)
            w.setDisplayFormat("yyyy-MM-dd")
        self.start_edit.setDate(QDate.fromString(self.settings.value(f"{_KEY}/start", "2023-08-01"), "yyyy-MM-dd"))
        self.end_edit.setDate(QDate.currentDate())
        self.names_edit = QLineEdit(self.settings.value(f"{_KEY}/short_names", ", ".join(SWOT_SHORT_NAMES)), box)
        self.names_edit.setToolTip("CMR collection short names (comma separated). Change them if NASA publishes a new version.")
        self.buffer_spin = self._dspin(box, 0, 500, 30.0, " m", f"{_KEY}/buffer")
        self.inside_spin = self._dspin(box, 0, 1, 0.5, "", f"{_KEY}/min_inside", step=0.05)
        self.quality_spin = QSpinBox(box)
        self.quality_spin.setRange(0, 3)
        self.quality_spin.setValue(self.settings.value(f"{_KEY}/max_quality", 1, type=int))
        self.dark_spin = self._dspin(box, 0, 1, 0.6, "", f"{_KEY}/max_dark", step=0.05)
        self.wseu_spin = self._dspin(box, 0.01, 50, 1.0, " m", f"{_KEY}/max_wse_u")
        self.chk_partial = QCheckBox("Keep lakes only partly covered by the swath", box)
        self.chk_partial.setChecked(self.settings.value(f"{_KEY}/keep_partial", False, type=bool))
        form.addRow("From:", self.start_edit)
        form.addRow("To:", self.end_edit)
        form.addRow("Collections:", self.names_edit)
        form.addRow("Tank buffer for matching:", self.buffer_spin)
        form.addRow("Min. share inside tank:", self.inside_spin)
        form.addRow("Max quality flag (0 good ... 3 bad):", self.quality_spin)
        form.addRow("Max dark-water fraction:", self.dark_spin)
        form.addRow("Max height uncertainty:", self.wseu_spin)
        form.addRow("", self.chk_partial)
        self.chk_load = QCheckBox("Load the result tables into QGIS when finished", box)
        self.chk_load.setChecked(self.settings.value(f"{_KEY}/load_results", True, type=bool))
        form.addRow("", self.chk_load)
        note = QLabel(
            "SWOT resolves water bodies of about 6 ha or more, so expect results for the largest tanks, mostly after "
            "the monsoons. Heights are metres above the EGM2008 geoid (record starts in 2023).",
            box,
        )
        note.setWordWrap(True)
        form.addRow("", note)
        lay.addWidget(box)
        lay.addStretch(1)

        # buttons / progress / log --------------------------------------------------------
        row = QHBoxLayout()
        self.btn_download = QPushButton("1. Download granules", self)
        self.btn_process = QPushButton("2. Extract && match to tanks", self)
        self.btn_both = QPushButton("Run 1 + 2", self)
        self.btn_cancel = QPushButton("Cancel", self)
        self.btn_cancel.setEnabled(False)
        for b in (self.btn_download, self.btn_process, self.btn_both, self.btn_cancel):
            row.addWidget(b)
        outer.addLayout(row)
        self.progress = QProgressBar(self)
        outer.addWidget(self.progress)
        self.log_box = QPlainTextEdit(self)
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumBlockCount(2000)
        self.log_box.setMinimumHeight(140)
        outer.addWidget(self.log_box)

        self.btn_download.clicked.connect(lambda: self._start_download(chain=False))
        self.btn_process.clicked.connect(self._start_process)
        self.btn_both.clicked.connect(lambda: self._start_download(chain=True))
        self.btn_cancel.clicked.connect(self._cancel)

    # ------------------------------------------------------------------ helpers
    def _dspin(self, parent, lo, hi, default, suffix, key, step=1.0) -> QDoubleSpinBox:
        sp = QDoubleSpinBox(parent)
        sp.setRange(lo, hi)
        sp.setDecimals(2)
        sp.setSingleStep(step)
        sp.setSuffix(suffix)
        sp.setValue(self.settings.value(key, default, type=float))
        return sp

    def _append(self, msg: str) -> None:
        self.log_box.appendPlainText(msg)

    def _busy(self, busy: bool) -> None:
        for b in (self.btn_download, self.btn_process, self.btn_both):
            b.setEnabled(not busy)
        self.btn_cancel.setEnabled(busy)
        if not busy:
            self.progress.setValue(0)

    def _on_layer_changed(self, layer) -> None:
        self.field_combo.setLayer(layer)
        if layer is not None:
            names = [f.name() for f in layer.fields()]
            for cand in ("tank_id", "TANK_ID", "Tank_ID", "id", "ID"):
                if cand in names:
                    self.field_combo.setField(cand)
                    break

    def _on_tank_file(self, path: str) -> None:
        if not path:
            return
        name = path.replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0]
        layer = QgsVectorLayer(path, name, "ogr")
        if not layer.isValid():
            QMessageBox.warning(self, "SWOT", f"Cannot open '{path}' as a vector layer.")
            return
        QgsProject.instance().addMapLayer(layer)
        self.tank_combo.setLayer(layer)
        self._append(f"Tank layer loaded: {name}")

    # ------------------------------------------------------------------ collect inputs
    def _auth(self) -> dict:
        user, pwd = self.user_edit.text().strip(), self.pass_edit.text()
        if not user or not pwd:
            raise ValueError("Enter your NASA Earthdata username and password.")
        return {"username": user, "password": pwd}

    def _tank_layer(self):
        layer = self.tank_combo.currentLayer()
        field = self.field_combo.currentField()
        if layer is None:
            raise ValueError("Select (or upload) a tank polygon layer.")
        if not field:
            raise ValueError("Select the tank id field.")
        return layer, field

    def _tanks(self) -> tuple[list[TankGeom], str]:
        layer, field = self._tank_layer()
        tanks = []
        for feat in layer.getFeatures():
            geom = feat.geometry()
            val = feat[field]
            if geom is None or geom.isNull() or geom.isEmpty() or val is None or val == NULL:
                continue
            tanks.append(TankGeom(str(val), geom.asWkt()))
        if not tanks:
            raise ValueError(f"No valid tank polygons with a value in '{field}'.")
        return tanks, layer.crs().toWkt()

    def _bbox(self) -> tuple[float, float, float, float]:
        layer, _ = self._tank_layer()
        wgs = QgsCoordinateReferenceSystem("EPSG:4326")
        xform = QgsCoordinateTransform(layer.crs(), wgs, QgsProject.instance().transformContext())
        r = xform.transformBoundingBox(layer.extent())
        p = self.pad_spin.value()
        return (r.xMinimum() - p, r.yMinimum() - p, r.xMaximum() + p, r.yMaximum() + p)

    def _filters(self) -> SwotFilters:
        return SwotFilters(
            buffer_m=self.buffer_spin.value(), min_inside=self.inside_spin.value(), max_quality=self.quality_spin.value(),
            keep_partial=self.chk_partial.isChecked(), max_dark_frac=self.dark_spin.value(), max_wse_u_m=self.wseu_spin.value(),
            format_ids=self.chk_format_ids.isChecked(),
        )

    def _folders(self) -> tuple[str, str]:
        raw, out = self.raw_dir.filePath().strip(), self.out_dir.filePath().strip()
        if not raw:
            raise ValueError("Choose the download folder.")
        if not out:
            raise ValueError("Choose the results folder.")
        return raw, out

    def _save_settings(self) -> None:
        s = self.settings
        s.setValue(f"{_KEY}/raw_dir", self.raw_dir.filePath())
        s.setValue(f"{_KEY}/out_dir", self.out_dir.filePath())
        s.setValue(f"{_KEY}/short_names", self.names_edit.text())
        s.setValue(f"{_KEY}/start", self.start_edit.date().toString("yyyy-MM-dd"))
        s.setValue(f"{_KEY}/pad", self.pad_spin.value())
        s.setValue(f"{_KEY}/format_ids", self.chk_format_ids.isChecked())
        s.setValue(f"{_KEY}/buffer", self.buffer_spin.value())
        s.setValue(f"{_KEY}/min_inside", self.inside_spin.value())
        s.setValue(f"{_KEY}/max_quality", self.quality_spin.value())
        s.setValue(f"{_KEY}/max_dark", self.dark_spin.value())
        s.setValue(f"{_KEY}/max_wse_u", self.wseu_spin.value())
        s.setValue(f"{_KEY}/keep_partial", self.chk_partial.isChecked())
        s.setValue(f"{_KEY}/load_results", self.chk_load.isChecked())
        s.setValue(f"{_KEY}/remember", self.chk_remember.isChecked())
        if self.chk_remember.isChecked():
            if not self.secrets.save({"username": self.user_edit.text().strip(), "password": self.pass_edit.text()}):
                log_warning("SWOT: credentials were not stored (master password not provided); valid for this session only.")
        else:
            self.secrets.clear()

    # ------------------------------------------------------------------ actions
    def _run_task(self, task) -> None:
        self._task = task
        task.statusMessage.connect(self._append)
        task.progressChanged.connect(lambda v: self.progress.setValue(int(v)))
        task.canceledByUser.connect(self._on_canceled)
        self._busy(True)
        QgsApplication.taskManager().addTask(task)

    def _start_download(self, chain: bool) -> None:
        if self._task is not None:
            return
        try:
            auth = self._auth()
            self._tank_layer()
            raw, _out = self._folders()
            names = [n.strip() for n in self.names_edit.text().split(",") if n.strip()]
            if not names:
                raise ValueError("Enter at least one collection short name.")
            if chain:
                self._tanks()  # fail early, before a long download
            bbox = self._bbox()
        except ValueError as exc:
            QMessageBox.warning(self, "SWOT", str(exc))
            return
        self._save_settings()
        self._chain = chain
        task = SwotDownloadTask(
            auth, names, bbox, self.start_edit.date().toString("yyyy-MM-dd"), self.end_edit.date().toString("yyyy-MM-dd"), raw
        )
        task.downloadCompleted.connect(self._on_download_done)
        task.downloadFailed.connect(self._on_failed)
        self._append(f"Searching tank extent {', '.join(f'{v:.4f}' for v in bbox)} ...")
        self._run_task(task)

    def _on_download_done(self, paths: list) -> None:
        self._task = None
        self._busy(False)
        self._append(f"Download finished: {len(paths)} granule file(s).")
        if self._chain:
            self._chain = False
            self._start_process()

    def _start_process(self) -> None:
        if self._task is not None:
            return
        try:
            raw, out = self._folders()
            tanks, crs = self._tanks()
        except ValueError as exc:
            QMessageBox.warning(self, "SWOT", str(exc))
            return
        self._save_settings()
        task = SwotProcessTask(raw, tanks, crs, out, self._filters())
        task.processCompleted.connect(self._on_process_done)
        task.processFailed.connect(self._on_failed)
        self._append(f"Matching SWOT lakes to {len({t.tank_id for t in tanks})} tank id(s) ...")
        self._run_task(task)

    def _on_process_done(self, res) -> None:
        self._task = None
        self._busy(False)
        self._append(f"{res.kept} good observation(s) kept of {res.candidates} candidate(s).")
        for row in res.summary:
            self._append(
                f"  {row['tank_id']}: n={row['n']}  {row['first']} .. {row['last']}  "
                f"wse {row['wse_min']}..{row['wse_max']} m  max area {row['area_max_ha']} ha"
            )
        self._append(f"Wrote {res.obs_csv}")
        if res.kept and self.chk_load.isChecked():
            for path, title in ((res.obs_csv, "SWOT tank observations"), (res.summary_csv, "SWOT tank summary")):
                uri = QUrl.fromLocalFile(path).toString() + "?type=csv&delimiter=,&detectTypes=yes&geomType=none"
                layer = QgsVectorLayer(uri, title, "delimitedtext")
                if layer.isValid():
                    QgsProject.instance().addMapLayer(layer)
                else:
                    self._append(f"[Warning] Could not load {path} into QGIS.")
        if not res.kept:
            QMessageBox.information(self, "SWOT", "\n".join(res.messages) or "No observations matched the tanks.")

    def _on_failed(self, msg: str) -> None:
        self._task = None
        self._chain = False
        self._busy(False)
        QMessageBox.critical(self, "SWOT", msg)

    def _on_canceled(self) -> None:
        self._task = None
        self._chain = False
        self._busy(False)
        self._append("Task canceled.")

    def _cancel(self) -> None:
        if self._task is not None:
            self._task.cancel()


