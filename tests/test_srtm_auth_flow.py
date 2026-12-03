"""Simulates the LP DAAC -> Earthdata Login (URS) -> data host -> pre-signed storage redirect chain."""

import base64
import importlib
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401

api = importlib.import_module("IMTI_GIS_Toolkit.core.api_clients")
PAYLOAD = b"HGTDATA" * 50


class _Servers:
    """data host = 'localhost', URS = '127.0.0.1', storage = 'localhost' on another port."""

    def __init__(self, user="u", pwd="p"):
        self.user, self.pwd = user, pwd
        self.storage_saw_auth = None
        outer = self

        class Data(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_GET(self):
                if self.path.startswith("/file"):
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{outer.urs_port}/authorize")
                    self.end_headers()
                elif self.path.startswith("/callback"):
                    self.send_response(302)
                    self.send_header("Set-Cookie", "session=1; Path=/")
                    self.send_header("Location", f"http://localhost:{outer.store_port}/final")
                    self.end_headers()

        class Urs(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_GET(self):
                expected = "Basic " + base64.b64encode(f"{outer.user}:{outer.pwd}".encode()).decode()
                if self.headers.get("Authorization") != expected:
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="Earthdata"')
                    self.end_headers()
                    return
                self.send_response(302)
                self.send_header("Location", f"http://localhost:{outer.data_port}/callback?code=x")
                self.end_headers()

        class Store(BaseHTTPRequestHandler):
            def log_message(self, *a): pass

            def do_GET(self):
                outer.storage_saw_auth = self.headers.get("Authorization")
                if outer.storage_saw_auth:  # like S3: pre-signed URL + Authorization header = rejected
                    self.send_response(400)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(len(PAYLOAD)))
                self.end_headers()
                self.wfile.write(PAYLOAD)

        self.servers = [ThreadingHTTPServer(("127.0.0.1", 0), h) for h in (Data, Urs, Store)]
        self.data_port, self.urs_port, self.store_port = (s.server_address[1] for s in self.servers)
        for s in self.servers:
            threading.Thread(target=s.serve_forever, daemon=True).start()

    def close(self):
        for s in self.servers:
            s.shutdown()
            s.server_close()


class TestEarthdataFlow(unittest.TestCase):
    def setUp(self):
        self.srv = _Servers()
        self.addCleanup(self.srv.close)
        self.old_host = api.NasaEarthdataSrtmClient.URS_HOST
        api.NasaEarthdataSrtmClient.URS_HOST = "127.0.0.1"
        self.addCleanup(lambda: setattr(api.NasaEarthdataSrtmClient, "URS_HOST", self.old_host))

    def _item(self):
        return api.SatelliteSceneItem(
            scene_id="x", title="N10E077", platform="SRTM", acquisition_date="", cloud_cover=None, size_mb=None,
            download_url=f"http://localhost:{self.srv.data_port}/file/N10E077.SRTMGL1.hgt.zip",
        )

    def test_download_succeeds_and_auth_is_not_leaked_to_storage(self):
        item = self._item()
        client = api.NasaEarthdataSrtmClient(username="u", password="p")
        with tempfile.TemporaryDirectory() as d:
            path = client.download_tile(item, d)
            self.assertEqual(PAYLOAD, Path(path).read_bytes())
        self.assertIsNone(self.srv.storage_saw_auth)

    def test_wrong_password_gives_clear_urs_error(self):
        item = self._item()
        client = api.NasaEarthdataSrtmClient(username="u", password="WRONG")
        with tempfile.TemporaryDirectory() as d, self.assertRaises(PermissionError) as cm:
            client.download_tile(item, d)
        self.assertIn("401", str(cm.exception))
        self.assertIn("127.0.0.1", str(cm.exception))
        self.assertIn("LP DAAC Data Pool", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
