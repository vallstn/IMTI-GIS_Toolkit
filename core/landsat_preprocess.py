"""Landsat Collection 2 (Level-2 SR/ST & Level-1 TOA) Analysis-Ready Data (ARD) preprocessor.

Produces:
  * Individual calibrated Float32 GeoTIFF bands (Surface/TOA Reflectance 0..1, Thermal deg C)
  * Multi-band VRT stack (<scene>_ARD_SR.vrt or _ARD_TOA.vrt) with band descriptions
  * Companion QGIS .qml styles for instant True-Color RGB and Thermal rendering
"""

from __future__ import annotations

import math
import re
import shutil
import tarfile
from pathlib import Path
from typing import Callable

import numpy as np
from osgeo import gdal, ogr, osr

from .aoi_utils import AoiExtent
from .gdal_utils import gdal_exceptions, ogr_memory_driver

ProgressCallback = Callable[[float, str], None]
CancelCheck = Callable[[], bool]

NODATA_OUT = -9999.0
_EXTRACT_SUFFIXES = {".tif", ".tiff", ".txt", ".xml", ".json"}

# Ordered optical bands by sensor family: (band_key, label, color_interp)
_OLI_BANDS = [
    ("B1", "B1 - Coastal/Aerosol (0.44 um)", gdal.GCI_Undefined),
    ("B2", "B2 - Blue (0.48 um)", gdal.GCI_BlueBand),
    ("B3", "B3 - Green (0.56 um)", gdal.GCI_GreenBand),
    ("B4", "B4 - Red (0.65 um)", gdal.GCI_RedBand),
    ("B5", "B5 - NIR (0.86 um)", gdal.GCI_Undefined),
    ("B6", "B6 - SWIR1 (1.61 um)", gdal.GCI_Undefined),
    ("B7", "B7 - SWIR2 (2.20 um)", gdal.GCI_Undefined),
]

_TM_ETM_BANDS = [
    ("B1", "B1 - Blue (0.48 um)", gdal.GCI_BlueBand),
    ("B2", "B2 - Green (0.56 um)", gdal.GCI_GreenBand),
    ("B3", "B3 - Red (0.66 um)", gdal.GCI_RedBand),
    ("B4", "B4 - NIR (0.83 um)", gdal.GCI_Undefined),
    ("B5", "B5 - SWIR1 (1.65 um)", gdal.GCI_Undefined),
    ("B7", "B7 - SWIR2 (2.22 um)", gdal.GCI_Undefined),
]


