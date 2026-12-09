
import logging
from typing import Optional

from google import genai

from app.core.config import settings

logger = logging.getLogger("aquatrace.gemini")

class GeminiService:
    """Gemini-powered intelligence for AquaTrace AI."""

    def __init__(self):
        self.api_key = settings.GEMINI_API_KEY
        self.model = settings.GEMINI_MODEL
        self.client = None

        if self.api_key:
            try:
                self.client = genai.Client(api_key=self.api_key)
                logger.info("Gemini AI client initialized.")
            except Exception:
                logger.exception("Gemini client initialization failed.")

    @property
    def is_available(self) -> bool:
        return self.client is not None

    def generate_text(
        self,
        prompt: str,
        system_instruction: Optional[str] = None
    ) -> dict:
        """Generate a response while keeping failures separate from AI output."""

        if not self.is_available:
            return {
                "success": False,
                "text": None,
                "error": "Gemini API is not configured."
            }

        if not prompt or not prompt.strip():
            return {
                "success": False,
                "text": None,
                "error": "Prompt cannot be empty."
            }

        try:
            response = self.client.models.generate_content(
                model=self.model,
                contents=prompt.strip(),
                config={
                    "system_instruction": system_instruction or (
                        "You are AquaTrace AI, an environmental intelligence "
                        "assistant. Give evidence-based, clear and practical "
                        "answers. Never invent measurements, detections, "
                        "locations, or environmental data. Clearly identify "
                        "uncertainty and distinguish estimates from verified facts."
                    ),
                    "temperature": 0.3,
                    "max_output_tokens": 1200
                }
            )

            result = response.text

            if not result:
                return {
                    "success": False,
                    "text": None,
                    "error": "Gemini returned an empty response."
                }

            return {
                "success": True,
                "text": result.strip(),
                "model": self.model,
                "error": None
            }

        except Exception as exc:
            logger.exception("Gemini content generation failed.")
            return {
                "success": False,
                "text": None,
                "error": f"Gemini request failed: {type(exc).__name__}"
            }
    def explain_detection(self, detection_data: dict) -> dict:
        """Generate evidence-based environmental insights from YOLO results."""

        import json

        prompt = f"""
        Analyze the following marine pollution detection results.

        DETECTION DATA:
        {json.dumps(detection_data, indent=2, default=str)}

        Provide a structured environmental assessment with these sections:

        1. Pollution Summary
        2. Detected Waste Categories
        3. Environmental Risks
        4. Recommended Cleanup Actions
        5. Data Reliability and Limitations

        RULES:
        - Use only the supplied detection data.
        - Never invent object counts, locations, or measurements.
        - Do not claim a detected object is plastic unless the supplied
          classification supports that conclusion.
        - Distinguish model predictions from verified observations.
        - Give practical, actionable recommendations.
        """

        return self.generate_text(prompt)


gemini_service = GeminiService()