import heapq
import math
import numpy as np
from osgeo import gdal, ogr, osr
from qgis.PyQt.QtCore import QMetaType
from qgis.core import (
    Qgis,
    QgsDistanceArea,
    QgsFeature,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsProcessingException,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterEnum,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterNumber,
    QgsProcessingParameterRasterDestination,
    QgsProcessingParameterRasterLayer,
)

from ..styles import attach_qml_style
from ..core.gdal_utils import ogr_memory_driver
from .base import HydroAlgorithmBase


class HydroWaterSpreadAndTerrainAlgorithm(HydroAlgorithmBase):
    GREEN_BAND = "GREEN_BAND"
    NIR_OR_SWIR_BAND = "NIR_OR_SWIR_BAND"
    DEM_RASTER = "DEM_RASTER"
    INDEX_TYPE = "INDEX_TYPE"
    WATER_THRESHOLD = "WATER_THRESHOLD"
    MAX_SLOPE_DEG = "MAX_SLOPE_DEG"
    MIN_AREA_HA = "MIN_AREA_HA"
    FILL_DEPRESSIONS = "FILL_DEPRESSIONS"
    OUTPUT_CONDITIONED_DEM = "OUTPUT_CONDITIONED_DEM"
    OUTPUT_WATER_MASK = "OUTPUT_WATER_MASK"
    OUTPUT_WATER_POLYGONS = "OUTPUT_WATER_POLYGONS"

    def createInstance(self):
        return HydroWaterSpreadAndTerrainAlgorithm()

    def name(self):
        return "water_spread_terrain"

    def displayName(self):
        return self.tr("Sentinel-2 Water Spread & DEM Hydrological Conditioning")

    def shortHelpString(self):
        return self.tr(
            "Combines Sentinel-2 surface water index extraction (NDWI or MNDWI) with "
            "Priority-Flood DEM depression filling and terrain shadow filtering. "
            "Outputs a hydrologically conditioned DEM, binary water mask raster, and "
            "vector water spread polygons with area (ha) and estimated water depth."
        )

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterRasterLayer(
                self.GREEN_BAND,
                self.tr("Sentinel-2 Green Band (B3)"),
            )
        )
        self.addParameter(
            QgsProcessingParameterRasterLayer(
                self.NIR_OR_SWIR_BAND,
                self.tr("Sentinel-2 NIR (B8 for NDWI) or SWIR1 (B11 for MNDWI)"),
            )
        )
        self.addParameter(
            QgsProcessingParameterRasterLayer(
                self.DEM_RASTER,
                self.tr("Digital Elevation Model (DEM)"),
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                self.INDEX_TYPE,
                self.tr("Spectral Water Index Formula"),
                options=[
                    self.tr("MNDWI = (Green - SWIR1) / (Green + SWIR1) [Recommended for Turbid Tanks]"),
                    self.tr("NDWI = (Green - NIR) / (Green + NIR) [Open Clear Water]"),
                ],
                defaultValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.WATER_THRESHOLD,
                self.tr("Water Index Threshold (-1.0 to 1.0)"),
                type=Qgis.ProcessingNumberParameterType.Double,
                defaultValue=0.0,
                minValue=-1.0,
                maxValue=1.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.MAX_SLOPE_DEG,
                self.tr("Maximum Terrain Slope for Water (Degrees, Terrain Shadow Filter)"),
                type=Qgis.ProcessingNumberParameterType.Double,
                defaultValue=10.0,
                minValue=0.5,
                maxValue=89.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.MIN_AREA_HA,
                self.tr("Minimum Water Body Polygon Area (Hectares)"),
                type=Qgis.ProcessingNumberParameterType.Double,
                defaultValue=0.05,
                minValue=0.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.FILL_DEPRESSIONS,
                self.tr("Fill DEM Sinks via Priority-Flood (Barnes et al. 2014)"),
                defaultValue=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterRasterDestination(
                self.OUTPUT_CONDITIONED_DEM,
                self.tr("Hydrologically Conditioned DEM"),
            )
        )
        self.addParameter(
            QgsProcessingParameterRasterDestination(
                self.OUTPUT_WATER_MASK,
                self.tr("Surface Water Spread Mask Raster (1=Water, 0=Land)"),
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUTPUT_WATER_POLYGONS,
                self.tr("Surface Water Spread Polygons"),
                type=Qgis.ProcessingSourceType.VectorPolygon,
            )
        )

    @staticmethod
    def _align_raster_to_reference(src_path, ref_ds, resample_alg=gdal.GRA_Bilinear):
        """Warps any input raster in memory to match the reference grid (CRS, extent, pixel size)."""
        gt = ref_ds.GetGeoTransform()
        cols = ref_ds.RasterXSize
        rows = ref_ds.RasterYSize
        min_x = gt[0]
        max_y = gt[3]
        max_x = min_x + cols * gt[1]
        min_y = max_y + rows * gt[5]

        warp_opts = gdal.WarpOptions(
            format="MEM",
            dstSRS=ref_ds.GetProjection(),
            outputBounds=(min_x, min_y, max_x, max_y),
            width=cols,
            height=rows,
            resampleAlg=resample_alg,
            dstNodata=-9999.0,
        )
        warped_ds = gdal.Warp("", src_path, options=warp_opts)
        if warped_ds is None:
            raise QgsProcessingException(f"GDAL failed to align raster: {src_path}")
        arr = warped_ds.GetRasterBand(1).ReadAsArray().astype(np.float32)
        warped_ds = None
        return arr

    @staticmethod
    def _priority_flood_fill(dem: np.ndarray, valid_mask: np.ndarray, epsilon: float = 1e-4) -> np.ndarray:
        """
        Priority-Flood depression filling (Barnes et al., 2014) with epsilon gradient
        so flat filled depressions drain cleanly toward the outlet.
        """
        rows, cols = dem.shape
        filled = dem.copy()
        visited = ~valid_mask
        pq = []

        for r in range(rows):
            for c in range(cols):
                if valid_mask[r, c] and (
                    r == 0
                    or r == rows - 1
                    or c == 0
                    or c == cols - 1
                    or not valid_mask[max(0, r - 1) : min(rows, r + 2), max(0, c - 1) : min(cols, c + 2)].all()
                ):
                    visited[r, c] = True
                    heapq.heappush(pq, (float(filled[r, c]), r, c))

        neighbors = [(-1, -1), (-1, 0), (-1, 1), (0, -1), (0, 1), (1, -1), (1, 0), (1, 1)]
        while pq:
            elev, r, c = heapq.heappop(pq)
            for dr, dc in neighbors:
                nr, nc = r + dr, c + dc
                if 0 <= nr < rows and 0 <= nc < cols and not visited[nr, nc]:
                    visited[nr, nc] = True
                    n_elev = float(filled[nr, nc])
                    if n_elev <= elev:
                        n_elev = elev + epsilon
                        filled[nr, nc] = n_elev
                    heapq.heappush(pq, (n_elev, nr, nc))
        return filled

    @staticmethod
    def _compute_slope_degrees(dem: np.ndarray, gt: tuple, crs) -> np.ndarray:
        """Computes terrain slope in degrees, converting angular degree spacing to meters if geographic."""
        px_x = abs(gt[1])
        px_y = abs(gt[5])
        if crs.isGeographic():
            center_lat = gt[3] + (dem.shape[0] * gt[5]) * 0.5
            px_x = px_x * 111320.0 * max(0.1, math.cos(math.radians(center_lat)))
            px_y = px_y * 110540.0

        dz_dy, dz_dx = np.gradient(dem, px_y, px_x)
        slope_rad = np.arctan(np.hypot(dz_dx, dz_dy))
        return np.degrees(slope_rad)

    @staticmethod
    def _write_geotiff(path: str, array: np.ndarray, ref_ds, gdal_dtype, nodata_val):
        driver = gdal.GetDriverByName("GTiff")
        out_ds = driver.Create(
            path,
            ref_ds.RasterXSize,
            ref_ds.RasterYSize,
            1,
            gdal_dtype,
            options=["COMPRESS=DEFLATE", "PREDICTOR=2", "TILED=YES"],
        )
        out_ds.SetGeoTransform(ref_ds.GetGeoTransform())
        out_ds.SetProjection(ref_ds.GetProjection())
        band = out_ds.GetRasterBand(1)
        band.SetNoDataValue(nodata_val)
        band.WriteArray(array)
        band.FlushCache()
        out_ds = None

    def _process(self, parameters, context, feedback):

        green_layer = self.parameterAsRasterLayer(parameters, self.GREEN_BAND, context)
        band2_layer = self.parameterAsRasterLayer(parameters, self.NIR_OR_SWIR_BAND, context)
        dem_layer = self.parameterAsRasterLayer(parameters, self.DEM_RASTER, context)

        if not green_layer or not band2_layer or not dem_layer:
            raise QgsProcessingException(self.tr("All three input rasters (Green, NIR/SWIR, DEM) are required."))

        index_type = self.parameterAsEnum(parameters, self.INDEX_TYPE, context)
        water_thresh = self.parameterAsDouble(parameters, self.WATER_THRESHOLD, context)
        max_slope_deg = self.parameterAsDouble(parameters, self.MAX_SLOPE_DEG, context)
        min_area_ha = self.parameterAsDouble(parameters, self.MIN_AREA_HA, context)
        do_fill = self.parameterAsBoolean(parameters, self.FILL_DEPRESSIONS, context)

        out_dem_path = self.parameterAsOutputLayer(parameters, self.OUTPUT_CONDITIONED_DEM, context)
        out_mask_path = self.parameterAsOutputLayer(parameters, self.OUTPUT_WATER_MASK, context)

        ref_ds = gdal.Open(green_layer.source(), gdal.GA_ReadOnly)
        if ref_ds is None:
            raise QgsProcessingException(self.tr("Could not open Sentinel-2 Green band via GDAL."))

        feedback.pushInfo(self.tr("1/4 Aligning NIR/SWIR and DEM rasters to Sentinel-2 grid..."))
        green_band = ref_ds.GetRasterBand(1)
        green_nodata = green_band.GetNoDataValue()
        green_arr = green_band.ReadAsArray().astype(np.float32)

        band2_arr = self._align_raster_to_reference(band2_layer.source(), ref_ds, gdal.GRA_Bilinear)
        dem_arr = self._align_raster_to_reference(dem_layer.source(), ref_ds, gdal.GRA_Bilinear)

        valid_mask = (band2_arr != -9999.0) & (dem_arr != -9999.0) & np.isfinite(green_arr) & np.isfinite(band2_arr)
        if green_nodata is not None:
            valid_mask &= green_arr != green_nodata

        feedback.setProgress(25)
        if feedback.isCanceled():
            raise QgsProcessingException("Processing canceled by user.")

        feedback.pushInfo(self.tr("2/4 Running Priority-Flood DEM conditioning and slope analysis..."))
        if do_fill:
            cond_dem = self._priority_flood_fill(dem_arr, valid_mask)
        else:
            cond_dem = dem_arr.copy()

        cond_dem_out = np.where(valid_mask, cond_dem, -9999.0).astype(np.float32)
        self._write_geotiff(out_dem_path, cond_dem_out, ref_ds, gdal.GDT_Float32, -9999.0)

        slope_deg = self._compute_slope_degrees(cond_dem, ref_ds.GetGeoTransform(), green_layer.crs())
        feedback.setProgress(55)
        if feedback.isCanceled():
            raise QgsProcessingException("Processing canceled by user.")

        idx_label = "MNDWI" if index_type == 0 else "NDWI"
        feedback.pushInfo(f"3/4 Computing {idx_label} and applying terrain shadow filter...")
        denom = green_arr + band2_arr
        water_index = np.where(
            valid_mask & (np.abs(denom) > 1e-6),
            (green_arr - band2_arr) / (denom + 1e-6),
            -9999.0,
        )
        water_bool = valid_mask & (water_index > water_thresh) & (slope_deg <= max_slope_deg)
        water_mask_arr = np.where(valid_mask, water_bool.astype(np.uint8), 255).astype(np.uint8)
        self._write_geotiff(out_mask_path, water_mask_arr, ref_ds, gdal.GDT_Byte, 255)

        feedback.setProgress(75)
        if feedback.isCanceled():
            raise QgsProcessingException("Processing canceled by user.")

        feedback.pushInfo(self.tr("4/4 Vectorizing water spread polygons and computing hydrological metrics..."))
        fields = QgsFields()
        fields.append(QgsField("poly_id", QMetaType.Type.Int))
        fields.append(QgsField("index_type", QMetaType.Type.QString))
        fields.append(QgsField("area_ha", QMetaType.Type.Double))
        fields.append(QgsField("mean_elev_m", QMetaType.Type.Double))
        fields.append(QgsField("est_depth_m", QMetaType.Type.Double))

        sink, dest_id = self.parameterAsSink(
            parameters,
            self.OUTPUT_WATER_POLYGONS,
            context,
            fields,
            Qgis.WkbType.Polygon,
            green_layer.crs(),
        )
        if sink is None:
            raise QgsProcessingException(self.tr("Failed to create output polygon sink."))

        mem_drv = gdal.GetDriverByName("MEM")
        mask_ds = mem_drv.Create("", ref_ds.RasterXSize, ref_ds.RasterYSize, 1, gdal.GDT_Byte)
        mask_ds.SetGeoTransform(ref_ds.GetGeoTransform())
        mask_ds.SetProjection(ref_ds.GetProjection())
        mask_band = mask_ds.GetRasterBand(1)
        mask_band.WriteArray(water_bool.astype(np.uint8))

        ogr_drv = ogr_memory_driver()
        ogr_ds = ogr_drv.CreateDataSource("water_polys")
        srs = osr.SpatialReference()
        srs.ImportFromWkt(ref_ds.GetProjection())
        ogr_layer = ogr_ds.CreateLayer("water", srs=srs, geom_type=ogr.wkbPolygon)
        ogr_layer.CreateField(ogr.FieldDefn("val", ogr.OFTInteger))

        gdal.Polygonize(mask_band, mask_band, ogr_layer, 0, [], callback=None)

        area_calc = QgsDistanceArea()
        area_calc.setSourceCrs(green_layer.crs(), context.transformContext())
        area_calc.setEllipsoid(context.ellipsoid() or "WGS84")

        gt = ref_ds.GetGeoTransform()
        inv_gt = gdal.InvGeoTransform(gt)

        poly_count = 0
        total_area_ha = 0.0

        for ogr_feat in ogr_layer:
            if ogr_feat.GetField("val") != 1:
                continue
            wkt = ogr_feat.GetGeometryRef().ExportToWkt()
            qgs_geom = QgsGeometry.fromWkt(wkt)
            if qgs_geom.isNull() or qgs_geom.isEmpty():
                continue

            area_m2 = area_calc.measureArea(qgs_geom)
            area_ha = area_m2 / 10000.0
            if area_ha < min_area_ha:
                continue

            bbox = qgs_geom.boundingBox()
            c0, r0 = gdal.ApplyGeoTransform(inv_gt, bbox.xMinimum(), bbox.yMaximum())
            c1, r1 = gdal.ApplyGeoTransform(inv_gt, bbox.xMaximum(), bbox.yMinimum())
            c_min = max(0, int(math.floor(min(c0, c1))))
            c_max = min(ref_ds.RasterXSize, int(math.ceil(max(c0, c1))) + 1)
            r_min = max(0, int(math.floor(min(r0, r1))))
            r_max = min(ref_ds.RasterYSize, int(math.ceil(max(r0, r1))) + 1)

            sub_water = water_bool[r_min:r_max, c_min:c_max]
            sub_dem = cond_dem[r_min:r_max, c_min:c_max]
            if np.any(sub_water):
                water_elevs = sub_dem[sub_water]
                mean_elev = float(np.mean(water_elevs))
                min_elev = float(np.min(water_elevs))
                shoreline_elev = float(np.percentile(water_elevs, 95))
                est_depth = max(0.0, shoreline_elev - min_elev)
            else:
                mean_elev = 0.0
                est_depth = 0.0

            poly_count += 1
            total_area_ha += area_ha

            feat = QgsFeature(fields)
            feat.setGeometry(qgs_geom)
            feat.setAttributes([poly_count, idx_label, round(area_ha, 4), round(mean_elev, 2), round(est_depth, 2)])
            sink.addFeature(feat)

        ref_ds = None
        mask_ds = None
        ogr_ds = None

        attach_qml_style(context, out_mask_path, "water_mask_raster.qml")
        attach_qml_style(context, dest_id, "water_spread.qml")

        feedback.pushInfo(
            f"Completed: Extracted {poly_count} water bodies totaling {total_area_ha:.2f} ha."
        )
        feedback.setProgress(100)

        return {
            self.OUTPUT_CONDITIONED_DEM: out_dem_path,
            self.OUTPUT_WATER_MASK: out_mask_path,
            self.OUTPUT_WATER_POLYGONS: dest_id,
        }
