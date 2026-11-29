import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401
from pyqgis_compat_scan import scan_source, scan_tree  # noqa: E402


class TestPyqgisCompat(unittest.TestCase):
    def test_plugin_has_no_legacy_pyqgis_or_qt_spellings(self):
        findings = scan_tree(_bootstrap.PLUGIN_DIR)
        self.assertEqual([], [str(f) for f in findings])

    def test_scanner_detects_known_breakages(self):
        bad = (
            "from qgis.core import Qgis, QgsWkbTypes\n"
            "x = QgsWkbTypes.Type.Polygon\n"
            "y = Qgis.Info\n"
            "z = Qt.UserRole\n"
            "dlg.exec_()\n"
        )
        codes = {f.code for f in scan_source(bad)}
        self.assertTrue({"LEGACY_PYQGIS", "UNSCOPED_QT_ENUM", "EXEC_UNDERSCORE"} <= codes)

    def test_scanner_accepts_scoped_enums(self):
        good = "a = Qgis.WkbType.Polygon\nb = Qt.ItemDataRole.UserRole\nc = Qgis.MessageLevel.Info\n"
        self.assertEqual([], scan_source(good))


if __name__ == "__main__":
    unittest.main()
