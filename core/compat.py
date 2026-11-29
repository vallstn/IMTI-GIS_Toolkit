"""PyQGIS-based environment & API compatibility layer (QGIS 3.44 LTR / Qt5  <->  QGIS 4.x / Qt6).

Design rule: compatibility is decided with the PyQGIS API (``Qgis.versionInt()``,
``qgis.PyQt.QtCore.QT_VERSION_STR`` and ``hasattr`` probes of the scoped ``Qgis.*``
enumerations) - never by importing PyQt5 / PyQt6 directly and never with
``try: Qt.X except AttributeError: Qt.Y`` fallbacks.

The scoped enumerations used throughout the plugin (``Qt.ItemDataRole.UserRole``,
``Qgis.WkbType.Polygon`` ...) exist in both the PyQt5 build shipped with QGIS >= 3.44
and the PyQt6 build of QGIS 4, so no per-Qt-version branching is required.
"""

from __future__ import annotations

import os
import platform
from dataclasses import dataclass, field

from qgis.core import Qgis
from qgis.PyQt.QtCore import QT_VERSION_STR

try:  # QAction moved QtWidgets -> QtGui in Qt6; qgis.PyQt re-exports it from QtGui on QGIS >= 3.34
    from qgis.PyQt.QtGui import QAction
except ImportError:  # pragma: no cover - very old QGIS 3 builds
    from qgis.PyQt.QtWidgets import QAction  # compat-ok: only reached on pre-3.34 builds

try:
    from qgis.PyQt import sip
except ImportError:  # pragma: no cover
    sip = None

__all__ = [
    "QAction",
    "MIN_QGIS_VERSION_INT",
    "qgis_version_int",
    "is_qgis4",
    "is_qt6",
    "is_cpp_alive",
    "is_flatpak",
    "CompatReport",
    "run_compat_check",
]

MIN_QGIS_VERSION_INT = 34400  # QGIS 3.44 LTR (metadata.txt qgisMinimumVersion)

# Every scoped Qgis.* enumeration the plugin relies on. Each one is introduced in QGIS <= 3.44,
# so a missing entry means the host QGIS is older than the plugin supports.
REQUIRED_QGIS_ENUMS: tuple[tuple[str, str], ...] = (
    ("MessageLevel", "Info"),
    ("MessageLevel", "Warning"),
    ("MessageLevel", "Critical"),
    ("WkbType", "Polygon"),
    ("WkbType", "MultiPolygon"),
    ("WkbType", "LineString"),
    ("WkbType", "NoGeometry"),
    ("LayerFilter", "VectorLayer"),
    ("LayerFilter", "RasterLayer"),
    ("LayerFilter", "PolygonLayer"),
    ("ProcessingSourceType", "VectorPoint"),
    ("ProcessingSourceType", "VectorLine"),
    ("ProcessingSourceType", "VectorPolygon"),
    ("ProcessingSourceType", "Vector"),
    ("ProcessingNumberParameterType", "Integer"),
    ("ProcessingNumberParameterType", "Double"),
    ("ProcessingFileParameterBehavior", "File"),
    ("ProcessingParameterFlag", "Optional"),
)


def qgis_version_int() -> int:
    """Running QGIS version as an int (e.g. 34408 for 3.44.8, 40400 for 4.4.0)."""
    return int(Qgis.versionInt())


def is_qgis4() -> bool:
    return qgis_version_int() >= 40000


def is_qt6() -> bool:
    return QT_VERSION_STR.split(".")[0] == "6"


def is_cpp_alive(obj) -> bool:
    """True if a SIP wrapper still points to a live C++ object."""
    if obj is None:
        return False
    if sip is not None:
        try:
            return not sip.isdeleted(obj)
        except TypeError:
            return True
    return True


def is_flatpak() -> bool:
    return os.path.exists("/.flatpak-info") or bool(os.environ.get("FLATPAK_ID"))


@dataclass
class CompatReport:
    qgis_version: str = ""
    qgis_version_int: int = 0
    qt_version: str = ""
    python_version: str = ""
    gdal_version: str = ""
    numpy_version: str = ""
    flatpak: bool = False
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def as_text(self) -> str:
        lines = [
            f"QGIS      : {self.qgis_version} (int {self.qgis_version_int})",
            f"Qt        : {self.qt_version} ({'Qt6' if self.qt_version.startswith('6') else 'Qt5'})",
            f"Python    : {self.python_version}",
            f"GDAL      : {self.gdal_version or 'not importable'}",
            f"NumPy     : {self.numpy_version or 'not importable'}",
            f"Flatpak   : {'yes' if self.flatpak else 'no'}",
            f"Status    : {'OK' if self.ok else 'PROBLEMS FOUND'}",
        ]
        lines += [f"ERROR   - {e}" for e in self.errors]
        lines += [f"WARNING - {w}" for w in self.warnings]
        return "\n".join(lines)


def run_compat_check() -> CompatReport:
    """Probe the live PyQGIS installation for everything this plugin needs."""
    rep = CompatReport(
        qgis_version=str(Qgis.version()),
        qgis_version_int=qgis_version_int(),
        qt_version=QT_VERSION_STR,
        python_version=platform.python_version(),
        flatpak=is_flatpak(),
    )

    if rep.qgis_version_int < MIN_QGIS_VERSION_INT:
        rep.errors.append(
            f"QGIS {rep.qgis_version} is older than the supported minimum 3.44 LTR."
        )

    for enum_name, member in REQUIRED_QGIS_ENUMS:
        enum_cls = getattr(Qgis, enum_name, None)
        if enum_cls is None or not hasattr(enum_cls, member):
            rep.errors.append(f"PyQGIS API missing: Qgis.{enum_name}.{member}")

    if not _probe_task_flag():
        rep.errors.append("PyQGIS API missing: QgsTask.Flag.CanCancel")

    try:
        from osgeo import gdal

        rep.gdal_version = gdal.VersionInfo("RELEASE_NAME")
    except ImportError:
        rep.errors.append("Python GDAL bindings (osgeo) are not importable - hydrology tools need them.")

    try:
        import numpy

        rep.numpy_version = numpy.__version__
    except ImportError:
        rep.errors.append("NumPy is not importable - hydrology tools need it.")

    # Optional processing back-ends used by the Auto-UTM catchment tool.
    try:
        from qgis.core import QgsApplication

        reg = QgsApplication.processingRegistry()
        if reg is not None:
            if reg.algorithmById("grass:r.watershed") is None:
                rep.warnings.append("GRASS GIS provider not available - 'GRASS GIS' engine disabled.")
            if reg.algorithmById("sagang:upslopearea") is None:
                rep.warnings.append("SAGA NextGen provider not available - 'SAGA GIS' engine disabled.")
    except Exception as exc:  # pragma: no cover - registry not ready
        rep.warnings.append(f"Could not inspect Processing registry: {exc}")

    return rep


def _probe_task_flag() -> bool:
    from qgis.core import QgsTask

    return hasattr(QgsTask, "Flag") and hasattr(QgsTask.Flag, "CanCancel")
