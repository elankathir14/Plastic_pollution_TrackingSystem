
import csv
import hashlib
import io
import json
import logging
import secrets
import uuid
import asyncio
from app.ai.gemini_service import gemini_service
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from PIL import Image, UnidentifiedImageError

from fastapi import (
    APIRouter,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    UploadFile,
)
from fastapi.responses import PlainTextResponse

from app.ai.detector import MarinePlasticDetector
from app.core.config import settings
from app.database.db import get_db_connection, log_audit
from app.geospatial.drift_predictor import PlasticDriftPredictor
from app.geospatial.hotspot_engine import HotspotIntelligenceEngine
from app.services.cleanup_optimizer import CleanupOptimizationService
from app.services.impact_analysis import CleanupImpactService

logger = logging.getLogger("aquatrace.api")

router = APIRouter()

detector = MarinePlasticDetector()
hotspot_engine = HotspotIntelligenceEngine(
    eps_km=settings.DBSCAN_EPS_KM,
    min_samples=settings.DBSCAN_MIN_SAMPLES,
)
drift_predictor = PlasticDriftPredictor()
cleanup_service = CleanupOptimizationService()
impact_service = CleanupImpactService()

ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
ALLOWED_REPORT_STATUSES = {"verified", "rejected", "investigating"}
MAX_UPLOAD_SIZE = settings.MAX_IMAGE_SIZE_BYTES


# ---------------------------------------------------------
# COMMON HELPERS
# ---------------------------------------------------------

def utc_now():
    return datetime.now(timezone.utc).isoformat()


def validate_coordinates(latitude, longitude):
    if latitude is None or longitude is None:
        return False

    try:
        lat = float(latitude)
        lon = float(longitude)
    except (TypeError, ValueError):
        return False

    return -90 <= lat <= 90 and -180 <= lon <= 180


def get_admin_access(x_admin_api_key: Optional[str]):
    configured_key = settings.ADMIN_API_KEY

    # Server configuration is missing
    if not configured_key:
        raise HTTPException(
            status_code=503,
            detail="Admin authentication is not configured."
        )

    # Request does not include an API key
    if not x_admin_api_key:
        raise HTTPException(
            status_code=401,
            detail="Admin API key is required."
        )

    # Request contains an invalid API key
    if not secrets.compare_digest(
        str(x_admin_api_key),
        str(configured_key)
    ):
        raise HTTPException(
            status_code=401,
            detail="Invalid admin API key."
        )


def audit_event(action, entity_type, entity_id, actor="system", details=None):
    try:
        log_audit(
            action,
            entity_type,
            entity_id,
            actor=actor,
            details=details,
        )
    except Exception:
        logger.exception("Audit logging failed for %s", action)



async def save_validated_image(upload: UploadFile, prefix=""):
    """
    Stream an uploaded image with size, format and dimension validation.
    """
    original_name = upload.filename or ""
    extension = Path(original_name).suffix.lower()

    if extension not in ALLOWED_EXTENSIONS:
        raise HTTPException(
            status_code=415,
            detail="Unsupported image format. Use JPG, JPEG, PNG or WEBP.",
        )

    filename = f"{prefix}{uuid.uuid4().hex}{extension}"
    destination = settings.UPLOAD_DIR / filename
    total_size = 0

    try:
        with destination.open("wb") as output:
            while True:
                chunk = await upload.read(1024 * 1024)

                if not chunk:
                    break

                total_size += len(chunk)

                if total_size > MAX_UPLOAD_SIZE:
                    raise HTTPException(
                        status_code=413,
                        detail="Image exceeds the maximum permitted upload size.",
                    )

                output.write(chunk)

        if total_size == 0:
            raise HTTPException(
                status_code=400,
                detail="Uploaded image is empty.",
            )

        with Image.open(destination) as image:
            width, height = image.size

            if width <= 0 or height <= 0:
                raise HTTPException(
                    status_code=422,
                    detail="Invalid image dimensions.",
                )

            if width * height > settings.MAX_IMAGE_PIXELS:
                raise HTTPException(
                    status_code=413,
                    detail="Image dimensions exceed the maximum permitted limit.",
                )

            image.verify()

        return filename, destination

    except HTTPException:
        destination.unlink(missing_ok=True)
        raise

    except Image.DecompressionBombError:
        destination.unlink(missing_ok=True)
        raise HTTPException(
            status_code=413,
            detail="Image dimensions exceed the maximum permitted limit.",
        )

    except (UnidentifiedImageError, OSError, ValueError):
        destination.unlink(missing_ok=True)
        raise HTTPException(
            status_code=422,
            detail="Uploaded file is not a valid supported image.",
        )

    except Exception:
        destination.unlink(missing_ok=True)
        logger.exception("Image upload failed")
        raise HTTPException(
            status_code=500,
            detail="Unable to process uploaded image.",
        )

    finally:
        await upload.close()



