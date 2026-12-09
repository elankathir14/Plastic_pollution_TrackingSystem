
import json
import logging
import math

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from sklearn.cluster import DBSCAN

from app.database.db import get_db_connection


logger = logging.getLogger("aquatrace.hotspot")

EARTH_RADIUS_KM = 6371.0

DEFAULT_EPS_KM = 2.5
DEFAULT_MIN_SAMPLES = 2

HAZARD_WEIGHTS = {
    "plastic_bottle": 1.2,
    "plastic_bag": 1.6,
    "food_container": 1.3,
    "fishing_gear": 2.0,
    "beverage_can": 0.8,
    "plastic_fragment": 1.5,
    "other_marine_litter": 1.0,
}

CATEGORY_DISPLAY_NAMES = {
    "plastic_bottle": "Plastic Bottle (PET)",
    "plastic_bag": "Plastic Bag",
    "food_container": "Food Container",
    "fishing_gear": "Fishing Gear",
    "beverage_can": "Beverage Can",
    "plastic_fragment": "Plastic Fragment",
    "other_marine_litter": "Other Marine Litter",
}


# ---------------------------------------------------------
# GEOGRAPHIC UTILITIES
# ---------------------------------------------------------

def haversine_distance_km(
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float
) -> float:
    """Calculate great-circle distance between two coordinates."""

    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)

    delta_phi = math.radians(lat2 - lat1)
    delta_lambda = math.radians(lon2 - lon1)

    a = (
        math.sin(delta_phi / 2.0) ** 2
        + math.cos(phi1)
        * math.cos(phi2)
        * math.sin(delta_lambda / 2.0) ** 2
    )

    a = min(1.0, max(0.0, a))

    c = 2.0 * math.atan2(
        math.sqrt(a),
        math.sqrt(1.0 - a)
    )

    return EARTH_RADIUS_KM * c


def calculate_geographic_centroid(
    coordinates: List[Tuple[float, float]]
) -> Tuple[float, float]:
    """Calculate a spherical geographic centroid."""

    if not coordinates:
        raise ValueError(
            "Cannot calculate centroid without coordinates."
        )

    latitudes = np.radians([
        coordinate[0] for coordinate in coordinates
    ])

    longitudes = np.radians([
        coordinate[1] for coordinate in coordinates
    ])

    x = np.cos(latitudes) * np.cos(longitudes)
    y = np.cos(latitudes) * np.sin(longitudes)
    z = np.sin(latitudes)

    mean_x = float(np.mean(x))
    mean_y = float(np.mean(y))
    mean_z = float(np.mean(z))

    longitude = math.atan2(mean_y, mean_x)

    hypotenuse = math.sqrt(
        mean_x ** 2 + mean_y ** 2
    )

    latitude = math.atan2(
        mean_z,
        hypotenuse
    )

    return (
        math.degrees(latitude),
        math.degrees(longitude)
    )


def parse_datetime(value: Any) -> Optional[datetime]:
    """Parse database timestamps into UTC-aware datetimes."""

    if not value:
        return None

    try:
        parsed = datetime.fromisoformat(
            str(value).replace("Z", "+00:00")
        )

        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)

        return parsed.astimezone(timezone.utc)

    except (ValueError, TypeError):
        return None


def safe_number(
    value: Any,
    default: float = 0.0
) -> float:
    """Convert values safely into finite floating-point numbers."""

    try:
        number = float(value)

        if math.isfinite(number):
            return number

    except (TypeError, ValueError):
        pass

    return default


# ---------------------------------------------------------
# HOTSPOT INTELLIGENCE ENGINE
# ---------------------------------------------------------

