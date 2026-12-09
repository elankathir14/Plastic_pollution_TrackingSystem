
import logging
import math
import uuid

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

import httpx

from app.core.config import settings


logger = logging.getLogger("aquatrace.drift")

KNOT_TO_MS = 0.514444
EARTH_RADIUS_M = 6_371_000.0
METERS_PER_DEGREE = 111_139.0


# ---------------------------------------------------------
# ENVIRONMENTAL DATA PROVIDER
# ---------------------------------------------------------

class EnvironmentalDataProvider:

    def fetch_ocean_conditions(
        self,
        lat: float,
        lon: float
    ) -> Dict[str, Any]:

        raise NotImplementedError


# ---------------------------------------------------------
# OPEN-METEO PROVIDER
# ---------------------------------------------------------

class OpenMeteoMarineProvider(EnvironmentalDataProvider):
    """
    Fetch atmospheric wind information.

    Important:
    Open-Meteo wind data is NOT a direct ocean-current measurement.

    Current velocity is estimated separately using a simplified
    wind-driven approximation when direct current data is unavailable.
    """

    def fetch_ocean_conditions(
        self,
        lat: float,
        lon: float
    ) -> Dict[str, Any]:

        url = "https://api.open-meteo.com/v1/forecast"

        params = {
            "latitude": lat,
            "longitude": lon,
            "current": "wind_speed_10m,wind_direction_10m",
            "hourly": "wind_speed_10m,wind_direction_10m",
            "forecast_days": 7,
            "timezone": "UTC",
        }

        try:

            with httpx.Client(timeout=10.0) as client:

                response = client.get(
                    url,
                    params=params
                )

                response.raise_for_status()

                data = response.json()

                current = data.get("current", {})

                wind_speed_kmh = float(
                    current["wind_speed_10m"]
                )

                wind_direction = float(
                    current["wind_direction_10m"]
                )

                if (
                    not math.isfinite(wind_speed_kmh)
                    or not math.isfinite(wind_direction)
                    or wind_speed_kmh < 0
                ):
                    raise ValueError(
                        "Invalid environmental API response."
                    )

                wind_speed_knots = (
                    wind_speed_kmh * 0.539957
                )

                # Simplified wind-driven surface current estimate.
                # This is not an observed current measurement.
                current_speed_knots = max(
                    0.0,
                    wind_speed_knots * 0.02
                )

                current_direction = (
                    wind_direction + 15.0
                ) % 360.0

                return {

                    "source": "Open-Meteo atmospheric forecast",

                    "freshness": "Forecast data",

                    "is_demo": False,

                    "current_data_type": "wind_derived_estimate",

                    "current_speed_knots": round(
                        current_speed_knots,
                        2
                    ),

                    "current_direction_deg": round(
                        current_direction,
                        1
                    ),

                    "wind_speed_knots": round(
                        wind_speed_knots,
                        2
                    ),

                    "wind_direction_deg": round(
                        wind_direction,
                        1
                    ),

                    "water_temp_c": None,

                    "retrieved_at": datetime.now(
                        timezone.utc
                    ).isoformat(),

                    "warning": (
                        "Surface current is an approximate wind-derived "
                        "estimate, not a direct ocean-current observation."
                    ),
                }

        except Exception as exc:

            logger.warning(
                "Environmental API unavailable: %s",
                exc
            )

            return self._simulate_hydrodynamics(
                lat,
                lon
            )

    # -----------------------------------------------------
    # FALLBACK MODEL
    # -----------------------------------------------------

    def _simulate_hydrodynamics(
        self,
        lat: float,
        lon: float
    ) -> Dict[str, Any]:

        month = datetime.now(timezone.utc).month

        is_northeast_monsoon = month in [10, 11, 12, 1]

        if (
            8.0 <= lat <= 22.0
            and 77.0 <= lon <= 90.0
        ):

            current_direction = (
                200.0 if is_northeast_monsoon else 30.0
            )

            current_speed = 1.2

            wind_direction = (
                50.0 if is_northeast_monsoon else 225.0
            )

            wind_speed = 12.5

            region = "Bay of Bengal regional simulation"

        else:

            current_direction = 65.0
            current_speed = 0.9

            wind_direction = 75.0
            wind_speed = 11.0

            region = "Generalized coastal simulation"

        return {

            "source": region,

            "freshness": "Simulated regional estimate",

            "is_demo": True,

            "current_data_type": "simulated",

            "current_speed_knots": current_speed,

            "current_direction_deg": current_direction,

            "wind_speed_knots": wind_speed,

            "wind_direction_deg": wind_direction,

            "water_temp_c": None,

            "retrieved_at": datetime.now(
                timezone.utc
            ).isoformat(),

            "warning": (
                "Environmental conditions are simulated. "
                "Do not interpret these values as live ocean observations."
            ),
        }


