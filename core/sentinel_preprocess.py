"""Sentinel-2 (L2A/L1C) and Sentinel-1 (GRD) Analysis-Ready Data (ARD) preprocessor.

Sentinel-2:
  * Reads .SAFE.zip via GDAL /vsizip/ (or extracted .SAFE directory)
  * Parses MTD_MSIL2A.xml / MTD_MSIL1C.xml for QUANTIFICATION_VALUE & PB 04.00+ BOA_ADD_OFFSET
  * Co-registers 10m and 20m bands onto a uniform 10m UTM grid, clipped to AOI
  * Masks clouds, cloud shadows, cirrus & saturated pixels via L2A SCL to NoData
  * Outputs 10m Float32 calibrated GeoTIFFs + multi-band VRT stack + True-Color QML

Sentinel-1 (GRD):
  * Reads .SAFE.zip / .SAFE measurement TIFFs and annotation/calibration/calibration-*.xml LUTs
  * Applies chunked bilinear sigmaNought LUT radiometric calibration -> sigma0_dB (Float32)
  * Optional 3x3 Lee speckle filter in linear power domain
  * Geocodes via GDAL TPS GCP warp into local metric UTM CRS (10m) clipped to AOI
  * Outputs calibrated sigma0_dB GeoTIFFs + multi-pol VRT stack + SAR QML
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Callable

import numpy as np
from osgeo import gdal, ogr, osr

from .aoi_utils import AoiExtent
from .gdal_utils import gdal_exceptions, ogr_memory_driver

ProgressCallback = Callable[[float, str], None]
CancelCheck = Callable[[], bool]

NODATA_OUT = -9999.0

_S2_BAND_ID_MAP = {
    "0": "B01",
    "1": "B02",
    "2": "B03",
    "3": "B04",
    "4": "B05",
    "5": "B06",
    "6": "B07",
    "7": "B08",
    "8": "B8A",
    "9": "B09",
    "10": "B10",
    "11": "B11",
    "12": "B12",
}

_S2_STACK_BANDS = [
    ("B02", "B02 - Blue (10m)", gdal.GCI_BlueBand),
    ("B03", "B03 - Green (10m)", gdal.GCI_GreenBand),
    ("B04", "B04 - Red (10m)", gdal.GCI_RedBand),
    ("B05", "B05 - Red Edge 1 (20m->10m)", gdal.GCI_Undefined),
    ("B06", "B06 - Red Edge 2 (20m->10m)", gdal.GCI_Undefined),
    ("B07", "B07 - Red Edge 3 (20m->10m)", gdal.GCI_Undefined),
    ("B08", "B08 - NIR (10m)", gdal.GCI_Undefined),
    ("B8A", "B8A - NIR Narrow (20m->10m)", gdal.GCI_Undefined),
    ("B11", "B11 - SWIR1 (20m->10m)", gdal.GCI_Undefined),
    ("B12", "B12 - SWIR2 (20m->10m)", gdal.GCI_Undefined),
]

_S2_SCL_MASK_CLASSES = (0, 1, 3, 8, 9, 10)


def _local_tag(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def parse_s2_metadata(xml_bytes: bytes) -> tuple[float, dict[str, float]]:
    """Extracts (quantification_value, {band_name: add_offset}) from MTD_MSIL2A.xml or MTD_MSIL1C.xml."""
    quant = 10000.0
    offsets: dict[str, float] = {}
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return quant, offsets

    for elem in root.iter():
        tag = _local_tag(elem.tag)
        txt = (elem.text or "").strip()
        if not txt:
            continue
        if tag in {"BOA_QUANTIFICATION_VALUE", "QUANTIFICATION_VALUE"}:
            try:
                q_val = float(txt)
                if q_val > 0:
                    quant = q_val
            except ValueError:
                pass
        elif tag in {"BOA_ADD_OFFSET", "RADIO_ADD_OFFSET"}:
            bid = elem.attrib.get("band_id") or elem.attrib.get("bandId") or ""
            bname = _S2_BAND_ID_MAP.get(str(bid).strip())
            if bname:
                try:
                    offsets[bname] = float(txt)
                except ValueError:
                    pass
    return quant, offsets


def _list_safe_entries(safe_path: Path) -> tuple[list[str], Callable[[str], str], Callable[[str], bytes]]:
    """Returns (entry_paths, gdal_path_resolver, bytes_reader) for a .SAFE.zip or .SAFE directory."""
    if safe_path.is_file() and safe_path.suffix.lower() == ".zip":
        zf = zipfile.ZipFile(safe_path, "r")
        entries = [n for n in zf.namelist() if not n.endswith("/")]
        base_zip = safe_path.resolve().as_posix()

        def _gdal_path(entry: str) -> str:
            return f"/vsizip/{base_zip}/{entry.lstrip('/')}"

        def _read_bytes(entry: str) -> bytes:
            with zipfile.ZipFile(safe_path, "r") as zf_read:
                return zf_read.read(entry)

        zf.close()
        return entries, _gdal_path, _read_bytes

    if safe_path.is_dir():
        entries = [
            p.relative_to(safe_path).as_posix()
            for p in safe_path.rglob("*")
            if p.is_file()
        ]

        def _gdal_path_dir(entry: str) -> str:
            return str((safe_path / entry).resolve())

        def _read_bytes_dir(entry: str) -> bytes:
            return (safe_path / entry).read_bytes()

        return entries, _gdal_path_dir, _read_bytes_dir

    raise ValueError(f"Unsupported Sentinel SAFE input: {safe_path}")


def _find_s2_band_entry(entries: list[str], band_name: str, is_l2a: bool) -> str | None:
    jp2s = [e for e in entries if e.lower().endswith(".jp2") and "/img_data/" in e.lower()]
    if is_l2a:
        pref_res = "10m" if band_name in {"B02", "B03", "B04", "B08"} else "20m"
        for e in jp2s:
            if f"_{band_name}_{pref_res}.jp2".lower() in e.lower():
                return e
        for e in jp2s:
            if f"_{band_name}_".lower() in e.lower():
                return e
    else:
        for e in jp2s:
            if f"_{band_name}.jp2".lower() in e.lower():
                return e
    return None


def _compute_s2_target_grid(
    ref_ds: gdal.Dataset,
    aoi: AoiExtent | None,
    clip_to_aoi: bool,
) -> tuple[tuple[float, float, float, float, float, float], int, int, tuple[float, float, float, float], np.ndarray | None]:
    gt = ref_ds.GetGeoTransform()
    full_cols = ref_ds.RasterXSize
    full_rows = ref_ds.RasterYSize
    px_w = abs(gt[1])
    px_h = abs(gt[5])
    full_minx = gt[0]
    full_maxy = gt[3]
    full_maxx = full_minx + full_cols * px_w
    full_miny = full_maxy - full_rows * px_h

    if aoi is None or not clip_to_aoi:
        return gt, full_cols, full_rows, (full_minx, full_miny, full_maxx, full_maxy), None

    src_srs = osr.SpatialReference()
    src_srs.ImportFromEPSG(4326)
    src_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)

    dst_srs = osr.SpatialReference()
    dst_srs.ImportFromWkt(ref_ds.GetProjection())
    dst_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)

    poly_wkt = aoi.exact_wkt_polygon.strip() or aoi.wkt_polygon
    aoi_geom = ogr.CreateGeometryFromWkt(poly_wkt)
    if aoi_geom is None:
        return gt, full_cols, full_rows, (full_minx, full_miny, full_maxx, full_maxy), None

    if not src_srs.IsSame(dst_srs):
        aoi_geom.Transform(osr.CoordinateTransformation(src_srs, dst_srs))

    gx0, gx1, gy0, gy1 = aoi_geom.GetEnvelope()
    c_min = max(0, int(math.floor((gx0 - full_minx) / px_w)))
    c_max = min(full_cols, int(math.ceil((gx1 - full_minx) / px_w)))
    r_min = max(0, int(math.floor((full_maxy - gy1) / px_h)))
    r_max = min(full_rows, int(math.ceil((full_maxy - gy0) / px_h)))

    out_cols = c_max - c_min
    out_rows = r_max - r_min
    if out_cols <= 0 or out_rows <= 0:
        return gt, full_cols, full_rows, (full_minx, full_miny, full_maxx, full_maxy), None

    sub_minx = full_minx + c_min * px_w
    sub_maxy = full_maxy - r_min * px_h
    sub_maxx = sub_minx + out_cols * px_w
    sub_miny = sub_maxy - out_rows * px_h
    sub_gt = (sub_minx, px_w, 0.0, sub_maxy, 0.0, -px_h)
    bounds = (sub_minx, sub_miny, sub_maxx, sub_maxy)

    mem_drv = gdal.GetDriverByName("MEM")
    mask_ds = mem_drv.Create("", out_cols, out_rows, 1, gdal.GDT_Byte)
    mask_ds.SetGeoTransform(sub_gt)
    mask_ds.SetProjection(ref_ds.GetProjection())
    mask_ds.GetRasterBand(1).Fill(0)

    vec_drv = ogr_memory_driver()
    vec_ds = vec_drv.CreateDataSource("aoi_cut")
    lyr = vec_ds.CreateLayer("aoi", dst_srs, ogr.wkbPolygon)
    feat = ogr.Feature(lyr.GetLayerDefn())
    feat.SetGeometry(aoi_geom)
    lyr.CreateFeature(feat)

    gdal.RasterizeLayer(mask_ds, [1], lyr, burn_values=[1], options=["ALL_TOUCHED=TRUE"])
    poly_mask = mask_ds.GetRasterBand(1).ReadAsArray() == 1
    mask_ds = None
    vec_ds = None

    return sub_gt, out_cols, out_rows, bounds, poly_mask


def _write_float_geotiff(
    out_path: Path,
    arr: np.ndarray,
    geotransform: tuple[float, float, float, float, float, float],
    proj_wkt: str,
    description: str,
    nodata: float = NODATA_OUT,
) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    rows, cols = arr.shape
    drv = gdal.GetDriverByName("GTiff")
    ds = drv.Create(
        str(out_path),
        cols,
        rows,
        1,
        gdal.GDT_Float32,
        options=["COMPRESS=DEFLATE", "PREDICTOR=2", "TILED=YES"],
    )
    if ds is None:
        raise RuntimeError(f"Failed to create GeoTIFF: {out_path}")
    ds.SetGeoTransform(geotransform)
    ds.SetProjection(proj_wkt)
    band = ds.GetRasterBand(1)
    band.SetNoDataValue(float(nodata))
    band.SetDescription(description)
    band.WriteArray(np.ascontiguousarray(arr, dtype=np.float32))
    band.FlushCache()
    try:
        if min(rows, cols) >= 256:
            ds.BuildOverviews("AVERAGE", [2, 4, 8])
    except Exception:
        pass
    ds.FlushCache()
    ds = None


def _write_rgb_qml(qml_path: Path, red_band: int, green_band: int, blue_band: int) -> None:
    qml = f"""<!DOCTYPE qgis PUBLIC 'http://mrcc.com/qgis.dtd' 'SYSTEM'>
