import base64
import http.cookiejar
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .aoi_utils import AoiExtent

ProgressCallback = Callable[[float, str], None]
CancelCheck = Callable[[], bool]


@dataclass
class SatelliteSceneItem:
    platform: str          # "SRTM" | "Landsat" | "Sentinel-1" | "Sentinel-2"
    scene_id: str          # Unique API ID / Entity ID / Granule ID
    title: str             # Human-readable product/tile name
    acquisition_date: str  # YYYY-MM-DD or ISO timestamp
    cloud_cover: float | None
    size_mb: float | None
    download_url: str = ""
    dataset_name: str = ""
    extra: dict[str, object] = field(default_factory=dict)


class _RedirectPreservingAuthHandler(urllib.request.HTTPRedirectHandler):
    """Preserves Authorization headers across trusted same-domain / CDSE / Earthdata redirects."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            auth = req.headers.get("Authorization") or req.unredirected_hdrs.get("Authorization")
            if auth:
                new_req.add_unredirected_header("Authorization", auth)
        return new_req


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Return 3xx responses as HTTPError so the caller can follow each hop itself."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _stream_response_to_file(
    resp,
    dest_path: Path,
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
    label: str = "",
) -> Path:
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")

    total_header = resp.headers.get("Content-Length")
    total_bytes = int(total_header) if total_header and total_header.isdigit() else 0
    downloaded = 0
    chunk_size = 256 * 1024  # 256 KB

    try:
        with open(tmp_path, "wb") as fh:
            while True:
                if cancel_check and cancel_check():
                    raise InterruptedError("Download canceled by user.")
                chunk = resp.read(chunk_size)
                if not chunk:
                    break
                fh.write(chunk)
                downloaded += len(chunk)
                if progress_cb and total_bytes > 0:
                    pct = min(100.0, (downloaded / total_bytes) * 100.0)
                    mb_done = downloaded / (1024 * 1024)
                    mb_tot = total_bytes / (1024 * 1024)
                    progress_cb(pct, f"Downloading {label}: {mb_done:.1f} / {mb_tot:.1f} MB")
        # Guard against servers returning HTTP 200 with a small JSON/HTML error body
        # disguised as a .tar, .zip, .tif, or .hgt download.
        if dest_path.suffix.lower() in {".tar", ".gz", ".tgz", ".zip", ".tif", ".tiff", ".hgt"}:
            file_size = tmp_path.stat().st_size
            if file_size == 0:
                raise RuntimeError(f"Server returned an empty (0-byte) file for '{dest_path.name}'.")
            if file_size < 16384:
                head_bytes = tmp_path.read_bytes()[:2048]
                stripped = head_bytes.lstrip()
                if stripped.startswith((b"{", b"[", b"<")):
                    preview = stripped.decode("utf-8", errors="replace")[:300]
                    raise RuntimeError(
                        f"Server returned an error payload instead of binary data for '{dest_path.name}': {preview}"
                    )

        tmp_path.replace(dest_path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise

    return dest_path


DEM_MEMBER_SUFFIXES = {".hgt", ".tif", ".tiff"}


def _file_crc32(path: Path) -> int:
    crc = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            crc = zlib.crc32(chunk, crc)
    return crc & 0xFFFFFFFF


def _same_content(path: Path, info: zipfile.ZipInfo) -> bool:
    """True if ``path`` already holds exactly this archive member (size + CRC-32)."""
    try:
        return path.is_file() and path.stat().st_size == info.file_size and _file_crc32(path) == info.CRC
    except OSError:
        return False


def writable_output_path(path: str | Path) -> Path:
    """Return ``path`` if it can be (over)written, else the first free ``name_2``, ``name_3`` ... variant.

    On Windows a file that is still loaded in QGIS (or any open handle) cannot be replaced; the same name is
    simply reused when it is free.
    """
    path = Path(path)
    if not path.exists():
        return path
    try:
        with open(path, "ab"):
            return path
    except OSError:
        pass
    for n in range(2, 1000):
        cand = path.with_name(f"{path.stem}_{n}{path.suffix}")
        if not cand.exists():
            return cand
        try:
            with open(cand, "ab"):
                return cand
        except OSError:
            continue
    raise RuntimeError(f"Cannot find a writable file name next to '{path}'.")


def extract_dem_zip(zip_path: str | Path, output_dir: str | Path, keep_zip: bool = True) -> list[Path]:
    """Extract the elevation raster(s) of an SRTM / NASADEM tile archive into ``output_dir``.

    * Only ``.hgt`` / ``.tif`` members are written (auxiliary ``.num`` / ``.swb`` / ``.xml`` files are skipped).
    * Member names are flattened to their file name, so a malicious archive cannot write outside
      ``output_dir`` (zip-slip).
    * The archive is integrity-checked first; with ``keep_zip=False`` it is deleted only after every
      raster has been extracted successfully.
    * A raster that already exists with identical content (size + CRC-32) is reused - this also covers a tile
      that is currently loaded in QGIS (Windows cannot replace open files).
    * If a *different* file of that name exists (e.g. SRTMGL1 vs NASADEM tiles share the name ``n10e078.hgt``;
      Windows names are case-insensitive) or it is locked, the raster is extracted into a sub-folder named after
      the archive. ``.hgt`` files must keep their name because GDAL reads their position from it.

    Returns the extracted raster paths. Raises ``RuntimeError`` for a corrupt archive, one without any elevation
    raster, or when a target is locked and cannot be worked around.
    """
    zip_path = Path(zip_path)
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[Path] = []
    try:
        with zipfile.ZipFile(zip_path) as zf:
            bad = zf.testzip()
            if bad:
                raise RuntimeError(f"Corrupt archive '{zip_path.name}': bad member '{bad}'.")
            for info in zf.infolist():
                if info.is_dir():
                    continue
                name = Path(info.filename.replace("\\", "/")).name
                if not name or Path(name).suffix.lower() not in DEM_MEMBER_SUFFIXES:
                    continue
                target = out_dir / name
                if target.exists() and _same_content(target, info):
                    extracted.append(target)  # identical file already there (possibly open in QGIS)
                    continue
                if target.exists():
                    target = out_dir / zip_path.stem / name  # different product / locked: keep both, same file name
                    if target.exists() and _same_content(target, info):
                        extracted.append(target)
                        continue
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp = target.with_name(target.name + ".part")
                try:
                    with zf.open(info) as src, open(tmp, "wb") as dst:
                        while True:
                            chunk = src.read(1024 * 1024)
                            if not chunk:
                                break
                            dst.write(chunk)
                    tmp.replace(target)
                except OSError as exc:
                    tmp.unlink(missing_ok=True)
                    raise RuntimeError(
                        f"Cannot write '{target}': {exc}. If this DEM is loaded in QGIS, remove the layer "
                        "(or choose another output folder) and download again."
                    ) from exc
                extracted.append(target)
    except zipfile.BadZipFile as exc:
        raise RuntimeError(f"'{zip_path.name}' is not a valid zip archive: {exc}") from exc
    if not extracted:
        raise RuntimeError(f"No elevation raster (.hgt/.tif) found inside '{zip_path.name}'.")
    if not keep_zip:
        zip_path.unlink(missing_ok=True)
    return extracted


# ==============================================================================
# 1. NASA Earthdata Search (https://search.earthdata.nasa.gov/) -> SRTM DEM Client
# ==============================================================================
class NasaEarthdataSrtmClient:
    """Searches NASA CMR for SRTM / NASADEM tiles and downloads via Earthdata URS login."""

    CMR_GRANULES_URL = "https://cmr.earthdata.nasa.gov/search/granules.json"

    def __init__(self, username: str, password: str, bearer_token: str = "") -> None:
        self.username = username.strip()
        self.password = password
        self.bearer_token = bearer_token.strip()

    def test_connection(self) -> str:
        if not self.bearer_token and (not self.username or not self.password):
            raise ValueError("Enter your NASA Earthdata username & password (or Bearer Token).")
        # Verify CMR reachability + credential format
        req = urllib.request.Request(
            f"{self.CMR_GRANULES_URL}?short_name=SRTMGL1&page_size=1",
            headers={"Accept": "application/json", "User-Agent": "QGIS-EO-Downloader/1.1"},
        )
        with urllib.request.urlopen(req, timeout=20.0) as resp:
            if resp.status != 200:
                raise RuntimeError(f"NASA CMR returned HTTP {resp.status}")
        mode = "Bearer Token" if self.bearer_token else f"URS Account ({self.username})"
        return (
            f"NASA Earthdata CMR reachable; configured with {mode}. "
            "(The username/password themselves are only verified when a download starts.)"
        )

    def search_tiles(
        self,
        aoi: AoiExtent,
        short_name: str = "SRTMGL1",
        version: str = "003",
        page_size: int = 200,
    ) -> list[SatelliteSceneItem]:
        params = {
            "short_name": short_name,
            "version": version,
            "bounding_box": aoi.bbox_csv,
            "page_size": str(page_size),
        }
        url = f"{self.CMR_GRANULES_URL}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": "QGIS-EO-Downloader/1.1"},
        )
        try:
            with urllib.request.urlopen(req, timeout=45.0) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"NASA CMR search HTTP {exc.code}: {err}") from exc
        except urllib.error.URLError as exc:
            raise ConnectionError(f"Cannot connect to NASA CMR API: {exc}") from exc

        entries = payload.get("feed", {}).get("entry", [])
        results: list[SatelliteSceneItem] = []
        for entry in entries:
            granule_id = str(entry.get("id", ""))
            title = str(entry.get("title", granule_id))
            time_start = str(entry.get("time_start", ""))[:10]
            size_val = entry.get("granule_size")
            size_mb = float(size_val) if size_val is not None else None

            dl_url = ""
            for link in entry.get("links", []):
                href = str(link.get("href", ""))
                rel = str(link.get("rel", ""))
                if href.startswith("https://") and rel.endswith("/data#") and not href.endswith(".xml"):
                    dl_url = href
                    break
            if not dl_url:
                for link in entry.get("links", []):
                    href = str(link.get("href", ""))
                    if href.startswith("https://") and (
                        href.endswith(".zip") or href.endswith(".hgt") or href.endswith(".tif")
                    ):
                        dl_url = href
                        break

            if not dl_url:
                continue

            results.append(
                SatelliteSceneItem(
                    platform="SRTM",
                    scene_id=granule_id,
                    title=title,
                    acquisition_date=time_start or "2000-02-11",
                    cloud_cover=None,
                    size_mb=size_mb,
                    download_url=dl_url,
                    dataset_name=short_name,
                    extra={"boxes": entry.get("boxes", [])},
                )
            )
        return results

    URS_HOST = "urs.earthdata.nasa.gov"
    MAX_REDIRECTS = 12
    USER_AGENT = "QGIS-EO-Downloader/1.1"

    def _open_with_urs(self, url: str, timeout: float = 180.0):
        """GET ``url`` following redirects manually, the way NASA's own download recipes do.

        * Earthdata Login (URS) gets the Basic credentials **pre-emptively**; every other host gets none.
          (The previous implementation waited for a 401 challenge and then forwarded the Authorization header
          to every redirect target, including the pre-signed S3 URL that LP DAAC finally redirects to - S3
          refuses such requests.)
        * A Bearer token, if supplied, is sent only on the first request (to the data host).
        * Cookies are kept across hops (URS sets session cookies).
        """
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()), _NoRedirectHandler())
        basic = base64.b64encode(f"{self.username}:{self.password}".encode()).decode() if self.username and self.password else ""
        current = url
        for hop in range(self.MAX_REDIRECTS):
            host = (urllib.parse.urlsplit(current).hostname or "").lower()
            req = urllib.request.Request(current, headers={"User-Agent": self.USER_AGENT})
            if host == self.URS_HOST and basic:
                req.add_header("Authorization", f"Basic {basic}")
            elif hop == 0 and self.bearer_token:
                req.add_header("Authorization", f"Bearer {self.bearer_token}")
            try:
                return opener.open(req, timeout=timeout)
            except urllib.error.HTTPError as exc:
                if exc.code in (301, 302, 303, 307, 308):
                    location = exc.headers.get("Location")
                    exc.close()
                    if not location:
                        raise RuntimeError(f"HTTP {exc.code} from {host} without a Location header.") from exc
                    current = urllib.parse.urljoin(current, location)
                    continue
                if exc.code in (401, 403):
                    on_urs = host == self.URS_HOST
                    hint = (
                        "Earthdata Login rejected the username/password. Check them at "
                        "https://urs.earthdata.nasa.gov and make sure the application 'LP DAAC Data Pool' "
                        "is approved in your profile (Applications -> Authorized Apps)."
                        if on_urs
                        else f"The data server '{host}' refused the request - authorize 'LP DAAC Data Pool' "
                        "(and accept the EULA) in your Earthdata profile, or check the Bearer token."
                    )
                    raise PermissionError(f"NASA Earthdata authentication failed (HTTP {exc.code} from {host}). {hint}") from exc
                raise RuntimeError(f"SRTM download HTTP {exc.code} from {host}: {exc.reason}") from exc
        raise RuntimeError(f"Too many redirects (> {self.MAX_REDIRECTS}) while contacting NASA Earthdata.")

    def download_tile(
        self,
        item: SatelliteSceneItem,
        output_dir: str | Path,
        progress_cb: ProgressCallback | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> Path:
        if not self.bearer_token and (not self.username or not self.password):
            raise ValueError(
                "NASA Earthdata credentials required. Provide your Earthdata Login username & password (or Bearer Token)."
            )
        if not item.download_url:
            raise ValueError(f"No download URL available for SRTM granule '{item.title}'.")

        filename = Path(urllib.parse.urlparse(item.download_url).path).name or f"{item.title}.hgt.zip"
        dest_path = Path(output_dir) / filename

        with self._open_with_urs(item.download_url) as resp:
            content_type = resp.headers.get("Content-Type", "")
            if "text/html" in content_type.lower():
                raise PermissionError(
                    "NASA Earthdata returned an HTML login/EULA page instead of DEM data. "
                    "Verify your Earthdata username/password and ensure 'LP DAAC Data Pool' is authorized in your Earthdata profile."
                )
            return _stream_response_to_file(
                resp,
                dest_path,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
                label=filename,
            )


# ==============================================================================
# 2. USGS EarthExplorer Client (Dual-Mode: Web SSO Login + M2M Application Token)
# ==============================================================================
class UsgsEarthExplorerClient:
    """
    Supports TWO authentication paths for USGS EarthExplorer:
      1. `web_login` (default): Logs directly into `https://ers.cr.usgs.gov/login` with your
         standard EarthExplorer username & password (no M2M role approval required), searches
         via USGS LandsatLook STAC (`landsatlook.usgs.gov/stac-server/search`), and downloads
         bundles via the authenticated `earthexplorer.usgs.gov` web session.
      2. `m2m_token`: Authenticates via `https://m2m.cr.usgs.gov/api/api/json/stable/login-token`
         using a USGS M2M Application Token.
    """

    M2M_BASE_URL = "https://m2m.cr.usgs.gov/api/api/json/stable"
    ERS_LOGIN_URL = "https://ers.cr.usgs.gov/login"
    EE_HOME_URL = "https://earthexplorer.usgs.gov/"
    EE_DOWNLOAD_OPTIONS_URL = "https://earthexplorer.usgs.gov/download/options/{dataset_id}/{entity_id}/"
    EE_DOWNLOAD_URL = "https://earthexplorer.usgs.gov/download/{dataset_id}/{entity_id}/EE/"
    STAC_SEARCH_URL = "https://landsatlook.usgs.gov/stac-server/search"

    # Mapping between M2M dataset names, STAC collection IDs, and EarthExplorer dataset/product IDs
    DATASET_META: dict[str, dict[str, object]] = {
        "landsat_ot_c2_l2": {
            "stac_collection": "landsat-c2l2-sr",
            "ee_dataset_id": "5e81f14f92acf9ef",
            "ee_product_ids": ["5e81f14f92acf9ef", "632210d4770592cf"],
        },
        "landsat_ot_c2_l1": {
            "stac_collection": "landsat-c2l1",
            "ee_dataset_id": "5e81f14ff4f9941c",
            "ee_product_ids": ["5e81f14ff4f9941c", "63231219fdd8c4e5"],
        },
        "landsat_etm_c2_l2": {
            "stac_collection": "landsat-c2l2-sr",
            "ee_dataset_id": "5e83d14f30ea90a9",
            "ee_product_ids": ["5e83d14f30ea90a9", "632312ba6c0988ef"],
        },
        "landsat_tm_c2_l2": {
            "stac_collection": "landsat-c2l2-sr",
            "ee_dataset_id": "5e83d11933473bc5",
            "ee_product_ids": ["5e83d11933473bc5", "632312ba6c0988ef"],
        },
    }

    _USER_AGENT = (
        "Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0"
    )

    def __init__(
        self,
        username: str,
        secret: str,
        auth_mode: str = "web_login",  # "web_login" | "m2m_token"
    ) -> None:
        self.username = username.strip()
        self.secret = secret.strip()
        self.auth_mode = auth_mode if auth_mode in {"web_login", "m2m_token"} else "web_login"
        self.api_key: str = ""
        self.cookie_jar = http.cookiejar.CookieJar()
        self.web_opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookie_jar),
            urllib.request.HTTPRedirectHandler(),
        )
        self.web_logged_in: bool = False

    # --- M2M Helpers ---
    def _post_m2m_json(
        self,
        endpoint: str,
        payload: dict[str, object],
        timeout: float = 60.0,
    ) -> dict[str, object]:
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "QGIS-EO-Downloader/1.1",
        }
        if self.api_key:
            headers["X-Auth-Token"] = self.api_key

        req = urllib.request.Request(
            f"{self.M2M_BASE_URL}/{endpoint}",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_txt = exc.read().decode("utf-8", errors="replace")
            if exc.code == 401 or "AUTH_INVALID" in err_txt:
                raise PermissionError(
                    "USGS M2M Application Token rejected (HTTP 401 AUTH_INVALID). "
                    "Ensure you pasted a valid 64-character M2M Application Token from "
                    "https://ers.cr.usgs.gov/profile/access (NOT your website password), "
                    "or switch Auth Mode to 'EarthExplorer Web Login (Username + Password)'."
                ) from exc
            raise RuntimeError(f"USGS M2M '{endpoint}' HTTP {exc.code}: {err_txt}") from exc
        except urllib.error.URLError as exc:
            raise ConnectionError(f"Cannot connect to USGS M2M API: {exc}") from exc

        if data.get("errorCode"):
            raise RuntimeError(f"USGS M2M Error ({data.get('errorCode')}): {data.get('errorMessage')}")
        return data

    # --- EarthExplorer Web SSO Login (ers.cr.usgs.gov/login) ---
    @staticmethod
    def _extract_hidden_inputs(html_text: str) -> dict[str, str]:
        fields: dict[str, str] = {}
        for tag in re.findall(r"<input\b[^>]*>", html_text, flags=re.IGNORECASE):
            type_m = re.search(r'type=["\']([^"\']+)["\']', tag, flags=re.IGNORECASE)
            name_m = re.search(r'name=["\']([^"\']+)["\']', tag, flags=re.IGNORECASE)
            val_m = re.search(r'value=["\']([^"\']*)["\']', tag, flags=re.IGNORECASE)
            if name_m and (not type_m or type_m.group(1).lower() == "hidden"):
                fields[name_m.group(1)] = val_m.group(1) if val_m else ""
        return fields

    def _login_web_sso(self) -> str:
        # 1. Fetch ERS login page to obtain CSRF token & initial session cookies
        get_req = urllib.request.Request(
            self.ERS_LOGIN_URL,
            headers={
                "User-Agent": self._USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
        )
        try:
            with self.web_opener.open(get_req, timeout=45.0) as resp:
                login_html = resp.read().decode("utf-8", errors="replace")
        except urllib.error.URLError as exc:
            raise ConnectionError(f"Cannot reach USGS ERS login portal ({self.ERS_LOGIN_URL}): {exc}") from exc

        form_fields = self._extract_hidden_inputs(login_html)
        form_fields["username"] = self.username
        form_fields["password"] = self.secret

        encoded_body = urllib.parse.urlencode(form_fields).encode("utf-8")
        post_req = urllib.request.Request(
            self.ERS_LOGIN_URL,
            data=encoded_body,
            headers={
                "User-Agent": self._USER_AGENT,
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": "https://ers.cr.usgs.gov",
                "Referer": self.ERS_LOGIN_URL,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            },
            method="POST",
        )
        try:
            with self.web_opener.open(post_req, timeout=45.0) as resp:
                post_html = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise PermissionError(f"USGS ERS Web Login HTTP {exc.code}: {exc.reason}") from exc

        # 2. Verify session against EarthExplorer home page (looks for Logout [username] or SSO cookie)
        ee_req = urllib.request.Request(
            self.EE_HOME_URL,
            headers={"User-Agent": self._USER_AGENT},
        )
        with self.web_opener.open(ee_req, timeout=45.0) as ee_resp:
            ee_html = ee_resp.read().decode("utf-8", errors="replace")

        cookie_names = {c.name for c in self.cookie_jar}
        has_sso_cookie = any("EROS_SSO" in name or "PHPSESSID" in name for name in cookie_names)
        user_visible = f"[{self.username}]".lower() in ee_html.lower() or "logout" in ee_html.lower()

        if not user_visible and not any("EROS_SSO" in name for name in cookie_names):
            err_match = re.search(
                r'class=["\'][^"\']*(?:error|alert-danger)[^"\']*["\'][^>]*>(.*?)</',
                post_html,
                flags=re.IGNORECASE | re.DOTALL,
            )
            detail = re.sub(r"<[^>]+>", " ", err_match.group(1)).strip() if err_match else ""
            hint = f" ({detail})" if detail else ""
            raise PermissionError(
                f"USGS EarthExplorer web login failed for user '{self.username}'{hint}. "
                "Verify your EarthExplorer username & password at https://ers.cr.usgs.gov/login."
            )

        if not has_sso_cookie:
            raise PermissionError("USGS EarthExplorer did not establish a session cookie.")

        self.web_logged_in = True
        return f"Authenticated on USGS EarthExplorer Web Portal as [{self.username}]."

    def login(self) -> str:
        if not self.username or not self.secret:
            raise ValueError("USGS EarthExplorer username and Password / Application Token are required.")

        if self.auth_mode == "m2m_token":
            data = self._post_m2m_json("login-token", {"username": self.username, "token": self.secret})
            self.api_key = str(data.get("data") or "")
            if not self.api_key:
                raise PermissionError("USGS M2M login-token did not return an X-Auth-Token.")
            return f"Authenticated on USGS M2M API as [{self.username}]."

        return self._login_web_sso()

    def logout(self) -> None:
        if self.api_key:
            try:
                self._post_m2m_json("logout", {})
            except Exception:
                pass
            self.api_key = ""
        self.web_logged_in = False

    # --- Scene Search (M2M or LandsatLook STAC) ---
    def _search_via_stac(
        self,
        aoi: AoiExtent,
        start_date: str,
        end_date: str,
        max_cloud_cover: int,
        dataset_name: str,
        max_results: int,
    ) -> list[SatelliteSceneItem]:
        meta = self.DATASET_META.get(dataset_name, self.DATASET_META["landsat_ot_c2_l2"])
        stac_collection = str(meta["stac_collection"])

        query_filters: dict[str, object] = {
            "eo:cloud_cover": {"lte": float(max_cloud_cover)},
        }
        if dataset_name == "landsat_ot_c2_l2":
            query_filters["platform"] = {"in": ["LANDSAT_8", "LANDSAT_9"]}
        elif dataset_name == "landsat_etm_c2_l2":
            query_filters["platform"] = {"in": ["LANDSAT_7"]}
        elif dataset_name == "landsat_tm_c2_l2":
            query_filters["platform"] = {"in": ["LANDSAT_4", "LANDSAT_5"]}

        stac_body = {
            "collections": [stac_collection],
            "bbox": [aoi.min_lon, aoi.min_lat, aoi.max_lon, aoi.max_lat],
            "datetime": f"{start_date}T00:00:00Z/{end_date}T23:59:59Z",
            "query": query_filters,
            "limit": int(max_results),
        }

        req = urllib.request.Request(
            self.STAC_SEARCH_URL,
            data=json.dumps(stac_body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/geo+json, application/json",
                "User-Agent": "QGIS-EO-Downloader/1.1",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60.0) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"USGS LandsatLook STAC search HTTP {exc.code}: {err}") from exc
        except urllib.error.URLError as exc:
            raise ConnectionError(f"Cannot connect to USGS LandsatLook STAC server: {exc}") from exc

        items: list[SatelliteSceneItem] = []
        for feat in payload.get("features") or []:
            props = feat.get("properties") or {}
            display_id = str(feat.get("id", ""))
            clean_display_id = re.sub(r"_(SR|ST)$", "", display_id)
            entity_id = str(props.get("landsat:scene_id") or clean_display_id)
            cc_raw = props.get("eo:cloud_cover")
            cloud_cover = float(cc_raw) if cc_raw is not None else None
            dt_str = str(props.get("datetime") or "")[:10]

            assets = feat.get("assets") or {}
            items.append(
                SatelliteSceneItem(
                    platform="Landsat",
                    scene_id=entity_id,
                    title=clean_display_id,
                    acquisition_date=dt_str,
                    cloud_cover=cloud_cover,
                    size_mb=None,
                    dataset_name=dataset_name,
                    extra={
                        "entityId": entity_id,
                        "displayId": clean_display_id,
                        "ee_dataset_id": str(meta["ee_dataset_id"]),
                        "stac_assets": assets,
                    },
                )
            )
        items.sort(key=lambda x: x.acquisition_date, reverse=True)
        return items

    def search_scenes(
        self,
        aoi: AoiExtent,
        start_date: str,
        end_date: str,
        max_cloud_cover: int = 20,
        dataset_name: str = "landsat_ot_c2_l2",
        max_results: int = 100,
    ) -> list[SatelliteSceneItem]:
        if self.auth_mode == "m2m_token":
            if not self.api_key:
                self.login()
            scene_filter: dict[str, object] = {
                "spatialFilter": {
                    "filterType": "mbr",
                    "lowerLeft": {"latitude": aoi.min_lat, "longitude": aoi.min_lon},
                    "upperRight": {"latitude": aoi.max_lat, "longitude": aoi.max_lon},
                },
                "acquisitionFilter": {"start": start_date, "end": end_date},
                "cloudCoverFilter": {"min": 0, "max": int(max_cloud_cover), "includeUnknown": False},
            }
            resp = self._post_m2m_json(
                "scene-search",
                {
                    "datasetName": dataset_name,
                    "sceneFilter": scene_filter,
                    "maxResults": int(max_results),
                    "metadataType": "summary",
                },
            )
            records = (resp.get("data") or {}).get("results") or []
            items: list[SatelliteSceneItem] = []
            for rec in records:
                entity_id = str(rec.get("entityId", ""))
                display_id = str(rec.get("displayId", entity_id))
                cc_raw = rec.get("cloudCover")
                cloud_cover = float(cc_raw) if cc_raw is not None and str(cc_raw) != "" else None
                temporal = rec.get("temporalCoverage") or {}
                acq_date = str(temporal.get("startDate") or rec.get("publishDate") or "")[:10]
                items.append(
                    SatelliteSceneItem(
                        platform="Landsat",
                        scene_id=entity_id,
                        title=display_id,
                        acquisition_date=acq_date,
                        cloud_cover=cloud_cover,
                        size_mb=None,
                        dataset_name=dataset_name,
                        extra={"entityId": entity_id, "displayId": display_id},
                    )
                )
            return items

        # Web Login Mode: verify EarthExplorer web credentials, then query LandsatLook STAC
        if not self.web_logged_in:
            self.login()
        return self._search_via_stac(aoi, start_date, end_date, max_cloud_cover, dataset_name, max_results)

    # --- Scene Download Helpers (EarthExplorer Web Session + LandsatLook STAC Assets) ---
    def _discover_ee_product_ids(self, ee_dataset_id: str, entity_id: str) -> list[str]:
        """
        Inspects EarthExplorer's `/download/options/{dataset_id}/{entity_id}/` HTML modal
        for `data-productId` attributes or `/download/<product_id>/...` links.
        """
        opts_url = self.EE_DOWNLOAD_OPTIONS_URL.format(dataset_id=ee_dataset_id, entity_id=entity_id)
        opts_req = urllib.request.Request(
            opts_url,
            headers={
                "User-Agent": self._USER_AGENT,
                "Referer": self.EE_HOME_URL,
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        found_ids: list[str] = []
        try:
            with self.web_opener.open(opts_req, timeout=45.0) as resp:
                opts_html = resp.read().decode("utf-8", errors="replace")

            # 1. Look for button/link tags with data-productId="..." (preferring Product Bundle)
            bundle_ids: list[str] = []
            other_ids: list[str] = []
            for tag in re.findall(r"<[^>]+data-productId=[^>]+>", opts_html, flags=re.IGNORECASE):
                m_id = re.search(r'data-productId=["\']([A-Za-z0-9_-]+)["\']', tag, flags=re.IGNORECASE)
                if not m_id:
                    continue
                pid = m_id.group(1)
                if "bundle" in tag.lower() or "tar" in tag.lower():
                    if pid not in bundle_ids:
                        bundle_ids.append(pid)
                elif pid not in other_ids:
                    other_ids.append(pid)
            found_ids.extend(bundle_ids)
            found_ids.extend(p for p in other_ids if p not in found_ids)

            # 2. Look for explicit /download/<product_id>/<entity_id>/ or /download/<product_id>/<dataset_id>/<entity_id>/
            for pat in (
                rf"/download/([A-Za-z0-9_-]+)/{re.escape(entity_id)}/",
                rf"/download/([A-Za-z0-9_-]+)/{re.escape(ee_dataset_id)}/{re.escape(entity_id)}/",
            ):
                for pid in re.findall(pat, opts_html):
                    if pid.lower() not in {"options", "external"} and pid not in found_ids:
                        found_ids.append(pid)
        except Exception:
            pass
        return found_ids

    def _try_download_ee_bundle_url(
        self,
        dl_url: str,
        item: SatelliteSceneItem,
        output_dir: str | Path,
        progress_cb: ProgressCallback | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> tuple[Path | None, str]:
        """
        Attempts to download a Landsat bundle from an EarthExplorer `/download/...` endpoint.
        Handles both direct binary streams AND EarthExplorer's AJAX JSON responses:
          - `{"errorMessage":"Unable to find product configuration","isPending":false,"url":null}`
          - `{"errorMessage":null,"isPending":false,"url":"https://..."}`
        Returns `(saved_path, error_detail)`.
        """
        dl_req = urllib.request.Request(
            dl_url,
            headers={
                "User-Agent": self._USER_AGENT,
                "Referer": self.EE_HOME_URL,
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        try:
            with self.web_opener.open(dl_req, timeout=300.0) as resp:
                ctype = resp.headers.get("Content-Type", "").lower()

                # Case A: EarthExplorer AJAX JSON response
                if "application/json" in ctype or "text/plain" in ctype:
                    raw_txt = resp.read().decode("utf-8", errors="replace").strip()
                    try:
                        payload = json.loads(raw_txt)
                    except json.JSONDecodeError:
                        return None, f"Unexpected non-JSON text response from {dl_url}: {raw_txt[:160]}"

                    err_msg = payload.get("errorMessage")
                    if err_msg:
                        return None, str(err_msg)

                    resolved_url = str(payload.get("url") or "").strip()
                    if not resolved_url:
                        if payload.get("isPending"):
                            return None, "EarthExplorer bundle is still staging (isPending=true)."
                        return None, f"EarthExplorer returned empty download URL for {dl_url}."

                    # Follow the signed download URL returned in JSON
                    signed_req = urllib.request.Request(
                        resolved_url,
                        headers={"User-Agent": self._USER_AGENT, "Referer": self.EE_HOME_URL},
                    )
                    with self.web_opener.open(signed_req, timeout=300.0) as bin_resp:
                        bin_ctype = bin_resp.headers.get("Content-Type", "").lower()
                        if "text/html" in bin_ctype or "application/json" in bin_ctype:
                            return None, f"Signed URL returned {bin_ctype} instead of archive."
                        disp = bin_resp.headers.get("Content-Disposition", "")
                        filename = f"{item.title}.tar"
                        if "filename=" in disp:
                            filename = disp.split("filename=", 1)[1].strip().strip('"')
                        else:
                            url_name = Path(urllib.parse.urlparse(bin_resp.geturl()).path).name
                            if url_name and "." in url_name:
                                filename = url_name
                        saved = _stream_response_to_file(
                            bin_resp,
                            Path(output_dir) / filename,
                            progress_cb=progress_cb,
                            cancel_check=cancel_check,
                            label=filename,
                        )
                        return saved, ""

                # Case B: HTML login/notice page
                if "text/html" in ctype:
                    return None, "EarthExplorer returned an HTML notice/login page."

                # Case C: Direct binary stream (application/x-tar / application/octet-stream)
                disp = resp.headers.get("Content-Disposition", "")
                filename = f"{item.title}.tar"
                if "filename=" in disp:
                    filename = disp.split("filename=", 1)[1].strip().strip('"')
                else:
                    url_name = Path(urllib.parse.urlparse(resp.geturl()).path).name
                    if url_name and "." in url_name:
                        filename = url_name

                saved = _stream_response_to_file(
                    resp,
                    Path(output_dir) / filename,
                    progress_cb=progress_cb,
                    cancel_check=cancel_check,
                    label=filename,
                )
                return saved, ""
        except urllib.error.HTTPError as exc:
            return None, f"HTTP {exc.code}: {exc.reason}"
        except Exception as exc:
            return None, str(exc)

    def _fetch_stac_assets_for_scene(self, item: SatelliteSceneItem) -> dict[str, dict[str, object]]:
        existing = item.extra.get("stac_assets")
        if isinstance(existing, dict) and existing:
            return existing  # type: ignore[return-value]

        meta = self.DATASET_META.get(item.dataset_name, self.DATASET_META["landsat_ot_c2_l2"])
        stac_collection = str(meta["stac_collection"])
        candidate_ids = [item.title]
        if item.dataset_name in {"landsat_ot_c2_l2", "landsat_etm_c2_l2", "landsat_tm_c2_l2"}:
            candidate_ids.insert(0, f"{item.title}_SR")

        body = {
            "collections": [stac_collection],
            "ids": candidate_ids,
            "limit": 5,
        }
        req = urllib.request.Request(
            self.STAC_SEARCH_URL,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "application/geo+json, application/json",
                "User-Agent": "QGIS-EO-Downloader/1.1",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=45.0) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            feats = payload.get("features") or []
            if feats:
                assets = feats[0].get("assets") or {}
                if isinstance(assets, dict):
                    item.extra["stac_assets"] = assets
                    return assets  # type: ignore[return-value]
        except Exception:
            pass
        return {}

    def _download_stac_assets_via_web(
        self,
        item: SatelliteSceneItem,
        output_dir: str | Path,
        progress_cb: ProgressCallback | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> Path:
        """
        Downloads all GeoTIFF science bands (.TIF) and metadata files (MTL.txt, MTL.xml, ANG.txt)
        directly from USGS LandsatLook HTTPS (`https://landsatlook.usgs.gov/data/collection02/...`)
        using the authenticated `ers.cr.usgs.gov/login` cookie session (`self.web_opener`).
        """
        if not self.web_logged_in:
            self.login()

        assets = self._fetch_stac_assets_for_scene(item)
        if not assets:
            raise RuntimeError(
                f"No downloadable USGS LandsatLook STAC assets found for scene '{item.title}'."
            )

        download_urls: list[tuple[str, str]] = []
        seen_names: set[str] = set()
        for asset_key, asset_obj in assets.items():
            if not isinstance(asset_obj, dict):
                continue
            href = str(asset_obj.get("href") or "").strip()
            if not href.startswith("https://"):
                continue
            fname = Path(urllib.parse.urlparse(href).path).name
            if not fname or fname in seen_names:
                continue
            upper_name = fname.upper()
            # Keep science GeoTIFF bands + QA masks + MTL/ANG metadata (skip small thumbnail JPEGs)
            if upper_name.endswith((".TIF", ".TIFF", "_MTL.TXT", "_MTL.XML", "_ANG.TXT", "_MTL.JSON")):
                seen_names.add(fname)
                download_urls.append((fname, href))

        if not download_urls:
            raise RuntimeError(
                f"STAC metadata for '{item.title}' did not expose any HTTPS GeoTIFF or MTL asset URLs."
            )

        scene_dir = Path(output_dir) / item.title
        scene_dir.mkdir(parents=True, exist_ok=True)

        total_files = len(download_urls)
        for idx, (fname, href) in enumerate(download_urls):
            if cancel_check and cancel_check():
                raise InterruptedError("Download canceled by user.")

            req = urllib.request.Request(
                href,
                headers={
                    "User-Agent": self._USER_AGENT,
                    "Referer": "https://landsatlook.usgs.gov/",
                },
            )
            try:
                with self.web_opener.open(req, timeout=300.0) as resp:
                    ctype = resp.headers.get("Content-Type", "").lower()
                    if "text/html" in ctype:
                        raise PermissionError(
                            f"USGS LandsatLook redirected '{fname}' to an HTML login page. "
                            "Verify your EarthExplorer username & password."
                        )

                    def _band_cb(pct: float, msg: str, b_idx: int = idx, fname: str = fname) -> None:
                        if progress_cb:
                            overall = ((b_idx + pct / 100.0) / total_files) * 100.0
                            progress_cb(overall, f"[{b_idx + 1}/{total_files}] {fname}")

                    _stream_response_to_file(
                        resp,
                        scene_dir / fname,
                        progress_cb=_band_cb,
                        cancel_check=cancel_check,
                        label=fname,
                    )
            except urllib.error.HTTPError as exc:
                raise RuntimeError(
                    f"USGS LandsatLook HTTP {exc.code} downloading '{fname}': {exc.reason}"
                ) from exc

        return scene_dir

    def _download_via_web_session(
        self,
        item: SatelliteSceneItem,
        output_dir: str | Path,
        progress_cb: ProgressCallback | None = None,
        cancel_check: CancelCheck | None = None,
        download_mode: str = "bundle_with_fallback",
    ) -> Path:
        if not self.web_logged_in:
            self.login()

        if download_mode == "stac_bands":
            return self._download_stac_assets_via_web(
                item,
                output_dir,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
            )

        meta = self.DATASET_META.get(item.dataset_name, self.DATASET_META["landsat_ot_c2_l2"])
        ee_dataset_id = str(item.extra.get("ee_dataset_id") or meta["ee_dataset_id"])
        entity_id = item.scene_id

        # Build ordered candidate EarthExplorer product IDs (discovered from options HTML + C2 defaults)
        candidate_pids = self._discover_ee_product_ids(ee_dataset_id, entity_id)
        for default_pid in meta.get("ee_product_ids", []):  # type: ignore[attr-defined]
            pid_str = str(default_pid)
            if pid_str not in candidate_pids:
                candidate_pids.append(pid_str)

        last_ee_error = "Unable to find product configuration"
        for pid in candidate_pids:
            for candidate_url in (
                f"https://earthexplorer.usgs.gov/download/{pid}/{entity_id}/EE/",
                f"https://earthexplorer.usgs.gov/download/{pid}/{ee_dataset_id}/{entity_id}/",
            ):
                if cancel_check and cancel_check():
                    raise InterruptedError("Download canceled by user.")
                saved, err_detail = self._try_download_ee_bundle_url(
                    candidate_url,
                    item,
                    output_dir,
                    progress_cb=progress_cb,
                    cancel_check=cancel_check,
                )
                if saved is not None:
                    return saved
                if err_detail:
                    last_ee_error = err_detail

        # Fallback: download authenticated individual GeoTIFF bands + MTL metadata from USGS LandsatLook STAC
        try:
            return self._download_stac_assets_via_web(
                item,
                output_dir,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
            )
        except Exception as stac_exc:
            raise RuntimeError(
                f"EarthExplorer .tar bundle download failed for '{item.title}' ({last_ee_error}), "
                f"and direct LandsatLook GeoTIFF fallback also failed ({stac_exc})."
            ) from stac_exc

    def download_scene(
        self,
        item: SatelliteSceneItem,
        output_dir: str | Path,
        progress_cb: ProgressCallback | None = None,
        cancel_check: CancelCheck | None = None,
        download_mode: str = "bundle_with_fallback",
    ) -> Path:
        if self.auth_mode != "m2m_token":
            return self._download_via_web_session(
                item,
                output_dir,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
                download_mode=download_mode,
            )

        if not self.api_key:
            self.login()

        dataset_name = item.dataset_name or "landsat_ot_c2_l2"
        opts_resp = self._post_m2m_json(
            "download-options",
            {"datasetName": dataset_name, "entityIds": [item.scene_id]},
        )
        options = opts_resp.get("data") or []
        chosen_product_id = ""
        for opt in options:
            if opt.get("available"):
                sys_id = str(opt.get("systemId", ""))
                prod_id = str(opt.get("id", ""))
                if "bundle" in sys_id.lower() or not chosen_product_id:
                    chosen_product_id = prod_id
                    if "bundle" in sys_id.lower():
                        break

        if not chosen_product_id:
            raise RuntimeError(
                f"No downloadable product bundle is currently available via M2M for Landsat scene '{item.title}'."
            )

        req_resp = self._post_m2m_json(
            "download-request",
            {"downloads": [{"entityId": item.scene_id, "productId": chosen_product_id}]},
        )
        req_data = req_resp.get("data") or {}
        avail = req_data.get("availableDownloads") or req_data.get("preparingDownloads") or []
        if not avail:
            raise RuntimeError(f"USGS M2M did not return a download URL for scene '{item.title}'.")

        dl_url = str(avail[0].get("url", ""))
        if not dl_url:
            raise RuntimeError(f"Empty download URL returned by USGS M2M for '{item.title}'.")

        req = urllib.request.Request(dl_url, headers={"User-Agent": "QGIS-EO-Downloader/1.1"})
        with urllib.request.urlopen(req, timeout=300.0) as resp:
            disp = resp.headers.get("Content-Disposition", "")
            filename = f"{item.title}.tar"
            if "filename=" in disp:
                filename = disp.split("filename=", 1)[1].strip().strip('"')
            else:
                url_name = Path(urllib.parse.urlparse(dl_url).path).name
                if url_name and "." in url_name:
                    filename = url_name

            dest_path = Path(output_dir) / filename
            return _stream_response_to_file(
                resp,
                dest_path,
                progress_cb=progress_cb,
                cancel_check=cancel_check,
                label=filename,
            )


# ==============================================================================
# 3. Copernicus Data Space Ecosystem (CDSE) -> Sentinel-1 & Sentinel-2 Client
# ==============================================================================
class CopernicusDataspaceClient:
    """Queries CDSE OData v1 Catalogue and downloads Sentinel-1 / Sentinel-2 ZIPs via Keycloak token."""

    TOKEN_URL = "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token"
    ODATA_PRODUCTS_URL = "https://catalogue.dataspace.copernicus.eu/odata/v1/Products"
    ZIPPER_URL_TMPL = "https://zipper.dataspace.copernicus.eu/odata/v1/Products({product_id})/$value"

    def __init__(self, username: str, password: str) -> None:
        self.username = username.strip()
        self.password = password
        self.access_token: str = ""

    def authenticate(self) -> str:
        if not self.username or not self.password:
            raise ValueError("Copernicus Data Space Ecosystem email/username and password are required.")

        form_data = urllib.parse.urlencode({
            "client_id": "cdse-public",
            "grant_type": "password",
            "username": self.username,
            "password": self.password,
        }).encode("utf-8")

        req = urllib.request.Request(
            self.TOKEN_URL,
            data=form_data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=45.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err = exc.read().decode("utf-8", errors="replace")
            raise PermissionError(f"Copernicus CDSE login HTTP {exc.code}: {err}") from exc
        except urllib.error.URLError as exc:
            raise ConnectionError(f"Cannot connect to Copernicus Identity server: {exc}") from exc

        token = str(data.get("access_token") or "")
        if not token:
            raise PermissionError("Copernicus CDSE authentication did not return an access_token.")
        self.access_token = token
        return token

    def test_connection(self) -> str:
        self.authenticate()
        return f"Authenticated on Copernicus Data Space Ecosystem as [{self.username}]."

    def search_products(
        self,
        aoi: AoiExtent,
        start_date: str,
        end_date: str,
        mission: str = "SENTINEL-2",
        product_type: str = "",
        max_cloud_cover: int = 20,
        top: int = 100,
    ) -> list[SatelliteSceneItem]:
        mission_upper = mission.strip().upper()
        clauses = [
            f"Collection/Name eq '{mission_upper}'",
            f"OData.CSC.Intersects(area=geography'SRID=4326;{aoi.wkt_polygon}')",
            f"ContentDate/Start ge {start_date}T00:00:00.000Z",
            f"ContentDate/Start le {end_date}T23:59:59.999Z",
        ]

        if product_type.strip():
            clauses.append(
                f"Attributes/OData.CSC.StringAttribute/any(att:att/Name eq 'productType' "
                f"and att/OData.CSC.StringAttribute/Value eq '{product_type.strip()}')"
            )

        if mission_upper == "SENTINEL-2":
            clauses.append(
                f"Attributes/OData.CSC.DoubleAttribute/any(att:att/Name eq 'cloudCover' "
                f"and att/OData.CSC.DoubleAttribute/Value le {float(max_cloud_cover):.2f})"
            )

        filter_expr = " and ".join(clauses)
        query_params = urllib.parse.urlencode({
            "$filter": filter_expr,
            "$orderby": "ContentDate/Start desc",
            "$top": str(int(top)),
            "$expand": "Attributes",
        })
        url = f"{self.ODATA_PRODUCTS_URL}?{query_params}"
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": "QGIS-EO-Downloader/1.1"},
        )
        try:
            with urllib.request.urlopen(req, timeout=60.0) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Copernicus OData search HTTP {exc.code}: {err}") from exc
        except urllib.error.URLError as exc:
            raise ConnectionError(f"Cannot reach Copernicus OData Catalogue: {exc}") from exc

        results: list[SatelliteSceneItem] = []
        for entry in data.get("value") or []:
            prod_id = str(entry.get("Id", ""))
            name = str(entry.get("Name", prod_id))
            content_date = entry.get("ContentDate") or {}
            acq_date = str(content_date.get("Start", ""))[:10]

            content_len = entry.get("ContentLength")
            size_mb = (float(content_len) / (1024.0 * 1024.0)) if content_len else None

            cloud_val: float | None = None
            detected_ptype = product_type
            for attr in entry.get("Attributes") or []:
                aname = attr.get("Name")
                if aname == "cloudCover" and attr.get("Value") is not None:
                    cloud_val = float(attr["Value"])
                elif aname == "productType" and attr.get("Value"):
                    detected_ptype = str(attr["Value"])

            platform_label = "Sentinel-2" if mission_upper == "SENTINEL-2" else "Sentinel-1"
            results.append(
                SatelliteSceneItem(
                    platform=platform_label,
                    scene_id=prod_id,
                    title=name,
                    acquisition_date=acq_date,
                    cloud_cover=cloud_val,
                    size_mb=size_mb,
                    download_url=self.ZIPPER_URL_TMPL.format(product_id=prod_id),
                    dataset_name=detected_ptype or mission_upper,
                    extra={"Id": prod_id, "ProductType": detected_ptype},
                )
            )
        return results

    def download_product(
        self,
        item: SatelliteSceneItem,
        output_dir: str | Path,
        progress_cb: ProgressCallback | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> Path:
        if not self.access_token:
            self.authenticate()

        dl_url = item.download_url or self.ZIPPER_URL_TMPL.format(product_id=item.scene_id)
        safe_base = item.title if item.title.endswith(".zip") else f"{item.title}.zip"
        dest_path = Path(output_dir) / safe_base

        opener = urllib.request.build_opener(_RedirectPreservingAuthHandler())
        req = urllib.request.Request(
            dl_url,
            headers={
                "Authorization": f"Bearer {self.access_token}",
                "User-Agent": "QGIS-EO-Downloader/1.1",
            },
        )
        try:
            with opener.open(req, timeout=300.0) as resp:
                return _stream_response_to_file(
                    resp,
                    dest_path,
                    progress_cb=progress_cb,
                    cancel_check=cancel_check,
                    label=safe_base,
                )
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                self.authenticate()
                req.remove_header("Authorization")
                req.add_header("Authorization", f"Bearer {self.access_token}")
                with opener.open(req, timeout=300.0) as resp:
                    return _stream_response_to_file(
                        resp,
                        dest_path,
                        progress_cb=progress_cb,
                        cancel_check=cancel_check,
                        label=safe_base,
                    )
            err = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"Copernicus download HTTP {exc.code}: {err}") from exc


# ==============================================================================
# 4. IMD Pune Gridded Daily Rainfall Client -> Individual AOI GeoTIFFs
# ==============================================================================
class ImdRainfallClient:
    """
    Downloads daily gridded rainfall timeseries from India Meteorological Department (IMD) Pune
    (https://www.imdpune.gov.in/cmpg/Griddata/) for 0.25 deg x 0.25 deg (1901-present) or
    1.0 deg x 1.0 deg (1901-present), subsets to the requested AOI extent/polygon, and exports
    each requested day as an individual EPSG:4326 GeoTIFF (.tif) + summary CSV.
    """

    GRID_SPECS: dict[str, dict[str, object]] = {
        "rain_0p25": {
            "label": "IMD 0.25° × 0.25° Daily Rainfall",
            "res_tag": "0p25deg",
            "n_lon": 135,
            "n_lat": 129,
            "lon_0": 66.5,
            "lat_0": 6.5,
            "res": 0.25,
            "nodata": -999.0,
            "page_url": "https://www.imdpune.gov.in/cmpg/Griddata/Rainfall_25_Bin.html",
            "post_url": "https://www.imdpune.gov.in/cmpg/Griddata/rf25.php",
            "grd_pattern": "ind{year}_rfp25.grd",
        },
        "rain_1p0": {
            "label": "IMD 1.0° × 1.0° Daily Rainfall",
            "res_tag": "1p0deg",
            "n_lon": 35,
            "n_lat": 33,
            "lon_0": 66.5,
            "lat_0": 6.5,
            "res": 1.0,
            "nodata": -999.0,
            "page_url": "https://www.imdpune.gov.in/cmpg/Griddata/Rainfall_1_Bin.html",
            "post_url": "https://www.imdpune.gov.in/cmpg/Griddata/rf1.php",
            "grd_pattern": "ind{year}_rfp1.grd",
        },
    }

    _USER_AGENT = (
        "Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0"
    )

    def __init__(
        self,
        dataset_key: str = "rain_0p25",
        buffer_cells: int = 1,
        mask_to_polygon: bool = False,
        local_cache_dir: str = "",
    ) -> None:
        if dataset_key not in self.GRID_SPECS:
            raise ValueError(f"Unsupported IMD rainfall dataset: {dataset_key}")
        self.dataset_key = dataset_key
        self.spec = self.GRID_SPECS[dataset_key]
        self.buffer_cells = max(0, int(buffer_cells))
        self.mask_to_polygon = bool(mask_to_polygon)
        self.local_cache_dir = local_cache_dir.strip()

    @staticmethod
    def is_leap_year(year: int) -> bool:
        return (year % 4 == 0 and year % 100 != 0) or (year % 400 == 0)

    @classmethod
    def days_in_year(cls, year: int) -> int:
        return 366 if cls.is_leap_year(year) else 365

    def compute_aoi_grid_slice(
        self,
        aoi: AoiExtent,
    ) -> tuple[int, int, int, int, tuple[float, float, float, float, float, float], int, int]:
        """
        Computes (row_min, row_max, col_min, col_max, north_up_geotransform, n_rows, n_cols)
        in IMD South-to-North raw grid indices for the AOI + buffer_cells.
        """
        import math

        n_lon = int(self.spec["n_lon"])
        n_lat = int(self.spec["n_lat"])
        lon_0 = float(self.spec["lon_0"])
        lat_0 = float(self.spec["lat_0"])
        res = float(self.spec["res"])

        domain_min_lon = lon_0 - res / 2.0
        domain_max_lon = lon_0 + (n_lon - 1) * res + res / 2.0
        domain_min_lat = lat_0 - res / 2.0
        domain_max_lat = lat_0 + (n_lat - 1) * res + res / 2.0

        if (
            aoi.max_lon < domain_min_lon
            or aoi.min_lon > domain_max_lon
            or aoi.max_lat < domain_min_lat
            or aoi.min_lat > domain_max_lat
        ):
            raise ValueError(
                f"AOI ({aoi.bbox_csv}) lies outside the IMD India gridded rainfall domain "
                f"({domain_min_lon:.2f}°E–{domain_max_lon:.2f}°E, {domain_min_lat:.2f}°N–{domain_max_lat:.2f}°N)."
            )

        pad = self.buffer_cells * res
        col_min = max(0, int(math.floor((aoi.min_lon - pad - domain_min_lon) / res)))
        col_max = min(n_lon - 1, int(math.floor((aoi.max_lon + pad - domain_min_lon) / res)))
        row_min = max(0, int(math.floor((aoi.min_lat - pad - domain_min_lat) / res)))
        row_max = min(n_lat - 1, int(math.floor((aoi.max_lat + pad - domain_min_lat) / res)))

        n_rows = row_max - row_min + 1
        n_cols = col_max - col_min + 1

        # North-up GeoTIFF origin: west edge of col_min, north edge of row_max
        sub_origin_x = domain_min_lon + col_min * res
        sub_origin_y = (lat_0 + res / 2.0) + row_max * res
        geotransform = (sub_origin_x, res, 0.0, sub_origin_y, 0.0, -res)
        return row_min, row_max, col_min, col_max, geotransform, n_rows, n_cols

    def build_daily_items(
        self,
        aoi: AoiExtent,
        start_date: str,
        end_date: str,
    ) -> list[SatelliteSceneItem]:
        """Builds one SatelliteSceneItem per day in [start_date, end_date] clipped to the AOI."""
        from datetime import date, timedelta

        y1, m1, d1 = (int(p) for p in start_date.split("-"))
        y2, m2, d2 = (int(p) for p in end_date.split("-"))
        dt_start = date(y1, m1, d1)
        dt_end = date(y2, m2, d2)

        if dt_start.year < 1901:
            raise ValueError("IMD Pune gridded daily rainfall records begin in 1901.")
        if dt_start > dt_end:
            raise ValueError("'From' date must be earlier than or equal to 'To' date.")

        _, _, _, _, _, n_rows, n_cols = self.compute_aoi_grid_slice(aoi)
        res_tag = str(self.spec["res_tag"])
        label = str(self.spec["label"])
        approx_mb = round((n_rows * n_cols * 4) / (1024.0 * 1024.0), 4)

        items: list[SatelliteSceneItem] = []
        cur = dt_start
        while cur <= dt_end:
            doy_zero = (cur - date(cur.year, 1, 1)).days
            iso_str = cur.isoformat()
            ymd = cur.strftime("%Y%m%d")
            tif_name = f"IMD_Rain_{res_tag}_{ymd}.tif"
            items.append(
                SatelliteSceneItem(
                    platform="IMD-Rain",
                    scene_id=iso_str,
                    title=tif_name,
                    acquisition_date=iso_str,
                    cloud_cover=None,
                    size_mb=approx_mb,
                    dataset_name=label,
                    extra={
                        "date": iso_str,
                        "year": cur.year,
                        "doy_index": doy_zero,
                        "dataset_key": self.dataset_key,
                        "n_rows": n_rows,
                        "n_cols": n_cols,
                    },
                )
            )
            cur += timedelta(days=1)
        return items

    def _find_cached_grd(self, year: int, cache_dir: Path) -> Path | None:
        n_lon = int(self.spec["n_lon"])
        n_lat = int(self.spec["n_lat"])
        expected_bytes = self.days_in_year(year) * n_lat * n_lon * 4

        search_dirs = [cache_dir]
        if self.local_cache_dir:
            search_dirs.insert(0, Path(self.local_cache_dir))

        res_num = "25" if self.dataset_key == "rain_0p25" else "1"
        candidates = [
            f"ind{year}_rfp{res_num}.grd",
            f"ind{year}_rfp{res_num}.GRD",
            f"Rainfall_ind{year}_rfp{res_num}.grd",
            f"{year}.grd",
        ]
        for sdir in search_dirs:
            if not sdir.is_dir():
                continue
            for cname in candidates:
                cand = sdir / cname
                if cand.is_file() and cand.stat().st_size == expected_bytes:
                    return cand
        return None

    def ensure_year_grd(
        self,
        year: int,
        output_dir: Path,
        cancel_check: CancelCheck | None = None,
    ) -> Path:
        """
        Ensures the yearly IMD binary .grd file is available locally, downloading it from
        IMD Pune (imdpune.gov.in) if not already cached.
        """
        cache_dir = output_dir / "raw_imd_grd"
        cache_dir.mkdir(parents=True, exist_ok=True)

        cached = self._find_cached_grd(year, cache_dir)
        if cached is not None:
            return cached

        n_lon = int(self.spec["n_lon"])
        n_lat = int(self.spec["n_lat"])
        expected_bytes = self.days_in_year(year) * n_lat * n_lon * 4
        grd_filename = str(self.spec["grd_pattern"]).format(year=year)
        dest_grd = cache_dir / grd_filename

        page_url = str(self.spec["page_url"])
        post_url = str(self.spec["post_url"])

        cookie_jar = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(cookie_jar),
            urllib.request.HTTPRedirectHandler(),
        )

        # Inspect IMD page to discover active form action (falls back to rf25.php / rf1.php)
        form_fields: dict[str, str] = {"rain": str(year)}
        try:
            get_req = urllib.request.Request(
                page_url,
                headers={"User-Agent": self._USER_AGENT},
            )
            with opener.open(get_req, timeout=45.0) as page_resp:
                page_html = page_resp.read().decode("utf-8", errors="replace")
            act_m = re.search(r'<form[^>]+action=["\']([^"\']+)["\']', page_html, flags=re.IGNORECASE)
            if act_m:
                resolved_action = urllib.parse.urljoin(page_url, act_m.group(1).strip())
                if resolved_action.startswith(("https://", "http://")):
                    post_url = resolved_action
        except Exception:
            pass

        encoded = urllib.parse.urlencode(form_fields).encode("utf-8")
        post_req = urllib.request.Request(
            post_url,
            data=encoded,
            headers={
                "User-Agent": self._USER_AGENT,
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": "https://www.imdpune.gov.in",
                "Referer": page_url,
            },
            method="POST",
        )

        try:
            with opener.open(post_req, timeout=180.0) as resp:
                ctype = resp.headers.get("Content-Type", "").lower()
                if "text/html" in ctype:
                    html_msg = resp.read(4096).decode("utf-8", errors="replace")
                    if "not available" in html_msg.lower() or "no data" in html_msg.lower():
                        raise RuntimeError(
                            f"IMD Pune reported that gridded rainfall data for year {year} is not yet published."
                        )
                    raise RuntimeError(
                        f"IMD Pune returned an HTML page instead of binary .grd data for year {year}. "
                        f"You can also download '{grd_filename}' manually from {page_url} into '{cache_dir}'."
                    )

                _stream_response_to_file(
                    resp,
                    dest_grd,
                    progress_cb=None,
                    cancel_check=cancel_check,
                    label=grd_filename,
                )
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"IMD Pune HTTP {exc.code} downloading year {year}: {exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise ConnectionError(
                f"Cannot reach IMD Pune server (imdpune.gov.in) for year {year}: {exc}. "
                f"If offline, place pre-downloaded '{grd_filename}' in '{cache_dir}'."
            ) from exc

        actual_size = dest_grd.stat().st_size if dest_grd.exists() else 0
        if actual_size != expected_bytes:
            dest_grd.unlink(missing_ok=True)
            raise RuntimeError(
                f"Downloaded IMD file for {year} has unexpected size ({actual_size} bytes vs expected {expected_bytes} bytes). "
                f"Year {year} may not be available yet on IMD Pune."
            )

        return dest_grd

    @staticmethod
    def _build_polygon_mask(
        aoi: AoiExtent,
        n_rows: int,
        n_cols: int,
        geotransform: tuple[float, float, float, float, float, float],
    ):
        from osgeo import gdal, ogr, osr

        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)

        mem_drv = gdal.GetDriverByName("MEM")
        mask_ds = mem_drv.Create("", n_cols, n_rows, 1, gdal.GDT_Byte)
        mask_ds.SetGeoTransform(geotransform)
        mask_ds.SetProjection(srs.ExportToWkt())
        mask_band = mask_ds.GetRasterBand(1)
        mask_band.Fill(0)

        from .gdal_utils import ogr_memory_driver

        vec_drv = ogr_memory_driver()
        vec_ds = vec_drv.CreateDataSource("aoi_mem")
        lyr = vec_ds.CreateLayer("aoi", srs, ogr.wkbPolygon)
        feat = ogr.Feature(lyr.GetLayerDefn())
        geom = ogr.CreateGeometryFromWkt(aoi.wkt_polygon)
        feat.SetGeometry(geom)
        lyr.CreateFeature(feat)

        gdal.RasterizeLayer(mask_ds, [1], lyr, burn_values=[1], options=["ALL_TOUCHED=TRUE"])
        mask_arr = mask_band.ReadAsArray().astype(bool)
        mask_ds = None
        vec_ds = None
        return mask_arr

    @staticmethod
    def _write_single_geotiff(
        out_path: Path,
        grid_2d,
        geotransform: tuple[float, float, float, float, float, float],
        nodata: float,
        iso_date: str,
        dataset_label: str,
        aoi_label: str,
    ) -> None:
        import struct
        import numpy as np

        out_path.parent.mkdir(parents=True, exist_ok=True)
        arr = np.ascontiguousarray(grid_2d, dtype="<f4")
        n_rows, n_cols = arr.shape

        try:
            from osgeo import gdal, osr

            srs = osr.SpatialReference()
            srs.ImportFromEPSG(4326)

            driver = gdal.GetDriverByName("GTiff")
            ds = driver.Create(
                str(out_path),
                int(n_cols),
                int(n_rows),
                1,
                gdal.GDT_Float32,
                options=["COMPRESS=DEFLATE"],
            )
            if ds is None:
                raise RuntimeError(f"GDAL failed to create GeoTIFF: {out_path}")

            ds.SetGeoTransform(geotransform)
            ds.SetProjection(srs.ExportToWkt())
            ds.SetMetadata({
                "DATE": iso_date,
                "UNITS": "mm/day",
                "SOURCE": "India Meteorological Department (IMD) Pune",
                "DATASET": dataset_label,
                "AOI": aoi_label,
            })

            band = ds.GetRasterBand(1)
            band.SetNoDataValue(float(nodata))
            band.SetDescription(f"Daily Rainfall (mm) - {iso_date}")
            band.WriteArray(arr)
            band.FlushCache()
            ds.FlushCache()
            ds = None
            return
        except ImportError:
            pass

        # Pure-Python Little-Endian IEEE-754 Float32 EPSG:4326 GeoTIFF writer fallback
        raw_bytes = arr.tobytes()
        byte_count = len(raw_bytes)
        origin_x, px_w, _, origin_y, _, px_h = geotransform
        pixel_scale = struct.pack("<3d", float(px_w), abs(float(px_h)), 0.0)
        tiepoint = struct.pack("<6d", 0.0, 0.0, 0.0, float(origin_x), float(origin_y), 0.0)
        geo_keys = struct.pack(
            "<16H",
            1, 1, 0, 3,
            1024, 0, 1, 2,      # GTModelTypeGeoKey = ModelTypeGeographic (2)
            1025, 0, 1, 1,      # GTRasterTypeGeoKey = RasterPixelIsArea (1)
            2048, 0, 1, 4326,   # GeographicTypeGeoKey = WGS 84 (4326)
        )
        nodata_bytes = f"{float(nodata)}\x00".encode("ascii")

        num_tags = 13
        ifd_offset = 8
        ifd_size = 2 + num_tags * 12 + 4
        extra_offset = ifd_offset + ifd_size
        scale_off = extra_offset
        tie_off = scale_off + len(pixel_scale)
        gkey_off = tie_off + len(tiepoint)
        nd_off = gkey_off + len(geo_keys)
        data_off = nd_off + len(nodata_bytes)

        def _ifd_entry(tag: int, dtype: int, count: int, val_or_off: int) -> bytes:
            return struct.pack("<HHII", tag, dtype, count, val_or_off)

        entries = [
            _ifd_entry(256, 4, 1, int(n_cols)),          # ImageWidth
            _ifd_entry(257, 4, 1, int(n_rows)),          # ImageLength
            _ifd_entry(258, 3, 1, 32),                   # BitsPerSample = 32
            _ifd_entry(259, 3, 1, 1),                    # Compression = None
            _ifd_entry(262, 3, 1, 1),                    # PhotometricInterpretation = BlackIsZero
            _ifd_entry(273, 4, 1, data_off),             # StripOffsets
            _ifd_entry(277, 3, 1, 1),                    # SamplesPerPixel = 1
            _ifd_entry(278, 4, 1, int(n_rows)),          # RowsPerStrip
            _ifd_entry(279, 4, 1, byte_count),           # StripByteCounts
            _ifd_entry(339, 3, 1, 3),                    # SampleFormat = IEEE floating point (3)
            _ifd_entry(33550, 12, 3, scale_off),         # ModelPixelScaleTag
            _ifd_entry(33922, 12, 6, tie_off),           # ModelTiepointTag
            _ifd_entry(34735, 3, 16, gkey_off),          # GeoKeyDirectoryTag
        ]
        # Append GDAL_NODATA tag (42113)
        num_tags = 14
        ifd_size = 2 + num_tags * 12 + 4
        extra_offset = ifd_offset + ifd_size
        scale_off = extra_offset
        tie_off = scale_off + len(pixel_scale)
        gkey_off = tie_off + len(tiepoint)
        nd_off = gkey_off + len(geo_keys)
        data_off = nd_off + len(nodata_bytes)

        entries = [
            _ifd_entry(256, 4, 1, int(n_cols)),
            _ifd_entry(257, 4, 1, int(n_rows)),
            _ifd_entry(258, 3, 1, 32),
            _ifd_entry(259, 3, 1, 1),
            _ifd_entry(262, 3, 1, 1),
            _ifd_entry(273, 4, 1, data_off),
            _ifd_entry(277, 3, 1, 1),
            _ifd_entry(278, 4, 1, int(n_rows)),
            _ifd_entry(279, 4, 1, byte_count),
            _ifd_entry(339, 3, 1, 3),
            _ifd_entry(33550, 12, 3, scale_off),
            _ifd_entry(33922, 12, 6, tie_off),
            _ifd_entry(34735, 3, 16, gkey_off),
            _ifd_entry(42113, 2, len(nodata_bytes), nd_off),
        ]

        header = struct.pack("<2sHI", b"II", 42, ifd_offset)
        ifd = struct.pack("<H", num_tags) + b"".join(entries) + struct.pack("<I", 0)
        with open(out_path, "wb") as fh:
            fh.write(header)
            fh.write(ifd)
            fh.write(pixel_scale)
            fh.write(tiepoint)
            fh.write(geo_keys)
            fh.write(nodata_bytes)
            fh.write(raw_bytes)

    def export_selected_to_geotiffs(
        self,
        aoi: AoiExtent,
        items: list[SatelliteSceneItem],
        output_dir: str | Path,
        progress_cb: ProgressCallback | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> list[Path]:
        """
        Downloads required yearly IMD binary files, clips each selected day to the AOI,
        writes individual GeoTIFF (.tif) files, and exports an AOI daily summary CSV.
        """
        import csv
        import numpy as np

        if not items:
            raise ValueError("No daily IMD rainfall records selected.")

        out_root = Path(output_dir)
        out_root.mkdir(parents=True, exist_ok=True)

        row_min, row_max, col_min, col_max, geotransform, n_rows, n_cols = self.compute_aoi_grid_slice(aoi)
        n_lon_full = int(self.spec["n_lon"])
        n_lat_full = int(self.spec["n_lat"])
        nodata = float(self.spec["nodata"])
        res_tag = str(self.spec["res_tag"])
        dataset_label = str(self.spec["label"])

        poly_mask = (
            self._build_polygon_mask(aoi, n_rows, n_cols, geotransform)
            if self.mask_to_polygon
            else None
        )

        # Group selected items by year so each yearly .grd is downloaded/loaded only once
        by_year: dict[int, list[SatelliteSceneItem]] = {}
        for it in items:
            yr = int(it.extra.get("year") or int(it.acquisition_date[:4]))
            by_year.setdefault(yr, []).append(it)

        sorted_years = sorted(by_year.keys())
        total_items = len(items)
        processed = 0
        saved_tifs: list[Path] = []
        csv_rows: list[dict[str, object]] = []

        for yr in sorted_years:
            if cancel_check and cancel_check():
                raise InterruptedError("IMD rainfall export canceled by user.")

            grd_path = self.ensure_year_grd(yr, out_root, cancel_check=cancel_check)
            n_days = self.days_in_year(yr)
            raw_arr = np.fromfile(grd_path, dtype="<f4")
            expected_elems = n_days * n_lat_full * n_lon_full
            if raw_arr.size != expected_elems:
                raise RuntimeError(
                    f"Corrupt IMD binary file '{grd_path.name}': got {raw_arr.size} floats, expected {expected_elems}."
                )
            cube = raw_arr.reshape((n_days, n_lat_full, n_lon_full))

            year_items = sorted(by_year[yr], key=lambda x: x.acquisition_date)
            for it in year_items:
                if cancel_check and cancel_check():
                    raise InterruptedError("IMD rainfall export canceled by user.")

                doy_idx = int(it.extra.get("doy_index", 0))
                if doy_idx < 0 or doy_idx >= n_days:
                    raise IndexError(f"Day-of-year index {doy_idx} out of range for year {yr}.")

                # Slice AOI (South->North) and flip vertically to North-up GeoTIFF orientation
                sub_sn = cube[doy_idx, row_min : row_max + 1, col_min : col_max + 1].copy()
                sub_nu = sub_sn[::-1, :]

                if poly_mask is not None:
                    sub_nu = np.where(poly_mask, sub_nu, np.float32(nodata))

                ymd = it.acquisition_date.replace("-", "")
                tif_path = out_root / f"IMD_Rain_{res_tag}_{ymd}.tif"
                self._write_single_geotiff(
                    out_path=tif_path,
                    grid_2d=sub_nu,
                    geotransform=geotransform,
                    nodata=nodata,
                    iso_date=it.acquisition_date,
                    dataset_label=dataset_label,
                    aoi_label=aoi.source_label,
                )
                saved_tifs.append(tif_path)

                valid_vals = sub_nu[sub_nu > (nodata + 1.0)]
                if valid_vals.size > 0:
                    mean_mm = round(float(np.mean(valid_vals)), 3)
                    max_mm = round(float(np.max(valid_vals)), 3)
                    min_mm = round(float(np.min(valid_vals)), 3)
                else:
                    mean_mm = ""
                    max_mm = ""
                    min_mm = ""

                y_str, m_str, d_str = it.acquisition_date.split("-")
                csv_rows.append({
                    "date": it.acquisition_date,
                    "year": int(y_str),
                    "month": int(m_str),
                    "day": int(d_str),
                    "mean_rain_mm": mean_mm,
                    "max_rain_mm": max_mm,
                    "min_rain_mm": min_mm,
                    "valid_grid_cells": int(valid_vals.size),
                    "geotiff_file": tif_path.name,
                })

                processed += 1
                if progress_cb:
                    pct = (processed / total_items) * 100.0
                    progress_cb(pct, f"Converted {processed}/{total_items}: {tif_path.name}")

        saved_tifs.sort(key=lambda p: p.name)
        csv_rows.sort(key=lambda r: str(r["date"]))

        if csv_rows:
            first_d = str(csv_rows[0]["date"]).replace("-", "")
            last_d = str(csv_rows[-1]["date"]).replace("-", "")
            csv_path = out_root / f"IMD_Rainfall_Timeseries_{res_tag}_{first_d}_to_{last_d}.csv"
            with open(csv_path, "w", newline="", encoding="utf-8") as fh:
                writer = csv.DictWriter(
                    fh,
                    fieldnames=[
                        "date",
                        "year",
                        "month",
                        "day",
                        "mean_rain_mm",
                        "max_rain_mm",
                        "min_rain_mm",
                        "valid_grid_cells",
                        "geotiff_file",
                    ],
                )
                writer.writeheader()
                writer.writerows(csv_rows)

        return saved_tifs


# ==============================================================================
# 5. TNWRIMS / GeoServer WFS Vector Layer Client (AOI-Filtered GetFeature)
# ==============================================================================
# ==============================================================================
# 5. Tamil Nadu WRIMS GeoServer WFS Client (Open Access, AOI-Filtered)
# ==============================================================================
class TnwrimsWfsClient:
    """
    Open-access OGC WFS client for Tamil Nadu Water Resources Information & Management System
    (https://tnwrims.tn.gov.in/geoserver/tamilnadu/wfs) or compatible GeoServer WFS endpoints.
    Discovers published vector layers via GetCapabilities and pulls only features intersecting
    the user's AOI bounding box/polygon with automatic TopologyException recovery (loose-BBOX
    fallback, recursive quadtree sub-tiling, and client-side OGR/GEOS geometry repair).
    """

    DEFAULT_WFS_URL = "https://tnwrims.tn.gov.in/geoserver/tamilnadu/wfs"
    _USER_AGENT = "QGIS-EO-Downloader/1.4 (OGC-WFS-Client)"
    _TOPOLOGY_ERROR_TOKENS = (
        "topologyexception",
        "side location conflict",
        "input geometry is invalid",
        "non-noded intersection",
        "self-intersection",
        "invalid geometry",
        "illegalargumentexception",
    )

    def __init__(
        self,
        wfs_url: str = DEFAULT_WFS_URL,
        verify_ssl: bool = True,
        timeout_sec: float = 90.0,
        allow_insecure_fallback: bool = True,
    ) -> None:
        clean_url = (wfs_url or self.DEFAULT_WFS_URL).strip()
        if not clean_url:
            clean_url = self.DEFAULT_WFS_URL
        self.wfs_url = clean_url.split("?", 1)[0]
        self.verify_ssl = bool(verify_ssl)
        self.allow_insecure_fallback = bool(allow_insecure_fallback)
        self.timeout_sec = float(timeout_sec)
        self.last_download_warnings: list[str] = []

    def _open_url(self, full_url: str):
        import ssl

        req = urllib.request.Request(
            full_url,
            headers={
                "User-Agent": self._USER_AGENT,
                "Accept": "application/json, application/xml, text/xml, */*",
            },
        )
        if not self.verify_ssl:
            ctx = ssl._create_unverified_context()
            return urllib.request.urlopen(req, timeout=self.timeout_sec, context=ctx)

        try:
            return urllib.request.urlopen(req, timeout=self.timeout_sec)
        except urllib.error.URLError as exc:
            # Automatic fallback for .gov.in servers with incomplete intermediate CA chains
            reason_str = str(getattr(exc, "reason", exc))
            if "CERTIFICATE_VERIFY_FAILED" in reason_str or isinstance(
                getattr(exc, "reason", None), ssl.SSLCertVerificationError
            ):
                if not self.allow_insecure_fallback:
                    raise RuntimeError(
                        "TLS certificate verification failed for "
                        f"{urllib.parse.urlsplit(full_url).netloc}. Tick 'Allow unverified TLS fallback' "
                        "(public open data only) or fix the server's certificate chain."
                    ) from exc
                warning = (
                    f"TLS certificate for {urllib.parse.urlsplit(full_url).netloc} could not be verified; "
                    "continuing WITHOUT certificate verification (public open-access data only)."
                )
                if warning not in self.last_download_warnings:
                    self.last_download_warnings.append(warning)
                ctx = ssl._create_unverified_context()
                return urllib.request.urlopen(req, timeout=self.timeout_sec, context=ctx)
            raise

    @staticmethod
    def _build_query_url(base_url: str, params: dict[str, str]) -> str:
        sep = "&" if "?" in base_url else "?"
        return f"{base_url}{sep}{urllib.parse.urlencode(params)}"

    @classmethod
    def _build_getfeature_url(
        cls,
        base_url: str,
        layer_name: str,
        bbox: tuple[float, float, float, float],
        max_features: int,
        use_srs_param: bool = True,
    ) -> str:
        """
        Builds a WFS 1.0.0 GetFeature KVP URL.
        - `use_srs_param=True`: standard EPSG:4326 request with 5-token `bbox=...,EPSG:4326`.
        - `use_srs_param=False`: loose 4-token `bbox=minx,miny,maxx,maxy` without `srsName`,
          avoiding server-side JTS reprojection/exact-overlay evaluation on GeoServer.
        """
        min_lon, min_lat, max_lon, max_lat = bbox
        bbox_str = (
            f"{min_lon:.6f},{min_lat:.6f},{max_lon:.6f},{max_lat:.6f},EPSG:4326"
            if use_srs_param
            else f"{min_lon:.6f},{min_lat:.6f},{max_lon:.6f},{max_lat:.6f}"
        )
        params: dict[str, str] = {
            "service": "WFS",
            "version": "1.0.0",
            "request": "GetFeature",
            "typeName": layer_name,
            "outputFormat": "application/json",
            "bbox": bbox_str,
            "maxFeatures": str(max(1, int(max_features))),
        }
        if use_srs_param:
            params["srsName"] = "EPSG:4326"
        return cls._build_query_url(base_url, params)

    @staticmethod
    def _extract_ows_exception_detail(xml_or_text: str) -> str:
        msg_m = re.search(
            r"<(?:ows:)?ExceptionText[^>]*>(.*?)</(?:ows:)?ExceptionText>",
            xml_or_text,
            flags=re.DOTALL | re.IGNORECASE,
        )
        if msg_m:
            return re.sub(r"\s+", " ", msg_m.group(1)).strip()
        svc_m = re.search(
            r"<ServiceException[^>]*>(.*?)</ServiceException>",
            xml_or_text,
            flags=re.DOTALL | re.IGNORECASE,
        )
        if svc_m:
            return re.sub(r"\s+", " ", svc_m.group(1)).strip()
        return xml_or_text.strip()[:400]

    @classmethod
    def _is_topology_or_geometry_error(cls, detail: str) -> bool:
        lowered = detail.lower()
        return any(tok in lowered for tok in cls._TOPOLOGY_ERROR_TOKENS)

    @staticmethod
    def _local_tag(tag: str) -> str:
        return tag.split("}", 1)[-1] if "}" in tag else tag

    @classmethod
    def parse_capabilities_xml(
        cls,
        xml_bytes: bytes,
        aoi: AoiExtent | None = None,
    ) -> list[SatelliteSceneItem]:
        import xml.etree.ElementTree as ET

        root = ET.fromstring(xml_bytes)
        items: list[SatelliteSceneItem] = []

        for elem in root.iter():
            if cls._local_tag(elem.tag) != "FeatureType":
                continue

            layer_name = ""
            title = ""
            abstract = ""
            crs_str = "EPSG:4326"
            bbox_tuple: tuple[float, float, float, float] | None = None

            for child in elem:
                ctag = cls._local_tag(child.tag)
                txt = (child.text or "").strip()
                if ctag == "Name" and txt:
                    layer_name = txt
                elif ctag == "Title" and txt:
                    title = txt
                elif ctag == "Abstract" and txt:
                    abstract = txt
                elif ctag in {"DefaultSRS", "DefaultCRS", "SRS"} and txt:
                    # Normalize urn:ogc:def:crs:EPSG::4326 -> EPSG:4326
                    m_epsg = re.search(r"EPSG[:]+(\d+)", txt, flags=re.IGNORECASE)
                    crs_str = f"EPSG:{m_epsg.group(1)}" if m_epsg else txt
                elif ctag == "WGS84BoundingBox":
                    lc_txt = ""
                    uc_txt = ""
                    for sub in child:
                        stag = cls._local_tag(sub.tag)
                        if stag == "LowerCorner" and sub.text:
                            lc_txt = sub.text.strip()
                        elif stag == "UpperCorner" and sub.text:
                            uc_txt = sub.text.strip()
                    if lc_txt and uc_txt:
                        try:
                            lx, ly = (float(v) for v in lc_txt.split()[:2])
                            ux, uy = (float(v) for v in uc_txt.split()[:2])
                            bbox_tuple = (lx, ly, ux, uy)
                        except Exception:
                            bbox_tuple = None
                elif ctag == "LatLongBoundingBox" and bbox_tuple is None:
                    try:
                        lx = float(child.attrib["minx"])
                        ly = float(child.attrib["miny"])
                        ux = float(child.attrib["maxx"])
                        uy = float(child.attrib["maxy"])
                        bbox_tuple = (lx, ly, ux, uy)
                    except Exception:
                        bbox_tuple = None

            if not layer_name:
                continue

            display_title = title or layer_name.split(":", 1)[-1].replace("_", " ").title()
            if bbox_tuple is not None:
                bbox_disp = (
                    f"{bbox_tuple[0]:.2f},{bbox_tuple[1]:.2f} to "
                    f"{bbox_tuple[2]:.2f},{bbox_tuple[3]:.2f}"
                )
                if aoi is not None:
                    overlaps = not (
                        bbox_tuple[2] < aoi.min_lon
                        or bbox_tuple[0] > aoi.max_lon
                        or bbox_tuple[3] < aoi.min_lat
                        or bbox_tuple[1] > aoi.max_lat
                    )
                    overlap_note = "Overlaps AOI" if overlaps else "Outside Layer BBox"
                else:
                    overlap_note = "Ready"
            else:
                bbox_disp = "Tamil Nadu Statewide"
                overlap_note = "Ready"

            items.append(
                SatelliteSceneItem(
                    platform="WFS",
                    scene_id=layer_name,
                    title=display_title,
                    acquisition_date=crs_str,
                    cloud_cover=None,
                    size_mb=None,
                    dataset_name=layer_name,
                    extra={
                        "layer_name": layer_name,
                        "layer_title": display_title,
                        "abstract": abstract,
                        "native_crs": crs_str,
                        "bbox_display": bbox_disp,
                        "bbox_tuple": bbox_tuple,
                        "overlap_note": overlap_note,
                    },
                )
            )

        items.sort(key=lambda x: (x.title.lower(), x.scene_id.lower()))
        return items

    def fetch_available_layers(
        self,
        aoi: AoiExtent | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> list[SatelliteSceneItem]:
        """Queries GeoServer WFS GetCapabilities and returns all published vector FeatureTypes."""
        if cancel_check and cancel_check():
            raise InterruptedError("WFS layer discovery canceled by user.")

        last_err: Exception | None = None
        for ver in ("1.1.0", "2.0.0", "1.0.0"):
            if cancel_check and cancel_check():
                raise InterruptedError("WFS layer discovery canceled by user.")
            cap_url = self._build_query_url(
                self.wfs_url,
                {
                    "service": "WFS",
                    "version": ver,
                    "request": "GetCapabilities",
                },
            )
            try:
                with self._open_url(cap_url) as resp:
                    raw_xml = resp.read()
                layers = self.parse_capabilities_xml(raw_xml, aoi=aoi)
                if layers:
                    return layers
                if b"ExceptionReport" in raw_xml or b"ServiceException" in raw_xml:
                    snippet = raw_xml.decode("utf-8", errors="replace")[:500]
                    raise RuntimeError(f"WFS server returned exception: {snippet}")
            except Exception as exc:
                last_err = exc

        raise RuntimeError(
            f"Unable to retrieve WFS layer list from {self.wfs_url}: {last_err}"
        )

    @staticmethod
    def _sanitize_filename(layer_name: str) -> str:
        clean = layer_name.replace(":", "_")
        clean = re.sub(r"[^A-Za-z0-9_.-]+", "_", clean).strip("_")
        return clean or "wfs_layer"

    @staticmethod
    def _deduplicate_features(features: list[dict[str, object]]) -> list[dict[str, object]]:
        import hashlib

        seen_keys: set[str] = set()
        unique: list[dict[str, object]] = []
        for feat in features:
            if not isinstance(feat, dict):
                continue
            fid = feat.get("id")
            if fid not in (None, ""):
                key = f"id:{fid}"
            else:
                digest_src = json.dumps(
                    {"g": feat.get("geometry"), "p": feat.get("properties")},
                    sort_keys=True,
                    ensure_ascii=False,
                ).encode("utf-8")
                key = f"hash:{hashlib.sha1(digest_src).hexdigest()}"
            if key in seen_keys:
                continue
            seen_keys.add(key)
            unique.append(feat)
        return unique

    def _issue_getfeature_once(
        self,
        layer_name: str,
        bbox: tuple[float, float, float, float],
        max_features: int,
        use_srs_param: bool = True,
    ) -> list[dict[str, object]]:
        get_url = self._build_getfeature_url(
            base_url=self.wfs_url,
            layer_name=layer_name,
            bbox=bbox,
            max_features=max_features,
            use_srs_param=use_srs_param,
        )
        try:
            with self._open_url(get_url) as resp:
                raw_bytes = resp.read()
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace").strip()
            except Exception:
                err_body = ""
            if err_body:
                detail = self._extract_ows_exception_detail(err_body)
                raise RuntimeError(
                    f"GeoServer HTTP {exc.code} fetching '{layer_name}' for AOI: {detail}"
                ) from exc
            raise RuntimeError(
                f"GeoServer HTTP {exc.code} fetching '{layer_name}' for AOI: {exc.reason}"
            ) from exc
        except urllib.error.URLError as exc:
            raise ConnectionError(
                f"Connection error reaching TNWRIMS WFS ({self.wfs_url}): {exc}"
            ) from exc

        text_body = raw_bytes.decode("utf-8", errors="replace").strip()
        if text_body.startswith("<"):
            if "Exception" in text_body:
                detail = self._extract_ows_exception_detail(text_body)
                raise RuntimeError(f"GeoServer refused/failed query for '{layer_name}': {detail}")
            raise RuntimeError(
                f"GeoServer returned XML/GML instead of GeoJSON for '{layer_name}'."
            )

        try:
            fc = json.loads(text_body)
        except json.JSONDecodeError as exc:
            raise RuntimeError(
                f"Invalid JSON response from WFS for '{layer_name}': {exc}"
            ) from exc

        feats = fc.get("features") if isinstance(fc, dict) else None
        return [f for f in feats if isinstance(f, dict)] if isinstance(feats, list) else []

    def _fetch_wfs_features_resilient(
        self,
        layer_name: str,
        bbox: tuple[float, float, float, float],
        max_features: int,
        progress_cb: ProgressCallback | None = None,
        cancel_check: CancelCheck | None = None,
        depth: int = 0,
        max_quad_depth: int = 4,
    ) -> list[dict[str, object]]:
        """
        Fetches WFS GeoJSON features for `bbox` with automatic recovery from GeoServer JTS
        `TopologyException: side location conflict` errors:
          1. Tries standard WFS 1.0.0 GetFeature (`srsName=EPSG:4326` + `bbox=...,EPSG:4326`).
          2. On `TopologyException` / geometry error, retries with loose 4-coord `bbox` without `srsName`.
          3. If GeoServer still aborts on a corrupt feature inside `bbox`, recursively subdivides
             `bbox` into 4 quadrants (up to `max_quad_depth`), isolates only the tiny corrupt
             sub-cell, and merges + deduplicates all valid features across the remaining AOI.
        """
        if cancel_check and cancel_check():
            raise InterruptedError("WFS download canceled by user.")

        try:
            return self._issue_getfeature_once(
                layer_name=layer_name,
                bbox=bbox,
                max_features=max_features,
                use_srs_param=True,
            )
        except RuntimeError as primary_exc:
            if not self._is_topology_or_geometry_error(str(primary_exc)):
                raise

            # Fallback 1: Retry without srsName / 5th bbox CRS token to bypass server-side JTS overlay
            try:
                return self._issue_getfeature_once(
                    layer_name=layer_name,
                    bbox=bbox,
                    max_features=max_features,
                    use_srs_param=False,
                )
            except RuntimeError as loose_exc:
                if not self._is_topology_or_geometry_error(str(loose_exc)):
                    raise

                # Fallback 2: Quadtree spatial subdivision to isolate the corrupt server geometry
                min_lon, min_lat, max_lon, max_lat = bbox
                if depth >= max_quad_depth or (max_lon - min_lon) < 1e-5 or (max_lat - min_lat) < 1e-5:
                    warn_msg = (
                        f"Skipped corrupt server geometry in '{layer_name}' isolated to sub-bbox "
                        f"({min_lon:.6f},{min_lat:.6f},{max_lon:.6f},{max_lat:.6f}): {loose_exc}"
                    )
                    self.last_download_warnings.append(warn_msg)
                    if progress_cb:
                        progress_cb(55.0, warn_msg)
                    return []

                if progress_cb:
                    progress_cb(
                        min(60.0, 20.0 + depth * 10.0),
                        f"Server TopologyException on '{layer_name}' (depth {depth + 1}/{max_quad_depth}); subdividing AOI bbox...",
                    )

                mid_lon = (min_lon + max_lon) / 2.0
                mid_lat = (min_lat + max_lat) / 2.0
                quadrants = (
                    (min_lon, min_lat, mid_lon, mid_lat),
                    (mid_lon, min_lat, max_lon, mid_lat),
                    (min_lon, mid_lat, mid_lon, max_lat),
                    (mid_lon, mid_lat, max_lon, max_lat),
                )
                collected: list[dict[str, object]] = []
                for quad in quadrants:
                    if cancel_check and cancel_check():
                        raise InterruptedError("WFS download canceled by user.") from None
                    collected.extend(
                        self._fetch_wfs_features_resilient(
                            layer_name=layer_name,
                            bbox=quad,
                            max_features=max_features,
                            progress_cb=progress_cb,
                            cancel_check=cancel_check,
                            depth=depth + 1,
                            max_quad_depth=max_quad_depth,
                        )
                    )
                return self._deduplicate_features(collected)

    @staticmethod
    def _make_ogr_geometry_valid(geom, ogr_mod):
        """
        Repairs self-intersecting / bow-tie OGR geometries (`MakeValid()` with `Buffer(0)` fallback)
        so client-side GEOS `Intersects()` and `Intersection()` never abort with `TopologyException`.
        """
        if geom is None or geom.IsEmpty():
            return geom

        try:
            if geom.IsValid():
                return geom
        except Exception:
            pass

        orig_flat = ogr_mod.GT_Flatten(geom.GetGeometryType())
        repaired = None

        if hasattr(geom, "MakeValid"):
            try:
                repaired = geom.MakeValid()
            except Exception:
                repaired = None

        if repaired is None or repaired.IsEmpty():
            try:
                repaired = geom.Buffer(0.0)
            except Exception:
                repaired = None

        if repaired is None or repaired.IsEmpty():
            return geom

        # If MakeValid returns a mixed GeometryCollection, extract components matching original dimension
        rep_flat = ogr_mod.GT_Flatten(repaired.GetGeometryType())
        if rep_flat == ogr_mod.wkbGeometryCollection and orig_flat in {
            ogr_mod.wkbPolygon,
            ogr_mod.wkbMultiPolygon,
        }:
            mp = ogr_mod.Geometry(ogr_mod.wkbMultiPolygon)
            for idx in range(repaired.GetGeometryCount()):
                sub = repaired.GetGeometryRef(idx)
                if sub is None or sub.IsEmpty():
                    continue
                sub_flat = ogr_mod.GT_Flatten(sub.GetGeometryType())
                if sub_flat == ogr_mod.wkbPolygon:
                    mp.AddGeometry(sub.Clone())
                elif sub_flat == ogr_mod.wkbMultiPolygon:
                    for j in range(sub.GetGeometryCount()):
                        mp.AddGeometry(sub.GetGeometryRef(j).Clone())
            if not mp.IsEmpty():
                return mp

        return repaired

    @classmethod
    def _filter_geojson_to_polygon(
        cls,
        fc: dict[str, object],
        aoi: AoiExtent,
        clip_to_polygon: bool,
    ) -> dict[str, object]:
        """
        Ensures features intersect the AOI (and optionally clips geometries to the AOI polygon)
        using GDAL/OGR with automatic GEOS geometry validation/repair (`MakeValid` / `Buffer(0)`)
        and safe fallbacks against `TopologyException: side location conflict`.
        """
        features = fc.get("features")
        if not isinstance(features, list):
            return {"type": "FeatureCollection", "features": []}

        poly_wkt = aoi.exact_wkt_polygon.strip() or aoi.wkt_polygon

        try:
            from osgeo import ogr

            aoi_geom = ogr.CreateGeometryFromWkt(poly_wkt)
            if aoi_geom is None:
                return fc
            aoi_geom = cls._make_ogr_geometry_valid(aoi_geom, ogr)

            filtered_feats: list[dict[str, object]] = []
            for feat in features:
                if not isinstance(feat, dict):
                    continue
                geom_dict = feat.get("geometry")
                if not geom_dict:
                    continue
                ogr_g = ogr.CreateGeometryFromJson(json.dumps(geom_dict))
                if ogr_g is None or ogr_g.IsEmpty():
                    continue

                ogr_g = cls._make_ogr_geometry_valid(ogr_g, ogr)

                try:
                    intersects = bool(ogr_g.Intersects(aoi_geom))
                except Exception:
                    try:
                        g_buf = ogr_g.Buffer(0.0)
                        a_buf = aoi_geom.Buffer(0.0)
                        intersects = bool(g_buf.Intersects(a_buf))
                        ogr_g = g_buf
                    except Exception:
                        # Envelope-overlap fallback if GEOS predicate still fails on degenerate ring
                        gx0, gx1, gy0, gy1 = ogr_g.GetEnvelope()
                        ax0, ax1, ay0, ay1 = aoi_geom.GetEnvelope()
                        intersects = not (gx1 < ax0 or gx0 > ax1 or gy1 < ay0 or gy0 > ay1)

                if not intersects:
                    continue

                if clip_to_polygon:
                    clipped = None
                    try:
                        clipped = ogr_g.Intersection(aoi_geom)
                    except Exception:
                        try:
                            clipped = ogr_g.Buffer(0.0).Intersection(aoi_geom.Buffer(0.0))
                        except Exception:
                            clipped = None

                    if clipped is not None:
                        if clipped.IsEmpty():
                            continue
                        out_geom = json.loads(clipped.ExportToJson())
                    else:
                        # Keep repaired unclipped geometry if GEOS Intersection fails on a degenerate feature
                        out_geom = json.loads(ogr_g.ExportToJson())
                else:
                    out_geom = json.loads(ogr_g.ExportToJson())

                new_feat = dict(feat)
                new_feat["geometry"] = out_geom
                filtered_feats.append(new_feat)

            return {
                "type": "FeatureCollection",
                "crs": {
                    "type": "name",
                    "properties": {"name": "urn:ogc:def:crs:OGC:1.3:CRS84"},
                },
                "features": filtered_feats,
            }
        except ImportError:
            def _extract_coords(coords_obj, out_pts: list[tuple[float, float]]) -> None:
                if not isinstance(coords_obj, (list, tuple)) or not coords_obj:
                    return
                if isinstance(coords_obj[0], (int, float)) and len(coords_obj) >= 2:
                    out_pts.append((float(coords_obj[0]), float(coords_obj[1])))
                else:
                    for sub in coords_obj:
                        _extract_coords(sub, out_pts)

            kept: list[dict[str, object]] = []
            for feat in features:
                if not isinstance(feat, dict):
                    continue
                g = feat.get("geometry")
                if not isinstance(g, dict):
                    continue
                pts: list[tuple[float, float]] = []
                _extract_coords(g.get("coordinates"), pts)
                if not pts:
                    continue
                xs = [p[0] for p in pts]
                ys = [p[1] for p in pts]
                if not (
                    max(xs) < aoi.min_lon
                    or min(xs) > aoi.max_lon
                    or max(ys) < aoi.min_lat
                    or min(ys) > aoi.max_lat
                ):
                    kept.append(feat)

            return {
                "type": "FeatureCollection",
                "features": kept,
            }

    @staticmethod
    def _write_vector_file(
        fc: dict[str, object],
        out_path: Path,
        output_format: str,
    ) -> Path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        fmt = output_format.lower().strip()

        if fmt == "geojson":
            out_path.write_text(json.dumps(fc, ensure_ascii=False, indent=2), encoding="utf-8")
            return out_path

        try:
            from osgeo import gdal, ogr, osr

            driver_name = "GPKG" if fmt == "gpkg" else "ESRI Shapefile"
            drv = ogr.GetDriverByName(driver_name)
            if drv is None:
                raise RuntimeError(f"OGR driver '{driver_name}' unavailable")

            if out_path.exists():
                drv.DeleteDataSource(str(out_path))

            tmp_json = out_path.with_suffix(".tmp.geojson")
            try:
                tmp_json.write_text(json.dumps(fc, ensure_ascii=False), encoding="utf-8")
                src_ds = gdal.OpenEx(str(tmp_json), gdal.OF_VECTOR)
                if src_ds is None:
                    raise RuntimeError("GDAL failed to open temporary GeoJSON features.")

                srs = osr.SpatialReference()
                srs.ImportFromEPSG(4326)

                opts = gdal.VectorTranslateOptions(
                    format=driver_name,
                    dstSRS=srs,
                    layerName=out_path.stem,
                )
                dst_ds = gdal.VectorTranslate(str(out_path), src_ds, options=opts)  # noqa: F841
                dst_ds = None  # noqa: F841 - GDAL flush idiom
                src_ds = None
            finally:
                tmp_json.unlink(missing_ok=True)

            return out_path
        except ImportError:
            fallback_path = out_path.with_suffix(".geojson")
            fallback_path.write_text(json.dumps(fc, ensure_ascii=False, indent=2), encoding="utf-8")
            return fallback_path

    def download_layer_for_aoi(
        self,
        item: SatelliteSceneItem,
        aoi: AoiExtent,
        output_dir: str | Path,
        output_format: str = "gpkg",
        max_features: int = 5000,
        clip_to_polygon: bool = True,
        progress_cb: ProgressCallback | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> tuple[Path, int]:
        """
        Pulls ONLY features intersecting the AOI bounding box from GeoServer WFS (`GetFeature` with `BBOX`
        and `maxFeatures` cap), automatically recovers from server/client `TopologyException` errors
        via loose-BBOX fallback, quadtree sub-tiling, and geometry repair, optionally clips to the exact
        AOI polygon, and writes `.gpkg`/`.shp`/`.geojson`. Returns `(saved_path, feature_count)`.
        """
        if cancel_check and cancel_check():
            raise InterruptedError("WFS download canceled by user.")

        self.last_download_warnings = []
        layer_name = str(item.extra.get("layer_name") or item.scene_id)
        safe_stem = self._sanitize_filename(layer_name)
        ext = output_format.lower().strip()
        if ext not in {"gpkg", "shp", "geojson"}:
            ext = "gpkg"

        out_root = Path(output_dir)
        out_root.mkdir(parents=True, exist_ok=True)
        out_path = out_root / f"{safe_stem}_AOI.{ext}"

        if progress_cb:
            progress_cb(15.0, f"Requesting AOI features for {layer_name} (BBOX={aoi.bbox_csv})...")

        aoi_bbox = (aoi.min_lon, aoi.min_lat, aoi.max_lon, aoi.max_lat)
        raw_features = self._fetch_wfs_features_resilient(
            layer_name=layer_name,
            bbox=aoi_bbox,
            max_features=max_features,
            progress_cb=progress_cb,
            cancel_check=cancel_check,
        )

        if cancel_check and cancel_check():
            raise InterruptedError("WFS download canceled by user.")

        if progress_cb:
            progress_cb(65.0, f"Filtering/clipping {len(raw_features)} feature(s) to AOI boundary for {layer_name}...")

        fc: dict[str, object] = {
            "type": "FeatureCollection",
            "features": raw_features,
        }
        clipped_fc = self._filter_geojson_to_polygon(fc, aoi=aoi, clip_to_polygon=clip_to_polygon)
        feat_count = len(clipped_fc.get("features", []))  # type: ignore[arg-type]

        if progress_cb:
            progress_cb(85.0, f"Writing {feat_count} feature(s) to {out_path.name}...")

        saved_path = self._write_vector_file(clipped_fc, out_path=out_path, output_format=ext)
        if progress_cb:
            progress_cb(100.0, f"Saved {saved_path.name} ({feat_count} features)")

        return saved_path, feat_count
