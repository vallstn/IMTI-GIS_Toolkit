"""SWOT (Surface Water and Ocean Topography) lake observations for tanks.

Port of the stand-alone ``swot_download.py`` script into the plugin:

* ``SwotClient``      - CMR search + PO.DAAC download through Earthdata Login (no ``earthaccess`` needed)
* ``process_swot``    - reads the LakeSP shapefiles with OGR, keeps good-quality observations that fall on the tank
                        polygons and writes ``swot_tank_obs.csv`` (+ per-tank summary)

Only GDAL/OGR + NumPy-free pure Python are used, so it runs inside any QGIS (``geopandas`` / ``pandas`` are NOT
available in QGIS' Python).  Heights are metres above the EGM2008 geoid; SWOT only resolves water bodies of roughly
6 ha or more, so small tanks are usually not observed.
"""

from __future__ import annotations

import csv
import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from .api_clients import (
    CancelCheck,
    NasaEarthdataSrtmClient,
    ProgressCallback,
    SatelliteSceneItem,
    _stream_response_to_file,
)

SWOT_SHORT_NAMES = ("SWOT_L2_HR_LakeSP_obs_D", "SWOT_L2_HR_LakeSP_unassigned_D")

# Candidate field names (they differ between product versions) - first match wins.
COLS: dict[str, tuple[str, ...]] = {
    "wse": ("wse",),
    "wse_u": ("wse_u", "wse_r_u"),
    "area": ("area_total", "area_detct"),
    "time": ("time_str",),
    "quality": ("quality_f",),
    "partial": ("partial_f",),
    "dark": ("dark_frac",),
}

OBS_COLUMNS = ["tank_id", "date", "wse_m", "wse_u_m", "area_ha", "quality", "partial", "dark_frac", "inside", "source", "granule"]


class SwotError(RuntimeError):
    """User-facing SWOT workflow error."""


# ------------------------------------------------------------------ search + download
class SwotClient(NasaEarthdataSrtmClient):
    """CMR granule search and PO.DAAC download (Earthdata Login handled by ``_open_with_urs``)."""

    def search_granules(
        self,
        short_name: str,
        bbox: tuple[float, float, float, float],
        start: str,
        end: str,
        page_size: int = 500,
        max_pages: int = 20,
        cancel_check: CancelCheck | None = None,
    ) -> list[SatelliteSceneItem]:
        results: list[SatelliteSceneItem] = []
        for page in range(1, max_pages + 1):
            if cancel_check and cancel_check():
                raise InterruptedError("Canceled")
            params = {
                "short_name": short_name,
                "bounding_box": ",".join(f"{v:.6f}" for v in bbox),
                "temporal": f"{start}T00:00:00Z,{end}T23:59:59Z",
                "page_size": str(page_size),
                "page_num": str(page),
                "sort_key": "start_date",
            }
            url = f"{self.CMR_GRANULES_URL}?{urllib.parse.urlencode(params)}"
            req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": self.USER_AGENT})
            try:
                with urllib.request.urlopen(req, timeout=60.0) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
                raise SwotError(f"NASA CMR search HTTP {exc.code} for '{short_name}': {detail}") from exc
            except urllib.error.URLError as exc:
                raise ConnectionError(f"Cannot connect to NASA CMR API: {exc}") from exc
            entries = payload.get("feed", {}).get("entry", [])
            for entry in entries:
                url_dl = self._pick_data_link(entry.get("links", []))
                if not url_dl:
                    continue
                size = entry.get("granule_size")
                results.append(
                    SatelliteSceneItem(
                        platform="SWOT",
                        scene_id=str(entry.get("id", "")),
                        title=str(entry.get("title", "")),
                        acquisition_date=str(entry.get("time_start", ""))[:10],
                        cloud_cover=None,
                        size_mb=float(size) if size is not None else None,
                        download_url=url_dl,
                        dataset_name=short_name,
                    )
                )
            if len(entries) < page_size:
                break
        return results

    @staticmethod
    def _pick_data_link(links: list[dict]) -> str:
        for link in links:
            href = str(link.get("href", ""))
            rel = str(link.get("rel", ""))
            if href.startswith("https://") and rel.endswith("/data#") and not href.endswith((".xml", ".md5", ".json")):
                return href
        return ""

    def download_granule(
        self,
        item: SatelliteSceneItem,
        output_dir: str | Path,
        progress_cb: ProgressCallback | None = None,
        cancel_check: CancelCheck | None = None,
    ) -> tuple[Path, bool]:
        """Download one granule; returns ``(path, downloaded)``. Existing complete files are reused."""
        if not self.bearer_token and (not self.username or not self.password):
            raise ValueError("NASA Earthdata credentials required (username & password or Bearer Token).")
        filename = Path(urllib.parse.urlparse(item.download_url).path).name or f"{item.title}.zip"
        dest = Path(output_dir) / filename
        if dest.is_file() and dest.stat().st_size > 0 and _is_complete_archive(dest):
            return dest, False
        with self._open_with_urs(item.download_url) as resp:
            if "text/html" in resp.headers.get("Content-Type", "").lower():
                raise PermissionError(
                    "NASA Earthdata returned an HTML login/EULA page instead of data. Check username/password and "
                    "authorize the 'PO.DAAC Data Pool' (and 'PODAAC Data Cloud') application in your Earthdata profile."
                )
            path = _stream_response_to_file(resp, dest, progress_cb=progress_cb, cancel_check=cancel_check, label=filename)
        return path, True