class HotspotIntelligenceEngine:
    """
    Geospatial hotspot analysis using:

    1. DBSCAN haversine clustering.
    2. Spherical geographic centroids.
    3. Debris hazard weighting.
    4. Observation recency decay.
    5. Observation density.
    6. Explainable Hotspot Priority Index (HPI).

    DBSCAN noise points are excluded from hotspot creation.
    """

    def __init__(
        self,
        eps_km: float = DEFAULT_EPS_KM,
        min_samples: int = DEFAULT_MIN_SAMPLES
    ):

        if eps_km <= 0:
            raise ValueError(
                "eps_km must be greater than zero."
            )

        if min_samples < 2:
            raise ValueError(
                "min_samples must be at least 2."
            )

        self.eps_km = eps_km
        self.min_samples = min_samples

    # -----------------------------------------------------
    # HPI CALCULATION
    # -----------------------------------------------------

    def calculate_hpi_score(
        self,
        total_waste_count: int,
        observation_count: int,
        days_since_last_obs: float,
        dominant_hazard_weight: float
    ) -> Tuple[float, str, str]:
        """
        Calculate the Hotspot Priority Index.

        Maximum score: 100

        Volume: 35 points
        Recency: 25 points
        Hazard: 25 points
        Observation evidence: 15 points
        """

        total_waste_count = max(
            0,
            int(total_waste_count)
        )

        observation_count = max(
            0,
            int(observation_count)
        )

        days_since_last_obs = max(
            0.0,
            safe_number(days_since_last_obs)
        )

        dominant_hazard_weight = max(
            0.0,
            safe_number(dominant_hazard_weight, 1.0)
        )

        # Volume contribution.
        volume_term = min(
            35.0,
            math.log1p(total_waste_count) * 7.5
        )

        # Recency contribution: 14-day half-life.
        recency_factor = math.exp(
            -0.693 * (days_since_last_obs / 14.0)
        )

        recency_term = 25.0 * recency_factor

        # Hazard contribution.
        hazard_norm = min(
            1.0,
            dominant_hazard_weight / 2.0
        )

        hazard_term = 25.0 * hazard_norm

        # Observation evidence contribution.
        observation_term = min(
            15.0,
            observation_count * 3.5
        )

        hpi = round(
            min(
                100.0,
                max(
                    5.0,
                    volume_term
                    + recency_term
                    + hazard_term
                    + observation_term
                )
            ),
            1
        )

        if hpi >= 70.0:
            level = "critical"

        elif hpi >= 50.0:
            level = "high"

        elif hpi >= 30.0:
            level = "medium"

        else:
            level = "low"

        explanation = (
            f"HPI {hpi}/100 ({level.upper()}): "
            f"Volume Contribution={volume_term:.1f}pts "
            f"({total_waste_count} items), "
            f"Recency Contribution={recency_term:.1f}pts "
            f"({days_since_last_obs:.1f} days ago), "
            f"Hazard Severity={hazard_term:.1f}pts, "
            f"Sightings Evidence={observation_term:.1f}pts "
            f"({observation_count} reports)."
        )

        return hpi, level, explanation

    # -----------------------------------------------------
    # OBSERVATION VALIDATION
    # -----------------------------------------------------

    @staticmethod
    def _is_valid_observation(row: Any) -> bool:

        latitude = safe_number(
            row["latitude"],
            float("nan")
        )

        longitude = safe_number(
            row["longitude"],
            float("nan")
        )

        if not math.isfinite(latitude):
            return False

        if not math.isfinite(longitude):
            return False

        if not -90 <= latitude <= 90:
            return False

        if not -180 <= longitude <= 180:
            return False

        return True

    # -----------------------------------------------------
    # CATEGORY AGGREGATION
    # -----------------------------------------------------

    @staticmethod
    def _aggregate_categories(
        cluster_rows: List[Any]
    ) -> Tuple[Dict[str, int], int]:

        category_counts: Dict[str, int] = {}

        total_waste = 0

        for row in cluster_rows:

            total_waste += max(
                0,
                int(safe_number(row["total_objects"]))
            )

            try:
                categories = json.loads(
                    row["detected_classes_json"] or "{}"
                )

                if not isinstance(categories, dict):
                    continue

                for category, count in categories.items():

                    count = max(
                        0,
                        int(safe_number(count))
                    )

                    if count <= 0:
                        continue

                    category_counts[category] = (
                        category_counts.get(category, 0) + count
                    )

            except (ValueError, TypeError, json.JSONDecodeError):
                logger.warning(
                    "Invalid category JSON for observation %s",
                    row["id"]
                )

        return category_counts, total_waste

    # -----------------------------------------------------
    # CLUSTER PROCESSING
    # -----------------------------------------------------

    def _process_cluster(
        self,
        cluster_rows: List[Any],
        cluster_id: int,
        now: datetime
    ) -> Dict[str, Any]:

        coordinates = [
            (
                safe_number(row["latitude"]),
                safe_number(row["longitude"])
            )
            for row in cluster_rows
        ]

        centroid_lat, centroid_lon = (
            calculate_geographic_centroid(coordinates)
        )

        # Calculate maximum cluster radius.
        max_distance_m = 0.0

        for latitude, longitude in coordinates:

            distance_km = haversine_distance_km(
                centroid_lat,
                centroid_lon,
                latitude,
                longitude
            )

            max_distance_m = max(
                max_distance_m,
                distance_km * 1000.0
            )

        category_counts, total_waste = (
            self._aggregate_categories(cluster_rows)
        )

        # Identify the dominant waste category.
        dominant_category = (
            max(
                category_counts.items(),
                key=lambda item: item[1]
            )[0]
            if category_counts
            else "other_marine_litter"
        )

        # Convert the internal category name into a readable name.
        dominant_category_name = CATEGORY_DISPLAY_NAMES.get(
            dominant_category,
            "Other Marine Litter"
        )

        # Use the actual taxonomy hazard weight.
        hazard_weight = HAZARD_WEIGHTS.get(
            dominant_category,
            1.0
        )

        # Find the latest observation timestamp.
        observation_dates = []

        for row in cluster_rows:

            parsed_date = parse_datetime(
                row["created_at"]
            )

            if parsed_date:
                observation_dates.append(parsed_date)

        latest_date = (
            max(observation_dates)
            if observation_dates
            else now
        )

        days_since_last_obs = max(
            0.0,
            (
                now - latest_date
            ).total_seconds() / 86400.0
        )

        observation_count = len(cluster_rows)

        # Calculate hotspot priority.
        hpi, priority_level, explanation = (
            self.calculate_hpi_score(
                total_waste_count=total_waste,
                observation_count=observation_count,
                days_since_last_obs=days_since_last_obs,
                dominant_hazard_weight=hazard_weight
            )
        )

        # Select the observation nearest to the centroid.
        nearest_row = min(
            cluster_rows,
            key=lambda row: haversine_distance_km(
                centroid_lat,
                centroid_lon,
                safe_number(row["latitude"]),
                safe_number(row["longitude"])
            )
        )

        location_name = (
            nearest_row["location_name"]
            or (
                f"Hotspot Zone "
                f"({centroid_lat:.3f}, {centroid_lon:.3f})"
            )
        )

        # Stable ID based on rounded centroid.
        hotspot_id = (
            f"hotspot_{centroid_lat:.4f}_{centroid_lon:.4f}"
        )

        supporting_ids = [
            row["id"]
            for row in cluster_rows
        ]

        return {
            "id": hotspot_id,

            "cluster_id": int(cluster_id),

            "centroid_lat": round(centroid_lat, 6),

            "centroid_lon": round(centroid_lon, 6),

            "location_name": location_name,

            "observation_count": observation_count,

            "total_waste_count": total_waste,

            "hotspot_priority_index": hpi,

            "priority_level": priority_level,

            "dominant_category": dominant_category,

            "dominant_category_name": dominant_category_name,

            "category_distribution": category_counts,

            "radius_meters": round(max_distance_m, 1),

            "explanation": explanation,

            "supporting_observations": supporting_ids,

            "last_observed_at": latest_date.isoformat(),

            "updated_at": now.isoformat(),
        }

    # -----------------------------------------------------
    # DATABASE PERSISTENCE
    # -----------------------------------------------------

    @staticmethod
    def _save_hotspots(
        cursor: Any,
        hotspots: List[Dict[str, Any]]
    ):

        cursor.execute(
            "DELETE FROM hotspots"
        )

        for hotspot in hotspots:

            cursor.execute(
                """
                INSERT INTO hotspots (
                    id,
                    cluster_id,
                    centroid_lat,
                    centroid_lon,
                    location_name,
                    observation_count,
                    total_waste_count,
                    hotspot_priority_index,
                    priority_level,
                    dominant_category,
                    category_distribution_json,
                    radius_meters,
                    explanation,
                    last_observed_at,
                    updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    hotspot["id"],
                    hotspot["cluster_id"],
                    hotspot["centroid_lat"],
                    hotspot["centroid_lon"],
                    hotspot["location_name"],
                    hotspot["observation_count"],
                    hotspot["total_waste_count"],
                    hotspot["hotspot_priority_index"],
                    hotspot["priority_level"],
                    hotspot["dominant_category"],
                    json.dumps(
                        hotspot["category_distribution"]
                    ),
                    hotspot["radius_meters"],
                    hotspot["explanation"],
                    hotspot["last_observed_at"],
                    hotspot["updated_at"],
                )
            )

    # -----------------------------------------------------
    # MAIN HOTSPOT COMPUTATION
    # -----------------------------------------------------

    def compute_hotspots(self) -> List[Dict[str, Any]]:
        """
        Load valid observations, cluster using DBSCAN,
        calculate hotspot priorities and persist results.

        Noise points are excluded rather than incorrectly
        combined into a single hotspot.
        """

        conn = None

        try:
            conn = get_db_connection()

            cursor = conn.cursor()

            cursor.execute(
                """
                SELECT
                    id,
                    latitude,
                    longitude,
                    location_name,
                    total_objects,
                    detected_classes_json,
                    hazard_score,
                    created_at
                FROM observations
                WHERE total_objects > 0
                ORDER BY created_at DESC
                """
            )

            rows = cursor.fetchall()

            # Keep only valid GPS observations.
            valid_rows = [
                row
                for row in rows
                if self._is_valid_observation(row)
            ]

            now = datetime.now(timezone.utc)

            # No valid observations: remove stale hotspots.
            if len(valid_rows) < self.min_samples:

                self._save_hotspots(
                    cursor,
                    []
                )

                conn.commit()

                logger.info(
                    "Insufficient valid observations for hotspot clustering."
                )

                return []

            coordinates = np.array(
                [
                    [
                        safe_number(row["latitude"]),
                        safe_number(row["longitude"])
                    ]
                    for row in valid_rows
                ],
                dtype=float
            )

            coordinates_rad = np.radians(
                coordinates
            )

            eps_rad = (
                self.eps_km / EARTH_RADIUS_KM
            )

            clustering = DBSCAN(
                eps=eps_rad,
                min_samples=self.min_samples,
                metric="haversine",
                algorithm="ball_tree"
            )

            cluster_labels = clustering.fit_predict(
                coordinates_rad
            )

            clusters: Dict[int, List[Any]] = {}

            noise_count = 0

            for index, label in enumerate(cluster_labels):

                label = int(label)

                # DBSCAN label -1 means noise.
                if label == -1:
                    noise_count += 1
                    continue

                clusters.setdefault(
                    label,
                    []
                ).append(
                    valid_rows[index]
                )

            hotspots_result = []

            for cluster_id, cluster_rows in clusters.items():

                if len(cluster_rows) < self.min_samples:
                    continue

                hotspot = self._process_cluster(
                    cluster_rows,
                    cluster_id,
                    now
                )

                hotspots_result.append(
                    hotspot
                )

            # Highest priority first.
            hotspots_result.sort(
                key=lambda item: (
                    item["hotspot_priority_index"],
                    item["observation_count"]
                ),
                reverse=True
            )

            # Replace previous hotspot snapshot.
            self._save_hotspots(
                cursor,
                hotspots_result
            )

            conn.commit()

            logger.info(
                "Hotspot refresh complete: %s hotspots, "
                "%s valid observations, %s noise observations.",
                len(hotspots_result),
                len(valid_rows),
                noise_count
            )

            return hotspots_result

        except Exception:

            if conn is not None:
                conn.rollback()

            logger.exception(
                "Hotspot computation failed."
            )

            raise

        finally:

            if conn is not None:
                conn.close()
