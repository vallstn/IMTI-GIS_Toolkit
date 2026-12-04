import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401

import importlib  # noqa: E402

cred = importlib.import_module("IMTI_GIS_Toolkit.core.credentials")


class FakeSettings:
    def __init__(self, data=None):
        self.d = dict(data or {})

    def value(self, k, default=None, **_):
        return self.d.get(k, default)

    def setValue(self, k, v):
        self.d[k] = v

    def remove(self, k):
        self.d.pop(k, None)


class FakeCfg:
    def __init__(self, method=""):
        self._id, self._map = "", {}

    def setName(self, n): pass
    def setConfigMap(self, m): self._map = dict(m)
    def configMap(self): return self._map
    def setId(self, i): self._id = i
    def id(self): return self._id


class FakeAM:
    def __init__(self):
        self.store = {}
        self.n = 0

    def isDisabled(self): return False
    def masterPasswordIsSet(self): return True
    def storeAuthenticationConfig(self, cfg):
        self.n += 1
        cfg.setId(f"id{self.n}")
        self.store[cfg.id()] = dict(cfg.configMap())
        return True, cfg
    def updateAuthenticationConfig(self, cfg):
        self.store[cfg.id()] = dict(cfg.configMap())
        return True
    def loadAuthenticationConfig(self, cid, cfg, full):
        if cid not in self.store:
            return False, cfg
        cfg.setConfigMap(self.store[cid])
        return True, cfg
    def removeAuthenticationConfig(self, cid): return self.store.pop(cid, None) is not None


class TestSecretStore(unittest.TestCase):
    def setUp(self):
        self._orig = cred.QgsAuthMethodConfig
        cred.QgsAuthMethodConfig = FakeCfg

    def tearDown(self):
        cred.QgsAuthMethodConfig = self._orig

    def test_roundtrip_and_clear(self):
        st, am = FakeSettings(), FakeAM()
        s = cred.SecretStore("SRTM", st, am)
        self.assertTrue(s.save({"username": "u", "password": "p"}))
        self.assertEqual({"username": "u", "password": "p"}, s.load())
        self.assertTrue(s.save({"username": "u", "password": "q"}))
        self.assertEqual("q", s.load()["password"])
        s.clear()
        self.assertEqual({}, s.load())

    def test_legacy_migration_removes_plaintext(self):
        st = FakeSettings({"eo_downloader/cdse_user": "me", "eo_downloader/cdse_pass": "pw"})
        am = FakeAM()
        s = cred.SecretStore("Sentinel", st, am)
        found = s.migrate_legacy_plaintext()
        self.assertEqual({"username": "me", "password": "pw"}, found)
        self.assertNotIn("eo_downloader/cdse_pass", st.d)
        self.assertEqual("pw", s.load()["password"])


if __name__ == "__main__":
    unittest.main()
