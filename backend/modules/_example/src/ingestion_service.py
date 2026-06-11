"""
ingestion_service.py  –  Tracelet RFID Ingestion Service
=========================================================
FastAPI application that ingests physical UHF RFID reader pings from hospital
ward boundaries and maintains a live in-memory patient state dictionary.

Ward → Reader mapping (mirrors frontend data-ward attributes exactly):
  מיון טראומה   → Reader_Trauma_Entrance
  דימות CT      → Reader_CT_Imaging
  מיון ילדים    → Reader_Pediatric_ER
  חדרי ניתוח   → Reader_OR_Suite
  טיפול נמרץ   → Reader_ICU
  אורתופדיה     → Reader_Orthopedics
  פנימית        → Reader_Internal_Medicine
  מרפאות חוץ   → Reader_Outpatient_Clinics
  עמדת משפחות  → Reader_Family_Station

Run with:
    uvicorn ingestion_service:app --reload --port 8000
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("tracelet.ingestion")

# ---------------------------------------------------------------------------
# Constants – ward names MUST match frontend data-ward attributes exactly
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

# Physical RFID reader ID  →  ward label
READER_TO_WARD: Dict[str, str] = {
    "Reader_Trauma_Entrance":    "מיון טראומה",
    "Reader_CT_Imaging":         "דימות CT",
    "Reader_Pediatric_ER":       "מיון ילדים",
    "Reader_OR_Suite":           "חדרי ניתוח",
    "Reader_ICU":                "טיפול נמרץ",
    "Reader_Orthopedics":        "אורתופדיה",
    "Reader_Internal_Medicine":  "פנימית",
    "Reader_Outpatient_Clinics": "מרפאות חוץ",
    "Reader_Family_Station":     "עמדת משפחות",
}

# Adjacency map: ward → set of wards reachable in a single step
# Used by the GBU anomaly detector (UGLY scenario).
WARD_ADJACENCY: Dict[str, set] = {
    "מיון טראומה":  {"דימות CT", "חדרי ניתוח", "טיפול נמרץ", "עמדת משפחות"},
    "דימות CT":     {"מיון טראומה", "מיון ילדים", "חדרי ניתוח"},
    "מיון ילדים":   {"דימות CT", "עמדת משפחות"},
    "חדרי ניתוח":  {"מיון טראומה", "דימות CT", "טיפול נמרץ", "אורתופדיה"},
    "טיפול נמרץ":  {"מיון טראומה", "חדרי ניתוח", "פנימית"},
    "אורתופדיה":    {"חדרי ניתוח", "פנימית", "מרפאות חוץ"},
    "פנימית":       {"טיפול נמרץ", "אורתופדיה", "מרפאות חוץ"},
    "מרפאות חוץ":  {"אורתופדיה", "פנימית", "עמדת משפחות"},
    "עמדת משפחות": {"מיון טראומה", "מיון ילדים", "מרפאות חוץ"},
}

# ---------------------------------------------------------------------------
# In-memory state stores
# ---------------------------------------------------------------------------

# Primary patient state: bracelet_id → patient record
PATIENT_STATE: Dict[str, Dict[str, Any]] = {}

# GBU alert log: list of anomaly records
GBU_ALERTS: List[Dict[str, Any]] = []

# Recent event buffer for UGLY detection: bracelet_id → last event dict
RECENT_EVENTS: Dict[str, Dict[str, Any]] = {}

# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------

class RFIDEvent(BaseModel):
    """Payload emitted by a physical UHF RFID reader when a bracelet is seen."""
    bracelet_id: str = Field(..., description="Unique ID burned onto the RFID bracelet")
    reader_id: str = Field(..., description="Physical reader that fired (maps to a ward)")
    patient_id: Optional[str] = Field(None, description="Hospital patient ID (may be absent for anonymous bracelets)")
    patient_name: Optional[str] = Field(None, description="Human-readable name (optional)")
    timestamp: Optional[float] = Field(
        default=None,
        description="Unix epoch of the ping; defaults to server receipt time if omitted",
    )


class PatientRecord(BaseModel):
    """Current known state of a single patient."""
    id: str
    name: str
    bracelet_id: str
    current_ward: str
    timestamp: float
    status: str  # "active" | "discharged" | "anomaly"


class GBUAlert(BaseModel):
    """An anomaly record written by the UGLY detector."""
    alert_id: str
    severity: str       # "UGLY"
    bracelet_id: str
    description: str
    from_ward: Optional[str]
    to_ward: str
    delta_seconds: Optional[float]
    detected_at: float


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Tracelet RFID Ingestion Service",
    description="Live patient-location tracking via UHF RFID hardware events",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # tighten in production
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _resolve_ward(reader_id: str) -> str:
    """Map a reader ID to its ward label; raises 422 if unknown."""
    ward = READER_TO_WARD.get(reader_id)
    if ward is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unknown reader_id '{reader_id}'. Valid readers: {list(READER_TO_WARD)}",
        )
    return ward


def _detect_ugly(bracelet_id: str, new_ward: str, event_ts: float) -> Optional[Dict]:
    """
    Inspect the last known event for this bracelet and flag anomalies:
      - Same bracelet in two non-adjacent wards within TELEPORT_THRESHOLD_SECONDS.
      - Same bracelet pinging two *different* readers at the exact same timestamp
        (simultaneous multi-reader hit → hardware glitch or bracelet clone).

    Returns an alert dict if an anomaly is found, else None.
    """
    TELEPORT_THRESHOLD_SECONDS = 5.0

    prev = RECENT_EVENTS.get(bracelet_id)
    if prev is None:
        return None  # first-ever ping for this bracelet – nothing to compare

    prev_ward: str = prev["ward"]
    prev_ts: float = prev["timestamp"]

    if prev_ward == new_ward:
        return None  # same ward re-ping, normal

    delta = abs(event_ts - prev_ts)

    # Teleportation check: non-adjacent ward transition under threshold
    adjacent = WARD_ADJACENCY.get(prev_ward, set())
    is_non_adjacent = new_ward not in adjacent

    # Simultaneous ping at literally the same second
    is_simultaneous = delta == 0.0

    if is_simultaneous or (is_non_adjacent and delta < TELEPORT_THRESHOLD_SECONDS):
        description = (
            f"Teleportation anomaly: bracelet {bracelet_id} jumped from "
            f"'{prev_ward}' → '{new_ward}' in {delta:.2f}s "
            f"({'simultaneous ping' if is_simultaneous else 'non-adjacent wards'})"
        )
        alert: Dict[str, Any] = {
            "alert_id": f"UGLY-{bracelet_id}-{int(event_ts)}",
            "severity": "UGLY",
            "bracelet_id": bracelet_id,
            "description": description,
            "from_ward": prev_ward,
            "to_ward": new_ward,
            "delta_seconds": delta,
            "detected_at": time.time(),
        }
        logger.warning("🚨 GBU UGLY alert: %s", description)
        return alert

    return None


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@app.post(
    "/event",
    summary="Ingest a physical RFID reader ping",
    status_code=status.HTTP_200_OK,
)
def ingest_event(event: RFIDEvent) -> Dict[str, Any]:
    """
    Called by the RFID reader middleware whenever a bracelet crosses a ward boundary.
    Updates PATIENT_STATE and runs GBU anomaly detection.
    """
    event_ts = event.timestamp if event.timestamp is not None else time.time()
    ward = _resolve_ward(event.reader_id)

    # --- GBU UGLY detection (run before updating state) ---
    ugly_alert = _detect_ugly(event.bracelet_id, ward, event_ts)
    patient_status = "anomaly" if ugly_alert else "active"
    if ugly_alert:
        GBU_ALERTS.append(ugly_alert)

    # --- Upsert patient record ---
    existing = PATIENT_STATE.get(event.bracelet_id, {})
    record: Dict[str, Any] = {
        "id":           event.patient_id or existing.get("id", event.bracelet_id),
        "name":         event.patient_name or existing.get("name", "Anonymous"),
        "bracelet_id":  event.bracelet_id,
        "current_ward": ward,
        "timestamp":    event_ts,
        "status":       patient_status,
    }
    PATIENT_STATE[event.bracelet_id] = record

    # --- Update recent-event buffer ---
    RECENT_EVENTS[event.bracelet_id] = {"ward": ward, "timestamp": event_ts}

    logger.info(
        "📍 %s → %s (bracelet=%s, status=%s)",
        record["name"],
        ward,
        event.bracelet_id,
        patient_status,
    )

    return {
        "status": "ok",
        "patient": record,
        "gbu_alert": ugly_alert,
    }


@app.get(
    "/patients",
    summary="Return all known patient states",
    response_model=List[PatientRecord],
)
def get_patients() -> List[Dict[str, Any]]:
    """Returns the full PATIENT_STATE as a list ordered by most-recent ping."""
    return sorted(PATIENT_STATE.values(), key=lambda p: p["timestamp"], reverse=True)


@app.get(
    "/ward-occupancy",
    summary="Current patient count per ward",
)
def ward_occupancy() -> Dict[str, int]:
    """
    Aggregates PATIENT_STATE into a ward → patient-count map.
    Only active patients are counted; anomaly-flagged patients are still counted
    because their physical location is uncertain, not absent.
    """
    counts: Dict[str, int] = defaultdict(int)
    for record in PATIENT_STATE.values():
        counts[record["current_ward"]] += 1
    # Ensure all wards appear in the response even if empty
    return {ward: counts.get(ward, 0) for ward in VALID_WARDS}


@app.get(
    "/gbu-alerts",
    summary="List all UGLY hardware/tracking anomaly alerts",
    response_model=List[GBUAlert],
)
def get_gbu_alerts(severity: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    Returns the GBU alert log.
    Optionally filter by severity (currently only 'UGLY' alerts are generated
    by the ingestion layer; higher-order 'BAD' alerts come from the test agent).
    """
    if severity:
        return [a for a in GBU_ALERTS if a.get("severity") == severity.upper()]
    return list(GBU_ALERTS)


@app.delete(
    "/gbu-alerts",
    summary="Clear the GBU alert log (test-harness helper)",
    status_code=status.HTTP_204_NO_CONTENT,
)
def clear_gbu_alerts() -> None:
    """Wipes the in-memory alert log. Intended for use by the automated test harness."""
    GBU_ALERTS.clear()
    logger.info("GBU alert log cleared by test harness.")


@app.delete(
    "/patients",
    summary="Reset all patient state (test-harness helper)",
    status_code=status.HTTP_204_NO_CONTENT,
)
def clear_patients() -> None:
    """Wipes PATIENT_STATE and RECENT_EVENTS. Intended for the test harness only."""
    PATIENT_STATE.clear()
    RECENT_EVENTS.clear()
    logger.info("Patient state reset by test harness.")


@app.get("/health", summary="Liveness probe")
def health() -> Dict[str, str]:
    return {"status": "healthy", "service": "tracelet-ingestion"}
