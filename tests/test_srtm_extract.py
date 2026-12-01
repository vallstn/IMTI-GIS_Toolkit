import importlib
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401

api = importlib.import_module("IMTI_GIS_Toolkit.core.api_clients")


def _make_zip(path: Path, members: dict[str, bytes]) -> None:
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)


class TestExtractDemZip(unittest.TestCase):
    def test_extracts_only_elevation_rasters(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            z = d / "N10E077.SRTMGL1.hgt.zip"
            _make_zip(z, {"N10E077.hgt": b"\x00\x01" * 100, "N10E077.num": b"x", "readme.xml": b"<a/>"})
            out = api.extract_dem_zip(z, d)
            self.assertEqual(["N10E077.hgt"], [p.name for p in out])
            self.assertEqual(200, out[0].stat().st_size)
            self.assertTrue(z.exists())  # keep_zip default

    def test_keep_zip_false_deletes_archive_after_success(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            z = d / "t.zip"
            _make_zip(z, {"a.hgt": b"1234"})
            api.extract_dem_zip(z, d, keep_zip=False)
            self.assertFalse(z.exists())
            self.assertTrue((d / "a.hgt").exists())

    def test_zip_slip_is_flattened(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            out_dir = d / "out"
            z = d / "evil.zip"
            _make_zip(z, {"../evil.hgt": b"x", "sub/dir/ok.tif": b"y"})
            out = api.extract_dem_zip(z, out_dir)
            self.assertEqual({"evil.hgt", "ok.tif"}, {p.name for p in out})
            self.assertTrue(all(p.parent == out_dir for p in out))
            self.assertFalse((d / "evil.hgt").exists())

    def test_no_raster_or_corrupt_archive_raises_and_keeps_zip(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            z = d / "empty.zip"
            _make_zip(z, {"readme.txt": b"hi"})
            with self.assertRaises(RuntimeError):
                api.extract_dem_zip(z, d, keep_zip=False)
            self.assertTrue(z.exists())
            bad = d / "bad.zip"
            bad.write_bytes(b"not a zip at all")
            with self.assertRaises(RuntimeError):
                api.extract_dem_zip(bad, d)


if __name__ == "__main__":
    unittest.main()