<qgis styleCategories="Symbology" version="3.44.0">
  <pipe>
    <rasterrenderer type="multibandcolor" redBand="{red_band}" greenBand="{green_band}" blueBand="{blue_band}" alphaBand="-1" opacity="1">
      <rasterTransparency/>
      <redContrastEnhancement>
        <minValue>0.01</minValue>
        <maxValue>0.30</maxValue>
        <algorithm>StretchToMinimumMaximum</algorithm>
      </redContrastEnhancement>
      <greenContrastEnhancement>
        <minValue>0.01</minValue>
        <maxValue>0.30</maxValue>
        <algorithm>StretchToMinimumMaximum</algorithm>
      </greenContrastEnhancement>
      <blueContrastEnhancement>
        <minValue>0.01</minValue>
        <maxValue>0.30</maxValue>
        <algorithm>StretchToMinimumMaximum</algorithm>
      </blueContrastEnhancement>
    </rasterrenderer>
  </pipe>
</qgis>
"""
    qml_path.write_text(qml, encoding="utf-8")


def _preprocess_sentinel2(
    safe_path: Path,
    out_root: Path,
    clean_name: str,
    aoi: AoiExtent | None,
    clip_to_aoi: bool,
    mask_clouds: bool,
    progress_cb: ProgressCallback | None,
    cancel_check: CancelCheck | None,
) -> list[Path]:
    entries, gdal_path, read_bytes = _list_safe_entries(safe_path)
    mtd_entry = next((e for e in entries if e.lower().endswith(("mtd_msil2a.xml", "mtd_msil1c.xml"))), None)
    is_l2a = (mtd_entry is not None and "msil2a" in mtd_entry.lower()) or ("MSIL2A" in clean_name.upper())

    quant = 10000.0
    offsets: dict[str, float] = {}
    if mtd_entry is not None:
        quant, offsets = parse_s2_metadata(read_bytes(mtd_entry))

    band_entries: list[tuple[str, str, int, str]] = []
    for bname, desc, cinterp in _S2_STACK_BANDS:
        entry = _find_s2_band_entry(entries, bname, is_l2a)
        if entry is not None:
            band_entries.append((bname, desc, cinterp, entry))

    if not band_entries:
        raise RuntimeError(f"No Sentinel-2 JP2 bands found inside '{safe_path.name}'.")

    ref_entry = next((b[3] for b in band_entries if b[0] in {"B02", "B03", "B04", "B08"}), band_entries[0][3])
    scl_entry = _find_s2_band_entry(entries, "SCL", is_l2a=True) if (is_l2a and mask_clouds) else None

    ard_dir = out_root / f"{clean_name}_ARD"
    bands_dir = ard_dir / "bands"
    ard_dir.mkdir(parents=True, exist_ok=True)

    with gdal_exceptions():
        ref_ds = gdal.Open(gdal_path(ref_entry), gdal.GA_ReadOnly)
        if ref_ds is None:
            raise RuntimeError(f"GDAL could not open Sentinel-2 band '{ref_entry}'.")
        proj_wkt = ref_ds.GetProjection()
        sub_gt, out_cols, out_rows, bounds, poly_mask = _compute_s2_target_grid(ref_ds, aoi, clip_to_aoi)
        ref_ds = None

        scl_invalid = np.zeros((out_rows, out_cols), dtype=bool)
        if scl_entry is not None:
            scl_opts = gdal.WarpOptions(
                format="MEM",
                dstSRS=proj_wkt,
                outputBounds=bounds,
                width=out_cols,
                height=out_rows,
                resampleAlg=gdal.GRA_NearestNeighbour,
            )
            scl_ds = gdal.Warp("", gdal_path(scl_entry), options=scl_opts)
            if scl_ds is not None:
                scl_arr = scl_ds.GetRasterBand(1).ReadAsArray()
                scl_ds = None
                scl_invalid = np.isin(scl_arr, _S2_SCL_MASK_CLASSES)

        prod_tag = "SR" if is_l2a else "TOA"
        created_bands: list[Path] = []
        vrt_meta: list[tuple[str, int]] = []
        total_b = len(band_entries)

        for idx, (bname, desc, cinterp, entry) in enumerate(band_entries):
            if cancel_check and cancel_check():
                raise InterruptedError("Sentinel-2 preprocessing canceled by user.")

            w_opts = gdal.WarpOptions(
                format="MEM",
                dstSRS=proj_wkt,
                outputBounds=bounds,
                width=out_cols,
                height=out_rows,
                resampleAlg=gdal.GRA_Bilinear,
                srcNodata=0,
                dstNodata=0,
            )
            b_ds = gdal.Warp("", gdal_path(entry), options=w_opts)
            if b_ds is None:
                raise RuntimeError(f"GDAL Warp failed for Sentinel-2 band '{entry}'.")
            dn = b_ds.GetRasterBand(1).ReadAsArray().astype(np.float32)
            b_ds = None

            valid = (dn > 0.0) & (~scl_invalid)
            if poly_mask is not None:
                valid &= poly_mask

            add_off = offsets.get(bname, 0.0)
            refl = np.clip((dn + add_off) / quant, 0.0, 1.0)
            out_arr = np.where(valid, refl, NODATA_OUT).astype(np.float32)

            short_tag = re.sub(r"[^A-Za-z0-9]+", "_", desc.split("(")[0]).strip("_")
            out_tif = bands_dir / f"{clean_name}_{prod_tag}_{short_tag}_10m.tif"
            _write_float_geotiff(out_tif, out_arr, sub_gt, proj_wkt, desc)
            created_bands.append(out_tif)
            vrt_meta.append((desc, cinterp))

            if progress_cb:
                progress_cb(((idx + 1) / (total_b + 1)) * 100.0, f"Calibrated {bname} (10m)")

        vrt_path = ard_dir / f"{clean_name}_ARD_{prod_tag}.vrt"
        vrt_opts = gdal.BuildVRTOptions(separate=True, srcNodata=NODATA_OUT, VRTNodata=NODATA_OUT)
        vrt_ds = gdal.BuildVRT(str(vrt_path), [str(p) for p in created_bands], options=vrt_opts)
        if vrt_ds is None:
            raise RuntimeError(f"GDAL BuildVRT failed for '{vrt_path.name}'.")
        for b_idx, (desc, cinterp) in enumerate(vrt_meta, start=1):
            rb = vrt_ds.GetRasterBand(b_idx)
            rb.SetDescription(desc)
            rb.SetNoDataValue(NODATA_OUT)
            if cinterp != gdal.GCI_Undefined:
                rb.SetColorInterpretation(cinterp)
        vrt_ds.FlushCache()
        vrt_ds = None

        keys = [b[0] for b in band_entries]
        if {"B04", "B03", "B02"} <= set(keys):
            _write_rgb_qml(
                vrt_path.with_suffix(".qml"),
                red_band=keys.index("B04") + 1,
                green_band=keys.index("B03") + 1,
                blue_band=keys.index("B02") + 1,
            )

        if progress_cb:
            progress_cb(100.0, f"ARD ready: {vrt_path.name}")
        return [vrt_path, *created_bands]


def _parse_s1_sigma0_lut(xml_bytes: bytes) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Parses (lines, pixels, sigmaNought_grid) from a Sentinel-1 calibration-*.xml file."""
    root = ET.fromstring(xml_bytes)
    lines: list[int] = []
    pixels_ref: np.ndarray | None = None
    rows: list[np.ndarray] = []

    for vec in root.iter():
        if _local_tag(vec.tag) != "calibrationVector":
            continue
        line_val: int | None = None
        px_arr: np.ndarray | None = None
        sig_arr: np.ndarray | None = None
        for child in vec:
            ctag = _local_tag(child.tag)
            txt = (child.text or "").strip()
            if ctag == "line" and txt:
                line_val = int(float(txt))
            elif ctag == "pixel" and txt:
                px_arr = np.fromstring(txt, sep=" ", dtype=np.float64)
            elif ctag == "sigmaNought" and txt:
                sig_arr = np.fromstring(txt, sep=" ", dtype=np.float64)
        if line_val is not None and px_arr is not None and sig_arr is not None and px_arr.size == sig_arr.size:
            if pixels_ref is None:
                pixels_ref = px_arr
            elif px_arr.size != pixels_ref.size or not np.allclose(px_arr, pixels_ref):
                sig_arr = np.interp(pixels_ref, px_arr, sig_arr)
            lines.append(line_val)
            rows.append(sig_arr)

    if not lines or pixels_ref is None:
        raise RuntimeError("Sentinel-1 calibration XML does not contain sigmaNought LUT vectors.")

    order = np.argsort(lines)
    return np.asarray(lines, dtype=np.float64)[order], pixels_ref, np.vstack(rows)[order, :]


