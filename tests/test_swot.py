import importlib
import sys
import tempfile
import unittest
import zipfile
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401

swot = importlib.import_module("IMTI_GIS_Toolkit.core.swot")

try:
    from osgeo import ogr, osr

    HAS_GDAL = True
except ImportError:
    HAS_GDAL = False


class TestPureHelpers(unittest.TestCase):
    def test_tank_id_formatting(self):
        self.assertEqual("T03", swot.normalize_tank_id(3))
        self.assertEqual("T15", swot.normalize_tank_id("15.0"))
        self.assertEqual("Big_Tank", swot.normalize_tank_id("Big_Tank"))
        self.assertEqual("3", swot.normalize_tank_id(3, format_ids=False))

    def test_utm_zone(self):
        self.assertEqual(32644, swot.utm_epsg_for(79.1, 11.0))
        self.assertEqual(32743, swot.utm_epsg_for(75.0, -20.0))

    def test_parse_date(self):
        self.assertEqual(date(2024, 12, 11), swot._parse_date("2024-12-11T21:10:45Z", "x.zip"))
        self.assertEqual(date(2024, 12, 11), swot._parse_date("no_data", "SWOT_20241211T211045_x.zip"))
        self.assertIsNone(swot._parse_date("", "nofile.zip"))


@unittest.skipUnless(HAS_GDAL, "GDAL bindings not available outside QGIS")
class TestProcessSwot(unittest.TestCase):
    def _make_zip(self, folder: Path, name: str, feats: list[dict]) -> None:
        shp_dir = folder / (name + "_src")
        shp_dir.mkdir()
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        ds = ogr.GetDriverByName("ESRI Shapefile").CreateDataSource(str(shp_dir))
        lyr = ds.CreateLayer("lakes", srs, ogr.wkbPolygon)
        for fld, typ in (("wse", ogr.OFTReal), ("wse_u", ogr.OFTReal), ("area_total", ogr.OFTReal), ("time_str", ogr.OFTString),
                         ("quality_f", ogr.OFTInteger), ("partial_f", ogr.OFTInteger), ("dark_frac", ogr.OFTReal)):
            lyr.CreateField(ogr.FieldDefn(fld, typ))
        for f in feats:
            feat = ogr.Feature(lyr.GetLayerDefn())
            for k in ("wse", "wse_u", "area_total", "time_str", "quality_f", "partial_f", "dark_frac"):
                feat.SetField(k, f[k])
            feat.SetGeometry(ogr.CreateGeometryFromWkt(f["wkt"]))
            lyr.CreateFeature(feat)
        ds = None
        with zipfile.ZipFile(folder / name, "w") as zf:
            for p in shp_dir.iterdir():
                zf.write(p, p.name)

    def test_matching_filters_and_csv(self):
        sq = lambda x0, y0, s: f"POLYGON(({x0} {y0},{x0+s} {y0},{x0+s} {y0+s},{x0} {y0+s},{x0} {y0}))"  # noqa: E731
        base = dict(wse_u=0.1, quality_f=0, partial_f=0, dark_frac=0.1)
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            raw = td / "raw"
            raw.mkdir()
            # tank 1 near 79.10E 10.99N (~ 300 m wide); good obs on two dates, one bad-quality, one fill value
            big = sq(79.0950, 10.9850, 0.0030)
            far = sq(79.2000, 11.1000, 0.0030)
            self._make_zip(raw, "SWOT_L2_HR_LakeSP_Obs_20241211T211045_x.zip", [
                dict(base, wse=30.5, area_total=70000.0, time_str="2024-12-11T21:10:45Z", wkt=big),
                dict(base, wse=31.0, area_total=70000.0, time_str="2024-12-11T21:10:45Z", wkt=far),
            ])
            self._make_zip(raw, "SWOT_L2_HR_LakeSP_Unassigned_20250102T101010_x.zip", [
                dict(base, wse=31.2, area_total=72000.0, time_str="2025-01-02T10:10:10Z", wkt=big),
                dict(base, wse=-1e12, area_total=72000.0, time_str="2025-01-03T10:10:10Z", wkt=big),
                dict(base, wse=29.0, area_total=72000.0, time_str="2025-01-04T10:10:10Z", wkt=big, quality_f=3),
            ])
            # tank polygon in EPSG:32644 covering 'big'
            srs = osr.SpatialReference()
            srs.ImportFromEPSG(4326)
            srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            utm = osr.SpatialReference()
            utm.ImportFromEPSG(32644)
            utm.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            g = ogr.CreateGeometryFromWkt(big)
            g.Transform(osr.CoordinateTransformation(srs, utm))
            res = swot.process_swot(raw, [swot.TankGeom("1", g.ExportToWkt())], utm.ExportToWkt(), td / "out")

            self.assertEqual(2, res.files_read)
            self.assertEqual(2, res.kept)  # 2024-12-11 and 2025-01-02 (fill value and bad quality dropped)
            self.assertEqual({"T01"}, {r["tank_id"] for r in res.rows})
            self.assertEqual([date(2024, 12, 11), date(2025, 1, 2)], [r["date"] for r in res.rows])
            self.assertAlmostEqual(7.0, res.rows[0]["area_ha"], places=2)
            self.assertEqual("unassigned", res.rows[1]["source"])
            text = Path(res.obs_csv).read_text(encoding="utf-8").splitlines()
            self.assertEqual("tank_id,date,wse_m,wse_u_m,area_ha,quality,partial,dark_frac,inside,source,granule", text[0])
            self.assertIn("T01,2024-12-11,30.5", text[1])
            self.assertEqual(1, len(res.summary))
            self.assertEqual(2, res.summary[0]["n"])

    def test_no_files_raises(self):
        with tempfile.TemporaryDirectory() as td, self.assertRaises(swot.SwotError):
            swot.process_swot(td, [swot.TankGeom("1", "POLYGON((0 0,1 0,1 1,0 0))")], "EPSG:4326", td)


if __name__ == "__main__":
    unittest.main()
