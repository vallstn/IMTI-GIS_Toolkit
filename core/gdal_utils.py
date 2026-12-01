"""GDAL helpers."""

from __future__ import annotations

from contextlib import contextmanager

from osgeo import gdal


@contextmanager
def gdal_exceptions():
    """Enable GDAL Python exceptions inside the block, restoring the previous mode afterwards."""
    getter = getattr(gdal, "GetUseExceptions", None)
    previous = bool(getter()) if getter else False
    gdal.UseExceptions()
    try:
        yield
    finally:
        if not previous:
            gdal.DontUseExceptions()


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