def _eval_lut_chunk(
    lut_lines: np.ndarray,
    lut_pixels: np.ndarray,
    lut_grid: np.ndarray,
    r0: int,
    r1: int,
    c0: int,
    c1: int,
) -> np.ndarray:
    """Bilinearly evaluates the Sentinel-1 sigmaNought LUT over [r0:r1, c0:c1]."""
    c_coords = np.arange(c0, c1, dtype=np.float64)
    r_coords = np.arange(r0, r1, dtype=np.float64)

    k_lo = max(0, int(np.searchsorted(lut_lines, r0, side="right")) - 1)
    k_hi = min(len(lut_lines) - 1, int(np.searchsorted(lut_lines, r1 - 1, side="left")))
    sub_lines = lut_lines[k_lo : k_hi + 1]
    horiz = np.vstack([np.interp(c_coords, lut_pixels, lut_grid[k]) for k in range(k_lo, k_hi + 1)])

    if sub_lines.size == 1:
        return np.repeat(horiz, r1 - r0, axis=0).astype(np.float32)

    idx_hi = np.clip(np.searchsorted(sub_lines, r_coords, side="right"), 1, sub_lines.size - 1)
    idx_lo = idx_hi - 1
    denom = np.maximum(1.0, sub_lines[idx_hi] - sub_lines[idx_lo])
    w = ((r_coords - sub_lines[idx_lo]) / denom)[:, None]
    return ((1.0 - w) * horiz[idx_lo] + w * horiz[idx_hi]).astype(np.float32)


