"""Plugin entry point: menu / toolbar wiring, Processing provider and dock lifecycle."""

from __future__ import annotations

import os

from qgis import processing
from qgis.core import Qgis, QgsApplication
from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import QMessageBox

from .core.compat import QAction, is_cpp_alive, run_compat_check
from .core.logging_utils import log, log_error
from .processing_provider import HydroRSProvider
from .ui.imd_window import ImdRainfallWindow
from .ui.landsat_window import LandsatDownloaderWindow
from .ui.sentinel_window import SentinelDownloaderWindow
from .ui.srtm_window import SrtmDownloaderWindow
from .ui.swot_window import SwotWindow
from .ui.wfs_window import TnwrimsWfsWindow
from .widgets.hypsometric_dock import HydroHypsometricDockWidget

PROVIDER_ID = "hydrors"

# (window attribute, window class, menu label, theme-icon or bundled-icon file)
_DOWNLOADERS = (
    ("srtm_win", SrtmDownloaderWindow, "1. SRTM DEM Downloader (NASA Earthdata)", "theme:/mActionAddRasterLayer.svg"),
    ("landsat_win", LandsatDownloaderWindow, "2. Landsat Imagery Downloader (USGS EarthExplorer)", "theme:/mActionAddWmsLayer.svg"),
    ("sentinel_win", SentinelDownloaderWindow, "3. Sentinel-1 & 2 Downloader (Copernicus Data Space)", "theme:/mActionAddWcsLayer.svg"),
    ("imd_win", ImdRainfallWindow, "4. IMD Gridded Rainfall Downloader -> Daily GeoTIFFs", "file:rainfall_icon.svg"),
    ("wfs_win", TnwrimsWfsWindow, "5. Tamil Nadu WFS Vector Layers Downloader (TNWRIMS)", "theme:/mActionAddWfsLayer.svg"),
    ("swot_win", SwotWindow, "10. SWOT Tank Water Levels (PO.DAAC lake observations)", "theme:/mActionAddDelimitedTextLayer.svg"),
)

_PROCESSING_ACTIONS = (
    ("hydro_icon.svg", "6. Sentinel-2 Water Spread & DEM Conditioning", f"{PROVIDER_ID}:water_spread_terrain"),
    ("catchment_icon.svg", "7. Auto-UTM Catchment Delineation (CSV / Point Layer)", f"{PROVIDER_ID}:auto_utm_catchment"),
    ("water_balance_icon.svg", "8. Tank Monthly Water Balance & Storage Yield Simulation", f"{PROVIDER_ID}:tank_monthly_water_balance"),
)