def extract_landsat_tar(tar_path: str | Path, dest_dir: str | Path, keep_tar: bool = True) -> Path:
    """Safely extracts Landsat GeoTIFF and metadata files from a .tar / .tar.gz archive."""
    tar_p = Path(tar_path)
    out_dir = Path(dest_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    extracted = 0
    with tarfile.open(tar_p, "r:*") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            name = Path(member.name.replace("\\", "/")).name
            if not name or Path(name).suffix.lower() not in _EXTRACT_SUFFIXES:
                continue
            target = out_dir / name
            tmp = target.with_name(target.name + ".part")
            src_f = tf.extractfile(member)
            if src_f is None:
                continue
            with src_f, open(tmp, "wb") as dst_f:
                shutil.copyfileobj(src_f, dst_f, length=1024 * 1024)
            tmp.replace(target)
            extracted += 1

    if extracted == 0:
        raise RuntimeError(f"No GeoTIFF or metadata files found inside '{tar_p.name}'.")
    if not keep_tar:
        tar_p.unlink(missing_ok=True)
    return out_dir


def parse_landsat_mtl(mtl_path: Path | None) -> dict[str, str]:
    """Parses key = value entries from a Landsat *_MTL.txt file."""
    meta: dict[str, str] = {}
    if mtl_path is None or not mtl_path.is_file():
        return meta
    text = mtl_path.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip().upper()
        val = v.strip().strip('"').strip("'")
        if key not in {"GROUP", "END_GROUP"}:
            meta[key] = val
    return meta


def _find_band_file(scene_dir: Path, patterns: tuple[str, ...]) -> Path | None:
    files = [p for p in scene_dir.iterdir() if p.is_file() and p.suffix.lower() in {".tif", ".tiff"}]
    for pat in patterns:
        rx = re.compile(pat, re.IGNORECASE)
        for f in sorted(files):
            if rx.search(f.name):
                return f
    return None


def _compute_target_grid(
    ref_ds: gdal.Dataset,
    aoi: AoiExtent | None,
    clip_to_aoi: bool,
) -> tuple[tuple[float, float, float, float, float, float], int, int, tuple[float, float, float, float], np.ndarray | None]:
    """Computes pixel-aligned UTM bounds and an optional rasterized AOI polygon mask."""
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
        bounds = (full_minx, full_miny, full_maxx, full_maxy)
        return gt, full_cols, full_rows, bounds, None

    src_srs = osr.SpatialReference()
    src_srs.ImportFromEPSG(4326)
    src_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)

    dst_srs = osr.SpatialReference()
    dst_srs.ImportFromWkt(ref_ds.GetProjection())
    dst_srs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)

    poly_wkt = aoi.exact_wkt_polygon.strip() or aoi.wkt_polygon
    aoi_geom = ogr.CreateGeometryFromWkt(poly_wkt)
    if aoi_geom is None:
        bounds = (full_minx, full_miny, full_maxx, full_maxy)
        return gt, full_cols, full_rows, bounds, None

    if not src_srs.IsSame(dst_srs):
        ct = osr.CoordinateTransformation(src_srs, dst_srs)
        aoi_geom.Transform(ct)

    gx0, gx1, gy0, gy1 = aoi_geom.GetEnvelope()
    c_min = max(0, int(math.floor((gx0 - full_minx) / px_w)))
    c_max = min(full_cols, int(math.ceil((gx1 - full_minx) / px_w)))
    r_min = max(0, int(math.floor((full_maxy - gy1) / px_h)))
    r_max = min(full_rows, int(math.ceil((full_maxy - gy0) / px_h)))

    out_cols = c_max - c_min
    out_rows = r_max - r_min
    if out_cols <= 0 or out_rows <= 0:
        bounds = (full_minx, full_miny, full_maxx, full_maxy)
        return gt, full_cols, full_rows, bounds, None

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


def _warp_to_grid(
    src_path: Path,
    dst_proj_wkt: str,
    bounds: tuple[float, float, float, float],
    width: int,
    height: int,
    resample_alg: int,
    dtype: np.dtype,
) -> np.ndarray:
    opts = gdal.WarpOptions(
        format="MEM",
        dstSRS=dst_proj_wkt,
        outputBounds=bounds,
        width=width,
        height=height,
        resampleAlg=resample_alg,
    )
    ds = gdal.Warp("", str(src_path), options=opts)
    if ds is None:
        raise RuntimeError(f"GDAL failed to read/warp Landsat band: {src_path.name}")
    arr = ds.GetRasterBand(1).ReadAsArray().astype(dtype)
    ds = None
    return arr


