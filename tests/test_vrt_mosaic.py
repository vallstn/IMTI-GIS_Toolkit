import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402


def _load_gdal_utils_with_fake_gdal():
    """osgeo is not installed outside QGIS: inject a fake and check how our helper drives it."""
    fake_gdal = MagicMock(name="gdal")
    fake_gdal.GetUseExceptions.return_value = False
    osgeo = types.ModuleType("osgeo")
    osgeo.gdal = fake_gdal
    osgeo.ogr = MagicMock(name="ogr")
    osgeo.osr = MagicMock(name="osr")
    saved = sys.modules.get("osgeo")
    sys.modules["osgeo"] = osgeo
    try:
        return _bootstrap.load_module("core/gdal_utils.py"), fake_gdal
    finally:
        if saved is None:
            sys.modules.pop("osgeo", None)
        else:
            sys.modules["osgeo"] = saved


class TestBuildVrtMosaic(unittest.TestCase):
    def test_calls_buildvrt_with_nodata_and_restores_exception_mode(self):
        mod, gdal = _load_gdal_utils_with_fake_gdal()
        out = mod.build_vrt_mosaic(["a.hgt", "b.hgt"], "m.vrt", nodata=-32768)
        self.assertEqual("m.vrt", out)
        args, kwargs = gdal.BuildVRT.call_args
        self.assertEqual("m.vrt", args[0])
        self.assertEqual(["a.hgt", "b.hgt"], args[1])
        self.assertEqual({"srcNodata": -32768, "VRTNodata": -32768}, kwargs)
        gdal.UseExceptions.assert_called_once()
        gdal.DontUseExceptions.assert_called_once()  # previous mode (off) restored

    def test_empty_list_and_failed_build_raise(self):
        mod, gdal = _load_gdal_utils_with_fake_gdal()
        with self.assertRaises(ValueError):
            mod.build_vrt_mosaic([], "m.vrt")
        gdal.BuildVRT.return_value = None
        with self.assertRaises(RuntimeError):
            mod.build_vrt_mosaic(["a.hgt"], "m.vrt")


if __name__ == "__main__":
    unittest.main()