def _lee_filter_3x3(power: np.ndarray, valid: np.ndarray, enl: float = 4.4) -> np.ndarray:
    """Applies a 3x3 Enhanced Lee speckle filter in linear backscatter intensity space."""
    p_clean = np.where(valid, power, 0.0).astype(np.float64)
    v_f = valid.astype(np.float64)

    p_pad = np.pad(p_clean, 1, mode="edge")
    v_pad = np.pad(v_f, 1, mode="constant", constant_values=0.0)
    rows, cols = power.shape

    sum_p = np.zeros((rows, cols), dtype=np.float64)
    sum_p2 = np.zeros((rows, cols), dtype=np.float64)
    cnt = np.zeros((rows, cols), dtype=np.float64)

    for dr in (-1, 0, 1):
        for dc in (-1, 0, 1):
            sl_p = p_pad[1 + dr : rows + 1 + dr, 1 + dc : cols + 1 + dc]
            sl_v = v_pad[1 + dr : rows + 1 + dr, 1 + dc : cols + 1 + dc]
            sum_p += sl_p
            sum_p2 += sl_p * sl_p
            cnt += sl_v

    safe_cnt = np.maximum(cnt, 1.0)
    mean_p = sum_p / safe_cnt
    var_p = np.maximum(0.0, (sum_p2 / safe_cnt) - (mean_p * mean_p))
    cv2 = var_p / np.maximum(mean_p * mean_p, 1e-12)
    cu2 = 1.0 / max(1.0, enl)
    weight = np.clip(1.0 - (cu2 / np.maximum(cv2, 1e-12)), 0.0, 1.0)
    return np.where(valid, mean_p + weight * (p_clean - mean_p), 0.0).astype(np.float32)


