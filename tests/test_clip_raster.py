import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402

try:
    import numpy as np
    from osgeo import gdal, osr

    HAS_GDAL = True
except ImportError:
    HAS_GDAL = False

WKT = "POLYGON((77.02 10.18, 77.07 10.18, 77.05 10.12, 77.02 10.12, 77.02 10.18))"


@unittest.skipUnless(HAS_GDAL, "GDAL bindings not available outside QGIS")
class TestClipRasterToAoi(unittest.TestCase):
    def setUp(self):
        self.gu = _bootstrap.load_module("core/gdal_utils.py")
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        d = Path(self.td.name)
        ds = gdal.GetDriverByName("GTiff").Create(str(d / "m.tif"), 100, 100, 1, gdal.GDT_Int16)
        ds.SetGeoTransform((77.0, 0.001, 0, 10.2, 0, -0.001))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        ds.SetProjection(srs.ExportToWkt())
        band = ds.GetRasterBand(1)
        band.SetNoDataValue(-32768)
        band.WriteArray(np.arange(10000, dtype=np.int16).reshape(100, 100))
        ds = None
        self.src, self.d = str(d / "m.tif"), d

    def test_polygon_mask_keeps_grid_and_masks_outside(self):
        out = self.gu.clip_raster_to_aoi(self.src, self.d / "c.tif", WKT, cutline=True)
        ds = gdal.Open(out)
        gt = ds.GetGeoTransform()
        arr = ds.GetRasterBand(1).ReadAsArray()
        self.assertEqual((50, 60), (ds.RasterXSize, ds.RasterYSize))
        offset = (gt[0] - 77.0) / 0.001
        self.assertAlmostEqual(0.0, abs(offset - round(offset)), places=6)  # pixel grid preserved
        self.assertGreater((arr == -32768).sum(), 0)
        self.assertEqual(-32768, ds.GetRasterBand(1).GetNoDataValue())

    def test_bbox_crop_has_no_masked_cells(self):
        out = self.gu.clip_raster_to_aoi(self.src, self.d / "c2.tif", WKT, cutline=False)
        ds = gdal.Open(out)  # keep the dataset referenced while reading the band
        self.assertEqual(0, int((ds.GetRasterBand(1).ReadAsArray() == -32768).sum()))

    def test_aoi_outside_raster_raises(self):
        with self.assertRaises(ValueError):
            self.gu.clip_raster_to_aoi(self.src, self.d / "c3.tif", "POLYGON((80 20,81 20,81 21,80 20))")

    def test_self_intersecting_aoi_is_repaired_not_rejected(self):
        bowtie = "POLYGON((77.02 10.12, 77.07 10.18, 77.07 10.12, 77.02 10.18, 77.02 10.12))"  # figure-eight ring
        out = self.gu.clip_raster_to_aoi(self.src, self.d / "c4.tif", bowtie, cutline=True)
        ds = gdal.Open(out)
        arr = ds.GetRasterBand(1).ReadAsArray()
        self.assertGreater((arr != -32768).sum(), 0)
        self.assertGreater((arr == -32768).sum(), 0)

    def test_repair_polygon_returns_valid_polygonal_geometry(self):
        from osgeo import ogr

        bad = ogr.CreateGeometryFromWkt("POLYGON((0 0,2 2,2 0,0 2,0 0))")
        self.assertFalse(bad.IsValid())
        fixed = self.gu.repair_polygon(bad)
        self.assertTrue(fixed.IsValid())
        self.assertGreater(fixed.GetArea(), 0)

    def test_memory_driver_is_vector_capable(self):
        self.assertEqual("YES", self.gu.ogr_memory_driver().GetMetadataItem("DCAP_VECTOR"))


if __name__ == "__main__":
    unittest.main()
