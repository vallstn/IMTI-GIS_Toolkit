import csv
import os
import numpy as np
from qgis.PyQt.QtCore import QMetaType
from qgis.core import (
    Qgis,
    QgsDistanceArea,
    QgsFeature,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsProcessingException,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterFile,
    QgsProcessingParameterNumber,
    QgsProcessingParameterRasterLayer,
)

from ..styles import attach_qml_style
from .base import HydroAlgorithmBase
from ..widgets.hypsometric_dock import compute_elevation_area_storage


class HydroTankWaterBalanceAlgorithm(HydroAlgorithmBase):
    CATCHMENT_LAYER = "CATCHMENT_LAYER"
    TANK_LAYER = "TANK_LAYER"
    DEM_LAYER = "DEM_LAYER"
    RAINFALL_CSV = "RAINFALL_CSV"
    RUNOFF_COEFF = "RUNOFF_COEFF"
    PAN_COEFF = "PAN_COEFF"
    DEFAULT_EVAP_MM = "DEFAULT_EVAP_MM"
    MONTHLY_DEMAND_HAM = "MONTHLY_DEMAND_HAM"
    INITIAL_STORAGE_PCT = "INITIAL_STORAGE_PCT"
    CONTOUR_STEP_M = "CONTOUR_STEP_M"
    OUTPUT_MONTHLY_TABLE = "OUTPUT_MONTHLY_TABLE"
    OUTPUT_TANK_SUMMARY = "OUTPUT_TANK_SUMMARY"

    def createInstance(self):
        return HydroTankWaterBalanceAlgorithm()

    def name(self):
        return "tank_monthly_water_balance"

    def displayName(self):
        return self.tr("Tank Monthly Water Balance & Storage Yield Simulation")

    def shortHelpString(self):
        return self.tr(
            "Simulates a month-by-month reservoir water balance by combining the delineated "
            "catchment area, monthly rainfall CSV time series, runoff coefficient, and the "
            "tank's DEM-derived conic-frustum Elevation-Area-Storage rating curve. Computes "
            "catchment runoff inflow, direct tank rainfall, dynamic-area open-water evaporation, "
            "irrigation/domestic supply satisfaction, deficits, surplus spills, and end-of-month "
            "storage levels."
        )

    def initAlgorithm(self, config=None):
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                self.CATCHMENT_LAYER,
                self.tr("Delineated Catchment Polygon Layer"),
                types=[Qgis.ProcessingSourceType.VectorPolygon],
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSource(
                self.TANK_LAYER,
                self.tr("Tank / Reservoir Boundary Polygon Layer"),
                types=[Qgis.ProcessingSourceType.VectorPolygon],
            )
        )
        self.addParameter(
            QgsProcessingParameterRasterLayer(
                self.DEM_LAYER,
                self.tr("Digital Elevation Model (DEM for Tank Elevation-Area-Storage Curve)"),
            )
        )
        self.addParameter(
            QgsProcessingParameterFile(
                self.RAINFALL_CSV,
                self.tr("Monthly Climate & Demand CSV (columns: month, rainfall_mm, [evap_mm], [demand_ham])"),
                behavior=Qgis.ProcessingFileParameterBehavior.File,
                fileFilter="CSV Files (*.csv *.txt);;All Files (*.*)",
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.RUNOFF_COEFF,
                self.tr("Catchment Runoff Coefficient (0.0 - 1.0)"),
                type=Qgis.ProcessingNumberParameterType.Double,
                defaultValue=0.25,
                minValue=0.0,
                maxValue=1.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.PAN_COEFF,
                self.tr("Open-Water Pan Evaporation Coefficient (Kp)"),
                type=Qgis.ProcessingNumberParameterType.Double,
                defaultValue=0.80,
                minValue=0.1,
                maxValue=1.5,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.DEFAULT_EVAP_MM,
                self.tr("Fallback Monthly Pan Evaporation (mm/month, if evap_mm not in CSV)"),
                type=Qgis.ProcessingNumberParameterType.Double,
                defaultValue=150.0,
                minValue=0.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.MONTHLY_DEMAND_HAM,
                self.tr("Fallback Monthly Water Demand (ha-m/month, if demand not in CSV)"),
                type=Qgis.ProcessingNumberParameterType.Double,
                defaultValue=1.50,
                minValue=0.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.INITIAL_STORAGE_PCT,
                self.tr("Initial Tank Storage (% of Gross Full-Tank Capacity)"),
                type=Qgis.ProcessingNumberParameterType.Double,
                defaultValue=25.0,
                minValue=0.0,
                maxValue=100.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterNumber(
                self.CONTOUR_STEP_M,
                self.tr("Tank Rating Curve Elevation Interval (meters)"),
                type=Qgis.ProcessingNumberParameterType.Double,
                defaultValue=0.25,
                minValue=0.05,
                maxValue=10.0,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUTPUT_MONTHLY_TABLE,
                self.tr("Monthly Tank Water Balance Table"),
                type=Qgis.ProcessingSourceType.Vector,
            )
        )
        self.addParameter(
            QgsProcessingParameterFeatureSink(
                self.OUTPUT_TANK_SUMMARY,
                self.tr("Tank Annual Water Balance Summary Polygon"),
                type=Qgis.ProcessingSourceType.VectorPolygon,
            )
        )

    @staticmethod
    def _parse_climate_csv(
        csv_path: str, default_evap_mm: float, default_demand_ham: float
    ) -> list[dict]:
        if not csv_path or not os.path.exists(csv_path):
            raise QgsProcessingException(f"Rainfall CSV file not found: {csv_path}")

        with open(csv_path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            if not reader.fieldnames:
                raise QgsProcessingException("Rainfall CSV header is empty.")
            rows = list(reader)

        if not rows:
            raise QgsProcessingException("Rainfall CSV contains no rows.")

        rain_keys = ("rainfall_mm", "rain_mm", "rainfall", "precip_mm", "precipitation_mm")
        evap_keys = ("evap_mm", "et_mm", "pet_mm", "evaporation_mm", "pan_evap_mm")
        demand_ham_keys = ("demand_ham", "withdrawal_ham", "draft_ham")
        demand_m3_keys = ("demand_m3", "withdrawal_m3", "draft_m3")
        month_keys = ("month", "month_name", "date", "period")

        records = []
        for idx, raw in enumerate(rows, start=1):
            norm = {
                k.strip().lower(): (v.strip() if v is not None else "")
                for k, v in raw.items()
                if k
            }
            r_col = next((k for k in rain_keys if k in norm and norm[k] != ""), None)
            if r_col is None:
                raise QgsProcessingException(
                    f"No rainfall column found in CSV row {idx}. Expected one of: {rain_keys}"
                )

            m_col = next((k for k in month_keys if k in norm and norm[k] != ""), None)
            month_label = norm[m_col] if m_col else f"Month_{idx}"
            rain_mm = float(norm[r_col])

            e_col = next((k for k in evap_keys if k in norm and norm[k] != ""), None)
            evap_mm = float(norm[e_col]) if e_col else float(default_evap_mm)

            d_ham_col = next((k for k in demand_ham_keys if k in norm and norm[k] != ""), None)
            d_m3_col = next((k for k in demand_m3_keys if k in norm and norm[k] != ""), None)
            if d_ham_col:
                demand_m3 = float(norm[d_ham_col]) * 10000.0
            elif d_m3_col:
                demand_m3 = float(norm[d_m3_col])
            else:
                demand_m3 = float(default_demand_ham) * 10000.0

            records.append(
                {
                    "step_idx": idx,
                    "month_label": month_label,
                    "rainfall_mm": max(0.0, rain_mm),
                    "evap_mm": max(0.0, evap_mm),
                    "demand_m3": max(0.0, demand_m3),
                }
            )
        return records

    @staticmethod
    def _measure_layer_area_m2(source, context) -> float:
        da = QgsDistanceArea()
        crs = source.sourceCrs()
        da.setSourceCrs(crs, context.transformContext())
        ellipsoid = context.ellipsoid()
        da.setEllipsoid(ellipsoid or crs.ellipsoidAcronym() or "WGS84")
        total_m2 = 0.0
        for feat in source.getFeatures():
            geom = feat.geometry()
            if not geom.isNull() and not geom.isEmpty():
                total_m2 += float(da.measureArea(geom))
        return total_m2

    def _process(self, parameters, context, feedback):

        catch_source = self.parameterAsSource(parameters, self.CATCHMENT_LAYER, context)
        tank_source = self.parameterAsSource(parameters, self.TANK_LAYER, context)
        dem_layer = self.parameterAsRasterLayer(parameters, self.DEM_LAYER, context)
        rain_csv = self.parameterAsFile(parameters, self.RAINFALL_CSV, context)

        if not catch_source or not tank_source or not dem_layer or not dem_layer.isValid():
            raise QgsProcessingException(
                self.tr("Catchment polygon, Tank polygon, and valid DEM raster are all required.")
            )

        runoff_c = self.parameterAsDouble(parameters, self.RUNOFF_COEFF, context)
        pan_kp = self.parameterAsDouble(parameters, self.PAN_COEFF, context)
        default_evap_mm = self.parameterAsDouble(parameters, self.DEFAULT_EVAP_MM, context)
        monthly_demand_ham = self.parameterAsDouble(parameters, self.MONTHLY_DEMAND_HAM, context)
        init_pct = self.parameterAsDouble(parameters, self.INITIAL_STORAGE_PCT, context)
        step_m = self.parameterAsDouble(parameters, self.CONTOUR_STEP_M, context)

        catch_area_m2 = self._measure_layer_area_m2(catch_source, context)
        if catch_area_m2 <= 0.0:
            raise QgsProcessingException(self.tr("Catchment polygon area must be greater than zero."))

        tank_geoms = [
            QgsGeometry(f.geometry())
            for f in tank_source.getFeatures()
            if not f.geometry().isNull() and not f.geometry().isEmpty()
        ]
        if not tank_geoms:
            raise QgsProcessingException(self.tr("Tank boundary layer contains no valid polygons."))

        tank_geom = QgsGeometry.unaryUnion(tank_geoms) if len(tank_geoms) > 1 else tank_geoms[0]
        tank_geom.convertToMultiType()

        feedback.setProgress(15)
        feedback.pushInfo(self.tr("Computing tank Elevation-Area-Storage rating curve from DEM..."))
        rating_curve = compute_elevation_area_storage(
            dem_path=dem_layer.source(),
            polygon_geom=tank_geom,
            polygon_crs=tank_source.sourceCrs(),
            step_m=step_m,
        )
        if len(rating_curve) < 2:
            raise QgsProcessingException(
                self.tr("Tank DEM relief is too flat for the selected contour step; decrease Contour Interval.")
            )

        vol_curve = np.array([r["cum_vol_m3"] for r in rating_curve], dtype=np.float64)
        area_curve = np.array([r["area_m2"] for r in rating_curve], dtype=np.float64)
        elev_curve = np.array([r["elevation_m"] for r in rating_curve], dtype=np.float64)

        gross_cap_m3 = float(vol_curve[-1])
        max_tank_area_m2 = float(area_curve[-1])
        bed_elev_m = float(elev_curve[0])
        ft_elev_m = float(elev_curve[-1])
        if gross_cap_m3 <= 0.0:
            raise QgsProcessingException(self.tr("Computed gross tank storage capacity is zero."))

        feedback.pushInfo(
            f"Catchment: {catch_area_m2 / 10000.0:.2f} ha | "
                f"Tank Full Spread: {max_tank_area_m2 / 10000.0:.2f} ha | "
                f"Gross Capacity: {gross_cap_m3 / 10000.0:.2f} ha-m ({gross_cap_m3 / 1e6:.4f} MCM)"
        )

        feedback.setProgress(35)
        climate_series = self._parse_climate_csv(rain_csv, default_evap_mm, monthly_demand_ham)

        table_fields = QgsFields()
        table_fields.append(QgsField("step_idx", QMetaType.Type.Int))
        table_fields.append(QgsField("month_label", QMetaType.Type.QString))
        table_fields.append(QgsField("rainfall_mm", QMetaType.Type.Double))
        table_fields.append(QgsField("evap_mm", QMetaType.Type.Double))
        table_fields.append(QgsField("start_stor_m3", QMetaType.Type.Double))
        table_fields.append(QgsField("catch_inflow_m3", QMetaType.Type.Double))
        table_fields.append(QgsField("direct_rain_m3", QMetaType.Type.Double))
        table_fields.append(QgsField("total_inflow_m3", QMetaType.Type.Double))
        table_fields.append(QgsField("evap_loss_m3", QMetaType.Type.Double))
        table_fields.append(QgsField("demand_req_m3", QMetaType.Type.Double))
        table_fields.append(QgsField("supply_act_m3", QMetaType.Type.Double))
        table_fields.append(QgsField("deficit_m3", QMetaType.Type.Double))
        table_fields.append(QgsField("spill_m3", QMetaType.Type.Double))
        table_fields.append(QgsField("end_stor_m3", QMetaType.Type.Double))
        table_fields.append(QgsField("end_stor_ham", QMetaType.Type.Double))
        table_fields.append(QgsField("end_stor_mcm", QMetaType.Type.Double))
        table_fields.append(QgsField("end_stage_m", QMetaType.Type.Double))
        table_fields.append(QgsField("end_area_ha", QMetaType.Type.Double))
        table_fields.append(QgsField("fill_pct", QMetaType.Type.Double))

        table_sink, table_dest_id = self.parameterAsSink(
            parameters,
            self.OUTPUT_MONTHLY_TABLE,
            context,
            table_fields,
            Qgis.WkbType.NoGeometry,
        )
        if table_sink is None:
            raise QgsProcessingException(self.tr("Could not create monthly water balance table sink."))

        summary_fields = QgsFields()
        summary_fields.append(QgsField("catch_area_ha", QMetaType.Type.Double))
        summary_fields.append(QgsField("tank_max_ha", QMetaType.Type.Double))
        summary_fields.append(QgsField("bed_elev_m", QMetaType.Type.Double))
        summary_fields.append(QgsField("ft_elev_m", QMetaType.Type.Double))
        summary_fields.append(QgsField("gross_cap_ham", QMetaType.Type.Double))
        summary_fields.append(QgsField("gross_cap_mcm", QMetaType.Type.Double))
        summary_fields.append(QgsField("tot_rain_mm", QMetaType.Type.Double))
        summary_fields.append(QgsField("tot_inflow_ham", QMetaType.Type.Double))
        summary_fields.append(QgsField("tot_evap_ham", QMetaType.Type.Double))
        summary_fields.append(QgsField("tot_demand_ham", QMetaType.Type.Double))
        summary_fields.append(QgsField("tot_supply_ham", QMetaType.Type.Double))
        summary_fields.append(QgsField("tot_deficit_ham", QMetaType.Type.Double))
        summary_fields.append(QgsField("tot_spill_ham", QMetaType.Type.Double))
        summary_fields.append(QgsField("reliability_pct", QMetaType.Type.Double))
        summary_fields.append(QgsField("end_fill_pct", QMetaType.Type.Double))

        summary_sink, summary_dest_id = self.parameterAsSink(
            parameters,
            self.OUTPUT_TANK_SUMMARY,
            context,
            summary_fields,
            Qgis.WkbType.MultiPolygon,
            tank_source.sourceCrs(),
        )
        if summary_sink is None:
            raise QgsProcessingException(self.tr("Could not create tank summary polygon sink."))

        storage_m3 = gross_cap_m3 * (init_pct / 100.0)
        tot_rain_mm = 0.0
        tot_inflow_m3 = 0.0
        tot_evap_m3 = 0.0
        tot_demand_m3 = 0.0
        tot_supply_m3 = 0.0
        tot_deficit_m3 = 0.0
        tot_spill_m3 = 0.0
        full_supply_months = 0

        for step in climate_series:
            if feedback.isCanceled():
                raise QgsProcessingException("Processing canceled by user.")

            start_stor = storage_m3
            area_start_m2 = float(np.interp(start_stor, vol_curve, area_curve))
            rain_m = step["rainfall_mm"] / 1000.0

            direct_rain_m3 = rain_m * area_start_m2
            dry_catch_m2 = max(0.0, catch_area_m2 - area_start_m2)
            catch_inflow_m3 = runoff_c * rain_m * dry_catch_m2
            inflow_m3 = direct_rain_m3 + catch_inflow_m3

            stor_post_inflow = min(gross_cap_m3, start_stor + inflow_m3)
            area_post_inflow_m2 = float(np.interp(stor_post_inflow, vol_curve, area_curve))
            mean_wet_area_m2 = 0.5 * (area_start_m2 + area_post_inflow_m2)

            lake_evap_m = (step["evap_mm"] * pan_kp) / 1000.0
            evap_loss_m3 = min(start_stor + inflow_m3, lake_evap_m * mean_wet_area_m2)

            avail_m3 = max(0.0, start_stor + inflow_m3 - evap_loss_m3)
            demand_m3 = step["demand_m3"]
            supply_m3 = min(avail_m3, demand_m3)
            deficit_m3 = max(0.0, demand_m3 - supply_m3)

            rem_m3 = avail_m3 - supply_m3
            if rem_m3 > gross_cap_m3:
                spill_m3 = rem_m3 - gross_cap_m3
                end_stor = gross_cap_m3
            else:
                spill_m3 = 0.0
                end_stor = rem_m3

            end_stage_m = float(np.interp(end_stor, vol_curve, elev_curve))
            end_area_ha = float(np.interp(end_stor, vol_curve, area_curve)) / 10000.0
            fill_pct = (end_stor / gross_cap_m3) * 100.0

            row_feat = QgsFeature(table_fields)
            row_feat.setAttributes(
                [
                    step["step_idx"],
                    step["month_label"],
                    round(step["rainfall_mm"], 2),
                    round(step["evap_mm"], 2),
                    round(start_stor, 2),
                    round(catch_inflow_m3, 2),
                    round(direct_rain_m3, 2),
                    round(inflow_m3, 2),
                    round(evap_loss_m3, 2),
                    round(demand_m3, 2),
                    round(supply_m3, 2),
                    round(deficit_m3, 2),
                    round(spill_m3, 2),
                    round(end_stor, 2),
                    round(end_stor / 10000.0, 4),
                    round(end_stor / 1_000_000.0, 6),
                    round(end_stage_m, 3),
                    round(end_area_ha, 4),
                    round(fill_pct, 2),
                ]
            )
            table_sink.addFeature(row_feat)

            tot_rain_mm += step["rainfall_mm"]
            tot_inflow_m3 += inflow_m3
            tot_evap_m3 += evap_loss_m3
            tot_demand_m3 += demand_m3
            tot_supply_m3 += supply_m3
            tot_deficit_m3 += deficit_m3
            tot_spill_m3 += spill_m3
            if deficit_m3 <= 1e-3:
                full_supply_months += 1
            storage_m3 = end_stor

        reliability_pct = (full_supply_months / len(climate_series)) * 100.0
        end_fill_pct = (storage_m3 / gross_cap_m3) * 100.0

        sum_feat = QgsFeature(summary_fields)
        sum_feat.setGeometry(tank_geom)
        sum_feat.setAttributes(
            [
                round(catch_area_m2 / 10000.0, 3),
                round(max_tank_area_m2 / 10000.0, 4),
                round(bed_elev_m, 2),
                round(ft_elev_m, 2),
                round(gross_cap_m3 / 10000.0, 4),
                round(gross_cap_m3 / 1_000_000.0, 6),
                round(tot_rain_mm, 2),
                round(tot_inflow_m3 / 10000.0, 4),
                round(tot_evap_m3 / 10000.0, 4),
                round(tot_demand_m3 / 10000.0, 4),
                round(tot_supply_m3 / 10000.0, 4),
                round(tot_deficit_m3 / 10000.0, 4),
                round(tot_spill_m3 / 10000.0, 4),
                round(reliability_pct, 2),
                round(end_fill_pct, 2),
            ]
        )
        summary_sink.addFeature(sum_feat)

        attach_qml_style(context, summary_dest_id, "water_spread.qml")
        feedback.pushInfo(
            f"Simulation complete ({len(climate_series)} months): "
                f"Inflow={tot_inflow_m3 / 10000.0:.2f} ha-m | "
                f"Evap={tot_evap_m3 / 10000.0:.2f} ha-m | "
                f"Supply={tot_supply_m3 / 10000.0:.2f} ha-m | "
                f"Spill={tot_spill_m3 / 10000.0:.2f} ha-m | "
                f"Reliability={reliability_pct:.1f}%"
        )
        feedback.setProgress(100)

        return {
            self.OUTPUT_MONTHLY_TABLE: table_dest_id,
            self.OUTPUT_TANK_SUMMARY: summary_dest_id,
        }
