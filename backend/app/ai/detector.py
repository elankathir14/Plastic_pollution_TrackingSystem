
import logging
import math
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import cv2
import numpy as np
from PIL import ExifTags, Image

from app.core.config import settings


logger = logging.getLogger("aquatrace.detector")


# ---------------------------------------------------------
# TAXONOMY
# ---------------------------------------------------------

TAXONOMY_PATH = (
    settings.BASE_DIR
    / "ml"
    / "model_config"
    / "marine_classes.json"
)

try:
    import json

    with open(TAXONOMY_PATH, "r", encoding="utf-8") as file:
        TAXONOMY_DATA = json.load(file)

    MARINE_CLASSES = TAXONOMY_DATA.get("classes", {})

except Exception as exc:
    logger.warning("Marine taxonomy could not be loaded: %s", exc)
    MARINE_CLASSES = {}


# Only reasonably useful general COCO candidates are accepted.
# These are NOT confirmed marine-plastic classifications.
GENERAL_COCO_MAPPING = {
    "bottle": "plastic_bottle",
    "cup": "food_container",
}


# Aliases used by a custom marine-trained model.
CUSTOM_CLASS_ALIASES = {
    "plastic bottle": "plastic_bottle",
    "pet bottle": "plastic_bottle",
    "plastic bottle pet": "plastic_bottle",
    "plastic bag": "plastic_bag",
    "bag": "plastic_bag",
    "soft film": "plastic_bag",
    "food container": "food_container",
    "styrofoam": "food_container",
    "foam container": "food_container",
    "fishing gear": "fishing_gear",
    "ghost net": "fishing_gear",
    "fishing net": "fishing_gear",
    "fishing line": "fishing_gear",
    "rope": "fishing_gear",
    "beverage can": "beverage_can",
    "metal can": "beverage_can",
    "plastic fragment": "plastic_fragment",
    "hard plastic fragment": "plastic_fragment",
    "other marine litter": "other_marine_litter",
    "other coastal litter": "other_marine_litter",
}


# ---------------------------------------------------------
# HELPERS
# ---------------------------------------------------------

def hex_to_bgr(hex_str: str) -> Tuple[int, int, int]:
    """Convert a hexadecimal color into OpenCV BGR format."""

    try:
        value = str(hex_str).lstrip("#")

        if len(value) != 6:
            return (0, 255, 255)

        red = int(value[0:2], 16)
        green = int(value[2:4], 16)
        blue = int(value[4:6], 16)

        return (blue, green, red)

    except (ValueError, TypeError):
        return (0, 255, 255)


def normalize_class_name(name: str) -> str:
    """Normalize model labels for reliable class matching."""

    value = str(name).lower().strip()
    value = re.sub(r"[_\-]+", " ", value)
    value = re.sub(r"[^a-z0-9 ]", "", value)
    return re.sub(r"\s+", " ", value).strip()


