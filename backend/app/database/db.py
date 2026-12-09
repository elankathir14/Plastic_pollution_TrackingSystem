
import json
import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote

from app.core.config import settings

logger = logging.getLogger("aquatrace.database")


def _resolve_database_path() -> Path:
    """Resolve the SQLite database path from the configured URL."""
    database_url = str(settings.DATABASE_URL)

    prefix = "sqlite:///"
    if not database_url.startswith(prefix):
        raise ValueError(
            "Only SQLite database URLs are supported by this database module."
        )

    raw_path = unquote(database_url[len(prefix):])

    if not raw_path or raw_path == ":memory:":
        raise ValueError("A persistent SQLite database path is required.")

    # Handle Windows absolute paths represented as /C:/...
    if (
        len(raw_path) >= 3
        and raw_path[0] == "/"
        and raw_path[2] == ":"
    ):
        raw_path = raw_path[1:]

    database_path = Path(raw_path).expanduser()

    if not database_path.is_absolute():
        database_path = Path(settings.BASE_DIR) / database_path

    database_path.parent.mkdir(parents=True, exist_ok=True)

    return database_path


DB_FILE = _resolve_database_path()


def get_db_connection() -> sqlite3.Connection:
    """Create a configured SQLite connection."""
    conn = sqlite3.connect(
        str(DB_FILE),
        timeout=30,
        check_same_thread=False
    )

    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")

    return conn


def _get_table_columns(
    conn: sqlite3.Connection,
    table_name: str
) -> set:
    """Return the existing column names for a database table."""
    rows = conn.execute(
        f"PRAGMA table_info({table_name})"
    ).fetchall()

    return {row["name"] for row in rows}


def _migrate_cleanup_activities(
    conn: sqlite3.Connection
) -> None:
    """
    Safely add dedicated annotated-image filename columns.

    Existing legacy values are preserved and copied into the new columns.
    This migration is idempotent and does not recreate the table.
    """
    existing_columns = _get_table_columns(
        conn,
        "cleanup_activities"
    )

    migrations = {
        "before_annotated_filename": (
            "ALTER TABLE cleanup_activities "
            "ADD COLUMN before_annotated_filename TEXT"
        ),
        "after_annotated_filename": (
            "ALTER TABLE cleanup_activities "
            "ADD COLUMN after_annotated_filename TEXT"
        )
    }

    for column_name, statement in migrations.items():
        if column_name not in existing_columns:
            conn.execute(statement)
            logger.info(
                "Database migration added cleanup_activities.%s",
                column_name
            )

    # Existing cleanup service records stored annotated filenames
    # in these legacy columns. Preserve those filenames in the
    # new dedicated columns.
    conn.execute("""
        UPDATE cleanup_activities
        SET before_annotated_filename = before_observation_id
        WHERE before_annotated_filename IS NULL
          AND before_observation_id IS NOT NULL
    """)

    conn.execute("""
        UPDATE cleanup_activities
        SET after_annotated_filename = after_observation_id
        WHERE after_annotated_filename IS NULL
          AND after_observation_id IS NOT NULL
    """)