def _utm_epsg_from_lonlat(lon: float, lat: float) -> int:
    zone = max(1, min(60, int(math.floor((lon + 180.0) / 6.0)) + 1))
    return (32600 + zone) if lat >= 0.0 else (32700 + zone)


def _write_s1_qml(qml_path: Path, n_bands: int) -> None:
    if n_bands >= 2:
        renderer = """    <rasterrenderer type="multibandcolor" redBand="1" greenBand="2" blueBand="1" alphaBand="-1" opacity="1">
      <rasterTransparency/>
      <redContrastEnhancement><minValue>-25.0</minValue><maxValue>0.0</maxValue><algorithm>StretchToMinimumMaximum</algorithm></redContrastEnhancement>
      <greenContrastEnhancement><minValue>-30.0</minValue><maxValue>-5.0</maxValue><algorithm>StretchToMinimumMaximum</algorithm></greenContrastEnhancement>
      <blueContrastEnhancement><minValue>-25.0</minValue><maxValue>0.0</maxValue><algorithm>StretchToMinimumMaximum</algorithm></blueContrastEnhancement>
    </rasterrenderer>"""
    else:
        renderer = """    <rasterrenderer type="singlebandgray" grayBand="1" gradient="BlackToWhite" opacity="1">
      <contrastEnhancement><minValue>-25.0</minValue><maxValue>0.0</maxValue><algorithm>StretchToMinimumMaximum</algorithm></contrastEnhancement>
    </rasterrenderer>"""
    qml_path.write_text(
        f"<!DOCTYPE qgis PUBLIC 'http://mrcc.com/qgis.dtd' 'SYSTEM'>\n"
        f"<qgis styleCategories=\"Symbology\" version=\"3.44.0\">\n  <pipe>\n{renderer}\n  </pipe>\n</qgis>\n",
        encoding="utf-8",
    )