def safe_float(value: Any, default: float = 0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------
# MARINE PLASTIC DETECTOR
# ---------------------------------------------------------

class MarinePlasticDetector:

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialize()

        return cls._instance

    def _initialize(self):
        """
        Initialize the hybrid detection engine.

        Priority:
        1. Custom marine-trained YOLO weights.
        2. General YOLO model with restricted provisional mapping.
        3. Diagnostic-only mode if model loading fails.
        """

        self._model = None
        self._model_loaded = False

        self._model_path_used = "none"
        self._model_type = "unavailable"
        self._model_status = "failed"

        self._model_error = None

        custom_weights = settings.MODEL_DIR / "marine_yolo.pt"
        general_model = settings.YOLO_MODEL_NAME

        try:
            from ultralytics import YOLO

            # First attempt: custom marine model.
            if custom_weights.exists():

                try:
                    logger.info(
                        "Loading custom marine YOLO model: %s",
                        custom_weights
                    )

                    self._model = YOLO(str(custom_weights))
                    self._model_loaded = True
                    self._model_path_used = str(custom_weights)
                    self._model_type = "custom_marine"
                    self._model_status = "ready"

                    logger.info("Custom marine model loaded successfully.")
                    return

                except Exception as exc:
                    logger.exception(
                        "Custom marine model failed. Trying general YOLO."
                    )
                    self._model_error = str(exc)

            # Second attempt: general YOLO model.
            logger.info("Loading general YOLO model: %s", general_model)

            self._model = YOLO(general_model)
            self._model_loaded = True
            self._model_path_used = str(general_model)
            self._model_type = "general_coco"
            self._model_status = "provisional"

            logger.info(
                "General YOLO loaded. Marine classifications will be provisional."
            )

        except Exception as exc:

            self._model = None
            self._model_loaded = False
            self._model_path_used = "diagnostic_engine"
            self._model_type = "unavailable"
            self._model_status = "failed"
            self._model_error = str(exc)

            logger.exception(
                "All YOLO model loading attempts failed."
            )

    # -----------------------------------------------------
    # MODEL INFORMATION
    # -----------------------------------------------------

    @property
    def is_loaded(self) -> bool:
        return self._model_loaded

    @property
    def model_name(self) -> str:
        return self._model_path_used

    @property
    def model_status(self) -> str:
        return self._model_status

    @property
    def model_type(self) -> str:
        return self._model_type

    # -----------------------------------------------------
    # IMAGE QUALITY ANALYSIS
    # -----------------------------------------------------

    def check_image_quality(self, img_path: Path) -> Dict[str, Any]:
        """Analyze image clarity, resolution and lighting."""

        cv_img = cv2.imread(str(img_path))

        if cv_img is None:
            return {
                "blur_variance": 0.0,
                "is_blurry": True,
                "quality_score": 0.0,
                "quality_grade": "invalid",
                "resolution": "0x0",
                "aspect_ratio": 1.0,
                "brightness_mean": 0.0,
                "is_dark": False,
                "is_overexposed": False,
                "warnings": [
                    "Image could not be decoded."
                ],
            }

        height, width = cv_img.shape[:2]

        gray = cv2.cvtColor(
            cv_img,
            cv2.COLOR_BGR2GRAY
        )

        blur_variance = float(
            cv2.Laplacian(gray, cv2.CV_64F).var()
        )

        is_blurry = (
            blur_variance < settings.BLUR_THRESHOLD_LAPLACIAN
        )

        brightness_mean = float(np.mean(gray))

        is_dark = brightness_mean < 42.0
        is_overexposed = brightness_mean > 225.0

        warnings = []

        if is_blurry:
            warnings.append(
                "Image appears blurry. Small debris may be missed."
            )

        if is_dark:
            warnings.append(
                "Image is underexposed. Detection reliability may decrease."
            )

        if is_overexposed:
            warnings.append(
                "Strong glare or reflection may affect detection."
            )

        if width < 480 or height < 480:
            warnings.append(
                f"Low image resolution: {width}x{height}."
            )

        clarity_score = min(
            1.0,
            blur_variance / 200.0
        )

        light_score = max(
            0.0,
            1.0 - (abs(brightness_mean - 128.0) / 128.0) * 0.5
        )

        resolution_score = min(
            1.0,
            (width * height) / (1280 * 720)
        )

        composite_score = round(
            clarity_score * 0.45
            + light_score * 0.35
            + resolution_score * 0.20,
            2
        )

        if composite_score >= 0.70:
            grade = "optimal"
        elif composite_score >= 0.45:
            grade = "acceptable"
        else:
            grade = "degraded"

        return {
            "blur_variance": round(blur_variance, 2),
            "is_blurry": is_blurry,
            "quality_score": composite_score,
            "quality_grade": grade,
            "resolution": f"{width}x{height}",
            "aspect_ratio": round(width / max(1, height), 2),
            "brightness_mean": round(brightness_mean, 1),
            "is_dark": is_dark,
            "is_overexposed": is_overexposed,
            "warnings": warnings,
        }

    # -----------------------------------------------------
    # EXIF GPS EXTRACTION
    # -----------------------------------------------------

    def extract_exif(self, img_path: Path) -> Dict[str, Any]:
        """Extract image GPS and camera metadata when available."""

        result = {
            "has_gps": False,
            "latitude": None,
            "longitude": None,
            "altitude": None,
            "datetime_original": None,
            "camera_make": None,
            "camera_model": None,
        }

        try:

            with Image.open(img_path) as image:

                exif = image.getexif()

                if not exif:
                    return result

                decoded = {
                    ExifTags.TAGS.get(key, key): value
                    for key, value in exif.items()
                }

                result["camera_make"] = (
                    str(decoded["Make"])
                    if "Make" in decoded else None
                )

                result["camera_model"] = (
                    str(decoded["Model"])
                    if "Model" in decoded else None
                )

                result["datetime_original"] = (
                    str(decoded["DateTimeOriginal"])
                    if "DateTimeOriginal" in decoded else None
                )

                gps_info = None

                try:
                    gps_info = exif.get_ifd(34853)
                except Exception:
                    gps_info = decoded.get("GPSInfo")

                if not gps_info:
                    return result

                gps_tags = {
                    ExifTags.GPSTAGS.get(key, key): value
                    for key, value in gps_info.items()
                }

                def rational_to_float(value):

                    try:
                        if hasattr(value, "numerator"):
                            return float(value)

                        if isinstance(value, (tuple, list)):
                            return float(value[0]) / float(value[1])

                        return float(value)

                    except (TypeError, ValueError, ZeroDivisionError):
                        raise ValueError("Invalid GPS coordinate value")

                def convert_to_degrees(values):

                    degrees = rational_to_float(values[0])
                    minutes = rational_to_float(values[1])
                    seconds = rational_to_float(values[2])

                    return (
                        degrees
                        + minutes / 60.0
                        + seconds / 3600.0
                    )

                lat_values = gps_tags.get("GPSLatitude")
                lat_ref = gps_tags.get("GPSLatitudeRef")

                lon_values = gps_tags.get("GPSLongitude")
                lon_ref = gps_tags.get("GPSLongitudeRef")

                if (
                    lat_values is not None
                    and lat_ref is not None
                    and lon_values is not None
                    and lon_ref is not None
                ):

                    latitude = convert_to_degrees(lat_values)
                    longitude = convert_to_degrees(lon_values)

                    if str(lat_ref).upper() == "S":
                        latitude = -latitude

                    if str(lon_ref).upper() == "W":
                        longitude = -longitude

                    if (
                        -90 <= latitude <= 90
                        and -180 <= longitude <= 180
                    ):

                        result["has_gps"] = True
                        result["latitude"] = round(latitude, 6)
                        result["longitude"] = round(longitude, 6)

                altitude = gps_tags.get("GPSAltitude")

                if altitude is not None:
                    try:
                        result["altitude"] = round(
                            rational_to_float(altitude),
                            1
                        )
                    except Exception:
                        pass

        except Exception as exc:
            logger.debug("EXIF extraction skipped: %s", exc)

        return result

    # -----------------------------------------------------
    # CLASSIFICATION
    # -----------------------------------------------------

    def _map_coco_to_marine(
        self,
        coco_name: str
    ) -> Optional[str]:
        """
        Map only selected general COCO classes.

        These mappings are provisional and must not be treated
        as confirmed marine-plastic classifications.
        """

        normalized = normalize_class_name(coco_name)

        return GENERAL_COCO_MAPPING.get(normalized)

    def _map_custom_to_marine(
        self,
        model_name: str
    ) -> Optional[str]:
        """Map custom model labels to the marine taxonomy."""

        normalized = normalize_class_name(model_name)

        # Direct taxonomy key match.
        for class_key in MARINE_CLASSES:

            if normalize_class_name(class_key) == normalized:
                return class_key

        # Alias match.
        mapped = CUSTOM_CLASS_ALIASES.get(normalized)

        if mapped in MARINE_CLASSES:
            return mapped

        # Display-name match.
        for class_key, metadata in MARINE_CLASSES.items():

            display_name = normalize_class_name(
                metadata.get("display_name", "")
            )

            if display_name == normalized:
                return class_key

        return None

    # -----------------------------------------------------
    # DETECTION
    # -----------------------------------------------------

    def analyze_image(
        self,
        img_path: Path,
        confidence_threshold: float = 0.28,
        iou_threshold: float = 0.45,
    ) -> Dict[str, Any]:
        """
        Analyze an image using hybrid YOLO detection.

        Custom marine model:
            Marine-specific classification.

        General COCO model:
            Restricted provisional classification.

        Diagnostic fallback:
            Reports inference unavailable.
        """

        start_time = time.time()

        img_path = Path(img_path)

        if not img_path.exists() or not img_path.is_file():
            raise FileNotFoundError(
                f"Image file does not exist: {img_path}"
            )

        if not 0.0 <= confidence_threshold <= 1.0:
            raise ValueError(
                "Confidence threshold must be between 0 and 1."
            )

        if not 0.0 < iou_threshold <= 1.0:
            raise ValueError(
                "IOU threshold must be greater than 0 and at most 1."
            )

        quality = self.check_image_quality(img_path)
        exif = self.extract_exif(img_path)

        cv_img = cv2.imread(str(img_path))

        if cv_img is None:
            raise ValueError(
                "Invalid or unsupported image. Use a valid JPG, PNG or WEBP."
            )

        img_h, img_w = cv_img.shape[:2]

        detections = []
        counts_by_cat = {}

        raw_candidates_count = 0
        inference_time_ms = 0.0

        inference_status = "model_unavailable"
        classification_mode = self._model_type

        inference_warnings = []

        # -------------------------------------------------
        # RUN YOLO
        # -------------------------------------------------

        if self._model_loaded and self._model is not None:

            try:

                inference_start = time.time()

                results = self._model.predict(
                    source=cv_img,
                    conf=confidence_threshold,
                    iou=iou_threshold,
                    imgsz=640,
                    verbose=False,
                )

                inference_time_ms = round(
                    (time.time() - inference_start) * 1000,
                    1
                )

                inference_status = "success"

                if results and len(results) > 0:

                    result = results[0]
                    boxes = result.boxes

                    raw_candidates_count = (
                        len(boxes) if boxes is not None else 0
                    )

                    names = result.names

                    if boxes is not None:

                        for box in boxes:

                            cls_id = int(box.cls[0].item())

                            if isinstance(names, dict):
                                original_name = names.get(
                                    cls_id,
                                    str(cls_id)
                                )
                            else:
                                original_name = (
                                    names[cls_id]
                                    if cls_id < len(names)
                                    else str(cls_id)
                                )

                            conf = float(box.conf[0].item())

                            # ---------------------------------
                            # HYBRID CLASS MAPPING
                            # ---------------------------------

                            if self._model_type == "custom_marine":

                                mapped_class = (
                                    self._map_custom_to_marine(
                                        original_name
                                    )
                                )

                                detection_source = "custom_marine_yolo"
                                classification_status = "marine_model"

                            else:

                                mapped_class = (
                                    self._map_coco_to_marine(
                                        original_name
                                    )
                                )

                                detection_source = "general_yolo"
                                classification_status = "provisional"

                            # Unsupported classes are ignored.
                            if mapped_class is None:
                                continue

                            class_meta = MARINE_CLASSES.get(
                                mapped_class,
                                {}
                            )

                            display_name = class_meta.get(
                                "display_name",
                                mapped_class.replace("_", " ").title()
                            )

                            # ---------------------------------
                            # BOUNDING BOX
                            # ---------------------------------

                            xyxy = box.xyxy[0].tolist()

                            x1 = max(
                                0.0,
                                min(float(img_w), float(xyxy[0]))
                            )

                            y1 = max(
                                0.0,
                                min(float(img_h), float(xyxy[1]))
                            )

                            x2 = max(
                                0.0,
                                min(float(img_w), float(xyxy[2]))
                            )

                            y2 = max(
                                0.0,
                                min(float(img_h), float(xyxy[3]))
                            )

                            if x2 <= x1 or y2 <= y1:
                                continue

                            hazard_weight = safe_float(
                                class_meta.get("hazard_weight", 1.0),
                                1.0
                            )

                            detections.append({
                                "x1": round(x1, 1),
                                "y1": round(y1, 1),
                                "x2": round(x2, 1),
                                "y2": round(y2, 1),

                                "confidence": round(conf, 3),

                                "class_id": cls_id,
                                "class_name": mapped_class,
                                "original_model_class": str(original_name),

                                "display_name": display_name,

                                "display_name_ta": class_meta.get(
                                    "display_name_ta",
                                    display_name
                                ),

                                "hazard_level": class_meta.get(
                                    "hazard_level",
                                    "medium"
                                ),

                                "hazard_weight": hazard_weight,

                                "decomposition_years": class_meta.get(
                                    "decomposition_years",
                                    100
                                ),

                                "color_hex": class_meta.get(
                                    "color_hex",
                                    "#0ea5e9"
                                ),

                                "detection_source": detection_source,

                                "classification_status": classification_status,
                            })

            except Exception as exc:

                logger.exception(
                    "YOLO inference failed for %s",
                    img_path.name
                )

                inference_status = "inference_error"

                inference_warnings.append(
                    "AI inference failed. Detection results are unavailable."
                )

                self._model_error = str(exc)

        else:

            inference_warnings.append(
                "No YOLO model is loaded. Only image diagnostics were performed."
            )

        # -------------------------------------------------
        # DETECTION COUNTS
        # -------------------------------------------------

        total_hazard_weighted = 0.0

        for detection in detections:

            category = detection["class_name"]

            counts_by_cat[category] = (
                counts_by_cat.get(category, 0) + 1
            )

            total_hazard_weighted += (
                detection["hazard_weight"]
            )

        total_detected = len(detections)

        # -------------------------------------------------
        # ANNOTATED IMAGE
        # -------------------------------------------------

        settings.ANNOTATED_DIR.mkdir(
            parents=True,
            exist_ok=True
        )

        extension = img_path.suffix.lower()

        if extension not in {".jpg", ".jpeg", ".png", ".webp"}:
            extension = ".jpg"

        annotated_filename = (
            f"annotated_{uuid.uuid4().hex[:12]}{extension}"
        )

        annotated_path = (
            settings.ANNOTATED_DIR / annotated_filename
        )

        annotated_cv = cv_img.copy()

        for detection in detections:

            x1 = int(detection["x1"])
            y1 = int(detection["y1"])
            x2 = int(detection["x2"])
            y2 = int(detection["y2"])

            color = hex_to_bgr(
                detection["color_hex"]
            )

            cv2.rectangle(
                annotated_cv,
                (x1, y1),
                (x2, y2),
                color,
                3
            )

            confidence_percent = int(
                detection["confidence"] * 100
            )

            label = (
                f"{detection['display_name']} "
                f"({confidence_percent}%)"
            )

            font_scale = 0.55
            thickness = 1

            (text_w, text_h), _ = cv2.getTextSize(
                label,
                cv2.FONT_HERSHEY_SIMPLEX,
                font_scale,
                thickness
            )

            badge_y1 = max(0, y1 - text_h - 10)
            badge_y2 = y1

            badge_x2 = min(
                img_w,
                x1 + text_w + 12
            )

            cv2.rectangle(
                annotated_cv,
                (x1, badge_y1),
                (badge_x2, badge_y2),
                color,
                -1
            )

            cv2.putText(
                annotated_cv,
                label,
                (x1 + 6, max(text_h, badge_y2 - 5)),
                cv2.FONT_HERSHEY_SIMPLEX,
                font_scale,
                (255, 255, 255),
                thickness,
                cv2.LINE_AA
            )

        saved = cv2.imwrite(
            str(annotated_path),
            annotated_cv
        )

        if not saved or not annotated_path.exists():

            raise RuntimeError(
                "Failed to save the annotated image."
            )

        # -------------------------------------------------
        # EXPLAINABLE AI
        # -------------------------------------------------

        key_factors = []

        if total_detected > 0:

            dominant_item = max(
                counts_by_cat.items(),
                key=lambda item: item[1]
            )[0]

            dominant_name = MARINE_CLASSES.get(
                dominant_item,
                {}
            ).get(
                "display_name",
                dominant_item
            )

            key_factors.append(
                f"Dominant debris candidate: {dominant_name} "
                f"({counts_by_cat[dominant_item]} detections)."
            )

            average_confidence = np.mean([
                detection["confidence"]
                for detection in detections
            ])

            key_factors.append(
                f"Average detection confidence: "
                f"{average_confidence * 100:.1f}%."
            )

            if any(
                detection["hazard_level"] == "critical"
                for detection in detections
            ):

                key_factors.append(
                    "A critical hazard category was detected."
                )

        elif inference_status == "success":

            key_factors.append(
                "No supported marine litter candidates were detected "
                "above the selected confidence threshold."
            )

        else:

            key_factors.append(
                "No reliable AI detection result is available."
            )

        # Explicitly communicate model limitations.
        if self._model_type == "general_coco":

            key_factors.append(
                "General YOLO classifications are provisional "
                "and are not marine-specific confirmations."
            )

        elif self._model_type == "custom_marine":

            key_factors.append(
                "Marine-specific classification was performed "
                "using custom model weights."
            )

        if inference_status != "success":

            key_factors.extend(inference_warnings)

        # -------------------------------------------------
        # RELIABILITY
        # -------------------------------------------------

        if (
            inference_status != "success"
            or quality["quality_score"] < 0.45
        ):

            reliability = "Low"

        elif (
            quality["quality_score"] >= 0.70
            and not quality["is_blurry"]
        ):

            reliability = "High"

        else:

            reliability = "Medium"

        if self._model_type == "general_coco" and reliability == "High":
            # Image quality does not make a general model marine-specific.
            reliability = "Medium"

        limitations = [
            "General COCO model candidates are provisional, not confirmed plastic detections.",
            "A custom marine-trained model is required for reliable marine-specific classification.",
            "Underwater refraction, surface reflections and turbid coastal water may obscure debris.",
            "Very small or heavily weathered items may fall below the detection threshold.",
            "Detection is limited to visible objects represented in the model training data.",
            "Image GPS metadata may be missing or inaccurate.",
        ]

        hazard_score = round(
            min(100.0, total_hazard_weighted * 12.5),
            1
        )

        # -------------------------------------------------
        # FINAL RESPONSE
        # -------------------------------------------------

        return {
            "annotated_filename": annotated_filename,

            "annotated_url": (
                f"/uploads/annotated/{annotated_filename}"
            ),

            "total_objects": total_detected,

            "detected_counts": counts_by_cat,

            "hazard_score": hazard_score,

            "detections": detections,

            "quality": quality,

            "exif": exif,

            "analysis_status": inference_status,

            "explainable_ai": {

                "model_name": self.model_name,

                "model_version": (
                    "AquaTrace-Hybrid-Marine-v1.0"
                ),

                "model_type": self._model_type,

                "model_status": self._model_status,

                "inference_status": inference_status,

                "classification_mode": classification_mode,

                "inference_time_ms": inference_time_ms,

                "confidence_threshold_used": confidence_threshold,

                "total_candidates_analyzed": raw_candidates_count,

                "detected_count": total_detected,

                "key_factors": key_factors,

                "reliability_assessment": reliability,

                "model_limitations": limitations,

                "warnings": (
                    quality["warnings"] + inference_warnings
                ),
            },
        }
