"""Shared base class for all HydroRS Processing algorithms."""

from __future__ import annotations

from qgis.core import QgsProcessingAlgorithm
from qgis.PyQt.QtCore import QCoreApplication

from ..core.gdal_utils import gdal_exceptions

GROUP_NAME = "Hydrology & Water Resources"
GROUP_ID = "hydrology_water_resources"


class HydroAlgorithmBase(QgsProcessingAlgorithm):
    """Common behaviour: translation hook, group, and scoped GDAL exception mode.

    Subclasses implement :meth:`_process` instead of ``processAlgorithm``. The wrapper enables
    GDAL Python exceptions only for the duration of the run and then restores the previous
    state, so loading this plugin no longer flips a process-wide GDAL setting that other QGIS
    plugins may depend on (v1.5.x called ``gdal.UseExceptions()`` at import time).
    """

    def tr(self, string: str) -> str:
        return QCoreApplication.translate("HydroRS", string)

    def group(self) -> str:
        return self.tr(GROUP_NAME)

    def groupId(self) -> str:
        return GROUP_ID

    def processAlgorithm(self, parameters, context, feedback):
        with gdal_exceptions():
            return self._process(parameters, context, feedback)

    def _process(self, parameters, context, feedback):  # pragma: no cover - abstract
        raise NotImplementedError
