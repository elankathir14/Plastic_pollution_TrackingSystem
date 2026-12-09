
import logging
import math
import uuid

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set

from app.database.db import get_db_connection
from app.geospatial.hotspot_engine import haversine_distance_km


logger = logging.getLogger("aquatrace.cleanup")


# ---------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------

DEFAULT_MAX_TARGETS = 8
MAX_ROUTE_TARGETS = 20

DEFAULT_BASE_NAME = "Regional Cleanup Operations Base"


# ---------------------------------------------------------
# EQUIPMENT RECOMMENDATIONS
# ---------------------------------------------------------

EQUIPMENT_BY_CATEGORY = {
    "fishing_gear": [
        "Marine line cutters / shears",
        "Marine-safe retrieval hooks",
        "Heavy-duty collection containers",
        "Protective gloves",
    ],

    "plastic_bottle": [
        "Portable bag compactors",
        "Reusable collection sacks",
        "Sorting containers",
    ],

    "plastic_bag": [
        "Long-reach litter pickers",
        "Reusable collection sacks",
        "Protective gloves",
    ],

    "food_container": [
        "Litter pickers",
        "Sand rakes",
        "Sorting containers",
    ],

    "plastic_fragment": [
        "Fine-mesh collection screens",
        "Sand rakes",
        "Appropriate dust protection",
    ],

    "beverage_can": [
        "Can collection containers",
        "Protective gloves",
        "Sorting containers",
    ],

    "other_marine_litter": [
        "Litter pickers",
        "Heavy-duty collection sacks",
        "Protective gloves",
    ],
}


# ---------------------------------------------------------
# VALIDATION UTILITIES
# ---------------------------------------------------------

def validate_coordinates(
    latitude: float,
    longitude: float,
    label: str = "Location"
) -> None:
    """Validate geographic coordinates."""

    if isinstance(latitude, bool) or isinstance(longitude, bool):
        raise ValueError(f"{label}: coordinates must be numeric.")

    try:
        latitude = float(latitude)
        longitude = float(longitude)

    except (TypeError, ValueError):
        raise ValueError(f"{label}: coordinates must be numeric.")

    if not math.isfinite(latitude) or not math.isfinite(longitude):
        raise ValueError(f"{label}: coordinates must be finite.")

    if not -90 <= latitude <= 90:
        raise ValueError(f"{label}: latitude must be between -90 and 90.")

    if not -180 <= longitude <= 180:
        raise ValueError(f"{label}: longitude must be between -180 and 180.")


def safe_float(value: Any, default: float = 0.0) -> float:
    try:

        result = float(value)

        if math.isfinite(result):
            return result

    except (TypeError, ValueError):
        pass

    return default


# ---------------------------------------------------------
# CLEANUP OPTIMIZATION SERVICE
# ---------------------------------------------------------

