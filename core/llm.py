"""Gemini on Vertex AI: one structured-JSON call with retries."""
import logging
import os
import threading

from dotenv import load_dotenv
from google import genai
from google.genai import types
from tenacity import before_sleep_log, retry, stop_after_attempt, wait_exponential

load_dotenv()
log = logging.getLogger(__name__)

MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")
REVIEW_MODEL = os.getenv("REVIEW_MODEL", "gemini-3.1-pro-preview")
_client: genai.Client | None = None
_client_lock = threading.Lock()


def _get_client() -> genai.Client:
    # Lock: classifier threads racing here created duplicate clients, and a discarded one closed the shared transport.
    global _client
    with _client_lock:
        if _client is None:
            _client = genai.Client()  # Vertex mode, project and location come from GOOGLE_* env vars
        return _client


@retry(
    stop=stop_after_attempt(5),
    wait=wait_exponential(multiplier=2, min=2, max=60),
    before_sleep=before_sleep_log(log, logging.WARNING),
    reraise=True,
)
def generate_json(prompt: str, schema, model: str = MODEL):
    """Return the response parsed into `schema` (a pydantic type). Retries quota, network and parse errors."""
    resp = _get_client().models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            temperature=0, response_mime_type="application/json", response_schema=schema
        ),
    )
    if resp.parsed is None:
        raise ValueError(f"unparseable model output: {(resp.text or '')[:200]!r}")
    return resp.parsed
