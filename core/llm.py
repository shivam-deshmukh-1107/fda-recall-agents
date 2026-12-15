"""Gemini on Vertex AI: one structured-JSON call with retries.

Vertex mode, project and location come from the GOOGLE_* variables in .env, and credentials from
`gcloud auth application-default login`; no API key is stored in the code.
"""
import logging
import os
import threading

from google import genai
from google.genai import types
from tenacity import before_sleep_log, retry, stop_after_attempt, wait_exponential

import core.db  # noqa: F401  (importing core.db loads .env before the env vars below are read)

log = logging.getLogger(__name__)

MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")               # classifier
REVIEW_MODEL = os.getenv("REVIEW_MODEL", "gemini-3.1-pro-preview")  # reviewer's blind label audit

_client: genai.Client | None = None
_client_lock = threading.Lock()


def client() -> genai.Client:
    """The process-wide Gemini client, created on first use.

    Locked because classifier threads call this concurrently: duplicate clients raced, and a discarded
    duplicate closed the shared HTTP transport ("client has been closed").
    """
    global _client
    with _client_lock:
        if _client is None:
            _client = genai.Client()
        return _client


@retry(
    stop=stop_after_attempt(5),
    wait=wait_exponential(multiplier=2, min=2, max=60),
    before_sleep=before_sleep_log(log, logging.WARNING),
    reraise=True,
)
def generate_json(prompt: str, schema, model: str = MODEL):
    """Ask `model` for JSON matching `schema` (a pydantic type) and return it parsed.

    Temperature 0 for repeatable labels. Retries up to 5 times with exponential backoff on any error,
    including quota (429), network errors and output that does not parse.
    """
    resp = client().models.generate_content(
        model=model,
        contents=prompt,
        config=types.GenerateContentConfig(
            temperature=0, response_mime_type="application/json", response_schema=schema
        ),
    )
    if resp.parsed is None:
        raise ValueError(f"unparseable model output: {(resp.text or '')[:200]!r}")
    return resp.parsed