def _is_complete_archive(path: Path) -> bool:
    if path.suffix.lower() != ".zip":
        return True
    try:
        with zipfile.ZipFile(path) as zf:
            return zf.testzip() is None
    except zipfile.BadZipFile:
        return False


# ------------------------------------------------------------------ processing
@dataclass
class TankGeom:
    tank_id: str
    wkt: str  # geometry in the tank layer CRS


@dataclass
class SwotFilters:
    buffer_m: float = 30.0          # tank polygons are buffered before matching (SWOT polygons are coarse)
    min_inside: float = 0.5         # share of the SWOT polygon that must lie inside the buffered tank
    max_quality: int = 1            # quality_f: 0 good, 1 suspect, 2 degraded, 3 bad
    keep_partial: bool = False      # keep lakes only partly covered by the swath (partial_f = 1)
    max_dark_frac: float = 0.6      # drop observations dominated by dark (smooth) water
    max_wse_u_m: float = 1.0        # drop observations with a larger reported height uncertainty
    format_ids: bool = True         # numeric ids 1 -> 'T01' (as expected by tank_levels.py)


@dataclass
class SwotResult:
    files_read: int = 0
    files_skipped: int = 0
    candidates: int = 0
    kept: int = 0
    rows: list[dict] = field(default_factory=list)
    summary: list[dict] = field(default_factory=list)
    obs_csv: str = ""
    summary_csv: str = ""
    messages: list[str] = field(default_factory=list)


