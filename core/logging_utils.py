"""Single logging entry point: QGIS Log Messages panel under one stable tag."""

from qgis.core import Qgis, QgsMessageLog

LOG_TAG = "IMTI-GIS Toolkit"


def log(message: str, level: Qgis.MessageLevel = Qgis.MessageLevel.Info) -> None:
    QgsMessageLog.logMessage(str(message), LOG_TAG, level)


def log_warning(message: str) -> None:
    log(message, Qgis.MessageLevel.Warning)


def log_error(message: str) -> None:
    log(message, Qgis.MessageLevel.Critical)
