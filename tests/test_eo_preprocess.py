import importlib
import sys
import tarfile
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401

try:
    from osgeo import gdal, ogr, osr  # noqa: F401
    HAS_GDAL = True
except ImportError:
    HAS_GDAL = False


def _load_modules():
    if HAS_GDAL:
        return (
            importlib.import_module("IMTI_GIS_Toolkit.core.landsat_preprocess"),
            importlib.import_module("IMTI_GIS_Toolkit.core.sentinel_preprocess"),
        )
    osgeo_mod = types.ModuleType("osgeo")
    gdal_stub = MagicMock(name="gdal")
    gdal_stub.GCI_Undefined = 0
    gdal_stub.GCI_BlueBand = 5
    gdal_stub.GCI_GreenBand = 4
    gdal_stub.GCI_RedBand = 3
    osgeo_mod.gdal = gdal_stub
    osgeo_mod.ogr = MagicMock(name="ogr")
    osgeo_mod.osr = MagicMock(name="osr")
    with patch.dict(sys.modules, {"osgeo": osgeo_mod}):
        ls = importlib.import_module("IMTI_GIS_Toolkit.core.landsat_preprocess")
        sp = importlib.import_module("IMTI_GIS_Toolkit.core.sentinel_preprocess")
        return ls, sp


ls_pp, s_pp = _load_modules()


class TestEoPreprocessPure(unittest.TestCase):
    def test_parse_s2_pb04_offsets_and_quantification(self):
        xml = b"""<n1:Level-2A_User_Product xmlns:n1="https://psd-14.sentinel2.eo.esa.int/PSD/User_Product_Level-2A.xsd">
          <n1:General_Info>
            <L2A_Product_Image_Characteristics>
              <QUANTIFICATION_VALUES_LIST>
                <BOA_QUANTIFICATION_VALUE>10000</BOA_QUANTIFICATION_VALUE>
              </QUANTIFICATION_VALUES_LIST>
              <BOA_ADD_OFFSET_VALUES_LIST>
                <BOA_ADD_OFFSET band_id="1">-1000</BOA_ADD_OFFSET>
                <BOA_ADD_OFFSET band_id="2">-1000</BOA_ADD_OFFSET>
                <BOA_ADD_OFFSET band_id="3">-1000</BOA_ADD_OFFSET>
                <BOA_ADD_OFFSET band_id="11">-1000</BOA_ADD_OFFSET>
              </BOA_ADD_OFFSET_VALUES_LIST>
            </L2A_Product_Image_Characteristics>
          </n1:General_Info>
        </n1:Level-2A_User_Product>"""
        quant, offsets = s_pp.parse_s2_metadata(xml)
        self.assertEqual(10000.0, quant)
        self.assertEqual(-1000.0, offsets["B02"])
        self.assertEqual(-1000.0, offsets["B11"])

    def test_parse_s1_sigma0_lut_and_bilinear_eval(self):
        xml = b"""<calibration>
          <calibrationVectorList count="2">
            <calibrationVector><line>0</line><pixel count="2">0 10</pixel><sigmaNought count="2">100.0 200.0</sigmaNought></calibrationVector>
            <calibrationVector><line>10</line><pixel count="2">0 10</pixel><sigmaNought count="2">200.0 300.0</sigmaNought></calibrationVector>
          </calibrationVectorList>
        </calibration>"""
        lines, pixels, grid = s_pp._parse_s1_sigma0_lut(xml)
        chunk = s_pp._eval_lut_chunk(lines, pixels, grid, 0, 11, 0, 11)
        self.assertEqual((11, 11), chunk.shape)
        self.assertAlmostEqual(200.0, float(chunk[5, 5]), places=4)

    def test_extract_landsat_tar_ignores_traversal(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            tar_p = td / "scene.tar"
            payload = td / "dummy.tif"
            payload.write_bytes(b"II*\x00" + b"\x00" * 64)
            with tarfile.open(tar_p, "w") as tf:
                tf.add(payload, arcname="../evil_B4.TIF")
            out_dir = td / "out"
            ls_pp.extract_landsat_tar(tar_p, out_dir, keep_tar=True)
            self.assertTrue((out_dir / "evil_B4.TIF").is_file())
            self.assertFalse((td / "evil_B4.TIF").exists())

    @unittest.skipUnless(HAS_GDAL, "GDAL bindings not available outside QGIS")
    def test_landsat_c2_l2_scaling_and_qa_masking(self):
        with tempfile.TemporaryDirectory() as td:
            scene_dir = Path(td) / "LC09_L2SP_143052_20260214_20260216_02_T1"
            scene_dir.mkdir()
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(32644)
            gt = (300000.0, 30.0, 0.0, 1220000.0, 0.0, -30.0)
            drv = gdal.GetDriverByName("GTiff")

            def _mk_tif(name, arr, dtype=gdal.GDT_UInt16):
                ds = drv.Create(str(scene_dir / name), 4, 4, 1, dtype)
                ds.SetGeoTransform(gt)
                ds.SetProjection(srs.ExportToWkt())
                ds.GetRasterBand(1).WriteArray(arr)
                ds = None

            for b in ("B2", "B3", "B4"):
                _mk_tif(f"LC09_{b}.tif", np.full((4, 4), 14545, dtype=np.uint16))
            qa = np.full((4, 4), 21824, dtype=np.uint16)
            qa[0, 0] = 8
            _mk_tif("LC09_QA_PIXEL.tif", qa)
            (scene_dir / "LC09_MTL.txt").write_text("PROCESSING_LEVEL = L2SP\nSPACECRAFT_ID = LANDSAT_9\n", encoding="utf-8")

            out_dir = Path(td) / "out"
            outputs = ls_pp.preprocess_landsat_scene(scene_dir, out_dir, clip_to_aoi=False, mask_clouds=True)
            self.assertTrue(outputs[0].suffix == ".vrt")
            self.assertTrue(outputs[0].with_suffix(".qml").is_file())
            b4_ds = gdal.Open(str(outputs[-1]))
            arr = b4_ds.GetRasterBand(1).ReadAsArray()
            b4_ds = None
            self.assertAlmostEqual(-9999.0, float(arr[0, 0]), places=2)
            self.assertAlmostEqual(0.20, float(arr[1, 1]), places=3)


if __name__ == "__main__":
    unittest.main()
