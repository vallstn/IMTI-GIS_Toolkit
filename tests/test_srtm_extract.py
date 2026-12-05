import importlib
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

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

    def test_identical_existing_file_is_reused_not_rewritten(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            z = d / "n10e078.zip"
            _make_zip(z, {"n10e078.hgt": b"\x01\x02" * 500})
            first = api.extract_dem_zip(z, d)[0]
            before = first.stat().st_mtime_ns
            again = api.extract_dem_zip(z, d)[0]
            self.assertEqual(first, again)
            self.assertEqual(before, again.stat().st_mtime_ns)

    def test_different_file_with_same_name_goes_to_subfolder(self):
        """SRTMGL1 and NASADEM tiles share the name n10e078.hgt (case-insensitive on Windows)."""
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            a, b = d / "SRTMGL1_n10e078.zip", d / "NASADEM_HGT_n10e078.zip"
            _make_zip(a, {"n10e078.hgt": b"A" * 1000})  # (on Windows N10E078.hgt would clash too)
            _make_zip(b, {"n10e078.hgt": b"B" * 1000})
            first = api.extract_dem_zip(a, d)[0]
            second = api.extract_dem_zip(b, d)[0]
            self.assertEqual(b"A" * 1000, first.read_bytes())  # untouched
            self.assertEqual(b"B" * 1000, second.read_bytes())
            self.assertEqual("NASADEM_HGT_n10e078", second.parent.name)
            self.assertEqual("n10e078.hgt", second.name.lower())  # name kept: GDAL derives the position from it

    def test_unwritable_target_gives_clear_error_and_no_part_file(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            z = d / "t.zip"
            _make_zip(z, {"a.hgt": b"1234"})
            with patch.object(Path, "replace", side_effect=PermissionError("[WinError 5] Access is denied")):
                with self.assertRaises(RuntimeError) as cm:
                    api.extract_dem_zip(z, d)
            self.assertIn("loaded in QGIS", str(cm.exception))
            self.assertFalse(list(d.glob("*.part")))

    def test_writable_output_path_picks_free_name_when_locked(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            target = d / "SRTM_clip.tif"
            self.assertEqual(target, api.writable_output_path(target))  # does not exist yet
            target.write_bytes(b"x")
            self.assertEqual(target, api.writable_output_path(target))  # exists and writable
            real_open = open

            def locked_open(file, *a, **k):
                if Path(file).name == "SRTM_clip.tif":
                    raise PermissionError("locked")
                return real_open(file, *a, **k)

            with patch("builtins.open", locked_open):
                self.assertEqual("SRTM_clip_2.tif", api.writable_output_path(target).name)


if __name__ == "__main__":
    unittest.main()
