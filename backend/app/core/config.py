
import os
from pathlib import Path
from pydantic_settings import BaseSettings

BASE_DIR = Path(__file__).resolve().parent.parent.parent.parent

UPLOAD_DIR = BASE_DIR / "uploads"
ANNOTATED_DIR = UPLOAD_DIR / "annotated"
ML_DIR = BASE_DIR / "ml"
MODEL_DIR = ML_DIR / "models"

UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
ANNOTATED_DIR.mkdir(parents=True, exist_ok=True)
MODEL_DIR.mkdir(parents=True, exist_ok=True)


class Settings(BaseSettings):
    APP_NAME: str = "AquaTrace AI - Marine Plastic Intelligence"
    VERSION: str = "1.0.0"
    API_PREFIX: str = "/api"
    DEBUG: bool = True

    ALLOWED_ORIGINS: str = (
        "http://localhost:5173,"
        "http://127.0.0.1:5173,"
        "http://localhost:3000"
    )

    # Database
    DATABASE_URL: str = os.getenv(
        "DATABASE_URL",
        f"sqlite:///{BASE_DIR / 'marine_pollution.db'}"
    )

    # Security — credentials must come from environment variables
    SECRET_KEY: str = ""
    ADMIN_API_KEY: str = ""

    # Directories
    BASE_DIR: Path = BASE_DIR
    UPLOAD_DIR: Path = UPLOAD_DIR
    ANNOTATED_DIR: Path = ANNOTATED_DIR
    MODEL_DIR: Path = MODEL_DIR

    # AI Detection - YOLO
    YOLO_MODEL_NAME: str = os.getenv("YOLO_MODEL_NAME", "yolov8n.pt")
    DEFAULT_CONF_THRESHOLD: float = 0.28
    DEFAULT_IOU_THRESHOLD: float = 0.45
    MAX_IMAGE_SIZE_BYTES: int = 15 * 1024 * 1024
    MAX_IMAGE_PIXELS: int = 40_000_000
    BLUR_THRESHOLD_LAPLACIAN: float = 65.0

    # Gemini AI
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"

    # Geospatial Clustering
    DBSCAN_EPS_KM: float = 2.5
    DBSCAN_MIN_SAMPLES: int = 2

    # Environmental Drift
    COPERNICUS_API_KEY: str = os.getenv("COPERNICUS_API_KEY", "")
    USE_ENVIRONMENTAL_FALLBACK: bool = True

    model_config = {
        "env_file": BASE_DIR / "backend" / ".env",
        "extra": "allow",
        "case_sensitive": False
    }


settings = Settings()
