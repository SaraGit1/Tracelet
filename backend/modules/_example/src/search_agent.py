"""
search_agent.py  –  Tracelet AI Search Agent
=============================================
A lightweight AI agent that parses free-form natural-language queries and
returns the best-matching patient record with the exact frontend ward string.

Model priority:
  1. claude-haiku-3-20240307  (fastest, cheapest; preferred)
  2. gpt-4o-mini              (fallback if Anthropic key unavailable)

Usage (standalone):
    python search_agent.py

Usage (as a module):
    from search_agent import semantic_search
    result = await semantic_search("where is the trauma boy", patient_state_json)

Environment variables:
    ANTHROPIC_API_KEY   – Anthropic API key  (preferred)
    OPENAI_API_KEY      – OpenAI API key     (fallback)
    SEARCH_AGENT_PORT   – HTTP port for the FastAPI wrapper (default 8001)
"""

from __future__ import annotations

import json
import logging
import os
from typing import Any, Dict, List, Optional

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

logger = logging.getLogger("tracelet.search")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

# ---------------------------------------------------------------------------
# Ward reference list (must match frontend data-ward attributes exactly)
# ---------------------------------------------------------------------------
VALID_WARDS: List[str] = [
    "מיון טראומה",
    "דימות CT",
    "מיון ילדים",
    "חדרי ניתוח",
    "טיפול נמרץ",
    "אורתופדיה",
    "פנימית",
    "מרפאות חוץ",
    "עמדת משפחות",
]

# ---------------------------------------------------------------------------
# System prompt injected into every LLM call
# ---------------------------------------------------------------------------
SYSTEM_PROMPT = """You are the Tracelet Patient Locator AI, embedded in a hospital RFID tracking system.

Your ONLY job: parse a natural-language query, identify the best-matching patient
from the provided patient state JSON, and return a single, clean JSON object.

VALID WARD NAMES (you MUST use one of these strings verbatim in your response):
{wards}

RESPONSE FORMAT – return ONLY valid JSON, no prose, no markdown, no explanation:
{{
  "matched": true | false,
  "patient_id": "<id or null>",
  "patient_name": "<name or null>",
  "bracelet_id": "<bracelet_id or null>",
  "current_ward": "<exact ward string from the valid list, or null>",
  "confidence": 0.0–1.0,
  "reasoning": "<one sentence>"
}}

Rules:
- Match on partial name, bracelet ID, patient ID, or ward nickname (e.g. "trauma" → "מיון טראומה").
- If multiple patients match, return the highest-confidence one.
- If no patient matches, return matched=false with nulls.
- NEVER invent patients or wards not present in the input.
- current_ward MUST be exactly one of the valid ward strings or null.
""".format(wards="\n".join(f"  • {w}" for w in VALID_WARDS))


# ---------------------------------------------------------------------------
# LLM provider abstraction
# ---------------------------------------------------------------------------

async def _call_anthropic(query: str, patient_state_json: str) -> str:
    """Call claude-haiku via the Anthropic Messages API."""
    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        raise EnvironmentError("ANTHROPIC_API_KEY not set")

    user_message = (
        f"Current patient state:\n```json\n{patient_state_json}\n```\n\n"
        f"User query: \"{query}\"\n\n"
        "Return the JSON result object now."
    )

    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json={
                "model": "claude-haiku-3-20240307",
                "max_tokens": 512,
                "system": SYSTEM_PROMPT,
                "messages": [{"role": "user", "content": user_message}],
            },
        )
        response.raise_for_status()
        data = response.json()
        return data["content"][0]["text"]


async def _call_openai(query: str, patient_state_json: str) -> str:
    """Call gpt-4o-mini via the OpenAI Chat Completions API (fallback)."""
    api_key = os.environ.get("OPENAI_API_KEY", "")
    if not api_key:
        raise EnvironmentError("OPENAI_API_KEY not set")

    user_message = (
        f"Current patient state:\n```json\n{patient_state_json}\n```\n\n"
        f"User query: \"{query}\"\n\n"
        "Return the JSON result object now."
    )

    async with httpx.AsyncClient(timeout=20.0) as client:
        response = await client.post(
            "https://api.openai.com/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            json={
                "model": "gpt-4o-mini",
                "max_tokens": 512,
                "messages": [
                    {"role": "system", "content": SYSTEM_PROMPT},
                    {"role": "user", "content": user_message},
                ],
                "temperature": 0.0,
            },
        )
        response.raise_for_status()
        data = response.json()
        return data["choices"][0]["message"]["content"]


