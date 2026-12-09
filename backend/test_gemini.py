
from app.ai.gemini_service import gemini_service

print("AquaTrace Gemini Connection Test")
print("--------------------------------")

if not gemini_service.is_available:
    print("FAILED: Gemini API key not configured.")
else:
    print("Gemini client initialized.")

    result = gemini_service.generate_text(
        "Reply with exactly: AquaTrace Gemini connection successful."
    )

    if result["success"]:
        print("SUCCESS!")
        print(result["text"])
    else:
        print("FAILED!")
        print(result["error"])