class CleanupOptimizationService:
    """
    Cleanup planning service.

    Features:
    1. Hotspot priority ranking.
    2. Debris-specific equipment recommendations.
    3. Transparent cleanup justifications.
    4. Nearest Neighbour route initialization.
    5. 2-opt route improvement.
    6. Great-circle distance estimation.

    IMPORTANT:
    Distances are geographical estimates, not road,
    boat-navigation, or real-world travel distances.
    """

    # -----------------------------------------------------
    # EQUIPMENT
    # -----------------------------------------------------

    @staticmethod
    def _get_equipment_recommendations(
        dominant_category: str
    ) -> List[str]:

        equipment = EQUIPMENT_BY_CATEGORY.get(
            dominant_category,
            EQUIPMENT_BY_CATEGORY["other_marine_litter"]
        )

        return list(equipment)

    # -----------------------------------------------------
    # DATABASE TARGET RETRIEVAL
    # -----------------------------------------------------

    def rank_cleanup_targets(
        self,
        max_targets: int = DEFAULT_MAX_TARGETS
    ) -> List[Dict[str, Any]]:
        """
        Retrieve active hotspots and rank them by HPI.

        Returns recommendations with equipment and
        transparent prioritization information.
        """

        if isinstance(max_targets, bool) or not isinstance(max_targets, int):
            raise ValueError("max_targets must be an integer.")

        if max_targets <= 0:
            return []

        max_targets = min(
            max_targets,
            MAX_ROUTE_TARGETS
        )

        conn = None

        try:

            conn = get_db_connection()

            cursor = conn.cursor()

            cursor.execute(
                """
                SELECT
                    id,
                    location_name,
                    centroid_lat,
                    centroid_lon,
                    observation_count,
                    total_waste_count,
                    hotspot_priority_index,
                    priority_level,
                    dominant_category,
                    explanation
                FROM hotspots
                ORDER BY
                    hotspot_priority_index DESC,
                    observation_count DESC
                LIMIT ?
                """,
                (max_targets,)
            )

            hotspots = cursor.fetchall()

            recommendations = []

            for index, hotspot in enumerate(
                hotspots,
                start=1
            ):

                latitude = safe_float(
                    hotspot["centroid_lat"],
                    float("nan")
                )

                longitude = safe_float(
                    hotspot["centroid_lon"],
                    float("nan")
                )

                if not math.isfinite(latitude):
                    logger.warning(
                        "Skipping hotspot with invalid latitude: %s",
                        hotspot["id"]
                    )
                    continue

                if not math.isfinite(longitude):
                    logger.warning(
                        "Skipping hotspot with invalid longitude: %s",
                        hotspot["id"]
                    )
                    continue

                try:

                    validate_coordinates(
                        latitude,
                        longitude,
                        f"Hotspot {hotspot['id']}"
                    )

                except ValueError:

                    logger.warning(
                        "Skipping hotspot with invalid coordinates: %s",
                        hotspot["id"]
                    )

                    continue

                dominant_category = (
                    hotspot["dominant_category"]
                    or "other_marine_litter"
                )

                priority_score = safe_float(
                    hotspot["hotspot_priority_index"]
                )

                equipment = self._get_equipment_recommendations(
                    dominant_category
                )

                if priority_score >= 70:
                    urgency = "critical"

                elif priority_score >= 50:
                    urgency = "high"

                elif priority_score >= 30:
                    urgency = "medium"

                else:
                    urgency = "low"

                recommendations.append({

                    "rank": len(recommendations) + 1,

                    "hotspot_id": hotspot["id"],

                    "location_name": (
                        hotspot["location_name"]
                        or "Unnamed Cleanup Location"
                    ),

                    "latitude": latitude,

                    "longitude": longitude,

                    "priority_score": round(
                        priority_score,
                        1
                    ),

                    "urgency_level": urgency,

                    "total_waste_count": int(
                        safe_float(
                            hotspot["total_waste_count"]
                        )
                    ),

                    "dominant_waste": dominant_category,

                    "hazard_profile": (
                        "Dominant: "
                        + dominant_category.replace(
                            "_",
                            " "
                        ).title()
                    ),

                    # HPI is a cleanup priority signal.
                    # It is not a calibrated drift probability.
                    "drift_risk_impact": (
                        "High-priority cleanup target"
                        if priority_score >= 60
                        else "Standard-priority cleanup target"
                    ),

                    "estimated_distance_from_base_km": 0.0,

                    "suggested_equipment": equipment,

                    "justification": (
                        hotspot["explanation"]
                        or "Priority based on available hotspot data."
                    )

                })

            return recommendations

        except Exception:

            logger.exception(
                "Failed to retrieve cleanup targets."
            )

            raise

        finally:

            if conn is not None:
                conn.close()

    # -----------------------------------------------------
    # DISTANCE MATRIX
    # -----------------------------------------------------

    @staticmethod
    def _build_distance_matrix(
        points: List[Dict[str, Any]]
    ) -> List[List[float]]:
        """
        Build a symmetric great-circle distance matrix.
        """

        count = len(points)

        matrix = [
            [0.0] * count
            for _ in range(count)
        ]

        for i in range(count):

            for j in range(i + 1, count):

                distance = haversine_distance_km(
                    points[i]["lat"],
                    points[i]["lon"],
                    points[j]["lat"],
                    points[j]["lon"]
                )

                matrix[i][j] = distance
                matrix[j][i] = distance

        return matrix

    # -----------------------------------------------------
    # NEAREST NEIGHBOUR
    # -----------------------------------------------------

    @staticmethod
    def _nearest_neighbour(
        distance_matrix: List[List[float]]
    ) -> List[int]:
        """
        Generate an initial route starting from depot 0.
        """

        count = len(distance_matrix)

        unvisited: Set[int] = set(
            range(1, count)
        )

        tour = [0]

        current = 0

        while unvisited:

            next_node = min(
                unvisited,
                key=lambda node: distance_matrix[current][node]
            )

            tour.append(next_node)

            unvisited.remove(next_node)

            current = next_node

        return tour

    # -----------------------------------------------------
    # 2-OPT OPTIMIZATION
    # -----------------------------------------------------

    @staticmethod
    def _two_opt(
        tour: List[int],
        distance_matrix: List[List[float]]
    ) -> List[int]:
        """
        Improve a closed tour using 2-opt edge exchanges.

        The route starts and ends at node 0.
        """

        if len(tour) < 4:
            return tour

        improved = True

        max_iterations = 100

        iteration = 0

        while improved and iteration < max_iterations:

            improved = False

            iteration += 1

            for i in range(1, len(tour) - 1):

                for j in range(i + 1, len(tour)):

                    if j - i == 1:
                        continue

                    previous_node = tour[i - 1]
                    first_node = tour[i]

                    last_node = tour[j]

                    next_node = (
                        tour[j + 1]
                        if j + 1 < len(tour)
                        else tour[0]
                    )

                    old_distance = (
                        distance_matrix[previous_node][first_node]
                        + distance_matrix[last_node][next_node]
                    )

                    new_distance = (
                        distance_matrix[previous_node][last_node]
                        + distance_matrix[first_node][next_node]
                    )

                    if new_distance < old_distance - 0.001:

                        tour[i:j + 1] = reversed(
                            tour[i:j + 1]
                        )

                        improved = True

            # Repeat until no improvement or iteration limit.

        return tour

    # -----------------------------------------------------
    # ROUTE DISTANCE
    # -----------------------------------------------------

    @staticmethod
    def _calculate_route_distance(
        tour: List[int],
        distance_matrix: List[List[float]]
    ) -> float:
        """Calculate total distance including return to base."""

        if len(tour) <= 1:
            return 0.0

        total_distance = 0.0

        for index in range(len(tour) - 1):

            total_distance += distance_matrix[
                tour[index]
            ][
                tour[index + 1]
            ]

        total_distance += distance_matrix[
            tour[-1]
        ][
            tour[0]
        ]

        return total_distance

    # -----------------------------------------------------
    # EMPTY ROUTE RESPONSE
    # -----------------------------------------------------

    @staticmethod
    def _empty_route_response(
        base_lat: float,
        base_lon: float,
        base_name: str
    ) -> Dict[str, Any]:

        return {

            "plan_id": f"plan_{uuid.uuid4().hex[:8]}",

            "created_at": datetime.now(
                timezone.utc
            ).isoformat(),

            "base_location": {
                "name": base_name,
                "latitude": round(base_lat, 6),
                "longitude": round(base_lon, 6)
            },

            "total_stops": 0,

            "total_distance_km": 0.0,

            "ordered_locations": [],

            "route_polyline": [
                [base_lat, base_lon]
            ],

            "methodology": (
                "No active cleanup targets selected."
            )

        }

    # -----------------------------------------------------
    # ROUTE PLAN GENERATION
    # -----------------------------------------------------

    def generate_route_plan(
        self,
        base_lat: float,
        base_lon: float,
        base_name: str = DEFAULT_BASE_NAME,
        selected_hotspot_ids: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """
        Generate a cleanup route.

        Steps:
        1. Validate base coordinates.
        2. Retrieve cleanup targets.
        3. Filter selected hotspots when requested.
        4. Build distance matrix.
        5. Run Nearest Neighbour.
        6. Improve route using 2-opt.
        7. Calculate total distance and route polyline.

        The route returns to the starting base.
        """

        validate_coordinates(
            base_lat,
            base_lon,
            "Base location"
        )

        base_lat = float(base_lat)
        base_lon = float(base_lon)

        base_name = (
            str(base_name).strip()
            if base_name
            else DEFAULT_BASE_NAME
        )

        # Validate selected IDs.
        if selected_hotspot_ids is not None:

            if not isinstance(selected_hotspot_ids, list):
                raise ValueError(
                    "selected_hotspot_ids must be a list."
                )

            if len(selected_hotspot_ids) > MAX_ROUTE_TARGETS:
                raise ValueError(
                    f"A maximum of {MAX_ROUTE_TARGETS} "
                    "hotspots can be selected."
                )

            if not all(
                isinstance(item, str) and item.strip()
                for item in selected_hotspot_ids
            ):
                raise ValueError(
                    "Every selected hotspot ID must be a non-empty string."
                )

            selected_hotspot_ids = list(
                dict.fromkeys(selected_hotspot_ids)
            )

            if not selected_hotspot_ids:

                return self._empty_route_response(
                    base_lat,
                    base_lon,
                    base_name
                )

        # Retrieve enough targets for the route.
        all_targets = self.rank_cleanup_targets(
            max_targets=MAX_ROUTE_TARGETS
        )

        if selected_hotspot_ids is not None:

            target_lookup = {
                target["hotspot_id"]: target
                for target in all_targets
            }

            missing_ids = [
                hotspot_id
                for hotspot_id in selected_hotspot_ids
                if hotspot_id not in target_lookup
            ]

            if missing_ids:

                raise ValueError(
                    "Selected hotspots are unavailable in the "
                    "current top-priority target list: "
                    + ", ".join(missing_ids)
                )

            targets = [
                target_lookup[hotspot_id]
                for hotspot_id in selected_hotspot_ids
            ]

        else:

            targets = all_targets[:6]

        if not targets:

            return self._empty_route_response(
                base_lat,
                base_lon,
                base_name
            )

        # -------------------------------------------------
        # BUILD ROUTE POINTS
        # -------------------------------------------------

        points = [
            {
                "name": base_name,
                "lat": base_lat,
                "lon": base_lon,
                "data": None
            }
        ]

        for target in targets:

            points.append({

                "name": target["location_name"],

                "lat": float(target["latitude"]),

                "lon": float(target["longitude"]),

                "data": dict(target)

            })

        # -------------------------------------------------
        # DISTANCE MATRIX
        # -------------------------------------------------

        distance_matrix = self._build_distance_matrix(
            points
        )

        # -------------------------------------------------
        # ROUTE OPTIMIZATION
        # -------------------------------------------------

        tour = self._nearest_neighbour(
            distance_matrix
        )

        tour = self._two_opt(
            tour,
            distance_matrix
        )

        total_distance = self._calculate_route_distance(
            tour,
            distance_matrix
        )

        # -------------------------------------------------
        # BUILD FINAL ROUTE RESPONSE
        # -------------------------------------------------

        ordered_stops = []

        route_polyline = [
            [base_lat, base_lon]
        ]

        for rank_index, node_index in enumerate(
            tour[1:],
            start=1
        ):

            previous_node = tour[rank_index - 1]

            leg_distance = distance_matrix[
                previous_node
            ][
                node_index
            ]

            target_data = dict(
                points[node_index]["data"]
            )

            target_data["rank"] = rank_index

            target_data["estimated_distance_from_base_km"] = round(
                distance_matrix[0][node_index],
                2
            )

            target_data["leg_distance_km"] = round(
                leg_distance,
                2
            )

            ordered_stops.append(
                target_data
            )

            route_polyline.append([
                points[node_index]["lat"],
                points[node_index]["lon"]
            ])

        # Return to starting base.
        route_polyline.append([
            base_lat,
            base_lon
        ])

        return {

            "plan_id": f"plan_{uuid.uuid4().hex[:8]}",

            "created_at": datetime.now(
                timezone.utc
            ).isoformat(),

            "base_location": {

                "name": base_name,

                "latitude": round(base_lat, 6),

                "longitude": round(base_lon, 6)

            },

            "total_stops": len(ordered_stops),

            "total_distance_km": round(
                total_distance,
                2
            ),

            "ordered_locations": ordered_stops,

            "route_polyline": route_polyline,

            "methodology": (
                "Great-circle Haversine distance matrix, "
                "Nearest Neighbour initialization, and "
                "2-opt local search optimization. "
                "Distances are straight-line geographical "
                "estimates, not actual travel distances."
            )

        }