def compute_file_hash(file_path: Path):
    hasher = hashlib.sha256()

    with file_path.open("rb") as file:
        for chunk in iter(lambda: file.read(8192), b""):
            hasher.update(chunk)

    return hasher.hexdigest()


def safe_json(value, fallback):
    try:
        return json.loads(value) if value else fallback
    except (ValueError, TypeError):
        return fallback


def observation_image_urls(row):
    return {
        "image_url": f"/uploads/{row['image_filename']}",
        "annotated_image_url": (
            f"/uploads/annotated/{row['annotated_filename']}"
            if row["annotated_filename"]
            else None
        ),
    }


def insert_observation(
    conn,
    observation_id,
    filename,
    analysis,
    latitude,
    longitude,
    location_name,
    location_source,
    verification_status,
    created_at,
):
    conn.execute(
        """
        INSERT INTO observations (
            id,
            image_filename,
            annotated_filename,
            latitude,
            longitude,
            location_name,
            location_source,
            total_objects,
            detected_classes_json,
            detections_detail_json,
            quality_score,
            is_blurry,
            blur_variance,
            hazard_score,
            explainability_notes,
            verification_status,
            created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            observation_id,
            filename,
            analysis.get("annotated_filename"),
            latitude,
            longitude,
            location_name,
            location_source,
            analysis["total_objects"],
            json.dumps(analysis["detected_counts"]),
            json.dumps(analysis["detections"]),
            analysis["quality"]["quality_score"],
            int(analysis["quality"]["is_blurry"]),
            analysis["quality"]["blur_variance"],
            analysis["hazard_score"],
            json.dumps(analysis["explainable_ai"]),
            verification_status,
            created_at,
        ),
    )


def refresh_hotspots_safely():
    try:
        return hotspot_engine.compute_hotspots()
    except Exception:
        logger.exception("Hotspot refresh failed")
        return []


# ---------------------------------------------------------
# AI DETECTION
# ---------------------------------------------------------


@router.post("/detections/analyze")
async def analyze_and_record_detection(
    image: UploadFile = File(...),
    latitude: Optional[float] = Form(None),
    longitude: Optional[float] = Form(None),
    location_name: Optional[str] = Form(None),
    confidence_threshold: float = Form(0.28),
    auto_create_observation: bool = Form(True),
):
    if not 0.05 <= confidence_threshold <= 0.95:
        raise HTTPException(
            status_code=422,
            detail="Confidence threshold must be between 0.05 and 0.95.",
        )

    if (latitude is None) != (longitude is None):
        raise HTTPException(
            status_code=422,
            detail="Latitude and longitude must be provided together.",
        )

    if latitude is not None and not validate_coordinates(
        latitude, longitude
    ):
        raise HTTPException(
            status_code=422,
            detail="Invalid geographic coordinates.",
        )

    filename, saved_path = await save_validated_image(image)

    try:
        # 1. Run marine plastic detection
        analysis = await asyncio.to_thread(
            detector.analyze_image,
            saved_path,
            confidence_threshold=confidence_threshold,
        )

        if not isinstance(analysis, dict):
            raise RuntimeError("AI detector returned an invalid response.")

        # 2. Resolve GPS coordinates
        # Priority: Manual GPS > EXIF GPS > No location

        exif = analysis.get("exif") or {}

        if latitude is not None and longitude is not None:
            final_lat = float(latitude)
            final_lon = float(longitude)
            location_source = "manual_picker"

        else:
            exif_lat = exif.get("latitude")
            exif_lon = exif.get("longitude")

            if (
                exif.get("has_gps")
                and validate_coordinates(exif_lat, exif_lon)
            ):
                final_lat = float(exif_lat)
                final_lon = float(exif_lon)
                location_source = "exif_gps"

            else:
                final_lat = None
                final_lon = None
                location_source = "unknown"

        has_location = validate_coordinates(
            final_lat,
            final_lon,
        )

        if not has_location:
            final_lat = None
            final_lon = None
            location_source = "unknown"

        # 3. Resolve location name
        resolved_name = (
            location_name.strip()
            if location_name and location_name.strip()
            else (
                f"Coastal Coordinate ({final_lat:.4f}, {final_lon:.4f})"
                if has_location
                else "Location not provided"
            )
        )

        # 4. Validate persistence requirements
        if auto_create_observation and not has_location:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Valid GPS coordinates are required to save an "
                    "observation. Provide manual coordinates or upload "
                    "an image containing valid EXIF GPS."
                ),
            )

        observation_id = f"obs_{uuid.uuid4().hex[:12]}"
        created_at = utc_now()

        # GPS metadata does not prove authenticity.
        verification_status = "pending"

        # 5. Generate Gemini environmental assessment
        explainability = analysis.get("explainable_ai") or {}

        ai_insights = {
            "success": False,
            "text": None,
            "error": "Gemini analysis was not completed.",
        }

        gemini_input = {
            "total_objects": analysis.get("total_objects", 0),
            "detected_counts": analysis.get("detected_counts", {}),
            "hazard_score": analysis.get("hazard_score"),
            "detections": analysis.get("detections", []),
            "quality": analysis.get("quality", {}),
            "model_type": explainability.get(
                "model_type",
                analysis.get("model_type", "unknown"),
            ),
            "model_status": explainability.get(
                "model_status",
                analysis.get("model_status", "unknown"),
            ),
            "explainability": explainability,
            "location": {
                "name": resolved_name,
                "latitude": final_lat,
                "longitude": final_lon,
                "source": location_source,
            },
            "verification_status": verification_status,
        }

        try:
            ai_insights = await asyncio.to_thread(
                gemini_service.explain_detection,
                gemini_input,
            )

        except Exception:
            logger.exception("Gemini environmental analysis failed")

            ai_insights = {
                "success": False,
                "text": None,
                "error": (
                    "Environmental AI analysis is temporarily unavailable."
                ),
            }

        # 6. Save observation
        if auto_create_observation:
            conn = get_db_connection()

            try:
                insert_observation(
                    conn=conn,
                    observation_id=observation_id,
                    filename=filename,
                    analysis=analysis,
                    latitude=final_lat,
                    longitude=final_lon,
                    location_name=resolved_name,
                    location_source=location_source,
                    verification_status=verification_status,
                    created_at=created_at,
                )

                conn.commit()

            except Exception:
                conn.rollback()
                logger.exception(
                    "Observation database insertion failed"
                )

                raise HTTPException(
                    status_code=500,
                    detail="Could not save the observation.",
                )

            finally:
                conn.close()

            # 7. Refresh hotspots only for saved observations
            refresh_hotspots_safely()

        # 8. Return detection and environmental intelligence
        return {
            "observation_id": (
                observation_id if auto_create_observation else None
            ),
            "image_url": f"/uploads/{filename}",
            "annotated_image_url": analysis.get("annotated_url"),
            "latitude": final_lat,
            "longitude": final_lon,
            "location_name": resolved_name,
            "location_source": location_source,
            "total_objects": analysis["total_objects"],
            "detected_counts": analysis["detected_counts"],
            "hazard_score": analysis["hazard_score"],
            "detections": analysis["detections"],
            "quality": analysis["quality"],
            "exif": exif,
            "explainable_ai": analysis["explainable_ai"],
            "gemini_environmental_assessment": ai_insights,
            "model_type": explainability.get(
                "model_type", "unknown"
            ),
            "model_status": explainability.get(
                "model_status", "unknown"
            ),
            "explainability": explainability,
            "verification_status": (
                verification_status if auto_create_observation else None
            ),
            "created_at": created_at,
        }

    except HTTPException:
        saved_path.unlink(missing_ok=True)
        raise

    except Exception:
        saved_path.unlink(missing_ok=True)
        logger.exception("Detection analysis failed")

        raise HTTPException(
            status_code=500,
            detail="AI detection could not be completed.",
        )


# ---------------------------------------------------------
# OBSERVATION LIST AND DETAIL
# ---------------------------------------------------------

@router.get("/detections")
async def list_detections(
    status: Optional[str] = None,
    category: Optional[str] = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    conn = get_db_connection()

    try:
        query = "SELECT * FROM observations WHERE 1=1"
        params = []

        if status:
            if status not in {"verified", "pending", "rejected"}:
                raise HTTPException(status_code=422, detail="Invalid status filter.")

            query += " AND verification_status = ?"
            params.append(status)

        query += " ORDER BY created_at DESC"

        cursor = conn.execute(query, params)
        rows = cursor.fetchall()

        results = []

        for row in rows:
            counts = safe_json(row["detected_classes_json"], {})

            if category and category not in counts:
                continue

            urls = observation_image_urls(row)

            results.append({
                "observation_id": row["id"],
                **urls,
                "latitude": row["latitude"],
                "longitude": row["longitude"],
                "location_name": row["location_name"],
                "location_source": row["location_source"],
                "total_objects": row["total_objects"],
                "detected_counts": counts,
                "hazard_score": row["hazard_score"],
                "quality_score": row["quality_score"],
                "is_blurry": bool(row["is_blurry"]),
                "blur_variance": row["blur_variance"],
                "verification_status": row["verification_status"],
                "created_at": row["created_at"],
            })

        total = len(results)

        return {
            "count": min(limit, max(0, total - offset)),
            "total": total,
            "limit": limit,
            "offset": offset,
            "detections": results[offset:offset + limit],
        }

    finally:
        conn.close()


@router.get("/detections/{obs_id}")
async def get_detection_detail(obs_id: str):
    conn = get_db_connection()

    try:
        row = conn.execute(
            "SELECT * FROM observations WHERE id = ?",
            (obs_id,),
        ).fetchone()

        if not row:
            raise HTTPException(status_code=404, detail="Observation not found.")

        return {
            "observation_id": row["id"],
            **observation_image_urls(row),
            "latitude": row["latitude"],
            "longitude": row["longitude"],
            "location_name": row["location_name"],
            "location_source": row["location_source"],
            "total_objects": row["total_objects"],
            "detected_counts": safe_json(row["detected_classes_json"], {}),
            "detections": safe_json(row["detections_detail_json"], []),
            "hazard_score": row["hazard_score"],
            "quality_score": row["quality_score"],
            "is_blurry": bool(row["is_blurry"]),
            "blur_variance": row["blur_variance"],
            "explainable_ai": safe_json(row["explainability_notes"], {}),
            "verification_status": row["verification_status"],
            "created_at": row["created_at"],
        }

    finally:
        conn.close()


# ---------------------------------------------------------
# HOTSPOT INTELLIGENCE
# ---------------------------------------------------------

@router.get("/hotspots")
async def get_hotspots():
    conn = get_db_connection()

    try:
        rows = conn.execute(
            """
            SELECT *
            FROM hotspots
            ORDER BY hotspot_priority_index DESC
            """
        ).fetchall()

        hotspots = []

        category_names = {
            "plastic_bottle": "Plastic Bottle",
            "plastic_bag": "Plastic Bag",
            "food_container": "Food Container",
            "fishing_gear": "Fishing Gear",
            "beverage_can": "Beverage Can",
            "plastic_fragment": "Plastic Fragment",
            "other_marine_litter": "Other Marine Litter",
        }

        for row in rows:
            dominant = row["dominant_category"]

            hotspots.append({
                "id": row["id"],
                "cluster_id": row["cluster_id"],
                "centroid_lat": row["centroid_lat"],
                "centroid_lon": row["centroid_lon"],
                "location_name": row["location_name"],
                "observation_count": row["observation_count"],
                "total_waste_count": row["total_waste_count"],
                "hotspot_priority_index": row["hotspot_priority_index"],
                "priority_level": row["priority_level"],
                "dominant_category": dominant,
                "dominant_category_name": category_names.get(
                    dominant,
                    "Other Marine Litter",
                ),
                "category_distribution": safe_json(
                    row["category_distribution_json"],
                    {},
                ),
                "radius_meters": row["radius_meters"],
                "explanation": row["explanation"],
                "last_observed_at": row["last_observed_at"],
                "updated_at": row["updated_at"],
                "supporting_observations": [],
            })

        return {"count": len(hotspots), "hotspots": hotspots}

    finally:
        conn.close()


@router.post("/hotspots/refresh")
async def refresh_hotspots(
    x_admin_api_key: Optional[str] = Header(None),
):
    get_admin_access(x_admin_api_key)

    hotspots = hotspot_engine.compute_hotspots()

    return {
        "message": "Hotspots successfully recomputed.",
        "total_hotspots": len(hotspots),
        "hotspots": hotspots,
    }


# ---------------------------------------------------------
# DRIFT PREDICTION
# ---------------------------------------------------------

@router.get("/predictions/{obs_id}")
async def get_drift_prediction(
    obs_id: str,
    horizon_hours: int = Query(72, ge=24, le=168),
):
    conn = get_db_connection()

    try:
        row = conn.execute(
            """
            SELECT latitude, longitude, verification_status
            FROM observations
            WHERE id = ?
            """,
            (obs_id,),
        ).fetchone()

        if not row:
            raise HTTPException(
                status_code=404,
                detail="Observation record not found.",
            )

        if not validate_coordinates(row["latitude"], row["longitude"]):
            raise HTTPException(
                status_code=422,
                detail="This observation has no valid GPS coordinates.",
            )

        prediction = drift_predictor.predict_drift(
            observation_id=obs_id,
            start_lat=row["latitude"],
            start_lon=row["longitude"],
            horizon_hours=horizon_hours,
        )

        return {
            **prediction,
            "observation_verification_status": row["verification_status"],
        }

    finally:
        conn.close()


# ---------------------------------------------------------
# CLEANUP RECOMMENDATIONS AND ROUTING
# ---------------------------------------------------------

@router.get("/cleanup/recommendations")
async def get_cleanup_recommendations(
    max_targets: int = Query(8, ge=1, le=20),
):
    recommendations = cleanup_service.rank_cleanup_targets(
        max_targets=max_targets,
    )

    return {
        "count": len(recommendations),
        "recommendations": recommendations,
    }


@router.post("/cleanup/plan-route")
async def plan_cleanup_route(
    base_lat: float = Form(13.0827),
    base_lon: float = Form(80.2707),
    base_name: str = Form("Operations Harbor Base"),
    selected_ids: Optional[str] = Form(None),
):
    if not validate_coordinates(base_lat, base_lon):
        raise HTTPException(status_code=422, detail="Invalid base coordinates.")

    try:
        id_list = json.loads(selected_ids) if selected_ids else None

        if id_list is not None and (
            not isinstance(id_list, list)
            or not all(isinstance(item, str) for item in id_list)
        ):
            raise ValueError("Selected IDs must be a JSON list of strings.")

    except (ValueError, TypeError):
        raise HTTPException(
            status_code=422,
            detail="selected_ids must contain a valid JSON array of hotspot IDs.",
        )

    try:
        return cleanup_service.generate_route_plan(
            base_lat=base_lat,
            base_lon=base_lon,
            base_name=base_name,
            selected_hotspot_ids=id_list,
        )

    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# ---------------------------------------------------------
# BEFORE / AFTER CLEANUP IMPACT
# ---------------------------------------------------------

@router.post("/cleanup/activities")
async def create_cleanup_activity(
    title: str = Form(...),
    location_name: str = Form(...),
    latitude: float = Form(...),
    longitude: float = Form(...),
    event_date: str = Form(...),
    organizer: str = Form("Volunteer Coalition"),
    volunteers_count: int = Form(10),
    before_image: UploadFile = File(...),
    after_image: UploadFile = File(...),
    verified_weight_kg: Optional[float] = Form(None),
    notes: Optional[str] = Form(""),
):
    if not validate_coordinates(latitude, longitude):
        raise HTTPException(status_code=422, detail="Invalid cleanup coordinates.")

    if volunteers_count < 0:
        raise HTTPException(
            status_code=422,
            detail="Volunteer count cannot be negative.",
        )

    if verified_weight_kg is not None and verified_weight_kg < 0:
        raise HTTPException(
            status_code=422,
            detail="Verified weight cannot be negative.",
        )

    before_name, before_path = await save_validated_image(
        before_image,
        prefix="before_",
    )

    try:
        after_name, after_path = await save_validated_image(
            after_image,
            prefix="after_",
        )
    except Exception:
        before_path.unlink(missing_ok=True)
        raise

    try:
        result = impact_service.analyze_cleanup_event(
            title=title,
            location_name=location_name,
            latitude=latitude,
            longitude=longitude,
            event_date=event_date,
            organizer=organizer,
            volunteers_count=volunteers_count,
            before_image_path=before_path,
            after_image_path=after_path,
            verified_weight_kg=verified_weight_kg,
            notes=notes or "",
        )

        return {
            **result,
            "before_image_url": f"/uploads/{before_name}",
            "after_image_url": f"/uploads/{after_name}",
        }

    except ValueError as exc:
        before_path.unlink(missing_ok=True)
        after_path.unlink(missing_ok=True)
        raise HTTPException(status_code=422, detail=str(exc))

    except Exception:
        before_path.unlink(missing_ok=True)
        after_path.unlink(missing_ok=True)
        logger.exception("Cleanup impact analysis failed")
        raise HTTPException(
            status_code=500,
            detail="Cleanup impact analysis could not be completed.",
        )


@router.get("/cleanup/activities")
async def list_cleanup_activities():
    conn = get_db_connection()

    try:
        rows = conn.execute(
            """
            SELECT *
            FROM cleanup_activities
            ORDER BY event_date DESC
            """
        ).fetchall()

        activities = []

        for row in rows:
            activities.append({
                "activity_id": row["id"],
                "title": row["title"],
                "location_name": row["location_name"],
                "latitude": row["latitude"],
                "longitude": row["longitude"],
                "event_date": row["event_date"],
                "organizer": row["organizer"],
                "volunteers_count": row["volunteers_count"],
                "before_image_url": f"/uploads/{row['before_image']}",
                "after_image_url": f"/uploads/{row['after_image']}",
                "before_annotated_url": (
    f"/uploads/annotated/{row['before_annotated_filename'] or row['before_observation_id']}"
    if row["before_annotated_filename"] or row["before_observation_id"]
    else None
),
"after_annotated_url": (
    f"/uploads/annotated/{row['after_annotated_filename'] or row['after_observation_id']}"
    if row["after_annotated_filename"] or row["after_observation_id"]
    else None
),
                "before_count": row["before_count"],
                "after_count": row["after_count"],
                "reduction_pct": row["reduction_pct"],
                "verified_weight_kg": row["verified_weight_kg"],
                "status": row["status"],
                "notes": row["notes"],
                "created_at": row["created_at"],
            })

        return {"count": len(activities), "activities": activities}

    finally:
        conn.close()


# ---------------------------------------------------------
# CITIZEN REPORTING
# ---------------------------------------------------------

@router.post("/reports")
async def submit_citizen_report(
    image: UploadFile = File(...),
    latitude: float = Form(...),
    longitude: float = Form(...),
    location_name: Optional[str] = Form("Coastal Shoreline"),
    reporter_name: Optional[str] = Form("Community Volunteer"),
    contact_email: Optional[str] = Form(None),
    description: Optional[str] = Form(""),
    waste_estimate: Optional[str] = Form("moderate"),
):
    if not validate_coordinates(latitude, longitude):
        raise HTTPException(status_code=422, detail="Invalid report coordinates.")

    filename, saved_path = await save_validated_image(
        image,
        prefix="report_",
    )

    conn = None

    try:
        file_hash = compute_file_hash(saved_path)

        analysis = detector.analyze_image(saved_path)

        conn = get_db_connection()

        existing = conn.execute(
            """
            SELECT id
            FROM citizen_reports
            WHERE image_hash = ?
            LIMIT 1
            """,
            (file_hash,),
        ).fetchone()

        observation_id = f"obs_{uuid.uuid4().hex[:12]}"
        report_id = f"rep_{uuid.uuid4().hex[:12]}"
        created_at = utc_now()

        insert_observation(
            conn=conn,
            observation_id=observation_id,
            filename=filename,
            analysis=analysis,
            latitude=latitude,
            longitude=longitude,
            location_name=location_name or "Coastal Shoreline",
            location_source="citizen_report",
            verification_status="pending",
            created_at=created_at,
        )

        report_status = "flagged_duplicate" if existing else "submitted"

        conn.execute(
            """
            INSERT INTO citizen_reports (
                id,
                reporter_name,
                contact_email,
                latitude,
                longitude,
                location_name,
                image_filename,
                description,
                waste_estimate,
                observation_id,
                status,
                admin_notes,
                image_hash,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                report_id,
                reporter_name,
                contact_email,
                latitude,
                longitude,
                location_name,
                filename,
                description,
                waste_estimate,
                observation_id,
                report_status,
                (
                    "Potential identical image duplicate detected"
                    if existing
                    else "Awaiting field officer verification"
                ),
                file_hash,
                created_at,
            ),
        )

        conn.commit()

        audit_event(
            "CITIZEN_REPORT_SUBMITTED",
            "citizen_report",
            report_id,
            actor=reporter_name or "citizen",
        )

        return {
            "report_id": report_id,
            "observation_id": observation_id,
            "status": report_status,
            "is_duplicate": bool(existing),
            "total_objects_prescreened": analysis["total_objects"],
            "quality_grade": analysis["quality"]["quality_grade"],
            "message": "Report submitted for verification.",
        }

    except HTTPException:
        if conn:
            conn.rollback()
        saved_path.unlink(missing_ok=True)
        raise

    except Exception:
        if conn:
            conn.rollback()
        saved_path.unlink(missing_ok=True)
        logger.exception("Citizen report submission failed")
        raise HTTPException(
            status_code=500,
            detail="Citizen report could not be submitted.",
        )

    finally:
        if conn:
            conn.close()


