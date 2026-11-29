import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402

d8 = _bootstrap.load_module("core/hydro_d8.py")


def _cone(n=21):
    r, c = np.mgrid[0:n, 0:n]
    return np.hypot(r - n // 2, c - n // 2).astype(float) + 10.0  # bowl: low in the centre


class TestD8(unittest.TestCase):
    def test_direction_codes_valid(self):
        dem = _cone()
        valid = np.ones_like(dem, dtype=bool)
        fdir = d8.compute_d8_flow_direction(dem, valid)
        self.assertEqual(fdir.shape, dem.shape)
        allowed = {0} | {code for _, _, code, _ in d8.D8_OFFSETS}
        self.assertTrue(set(np.unique(fdir).tolist()) <= allowed)

    def test_accumulation_peaks_at_sink(self):
        dem = _cone()
        valid = np.ones_like(dem, dtype=bool)
        fdir = d8.compute_d8_flow_direction(dem, valid)
        acc = d8.compute_flow_accumulation(fdir, valid)
        r, c = np.unravel_index(np.argmax(acc), acc.shape)
        self.assertLessEqual(abs(r - 10), 1)
        self.assertLessEqual(abs(c - 10), 1)
        self.assertGreater(acc.max(), dem.size * 0.5)

    def test_dir_translation_tables_complete(self):
        self.assertEqual(set(d8.GRASS_TO_ESRI_D8.values()), set(d8.CODE_TO_DELTA))
        self.assertEqual(set(d8.SAGA_TO_ESRI_D8.values()), set(d8.CODE_TO_DELTA))


if __name__ == "__main__":
    unittest.main()
