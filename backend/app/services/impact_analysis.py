
import logging
import math
import uuid

from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Optional, Any

from app.ai.detector import MarinePlasticDetector
from app.database.db import get_db_connection, log_audit


logger = logging.getLogger("aquatrace.impact")


class CleanupImpactService:
    """
    Before-and-after cleanup impact analysis.

    Visual object-count differences are estimates, not proof
    of physically removed waste.
    """

    def __init__(self):
        self.detector = MarinePlasticDetector()

    # -----------------------------------------------------
    # VALIDATION
    # -----------------------------------------------------

    @staticmethod
    def _validate_coordinates(
        latitude: float,
        longitude: float
    ) -> None:

        if isinstance(latitude, bool) or isinstance(longitude, bool):
            raise ValueError("Coordinates must be numeric.")

        try:
            latitude = float(latitude)
            longitude = float(longitude)

        except (TypeError, ValueError):
            raise ValueError(
                "Latitude and longitude must be numeric."
            )

        if not math.isfinite(latitude) or not math.isfinite(longitude):
            raise ValueError(
                "Coordinates must be finite numbers."
            )

        if not -90 <= latitude <= 90:
            raise ValueError(
                "Latitude must be between -90 and 90."
            )

        if not -180 <= longitude <= 180:
            raise ValueError(
                "Longitude must be between -180 and 180."
            )

    @staticmethod
    def _validate_image(
        image_path: Path,
        label: str
    ) -> Path:

        image_path = Path(image_path)

        if not image_path.exists():
            raise FileNotFoundError(
                f"{label} image does not exist: {image_path}"
            )

        if not image_path.is_file():
            raise ValueError(
                f"{label} image path is not a file."
            )

        if image_path.stat().st_size == 0:
            raise ValueError(
                f"{label} image is empty."
            )

        return image_path

    @staticmethod
    def _validate_inference_result(
        result: Dict[str, Any],
        label: str
    ) -> None:

        if not isinstance(result, dict):
            raise ValueError(
                f"{label} inference returned an invalid result."
            )

        if "total_objects" not in result:
            raise ValueError(
                f"{label} inference is missing total_objects."
            )

        total = result["total_objects"]

        if isinstance(total, bool) or not isinstance(total, (int, float)):
            raise ValueError(
                f"{label} total_objects must be numeric."
            )

        if not math.isfinite(float(total)) or total < 0:
            raise ValueError(
                f"{label} total_objects must be a non-negative finite number."
            )

        if not isinstance(result.get("detected_counts"), dict):
            raise ValueError(
                f"{label} detected_counts must be a dictionary."
            )

    @staticmethod
    def _validate_optional_weight(
        verified_weight_kg: Optional[float]
    ) -> Optional[float]:

        if verified_weight_kg is None:
            return None

        if isinstance(verified_weight_kg, bool):
            raise ValueError(
                "Verified weight must be a valid non-negative number."
            )

        try:
            weight = float(verified_weight_kg)

        except (TypeError, ValueError):
            raise ValueError(
                "Verified weight must be numeric."
            )

        if not math.isfinite(weight) or weight < 0:
            raise ValueError(
                "Verified weight must be a non-negative finite number."
            )

        return round(weight, 2)

    # -----------------------------------------------------
    # MODEL METADATA
    # -----------------------------------------------------

    @staticmethod
    def _get_model_metadata(
        result: Dict[str, Any]
    ) -> Dict[str, str]:
        """
        Read model metadata from the detector's explainable_ai
        structure, with legacy top-level fallbacks.
        """

        explainability = result.get("explainable_ai") or {}

        if not isinstance(explainability, dict):
            explainability = {}

        return {
            "model_name": explainability.get(
                "model_name",
                result.get("model_name", "unknown")
            ),
            "model_version": explainability.get(
                "model_version",
                result.get("model_version", "unknown")
            ),
            "model_type": explainability.get(
                "model_type",
                result.get("model_type", "unknown")
            ),
            "model_status": explainability.get(
                "model_status",
                result.get("model_status", "unknown")
            ),
            "inference_status": explainability.get(
                "inference_status",
                result.get("inference_status", "unknown")
            )
        }

    @staticmethod
    def _compare_model_metadata(
        before_metadata: Dict[str, str],
        after_metadata: Dict[str, str]
    ) -> Dict[str, Any]:
        """
        Determine whether both images were analyzed using
        the same model configuration and successful inference.
        """

        identity_fields = (
            "model_name",
            "model_version",
            "model_type",
            "model_status"
        )

        same_model = all(
            before_metadata.get(field) == after_metadata.get(field)
            and before_metadata.get(field) not in (None, "", "unknown")
            for field in identity_fields
        )

        both_inferences_successful = (
            before_metadata.get("inference_status") == "success"
            and after_metadata.get("inference_status") == "success"
        )

        comparable = same_model and both_inferences_successful

        if comparable:
            reliability = "comparable_model_and_successful_inference"
        elif not same_model:
            reliability = "model_configuration_mismatch"
        else:
            reliability = "inference_not_successful_or_unknown"

        return {
            "comparable": comparable,
            "reliability": reliability,
            "same_model": same_model,
            "both_inferences_successful": both_inferences_successful
        }

    # -----------------------------------------------------
    # METRIC CALCULATION
    # -----------------------------------------------------

    @staticmethod
    def _calculate_reduction(
        before_total: int,
        after_total: int
    ) -> Dict[str, Any]:

        absolute_reduction = before_total - after_total

        if before_total == 0:

            percentage_reduction = None

            rating = (
                "Not calculable - no baseline detections"
            )

        else:

            percentage_reduction = round(
                (absolute_reduction / before_total) * 100.0,
                1
            )

            if percentage_reduction >= 80.0:
                rating = "Exceptional Visual Debris Reduction"

            elif percentage_reduction >= 50.0:
                rating = "Substantial Visual Debris Reduction"

            elif percentage_reduction > 0.0:
                rating = "Moderate Visual Debris Reduction"

            elif percentage_reduction == 0.0:
                rating = "No Visual Debris Reduction"

            else:
                rating = "Visual Debris Increased"

        return {
            "absolute_reduction": absolute_reduction,
            "percentage_reduction": percentage_reduction,
            "effectiveness_rating": rating
        }

    # -----------------------------------------------------
    # CATEGORY COMPARISON
    # -----------------------------------------------------

    @staticmethod
    def _calculate_category_changes(
        before_counts: Dict[str, Any],
        after_counts: Dict[str, Any]
    ) -> Dict[str, Dict[str, int]]:

        categories = (
            set(before_counts.keys())
            | set(after_counts.keys())
        )

        changes = {}

        for category in sorted(categories):

            before_count = int(
                before_counts.get(category, 0) or 0
            )

            after_count = int(
                after_counts.get(category, 0) or 0
            )

            changes[category] = {
                "before": before_count,
                "after": after_count,
                "change": before_count - after_count
            }

        return changes

    # -----------------------------------------------------
    # MAIN CLEANUP ANALYSIS
    # -----------------------------------------------------

    def analyze_cleanup_event(
        self,
        title: str,
        location_name: str,
        latitude: float,
        longitude: float,
        event_date: str,
        organizer: str,
        volunteers_count: int,
        before_image_path: Path,
        after_image_path: Path,
        verified_weight_kg: Optional[float] = None,
        notes: str = ""
    ) -> Dict[str, Any]:

        # -------------------------------------------------
        # INPUT VALIDATION
        # -------------------------------------------------

        title = str(title).strip()
        location_name = str(location_name).strip()
        organizer = str(organizer).strip()
        notes = str(notes or "").strip()

        if not title:
            raise ValueError("Cleanup event title is required.")

        if not location_name:
            raise ValueError("Location name is required.")

        if not organizer:
            raise ValueError("Organizer name is required.")

        self._validate_coordinates(
            latitude,
            longitude
        )

        if isinstance(volunteers_count, bool) or not isinstance(
            volunteers_count,
            int
        ):
            raise ValueError(
                "volunteers_count must be an integer."
            )

        if volunteers_count < 0:
            raise ValueError(
                "volunteers_count cannot be negative."
            )

        if not event_date:
            raise ValueError(
                "Cleanup event date is required."
            )

        try:
            parsed_event_date = datetime.fromisoformat(
                str(event_date).replace("Z", "+00:00")
            )

            if parsed_event_date.tzinfo is not None:
                parsed_event_date = parsed_event_date.astimezone(
                    timezone.utc
                )

        except (ValueError, TypeError):
            raise ValueError(
                "event_date must be a valid ISO 8601 date or datetime."
            )

        before_image_path = self._validate_image(
            before_image_path,
            "Before"
        )

        after_image_path = self._validate_image(
            after_image_path,
            "After"
        )

        verified_weight_kg = self._validate_optional_weight(
            verified_weight_kg
        )

        # -------------------------------------------------
        # AI INFERENCE
        # -------------------------------------------------

        logger.info(
            "Starting cleanup impact analysis: %s",
            title
        )

        before_result = self.detector.analyze_image(
            before_image_path
        )

        self._validate_inference_result(
            before_result,
            "Before"
        )

        after_result = self.detector.analyze_image(
            after_image_path
        )

        self._validate_inference_result(
            after_result,
            "After"
        )

        before_total = int(before_result["total_objects"])
        after_total = int(after_result["total_objects"])

        metrics = self._calculate_reduction(
            before_total,
            after_total
        )

        category_changes = self._calculate_category_changes(
            before_result["detected_counts"],
            after_result["detected_counts"]
        )

        # -------------------------------------------------
        # MODEL COMPARISON
        # -------------------------------------------------

        before_metadata = self._get_model_metadata(
            before_result
        )

        after_metadata = self._get_model_metadata(
            after_result
        )

        model_comparison = self._compare_model_metadata(
            before_metadata,
            after_metadata
        )

        # -------------------------------------------------
        # DATABASE RECORD
        # -------------------------------------------------

        activity_id = f"cleanup_{uuid.uuid4().hex[:10]}"

        now_iso = datetime.now(
            timezone.utc
        ).isoformat()

        disclaimer = (
            "Scientific Validation Notice: Before-and-after "
            "object-count differences are automated visual estimates. "
            "Camera perspective, image quality, illumination, tidal "
            "conditions, and sand burial can affect detection results. "
            "The model comparison indicates whether both images used "
            "matching model configurations and successful inference; "
            "it does not establish scientific accuracy. A verified "
            "physical waste weight is a separate measurement. Visual "
            "object-count reduction must not be interpreted as a "
            "measured waste-removal mass."
        )

        conn = None

        try:
            conn = get_db_connection()

            conn.execute(
                """
                INSERT INTO cleanup_activities (
                    id,
                    title,
                    location_name,
                    latitude,
                    longitude,
                    event_date,
                    organizer,
                    volunteers_count,
                    before_image,
                    after_image,
                    before_observation_id,
                    after_observation_id,
                    before_annotated_filename,
                    after_annotated_filename,
                    before_count,
                    after_count,
                    reduction_pct,
                    verified_weight_kg,
                    status,
                    notes,
                    created_at
                )
                VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    activity_id,
                    title,
                    location_name,
                    float(latitude),
                    float(longitude),
                    str(event_date),
                    organizer,
                    volunteers_count,
                    before_image_path.name,
                    after_image_path.name,

                    # These are not observation records.
                    # Keep actual observation ID fields empty.
                    None,
                    None,

                    # Store annotated filenames in their own columns.
                    before_result.get("annotated_filename"),
                    after_result.get("annotated_filename"),

                    before_total,
                    after_total,
                    metrics["percentage_reduction"],
                    verified_weight_kg,
                    "completed",
                    notes,
                    now_iso
                )
            )

            conn.commit()

        except Exception:
            if conn is not None:
                conn.rollback()

            logger.exception(
                "Failed to save cleanup activity."
            )

            raise

        finally:
            if conn is not None:
                conn.close()

        # -------------------------------------------------
        # AUDIT LOG
        # -------------------------------------------------

        log_audit(
            action="CLEANUP_ANALYSIS_COMPLETED",
            entity_type="cleanup_activity",
            entity_id=activity_id,
            actor=organizer or "Operations Team",
            details={
                "percentage_reduction": metrics["percentage_reduction"],
                "absolute_reduction": metrics["absolute_reduction"],
                "verified_weight_kg": verified_weight_kg,
                "before_count": before_total,
                "after_count": after_total,
                "model_comparison": model_comparison
            }
        )

        # -------------------------------------------------
        # RESPONSE
        # -------------------------------------------------

        return {
            "activity_id": activity_id,
            "title": title,
            "location_name": location_name,
            "latitude": float(latitude),
            "longitude": float(longitude),
            "event_date": str(event_date),
            "organizer": organizer,
            "volunteers_count": volunteers_count,

            "before_image_url": (
                f"/uploads/{before_image_path.name}"
            ),

            "after_image_url": (
                f"/uploads/{after_image_path.name}"
            ),

            "before_annotated_url": before_result.get("annotated_url"),
            "after_annotated_url": after_result.get("annotated_url"),

            "before_counts": before_result["detected_counts"],
            "after_counts": after_result["detected_counts"],

            "category_changes": category_changes,

            "before_total": before_total,
            "after_total": after_total,

            "absolute_reduction": metrics["absolute_reduction"],
            "percentage_reduction": metrics["percentage_reduction"],

            "verified_weight_kg": verified_weight_kg,

            "effectiveness_rating": metrics["effectiveness_rating"],

            "analysis_reliability": model_comparison["reliability"],
            "model_comparison": model_comparison,

            "before_model": before_metadata,
            "after_model": after_metadata,

            "audit_notes": notes,
            "disclaimer": disclaimer,
            "created_at": now_iso
        }


cleanup_impact_service = CleanupImpactService()
