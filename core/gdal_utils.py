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