@router.get("/reports")
async def list_citizen_reports(
    status: Optional[str] = None,
    x_admin_api_key: Optional[str] = Header(None),
):
    get_admin_access(x_admin_api_key)

    conn = get_db_connection()

    try:
        query = "SELECT * FROM citizen_reports"
        params = []

        if status:
            query += " WHERE status = ?"
            params.append(status)

        query += " ORDER BY created_at DESC"

        rows = conn.execute(query, params).fetchall()

        reports = []

        for row in rows:
            reports.append({
                "id": row["id"],
                "reporter_name": row["reporter_name"],
                "contact_email": row["contact_email"],
                "latitude": row["latitude"],
                "longitude": row["longitude"],
                "location_name": row["location_name"],
                "image_url": f"/uploads/{row['image_filename']}",
                "description": row["description"],
                "waste_estimate": row["waste_estimate"],
                "observation_id": row["observation_id"],
                "status": row["status"],
                "admin_notes": row["admin_notes"],
                "created_at": row["created_at"],
            })

        return {"count": len(reports), "reports": reports}

    finally:
        conn.close()


@router.patch("/reports/{report_id}/status")
async def update_report_status(
    report_id: str,
    status: str = Form(...),
    admin_notes: Optional[str] = Form(""),
    actor: Optional[str] = Form("Field Administrator"),
    x_admin_api_key: Optional[str] = Header(None),
):
    get_admin_access(x_admin_api_key)

    if status not in ALLOWED_REPORT_STATUSES:
        raise HTTPException(
            status_code=422,
            detail="Status must be verified, rejected or investigating.",
        )

    conn = get_db_connection()

    try:
        row = conn.execute(
            """
            SELECT observation_id
            FROM citizen_reports
            WHERE id = ?
            """,
            (report_id,),
        ).fetchone()

        if not row:
            raise HTTPException(status_code=404, detail="Report not found.")

        observation_id = row["observation_id"]

        conn.execute(
            """
            UPDATE citizen_reports
            SET status = ?, admin_notes = ?
            WHERE id = ?
            """,
            (status, admin_notes, report_id),
        )

        observation_status = (
            "verified"
            if status == "verified"
            else "rejected"
            if status == "rejected"
            else "pending"
        )

        if observation_id:
            conn.execute(
                """
                UPDATE observations
                SET verification_status = ?
                WHERE id = ?
                """,
                (observation_status, observation_id),
            )

        conn.commit()

        audit_event(
            "REPORT_STATUS_UPDATED",
            "citizen_report",
            report_id,
            actor=actor or "admin",
            details={"new_status": status},
        )

    except HTTPException:
        conn.rollback()
        raise

    except Exception:
        conn.rollback()
        logger.exception("Report status update failed")
        raise HTTPException(
            status_code=500,
            detail="Could not update report status.",
        )

    finally:
        conn.close()

    if status == "verified":
        refresh_hotspots_safely()

    return {
        "message": f"Report status updated to '{status}'.",
        "observation_id": observation_id,
    }


