"""GDAL helpers."""

from __future__ import annotations

from contextlib import contextmanager

from osgeo import gdal, ogr, osr


_MODULES = (gdal, ogr, osr)


@contextmanager
def gdal_exceptions():
    """Enable Python exceptions for gdal / ogr / osr inside the block, restoring each previous mode.

    GDAL >= 3.7 shares the flag between the modules, older versions keep one per module - handling all three
    keeps the behaviour identical on QGIS 3.44 (GDAL 3.9/3.10) and QGIS 4.x (GDAL 3.11+).
    """
    previous = []
    for mod in _MODULES:
        getter = getattr(mod, "GetUseExceptions", None)
        previous.append(bool(getter()) if getter else False)
        mod.UseExceptions()
    try:
        yield
    finally:
        for mod, was_on in zip(_MODULES, previous, strict=True):
            if not was_on:
                mod.DontUseExceptions()


def ogr_memory_driver():
    """In-memory vector driver: ``MEM`` on GDAL >= 3.11 (the old ``Memory`` name is deprecated), ``Memory`` before."""
    for name in ("MEM", "Memory"):
        drv = ogr.GetDriverByName(name)
        if drv is not None and drv.GetMetadataItem("DCAP_VECTOR") == "YES":
            return drv
    raise RuntimeError("No in-memory OGR vector driver available in this GDAL build.")


def repair_polygon(geom):
    """Return a valid polygonal version of ``geom`` (self-intersections, duplicate vertices ... fixed).

    Real-world AOI / tank layers often contain "bow-tie" rings; GDAL's cutline and GEOS overlay operations reject them.
    Non-polygonal fragments produced by ``MakeValid`` are dropped.
    """
    if geom is None or geom.IsEmpty() or geom.IsValid():
        return geom
    fixed = None
    try:
        fixed = geom.MakeValid()
    except RuntimeError:  # GDAL without GEOS MakeValid support
        fixed = None
    if fixed is None or fixed.IsEmpty():
        fixed = geom.Buffer(0)

    def _polys(g, out):
        flat = ogr.GT_Flatten(g.GetGeometryType())
        if flat == ogr.wkbPolygon:
            out.append(g.Clone())
        elif flat in (ogr.wkbMultiPolygon, ogr.wkbGeometryCollection):
            for i in range(g.GetGeometryCount()):
                _polys(g.GetGeometryRef(i), out)

    parts: list = []
    _polys(fixed, parts)
    if not parts:
        raise ValueError("The polygon is invalid and could not be repaired.")
    multi = ogr.Geometry(ogr.wkbMultiPolygon)
    for p in parts:
        multi.AddGeometry(p)
    srs = geom.GetSpatialReference()
    if srs is not None:
        multi.AssignSpatialReference(srs)
    return multi


def build_vrt_mosaic(files, vrt_path, nodata: float | None = None) -> str:
    """Build a virtual mosaic (VRT) of ``files`` and return its path.

    Source paths are stored relative to the VRT when possible, so the folder can be moved as a whole.
    """
    from pathlib import Path

    files = [str(Path(f)) for f in files]
    if not files:
        raise ValueError("No rasters to mosaic.")
    options = {}
    if nodata is not None:
        options.update(srcNodata=nodata, VRTNodata=nodata)
    with gdal_exceptions():
        vrt = gdal.BuildVRT(str(vrt_path), files, **options)
        if vrt is None:
            raise RuntimeError(f"GDAL could not build the mosaic '{vrt_path}'.")
        vrt.FlushCache()
        vrt = None  # close -> write the .vrt to disk
    return str(vrt_path)


def clip_raster_to_aoi(
    src_path,
    dst_path,
    aoi_wkt_wgs84: str,
    cutline: bool = True,
    nodata: float | None = None,
) -> str:
    """Clip a raster to an AOI given as WKT in EPSG:4326 and write a compressed GeoTIFF.

    ``cutline=True`` masks everything outside the polygon (NoData); ``False`` crops to its bounding box only.
    The source pixel grid is preserved (no resampling shift).
    """
    from pathlib import Path

    src_path, dst_path = str(src_path), str(dst_path)
    Path(dst_path).parent.mkdir(parents=True, exist_ok=True)
    with gdal_exceptions():
        geom = ogr.CreateGeometryFromWkt(aoi_wkt_wgs84)
        if geom is None or geom.IsEmpty():
            raise ValueError("The AOI polygon is empty - cannot clip.")
        geom = repair_polygon(geom)
        src = gdal.Open(src_path)
        if src is None:
            raise RuntimeError(f"Cannot open raster '{src_path}'.")
        src_wkt = src.GetProjection()
        gt = src.GetGeoTransform()
        if nodata is None:
            nodata = src.GetRasterBand(1).GetNoDataValue()
        srs_wgs = osr.SpatialReference()
        srs_wgs.ImportFromEPSG(4326)
        srs_wgs.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        geom.AssignSpatialReference(srs_wgs)
        if src_wkt:
            srs_src = osr.SpatialReference()
            srs_src.ImportFromWkt(src_wkt)
            srs_src.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
            if not srs_src.IsSame(srs_wgs):
                geom.Transform(osr.CoordinateTransformation(srs_wgs, srs_src))
                srs_use = srs_src
            else:
                srs_use = srs_wgs
        else:
            srs_use = srs_wgs
        env = geom.GetEnvelope()  # minx, maxx, miny, maxy
        src_ds_extent = (
            gt[0], gt[3] + gt[5] * src.RasterYSize, gt[0] + gt[1] * src.RasterXSize, gt[3]
        )  # minx, miny, maxx, maxy
        if env[1] < src_ds_extent[0] or env[0] > src_ds_extent[2] or env[3] < src_ds_extent[1] or env[2] > src_ds_extent[3]:
            raise ValueError("The AOI does not overlap the downloaded DEM.")

        kwargs = dict(
            format="GTiff",
            xRes=abs(gt[1]),
            yRes=abs(gt[5]),
            targetAlignedPixels=True,
            multithread=True,
            creationOptions=["COMPRESS=DEFLATE", "TILED=YES", "BIGTIFF=IF_SAFER"],
            resampleAlg="near",
        )
        if nodata is not None:
            kwargs.update(srcNodata=nodata, dstNodata=nodata)
        cut_name = None
        if cutline:
            cut_name = f"/vsimem/aoi_cut_{abs(hash(dst_path))}.geojson"
            drv = ogr.GetDriverByName("GeoJSON")
            cut_ds = drv.CreateDataSource(cut_name)
            lyr = cut_ds.CreateLayer("aoi", srs_use, ogr.wkbUnknown)
            feat = ogr.Feature(lyr.GetLayerDefn())
            feat.SetGeometry(geom)
            lyr.CreateFeature(feat)
            feat = None
            cut_ds = None
            kwargs.update(cutlineDSName=cut_name, cropToCutline=True)
        else:
            kwargs.update(outputBounds=(env[0], env[2], env[1], env[3]), outputBoundsSRS=srs_use.ExportToWkt())
        try:
            out = gdal.Warp(dst_path, src, **kwargs)
            if out is None:
                raise RuntimeError("GDAL Warp produced no output.")
            out.FlushCache()
            out = None
        finally:
            src = None
            if cut_name:
                gdal.Unlink(cut_name)
    return dst_path
