import csv
import math
import numpy as np
from osgeo import gdal, ogr, osr
from qgis.PyQt.QtCore import QPointF, Qt
from qgis.PyQt.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from qgis.PyQt.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDockWidget,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)
from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsCoordinateTransformContext,
    QgsGeometry,
    QgsProject,
    QgsTask,
)
from qgis.gui import QgsMapLayerComboBox

from ..core.compat import is_cpp_alive
from ..core.gdal_utils import gdal_exceptions, ogr_memory_driver


def compute_elevation_area_storage(
    dem_path: str,
    polygon_geom: QgsGeometry,
    polygon_crs,
    step_m: float = 0.25,
    transform_context: QgsCoordinateTransformContext | None = None,
) -> list[dict]:
    """
    Rasterizes a tank or watershed polygon onto a DEM and computes Elevation-Area-Storage
    capacity increments using the conic frustum volume formula.

    Thread-safe: ``transform_context`` should be captured on the GUI thread (``QgsProject.instance()``
    must not be touched from a worker thread); it is only used when the polygon CRS differs from the DEM.
    """
    with gdal_exceptions():
        return _compute_elevation_area_storage(dem_path, polygon_geom, polygon_crs, step_m, transform_context)


def _compute_elevation_area_storage(dem_path, polygon_geom, polygon_crs, step_m, transform_context) -> list[dict]:
    ds = gdal.Open(dem_path, gdal.GA_ReadOnly)
    if ds is None:
        raise ValueError(f"Unable to open DEM raster: {dem_path}")

    band = ds.GetRasterBand(1)
    nodata = band.GetNoDataValue()
    gt = ds.GetGeoTransform()
    inv_gt = gdal.InvGeoTransform(gt)
    rows, cols = ds.RasterYSize, ds.RasterXSize

    dem_srs = osr.SpatialReference()
    dem_srs.ImportFromWkt(ds.GetProjection())
    dem_crs = QgsCoordinateReferenceSystem()
    dem_crs.createFromWkt(ds.GetProjection())

    geom = QgsGeometry(polygon_geom)
    if polygon_crs.isValid() and dem_crs.isValid() and polygon_crs != dem_crs:
        ct = QgsCoordinateTransform(polygon_crs, dem_crs, transform_context or QgsCoordinateTransformContext())
        geom.transform(ct)

    bbox = geom.boundingBox()
    c0, r0 = gdal.ApplyGeoTransform(inv_gt, bbox.xMinimum(), bbox.yMaximum())
    c1, r1 = gdal.ApplyGeoTransform(inv_gt, bbox.xMaximum(), bbox.yMinimum())
    c_min = max(0, int(math.floor(min(c0, c1))))
    c_max = min(cols, int(math.ceil(max(c0, c1))) + 1)
    r_min = max(0, int(math.floor(min(r0, r1))))
    r_max = min(rows, int(math.ceil(max(r0, r1))) + 1)

    sub_cols = c_max - c_min
    sub_rows = r_max - r_min
    if sub_cols <= 0 or sub_rows <= 0:
        ds = None
        raise ValueError("Selected polygon does not overlap the DEM extent.")

    dem_sub = band.ReadAsArray(c_min, r_min, sub_cols, sub_rows).astype(np.float64)
    sub_gt = (
        gt[0] + c_min * gt[1] + r_min * gt[2],
        gt[1],
        gt[2],
        gt[3] + c_min * gt[4] + r_min * gt[5],
        gt[4],
        gt[5],
    )

    mem_drv = gdal.GetDriverByName("MEM")
    mask_ds = mem_drv.Create("", sub_cols, sub_rows, 1, gdal.GDT_Byte)
    mask_ds.SetGeoTransform(sub_gt)
    mask_ds.SetProjection(ds.GetProjection())

    ogr_drv = ogr_memory_driver()
    ogr_ds = ogr_drv.CreateDataSource("poly")
    ogr_lyr = ogr_ds.CreateLayer("poly", srs=dem_srs, geom_type=ogr.wkbMultiPolygon)
    ogr_feat = ogr.Feature(ogr_lyr.GetLayerDefn())
    ogr_feat.SetGeometry(ogr.CreateGeometryFromWkt(geom.asWkt()))
    ogr_lyr.CreateFeature(ogr_feat)

    gdal.RasterizeLayer(mask_ds, [1], ogr_lyr, burn_values=[1], options=["ALL_TOUCHED=FALSE"])
    poly_mask = mask_ds.GetRasterBand(1).ReadAsArray() == 1

    ds = None
    mask_ds = None
    ogr_ds = None

    valid = poly_mask & np.isfinite(dem_sub)
    if nodata is not None:
        valid &= dem_sub != nodata

    elevs = dem_sub[valid]
    if elevs.size == 0:
        raise ValueError("No valid DEM pixels found inside the selected polygon.")

    px_x_m = abs(gt[1])
    px_y_m = abs(gt[5])
    if dem_crs.isGeographic():
        center_lat = bbox.center().y()
        px_x_m *= 111320.0 * max(0.1, math.cos(math.radians(center_lat)))
        px_y_m *= 110540.0
    pixel_area_m2 = px_x_m * px_y_m

    z_min = float(np.min(elevs))
    z_max = float(np.max(elevs))
    if z_max - z_min < 1e-6:
        levels = np.array([z_min])
    else:
        n_steps = int(math.ceil((z_max - z_min) / max(1e-4, step_m)))
        levels = np.linspace(z_min, z_min + n_steps * step_m, n_steps + 1)
        if levels[-1] > z_max:
            levels[-1] = z_max

    table = []
    cum_vol_m3 = 0.0
    prev_z = None
    prev_area_m2 = 0.0

    for z in levels:
        area_m2 = float(np.sum(elevs <= z)) * pixel_area_m2
        if prev_z is None:
            inc_vol_m3 = 0.0
        else:
            dz = float(z - prev_z)
            inc_vol_m3 = (dz / 3.0) * (prev_area_m2 + area_m2 + math.sqrt(max(0.0, prev_area_m2 * area_m2)))
        cum_vol_m3 += inc_vol_m3
        table.append(
            {
                "elevation_m": round(float(z), 3),
                "area_m2": round(area_m2, 2),
                "area_ha": round(area_m2 / 10000.0, 4),
                "inc_vol_m3": round(inc_vol_m3, 2),
                "cum_vol_m3": round(cum_vol_m3, 2),
                "cum_vol_ham": round(cum_vol_m3 / 10000.0, 4),
                "cum_vol_mcm": round(cum_vol_m3 / 1_000_000.0, 6),
            }
        )
        prev_z = z
        prev_area_m2 = area_m2

    return table