class ImtiGisToolkitPlugin:
    """QGIS 3.44 LTR (Qt5) and QGIS 4.x (Qt6) plugin combining downloaders, HydroRS algorithms and a dock."""

    MENU_NAME = "&IMTI-GIS Toolkit"

    def __init__(self, iface) -> None:
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.toolbar = None
        self.actions: list[QAction] = []
        self.provider: HydroRSProvider | None = None
        self.windows: dict[str, object] = {}
        self.dock_widget: HydroHypsometricDockWidget | None = None
        self.dock_action: QAction | None = None

    # ------------------------------------------------------------------ helpers
    def _icon(self, spec: str) -> QIcon:
        kind, _, name = spec.partition(":")
        if kind == "theme":
            return QgsApplication.getThemeIcon(name)
        icon = QIcon(os.path.join(self.plugin_dir, "icons", name))
        return icon if not icon.isNull() else QgsApplication.getThemeIcon("/mActionAddRasterLayer.svg")

    def _add_action(self, action: QAction, toolbar: bool = True) -> None:
        self.iface.addPluginToMenu(self.MENU_NAME, action)
        if toolbar and is_cpp_alive(self.toolbar):
            self.toolbar.addAction(action)
        self.actions.append(action)

    def _show_window(self, attr: str, window_cls) -> None:
        win = self.windows.get(attr)
        if not is_cpp_alive(win):
            win = window_cls(self.iface, self.iface.mainWindow())
            self.windows[attr] = win
        win.show()
        win.raise_()
        win.activateWindow()

    # ------------------------------------------------------------------ provider
    def _register_provider_safely(self) -> None:
        """Register the Processing provider, replacing a stale duplicate left by a failed reload."""
        registry = QgsApplication.processingRegistry()
        if registry is None:
            self.provider = None
            return
        existing = registry.providerById(PROVIDER_ID)
        if existing is not None and is_cpp_alive(existing):
            registry.removeProvider(existing)
        provider = HydroRSProvider()
        self.provider = provider if registry.addProvider(provider) else None
        if self.provider is None:
            log_error("Could not register the HydroRS Processing provider.")

    def _unregister_provider_safely(self) -> None:
        provider, self.provider = self.provider, None
        if provider is None or not is_cpp_alive(provider):
            return
        registry = QgsApplication.processingRegistry()
        if registry is not None and registry.providerById(provider.id()) is not None:
            registry.removeProvider(provider)

    # ------------------------------------------------------------------ GUI
    def initGui(self) -> None:
        main_win = self.iface.mainWindow()
        self.toolbar = self.iface.addToolBar("IMTI-GIS Toolkit")
        self.toolbar.setObjectName("ImtiGisToolkitToolbar")

        report = run_compat_check()
        log(f"Environment check:\n{report.as_text()}", Qgis.MessageLevel.Info if report.ok else Qgis.MessageLevel.Warning)

        self._register_provider_safely()

        for attr, window_cls, label, icon_spec in _DOWNLOADERS:
            action = QAction(self._icon(icon_spec), label, main_win)
            action.triggered.connect(lambda _checked=False, a=attr, c=window_cls: self._show_window(a, c))
            self._add_action(action)

        sep = QAction(main_win)
        sep.setSeparator(True)
        self._add_action(sep, toolbar=False)
        self.toolbar.addSeparator()

        for icon_file, label, alg_id in _PROCESSING_ACTIONS:
            action = QAction(self._icon(f"file:{icon_file}"), label, main_win)
            action.triggered.connect(lambda _checked=False, aid=alg_id: processing.execAlgorithmDialog(aid))
            self._add_action(action)

        self.dock_widget = HydroHypsometricDockWidget(self.iface, main_win)
        self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock_widget)
        self.dock_widget.hide()

        self.dock_action = QAction(
            self._icon("file:hypsometric_icon.svg"), "9. Elevation-Area-Storage & Hypsometric Curve", main_win
        )
        self.dock_action.setCheckable(True)
        self.dock_action.toggled.connect(self.dock_widget.setVisible)
        self.dock_widget.visibilityChanged.connect(self.dock_action.setChecked)
        self._add_action(self.dock_action)

        diag = QAction(QgsApplication.getThemeIcon("/mActionHelpContents.svg"), "About / Compatibility Check", main_win)
        diag.triggered.connect(self.show_compat_report)
        self._add_action(diag, toolbar=False)

    def show_compat_report(self) -> None:
        report = run_compat_check()
        box = QMessageBox.information if report.ok else QMessageBox.warning
        box(self.iface.mainWindow(), "IMTI-GIS Toolkit - Compatibility Check", report.as_text())

    # ------------------------------------------------------------------ teardown
    def unload(self) -> None:
        for win in self.windows.values():
            if is_cpp_alive(win):
                win.close()
                win.deleteLater()
        self.windows.clear()

        if is_cpp_alive(self.dock_widget):
            self.iface.removeDockWidget(self.dock_widget)
            self.dock_widget.deleteLater()
        self.dock_widget = None

        all_actions = list(self.actions)
        if self.dock_action is not None:
            all_actions.append(self.dock_action)
        for act in all_actions:
            if is_cpp_alive(act):
                self.iface.removePluginMenu(self.MENU_NAME, act)
                if is_cpp_alive(self.toolbar):
                    self.toolbar.removeAction(act)
        self.actions.clear()
        self.dock_action = None

        if is_cpp_alive(self.toolbar):
            self.toolbar.deleteLater()
        self.toolbar = None

        self._unregister_provider_safely()


# Backward-compatible alias
EoImageryDownloaderPlugin = ImtiGisToolkitPlugin