def _preprocess_sentinel1_grd(
    safe_path: Path,
    out_root: Path,
    clean_name: str,
    aoi: AoiExtent | None,
    clip_to_aoi: bool,
    speckle_filter: bool,
    progress_cb: ProgressCallback | None,
    cancel_check: CancelCheck | None,
) -> list[Path]:
    if "SLC" in clean_name.upper():
        raise RuntimeError(
            f"Sentinel-1 SLC product '{clean_name}' contains complex bursts requiring SNAP; select GRD for direct QGIS ARD."
        )

    entries, gdal_path, read_bytes = _list_safe_entries(safe_path)
    meas_tiffs = sorted(e for e in entries if "/measurement/" in e.lower() and e.lower().endswith((".tiff", ".tif")))
    cal_xmls = [e for e in entries if "/annotation/calibration/calibration-" in e.lower() and e.lower().endswith(".xml")]
    if not meas_tiffs:
        raise RuntimeError(f"No Sentinel-1 measurement TIFFs found in '{safe_path.name}'.")

    ard_dir = out_root / f"{clean_name}_ARD"
    bands_dir = ard_dir / "bands"
    ard_dir.mkdir(parents=True, exist_ok=True)

    with gdal_exceptions():
        created_pols: list[Path] = []
        pol_labels: list[str] = []

        for idx, meas_entry in enumerate(meas_tiffs):
            if cancel_check and cancel_check():
                raise InterruptedError("Sentinel-1 preprocessing canceled by user.")

            m_pol = re.search(r"-(vv|vh|hh|hv)-", Path(meas_entry).name, flags=re.IGNORECASE)
            pol = m_pol.group(1).upper() if m_pol else f"POL{idx + 1}"

            cal_entry = next(
                (c for c in cal_xmls if f"-{pol.lower()}-" in Path(c).name.lower()),
                None,
            )
            lut_data = _parse_s1_sigma0_lut(read_bytes(cal_entry)) if cal_entry else None

            src_ds = gdal.Open(gdal_path(meas_entry), gdal.GA_ReadOnly)
            if src_ds is None:
                raise RuntimeError(f"GDAL failed to open Sentinel-1 TIFF '{meas_entry}'.")

            gcps = src_ds.GetGCPs()
            gcp_proj = src_ds.GetGCPProjection()
            full_cols, full_rows = src_ds.RasterXSize, src_ds.RasterYSize

            if not gcps:
                src_ds = None
                raise RuntimeError(f"Sentinel-1 TIFF '{meas_entry}' has no GCPs for geocoding.")

            px0, ln0, px1, ln1 = 0, 0, full_cols, full_rows
            if aoi is not None and clip_to_aoi:
                pad_deg = 0.35
                near_gcps = [
                    g for g in gcps
                    if (aoi.min_lon - pad_deg) <= g.GCPX <= (aoi.max_lon + pad_deg)
                    and (aoi.min_lat - pad_deg) <= g.GCPY <= (aoi.max_lat + pad_deg)
                ]
                if len(near_gcps) >= 6:
                    px0 = max(0, int(math.floor(min(g.GCPPixel for g in near_gcps))) - 250)
                    px1 = min(full_cols, int(math.ceil(max(g.GCPPixel for g in near_gcps))) + 250)
                    ln0 = max(0, int(math.floor(min(g.GCPLine for g in near_gcps))) - 250)
                    ln1 = min(full_rows, int(math.ceil(max(g.GCPLine for g in near_gcps))) + 250)

            win_w = px1 - px0
            win_h = ln1 - ln0

            tmp_cal = ard_dir / f"_tmp_{pol}_cal.tif"
            gtiff_drv = gdal.GetDriverByName("GTiff")
            tmp_ds = gtiff_drv.Create(
                str(tmp_cal), win_w, win_h, 1, gdal.GDT_Float32, options=["COMPRESS=DEFLATE", "TILED=YES"]
            )
            shifted_gcps = [
                gdal.GCP(g.GCPX, g.GCPY, g.GCPZ, g.GCPPixel - px0, g.GCPLine - ln0, g.Info, g.Id)
                for g in gcps
                if (px0 - 500) <= g.GCPPixel <= (px1 + 500) and (ln0 - 500) <= g.GCPLine <= (ln1 + 500)
            ]
            if len(shifted_gcps) < 6:
                shifted_gcps = [
                    gdal.GCP(g.GCPX, g.GCPY, g.GCPZ, g.GCPPixel - px0, g.GCPLine - ln0, g.Info, g.Id)
                    for g in gcps
                ]
            tmp_ds.SetGCPs(shifted_gcps, gcp_proj)
            tmp_band = tmp_ds.GetRasterBand(1)
            tmp_band.SetNoDataValue(NODATA_OUT)

            src_band = src_ds.GetRasterBand(1)
            chunk_rows = 2048
            for r_off in range(0, win_h, chunk_rows):
                if cancel_check and cancel_check():
                    raise InterruptedError("Sentinel-1 calibration canceled by user.")
                cur_h = min(chunk_rows, win_h - r_off)
                dn = src_band.ReadAsArray(px0, ln0 + r_off, win_w, cur_h).astype(np.float32)
                valid = dn > 0.0
                if lut_data is not None:
                    lut_lines, lut_px, lut_grid = lut_data
                    sig_lut = _eval_lut_chunk(
                        lut_lines, lut_px, lut_grid, ln0 + r_off, ln0 + r_off + cur_h, px0, px1
                    )
                    power = np.where(valid, (dn * dn) / np.maximum(sig_lut * sig_lut, 1e-12), 0.0)
                else:
                    power = np.where(valid, dn * dn, 0.0)

                if speckle_filter:
                    power = _lee_filter_3x3(power, valid)

                db = np.where(valid, 10.0 * np.log10(np.maximum(power, 1e-6)), NODATA_OUT).astype(np.float32)
                tmp_band.WriteArray(db, 0, r_off)

            tmp_band.FlushCache()
            tmp_ds = None
            src_ds = None

            if aoi is not None:
                c_lon = 0.5 * (aoi.min_lon + aoi.max_lon)
                c_lat = 0.5 * (aoi.min_lat + aoi.max_lat)
            else:
                c_lon = float(np.mean([g.GCPX for g in gcps]))
                c_lat = float(np.mean([g.GCPY for g in gcps]))
            utm_epsg = _utm_epsg_from_lonlat(c_lon, c_lat)

            utm_srs = osr.SpatialReference()
            utm_srs.ImportFromEPSG(utm_epsg)
            utm_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)

            output_bounds = None
            cutline_path = None
            if aoi is not None and clip_to_aoi:
                wgs_srs = osr.SpatialReference()
                wgs_srs.ImportFromEPSG(4326)
                wgs_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
                poly_wkt = aoi.exact_wkt_polygon.strip() or aoi.wkt_polygon
                aoi_g = ogr.CreateGeometryFromWkt(poly_wkt)
                if aoi_g is not None:
                    aoi_g.Transform(osr.CoordinateTransformation(wgs_srs, utm_srs))
                    gx0, gx1, gy0, gy1 = aoi_g.GetEnvelope()
                    output_bounds = (gx0, gy0, gx1, gy1)
                    cutline_path = f"/vsimem/s1_aoi_{pol}.geojson"
                    mem_vec = ogr.GetDriverByName("GeoJSON").CreateDataSource(cutline_path)
                    lyr = mem_vec.CreateLayer("aoi", utm_srs, ogr.wkbPolygon)
                    feat = ogr.Feature(lyr.GetLayerDefn())
                    feat.SetGeometry(aoi_g)
                    lyr.CreateFeature(feat)
                    mem_vec = None

            out_tif = bands_dir / f"{clean_name}_Sigma0_{pol}_dB.tif"
            out_tif.parent.mkdir(parents=True, exist_ok=True)
            warp_kwargs: dict[str, object] = {
                "format": "GTiff",
                "dstSRS": f"EPSG:{utm_epsg}",
                "xRes": 10.0,
                "yRes": 10.0,
                "tps": True,
                "resampleAlg": gdal.GRA_Bilinear,
                "srcNodata": NODATA_OUT,
                "dstNodata": NODATA_OUT,
                "creationOptions": ["COMPRESS=DEFLATE", "PREDICTOR=2", "TILED=YES"],
            }
            if output_bounds is not None:
                warp_kwargs["outputBounds"] = output_bounds
                warp_kwargs["targetAlignedPixels"] = True
            if cutline_path is not None:
                warp_kwargs["cutlineDSName"] = cutline_path
                warp_kwargs["cropToCutline"] = True

            try:
                warped = gdal.Warp(str(out_tif), str(tmp_cal), options=gdal.WarpOptions(**warp_kwargs))
                if warped is None:
                    raise RuntimeError(f"GDAL TPS geocoding failed for Sentinel-1 {pol}.")
                warped.GetRasterBand(1).SetDescription(f"Sigma0 {pol} (dB)")
                warped.FlushCache()
                warped = None
            finally:
                tmp_cal.unlink(missing_ok=True)
                if cutline_path is not None:
                    gdal.Unlink(cutline_path)

            created_pols.append(out_tif)
            pol_labels.append(f"Sigma0 {pol} (dB)")
            if progress_cb:
                progress_cb(((idx + 1) / (len(meas_tiffs) + 1)) * 100.0, f"Geocoded & calibrated {pol} (dB)")

        vrt_path = ard_dir / f"{clean_name}_ARD_Sigma0_dB.vrt"
        vrt_opts = gdal.BuildVRTOptions(separate=True, srcNodata=NODATA_OUT, VRTNodata=NODATA_OUT)
        vrt_ds = gdal.BuildVRT(str(vrt_path), [str(p) for p in created_pols], options=vrt_opts)
        if vrt_ds is None:
            raise RuntimeError(f"GDAL BuildVRT failed for '{vrt_path.name}'.")
        for b_idx, desc in enumerate(pol_labels, start=1):
            rb = vrt_ds.GetRasterBand(b_idx)
            rb.SetDescription(desc)
            rb.SetNoDataValue(NODATA_OUT)
        vrt_ds.FlushCache()
        vrt_ds = None

        _write_s1_qml(vrt_path.with_suffix(".qml"), len(created_pols))
        if progress_cb:
            progress_cb(100.0, f"ARD ready: {vrt_path.name}")
        return [vrt_path, *created_pols]


