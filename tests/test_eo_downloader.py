import io
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _bootstrap  # noqa: E402,F401  (aliases the plugin as IMTI_GIS_Toolkit, stubs qgis if absent)

from IMTI_GIS_Toolkit.core.aoi_utils import AoiExtent
import urllib.parse
from IMTI_GIS_Toolkit.core.api_clients import (
    SatelliteSceneItem,
    CopernicusDataspaceClient,
    ImdRainfallClient,
    NasaEarthdataSrtmClient,
    TnwrimsWfsClient,
    UsgsEarthExplorerClient,
)


class _FakeHttpResponse:
    def __init__(self, body_bytes: bytes, headers: dict[str, str] | None = None, url: str = ""):
        self._buf = io.BytesIO(body_bytes)
        self.headers = headers or {"Content-Length": str(len(body_bytes))}
        self._url = url

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def geturl(self) -> str:
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        return False


class TestEoClientsV13(unittest.TestCase):
    def setUp(self) -> None:
        self.aoi = AoiExtent(
            min_lon=79.05,
            min_lat=10.95,
            max_lon=79.18,
            max_lat=11.08,
            wkt_polygon="POLYGON((79.050000 10.950000, 79.180000 10.950000, 79.180000 11.080000, 79.050000 11.080000, 79.050000 10.950000))",
            geojson_polygon={"type": "Polygon", "coordinates": []},
            source_label="aoi.shp",
        )

    @patch("urllib.request.urlopen")
    def test_nasa_srtm_search(self, mock_urlopen):
        cmr_payload = {
            "feed": {
                "entry": [
                    {
                        "id": "G12345-LPDAAC",
                        "title": "N10E079.SRTMGL1.hgt.zip",
                        "time_start": "2000-02-11T00:00:00.000Z",
                        "granule_size": "24.5",
                        "links": [
                            {
                                "rel": "http://esipfed.org/ns/fedsearch/1.1/data#",
                                "href": "https://e4ftl01.cr.usgs.gov/MEASURES/SRTMGL1.003/2000.02.11/N10E079.SRTMGL1.hgt.zip",
                            }
                        ],
                    }
                ]
            }
        }
        mock_urlopen.return_value = _FakeHttpResponse(json.dumps(cmr_payload).encode("utf-8"))
        client = NasaEarthdataSrtmClient("demo_user", "demo_pass")
        tiles = client.search_tiles(self.aoi)
        self.assertEqual(len(tiles), 1)
        self.assertEqual(tiles[0].title, "N10E079.SRTMGL1.hgt.zip")

    @patch("urllib.request.urlopen")
    def test_usgs_landsat_web_login_and_stac_search(self, mock_urlopen):
        stac_resp = _FakeHttpResponse(
            json.dumps({
                "features": [
                    {
                        "id": "LC09_L2SP_143052_20260214_20260216_02_T1_SR",
                        "properties": {
                            "landsat:scene_id": "LC91430522026045LGN00",
                            "eo:cloud_cover": 6.2,
                            "datetime": "2026-02-14T05:01:22Z",
                        },
                        "assets": {},
                    }
                ]
            }).encode("utf-8")
        )
        mock_urlopen.return_value = stac_resp
        client = UsgsEarthExplorerClient("vallstn", "my_web_password", auth_mode="web_login")
        client.web_logged_in = True
        scenes = client.search_scenes(self.aoi, "2026-01-01", "2026-03-01", max_cloud_cover=20)
        self.assertEqual(len(scenes), 1)
        self.assertEqual(scenes[0].scene_id, "LC91430522026045LGN00")

    @patch("urllib.request.urlopen")
    def test_copernicus_sentinel_search(self, mock_urlopen):
        odata_resp = _FakeHttpResponse(
            json.dumps({
                "value": [
                    {
                        "Id": "9f1d2c3a-0000-4000-8000-abcdef123456",
                        "Name": "S2B_MSIL2A_20260220T050759_N0511_R019_T44PLU_20260220T081500.SAFE",
                        "ContentLength": 838860800,
                        "ContentDate": {"Start": "2026-02-20T05:07:59.024Z"},
                        "Attributes": [
                            {"Name": "cloudCover", "Value": 4.25},
                            {"Name": "productType", "Value": "S2MSI2A"},
                        ],
                    }
                ]
            }).encode("utf-8")
        )
        mock_urlopen.return_value = odata_resp
        client = CopernicusDataspaceClient("cdse@example.com", "secret")
        prods = client.search_products(self.aoi, "2026-02-01", "2026-03-01", mission="SENTINEL-2", max_cloud_cover=15)
        self.assertEqual(len(prods), 1)
        self.assertEqual(prods[0].platform, "Sentinel-2")

    def test_imd_rainfall_subset_and_individual_geotiff_export(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            cache_dir = tmp_path / "cache"
            out_dir = tmp_path / "out_tifs"
            cache_dir.mkdir(parents=True)

            n_days, n_lat, n_lon = 366, 129, 135
            cube = np.zeros((n_days, n_lat, n_lon), dtype="<f4")
            cube[152, 18, 50] = 42.5
            cube[153, 18, 50] = 18.25
            grd_file = cache_dir / "ind2024_rfp25.grd"
            cube.tofile(grd_file)

            client = ImdRainfallClient(
                dataset_key="rain_0p25",
                buffer_cells=1,
                mask_to_polygon=False,
                local_cache_dir=str(cache_dir),
            )
            items = client.build_daily_items(self.aoi, "2024-06-01", "2024-06-02")
            self.assertEqual(len(items), 2)
            tifs = client.export_selected_to_geotiffs(self.aoi, items, out_dir)
            self.assertEqual(len(tifs), 2)
            self.assertTrue(tifs[0].is_file())

    @patch("urllib.request.urlopen")
    def test_tnwrims_wfs_capabilities_and_aoi_download(self, mock_urlopen):
        caps_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<wfs:WFS_Capabilities version="1.1.0"
  xmlns:wfs="http://www.opengis.net/wfs"
  xmlns:ows="http://www.opengis.net/ows"
  xmlns:tamilnadu="https://tnwrims.tn.gov.in/tamilnadu">
  <FeatureTypeList>
    <FeatureType>
      <Name>tamilnadu:river_basins</Name>
      <Title>River Basins of Tamil Nadu</Title>
      <Abstract>Major river basin boundaries</Abstract>
      <DefaultSRS>urn:ogc:def:crs:EPSG::4326</DefaultSRS>
      <ows:WGS84BoundingBox>
        <ows:LowerCorner>76.0 8.0</ows:LowerCorner>
        <ows:UpperCorner>80.5 13.6</ows:UpperCorner>
      </ows:WGS84BoundingBox>
    </FeatureType>
    <FeatureType>
      <Name>tamilnadu:irrigation_tanks</Name>
      <Title>PWD Irrigation Tanks</Title>
      <DefaultSRS>urn:ogc:def:crs:EPSG::4326</DefaultSRS>
      <ows:WGS84BoundingBox>
        <ows:LowerCorner>76.2 8.2</ows:LowerCorner>
        <ows:UpperCorner>80.3 13.4</ows:UpperCorner>
      </ows:WGS84BoundingBox>
    </FeatureType>
  </FeatureTypeList>
</wfs:WFS_Capabilities>"""

        geojson_resp = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "id": "irrigation_tanks.101",
                    "properties": {"tank_name": "Vettriyur Eri", "ayacut_ha": 124.5},
                    "geometry": {"type": "Point", "coordinates": [79.11, 11.01]},
                },
                {
                    "type": "Feature",
                    "id": "irrigation_tanks.999",
                    "properties": {"tank_name": "Far Outside Tank"},
                    "geometry": {"type": "Point", "coordinates": [77.00, 9.00]},
                },
            ],
        }

        requested_urls: list[str] = []

        def _side_effect(req, timeout=90.0, context=None):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            requested_urls.append(url)
            if "GetCapabilities" in url:
                return _FakeHttpResponse(caps_xml)
            return _FakeHttpResponse(json.dumps(geojson_resp).encode("utf-8"))

        mock_urlopen.side_effect = _side_effect

        client = TnwrimsWfsClient()
        layers = client.fetch_available_layers(aoi=self.aoi)
        self.assertEqual(len(layers), 2)
        self.assertEqual(layers[0].scene_id, "tamilnadu:irrigation_tanks")
        self.assertEqual(layers[0].extra["overlap_note"], "Overlaps AOI")

        with tempfile.TemporaryDirectory() as tmpdir:
            saved_path, feat_cnt = client.download_layer_for_aoi(
                item=layers[0],
                aoi=self.aoi,
                output_dir=tmpdir,
                output_format="geojson",
                max_features=2500,
                clip_to_polygon=True,
            )
            self.assertTrue(saved_path.is_file())
            self.assertEqual(feat_cnt, 1)
            saved_json = json.loads(saved_path.read_text(encoding="utf-8"))
            self.assertEqual(saved_json["features"][0]["properties"]["tank_name"], "Vettriyur Eri")

        gf_urls = [u for u in requested_urls if "GetFeature" in u]
        self.assertEqual(len(gf_urls), 1)
        self.assertIn("bbox=79.050000%2C10.950000%2C79.180000%2C11.080000%2CEPSG%3A4326", gf_urls[0])
        self.assertIn("maxFeatures=2500", gf_urls[0])



    @patch("urllib.request.urlopen")
    def test_tnwrims_wfs_topology_exception_quadtree_recovery(self, mock_urlopen):
        """
        Simulates GeoServer throwing `TopologyException: side location conflict at 79.09575 10.99810`
        on the full village AOI and NE sub-tiles, verifying loose-BBOX retry, recursive quadtree
        sub-tiling, feature deduplication, and isolation of the single corrupt sub-cell.
        """
        village_aoi = AoiExtent(
            min_lon=79.065400,
            min_lat=10.953800,
            max_lon=79.105200,
            max_lat=10.998700,
            wkt_polygon=(
                "POLYGON((79.065400 10.953800, 79.105200 10.953800, "
                "79.105200 10.998700, 79.065400 10.998700, 79.065400 10.953800))"
            ),
            geojson_polygon={"type": "Polygon", "coordinates": []},
            source_label="village_boundary",
        )
        corrupt_lon, corrupt_lat = 79.095749999999995, 10.998100000000001
        topo_xml = (
            b'<?xml version="1.0" encoding="UTF-8"?>'
            b'<ows:ExceptionReport xmlns:ows="http://www.opengis.net/ows" version="1.0.0">'
            b'<ows:Exception exceptionCode="NoApplicableCode">'
            b'<ows:ExceptionText>TopologyException: side location conflict at '
            b'79.095749999999995 10.998100000000001. This can occur if the input geometry is invalid.'
            b'</ows:ExceptionText></ows:Exception></ows:ExceptionReport>'
        )

        def _side_effect(req, timeout=90.0, context=None):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            parsed = urllib.parse.urlparse(url)
            qs = urllib.parse.parse_qs(parsed.query)
            bbox_parts = [float(x) for x in qs["bbox"][0].split(",")[:4]]
            bx0, by0, bx1, by1 = bbox_parts
            if bx0 <= corrupt_lon <= bx1 and by0 <= corrupt_lat <= by1:
                return _FakeHttpResponse(topo_xml)
            # Return a clean parcel in valid quadrants (including a shared boundary parcel to test dedup)
            fc = {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "id": "survey_layer.1",
                        "properties": {"survey_no": "102/1"},
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [[
                                [79.070, 10.960],
                                [79.075, 10.960],
                                [79.075, 10.965],
                                [79.070, 10.965],
                                [79.070, 10.960],
                            ]],
                        },
                    },
                    {
                        "type": "Feature",
                        "id": f"survey_layer_{bx0:.4f}_{by0:.4f}",
                        "properties": {"survey_no": "clean_cell"},
                        "geometry": {
                            "type": "Polygon",
                            "coordinates": [[
                                [bx0 + 0.0002, by0 + 0.0002],
                                [bx0 + 0.0008, by0 + 0.0002],
                                [bx0 + 0.0008, by0 + 0.0008],
                                [bx0 + 0.0002, by0 + 0.0008],
                                [bx0 + 0.0002, by0 + 0.0002],
                            ]],
                        },
                    },
                ],
            }
            return _FakeHttpResponse(json.dumps(fc).encode("utf-8"))

        mock_urlopen.side_effect = _side_effect

        client = TnwrimsWfsClient()
        item = SatelliteSceneItem(
            platform="WFS",
            scene_id="tamilnadu:survey_layer",
            title="Survey Layer",
            acquisition_date="EPSG:4326",
            cloud_cover=None,
            size_mb=None,
            extra={"layer_name": "tamilnadu:survey_layer"},
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            saved_path, feat_cnt = client.download_layer_for_aoi(
                item=item,
                aoi=village_aoi,
                output_dir=tmpdir,
                output_format="geojson",
                max_features=5000,
                clip_to_polygon=True,
            )
            self.assertTrue(saved_path.is_file())
            self.assertGreater(feat_cnt, 1)
            self.assertEqual(len(client.last_download_warnings), 1)
            self.assertIn("Skipped corrupt server geometry", client.last_download_warnings[0])

    def test_tnwrims_wfs_client_side_invalid_bowtie_geometry_repair(self):
        """
        Verifies that a self-intersecting bow-tie polygon returned by GeoServer is repaired
        via OGR MakeValid/Buffer(0) before Intersects/Intersection so GEOS does not abort.
        """
        village_aoi = AoiExtent(
            min_lon=79.065400,
            min_lat=10.953800,
            max_lon=79.105200,
            max_lat=10.998700,
            wkt_polygon=(
                "POLYGON((79.065400 10.953800, 79.105200 10.953800, "
                "79.105200 10.998700, 79.065400 10.998700, 79.065400 10.953800))"
            ),
            geojson_polygon={"type": "Polygon", "coordinates": []},
            source_label="village_boundary",
        )
        bowtie_fc = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "id": "survey_layer.bowtie",
                    "properties": {"survey_no": "88/2A"},
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[
                            [79.0950, 10.9975],
                            [79.0965, 10.9986],
                            [79.0950, 10.9986],
                            [79.0965, 10.9975],
                            [79.0950, 10.9975],
                        ]],
                    },
                }
            ],
        }
        clipped = TnwrimsWfsClient._filter_geojson_to_polygon(
            bowtie_fc,
            aoi=village_aoi,
            clip_to_polygon=True,
        )
        self.assertEqual(len(clipped["features"]), 1)



    def test_usgs_landsat_rejects_1kb_json_error_and_falls_back_to_stac_geotiffs(self):
        """
        Reproduces the exact 84-byte JSON response (`{"errorMessage":"Unable to find product configuration",...}`)
        returned by EarthExplorer and verifies:
          1. No corrupt 1 KB .tar file is left on disk.
          2. The client falls back cleanly to downloading the authenticated USGS LandsatLook
             STAC GeoTIFF bands + MTL metadata into `<output_dir>/<scene_title>/`.
        """
        client = UsgsEarthExplorerClient("vallstn", "my_web_password", auth_mode="web_login")
        client.web_logged_in = True

        ee_err_json = b'{"errorMessage":"Unable to find product configuration","isPending":false,"url":null}'
        fake_tif_bytes = b"II*\x00" + (b"\x00" * 4096)
        fake_mtl_bytes = b"GROUP = LANDSAT_METADATA_FILE\n  DATE_ACQUIRED = 2026-11-19\nEND_GROUP\nEND\n"

        def _fake_open(req, timeout=45.0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "earthexplorer.usgs.gov/download/options/" in url:
                return _FakeHttpResponse(b"<html><body>No matching option</body></html>", {"Content-Type": "text/html"})
            if "earthexplorer.usgs.gov/download/" in url:
                return _FakeHttpResponse(
                    ee_err_json,
                    {"Content-Type": "application/json", "Content-Length": str(len(ee_err_json))},
                    url=url,
                )
            if url.endswith("_SR_B4.TIF"):
                return _FakeHttpResponse(
                    fake_tif_bytes,
                    {"Content-Type": "image/tiff", "Content-Length": str(len(fake_tif_bytes))},
                    url=url,
                )
            if url.endswith("_MTL.txt"):
                return _FakeHttpResponse(
                    fake_mtl_bytes,
                    {"Content-Type": "text/plain", "Content-Length": str(len(fake_mtl_bytes))},
                    url=url,
                )
            raise AssertionError(f"Unexpected URL: {url}")

        client.web_opener.open = _fake_open  # type: ignore[method-assign]

        item = SatelliteSceneItem(
            platform="Landsat",
            scene_id="LC91440522026323LGN00",
            title="LC09_L2SP_144052_20261119_20261120_02_T1",
            acquisition_date="2026-11-19",
            cloud_cover=12.4,
            size_mb=None,
            dataset_name="landsat_ot_c2_l2",
            extra={
                "entityId": "LC91440522026323LGN00",
                "displayId": "LC09_L2SP_144052_20261119_20261120_02_T1",
                "ee_dataset_id": "5e81f14f92acf9ef",
                "stac_assets": {
                    "red": {
                        "href": "https://landsatlook.usgs.gov/data/collection02/level-2/standard/oli-tirs/2026/144/052/LC09_L2SP_144052_20261119_20261120_02_T1/LC09_L2SP_144052_20261119_20261120_02_T1_SR_B4.TIF"
                    },
                    "mtl.txt": {
                        "href": "https://landsatlook.usgs.gov/data/collection02/level-2/standard/oli-tirs/2026/144/052/LC09_L2SP_144052_20261119_20261120_02_T1/LC09_L2SP_144052_20261119_20261120_02_T1_MTL.txt"
                    },
                },
            },
        )

        with tempfile.TemporaryDirectory() as tmpdir:
            saved = client.download_scene(item, tmpdir)
            self.assertTrue(saved.is_dir())
            self.assertEqual(saved.name, "LC09_L2SP_144052_20261119_20261120_02_T1")
            # Ensure no bogus 1KB .tar file exists
            self.assertFalse((Path(tmpdir) / "LC09_L2SP_144052_20261119_20261120_02_T1.tar").exists())
            self.assertTrue((saved / "LC09_L2SP_144052_20261119_20261120_02_T1_SR_B4.TIF").is_file())
            self.assertTrue((saved / "LC09_L2SP_144052_20261119_20261120_02_T1_MTL.txt").is_file())

    def test_usgs_landsat_ee_json_signed_url_bundle_download(self):
        """
        Verifies that when EarthExplorer returns a valid JSON response containing a signed `url`,
        `_download_via_web_session` follows that URL and saves the binary .tar archive.
        """
        client = UsgsEarthExplorerClient("vallstn", "my_web_password", auth_mode="web_login")
        client.web_logged_in = True

        opts_html = b'<button data-productId="5e81f14f92acf9ef">Level-2 Product Bundle</button>'
        ee_ok_json = json.dumps({
            "errorMessage": None,
            "isPending": False,
            "url": "https://earthexplorer.usgs.gov/download/files/LC09_L2SP_144052_20261119_20261120_02_T1.tar",
        }).encode("utf-8")
        tar_payload = b"USTAR_ARCHIVE_BINARY_PAYLOAD_" * 512

        def _fake_open(req, timeout=45.0):
            url = req.full_url if hasattr(req, "full_url") else str(req)
            if "/download/options/" in url:
                return _FakeHttpResponse(opts_html, {"Content-Type": "text/html"})
            if url.endswith("/download/5e81f14f92acf9ef/LC91440522026323LGN00/EE/"):
                return _FakeHttpResponse(ee_ok_json, {"Content-Type": "application/json"})
            if url.endswith(".tar"):
                return _FakeHttpResponse(
                    tar_payload,
                    {
                        "Content-Type": "application/x-tar",
                        "Content-Length": str(len(tar_payload)),
                        "Content-Disposition": 'attachment; filename="LC09_L2SP_144052_20261119_20261120_02_T1.tar"',
                    },
                    url=url,
                )
            raise AssertionError(f"Unexpected URL: {url}")

        client.web_opener.open = _fake_open  # type: ignore[method-assign]

        item = SatelliteSceneItem(
            platform="Landsat",
            scene_id="LC91440522026323LGN00",
            title="LC09_L2SP_144052_20261119_20261120_02_T1",
            acquisition_date="2026-11-19",
            cloud_cover=12.4,
            size_mb=None,
            dataset_name="landsat_ot_c2_l2",
            extra={"entityId": "LC91440522026323LGN00", "ee_dataset_id": "5e81f14f92acf9ef"},
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            saved = client.download_scene(item, tmpdir)
            self.assertTrue(saved.is_file())
            self.assertEqual(saved.stat().st_size, len(tar_payload))


if __name__ == "__main__":
    unittest.main()