async def _query_llm(query: str, patient_state_json: str) -> str:
    """Try Anthropic first, fall back to OpenAI."""
    try:
        return await _call_anthropic(query, patient_state_json)
    except EnvironmentError:
        logger.info("Anthropic key absent; falling back to OpenAI.")
    except Exception as exc:
        logger.warning("Anthropic call failed (%s); falling back to OpenAI.", exc)

    return await _call_openai(query, patient_state_json)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

async def semantic_search(
    user_query: str,
    patient_state_json: str,
) -> Dict[str, Any]:
    """
    Parse a chaotic natural-language query and return the best patient match.

    Parameters
    ----------
    user_query : str
        Free-form query from a nurse/doctor, e.g. "where is the guy from trauma".
    patient_state_json : str
        JSON string of the current PATIENT_STATE (list of PatientRecord dicts).

    Returns
    -------
    dict with keys: matched, patient_id, patient_name, bracelet_id,
                    current_ward, confidence, reasoning
    """
    if not user_query or not user_query.strip():
        return {
            "matched": False,
            "patient_id": None,
            "patient_name": None,
            "bracelet_id": None,
            "current_ward": None,
            "confidence": 0.0,
            "reasoning": "Empty query provided.",
        }

    raw_text = await _query_llm(user_query.strip(), patient_state_json)

    # Strip any accidental markdown fences before parsing
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("```")[1]
        if cleaned.startswith("json"):
            cleaned = cleaned[4:]

    try:
        result: Dict[str, Any] = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        logger.error("LLM returned non-JSON: %s | raw: %s", exc, raw_text[:300])
        return {
            "matched": False,
            "patient_id": None,
            "patient_name": None,
            "bracelet_id": None,
            "current_ward": None,
            "confidence": 0.0,
            "reasoning": f"Search agent parse error: {exc}",
        }

    # Safety guard: ensure current_ward is a known valid string
    if result.get("current_ward") not in VALID_WARDS:
        result["current_ward"] = None
        result["matched"] = False
        result["confidence"] = 0.0
        result["reasoning"] = (
            result.get("reasoning", "") + " [ward corrected to null – invalid value]"
        )

    logger.info(
        "🔍 query='%s' → matched=%s ward='%s' confidence=%.2f",
        user_query,
        result.get("matched"),
        result.get("current_ward"),
        result.get("confidence", 0.0),
    )
    return result


# ---------------------------------------------------------------------------
# FastAPI wrapper (so the GBU tester can call the agent over HTTP)
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Tracelet Search Agent",
    description="AI-powered semantic patient search backed by Claude / GPT-4o-mini",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


class SearchRequest(BaseModel):
    query: str
    patient_state: Optional[List[Dict[str, Any]]] = None  # pass [] for empty state


class SearchResponse(BaseModel):
    matched: bool
    patient_id: Optional[str]
    patient_name: Optional[str]
    bracelet_id: Optional[str]
    current_ward: Optional[str]
    confidence: float
    reasoning: str


@app.post("/search", response_model=SearchResponse, summary="Semantic patient search")
async def search_endpoint(req: SearchRequest) -> Dict[str, Any]:
    """
    Accepts a natural-language query and an optional patient state snapshot.
    If patient_state is omitted, the agent fetches it live from the Ingestion Service.
    """
    INGESTION_BASE = os.environ.get("INGESTION_SERVICE_URL", "http://localhost:8000")

    if req.patient_state is not None:
        state_json = json.dumps(req.patient_state, ensure_ascii=False)
    else:
        # Pull live state from the Ingestion Service
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(f"{INGESTION_BASE}/patients")
                resp.raise_for_status()
                state_json = resp.text
        except Exception as exc:
            raise HTTPException(
                status_code=503,
                detail=f"Could not reach Ingestion Service: {exc}",
            )

    return await semantic_search(req.query, state_json)


@app.get("/health", summary="Liveness probe")
def health() -> Dict[str, str]:
    return {"status": "healthy", "service": "tracelet-search-agent"}


# ---------------------------------------------------------------------------
# Dev entry-point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("SEARCH_AGENT_PORT", 8001))
    uvicorn.run("search_agent:app", host="0.0.0.0", port=port, reload=True)
