import csv
import math
import os
import shutil
import numpy as np
from osgeo import gdal, ogr, osr
from qgis.PyQt.QtCore import QMetaType
from qgis.core import (
    Qgis,
    QgsApplication,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsDistanceArea,
    QgsFeature,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsPointXY,
    QgsProcessingContext,
    QgsProcessingDestinationParameter,
    QgsProcessingException,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterCrs,
    QgsProcessingParameterEnum,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterFile,
    QgsProcessingParameterNumber,
    QgsProcessingParameterRasterDestination,
    QgsProcessingParameterRasterLayer,
    QgsProcessingParameterString,
    QgsProcessingUtils,
    QgsVectorLayer,
)
from qgis import processing

from ..core import hydro_d8 as d8
from ..core import saga_bridge
from ..styles import attach_qml_style
from ..core.gdal_utils import ogr_memory_driver
from .base import HydroAlgorithmBase



class HydroAutoUtmCatchmentAlgorithm(HydroAlgorithmBase):
    DEM_LAYER = "DEM_LAYER"
    OUTLET_SOURCE_MODE = "OUTLET_SOURCE_MODE"
    OUTLET_POINT_LAYER = "OUTLET_POINT_LAYER"
    OUTLET_CSV = "OUTLET_CSV"
    OUTLET_CSV_CRS = "OUTLET_CSV_CRS"
    OUTLET_X_FIELD = "OUTLET_X_FIELD"
    OUTLET_Y_FIELD = "OUTLET_Y_FIELD"
    OUTLET_NAME_FIELD = "OUTLET_NAME_FIELD"
    ENGINE = "ENGINE"
    TARGET_UTM_CRS = "TARGET_UTM_CRS"
    SNAP_DISTANCE_M = "SNAP_DISTANCE_M"
    STREAM_THRESHOLD_CELLS = "STREAM_THRESHOLD_CELLS"
    GRASS_THRESHOLD_CELLS = "GRASS_THRESHOLD_CELLS"  # Legacy alias preserved for backward compatibility
    SMOOTH_STREAMS = "SMOOTH_STREAMS"
    DISSOLVE_OUTPUT = "DISSOLVE_OUTPUT"

    # Primary Watershed Outputs
    OUTPUT_CATCHMENT_UTM = "OUTPUT_CATCHMENT_UTM"
    OUTPUT_CATCHMENT_WGS84 = "OUTPUT_CATCHMENT_WGS84"

    # Intermediate Hydrography Outputs (Generated for Built-in D8, GRASS GIS, and SAGA GIS)
    OUTPUT_FLOW_DIR = "OUTPUT_FLOW_DIR"
    OUTPUT_FLOW_ACC = "OUTPUT_FLOW_ACC"
    OUTPUT_STREAM_NETWORK = "OUTPUT_STREAM_NETWORK"
    OUTPUT_STRAHLER_RASTER = "OUTPUT_STRAHLER_RASTER"

    ENGINE_NATIVE_D8 = 0
    ENGINE_GRASS = 1
    ENGINE_SAGA = 2

    ENGINE_LABELS = {
        ENGINE_NATIVE_D8: "Native_D8",
        ENGINE_GRASS: "GRASS",
        ENGINE_SAGA: "SAGA",
    }

    def createInstance(self):
        return HydroAutoUtmCatchmentAlgorithm()

    def name(self):
        return "auto_utm_catchment"

    def displayName(self):
        return self.tr("Auto-UTM Catchment Delineation (CSV / Point Layer)")

    def shortHelpString(self):
        return self.tr(
            "Automatically detects the local metric UTM CRS from the DEM centroid, "
            "reprojects the DEM and outlet coordinates (from a Point Layer or CSV), "
            "snaps pour points to maximum flow accumulation, delineates upstream "
            "catchments using Built-in Native D8, GRASS GIS, or SAGA NextGen, and exports "
            "both UTM and WGS84 catchment polygons alongside optional intermediate Flow Direction, "
            "Flow Accumulation, Extracted Vector Stream Network, and Strahler Stream Order rasters."
        )

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterRasterLayer(
                self.DEM_LAYER,
                self.tr("Input Digital Elevation Model (DEM)"),
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                self.OUTLET_SOURCE_MODE,
                self.tr("Outlet Coordinate Source"),
                options=[
                    self.tr("Vector Point Layer (Single or Multi-Outlet)"),
                    self.tr("CSV File (Longitude/Latitude or Projected Coordinates)"),
                ],
                defaultValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                self.OUTLET_POINT_LAYER,
                self.tr("Outlet Point Layer (when Point Layer mode is selected)"),
                types=[Qgis.ProcessingSourceType.VectorPoint],
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterFile(
                self.OUTLET_CSV,
                self.tr("Outlet CSV File (when CSV mode is selected)"),
                behavior=Qgis.ProcessingFileParameterBehavior.File,
                fileFilter="CSV Files (*.csv *.txt);;All Files (*.*)",
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterCrs(
                self.OUTLET_CSV_CRS,
                self.tr("CRS of Coordinates in CSV"),
                defaultValue="EPSG:4326",
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterString(
                self.OUTLET_X_FIELD,
                self.tr("CSV X / Longitude Column Name (leave blank to auto-detect)"),
                defaultValue="",
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterString(
                self.OUTLET_Y_FIELD,
                self.tr("CSV Y / Latitude Column Name (leave blank to auto-detect)"),
                defaultValue="",
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterString(
                self.OUTLET_NAME_FIELD,
                self.tr("Outlet Name / ID Field (Optional)"),
                defaultValue="",
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterEnum(
                self.ENGINE,
                self.tr("Delineation Backend Engine"),
                options=[
                    self.tr("Built-in HydroRS Native D8 (Zero External Dependencies)"),
                    self.tr("GRASS GIS (r.fill.dir + r.watershed + r.water.outlet)"),
                    self.tr("SAGA GIS (Fill Sinks XXL + Flow Accumulation + Upslope Area)"),
                ],
                defaultValue=0,
            )
        )
        self.addParameter(
            QgsProcessingParameterCrs(
                self.TARGET_UTM_CRS,
                self.tr("Target Projected Metric CRS (Leave blank for Auto-UTM Detection)"),
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.SNAP_DISTANCE_M,
                self.tr("Outlet Snap Search Radius (Meters)"),
                type=Qgis.ProcessingNumberParameterType.Double,
                defaultValue=150.0,
                minValue=0.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.STREAM_THRESHOLD_CELLS,
                self.tr("Stream Initiation & Basin Threshold (Minimum Contributing Cells)"),
                type=Qgis.ProcessingNumberParameterType.Integer,
                defaultValue=500,
                minValue=2,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.SMOOTH_STREAMS,
                self.tr("Simplify Extracted Stream Vertices (Douglas-Peucker 0.45 px)"),
                defaultValue=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterBoolean(
                self.DISSOLVE_OUTPUT,
                self.tr("Dissolve Multi-Outlet Catchments into Single Boundary"),
                defaultValue=False,
            )
        )

        # Primary Catchment Polygon Outputs
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUTPUT_CATCHMENT_UTM,
                self.tr("Delineated Catchment Polygons (Projected Metric UTM)"),
                type=Qgis.ProcessingSourceType.VectorPolygon,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUTPUT_CATCHMENT_WGS84,
                self.tr("Delineated Catchment Polygons (Geographic WGS 84)"),
                type=Qgis.ProcessingSourceType.VectorPolygon,
            )
        )

        # Intermediate Hydrography Outputs (Supported across Native D8, GRASS, and SAGA)
        self.addParameter(
            QgsProcessingParameterRasterDestination(
                self.OUTPUT_FLOW_DIR,
                self.tr("Intermediate: Flow Direction Raster (UTM)"),
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterRasterDestination(
                self.OUTPUT_FLOW_ACC,
                self.tr("Intermediate: Flow Accumulation Raster (UTM)"),
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUTPUT_STREAM_NETWORK,
                self.tr("Intermediate: Extracted Vector Stream Network (Strahler Ordered, UTM)"),
                type=Qgis.ProcessingSourceType.VectorLine,
                optional=True,
            )
        )
        self.addParameter(
            QgsProcessingParameterRasterDestination(
                self.OUTPUT_STRAHLER_RASTER,
                self.tr("Intermediate: Strahler Stream Order Raster (UTM)"),
                optional=True,
            )
        )

    def checkParameterValues(self, parameters, context):
        """Fail fast (before the algorithm thread starts) when the chosen outlet source is incomplete."""
        mode = self.parameterAsEnum(parameters, self.OUTLET_SOURCE_MODE, context)
        if mode == 0:
            if self.parameterAsSource(parameters, self.OUTLET_POINT_LAYER, context) is None:
                return False, self.tr("Select an Outlet Point Layer (or switch the source to CSV).")
        else:
            csv_path = self.parameterAsFile(parameters, self.OUTLET_CSV, context)
            if not csv_path or not os.path.isfile(csv_path):
                return False, self.tr("Select an existing Outlet CSV file (or switch the source to Point Layer).")
        return super().checkParameterValues(parameters, context)

    @staticmethod
    def _detect_utm_crs(dem_layer, transform_context) -> QgsCoordinateReferenceSystem:
        wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
        if dem_layer.crs() != wgs84:
            ct = QgsCoordinateTransform(dem_layer.crs(), wgs84, transform_context)
            extent_wgs84 = ct.transformBoundingBox(dem_layer.extent())
        else:
            extent_wgs84 = dem_layer.extent()

        lon = extent_wgs84.center().x()
        lat = extent_wgs84.center().y()
        zone = int(math.floor((lon + 180.0) / 6.0)) + 1
        zone = max(1, min(60, zone))
        epsg = (32600 + zone) if lat >= 0.0 else (32700 + zone)
        utm_crs = QgsCoordinateReferenceSystem(f"EPSG:{epsg}")
        if not utm_crs.isValid():
            raise QgsProcessingException(f"Could not construct valid UTM CRS for EPSG:{epsg}")
        return utm_crs

    @staticmethod
    def _parse_csv_outlets(
        csv_path: str,
        csv_crs: QgsCoordinateReferenceSystem,
        x_col_hint: str,
        y_col_hint: str,
        name_col_hint: str,
    ) -> list[tuple[str, QgsPointXY]]:
        if not csv_path or not os.path.exists(csv_path):
            raise QgsProcessingException(f"Outlet CSV file not found: {csv_path}")

        with open(csv_path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            if not reader.fieldnames:
                raise QgsProcessingException("Outlet CSV has no header row.")
            rows = list(reader)

        if not rows:
            raise QgsProcessingException("Outlet CSV contains zero data rows.")

        x_candidates = ("lon", "longitude", "long", "x", "easting", "utm_x")
        y_candidates = ("lat", "latitude", "y", "northing", "utm_y")
        name_candidates = ("name", "outlet_name", "tank_name", "station", "id", "outlet_id", "code")

        outlets = []
        for idx, raw_row in enumerate(rows, start=1):
            norm = {k.strip().lower(): (v.strip() if v is not None else "") for k, v in raw_row.items() if k}
            x_key = x_col_hint.strip().lower() if x_col_hint.strip() else next((c for c in x_candidates if c in norm), None)
            y_key = y_col_hint.strip().lower() if y_col_hint.strip() else next((c for c in y_candidates if c in norm), None)

            if not x_key or not y_key or x_key not in norm or y_key not in norm:
                raise QgsProcessingException(
                    f"Could not detect X/Y coordinate columns in CSV headers: {list(raw_row.keys())}"
                )
            try:
                x_val = float(norm[x_key])
                y_val = float(norm[y_key])
            except ValueError as exc:
                raise QgsProcessingException(
                    f"Invalid numeric coordinate on CSV row {idx}: ({norm[x_key]}, {norm[y_key]})"
                ) from exc

            n_key = name_col_hint.strip().lower() if name_col_hint.strip() else next((c for c in name_candidates if c in norm), None)
            label = norm[n_key] if (n_key and n_key in norm and norm[n_key]) else f"Outlet_{idx}"
            outlets.append((label, QgsPointXY(x_val, y_val)))

        return outlets

    @staticmethod
    def _build_utm_outlet_layer(
        outlets: list[tuple[str, QgsPointXY]],
        src_crs: QgsCoordinateReferenceSystem,
        utm_crs: QgsCoordinateReferenceSystem,
        transform_context,
    ) -> QgsVectorLayer:
        mem_layer = QgsVectorLayer(f"Point?crs={utm_crs.authid()}", "utm_outlets", "memory")
        pr = mem_layer.dataProvider()
        pr.addAttributes(
            [
                QgsField("outlet_idx", QMetaType.Type.Int),
                QgsField("outlet_name", QMetaType.Type.QString),
            ]
        )
        mem_layer.updateFields()

        ct = QgsCoordinateTransform(src_crs, utm_crs, transform_context) if src_crs != utm_crs else None
        feats = []
        for idx, (label, pt) in enumerate(outlets, start=1):
            geom = QgsGeometry.fromPointXY(pt)
            if ct is not None:
                geom.transform(ct)
            f = QgsFeature(mem_layer.fields())
            f.setGeometry(geom)
            f.setAttributes([idx, label])
            feats.append(f)

        pr.addFeatures(feats)
        mem_layer.updateExtents()
        return mem_layer

    # ------------------------------------------------------------------
    # Self-Contained Vectorized D8 Flow Routing & Watershed Delineation
    # ------------------------------------------------------------------

    _compute_d8_flow_direction = staticmethod(d8.compute_d8_flow_direction)

    _compute_flow_accumulation = staticmethod(d8.compute_flow_accumulation)

    _delineate_watershed_mask = staticmethod(d8.delineate_watershed_mask)

    _grass_dir_to_esri_d8 = staticmethod(d8.grass_dir_to_esri_d8)

    _saga_dir_to_esri_d8 = staticmethod(d8.saga_dir_to_esri_d8)

    @staticmethod
    def _export_raster_to_destination(src_path: str, dst_path: str) -> None:
        """Exports any intermediate raster (.tif or .sdat) cleanly as a compressed GeoTIFF at dst_path."""
        if not dst_path:
            return
        os.makedirs(os.path.dirname(os.path.abspath(dst_path)), exist_ok=True)
        if src_path.lower().endswith(".tif") and dst_path.lower().endswith(".tif") and os.path.exists(src_path):
            if os.path.abspath(src_path) != os.path.abspath(dst_path):
                shutil.copyfile(src_path, dst_path)
            return

        ds = gdal.Open(src_path, gdal.GA_ReadOnly)
        if ds is None:
            raise QgsProcessingException(f"Failed to read intermediate raster for export: {src_path}")
        translate_opts = gdal.TranslateOptions(
            format="GTiff",
            creationOptions=["COMPRESS=DEFLATE", "PREDICTOR=2", "TILED=YES"],
        )
        out_ds = gdal.Translate(dst_path, ds, options=translate_opts)  # noqa: F841
        out_ds = None  # noqa: F841 - GDAL flush idiom
        ds = None

    _compute_strahler_order = staticmethod(d8.compute_strahler_order)

    @staticmethod
    def _cell_center(gt: tuple, row: int, col: int) -> QgsPointXY:
        x = gt[0] + (col + 0.5) * gt[1] + (row + 0.5) * gt[2]
        y = gt[3] + (col + 0.5) * gt[4] + (row + 0.5) * gt[5]
        return QgsPointXY(x, y)

    @staticmethod
    def _write_strahler_geotiff(path: str, array: np.ndarray, ref_ds, gdal_dtype, nodata_val) -> None:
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
        out_ds = None  # noqa: F841 - GDAL flush idiom

    @classmethod
    def _trace_stream_reaches(
        cls,
        fdir: np.ndarray,
        facc: np.ndarray,
        strahler_arr: np.ndarray,
        in_deg: np.ndarray,
        stream_mask: np.ndarray,
        gt: tuple,
        crs,
        transform_context,
        ellipsoid: str = "WGS84",
        dem_arr: np.ndarray | None = None,
        min_reach_len: float = 0.0,
        do_smooth: bool = True,
    ) -> list[dict]:
        """Traces topological stream reaches between sources, confluences, and outlets."""
        rows, cols = fdir.shape
        dist_calc = QgsDistanceArea()
        dist_calc.setSourceCrs(crs, transform_context)
        dist_calc.setEllipsoid(ellipsoid or "WGS84")
        px_size = math.hypot(gt[1], gt[5]) / math.sqrt(2.0)

        reaches = []
        reach_id = 0

        for r in range(rows):
            for c in range(cols):
                if not stream_mask[r, c]:
                    continue
                if in_deg[r, c] == 1:
                    continue

                reach_order = int(strahler_arr[r, c])
                pts = [cls._cell_center(gt, r, c)]
                cur_r, cur_c = r, c
                visited_local = {(r, c)}

                while True:
                    code = int(fdir[cur_r, cur_c])
                    if code not in d8.CODE_TO_DELTA:
                        break
                    dr, dc = d8.CODE_TO_DELTA[code]
                    nr, nc = cur_r + dr, cur_c + dc
                    if not (0 <= nr < rows and 0 <= nc < cols) or not stream_mask[nr, nc]:
                        break
                    if (nr, nc) in visited_local:
                        break
                    visited_local.add((nr, nc))
                    pts.append(cls._cell_center(gt, nr, nc))
                    cur_r, cur_c = nr, nc
                    if in_deg[cur_r, cur_c] >= 2 or int(strahler_arr[cur_r, cur_c]) != reach_order:
                        break

                if len(pts) < 2:
                    continue

                geom = QgsGeometry.fromPolylineXY(pts)
                length_m = float(dist_calc.measureLength(geom))
                if length_m < min_reach_len:
                    continue

                chord_m = float(dist_calc.measureLine(pts[0], pts[-1]))
                sinuosity = max(1.0, length_m / chord_m) if chord_m > 1e-6 else 1.0

                if do_smooth and len(pts) > 2:
                    geom = geom.simplify(0.45 * px_size)

                us_acc = int(facc[r, c])
                ds_acc = int(facc[cur_r, cur_c])

                if dem_arr is not None and length_m > 0.0:
                    drop_m = max(0.0, float(dem_arr[r, c] - dem_arr[cur_r, cur_c]))
                    slope_pct = (drop_m / length_m) * 100.0
                else:
                    drop_m = 0.0
                    slope_pct = 0.0

                reach_id += 1
                reaches.append(
                    {
                        "reach_id": reach_id,
                        "strahler": reach_order,
                        "length_m": round(length_m, 2),
                        "sinuosity": round(sinuosity, 3),
                        "us_acc": us_acc,
                        "ds_acc": ds_acc,
                        "drop_m": round(drop_m, 2),
                        "slope_pct": round(slope_pct, 3),
                        "geometry": geom,
                    }
                )
        return reaches

    @classmethod
    def _extract_streams_and_strahler(
        cls,
        esri_fdir: np.ndarray,
        facc_arr: np.ndarray,
        ref_ds,
        utm_crs: QgsCoordinateReferenceSystem,
        transform_context,
        ellipsoid: str,
        stream_threshold_cells: int,
        engine_label: str,
        dem_arr: np.ndarray | None = None,
        smooth_streams: bool = True,
        out_strahler_raster_path: str = "",
        stream_sink=None,
        stream_fields: QgsFields | None = None,
        explicit_stream_mask: np.ndarray | None = None,
    ) -> tuple[int, int]:
        """
        Extracts the stream network and computes Strahler stream orders (1..N) from
        ESRI-normalized D8 flow direction and flow accumulation arrays, writing the
        optional Strahler raster and vector line sink.
        """
        if explicit_stream_mask is not None:
            stream_mask = explicit_stream_mask & (esri_fdir > 0)
        else:
            stream_mask = (facc_arr >= stream_threshold_cells) & (esri_fdir > 0)

        strahler_arr, in_deg = cls._compute_strahler_order(
            esri_fdir, stream_mask
        )
        max_order = int(np.max(strahler_arr)) if np.any(stream_mask) else 0

        if out_strahler_raster_path:
            os.makedirs(os.path.dirname(os.path.abspath(out_strahler_raster_path)), exist_ok=True)
            cls._write_strahler_geotiff(
                out_strahler_raster_path,
                strahler_arr.astype(np.int16),
                ref_ds,
                gdal.GDT_Int16,
                0,
            )

        reach_count = 0
        if stream_sink is not None and stream_fields is not None:
            reaches = cls._trace_stream_reaches(
                fdir=esri_fdir,
                facc=facc_arr.astype(np.int64),
                strahler_arr=strahler_arr,
                in_deg=in_deg,
                stream_mask=stream_mask,
                gt=ref_ds.GetGeoTransform(),
                crs=utm_crs,
                transform_context=transform_context,
                ellipsoid=ellipsoid,
                dem_arr=dem_arr,
                min_reach_len=0.0,
                do_smooth=smooth_streams,
            )
            for rec in reaches:
                feat = QgsFeature(stream_fields)
                feat.setGeometry(rec["geometry"])
                feat.setAttributes(
                    [
                        rec["reach_id"],
                        rec["strahler"],
                        engine_label,
                        rec["length_m"],
                        rec["sinuosity"],
                        rec["us_acc"],
                        rec["ds_acc"],
                        rec["drop_m"],
                        rec["slope_pct"],
                    ]
                )
                stream_sink.addFeature(feat)
            reach_count = len(reaches)

        return reach_count, max_order

    def _run_native_d8_engine(
        self,
        dem_utm_path: str,
        outlet_utm_layer: QgsVectorLayer,
        snap_dist_m: float,
        stream_threshold_cells: int,
        smooth_streams: bool,
        dissolve: bool,
        utm_crs: QgsCoordinateReferenceSystem,
        context: QgsProcessingContext,
        feedback,
        out_fdir_path: str = "",
        out_facc_path: str = "",
        out_strahler_rast_path: str = "",
        stream_sink=None,
        stream_fields: QgsFields | None = None,
    ) -> list[tuple[str, QgsGeometry]]:
        from .hydro_water_spread import HydroWaterSpreadAndTerrainAlgorithm

        ds = gdal.Open(dem_utm_path, gdal.GA_ReadOnly)
        if ds is None:
            raise QgsProcessingException("Failed to open reprojected UTM DEM.")
        band = ds.GetRasterBand(1)
        nodata = band.GetNoDataValue()
        dem_arr = band.ReadAsArray().astype(np.float64)
        valid_mask = np.isfinite(dem_arr)
        if nodata is not None:
            valid_mask &= dem_arr != nodata

        filled_dem = HydroWaterSpreadAndTerrainAlgorithm._priority_flood_fill(
            dem_arr.astype(np.float32), valid_mask
        ).astype(np.float64)

        esri_fdir = self._compute_d8_flow_direction(filled_dem, valid_mask)
        facc = self._compute_flow_accumulation(esri_fdir, valid_mask)

        if out_fdir_path:
            os.makedirs(os.path.dirname(os.path.abspath(out_fdir_path)), exist_ok=True)
            fdir_out = np.where(valid_mask, esri_fdir, 0).astype(np.uint8)
            HydroWaterSpreadAndTerrainAlgorithm._write_geotiff(
                out_fdir_path, fdir_out, ds, gdal.GDT_Byte, 0
            )

        if out_facc_path:
            os.makedirs(os.path.dirname(os.path.abspath(out_facc_path)), exist_ok=True)
            facc_out = np.where(valid_mask, facc, -1).astype(np.int32)
            HydroWaterSpreadAndTerrainAlgorithm._write_geotiff(
                out_facc_path, facc_out, ds, gdal.GDT_Int32, -1
            )

        if out_strahler_rast_path or stream_sink is not None:
            ellipsoid = context.ellipsoid() or "WGS84"
            n_reaches, max_ord = self._extract_streams_and_strahler(
                esri_fdir=esri_fdir,
                facc_arr=facc.astype(np.int64),
                ref_ds=ds,
                utm_crs=utm_crs,
                transform_context=context.transformContext(),
                ellipsoid=ellipsoid,
                stream_threshold_cells=stream_threshold_cells,
                engine_label=self.ENGINE_LABELS[self.ENGINE_NATIVE_D8],
                dem_arr=filled_dem,
                smooth_streams=smooth_streams,
                out_strahler_raster_path=out_strahler_rast_path,
                stream_sink=stream_sink,
                stream_fields=stream_fields,
            )
            feedback.pushInfo(
                f"Native D8 streams: {n_reaches} reaches extracted (max Strahler order {max_ord})."
            )

        rows, cols = filled_dem.shape
        gt = ds.GetGeoTransform()
        inv_gt = gdal.InvGeoTransform(gt)
        snap_rad_cols = int(math.ceil(snap_dist_m / max(1e-6, abs(gt[1]))))
        snap_rad_rows = int(math.ceil(snap_dist_m / max(1e-6, abs(gt[5]))))

        mem_drv = gdal.GetDriverByName("MEM")
        ogr_drv = ogr_memory_driver()
        srs = osr.SpatialReference()
        srs.ImportFromWkt(ds.GetProjection())

        results = []
        for idx, feat in enumerate(outlet_utm_layer.getFeatures(), start=1):
            if feedback.isCanceled():
                raise QgsProcessingException("Processing canceled by user.")
            pt = feat.geometry().asPoint()
            col_f, row_f = gdal.ApplyGeoTransform(inv_gt, pt.x(), pt.y())
            c0, r0 = int(round(col_f)), int(round(row_f))
            if not (0 <= r0 < rows and 0 <= c0 < cols):
                feedback.pushWarning(f"Outlet {feat['outlet_name']} lies outside DEM extent; skipping.")
                continue

            r_min = max(0, r0 - snap_rad_rows)
            r_max = min(rows, r0 + snap_rad_rows + 1)
            c_min = max(0, c0 - snap_rad_cols)
            c_max = min(cols, c0 + snap_rad_cols + 1)

            sub_acc = facc[r_min:r_max, c_min:c_max]
            sub_valid = valid_mask[r_min:r_max, c_min:c_max]
            if not np.any(sub_valid):
                continue

            masked_acc = np.where(sub_valid, sub_acc, -1)
            best_flat_idx = int(np.argmax(masked_acc))
            dr_best, dc_best = divmod(best_flat_idx, masked_acc.shape[1])
            best_acc = int(masked_acc[dr_best, dc_best])

            if best_acc >= 5:
                snap_r, snap_c = r_min + dr_best, c_min + dc_best
            else:
                snap_r, snap_c = r0, c0

            ws_mask = self._delineate_watershed_mask(esri_fdir, valid_mask, snap_r, snap_c)
            if int(np.sum(ws_mask)) == 0:
                continue

            mask_ds = mem_drv.Create("", cols, rows, 1, gdal.GDT_Byte)
            mask_ds.SetGeoTransform(gt)
            mask_ds.SetProjection(ds.GetProjection())
            mask_band = mask_ds.GetRasterBand(1)
            mask_band.WriteArray(ws_mask)

            ogr_ds = ogr_drv.CreateDataSource("ws")
            ogr_layer = ogr_ds.CreateLayer("ws", srs=srs, geom_type=ogr.wkbPolygon)
            ogr_layer.CreateField(ogr.FieldDefn("val", ogr.OFTInteger))
            gdal.Polygonize(mask_band, mask_band, ogr_layer, 0, [], callback=None)

            parts = []
            for ogr_f in ogr_layer:
                if ogr_f.GetField("val") == 1:
                    g = QgsGeometry.fromWkt(ogr_f.GetGeometryRef().ExportToWkt())
                    if not g.isNull() and not g.isEmpty():
                        parts.append(g)

            mask_ds = None
            ogr_ds = None
            if parts:
                geom = QgsGeometry.unaryUnion(parts) if len(parts) > 1 else parts[0]
                geom.convertToMultiType()
                results.append((str(feat["outlet_name"]), geom))

        ds = None

        if dissolve and len(results) > 1:
            merged = QgsGeometry.unaryUnion([g for _, g in results])
            merged.convertToMultiType()
            return [("Merged_Catchment", merged)]
        return results

    def _run_grass_engine(
        self,
        dem_utm_path: str,
        outlet_utm_layer: QgsVectorLayer,
        snap_dist_m: float,
        threshold_cells: int,
        smooth_streams: bool,
        dissolve: bool,
        utm_crs: QgsCoordinateReferenceSystem,
        context: QgsProcessingContext,
        feedback,
        out_fdir_path: str = "",
        out_facc_path: str = "",
        out_strahler_rast_path: str = "",
        stream_sink=None,
        stream_fields: QgsFields | None = None,
    ) -> list[tuple[str, QgsGeometry]]:
        if QgsApplication.processingRegistry().algorithmById("grass:r.watershed") is None:
            raise QgsProcessingException(
                self.tr(
                    "GRASS GIS provider ('grass:r.watershed') is not enabled in QGIS. "
                    "Enable the GRASS plugin in Processing Options or switch Engine to 'Built-in HydroRS Native D8'."
                )
            )

        filled_dem = QgsProcessingUtils.generateTempFilename("grass_filled.tif")
        fill_dir_tmp = QgsProcessingUtils.generateTempFilename("grass_fill_dir.tif")
        fdir_tmp = QgsProcessingUtils.generateTempFilename("grass_fdir.tif")
        facc_tmp = QgsProcessingUtils.generateTempFilename("grass_facc.tif")
        stream_tmp = QgsProcessingUtils.generateTempFilename("grass_stream.tif")
        basin_tmp = QgsProcessingUtils.generateTempFilename("grass_basin.tif")

        processing.run(
            "grass:r.fill.dir",
            {
                "input": dem_utm_path,
                "format": 0,
                "output": filled_dem,
                "direction": fill_dir_tmp,
                "areas": "TEMPORARY_OUTPUT",
            },
            context=context,
            feedback=feedback,
            is_child_algorithm=True,
        )

        ws_res = processing.run(
            "grass:r.watershed",
            {
                "elevation": filled_dem,
                "threshold": threshold_cells,
                "drainage": fdir_tmp,
                "accumulation": facc_tmp,
                "stream": stream_tmp,
                "basin": basin_tmp,
                "-s": True,
                "-a": True,
            },
            context=context,
            feedback=feedback,
            is_child_algorithm=True,
        )

        grass_fdir_src = ws_res["drainage"]
        grass_facc_src = ws_res["accumulation"]
        grass_stream_src = ws_res.get("stream", "")

        if out_fdir_path:
            self._export_raster_to_destination(grass_fdir_src, out_fdir_path)
        if out_facc_path:
            self._export_raster_to_destination(grass_facc_src, out_facc_path)

        if out_strahler_rast_path or stream_sink is not None:
            fdir_ds = gdal.Open(grass_fdir_src, gdal.GA_ReadOnly)
            facc_ds = gdal.Open(grass_facc_src, gdal.GA_ReadOnly)
            if fdir_ds is not None and facc_ds is not None:
                g_dir_band = fdir_ds.GetRasterBand(1)
                g_dir_nd = g_dir_band.GetNoDataValue()
                g_dir_raw = g_dir_band.ReadAsArray().astype(np.int32)
                if g_dir_nd is not None:
                    g_dir_raw = np.where(g_dir_raw == int(g_dir_nd), 0, g_dir_raw)

                esri_fdir = self._grass_dir_to_esri_d8(g_dir_raw)

                g_acc_band = facc_ds.GetRasterBand(1)
                g_acc_nd = g_acc_band.GetNoDataValue()
                g_acc_raw = g_acc_band.ReadAsArray().astype(np.float64)
                valid_acc = np.isfinite(g_acc_raw)
                if g_acc_nd is not None and np.isfinite(g_acc_nd):
                    valid_acc &= ~np.isclose(g_acc_raw, g_acc_nd)
                facc_arr = np.where(valid_acc, np.abs(g_acc_raw), 0.0).astype(np.int64)

                explicit_mask = None
                if grass_stream_src and os.path.exists(grass_stream_src):
                    st_ds = gdal.Open(grass_stream_src, gdal.GA_ReadOnly)
                    if st_ds is not None and st_ds.RasterXSize == fdir_ds.RasterXSize and st_ds.RasterYSize == fdir_ds.RasterYSize:
                        st_band = st_ds.GetRasterBand(1)
                        st_nd = st_band.GetNoDataValue()
                        st_arr = st_band.ReadAsArray().astype(np.float64)
                        st_valid = np.isfinite(st_arr) & (st_arr > 0)
                        if st_nd is not None and np.isfinite(st_nd):
                            st_valid &= ~np.isclose(st_arr, st_nd)
                        if np.any(st_valid):
                            explicit_mask = st_valid
                    st_ds = None

                dem_arr = None
                if os.path.exists(filled_dem):
                    d_ds = gdal.Open(filled_dem, gdal.GA_ReadOnly)
                    if d_ds is not None and d_ds.RasterXSize == fdir_ds.RasterXSize and d_ds.RasterYSize == fdir_ds.RasterYSize:
                        dem_arr = d_ds.GetRasterBand(1).ReadAsArray().astype(np.float64)
                    d_ds = None

                ellipsoid = context.ellipsoid() or "WGS84"
                n_reaches, max_ord = self._extract_streams_and_strahler(
                    esri_fdir=esri_fdir,
                    facc_arr=facc_arr,
                    ref_ds=fdir_ds,
                    utm_crs=utm_crs,
                    transform_context=context.transformContext(),
                    ellipsoid=ellipsoid,
                    stream_threshold_cells=threshold_cells,
                    engine_label=self.ENGINE_LABELS[self.ENGINE_GRASS],
                    dem_arr=dem_arr,
                    smooth_streams=smooth_streams,
                    out_strahler_raster_path=out_strahler_rast_path,
                    stream_sink=stream_sink,
                    stream_fields=stream_fields,
                    explicit_stream_mask=explicit_mask,
                )
                feedback.pushInfo(
                    f"GRASS streams: {n_reaches} reaches extracted (max Strahler order {max_ord})."
                )
            fdir_ds = None
            facc_ds = None

        results = []
        for idx, feat in enumerate(outlet_utm_layer.getFeatures(), start=1):
            if feedback.isCanceled():
                raise QgsProcessingException(self.tr("Processing canceled by user."))
            pt = feat.geometry().asPoint()
            snapped_pt = self._snap_point_to_raster_max(grass_facc_src, pt, snap_dist_m)
            coord_str = f"{snapped_pt.x()},{snapped_pt.y()}"
            outlet_rast = QgsProcessingUtils.generateTempFilename(f"grass_out_{idx}.tif")
            processing.run(
                "grass:r.water.outlet",
                {
                    "input": grass_fdir_src,
                    "coordinates": coord_str,
                    "output": outlet_rast,
                },
                context=context,
                feedback=feedback,
            )
            poly_res = processing.run(
                "gdal:polygonize",
                {
                    "INPUT": outlet_rast,
                    "BAND": 1,
                    "FIELD": "DN",
                    "EIGHT_CONNECTEDNESS": True,
                    "OUTPUT": QgsProcessingUtils.generateTempFilename(f"grass_poly_{idx}.gpkg"),
                },
                context=context,
                feedback=feedback,
            )
            poly_lyr = QgsVectorLayer(poly_res["OUTPUT"], "poly", "ogr")
            parts = [
                QgsGeometry(f.geometry())
                for f in poly_lyr.getFeatures()
                if f["DN"] == 1 and not f.geometry().isEmpty()
            ]
            if parts:
                geom = QgsGeometry.unaryUnion(parts) if len(parts) > 1 else parts[0]
                geom.convertToMultiType()
                results.append((str(feat["outlet_name"]), geom))

        if dissolve and len(results) > 1:
            merged = QgsGeometry.unaryUnion([g for _, g in results])
            merged.convertToMultiType()
            return [("Merged_Catchment", merged)]
        return results

    _resolve_or_bridge_saga_cmd = staticmethod(saga_bridge.resolve_or_bridge_saga_cmd)

    _ensure_saga_nextgen_compat = staticmethod(saga_bridge.ensure_saga_nextgen_compat)

    @staticmethod
    def _create_zero_reference_raster(template_raster_path: str) -> str:
        """
        Creates a single-band zero-filled GeoTIFF matching `template_raster_path`'s
        exact grid dimensions, geotransform, and CRS so SAGA NextGen (`sagang`)
        non-optional auxiliary input grids share an identical SAGA Grid System.
        """
        src_ds = gdal.Open(template_raster_path, gdal.GA_ReadOnly)
        if src_ds is None:
            raise QgsProcessingException(
                f"Failed to open template raster for SAGA grid alignment: {template_raster_path}"
            )
        zero_path = QgsProcessingUtils.generateTempFilename("saga_zero_grid.tif")
        drv = gdal.GetDriverByName("GTiff")
        out_ds = drv.Create(
            zero_path,
            src_ds.RasterXSize,
            src_ds.RasterYSize,
            1,
            gdal.GDT_Byte,
        )
        out_ds.SetGeoTransform(src_ds.GetGeoTransform())
        out_ds.SetProjection(src_ds.GetProjection())
        out_band = out_ds.GetRasterBand(1)
        out_band.Fill(0)
        out_band.FlushCache()
        out_ds = None  # noqa: F841 - GDAL flush idiom
        src_ds = None
        return zero_path

    @staticmethod
    def _build_sagang_params(
        alg_id: str,
        base_params: dict,
        temp_prefix: str,
        alg_def=None,
        reference_raster_path: str = "",
    ) -> dict:
        """
        Builds a complete parameter dictionary for SAGA NextGen (`sagang:*`)
        algorithms in QGIS 3.44+ / 4.x, automatically populating non-optional
        destination grids (e.g., `VAL_MEAN`), non-optional auxiliary input grids
        (e.g., `ACCU_TARGET`), and default scalar/enum parameters required by
        QGIS Processing parameter validation.
        """
        saga_params = dict(base_params)
        if alg_def is None:
            alg_def = QgsApplication.processingRegistry().algorithmById(alg_id)
        if alg_def is None:
            return saga_params

        for param in alg_def.parameterDefinitions():
            pname = param.name()
            if pname in saga_params:
                continue
            ptype = param.type()
            is_optional = bool(param.flags() & Qgis.ProcessingParameterFlag.Optional)
            if isinstance(param, QgsProcessingDestinationParameter) or ptype in (
                "rasterDestination",
                "vectorDestination",
                "fileDestination",
            ):
                if not is_optional:
                    if ptype == "rasterDestination":
                        saga_params[pname] = QgsProcessingUtils.generateTempFilename(
                            f"{temp_prefix}_{pname.lower()}.sdat"
                        )
                    elif ptype == "vectorDestination":
                        saga_params[pname] = QgsProcessingUtils.generateTempFilename(
                            f"{temp_prefix}_{pname.lower()}.shp"
                        )
                    else:
                        saga_params[pname] = QgsProcessingUtils.generateTempFilename(
                            f"{temp_prefix}_{pname.lower()}.txt"
                        )
            elif isinstance(param, QgsProcessingParameterRasterLayer) or ptype == "raster":
                if not is_optional and reference_raster_path:
                    saga_params[pname] = reference_raster_path
            elif pname in ("CONVERGE", "CONVERGENCE") and param.defaultValue() is None:
                saga_params[pname] = 1.1
            elif param.defaultValue() is not None:
                saga_params[pname] = param.defaultValue()
            elif not is_optional:
                if ptype in ("number", "distance", "scale", "enum", "matrix"):
                    saga_params[pname] = 0
                elif ptype == "boolean":
                    saga_params[pname] = False
                elif ptype == "string":
                    saga_params[pname] = ""

        return saga_params

    @classmethod
    def _build_saga_upslope_params(
        cls,
        snapped_pt: QgsPointXY,
        filled_dem_path: str,
        idx: int,
        alg_def=None,
        reference_raster_path: str = "",
    ) -> dict:
        base = {
            "TARGET_PT_X": snapped_pt.x(),
            "TARGET_PT_Y": snapped_pt.y(),
            "ELEVATION": filled_dem_path,
            "METHOD": 0,
            "AREA": QgsProcessingUtils.generateTempFilename(f"saga_area_{idx}.sdat"),
        }
        return cls._build_sagang_params(
            "sagang:upslopearea",
            base,
            f"saga_area_{idx}",
            alg_def=alg_def,
            reference_raster_path=reference_raster_path,
        )

    @staticmethod
    def _binarize_positive_raster(src_raster_path: str, dst_tif_path: str) -> None:
        """Converts any positive (> 0, non-NoData) raster cells to a 0/1 uint8 mask for crisp polygonization."""
        ds = gdal.Open(src_raster_path, gdal.GA_ReadOnly)
        if ds is None:
            raise QgsProcessingException(f"Failed to open SAGA upslope raster: {src_raster_path}")
        band = ds.GetRasterBand(1)
        nodata = band.GetNoDataValue()
        arr = band.ReadAsArray().astype(np.float64)
        valid = np.isfinite(arr)
        if nodata is not None and np.isfinite(nodata):
            valid &= ~np.isclose(arr, nodata)
        mask = np.where(valid & (arr > 0.0), 1, 0).astype(np.uint8)

        drv = gdal.GetDriverByName("GTiff")
        out_ds = drv.Create(dst_tif_path, ds.RasterXSize, ds.RasterYSize, 1, gdal.GDT_Byte)
        out_ds.SetGeoTransform(ds.GetGeoTransform())
        out_ds.SetProjection(ds.GetProjection())
        out_band = out_ds.GetRasterBand(1)
        out_band.SetNoDataValue(0)
        out_band.WriteArray(mask)
        out_band.FlushCache()
        out_ds = None  # noqa: F841 - GDAL flush idiom
        ds = None

    def _run_saga_engine(
        self,
        dem_utm_path: str,
        outlet_utm_layer: QgsVectorLayer,
        snap_dist_m: float,
        threshold_cells: int,
        smooth_streams: bool,
        dissolve: bool,
        utm_crs: QgsCoordinateReferenceSystem,
        context: QgsProcessingContext,
        feedback,
        out_fdir_path: str = "",
        out_facc_path: str = "",
        out_strahler_rast_path: str = "",
        stream_sink=None,
        stream_fields: QgsFields | None = None,
    ) -> list[tuple[str, QgsGeometry]]:
        saga_ok, saga_detail = self._ensure_saga_nextgen_compat()

        provider_missing = QgsApplication.processingRegistry().algorithmById("sagang:upslopearea") is None
        if provider_missing or not saga_ok:
            reason = (
                "the 'SAGA NextGen' Processing provider (sagang:*) is not installed/enabled - install the "
                "'Processing Saga NextGen' plugin"
                if provider_missing
                else f"saga_cmd is unavailable ({saga_detail})"
            )
            feedback.pushWarning(
                f"SAGA engine cannot run: {reason}. "
                "Falling back to Built-in HydroRS Native D8 (Priority-Flood depression filling + D8 routing)..."
            )
            self._effective_engine = self.ENGINE_NATIVE_D8
            return self._run_native_d8_engine(
                dem_utm_path=dem_utm_path,
                outlet_utm_layer=outlet_utm_layer,
                snap_dist_m=snap_dist_m,
                stream_threshold_cells=threshold_cells,
                smooth_streams=smooth_streams,
                dissolve=dissolve,
                utm_crs=utm_crs,
                context=context,
                feedback=feedback,
                out_fdir_path=out_fdir_path,
                out_facc_path=out_facc_path,
                out_strahler_rast_path=out_strahler_rast_path,
                stream_sink=stream_sink,
                stream_fields=stream_fields,
            )

        zero_ref_path = self._create_zero_reference_raster(dem_utm_path)

        fill_alg_def = QgsApplication.processingRegistry().algorithmById("sagang:fillsinksxxlwangliu")
        fill_base = {
            "ELEV": dem_utm_path,
            "FILLED": QgsProcessingUtils.generateTempFilename("saga_filled.sdat"),
            "MINSLOPE": 0.01,
        }
        if fill_alg_def is not None and any(p.name() == "FDIR" for p in fill_alg_def.parameterDefinitions()):
            fill_base["FDIR"] = QgsProcessingUtils.generateTempFilename("saga_fdir.sdat")

        fill_params = self._build_sagang_params(
            "sagang:fillsinksxxlwangliu",
            fill_base,
            "saga_fill",
            alg_def=fill_alg_def,
            reference_raster_path=zero_ref_path,
        )
        sinks_res = processing.run(
            "sagang:fillsinksxxlwangliu",
            fill_params,
            context=context,
            feedback=feedback,
            is_child_algorithm=True,
        )

        facc_params = self._build_sagang_params(
            "sagang:flowaccumulationtopdown",
            {
                "ELEVATION": sinks_res["FILLED"],
                "METHOD": 0,
                "FLOW": QgsProcessingUtils.generateTempFilename("saga_facc.sdat"),
            },
            "saga_facc",
            reference_raster_path=zero_ref_path,
        )
        facc_res = processing.run(
            "sagang:flowaccumulationtopdown",
            facc_params,
            context=context,
            feedback=feedback,
            is_child_algorithm=True,
        )

        saga_fdir_src = sinks_res.get("FDIR", "")
        saga_facc_src = facc_res["FLOW"]

        if out_fdir_path and saga_fdir_src and os.path.exists(saga_fdir_src):
            self._export_raster_to_destination(saga_fdir_src, out_fdir_path)
        if out_facc_path and saga_facc_src and os.path.exists(saga_facc_src):
            self._export_raster_to_destination(saga_facc_src, out_facc_path)

        if (
            out_strahler_rast_path
            or stream_sink is not None
            or (out_fdir_path and not (saga_fdir_src and os.path.exists(saga_fdir_src)))
        ):
            filled_ds = gdal.Open(sinks_res["FILLED"], gdal.GA_ReadOnly)
            facc_ds = gdal.Open(saga_facc_src, gdal.GA_ReadOnly)
            if filled_ds is not None and facc_ds is not None:
                filled_band = filled_ds.GetRasterBand(1)
                filled_nd = filled_band.GetNoDataValue()
                filled_arr = filled_band.ReadAsArray().astype(np.float64)
                valid_dem = np.isfinite(filled_arr)
                if filled_nd is not None and np.isfinite(filled_nd):
                    valid_dem &= ~np.isclose(filled_arr, filled_nd)

                esri_fdir = None
                if saga_fdir_src and os.path.exists(saga_fdir_src):
                    sdir_ds = gdal.Open(saga_fdir_src, gdal.GA_ReadOnly)
                    if sdir_ds is not None and sdir_ds.RasterXSize == filled_ds.RasterXSize and sdir_ds.RasterYSize == filled_ds.RasterYSize:
                        sdir_band = sdir_ds.GetRasterBand(1)
                        sdir_nd = sdir_band.GetNoDataValue()
                        sdir_raw = sdir_band.ReadAsArray().astype(np.float64)
                        sdir_valid = np.isfinite(sdir_raw)
                        if sdir_nd is not None and np.isfinite(sdir_nd):
                            sdir_valid &= ~np.isclose(sdir_raw, sdir_nd)
                        sdir_int = np.where(sdir_valid, sdir_raw.astype(np.int32), -1)
                        esri_fdir = self._saga_dir_to_esri_d8(sdir_int)
                    sdir_ds = None

                if esri_fdir is None or not np.any(esri_fdir > 0):
                    esri_fdir = self._compute_d8_flow_direction(filled_arr, valid_dem)
                    if out_fdir_path:
                        from .hydro_water_spread import HydroWaterSpreadAndTerrainAlgorithm
                        os.makedirs(os.path.dirname(os.path.abspath(out_fdir_path)), exist_ok=True)
                        HydroWaterSpreadAndTerrainAlgorithm._write_geotiff(
                            out_fdir_path, esri_fdir, filled_ds, gdal.GDT_Byte, 0
                        )

                sacc_band = facc_ds.GetRasterBand(1)
                sacc_nd = sacc_band.GetNoDataValue()
                sacc_raw = sacc_band.ReadAsArray().astype(np.float64)
                sacc_valid = np.isfinite(sacc_raw)
                if sacc_nd is not None and np.isfinite(sacc_nd):
                    sacc_valid &= ~np.isclose(sacc_raw, sacc_nd)

                gt = filled_ds.GetGeoTransform()
                cell_area = abs(gt[1] * gt[5])
                clean_acc = np.where(sacc_valid & (sacc_raw > 0), sacc_raw, 0.0)
                if cell_area > 1.0 and np.any(clean_acc > 0) and float(np.nanmin(clean_acc[clean_acc > 0])) >= cell_area * 0.9:
                    facc_cells = np.rint(clean_acc / cell_area).astype(np.int64)
                else:
                    facc_cells = np.rint(clean_acc).astype(np.int64)

                ellipsoid = context.ellipsoid() or "WGS84"
                n_reaches, max_ord = self._extract_streams_and_strahler(
                    esri_fdir=esri_fdir,
                    facc_arr=facc_cells,
                    ref_ds=filled_ds,
                    utm_crs=utm_crs,
                    transform_context=context.transformContext(),
                    ellipsoid=ellipsoid,
                    stream_threshold_cells=threshold_cells,
                    engine_label=self.ENGINE_LABELS[self.ENGINE_SAGA],
                    dem_arr=filled_arr,
                    smooth_streams=smooth_streams,
                    out_strahler_raster_path=out_strahler_rast_path,
                    stream_sink=stream_sink,
                    stream_fields=stream_fields,
                )
                feedback.pushInfo(
                    f"SAGA streams: {n_reaches} reaches extracted (max Strahler order {max_ord})."
                )
            filled_ds = None
            facc_ds = None

        results = []
        for idx, feat in enumerate(outlet_utm_layer.getFeatures(), start=1):
            if feedback.isCanceled():
                raise QgsProcessingException(self.tr("Processing canceled by user."))
            pt = feat.geometry().asPoint()
            snapped_pt = self._snap_point_to_raster_max(saga_facc_src, pt, snap_dist_m)
            saga_params = self._build_saga_upslope_params(
                snapped_pt,
                sinks_res["FILLED"],
                idx,
                reference_raster_path=zero_ref_path,
            )
            upslope_res = processing.run(
                "sagang:upslopearea",
                saga_params,
                context=context,
                feedback=feedback,
                is_child_algorithm=True,
            )

            bin_mask_tif = QgsProcessingUtils.generateTempFilename(f"saga_mask_{idx}.tif")
            self._binarize_positive_raster(upslope_res["AREA"], bin_mask_tif)

            poly_res = processing.run(
                "gdal:polygonize",
                {
                    "INPUT": bin_mask_tif,
                    "BAND": 1,
                    "FIELD": "DN",
                    "EIGHT_CONNECTEDNESS": True,
                    "OUTPUT": QgsProcessingUtils.generateTempFilename(f"saga_poly_{idx}.gpkg"),
                },
                context=context,
                feedback=feedback,
            )
            poly_lyr = QgsVectorLayer(poly_res["OUTPUT"], "poly", "ogr")
            parts = [
                QgsGeometry(f.geometry())
                for f in poly_lyr.getFeatures()
                if f["DN"] == 1 and not f.geometry().isEmpty()
            ]
            if parts:
                geom = QgsGeometry.unaryUnion(parts) if len(parts) > 1 else parts[0]
                geom.convertToMultiType()
                results.append((str(feat["outlet_name"]), geom))

        if dissolve and len(results) > 1:
            merged = QgsGeometry.unaryUnion([g for _, g in results])
            merged.convertToMultiType()
            return [("Merged_Catchment", merged)]
        return results

    @staticmethod
    def _snap_point_to_raster_max(raster_path: str, pt: QgsPointXY, radius_m: float) -> QgsPointXY:
        if radius_m <= 0.0:
            return pt
        ds = gdal.Open(raster_path, gdal.GA_ReadOnly)
        if ds is None:
            return pt
        gt = ds.GetGeoTransform()
        inv_gt = gdal.InvGeoTransform(gt)
        band = ds.GetRasterBand(1)
        nodata = band.GetNoDataValue()
        arr = band.ReadAsArray().astype(np.float64)
        rows, cols = arr.shape
        c0, r0 = gdal.ApplyGeoTransform(inv_gt, pt.x(), pt.y())
        c0, r0 = int(round(c0)), int(round(r0))
        rad_c = int(math.ceil(radius_m / abs(gt[1])))
        rad_r = int(math.ceil(radius_m / abs(gt[5])))
        r_min, r_max = max(0, r0 - rad_r), min(rows, r0 + rad_r + 1)
        c_min, c_max = max(0, c0 - rad_c), min(cols, c0 + rad_c + 1)
        if r_min >= r_max or c_min >= c_max:
            ds = None
            return pt
        sub = arr[r_min:r_max, c_min:c_max]
        valid = np.isfinite(sub)
        if nodata is not None and np.isfinite(nodata):
            valid &= ~np.isclose(sub, nodata)
        if not np.any(valid):
            ds = None
            return pt
        sub_clean = np.where(valid, sub, -np.inf)
        best_idx = int(np.argmax(sub_clean))
        dr, dc = divmod(best_idx, sub.shape[1])
        best_r, best_c = r_min + dr, c_min + dc
        ds = None
        x = gt[0] + (best_c + 0.5) * gt[1]
        y = gt[3] + (best_r + 0.5) * gt[5]
        return QgsPointXY(x, y)

    @staticmethod
    def _build_stream_fields() -> QgsFields:
        fields = QgsFields()
        fields.append(QgsField("reach_id", QMetaType.Type.Int))
        fields.append(QgsField("strahler", QMetaType.Type.Int))
        fields.append(QgsField("engine", QMetaType.Type.QString))
        fields.append(QgsField("length_m", QMetaType.Type.Double))
        fields.append(QgsField("sinuosity", QMetaType.Type.Double))
        fields.append(QgsField("us_acc", QMetaType.Type.Int))
        fields.append(QgsField("ds_acc", QMetaType.Type.Int))
        fields.append(QgsField("drop_m", QMetaType.Type.Double))
        fields.append(QgsField("slope_pct", QMetaType.Type.Double))
        return fields

    def _process(self, parameters, context, feedback):

        dem_layer = self.parameterAsRasterLayer(parameters, self.DEM_LAYER, context)
        if not dem_layer or not dem_layer.isValid():
            raise QgsProcessingException(self.tr("A valid input DEM raster is required."))

        source_mode = self.parameterAsEnum(parameters, self.OUTLET_SOURCE_MODE, context)
        engine = self.parameterAsEnum(parameters, self.ENGINE, context)
        self._effective_engine = engine
        target_crs = self.parameterAsCrs(parameters, self.TARGET_UTM_CRS, context)
        snap_dist_m = self.parameterAsDouble(parameters, self.SNAP_DISTANCE_M, context)

        if self.STREAM_THRESHOLD_CELLS in parameters and parameters[self.STREAM_THRESHOLD_CELLS] is not None:
            stream_thresh = self.parameterAsInt(parameters, self.STREAM_THRESHOLD_CELLS, context)
        elif self.GRASS_THRESHOLD_CELLS in parameters and parameters[self.GRASS_THRESHOLD_CELLS] is not None:
            stream_thresh = self.parameterAsInt(parameters, self.GRASS_THRESHOLD_CELLS, context)
        else:
            stream_thresh = 500

        smooth_streams = self.parameterAsBoolean(parameters, self.SMOOTH_STREAMS, context)
        dissolve = self.parameterAsBoolean(parameters, self.DISSOLVE_OUTPUT, context)

        out_fdir_path = self.parameterAsOutputLayer(parameters, self.OUTPUT_FLOW_DIR, context) or ""
        out_facc_path = self.parameterAsOutputLayer(parameters, self.OUTPUT_FLOW_ACC, context) or ""
        out_strahler_rast_path = self.parameterAsOutputLayer(parameters, self.OUTPUT_STRAHLER_RASTER, context) or ""

        if target_crs.isValid() and not target_crs.isGeographic():
            utm_crs = target_crs
        else:
            utm_crs = self._detect_utm_crs(dem_layer, context.transformContext())

        feedback.pushInfo(f"Using metric projected CRS: {utm_crs.authid()} ({utm_crs.description()})")

        if source_mode == 0:
            pt_source = self.parameterAsSource(parameters, self.OUTLET_POINT_LAYER, context)
            if not pt_source:
                raise QgsProcessingException(self.tr("Outlet Point Layer is required in Point Layer mode."))
            name_hint = self.parameterAsString(parameters, self.OUTLET_NAME_FIELD, context).strip()
            raw_outlets = []
            for idx, feat in enumerate(pt_source.getFeatures(), start=1):
                g = feat.geometry()
                if g.isNull() or g.isEmpty():
                    continue
                pt = g.asMultiPoint()[0] if g.isMultipart() else g.asPoint()
                label = str(feat[name_hint]) if (name_hint and name_hint in feat.fields().names()) else f"Outlet_{idx}"
                raw_outlets.append((label, pt))
            if not raw_outlets:
                raise QgsProcessingException(self.tr("Outlet Point Layer contains no valid points."))
            outlet_utm_layer = self._build_utm_outlet_layer(
                raw_outlets, pt_source.sourceCrs(), utm_crs, context.transformContext()
            )
        else:
            csv_path = self.parameterAsFile(parameters, self.OUTLET_CSV, context)
            csv_crs = self.parameterAsCrs(parameters, self.OUTLET_CSV_CRS, context)
            if not csv_crs.isValid():
                csv_crs = QgsCoordinateReferenceSystem("EPSG:4326")
            x_hint = self.parameterAsString(parameters, self.OUTLET_X_FIELD, context)
            y_hint = self.parameterAsString(parameters, self.OUTLET_Y_FIELD, context)
            name_hint = self.parameterAsString(parameters, self.OUTLET_NAME_FIELD, context)
            raw_outlets = self._parse_csv_outlets(csv_path, csv_crs, x_hint, y_hint, name_hint)
            outlet_utm_layer = self._build_utm_outlet_layer(
                raw_outlets, csv_crs, utm_crs, context.transformContext()
            )

        feedback.setProgress(15)

        if dem_layer.crs() != utm_crs:
            feedback.pushInfo(f"Reprojecting DEM to {utm_crs.authid()}...")
            dem_utm_path = QgsProcessingUtils.generateTempFilename("dem_utm.tif")
            warp_res = processing.run(
                "gdal:warpreproject",
                {
                    "INPUT": dem_layer.source(),
                    "SOURCE_CRS": dem_layer.crs(),
                    "TARGET_CRS": utm_crs,
                    "RESAMPLING": 1,
                    "DATA_TYPE": 0,
                    "OUTPUT": dem_utm_path,
                },
                context=context,
                feedback=feedback,
            )
            dem_utm_path = warp_res["OUTPUT"]
        else:
            dem_utm_path = dem_layer.source()

        stream_fields = self._build_stream_fields()
        stream_sink, stream_dest_id = self.parameterAsSink(
            parameters,
            self.OUTPUT_STREAM_NETWORK,
            context,
            stream_fields,
            Qgis.WkbType.LineString,
            utm_crs,
        )

        feedback.setProgress(35)

        if engine == self.ENGINE_NATIVE_D8:
            feedback.pushInfo(self.tr("Delineating catchments & streams via Built-in HydroRS Native D8 engine..."))
            catchments = self._run_native_d8_engine(
                dem_utm_path=dem_utm_path,
                outlet_utm_layer=outlet_utm_layer,
                snap_dist_m=snap_dist_m,
                stream_threshold_cells=stream_thresh,
                smooth_streams=smooth_streams,
                dissolve=dissolve,
                utm_crs=utm_crs,
                context=context,
                feedback=feedback,
                out_fdir_path=out_fdir_path,
                out_facc_path=out_facc_path,
                out_strahler_rast_path=out_strahler_rast_path,
                stream_sink=stream_sink,
                stream_fields=stream_fields,
            )
        elif engine == self.ENGINE_GRASS:
            feedback.pushInfo(self.tr("Delineating catchments & streams via GRASS GIS engine..."))
            catchments = self._run_grass_engine(
                dem_utm_path=dem_utm_path,
                outlet_utm_layer=outlet_utm_layer,
                snap_dist_m=snap_dist_m,
                threshold_cells=stream_thresh,
                smooth_streams=smooth_streams,
                dissolve=dissolve,
                utm_crs=utm_crs,
                context=context,
                feedback=feedback,
                out_fdir_path=out_fdir_path,
                out_facc_path=out_facc_path,
                out_strahler_rast_path=out_strahler_rast_path,
                stream_sink=stream_sink,
                stream_fields=stream_fields,
            )
        else:
            feedback.pushInfo(self.tr("Delineating catchments & streams via SAGA NextGen engine..."))
            catchments = self._run_saga_engine(
                dem_utm_path=dem_utm_path,
                outlet_utm_layer=outlet_utm_layer,
                snap_dist_m=snap_dist_m,
                threshold_cells=stream_thresh,
                smooth_streams=smooth_streams,
                dissolve=dissolve,
                utm_crs=utm_crs,
                context=context,
                feedback=feedback,
                out_fdir_path=out_fdir_path,
                out_facc_path=out_facc_path,
                out_strahler_rast_path=out_strahler_rast_path,
                stream_sink=stream_sink,
                stream_fields=stream_fields,
            )

        if not catchments:
            raise QgsProcessingException(self.tr("No catchment polygons were delineated for the supplied outlet(s)."))

        feedback.setProgress(80)

        wgs84_crs = QgsCoordinateReferenceSystem("EPSG:4326")
        utm_to_wgs84 = QgsCoordinateTransform(utm_crs, wgs84_crs, context.transformContext())
        da_utm = QgsDistanceArea()
        da_utm.setSourceCrs(utm_crs, context.transformContext())
        da_utm.setEllipsoid(utm_crs.ellipsoidAcronym() or "WGS84")

        fields = QgsFields()
        fields.append(QgsField("ws_id", QMetaType.Type.Int))
        fields.append(QgsField("outlet_name", QMetaType.Type.QString))
        fields.append(QgsField("utm_crs", QMetaType.Type.QString))
        fields.append(QgsField("engine", QMetaType.Type.QString))
        fields.append(QgsField("area_m2", QMetaType.Type.Double))
        fields.append(QgsField("area_ha", QMetaType.Type.Double))
        fields.append(QgsField("area_km2", QMetaType.Type.Double))
        fields.append(QgsField("ellip_km2", QMetaType.Type.Double))
        fields.append(QgsField("perim_km", QMetaType.Type.Double))

        utm_sink, utm_dest_id = self.parameterAsSink(
            parameters,
            self.OUTPUT_CATCHMENT_UTM,
            context,
            fields,
            Qgis.WkbType.MultiPolygon,
            utm_crs,
        )
        wgs_sink, wgs_dest_id = self.parameterAsSink(
            parameters,
            self.OUTPUT_CATCHMENT_WGS84,
            context,
            fields,
            Qgis.WkbType.MultiPolygon,
            wgs84_crs,
        )
        if utm_sink is None or wgs_sink is None:
            raise QgsProcessingException(self.tr("Could not create UTM or WGS84 catchment output sinks."))

        eng_label = self.ENGINE_LABELS.get(getattr(self, "_effective_engine", engine), "Native_D8")
        for idx, (label, geom_utm) in enumerate(catchments, start=1):
            planar_m2 = float(geom_utm.area())
            ellip_m2 = float(da_utm.measureArea(geom_utm))
            perim_m = float(geom_utm.length())

            attrs = [
                idx,
                label,
                utm_crs.authid(),
                eng_label,
                round(planar_m2, 2),
                round(planar_m2 / 10000.0, 4),
                round(planar_m2 / 1_000_000.0, 6),
                round(ellip_m2 / 1_000_000.0, 6),
                round(perim_m / 1000.0, 3),
            ]
            f_utm = QgsFeature(fields)
            f_utm.setGeometry(geom_utm)
            f_utm.setAttributes(attrs)
            utm_sink.addFeature(f_utm)

            geom_wgs = QgsGeometry(geom_utm)
            geom_wgs.transform(utm_to_wgs84)
            f_wgs = QgsFeature(fields)
            f_wgs.setGeometry(geom_wgs)
            f_wgs.setAttributes(attrs)
            wgs_sink.addFeature(f_wgs)

            feedback.pushInfo(
                f"Catchment {idx} ({label}) [{eng_label}]: Planar = {planar_m2 / 1e6:.4f} km2 "
                    f"({planar_m2 / 10000.0:.2f} ha) | Ellipsoidal = {ellip_m2 / 1e6:.4f} km2"
            )

        attach_qml_style(context, utm_dest_id, "watersheds.qml")
        attach_qml_style(context, wgs_dest_id, "watersheds.qml")
        if stream_dest_id:
            attach_qml_style(context, stream_dest_id, "strahler_streams.qml")

        feedback.setProgress(100)

        output_dict = {
            self.OUTPUT_CATCHMENT_UTM: utm_dest_id,
            self.OUTPUT_CATCHMENT_WGS84: wgs_dest_id,
        }
        if out_fdir_path:
            output_dict[self.OUTPUT_FLOW_DIR] = out_fdir_path
        if out_facc_path:
            output_dict[self.OUTPUT_FLOW_ACC] = out_facc_path
        if stream_dest_id:
            output_dict[self.OUTPUT_STREAM_NETWORK] = stream_dest_id
        if out_strahler_rast_path:
            output_dict[self.OUTPUT_STRAHLER_RASTER] = out_strahler_rast_path

        return output_dict