class HypsometricChartCanvas(QWidget):
    """Dual Qt5/Qt6 pure-QPainter hypsometric chart plotting Elevation vs. Area & Storage."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(230)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMouseTracking(True)
        self._data: list[dict] = []
        self._hover_idx: int | None = None

    def set_data(self, rows: list[dict]):
        self._data = rows
        self._hover_idx = None
        self.update()

    def mouseMoveEvent(self, event):
        if not self._data:
            return
        x = event.position().x() if hasattr(event, "position") else float(event.pos().x())
        left, right = 54.0, float(self.width() - 54)
        plot_w = max(1.0, right - left)
        frac = max(0.0, min(1.0, (x - left) / plot_w))
        idx = int(round(frac * (len(self._data) - 1)))
        if idx != self._hover_idx:
            self._hover_idx = idx
            self.update()

    def leaveEvent(self, event):
        self._hover_idx = None
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        painter.fillRect(0, 0, w, h, QColor("#0f172a"))

        left, right, top, bottom = 54, w - 54, 28, h - 34
        plot_w = max(10, right - left)
        plot_h = max(10, bottom - top)

        painter.setPen(QPen(QColor("#1e293b"), 1))
        for i in range(5):
            gy = top + int(plot_h * i / 4.0)
            painter.drawLine(left, gy, right, gy)

        painter.setPen(QPen(QColor("#64748b"), 1.5))
        painter.drawLine(left, top, left, bottom)
        painter.drawLine(right, top, right, bottom)
        painter.drawLine(left, bottom, right, bottom)

        font_sm = QFont("Sans", 8)
        painter.setFont(font_sm)

        if len(self._data) < 2:
            painter.setPen(QColor("#94a3b8"))
            painter.drawText(
                left,
                top,
                plot_w,
                plot_h,
                Qt.AlignmentFlag.AlignCenter,
                "Select a DEM & Tank/Watershed Polygon, then click Compute",
            )
            return

        elevs = [r["elevation_m"] for r in self._data]
        areas = [r["area_ha"] for r in self._data]
        vols = [r["cum_vol_ham"] for r in self._data]

        z_min, z_max = min(elevs), max(elevs)
        z_span = max(1e-6, z_max - z_min)
        max_area = max(1e-6, max(areas))
        max_vol = max(1e-6, max(vols))

        def to_xy_area(z_val: float, a_val: float) -> QPointF:
            px = left + ((z_val - z_min) / z_span) * plot_w
            py = bottom - (a_val / max_area) * plot_h
            return QPointF(px, py)

        def to_xy_vol(z_val: float, v_val: float) -> QPointF:
            px = left + ((z_val - z_min) / z_span) * plot_w
            py = bottom - (v_val / max_vol) * plot_h
            return QPointF(px, py)

        area_path = QPainterPath()
        for i, row in enumerate(self._data):
            pt = to_xy_area(row["elevation_m"], row["area_ha"])
            if i == 0:
                area_path.moveTo(pt)
            else:
                area_path.lineTo(pt)
        painter.setPen(QPen(QColor("#38bdf8"), 2.4))
        painter.drawPath(area_path)

        vol_path = QPainterPath()
        for i, row in enumerate(self._data):
            pt = to_xy_vol(row["elevation_m"], row["cum_vol_ham"])
            if i == 0:
                vol_path.moveTo(pt)
            else:
                vol_path.lineTo(pt)
        vol_pen = QPen(QColor("#34d399"), 2.2)
        vol_pen.setStyle(Qt.PenStyle.DashLine)
        painter.setPen(vol_pen)
        painter.drawPath(vol_path)

        painter.setPen(QColor("#38bdf8"))
        painter.drawText(6, 18, f"Area: {max_area:.2f} ha")
        painter.setPen(QColor("#34d399"))
        painter.drawText(w - 115, 18, f"Vol: {max_vol:.2f} ha-m")

        painter.setPen(QColor("#cbd5e1"))
        painter.drawText(left, bottom + 18, f"{z_min:.1f} m")
        painter.drawText(right - 46, bottom + 18, f"{z_max:.1f} m")
        painter.drawText(left + plot_w // 2 - 36, bottom + 18, "Elevation (m)")

        if self._hover_idx is not None and 0 <= self._hover_idx < len(self._data):
            hr = self._data[self._hover_idx]
            pt_a = to_xy_area(hr["elevation_m"], hr["area_ha"])
            pt_v = to_xy_vol(hr["elevation_m"], hr["cum_vol_ham"])

            cross_pen = QPen(QColor("#facc15"), 1.0)
            cross_pen.setStyle(Qt.PenStyle.DotLine)
            painter.setPen(cross_pen)
            painter.drawLine(int(pt_a.x()), top, int(pt_a.x()), bottom)

            painter.setBrush(QColor("#38bdf8"))
            painter.drawEllipse(pt_a, 4.0, 4.0)
            painter.setBrush(QColor("#34d399"))
            painter.drawEllipse(pt_v, 4.0, 4.0)

            tip = f"Elev {hr['elevation_m']:.2f}m | Area {hr['area_ha']:.2f}ha | Vol {hr['cum_vol_ham']:.2f}ha-m"
            painter.setPen(QColor("#facc15"))
            painter.drawText(left + 4, top + 14, tip)


class HydroHypsometricDockWidget(QDockWidget):
    """Dockable panel for computing Elevation-Area-Storage capacity tables & hypsometric curves."""

    def __init__(self, iface, parent=None):
        super().__init__("HydroRS Elevation-Area-Storage", parent)
        self.iface = iface
        self.setObjectName("HydroHypsometricDockWidget")
        self.setAllowedAreas(Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea)
        self._rows: list[dict] = []
        self._task: QgsTask | None = None
        self._build_ui()

    def _build_ui(self):
        container = QWidget(self)
        layout = QVBoxLayout(container)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        form = QFormLayout()
        self.dem_combo = QgsMapLayerComboBox(container)
        self.dem_combo.setFilters(Qgis.LayerFilter.RasterLayer)
        form.addRow("Conditioned DEM:", self.dem_combo)

        self.poly_combo = QgsMapLayerComboBox(container)
        self.poly_combo.setFilters(Qgis.LayerFilter.PolygonLayer)
        form.addRow("Tank / Watershed:", self.poly_combo)

        self.step_spin = QDoubleSpinBox(container)
        self.step_spin.setRange(0.05, 50.0)
        self.step_spin.setSingleStep(0.25)
        self.step_spin.setDecimals(2)
        self.step_spin.setValue(0.50)
        self.step_spin.setSuffix(" m")
        form.addRow("Contour Interval:", self.step_spin)

        self.selected_only_chk = QCheckBox("Use selected polygon feature(s) only", container)
        form.addRow("", self.selected_only_chk)
        layout.addLayout(form)

        btn_row = QHBoxLayout()
        self.compute_btn = QPushButton("Compute Capacity Curve", container)
        self.compute_btn.clicked.connect(self.run_computation)
        btn_row.addWidget(self.compute_btn)

        self.export_btn = QPushButton("Export CSV...", container)
        self.export_btn.setEnabled(False)
        self.export_btn.clicked.connect(self.export_csv)
        btn_row.addWidget(self.export_btn)
        layout.addLayout(btn_row)

        self.summary_label = QLabel("Gross Capacity: — | Max Spread: —", container)
        self.summary_label.setFrameShape(QFrame.Shape.StyledPanel)
        layout.addWidget(self.summary_label)

        self.chart = HypsometricChartCanvas(container)
        layout.addWidget(self.chart, stretch=2)

        self.table = QTableWidget(0, 5, container)
        self.table.setHorizontalHeaderLabels(
            [
                "Elev (m)",
                "Area (ha)",
                "Inc Vol (m³)",
                "Cum Vol (ha-m)",
                "Cum Vol (MCM)",
            ]
        )
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, stretch=3)

        self.setWidget(container)

    def _get_target_polygon(self, poly_layer) -> QgsGeometry:
        if self.selected_only_chk.isChecked() and poly_layer.selectedFeatureCount() > 0:
            feats = list(poly_layer.getSelectedFeatures())
        else:
            feats = list(poly_layer.getFeatures())
        geoms = [QgsGeometry(f.geometry()) for f in feats if not f.geometry().isNull() and not f.geometry().isEmpty()]
        if not geoms:
            raise ValueError("The selected polygon layer contains no valid features.")
        return QgsGeometry.unaryUnion(geoms) if len(geoms) > 1 else geoms[0]

    def run_computation(self):
        if self._task is not None:
            return
        dem_layer = self.dem_combo.currentLayer()
        poly_layer = self.poly_combo.currentLayer()
        if not dem_layer or not poly_layer:
            QMessageBox.warning(
                self,
                "HydroRS",
                "Please select both a DEM raster layer and a Tank/Watershed polygon layer.",
                QMessageBox.StandardButton.Ok,
            )
            return

        try:
            # Everything that touches layers / the project is read here on the GUI thread ...
            target_geom = self._get_target_polygon(poly_layer)
            dem_path = dem_layer.source()
            poly_crs = poly_layer.crs()
            ctx = QgsProject.instance().transformContext()
            step_m = self.step_spin.value()
        except Exception as exc:
            QMessageBox.critical(self, "HydroRS Calculation Error", str(exc), QMessageBox.StandardButton.Ok)
            return

        # ... and the raster work runs in a background task so large DEMs do not freeze QGIS.
        def _work(task):
            return compute_elevation_area_storage(dem_path, target_geom, poly_crs, step_m, ctx)

        self.compute_btn.setEnabled(False)
        self.compute_btn.setText("Computing...")
        self._task = QgsTask.fromFunction("HydroRS Elevation-Area-Storage", _work, on_finished=self._on_compute_finished)
        QgsApplication.taskManager().addTask(self._task)

    def _on_compute_finished(self, exception, result=None):
        self._task = None
        if not is_cpp_alive(self):  # dock was unloaded while the task was running
            return
        self.compute_btn.setEnabled(True)
        self.compute_btn.setText("Compute Capacity Curve")
        if exception is not None:
            QMessageBox.critical(self, "HydroRS Calculation Error", str(exception), QMessageBox.StandardButton.Ok)
            return
        rows = result or []
        self._rows = rows
        self._populate_table(rows)
        self.chart.set_data(rows)
        self.export_btn.setEnabled(bool(rows))

        if rows:
            top = rows[-1]
            self.summary_label.setText(
                f"Gross Capacity: {top['cum_vol_ham']:.2f} ha-m ({top['cum_vol_mcm']:.4f} MCM) | "
                f"Max Spread: {top['area_ha']:.2f} ha"
            )

    def _populate_table(self, rows: list[dict]):
        self.table.setRowCount(len(rows))
        for r_idx, row in enumerate(rows):
            vals = [
                f"{row['elevation_m']:.2f}",
                f"{row['area_ha']:.3f}",
                f"{row['inc_vol_m3']:,.1f}",
                f"{row['cum_vol_ham']:.3f}",
                f"{row['cum_vol_mcm']:.5f}",
            ]
            for c_idx, text in enumerate(vals):
                item = QTableWidgetItem(text)
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.table.setItem(r_idx, c_idx, item)

    def export_csv(self):
        if not self._rows:
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "Save Elevation-Area-Storage Table",
            "elevation_area_storage.csv",
            "CSV Files (*.csv)",
        )
        if not path:
            return
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=list(self._rows[0].keys()))
            writer.writeheader()
            writer.writerows(self._rows)