def _write_band_geotiff(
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


def _write_rgb_qml(qml_path: Path, red_band: int, green_band: int, blue_band: int, min_val: float = 0.01, max_val: float = 0.30) -> None:
    qml = f"""<!DOCTYPE qgis PUBLIC 'http://mrcc.com/qgis.dtd' 'SYSTEM'>
<qgis styleCategories="Symbology" version="3.44.0">
  <pipe>
    <rasterrenderer type="multibandcolor" redBand="{red_band}" greenBand="{green_band}" blueBand="{blue_band}" alphaBand="-1" opacity="1">
      <rasterTransparency/>
      <redContrastEnhancement>
        <minValue>{min_val}</minValue>
        <maxValue>{max_val}</maxValue>
        <algorithm>StretchToMinimumMaximum</algorithm>
      </redContrastEnhancement>
      <greenContrastEnhancement>
        <minValue>{min_val}</minValue>
        <maxValue>{max_val}</maxValue>
        <algorithm>StretchToMinimumMaximum</algorithm>
      </greenContrastEnhancement>
      <blueContrastEnhancement>
        <minValue>{min_val}</minValue>
        <maxValue>{max_val}</maxValue>
        <algorithm>StretchToMinimumMaximum</algorithm>
      </blueContrastEnhancement>
    </rasterrenderer>
  </pipe>
</qgis>
"""
    qml_path.write_text(qml, encoding="utf-8")


def _write_thermal_qml(qml_path: Path, min_c: float = 15.0, max_c: float = 45.0) -> None:
    qml = f"""<!DOCTYPE qgis PUBLIC 'http://mrcc.com/qgis.dtd' 'SYSTEM'>
<qgis styleCategories="Symbology" version="3.44.0">
  <pipe>
    <rasterrenderer type="singlebandpseudocolor" band="1" classificationMin="{min_c}" classificationMax="{max_c}" opacity="1">
      <rastershader>
        <colorrampshader colorRampType="INTERPOLATED" classificationMode="1" clip="0">
          <item alpha="255" value="{min_c}" label="{min_c:.0f} °C" color="#2b83ba"/>
          <item alpha="255" value="{(min_c + max_c) * 0.5:.1f}" label="{(min_c + max_c) * 0.5:.0f} °C" color="#ffffbf"/>
          <item alpha="255" value="{max_c}" label="{max_c:.0f} °C" color="#d7191c"/>
        </colorrampshader>
      </rastershader>
    </rasterrenderer>
  </pipe>
</qgis>
"""
    qml_path.write_text(qml, encoding="utf-8")


def preprocess_landsat_scene(
    downloaded_path: str | Path,
    output_dir: str | Path,
    scene_title: str = "",
    aoi: AoiExtent | None = None,
    clip_to_aoi: bool = True,
    mask_clouds: bool = True,
    keep_raw: bool = True,
    progress_cb: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> list[Path]:
    """
    Converts a downloaded Landsat Collection 2 archive (.tar/.tar.gz) or STAC band folder
    into Analysis-Ready Data (ARD):
      1. Extracts archive (if .tar/.tar.gz).
      2. Scales optical bands to physical reflectance (SR or TOA with sun elevation correction).
      3. Scales thermal band (ST_B10 / ST_B6 / B10) to Surface / Brightness Temp (°C).
      4. Masks fill, clouds, dilated clouds, cirrus, and cloud shadows via QA_PIXEL to NoData.
      5. Clips to AOI (if requested) and writes individual Float32 GeoTIFFs + multi-band VRT stack + QML.

    Returns the list of created ARD paths (stack .vrt first, then thermal .tif if present, then band .tifs).
    """
    if cancel_check and cancel_check():
        raise InterruptedError("Landsat preprocessing canceled by user.")

    src = Path(downloaded_path)
    out_root = Path(output_dir)
    clean_name = re.sub(r"\.(tar\.gz|tgz|tar)$", "", scene_title or src.name, flags=re.IGNORECASE)
    ard_dir = out_root / f"{clean_name}_ARD"
    bands_dir = ard_dir / "bands"
    ard_dir.mkdir(parents=True, exist_ok=True)

    raw_dir_created = False
    if src.is_file() and src.name.lower().endswith((".tar", ".tar.gz", ".tgz")):
        if progress_cb:
            progress_cb(5.0, f"Extracting {src.name}...")
        raw_dir = ard_dir / "raw"
        extract_landsat_tar(src, raw_dir, keep_tar=keep_raw)
        raw_dir_created = True
    elif src.is_dir():
        raw_dir = src
    else:
        raise ValueError(f"Unsupported Landsat input path: {src}")

    try:
        mtl_file = next(raw_dir.glob("*_MTL.txt"), None)
        mtl = parse_landsat_mtl(mtl_file)

        proc_level = mtl.get("PROCESSING_LEVEL", "").upper()
        spacecraft = mtl.get("SPACECRAFT_ID", "").upper()
        is_l2 = proc_level.startswith("L2") or any(raw_dir.glob("*_SR_B*.TIF")) or any(raw_dir.glob("*_SR_B*.tif"))
        is_tm_etm = any(tag in spacecraft for tag in ("LANDSAT_4", "LANDSAT_5", "LANDSAT_7")) or (
            "_LT04_" in clean_name or "_LT05_" in clean_name or "_LE07_" in clean_name
        )

        band_specs = _TM_ETM_BANDS if is_tm_etm else _OLI_BANDS
        band_files: list[tuple[str, str, int, Path]] = []
        for bkey, desc, cinterp in band_specs:
            if is_l2:
                pats = (rf"_SR_{bkey}\.tif$", rf"_{bkey}\.tif$")
            else:
                pats = (rf"_{bkey}\.tif$",)
            bf = _find_band_file(raw_dir, pats)
            if bf is not None:
                band_files.append((bkey, desc, cinterp, bf))

        if not band_files:
            raise RuntimeError(f"No optical Landsat GeoTIFF bands found in '{raw_dir}'.")

        qa_file = _find_band_file(raw_dir, (r"_QA_PIXEL\.tif$", r"_BQA\.tif$"))
        st_patterns = (r"_ST_B6\.tif$", r"_B6(_VCID_1)?\.tif$") if is_tm_etm else (r"_ST_B10\.tif$", r"_B10\.tif$")
        st_file = _find_band_file(raw_dir, st_patterns)

        with gdal_exceptions():
            ref_ds = gdal.Open(str(band_files[0][3]), gdal.GA_ReadOnly)
            if ref_ds is None:
                raise RuntimeError(f"Could not open reference band {band_files[0][3].name}")
            proj_wkt = ref_ds.GetProjection()
            sub_gt, out_cols, out_rows, bounds, poly_mask = _compute_target_grid(ref_ds, aoi, clip_to_aoi)
            ref_ds = None

            qa_invalid = np.zeros((out_rows, out_cols), dtype=bool)
            if qa_file is not None:
                qa_arr = _warp_to_grid(qa_file, proj_wkt, bounds, out_cols, out_rows, gdal.GRA_NearestNeighbour, np.uint16)
                mask_bits = 31 if mask_clouds else 1
                qa_invalid = (qa_arr & mask_bits) != 0

            sun_elev = float(mtl.get("SUN_ELEVATION", "45.0") or "45.0")
            sin_sun = max(0.05, math.sin(math.radians(sun_elev)))

            created_bands: list[Path] = []
            vrt_meta: list[tuple[str, int]] = []
            total_steps = len(band_files) + (1 if st_file is not None else 0)

            for idx, (bkey, desc, cinterp, bpath) in enumerate(band_files):
                if cancel_check and cancel_check():
                    raise InterruptedError("Landsat preprocessing canceled by user.")

                dn = _warp_to_grid(bpath, proj_wkt, bounds, out_cols, out_rows, gdal.GRA_NearestNeighbour, np.float32)
                valid = (dn > 0.0) & (~qa_invalid)
                if poly_mask is not None:
                    valid &= poly_mask

                bnum = bkey.lstrip("B")
                if is_l2:
                    mult = float(mtl.get(f"REFLECTANCE_MULT_BAND_{bnum}", "0.0000275"))
                    add = float(mtl.get(f"REFLECTANCE_ADD_BAND_{bnum}", "-0.2"))
                    refl = dn * mult + add
                else:
                    mult = float(mtl.get(f"REFLECTANCE_MULT_BAND_{bnum}", "0.00002"))
                    add = float(mtl.get(f"REFLECTANCE_ADD_BAND_{bnum}", "-0.1"))
                    refl = (dn * mult + add) / sin_sun

                refl = np.clip(refl, 0.0, 1.0)
                out_arr = np.where(valid, refl, NODATA_OUT).astype(np.float32)

                prod_tag = "SR" if is_l2 else "TOA"
                clean_bname = re.sub(r"[^A-Za-z0-9]+", "_", desc.split("(")[0]).strip("_")
                out_tif = bands_dir / f"{clean_name}_{prod_tag}_{clean_bname}.tif"
                _write_band_geotiff(out_tif, out_arr, sub_gt, proj_wkt, desc)
                created_bands.append(out_tif)
                vrt_meta.append((desc, cinterp))

                if progress_cb:
                    progress_cb(((idx + 1) / (total_steps + 1)) * 100.0, f"Calibrated {bpath.name}")

            prod_tag = "SR" if is_l2 else "TOA"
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

            keys_in_stack = [b[0] for b in band_files]
            if is_tm_etm:
                r_key, g_key, b_key = "B3", "B2", "B1"
            else:
                r_key, g_key, b_key = "B4", "B3", "B2"
            if r_key in keys_in_stack and g_key in keys_in_stack and b_key in keys_in_stack:
                _write_rgb_qml(
                    vrt_path.with_suffix(".qml"),
                    red_band=keys_in_stack.index(r_key) + 1,
                    green_band=keys_in_stack.index(g_key) + 1,
                    blue_band=keys_in_stack.index(b_key) + 1,
                )

            outputs: list[Path] = [vrt_path]

            if st_file is not None:
                st_dn = _warp_to_grid(st_file, proj_wkt, bounds, out_cols, out_rows, gdal.GRA_NearestNeighbour, np.float32)
                st_valid = (st_dn > 0.0) & (~qa_invalid)
                if poly_mask is not None:
                    st_valid &= poly_mask

                st_bnum = "6" if is_tm_etm else "10"
                if is_l2:
                    t_mult = float(mtl.get(f"TEMPERATURE_MULT_BAND_ST_B{st_bnum}", "0.00341802"))
                    t_add = float(mtl.get(f"TEMPERATURE_ADD_BAND_ST_B{st_bnum}", "149.0"))
                    temp_c = (st_dn * t_mult + t_add) - 273.15
                    st_label = f"Surface Temp ST_B{st_bnum} (°C)"
                else:
                    r_mult = float(mtl.get(f"RADIANCE_MULT_BAND_{st_bnum}", "0.0003342"))
                    r_add = float(mtl.get(f"RADIANCE_ADD_BAND_{st_bnum}", "0.1"))
                    k1 = float(mtl.get(f"K1_CONSTANT_BAND_{st_bnum}", "774.8853"))
                    k2 = float(mtl.get(f"K2_CONSTANT_BAND_{st_bnum}", "1321.0789"))
                    rad = np.maximum(st_dn * r_mult + r_add, 1e-6)
                    temp_c = (k2 / np.log((k1 / rad) + 1.0)) - 273.15
                    st_label = f"Brightness Temp B{st_bnum} (°C)"

                st_out = np.where(st_valid, temp_c, NODATA_OUT).astype(np.float32)
                st_tif = ard_dir / f"{clean_name}_ST_B{st_bnum}_Celsius.tif"
                _write_band_geotiff(st_tif, st_out, sub_gt, proj_wkt, st_label)
                _write_thermal_qml(st_tif.with_suffix(".qml"))
                outputs.append(st_tif)

            outputs.extend(created_bands)
            if progress_cb:
                progress_cb(100.0, f"ARD ready: {vrt_path.name}")
            return outputs
    finally:
        if raw_dir_created and not keep_raw:
            shutil.rmtree(ard_dir / "raw", ignore_errors=True)
