"""Test bootstrap: make the plugin importable as ``IMTI_GIS_Toolkit`` whatever the folder is called
(the distributed folder is ``IMTI-GIS_Toolkit``; a hyphen is not a legal Python identifier), and
install light-weight ``qgis`` stubs when QGIS itself is not available."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

PLUGIN_DIR = Path(__file__).resolve().parents[1]
ALIAS = "IMTI_GIS_Toolkit"


def install_qgis_stubs() -> None:
    if "qgis" in sys.modules:
        return
    try:
        import qgis.core  # noqa: F401
        return
    except ImportError:
        pass
    qgis_mod = types.ModuleType("qgis")
    core = types.ModuleType("qgis.core")
    for name in (
        "QgsApplication", "QgsCoordinateReferenceSystem", "QgsCoordinateTransform", "QgsGeometry", "QgsProject",
        "QgsVectorLayer", "QgsTask", "QgsMessageLog", "Qgis", "QgsAuthMethodConfig", "QgsSettings",
    ):
        setattr(core, name, MagicMock(name=name))
    qgis_mod.core = core
    sys.modules["qgis"] = qgis_mod
    sys.modules["qgis.core"] = core


def load_plugin_package():
    if ALIAS in sys.modules:
        return sys.modules[ALIAS]
    spec = importlib.util.spec_from_file_location(
        ALIAS, PLUGIN_DIR / "__init__.py", submodule_search_locations=[str(PLUGIN_DIR)]
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules[ALIAS] = module
    spec.loader.exec_module(module)
    return module


def load_module(relative: str):
    """Load a single plugin file by path (no package imports) - for pure-Python modules."""
    path = PLUGIN_DIR / relative
    name = f"_imti_{path.stem}"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


install_qgis_stubs()
load_plugin_package()