def utm_epsg_for(lon: float, lat: float) -> int:
    zone = int((lon + 180.0) // 6.0) + 1
    zone = min(max(zone, 1), 60)
    return (32600 if lat >= 0 else 32700) + zone


def normalize_tank_id(value, format_ids: bool = True) -> str:
    """``3`` / ``3.0`` / ``'3'`` -> ``'T03'`` (when ``format_ids``); other text is kept as is."""
    text = str(value).strip()
    if format_ids:
        try:
            num = float(text)
            if num == int(num):
                return f"T{int(num):02d}"
        except ValueError:
            pass
    return text


def _pick(names: list[str], candidates: tuple[str, ...]) -> str | None:
    lower = {n.lower(): n for n in names}
    for cand in candidates:
        if cand in lower:
            return lower[cand]
    return None


def _num(value) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return math.nan
    return v if math.isfinite(v) else math.nan


def _parse_date(time_str, filename: str) -> date | None:
    text = str(time_str or "").strip()
    if text and text.lower() not in {"no_data", "nan", "none"}:
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
        except ValueError:
            m = re.match(r"(\d{4})-(\d{2})-(\d{2})", text)
            if m:
                return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = re.search(r"(20\d{2})(\d{2})(\d{2})T\d{6}", filename)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


def list_swot_sources(raw_dir: str | Path) -> list[tuple[str, str]]:
    """Return ``(display_name, gdal_path)`` for every LakeSP shapefile in ``raw_dir`` (zip members or loose .shp)."""
    out: list[tuple[str, str]] = []
    raw = Path(raw_dir)
    for f in sorted(raw.glob("*.zip")):
        if "prior" in f.name.lower():  # the Prior file only lists known lakes, no observations
            continue
        try:
            with zipfile.ZipFile(f) as zf:
                shps = [n for n in zf.namelist() if n.lower().endswith(".shp") and "prior" not in n.lower()]
        except zipfile.BadZipFile:
            continue
        out += [(f.name, f"/vsizip/{f.as_posix()}/{n}") for n in shps]
    for f in sorted(raw.glob("*.shp")):
        if "prior" not in f.name.lower():
            out.append((f.name, str(f)))
    return out


def process_swot(
    raw_dir: str | Path,
    tanks: list[TankGeom],
    tank_crs_wkt: str,
    results_dir: str | Path,
    filters: SwotFilters | None = None,
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
    log: Callable[[str], None] | None = None,
) -> SwotResult:
    """Match downloaded LakeSP shapefiles to the tank polygons and write the CSV results."""
    from osgeo import ogr, osr

    from .gdal_utils import gdal_exceptions, repair_polygon

    flt = filters or SwotFilters()
    say = log or (lambda _m: None)
    res = SwotResult()
    if not tanks:
        raise SwotError("No tank polygons supplied.")
    sources = list_swot_sources(raw_dir)
    if not sources:
        raise SwotError(f"No SWOT LakeSP files in {raw_dir}. Download the granules first (or copy them there).")

    with gdal_exceptions():
        trad = osr.OAMS_TRADITIONAL_GIS_ORDER
        tank_srs = osr.SpatialReference()
        tank_srs.SetFromUserInput(tank_crs_wkt)
        tank_srs.SetAxisMappingStrategy(trad)
        wgs = osr.SpatialReference()
        wgs.ImportFromEPSG(4326)
        wgs.SetAxisMappingStrategy(trad)

        # Union geometries per tank id, then locate the right UTM zone from the tank centroid.
        by_id: dict[str, ogr.Geometry] = {}
        for t in tanks:
            geom = ogr.CreateGeometryFromWkt(t.wkt)
            if geom is None or geom.IsEmpty():
                continue
            key = normalize_tank_id(t.tank_id, flt.format_ids)
            by_id[key] = by_id[key].Union(geom) if key in by_id else geom
        if not by_id:
            raise SwotError("All tank geometries are empty.")
        to_wgs = osr.CoordinateTransformation(tank_srs, wgs)
        cx = cy = n = 0.0
        for g in by_id.values():
            c = g.Centroid()
            c.Transform(to_wgs)
            cx, cy, n = cx + c.GetX(), cy + c.GetY(), n + 1
        utm_code = utm_epsg_for(cx / n, cy / n)
        utm = osr.SpatialReference()
        utm.ImportFromEPSG(utm_code)
        utm.SetAxisMappingStrategy(trad)
        to_utm = osr.CoordinateTransformation(tank_srs, utm)
        tank_buf: dict[str, ogr.Geometry] = {}
        for key, g in by_id.items():
            g2 = g.Clone()
            g2.Transform(to_utm)
            tank_buf[key] = repair_polygon(g2).Buffer(flt.buffer_m)
        env_all = [g.GetEnvelope() for g in tank_buf.values()]
        minx = min(e[0] for e in env_all)
        maxx = max(e[1] for e in env_all)
        miny = min(e[2] for e in env_all)
        maxy = max(e[3] for e in env_all)
        say(f"Matching in EPSG:{utm_code} against {len(tank_buf)} tank(s).")

        rows: list[dict] = []
        total = len(sources)
        for idx, (name, gdal_path) in enumerate(sources):
            if cancel_check and cancel_check():
                raise InterruptedError("Canceled")
            if progress_cb:
                progress_cb(100.0 * idx / total, f"Reading {name}")
            try:
                ds = ogr.Open(gdal_path)
                layer = ds.GetLayer(0) if ds else None
            except RuntimeError as exc:
                res.files_skipped += 1
                say(f"  cannot read {name}: {str(exc)[:100]}")
                continue
            if layer is None:
                res.files_skipped += 1
                continue
            res.files_read += 1
            defn = layer.GetLayerDefn()
            names = [defn.GetFieldDefn(i).GetName() for i in range(defn.GetFieldCount())]
            c = {k: _pick(names, v) for k, v in COLS.items()}
            if c["wse"] is None or c["area"] is None:
                res.files_skipped += 1
                res.files_read -= 1
                say(f"  {name}: expected fields not found. Columns: {names[:20]} - adjust COLS in core/swot.py.")
                continue
            src_srs = layer.GetSpatialRef() or wgs
            src_srs = src_srs.Clone()
            src_srs.SetAxisMappingStrategy(trad)
            tr = osr.CoordinateTransformation(src_srs, utm)
            for feat in layer:
                geom = feat.GetGeometryRef()
                if geom is None or geom.IsEmpty():
                    continue
                g = geom.Clone()
                g.Transform(tr)
                g = repair_polygon(g)
                if g is None or g.IsEmpty():
                    continue
                e = g.GetEnvelope()
                if e[1] < minx or e[0] > maxx or e[3] < miny or e[2] > maxy:
                    continue
                area_g = g.Area()
                for key, buf in tank_buf.items():
                    if not g.Intersects(buf):
                        continue
                    inside = g.Intersection(buf).Area() / area_g if area_g > 0 else 0.0
                    obs_date = _parse_date(feat.GetField(c["time"]) if c["time"] else "", name)
                    rows.append(
                        {
                            "tank_id": key,
                            "date": obs_date,
                            "wse_m": _num(feat.GetField(c["wse"])),
                            "wse_u_m": _num(feat.GetField(c["wse_u"])) if c["wse_u"] else math.nan,
                            "area_ha": _num(feat.GetField(c["area"])) / 1e4,
                            "quality": _num(feat.GetField(c["quality"])) if c["quality"] else math.nan,
                            "partial": _num(feat.GetField(c["partial"])) if c["partial"] else math.nan,
                            "dark_frac": _num(feat.GetField(c["dark"])) if c["dark"] else math.nan,
                            "inside": inside,
                            "source": "unassigned" if "unassigned" in name.lower() else "obs",
                            "granule": name,
                        }
                    )
            ds = None

    res.candidates = len(rows)
    say(f"{res.files_read} file(s) read ({res.files_skipped} skipped); {res.candidates} candidate match(es).")
    kept = _apply_filters(rows, flt)
    res.kept = len(kept)
    res.rows = kept
    res.summary = _summarize(kept)

    out_dir = Path(results_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    res.obs_csv = str(out_dir / "swot_tank_obs.csv")
    res.summary_csv = str(out_dir / "swot_tank_summary.csv")
    _write_csv(res.obs_csv, OBS_COLUMNS, kept)
    _write_csv(res.summary_csv, ["tank_id", "n", "first", "last", "wse_min", "wse_max", "area_max_ha"], res.summary)
    if progress_cb:
        progress_cb(100.0, "Done")
    if not kept:
        res.messages.append(
            "No good SWOT observation overlaps the tanks. Tanks smaller than ~6 ha are usually not resolved; "
            "try relaxing the quality filters."
        )
    return res


def _apply_filters(rows: list[dict], flt: SwotFilters) -> list[dict]:
    def present(key: str) -> bool:
        return any(not math.isnan(r[key]) for r in rows)

    has_q, has_p, has_d, has_u = present("quality"), present("partial"), present("dark_frac"), present("wse_u_m")
    kept = []
    for r in rows:
        if not (r["wse_m"] > -1e5) or not (r["area_ha"] > 0) or r["date"] is None:  # fill values / missing dates
            continue
        if r["inside"] < flt.min_inside:
            continue
        if has_q and (0.0 if math.isnan(r["quality"]) else r["quality"]) > flt.max_quality:
            continue
        if not flt.keep_partial and has_p and (0.0 if math.isnan(r["partial"]) else r["partial"]) != 0:
            continue
        if has_d and (0.0 if math.isnan(r["dark_frac"]) else r["dark_frac"]) > flt.max_dark_frac:
            continue
        if has_u and not math.isnan(r["wse_u_m"]) and not (0 < r["wse_u_m"] <= flt.max_wse_u_m):
            continue
        kept.append(r)
    best: dict[tuple[str, date], dict] = {}
    for r in kept:  # one record per tank and date: the largest feature
        k = (r["tank_id"], r["date"])
        if k not in best or r["area_ha"] > best[k]["area_ha"]:
            best[k] = r
    return sorted(best.values(), key=lambda r: (r["tank_id"], r["date"]))


def _summarize(rows: list[dict]) -> list[dict]:
    out = []
    for tid in sorted({r["tank_id"] for r in rows}):
        sub = [r for r in rows if r["tank_id"] == tid]
        out.append(
            {
                "tank_id": tid,
                "n": len(sub),
                "first": min(r["date"] for r in sub).isoformat(),
                "last": max(r["date"] for r in sub).isoformat(),
                "wse_min": round(min(r["wse_m"] for r in sub), 2),
                "wse_max": round(max(r["wse_m"] for r in sub), 2),
                "area_max_ha": round(max(r["area_ha"] for r in sub), 2),
            }
        )
    return out


def _write_csv(path: str, columns: list[str], rows: list[dict]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            out = {}
            for k in columns:
                v = r.get(k, "")
                if isinstance(v, date):
                    v = v.isoformat()
                elif isinstance(v, float):
                    v = "" if math.isnan(v) else round(v, 3)
                out[k] = v
            w.writerow(out)