# ---------------------------------------------------------
# ANALYTICS
# ---------------------------------------------------------

@router.get("/analytics/summary")
async def get_analytics_summary():
    conn = get_db_connection()

    try:
        total_reports = conn.execute(
            "SELECT COUNT(*) FROM citizen_reports"
        ).fetchone()[0]

        verified = conn.execute(
            """
            SELECT COUNT(*), COALESCE(SUM(total_objects), 0)
            FROM observations
            WHERE verification_status = 'verified'
            """
        ).fetchone()

        pending = conn.execute(
            """
            SELECT COUNT(*), COALESCE(SUM(total_objects), 0)
            FROM observations
            WHERE verification_status = 'pending'
            """
        ).fetchone()

        all_observations = conn.execute(
            """
            SELECT COUNT(*), COALESCE(SUM(total_objects), 0)
            FROM observations
            """
        ).fetchone()

        category_rows = conn.execute(
            """
            SELECT detected_classes_json
            FROM observations
            WHERE verification_status = 'verified'
            """
        ).fetchall()

        categories = {}

        for row in category_rows:
            counts = safe_json(row["detected_classes_json"], {})

            for key, value in counts.items():
                try:
                    categories[key] = categories.get(key, 0) + int(value)
                except (ValueError, TypeError):
                    continue

        critical_hotspots = conn.execute(
            """
            SELECT COUNT(*)
            FROM hotspots
            WHERE priority_level IN ('critical', 'high')
            """
        ).fetchone()[0]

        total_hotspots = conn.execute(
            "SELECT COUNT(*) FROM hotspots"
        ).fetchone()[0]

        trend_rows = conn.execute(
            """
            SELECT
                SUBSTR(created_at, 1, 7) AS month_str,
                COUNT(*) AS report_count,
                COALESCE(SUM(total_objects), 0) AS debris_count
            FROM observations
            WHERE verification_status = 'verified'
            GROUP BY month_str
            ORDER BY month_str DESC
            LIMIT 12
            """
        ).fetchall()

        recent_rows = conn.execute(
            """
            SELECT *
            FROM observations
            WHERE verification_status = 'verified'
            ORDER BY created_at DESC
            LIMIT 6
            """
        ).fetchall()

        cleanup = conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                COALESCE(SUM(before_count - after_count), 0) AS debris_removed,
                COALESCE(SUM(verified_weight_kg), 0) AS weight_removed
            FROM cleanup_activities
            WHERE status = 'completed'
            """
        ).fetchone()

        recent = []

        for row in recent_rows:
            recent.append({
                "id": row["id"],
                **observation_image_urls(row),
                "location_name": row["location_name"],
                "latitude": row["latitude"],
                "longitude": row["longitude"],
                "total_objects": row["total_objects"],
                "hazard_score": row["hazard_score"],
                "created_at": row["created_at"],
            })

        return {
            "total_reports": total_reports,
            "total_observations": all_observations[0],
            "verified_observations": verified[0],
            "pending_observations": pending[0],
            "total_plastic_items_detected": all_observations[1],
            "verified_plastic_items": verified[1],
            "pending_plastic_items": pending[1],
            "categories_breakdown": categories,
            "high_priority_hotspots": critical_hotspots,
            "total_hotspots": total_hotspots,
            "pollution_trends": [
                {
                    "period": row["month_str"],
                    "reports": row["report_count"],
                    "debris_count": row["debris_count"],
                }
                for row in reversed(trend_rows)
            ],
            "recent_detections": recent,
            "cleanup_metrics": {
                "completed_cleanups": cleanup["total"],
                "estimated_debris_removed": cleanup["debris_removed"],
                "verified_weight_kg": round(cleanup["weight_removed"], 2),
            },
            "system_status": {
                "model_loaded": detector.is_loaded,
                "model_name": detector.model_name,
                "supported_classes_count": 7,
                "last_updated": utc_now(),
            },
        }

    finally:
        conn.close()


# ---------------------------------------------------------
# RESEARCH DATA EXPORT
# ---------------------------------------------------------

@router.get("/analytics/export")
async def export_data_csv(
    dataset: str = Query(
        "observations",
        pattern="^(observations|hotspots|cleanups)$",
    ),
    x_admin_api_key: Optional[str] = Header(None),
):
    get_admin_access(x_admin_api_key)

    conn = get_db_connection()

    try:
        if dataset == "observations":
            query = """
                SELECT
                    id, latitude, longitude, location_name,
                    total_objects, hazard_score, quality_score,
                    verification_status, created_at
                FROM observations
                ORDER BY created_at DESC
            """
            headers = [
                "id", "latitude", "longitude", "location_name",
                "total_objects", "hazard_score", "quality_score",
                "verification_status", "created_at",
            ]

        elif dataset == "hotspots":
            query = """
                SELECT
                    id, centroid_lat, centroid_lon, location_name,
                    observation_count, total_waste_count,
                    hotspot_priority_index, priority_level,
                    dominant_category
                FROM hotspots
                ORDER BY hotspot_priority_index DESC
            """
            headers = [
                "id", "centroid_lat", "centroid_lon", "location_name",
                "observation_count", "total_waste_count", "hpi_score",
                "priority_level", "dominant_category",
            ]

        else:
            query = """
                SELECT
                    id, title, location_name, event_date, organizer,
                    volunteers_count, before_count, after_count,
                    reduction_pct, verified_weight_kg
                FROM cleanup_activities
                ORDER BY event_date DESC
            """
            headers = [
                "id", "title", "location_name", "event_date", "organizer",
                "volunteers_count", "before_count", "after_count",
                "reduction_pct", "verified_weight_kg",
            ]

        rows = conn.execute(query).fetchall()

        output = io.StringIO()
        writer = csv.writer(output)

        writer.writerow(headers)

        for row in rows:
            values = []

            for value in tuple(row):
                if isinstance(value, str) and value.startswith(
                    ("=", "+", "-", "@", "\t", "\r")
                ):
                    value = "'" + value

                values.append(value)

            writer.writerow(values)

        content = output.getvalue()

        return PlainTextResponse(
            content,
            media_type="text/csv",
            headers={
                "Content-Disposition": (
                    f"attachment; filename={dataset}_export.csv"
                )
            },
        )

    finally:
        conn.close()


# ---------------------------------------------------------
# SYSTEM HEALTH
# ---------------------------------------------------------


@router.get("/health")
async def health_check():
    database_status = "unknown"
    conn = None

    try:
        conn = get_db_connection()
        conn.execute("SELECT 1")
        database_status = "connected"

    except Exception:
        database_status = "unavailable"
        logger.exception("Health check database failure")

    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                logger.exception("Health check database connection close failed")
                database_status = "unavailable"

    return {
        "status": "online" if database_status == "connected" else "degraded",
        "app_name": settings.APP_NAME,
        "version": settings.VERSION,
        "database": database_status,
        "ai_model_loaded": detector.is_loaded,
        "ai_model_name": detector.model_name,
        "timestamp": utc_now(),
    }
