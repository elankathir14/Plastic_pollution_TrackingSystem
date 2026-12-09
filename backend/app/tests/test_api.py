import json
import pytest
import os
import sys
import sqlite3
from pathlib import Path
from fastapi.testclient import TestClient
from io import BytesIO
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))
from app.database import db
from app.api import endpoints
from main import app
from app.core.config import settings
from app.ai.detector import MarinePlasticDetector
from app.geospatial.hotspot_engine import HotspotIntelligenceEngine, haversine_distance_km
from app.geospatial.drift_predictor import PlasticDriftPredictor
from app.services.cleanup_optimizer import CleanupOptimizationService
from app.database.db import _migrate_cleanup_activities

client = TestClient(app)


def test_health_endpoint():
    response = client.get("/api/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "online"
    assert "AquaTrace" in data["app_name"]


def test_analytics_summary_endpoint():
    response = client.get("/api/analytics/summary")
    assert response.status_code == 200
    data = response.json()
    assert "total_observations" in data
    assert "total_hotspots" in data
    assert "categories_breakdown" in data
    assert data["total_observations"] >= 6


def test_hotspots_list_endpoint():
    response = client.get("/api/hotspots")
    assert response.status_code == 200
    data = response.json()
    assert data["count"] >= 1
    assert len(data["hotspots"]) >= 1
    first_hotspot = data["hotspots"][0]
    assert "centroid_lat" in first_hotspot
    assert "hotspot_priority_index" in first_hotspot
    assert first_hotspot["hotspot_priority_index"] >= 0.0


def test_detections_list_endpoint():
    response = client.get("/api/detections")
    assert response.status_code == 200
    data = response.json()
    assert data["count"] >= 1
    first_det = data["detections"][0]
    assert "latitude" in first_det
    assert "total_objects" in first_det


def test_haversine_distance():
    # Marina Beach (13.0500, 80.2824) to Besant Nagar (12.9982, 80.2721) ~ 5.8 km
    dist = haversine_distance_km(13.0500, 80.2824, 12.9982, 80.2721)
    assert 5.0 <= dist <= 7.0


def test_hpi_scoring():
    engine = HotspotIntelligenceEngine()
    # High volume, recent sighting, critical hazard (fishing gear)
    hpi, level, explanation = engine.calculate_hpi_score(
        total_waste_count=25,
        observation_count=3,
        days_since_last_obs=1.0,
        dominant_hazard_weight=2.0
    )
    assert 60.0 <= hpi <= 100.0
    assert level in ["high", "critical"]
    assert "HPI" in explanation


def test_drift_predictor():
    predictor = PlasticDriftPredictor()
    result = predictor.predict_drift(
        observation_id="test_obs_001",
        start_lat=13.0500,
        start_lon=80.2824,
        horizon_hours=24
    )
    assert result["observation_id"] == "test_obs_001"
    assert len(result["trajectory"]) >= 4
    assert "uncertainty_cone_geojson" in result
    assert result["summary"]["final_beaching_risk_pct"] >= 0.0


def test_cleanup_route_planner():
    service = CleanupOptimizationService()
    plan = service.generate_route_plan(
        base_lat=13.0827,
        base_lon=80.2707,
        base_name="Chennai Operations Base"
    )
    assert plan["total_stops"] >= 1
    assert plan["total_distance_km"] > 0.0
    assert len(plan["ordered_locations"]) == plan["total_stops"]
    assert len(plan["route_polyline"]) >= plan["total_stops"] + 1

def test_csv_export(monkeypatch):
    test_admin_key = "test-only-aquatrace-admin-key"

    monkeypatch.setattr(settings, "ADMIN_API_KEY", test_admin_key)

    response = client.get(
        "/api/analytics/export?dataset=observations",
        headers={"x-admin-api-key": test_admin_key},
    )

    assert response.status_code == 200
    assert "text/csv" in response.headers["content-type"]
    assert "latitude,longitude" in response.text
def test_cleanup_activity_failure_removes_uploaded_images(monkeypatch):
    saved_paths = []

    original_save = endpoints.save_validated_image

    async def tracked_save(upload, prefix=""):
        filename, path = await original_save(upload, prefix)
        saved_paths.append(path)
        return filename, path

    def fail_analysis(**kwargs):
        raise RuntimeError("Simulated cleanup analysis failure")

    monkeypatch.setattr(
        endpoints,
        "save_validated_image",
        tracked_save,
    )

    monkeypatch.setattr(
        endpoints.impact_service,
        "analyze_cleanup_event",
        fail_analysis,
    )

    image_buffer = BytesIO()
    Image.new("RGB", (10, 10), color="white").save(
        image_buffer,
        format="PNG",
    )
    image_content = image_buffer.getvalue()

    response = client.post(
        "/api/cleanup/activities",
        data={
            "title": "Test Cleanup",
            "location_name": "Test Beach",
            "latitude": "13.0500",
            "longitude": "80.2824",
            "event_date": "2026-12-09",
            "organizer": "Test Team",
            "volunteers_count": "5",
        },
        files={
            "before_image": (
                "before.png",
                image_content,
                "image/png",
            ),
            "after_image": (
                "after.png",
                image_content,
                "image/png",
            ),
        },
    )

    assert response.status_code == 500
    assert len(saved_paths) == 2
    assert all(not path.exists() for path in saved_paths)
def test_cleanup_migration_adds_columns_and_preserves_legacy_data(tmp_path):
    db_path = tmp_path / "migration_test.db"

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row

    try:
        conn.execute("""
            CREATE TABLE cleanup_activities (
                id TEXT PRIMARY KEY,
                before_observation_id TEXT,
                after_observation_id TEXT
            )
        """)

        conn.execute("""
            INSERT INTO cleanup_activities (
                id,
                before_observation_id,
                after_observation_id
            )
            VALUES (?, ?, ?)
        """, (
            "test_cleanup_001",
            "before_annotated.jpg",
            "after_annotated.jpg"
        ))

        _migrate_cleanup_activities(conn)
        conn.commit()

        columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(cleanup_activities)"
            ).fetchall()
        }

        assert "before_annotated_filename" in columns
        assert "after_annotated_filename" in columns

        row = conn.execute("""
            SELECT before_annotated_filename,
                   after_annotated_filename
            FROM cleanup_activities
            WHERE id = ?
        """, ("test_cleanup_001",)).fetchone()

        assert row["before_annotated_filename"] == "before_annotated.jpg"
        assert row["after_annotated_filename"] == "after_annotated.jpg"

        _migrate_cleanup_activities(conn)
        conn.commit()

        updated_columns = {
            row["name"]
            for row in conn.execute(
                "PRAGMA table_info(cleanup_activities)"
            ).fetchall()
        }

        assert len(updated_columns) == len(columns)

    finally:
        conn.close()
def test_database_initialization_is_idempotent(tmp_path, monkeypatch):
    test_db = tmp_path / "init_test.db"

    monkeypatch.setattr(db, "DB_FILE", test_db)

    # First initialization
    db.init_db()

    conn = sqlite3.connect(str(test_db))

    try:
        conn.execute("""
            INSERT INTO observations (
                id,
                image_filename,
                latitude,
                longitude,
                created_at
            )
            VALUES (?, ?, ?, ?, ?)
        """, (
            "init_test_observation",
            "test.jpg",
            13.05,
            80.28,
            "2026-12-09T10:00:00+00:00"
        ))

        conn.commit()
    finally:
        conn.close()

    # Second initialization must preserve existing data.
    db.init_db()

    conn = sqlite3.connect(str(test_db))

    try:
        row = conn.execute(
            "SELECT id FROM observations WHERE id = ?",
            ("init_test_observation",)
        ).fetchone()

        assert row is not None

        tables = {
            item[0]
            for item in conn.execute("""
                SELECT name
                FROM sqlite_master
                WHERE type = 'table'
            """).fetchall()
        }

        assert "observations" in tables
        assert "hotspots" in tables
        assert "cleanup_activities" in tables
        assert "audit_logs" in tables

    finally:
        conn.close()