# ---------------------------------------------------------
# PLASTIC DRIFT PREDICTOR
# ---------------------------------------------------------

class PlasticDriftPredictor:
    """
    Simplified Lagrangian advection model.

    v_drift = alpha * v_current + beta * v_wind

    alpha = 1.0
    beta = 0.03

    This is an educational and planning model, not a validated
    operational ocean forecasting system.
    """

    def __init__(
        self,
        provider: Optional[EnvironmentalDataProvider] = None
    ):

        self.provider = (
            provider or OpenMeteoMarineProvider()
        )

    # -----------------------------------------------------
    # VALIDATION
    # -----------------------------------------------------

    @staticmethod
    def _validate_inputs(
        lat: float,
        lon: float,
        horizon_hours: int
    ):

        if not -90 <= lat <= 90:
            raise ValueError(
                "Latitude must be between -90 and 90."
            )

        if not -180 <= lon <= 180:
            raise ValueError(
                "Longitude must be between -180 and 180."
            )

        if horizon_hours not in [24, 72, 168]:
            raise ValueError(
                "Forecast horizon must be 24, 72 or 168 hours."
            )

    # -----------------------------------------------------
    # BEARING
    # -----------------------------------------------------

    @staticmethod
    def _calculate_destination(
        lat: float,
        lon: float,
        dx: float,
        dy: float
    ):

        """
        Convert local east/north displacement in meters
        into approximate geographic coordinates.
        """

        new_lat = lat + (
            dy / METERS_PER_DEGREE
        )

        cos_lat = max(
            0.01,
            abs(math.cos(math.radians(lat)))
        )

        new_lon = lon + (
            dx / (METERS_PER_DEGREE * cos_lat)
        )

        new_lon = (
            (new_lon + 180.0) % 360.0
        ) - 180.0

        if not -90 <= new_lat <= 90:
            raise ValueError(
                "Predicted latitude exceeded geographic bounds."
            )

        return new_lat, new_lon

    # -----------------------------------------------------
    # DRIFT PREDICTION
    # -----------------------------------------------------

    def predict_drift(
        self,
        observation_id: str,
        start_lat: float,
        start_lon: float,
        horizon_hours: int = 72
    ) -> Dict[str, Any]:

        self._validate_inputs(
            start_lat,
            start_lon,
            horizon_hours
        )

        env = self.provider.fetch_ocean_conditions(
            start_lat,
            start_lon
        )

        step_hours = (
            6 if horizon_hours <= 72 else 12
        )

        total_steps = horizon_hours // step_hours

        current_lat = start_lat
        current_lon = start_lon

        start_time = datetime.now(timezone.utc)

        trajectory_points = []

        current_speed = float(
            env["current_speed_knots"]
        )

        current_direction = float(
            env["current_direction_deg"]
        )

        wind_speed = float(
            env["wind_speed_knots"]
        )

        wind_direction = float(
            env["wind_direction_deg"]
        )

        # Wind leeway factor.
        wind_leeway = 0.03

        # Convert current velocity into east/north vectors.
        current_rad = math.radians(
            current_direction
        )

        current_vx = (
            current_speed
            * KNOT_TO_MS
            * math.sin(current_rad)
        )

        current_vy = (
            current_speed
            * KNOT_TO_MS
            * math.cos(current_rad)
        )

        # Convert wind velocity into east/north vectors.
        wind_rad = math.radians(
            wind_direction
        )

        wind_vx = (
            wind_speed
            * KNOT_TO_MS
            * math.sin(wind_rad)
            * wind_leeway
        )

        wind_vy = (
            wind_speed
            * KNOT_TO_MS
            * math.cos(wind_rad)
            * wind_leeway
        )

        net_vx = current_vx + wind_vx
        net_vy = current_vy + wind_vy

        net_speed_knots = (
            math.hypot(net_vx, net_vy)
            / KNOT_TO_MS
        )

        net_heading = (
            math.degrees(
                math.atan2(net_vx, net_vy)
            ) + 360.0
        ) % 360.0

        uncertainty_left = []
        uncertainty_right = []

        total_distance_km = 0.0

        final_beaching_risk = 0.0

        for step in range(total_steps + 1):

            elapsed_hours = step * step_hours

            timestamp = (
                start_time
                + timedelta(hours=elapsed_hours)
            )

            if step > 0:

                seconds = (
                    step_hours * 3600
                )

                dx = net_vx * seconds
                dy = net_vy * seconds

                current_lat, current_lon = (
                    self._calculate_destination(
                        current_lat,
                        current_lon,
                        dx,
                        dy
                    )
                )

                total_distance_km += (
                    math.hypot(dx, dy) / 1000.0
                )

            # Uncertainty grows with time.
            uncertainty_km = round(
                1.5 + 0.8 * math.sqrt(
                    max(1, elapsed_hours)
                ),
                2
            )

            # This is a heuristic score, not a calibrated probability.
            is_towards_coast = (
                200.0 <= net_heading <= 340.0
            )

            beaching_risk = min(
                92.0,
                max(
                    5.0,
                    (
                        15.0 if is_towards_coast else 5.0
                    ) + elapsed_hours * 0.8
                )
            )

            final_beaching_risk = beaching_risk

            trajectory_points.append({

                "step_hours": elapsed_hours,

                "timestamp": timestamp.isoformat(),

                "latitude": round(current_lat, 6),

                "longitude": round(current_lon, 6),

                "current_speed_knots": round(
                    current_speed,
                    2
                ),

                "current_direction_deg": round(
                    current_direction,
                    1
                ),

                "wind_speed_knots": round(
                    wind_speed,
                    2
                ),

                "wind_direction_deg": round(
                    wind_direction,
                    1
                ),

                "uncertainty_radius_km": uncertainty_km,

                "beaching_probability_pct": round(
                    beaching_risk,
                    1
                ),

                "beaching_risk_type": "heuristic_estimate",

                "nearest_coast_km": None,
            })

            # Build uncertainty polygon points.
            uncertainty_degrees = (
                uncertainty_km / 111.139
            )

            perpendicular = math.radians(
                (net_heading + 90.0) % 360.0
            )

            cos_lat = max(
                0.01,
                abs(math.cos(math.radians(current_lat)))
            )

            left_lat = (
                current_lat
                + uncertainty_degrees
                * math.cos(perpendicular)
            )

            left_lon = (
                current_lon
                + uncertainty_degrees
                * math.sin(perpendicular)
                / cos_lat
            )

            right_lat = (
                current_lat
                - uncertainty_degrees
                * math.cos(perpendicular)
            )

            right_lon = (
                current_lon
                - uncertainty_degrees
                * math.sin(perpendicular)
                / cos_lat
            )

            uncertainty_left.append([
                round(left_lon, 6),
                round(left_lat, 6)
            ])

            uncertainty_right.insert(0, [
                round(right_lon, 6),
                round(right_lat, 6)
            ])

        # GeoJSON requires [longitude, latitude].
        polygon_coordinates = (
            uncertainty_left
            + uncertainty_right
        )

        if polygon_coordinates:
            polygon_coordinates.append(
                polygon_coordinates[0]
            )

        impact_risk = (
            "High"
            if final_beaching_risk > 65
            else (
                "Moderate"
                if final_beaching_risk > 35
                else "Low"
            )
        )

        return {

            "prediction_id": (
                f"pred_{uuid.uuid4().hex[:10]}"
            ),

            "observation_id": observation_id,

            "start_latitude": round(
                start_lat,
                6
            ),

            "start_longitude": round(
                start_lon,
                6
            ),

            "forecast_horizon_hours": horizon_hours,

            "generated_at": datetime.now(
                timezone.utc
            ).isoformat(),

            "data_source": env["source"],

            "data_freshness": env["freshness"],

            "is_demonstration_mode": env["is_demo"],

            "trajectory": trajectory_points,

            "summary": {

                "net_drift_speed_knots": round(
                    net_speed_knots,
                    2
                ),

                "net_heading_deg": round(
                    net_heading,
                    1
                ),

                "total_estimated_drift_km": round(
                    total_distance_km,
                    2
                ),

                "final_beaching_risk_pct": round(
                    final_beaching_risk,
                    1
                ),

                "drift_classification": (
                    "Coastal Inshore Dispersion"
                    if 200 <= net_heading <= 340
                    else "Pelagic Offshore Advection"
                ),
            },

            "environmental_conditions": env,

            "uncertainty_cone_geojson": {

                "type": "Polygon",

                "coordinates": [
                    polygon_coordinates
                ],
            },

            "coastal_impact_risk": impact_risk,

            "model_disclaimer": (
                "This is a simplified Lagrangian drift estimate. "
                "Wind-derived or simulated current inputs are not "
                "equivalent to observed ocean currents. The model "
                "does not resolve tides, bathymetry, waves, shoreline "
                "geometry or local circulation. Beaching risk is a "
                "heuristic indicator, not a calibrated probability. "
                "Do not use this prediction for navigation or "
                "emergency response."
            ),
        }