def preprocess_sentinel_product(
    downloaded_path: str | Path,
    output_dir: str | Path,
    product_title: str = "",
    aoi: AoiExtent | None = None,
    clip_to_aoi: bool = True,
    mask_clouds: bool = True,
    speckle_filter: bool = False,
    keep_zip: bool = True,
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> list[Path]:
    """
    Dispatches Sentinel-2 (L2A/L1C) or Sentinel-1 (GRD) products into Analysis-Ready Data (ARD).
    Deletes the raw .SAFE.zip only when `keep_zip=False` and ARD creation succeeded.
    """
    src = Path(downloaded_path)
    out_root = Path(output_dir)
    clean_name = re.sub(r"(\.SAFE)?\.zip$", "", product_title or src.name, flags=re.IGNORECASE)
    clean_name = re.sub(r"\.SAFE$", "", clean_name, flags=re.IGNORECASE)

    is_s1 = clean_name.upper().startswith("S1")
    if is_s1:
        outputs = _preprocess_sentinel1_grd(
            safe_path=src,
            out_root=out_root,
            clean_name=clean_name,
            aoi=aoi,
            clip_to_aoi=clip_to_aoi,
            speckle_filter=speckle_filter,
            progress_cb=progress_cb,
            cancel_check=cancel_check,
        )
    else:
        outputs = _preprocess_sentinel2(
            safe_path=src,
            out_root=out_root,
            clean_name=clean_name,
            aoi=aoi,
            clip_to_aoi=clip_to_aoi,
            mask_clouds=mask_clouds,
            progress_cb=progress_cb,
            cancel_check=cancel_check,
        )

    if not keep_zip and src.is_file() and src.suffix.lower() == ".zip":
        src.unlink(missing_ok=True)

    return outputs
