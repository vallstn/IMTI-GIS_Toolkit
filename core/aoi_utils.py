from dataclasses import dataclass
from pathlib import Path

from qgis.core import (
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsGeometry,
    QgsProject,
    QgsVectorLayer,
)


@dataclass
class AoiExtent:
    min_lon: float
    min_lat: float
    max_lon: float
    max_lat: float
    wkt_polygon: str
    geojson_polygon: dict[str, object]
    source_label: str
    exact_wkt_polygon: str = ""

    @property
    def bbox_csv(self) -> str:
        return f"{self.min_lon:.6f},{self.min_lat:.6f},{self.max_lon:.6f},{self.max_lat:.6f}"


def extract_aoi_extent(
    shapefile_path: str = "",
    vector_layer: QgsVectorLayer | None = None,
) -> AoiExtent:
    """
    Loads an AOI from either a vector file path (e.g., `aoi.shp`, `.gpkg`, `.geojson`)
    or an active `QgsVectorLayer`, dissolves features, reprojects to EPSG:4326 (WGS84),
    and returns normalized bounding box + WKT + GeoJSON polygon representations.
    """
    layer: QgsVectorLayer | None = None
    owned_layer = False
    label = ""

    clean_path = shapefile_path.strip()
    if clean_path:
        p = Path(clean_path)
        if not p.is_file():
            raise FileNotFoundError(f"AOI file not found: {p}")
        layer = QgsVectorLayer(str(p), p.stem, "ogr")
        owned_layer = True
        label = p.name
    elif vector_layer is not None:
        layer = vector_layer
        label = vector_layer.name()
    else:
        raise ValueError("Please select an AOI shapefile (e.g. aoi.shp) or an active QGIS vector layer.")

    if not layer or not layer.isValid():
        raise ValueError(f"Invalid vector layer for AOI: {label}")

    geoms: list[QgsGeometry] = []
    for feat in layer.getFeatures():
        g = feat.geometry()
        if g and not g.isNull() and not g.isEmpty():
            geoms.append(QgsGeometry(g))

    if not geoms:
        raise ValueError(f"AOI layer '{label}' contains no valid geometries.")

    combined = QgsGeometry.unaryUnion(geoms)
    if combined is None or combined.isEmpty():
        combined = geoms[0]

    src_crs = layer.crs()
    dst_crs = QgsCoordinateReferenceSystem("EPSG:4326")
    if src_crs.isValid() and src_crs != dst_crs:
        xform = QgsCoordinateTransform(src_crs, dst_crs, QgsProject.instance().transformContext())
        combined.transform(xform)

    rect = combined.boundingBox()
    min_lon = max(-180.0, float(rect.xMinimum()))
    min_lat = max(-90.0, float(rect.yMinimum()))
    max_lon = min(180.0, float(rect.xMaximum()))
    max_lat = min(90.0, float(rect.yMaximum()))

    ring = [
        [min_lon, min_lat],
        [max_lon, min_lat],
        [max_lon, max_lat],
        [min_lon, max_lat],
        [min_lon, min_lat],
    ]
    wkt_coords = ", ".join(f"{pt[0]:.6f} {pt[1]:.6f}" for pt in ring)
    wkt_poly = f"POLYGON(({wkt_coords}))"
    exact_wkt = combined.asWkt(6) if combined and not combined.isEmpty() else wkt_poly
    geojson_poly: dict[str, object] = {
        "type": "Polygon",
        "coordinates": [ring],
    }

    if owned_layer:
        del layer

    return AoiExtent(
        min_lon=min_lon,
        min_lat=min_lat,
        max_lon=max_lon,
        max_lat=max_lat,
        wkt_polygon=wkt_poly,
        geojson_polygon=geojson_poly,
        source_label=label,
        exact_wkt_polygon=exact_wkt,
    )