def init_db():
    """Create application tables, indexes and safe schema migrations."""
    conn = get_db_connection()

    try:
        conn.execute("PRAGMA journal_mode = WAL")

        # Observations
        conn.execute("""
        CREATE TABLE IF NOT EXISTS observations (
            id TEXT PRIMARY KEY,
            image_filename TEXT NOT NULL,
            annotated_filename TEXT,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            location_name TEXT,
            location_source TEXT DEFAULT 'unverified',
            total_objects INTEGER DEFAULT 0,
            detected_classes_json TEXT DEFAULT '{}',
            detections_detail_json TEXT DEFAULT '[]',
            quality_score REAL DEFAULT 1.0,
            is_blurry INTEGER DEFAULT 0,
            blur_variance REAL DEFAULT 0.0,
            hazard_score REAL DEFAULT 0.0,
            explainability_notes TEXT,
            verification_status TEXT DEFAULT 'pending',
            created_at TEXT NOT NULL
        )
        """)

        # Hotspots
        conn.execute("""
        CREATE TABLE IF NOT EXISTS hotspots (
            id TEXT PRIMARY KEY,
            cluster_id INTEGER,
            centroid_lat REAL NOT NULL,
            centroid_lon REAL NOT NULL,
            location_name TEXT,
            observation_count INTEGER DEFAULT 1,
            total_waste_count INTEGER DEFAULT 0,
            hotspot_priority_index REAL DEFAULT 0.0,
            priority_level TEXT DEFAULT 'medium',
            dominant_category TEXT,
            category_distribution_json TEXT DEFAULT '{}',
            radius_meters REAL DEFAULT 200.0,
            explanation TEXT,
            last_observed_at TEXT,
            updated_at TEXT NOT NULL
        )
        """)

        # Citizen Reports
        conn.execute("""
        CREATE TABLE IF NOT EXISTS citizen_reports (
            id TEXT PRIMARY KEY,
            reporter_name TEXT,
            contact_email TEXT,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            location_name TEXT,
            image_filename TEXT NOT NULL,
            description TEXT,
            waste_estimate TEXT,
            observation_id TEXT,
            status TEXT DEFAULT 'submitted',
            admin_notes TEXT,
            image_hash TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (observation_id)
                REFERENCES observations (id)
        )
        """)

        # Cleanup Activities
        conn.execute("""
        CREATE TABLE IF NOT EXISTS cleanup_activities (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            location_name TEXT NOT NULL,
            latitude REAL NOT NULL,
            longitude REAL NOT NULL,
            event_date TEXT NOT NULL,
            organizer TEXT,
            volunteers_count INTEGER DEFAULT 0,
            before_image TEXT,
            after_image TEXT,
            before_observation_id TEXT,
            after_observation_id TEXT,
            before_annotated_filename TEXT,
            after_annotated_filename TEXT,
            before_count INTEGER DEFAULT 0,
            after_count INTEGER DEFAULT 0,
            reduction_pct REAL DEFAULT 0.0,
            verified_weight_kg REAL DEFAULT 0.0,
            status TEXT DEFAULT 'completed',
            notes TEXT,
            created_at TEXT NOT NULL
        )
        """)

        # Audit Logs
        conn.execute("""
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_id TEXT NOT NULL,
            actor TEXT DEFAULT 'system',
            details_json TEXT DEFAULT '{}',
            timestamp TEXT NOT NULL
        )
        """)

        # Safe schema migrations
        _migrate_cleanup_activities(conn)

        # Indexes
        indexes = [
            """
            CREATE INDEX IF NOT EXISTS idx_obs_lat_lon
            ON observations(latitude, longitude)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_obs_created
            ON observations(created_at)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_obs_status
            ON observations(verification_status)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_hotspots_lat_lon
            ON hotspots(centroid_lat, centroid_lon)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_reports_created
            ON citizen_reports(created_at)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_cleanup_event_date
            ON cleanup_activities(event_date)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_audit_timestamp
            ON audit_logs(timestamp)
            """
        ]

        for statement in indexes:
            conn.execute(statement)

        conn.commit()

        logger.info(
            "AquaTrace database initialized successfully: %s",
            DB_FILE
        )

    except Exception:
        conn.rollback()
        logger.exception("Database initialization failed")
        raise

    finally:
        conn.close()


def log_audit(
    action: str,
    entity_type: str,
    entity_id: str,
    actor: str = "system",
    details: dict = None
):
    """Write an audit event without leaking database connections."""
    conn = None

    try:
        conn = get_db_connection()

        conn.execute(
            """
            INSERT INTO audit_logs (
                action,
                entity_type,
                entity_id,
                actor,
                details_json,
                timestamp
            )
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                action,
                entity_type,
                entity_id,
                actor,
                json.dumps(details or {}, default=str),
                datetime.now(timezone.utc).isoformat()
            )
        )

        conn.commit()

    except Exception:
        if conn:
            conn.rollback()

        logger.exception("Failed to write audit log")

    finally:
        if conn:
            conn.close()
