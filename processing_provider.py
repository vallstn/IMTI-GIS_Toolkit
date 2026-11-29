import os
from qgis.PyQt.QtGui import QIcon
from qgis.core import QgsProcessingProvider

from .core.plugin_info import PLUGIN_VERSION
from .algorithms.hydro_water_spread import HydroWaterSpreadAndTerrainAlgorithm
from .algorithms.auto_utm_catchment import HydroAutoUtmCatchmentAlgorithm
from .algorithms.tank_water_balance import HydroTankWaterBalanceAlgorithm


class HydroRSProvider(QgsProcessingProvider):
    """Processing provider exposing HydroRS hydrology and remote sensing algorithms inside IMTI-GIS Toolkit."""

    def id(self):
        return "hydrors"

    def name(self):
        return "HydroRS Water & Terrain"

    def versionInfo(self):
        return PLUGIN_VERSION

    def longName(self):
        return "HydroRS Satellite Water Spread & Hydrological Conditioning (IMTI-GIS Toolkit)"

    def icon(self):
        icon_path = os.path.join(os.path.dirname(__file__), "icons", "hydro_icon.svg")
        return QIcon(icon_path)

    def loadAlgorithms(self):
        self.addAlgorithm(HydroWaterSpreadAndTerrainAlgorithm())
        self.addAlgorithm(HydroAutoUtmCatchmentAlgorithm())
        self.addAlgorithm(HydroTankWaterBalanceAlgorithm())
