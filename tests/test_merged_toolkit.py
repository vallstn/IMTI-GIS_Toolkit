import ast
import configparser
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401

PLUGIN_DIR = _bootstrap.PLUGIN_DIR


class TestMergedImtiGisToolkit(unittest.TestCase):
    def test_metadata_qt6_and_file_tree(self):
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read(PLUGIN_DIR / "metadata.txt", encoding="utf-8")
        general = cfg["general"]
        self.assertEqual(general["name"], "IMTI-GIS Toolkit")
        self.assertRegex(general["version"], r"^\d+\.\d+\.\d+$")
        self.assertEqual(general["supportsQt6"], "True")
        self.assertEqual(general["qgisMinimumVersion"], "3.44")
        self.assertTrue(general["qgisMaximumVersion"].startswith("4."))

        # consolidated / removed files must stay gone
        for rel in (
            "algorithms/d8_watershed.py",
            "algorithms/strahler_streams.py",
            "icons/watershed_icon.svg",
            "icons/stream_icon.svg",
            "core/qt_compat.py",  # replaced by core/compat.py (PyQGIS-based) in 1.6.0
        ):
            self.assertFalse((PLUGIN_DIR / rel).exists(), f"Unexpected legacy file: {rel}")

        for rel in (
            "plugin.py", "processing_provider.py", "core/compat.py", "core/credentials.py", "core/tasks.py",
            "core/hydro_d8.py", "core/saga_bridge.py", "core/gdal_utils.py", "algorithms/base.py",
            "algorithms/hydro_water_spread.py", "algorithms/auto_utm_catchment.py",
            "algorithms/tank_water_balance.py", "widgets/hypsometric_dock.py", "styles/layer_stylers.py",
            "styles/watersheds.qml", "styles/strahler_streams.qml", "styles/water_spread.qml",
            "styles/water_mask_raster.qml", "icons/hydro_icon.svg", "icons/rainfall_icon.svg",
            "icons/catchment_icon.svg", "icons/water_balance_icon.svg", "icons/hypsometric_icon.svg",
        ):
            self.assertTrue((PLUGIN_DIR / rel).exists(), f"Missing expected file: {rel}")

    def test_all_python_files_parse_and_avoid_raw_pyqt_imports(self):
        for py_path in PLUGIN_DIR.rglob("*.py"):
            tree = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(py_path))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names = [node.module]
                for name in names:
                    self.assertFalse(name.startswith(("PyQt5", "PyQt6")), f"Raw Qt import in {py_path}")

    def test_auto_utm_keeps_helper_entry_points(self):
        """Helpers moved to core/ must still be reachable under their old private names."""
        src = (PLUGIN_DIR / "algorithms" / "auto_utm_catchment.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "HydroAutoUtmCatchmentAlgorithm")
        members = set()
        for n in cls.body:
            if isinstance(n, ast.FunctionDef):
                members.add(n.name)
            elif isinstance(n, ast.Assign):
                members.update(t.id for t in n.targets if isinstance(t, ast.Name))
        for name in (
            "_compute_strahler_order", "_trace_stream_reaches", "_extract_streams_and_strahler",
            "_resolve_or_bridge_saga_cmd", "_ensure_saga_nextgen_compat", "_compute_d8_flow_direction",
            "_compute_flow_accumulation", "_delineate_watershed_mask", "checkParameterValues", "_process",
        ):
            self.assertIn(name, members)

    def test_algorithms_use_base_class(self):
        for rel, cls_name in (
            ("algorithms/auto_utm_catchment.py", "HydroAutoUtmCatchmentAlgorithm"),
            ("algorithms/hydro_water_spread.py", "HydroWaterSpreadAndTerrainAlgorithm"),
            ("algorithms/tank_water_balance.py", "HydroTankWaterBalanceAlgorithm"),
        ):
            tree = ast.parse((PLUGIN_DIR / rel).read_text(encoding="utf-8"))
            cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls_name)
            self.assertEqual([ast.unparse(b) for b in cls.bases], ["HydroAlgorithmBase"])
            method_names = {n.name for n in cls.body if isinstance(n, ast.FunctionDef)}
            self.assertIn("_process", method_names)
            self.assertNotIn("processAlgorithm", method_names)

    def test_no_import_time_gdal_exception_side_effect(self):
        for py_path in PLUGIN_DIR.rglob("*.py"):
            if py_path.name in {"gdal_utils.py", "test_merged_toolkit.py"} or py_path.parent.name == "tests":
                continue
            for node in ast.parse(py_path.read_text(encoding="utf-8")).body:
                if isinstance(node, ast.Expr) and "UseExceptions" in ast.unparse(node):
                    self.fail(f"Module-level gdal.UseExceptions() in {py_path}")

    def test_no_clear_text_secrets_in_settings(self):
        """Passwords/tokens must go through core.credentials, never QgsSettings.setValue."""
        for py_path in (PLUGIN_DIR / "ui").glob("*.py"):
            src = py_path.read_text(encoding="utf-8")
            for key in ("_pass\"", "_secret\"", "_token\"", "earthdata_pass", "cdse_pass", "usgs_secret"):
                self.assertNotIn(f"setValue(\"eo_downloader/{key.strip(chr(34))}", src, f"{py_path.name}: {key}")


if __name__ == "__main__":
    unittest.main()
