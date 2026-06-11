"""
gbu_tester_agent.py  –  Tracelet GBU Automated Testing Agent
=============================================================
Validates the entire Tracelet data pipeline using the GBU (Good / Bad / Ugly)
testing methodology.

  ✅ THE GOOD  – valid sequential RFID movements, clean queries
  ⚠️  THE BAD   – malformed payloads, missing fields, phantom bracelets
  🚨 THE UGLY  – hardware anomalies: teleportation, simultaneous multi-reader hits

Prerequisites:
    1. ingestion_service.py running on http://localhost:8000
    2. search_agent.py      running on http://localhost:8001
       (or set env vars INGESTION_URL / SEARCH_URL)
    3. pip install httpx rich

Run with:
    python gbu_tester_agent.py
    python gbu_tester_agent.py --verbose
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import httpx
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich import box

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
INGESTION_URL = os.environ.get("INGESTION_URL", "http://localhost:8000")
SEARCH_URL    = os.environ.get("SEARCH_URL",    "http://localhost:8001")

console = Console()


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------

@dataclass
class TestResult:
    category: str          # GOOD | BAD | UGLY
    name: str
    passed: bool
    detail: str
    raw_response: Optional[Dict] = field(default=None, repr=False)


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

async def post(client: httpx.AsyncClient, path: str, payload: Dict) -> Tuple[int, Dict]:
    try:
        r = await client.post(path, json=payload)
        try:
            body = r.json()
        except Exception:
            body = {"_raw": r.text}
        return r.status_code, body
    except httpx.RequestError as exc:
        return -1, {"error": str(exc)}


async def get(client: httpx.AsyncClient, path: str) -> Tuple[int, Dict]:
    try:
        r = await client.get(path)
        try:
            body = r.json()
        except Exception:
            body = {"_raw": r.text}
        return r.status_code, body
    except httpx.RequestError as exc:
        return -1, {"error": str(exc)}


async def delete(client: httpx.AsyncClient, path: str) -> int:
    try:
        r = await client.delete(path)
        return r.status_code
    except httpx.RequestError:
        return -1


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _assert(condition: bool, detail: str, result_list: List[TestResult],
            category: str, name: str, raw: Optional[Dict] = None) -> TestResult:
    tr = TestResult(category=category, name=name, passed=condition,
                    detail=detail, raw_response=raw)
    result_list.append(tr)
    return tr


# ---------------------------------------------------------------------------
# ✅  GOOD TESTS
# ---------------------------------------------------------------------------

async def run_good_tests(
    ingestion: httpx.AsyncClient,
    search: httpx.AsyncClient,
    results: List[TestResult],
    verbose: bool,
) -> None:
    """
    Simulate a realistic patient journey through Rambam hospital wards.
    Assert that state updates correctly at each step.
    """
    console.rule("[bold green]✅  THE GOOD – Valid sequential RFID movements")

    # --- G1: Register patient via main-entrance reader ---
    bracelet = "RFID-GOOD-001"
    status, body = await post(ingestion, "/event", {
        "bracelet_id": bracelet,
        "reader_id":   "Reader_Trauma_Entrance",
        "patient_id":  "P-1001",
        "patient_name": "דוד כהן",
        "timestamp":   time.time(),
    })
    passed = status == 200 and body.get("patient", {}).get("current_ward") == "מיון טראומה"
    _assert(passed, f"HTTP {status} | ward={body.get('patient', {}).get('current_ward')}",
            results, "GOOD", "G1 – Patient arrives at מיון טראומה", body)

    # --- G2: Sequential move to CT imaging ---
    await asyncio.sleep(0.1)  # small time delta to avoid false UGLY trigger
    status, body = await post(ingestion, "/event", {
        "bracelet_id": bracelet,
        "reader_id":   "Reader_CT_Imaging",
        "patient_id":  "P-1001",
        "patient_name": "דוד כהן",
        "timestamp":   time.time() + 60,   # +1 min
    })
    passed = status == 200 and body.get("patient", {}).get("current_ward") == "דימות CT"
    _assert(passed, f"HTTP {status} | ward={body.get('patient', {}).get('current_ward')}",
            results, "GOOD", "G2 – Patient moves to דימות CT", body)

    # --- G3: Move to OR ---
    status, body = await post(ingestion, "/event", {
        "bracelet_id": bracelet,
        "reader_id":   "Reader_OR_Suite",
        "patient_id":  "P-1001",
        "patient_name": "דוד כהן",
        "timestamp":   time.time() + 300,  # +5 min
    })
    passed = status == 200 and body.get("patient", {}).get("current_ward") == "חדרי ניתוח"
    _assert(passed, f"HTTP {status} | ward={body.get('patient', {}).get('current_ward')}",
            results, "GOOD", "G3 – Patient enters חדרי ניתוח", body)

    # --- G4: Second patient – pediatric ---
    bracelet2 = "RFID-GOOD-002"
    status, body = await post(ingestion, "/event", {
        "bracelet_id": bracelet2,
        "reader_id":   "Reader_Pediatric_ER",
        "patient_id":  "P-1002",
        "patient_name": "נועה לוי",
        "timestamp":   time.time(),
    })
    passed = status == 200 and body.get("patient", {}).get("current_ward") == "מיון ילדים"
    _assert(passed, f"HTTP {status} | ward={body.get('patient', {}).get('current_ward')}",
            results, "GOOD", "G4 – Child patient arrives at מיון ילדים", body)

    # --- G5: /patients returns both patients ---
    status, body = await get(ingestion, "/patients")
    bracelets_in_state = {p["bracelet_id"] for p in body} if isinstance(body, list) else set()
    passed = status == 200 and {bracelet, bracelet2}.issubset(bracelets_in_state)
    _assert(passed, f"HTTP {status} | patient count={len(body) if isinstance(body, list) else '?'}",
            results, "GOOD", "G5 – /patients returns all active patients", body)

    # --- G6: /ward-occupancy counts correctly ---
    status, body = await get(ingestion, "/ward-occupancy")
    passed = (
        status == 200
        and isinstance(body, dict)
        and body.get("חדרי ניתוח", 0) >= 1
        and body.get("מיון ילדים", 0) >= 1
    )
    _assert(passed,
            f"HTTP {status} | חדרי ניתוח={body.get('חדרי ניתוח')} מיון ילדים={body.get('מיון ילדים')}",
            results, "GOOD", "G6 – /ward-occupancy counts correctly", body)

    # --- G7: Semantic search for a patient by partial name ---
    # Build minimal state snapshot for the search agent to avoid live dependency
    state_snapshot = [
        {"id": "P-1001", "name": "דוד כהן",  "bracelet_id": bracelet,  "current_ward": "חדרי ניתוח", "timestamp": time.time(), "status": "active"},
        {"id": "P-1002", "name": "נועה לוי",  "bracelet_id": bracelet2, "current_ward": "מיון ילדים", "timestamp": time.time(), "status": "active"},
    ]
    status, body = await post(search, "/search", {
        "query": "where is david cohen",
        "patient_state": state_snapshot,
    })
    passed = (
        status == 200
        and body.get("matched") is True
        and body.get("current_ward") == "חדרי ניתוח"
    )
    _assert(passed,
            f"HTTP {status} | matched={body.get('matched')} ward={body.get('current_ward')}",
            results, "GOOD", "G7 – Semantic search 'david cohen' → חדרי ניתוח", body)

    # --- G8: Search by ward keyword (Hebrew) ---
    status, body = await post(search, "/search", {
        "query": "מי נמצא במיון ילדים",
        "patient_state": state_snapshot,
    })
    passed = status == 200 and body.get("current_ward") == "מיון ילדים"
    _assert(passed,
            f"HTTP {status} | ward={body.get('current_ward')}",
            results, "GOOD", "G8 – Hebrew ward query → מיון ילדים", body)

    # --- G9: Search by bracelet ID ---
    status, body = await post(search, "/search", {
        "query": f"find bracelet {bracelet2}",
        "patient_state": state_snapshot,
    })
    passed = status == 200 and body.get("matched") is True
    _assert(passed,
            f"HTTP {status} | matched={body.get('matched')} ward={body.get('current_ward')}",
            results, "GOOD", "G9 – Search by bracelet ID returns match", body)


# ---------------------------------------------------------------------------
# ⚠️  BAD TESTS
# ---------------------------------------------------------------------------

async def run_bad_tests(
    ingestion: httpx.AsyncClient,
    search: httpx.AsyncClient,
    results: List[TestResult],
    verbose: bool,
) -> None:
    """
    Send malformed / invalid inputs and assert the system rejects them gracefully
    without crashing or corrupting state.
    """
    console.rule("[bold yellow]⚠️   THE BAD – Malformed payloads & invalid inputs")

    # --- B1: Missing bracelet_id (422 expected) ---
    status, body = await post(ingestion, "/event", {
        "reader_id": "Reader_Trauma_Entrance",
        "patient_name": "Ghost Patient",
    })
    passed = status == 422
    _assert(passed, f"HTTP {status} (expected 422)", results, "BAD",
            "B1 – Missing bracelet_id returns 422", body)

    # --- B2: Unknown reader_id (422 expected) ---
    status, body = await post(ingestion, "/event", {
        "bracelet_id": "RFID-BAD-001",
        "reader_id":   "Reader_NonExistent_Ward_XYZ",
    })
    passed = status == 422
    _assert(passed, f"HTTP {status} (expected 422)", results, "BAD",
            "B2 – Unknown reader_id returns 422", body)

    # --- B3: Completely empty payload (422 expected) ---
    status, body = await post(ingestion, "/event", {})
    passed = status == 422
    _assert(passed, f"HTTP {status} (expected 422)", results, "BAD",
            "B3 – Empty payload returns 422", body)

    # --- B4: reader_id is wrong type (422 expected) ---
    status, body = await post(ingestion, "/event", {
        "bracelet_id": "RFID-BAD-002",
        "reader_id":   12345,   # should be string
    })
    # FastAPI coerces ints to str, so this will map to reader_id="12345" → 422 unknown reader
    passed = status in (422, 200) and (
        status == 422 or body.get("gbu_alert") is None  # must not crash
    )
    _assert(passed, f"HTTP {status}", results, "BAD",
            "B4 – Numeric reader_id handled without crash", body)

    # --- B5: Search for completely nonexistent patient ---
    status, body = await post(search, "/search", {
        "query": "find patient ZZZZZZ-nonexistent-ghost",
        "patient_state": [
            {"id": "P-999", "name": "Sara Gold", "bracelet_id": "RFID-X",
             "current_ward": "פנימית", "timestamp": time.time(), "status": "active"},
        ],
    })
    passed = status == 200 and body.get("matched") is False
    _assert(passed, f"HTTP {status} | matched={body.get('matched')}",
            results, "BAD",
            "B5 – Nonexistent patient query returns matched=false", body)

    # --- B6: Search with empty query string ---
    status, body = await post(search, "/search", {
        "query": "",
        "patient_state": [],
    })
    passed = status == 200 and body.get("matched") is False
    _assert(passed, f"HTTP {status} | matched={body.get('matched')}",
            results, "BAD",
            "B6 – Empty search query returns matched=false gracefully", body)

    # --- B7: /patients after bad payloads – state must still be consistent ---
    status, body = await get(ingestion, "/patients")
    passed = status == 200 and isinstance(body, list)
    _assert(passed, f"HTTP {status} | state is list={isinstance(body, list)}",
            results, "BAD",
            "B7 – /patients remains healthy after bad inputs", body)

    # --- B8: /ward-occupancy never returns negative counts ---
    status, body = await get(ingestion, "/ward-occupancy")
    all_non_negative = all(v >= 0 for v in body.values()) if isinstance(body, dict) else False
    passed = status == 200 and all_non_negative
    _assert(passed, f"HTTP {status} | all_non_negative={all_non_negative}",
            results, "BAD",
            "B8 – /ward-occupancy never has negative counts", body)


# ---------------------------------------------------------------------------
# 🚨  UGLY TESTS
# ---------------------------------------------------------------------------

async def run_ugly_tests(
    ingestion: httpx.AsyncClient,
    search: httpx.AsyncClient,
    results: List[TestResult],
    verbose: bool,
) -> None:
    """
    Inject critical hardware/tracking anomalies and assert the system flags them.
    These are conditions that could indicate a cloned bracelet, reader fault,
    or data-pipeline race condition.
    """
    console.rule("[bold red]🚨  THE UGLY – Hardware & tracking anomalies")

    # Clear alert log before UGLY scenarios so counts are deterministic
    await delete(ingestion, "/gbu-alerts")

    same_ts = time.time()  # identical timestamp → simultaneous multi-reader hit

    # --- U1: Teleportation – same bracelet pings two non-adjacent wards at same second ---
    bracelet = "RFID-UGLY-001"

    # First ping: מיון ילדים
    await post(ingestion, "/event", {
        "bracelet_id":  bracelet,
        "reader_id":    "Reader_Pediatric_ER",
        "patient_name": "יעל מור",
        "timestamp":    same_ts,
    })

    # Second ping: חדרי ניתוח  (NOT adjacent to מיון ילדים) at exactly same second
    status, body = await post(ingestion, "/event", {
        "bracelet_id":  bracelet,
        "reader_id":    "Reader_OR_Suite",
        "patient_name": "יעל מור",
        "timestamp":    same_ts,   # ← same second!
    })

    passed = status == 200 and body.get("gbu_alert") is not None
    _assert(passed,
            f"HTTP {status} | gbu_alert={'present' if body.get('gbu_alert') else 'MISSING'}",
            results, "UGLY",
            "U1 – Simultaneous ping מיון ילדים→חדרי ניתוח flags UGLY alert", body)

    # --- U2: /gbu-alerts stores the anomaly ---
    status, body = await get(ingestion, "/gbu-alerts")
    alert_count = len(body) if isinstance(body, list) else 0
    passed = status == 200 and alert_count >= 1
    _assert(passed, f"HTTP {status} | alert_count={alert_count}",
            results, "UGLY",
            "U2 – /gbu-alerts endpoint stores anomaly records", body)

    # --- U3: Alert contains required fields ---
    if isinstance(body, list) and body:
        alert = body[0]
        required_fields = {"alert_id", "severity", "bracelet_id", "description",
                           "from_ward", "to_ward", "delta_seconds", "detected_at"}
        missing = required_fields - set(alert.keys())
        passed = len(missing) == 0 and alert.get("severity") == "UGLY"
        _assert(passed, f"missing fields: {missing} | severity={alert.get('severity')}",
                results, "UGLY",
                "U3 – Alert record has all required GBU fields", alert)
    else:
        _assert(False, "No alerts found to inspect",
                results, "UGLY", "U3 – Alert record has all required GBU fields")

    # --- U4: Second non-adjacent teleport within threshold ---
    bracelet2 = "RFID-UGLY-002"
    base_ts = time.time()

    await post(ingestion, "/event", {
        "bracelet_id":  bracelet2,
        "reader_id":    "Reader_Outpatient_Clinics",  # מרפאות חוץ
        "patient_name": "עמוס נבון",
        "timestamp":    base_ts,
    })

    # 2 seconds later → מיון טראומה (not adjacent to מרפאות חוץ)
    status, body = await post(ingestion, "/event", {
        "bracelet_id":  bracelet2,
        "reader_id":    "Reader_Trauma_Entrance",  # מיון טראומה – non-adjacent in 2 s
        "patient_name": "עמוס נבון",
        "timestamp":    base_ts + 2.0,
    })

    passed = status == 200 and body.get("gbu_alert") is not None
    _assert(passed,
            f"HTTP {status} | gbu_alert={'present' if body.get('gbu_alert') else 'MISSING'}",
            results, "UGLY",
            "U4 – Non-adjacent teleport within 5 s flags UGLY alert", body)

    # --- U5: Patient status set to 'anomaly' after UGLY event ---
    # The patient record returned after an UGLY event must reflect the anomaly
    status, body_event = await post(ingestion, "/event", {
        "bracelet_id":  "RFID-UGLY-003",
        "reader_id":    "Reader_ICU",
        "patient_name": "רחל דן",
        "timestamp":    base_ts,
    })
    # Immediately jump to non-adjacent Family Station at same second
    status, body_event = await post(ingestion, "/event", {
        "bracelet_id":  "RFID-UGLY-003",
        "reader_id":    "Reader_CT_Imaging",
        "patient_name": "רחל דן",
        "timestamp":    base_ts,
    })
    patient_status = body_event.get("patient", {}).get("status")
    passed = status == 200 and patient_status == "anomaly"
    _assert(passed,
            f"HTTP {status} | patient.status='{patient_status}' (expected 'anomaly')",
            results, "UGLY",
            "U5 – Patient record status='anomaly' after UGLY teleport", body_event)

    # --- U6: Filter /gbu-alerts by severity=UGLY ---
    status, body = await get(ingestion, "/gbu-alerts?severity=UGLY")
    all_ugly = all(a.get("severity") == "UGLY" for a in body) if isinstance(body, list) else False
    passed = status == 200 and all_ugly
    _assert(passed, f"HTTP {status} | all_ugly={all_ugly} | count={len(body) if isinstance(body, list) else '?'}",
            results, "UGLY",
            "U6 – /gbu-alerts?severity=UGLY returns only UGLY alerts", body)


# ---------------------------------------------------------------------------
# Report renderer
# ---------------------------------------------------------------------------

def _render_report(results: List[TestResult], verbose: bool) -> None:
    good   = [r for r in results if r.category == "GOOD"]
    bad    = [r for r in results if r.category == "BAD"]
    ugly   = [r for r in results if r.category == "UGLY"]

    def _section_table(tests: List[TestResult], title: str, color: str) -> Table:
        table = Table(title=title, box=box.ROUNDED, title_style=f"bold {color}")
        table.add_column("Test",   style="white",    min_width=50)
        table.add_column("Result", justify="center", min_width=10)
        table.add_column("Detail", style="dim",      min_width=40)
        for t in tests:
            icon   = "✅ PASS" if t.passed else "❌ FAIL"
            color2 = "green"   if t.passed else "red"
            table.add_row(t.name, f"[{color2}]{icon}[/{color2}]", t.detail)
        return table

    console.print()
    console.print(_section_table(good, "✅  THE GOOD", "green"))
    console.print(_section_table(bad,  "⚠️   THE BAD",  "yellow"))
    console.print(_section_table(ugly, "🚨  THE UGLY", "red"))

    total  = len(results)
    passed = sum(1 for r in results if r.passed)
    failed = total - passed

    panel_color = "green" if failed == 0 else "red"
    console.print(Panel(
        f"[bold]Total: {total}  |  "
        f"[green]Passed: {passed}[/green]  |  "
        f"[red]Failed: {failed}[/red][/bold]",
        title="GBU Test Summary",
        border_style=panel_color,
    ))

    if verbose:
        console.rule("Raw responses (verbose mode)")
        for r in results:
            if r.raw_response:
                console.print(f"\n[bold]{r.name}[/bold]")
                console.print_json(json.dumps(r.raw_response, ensure_ascii=False, indent=2))


# ---------------------------------------------------------------------------
# Connectivity pre-check
# ---------------------------------------------------------------------------

async def _check_services() -> bool:
    ok = True
    async with httpx.AsyncClient(timeout=5.0) as client:
        for name, url in [("Ingestion Service", INGESTION_URL), ("Search Agent", SEARCH_URL)]:
            try:
                r = await client.get(f"{url}/health")
                if r.status_code == 200:
                    console.print(f"  [green]✓[/green] {name} reachable at {url}")
                else:
                    console.print(f"  [red]✗[/red] {name} returned HTTP {r.status_code}")
                    ok = False
            except Exception as exc:
                console.print(f"  [red]✗[/red] {name} unreachable ({exc})")
                ok = False
    return ok


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

async def main(verbose: bool = False) -> int:
    console.print(Panel(
        "[bold cyan]Tracelet GBU Automated Testing Agent[/bold cyan]\n"
        "Validates the RFID ingestion pipeline and AI search agent\n"
        f"Ingestion: {INGESTION_URL}  |  Search: {SEARCH_URL}",
        border_style="cyan",
    ))

    console.rule("Service connectivity check")
    if not await _check_services():
        console.print("\n[bold red]One or more services unreachable. Aborting tests.[/bold red]")
        console.print("Start the services first:\n"
                      "  uvicorn ingestion_service:app --port 8000\n"
                      "  uvicorn search_agent:app     --port 8001\n")
        return 1

    results: List[TestResult] = []

    async with (
        httpx.AsyncClient(base_url=INGESTION_URL, timeout=15.0) as ingestion,
        httpx.AsyncClient(base_url=SEARCH_URL,    timeout=30.0) as search,
    ):
        # Reset state before each full suite run for determinism
        await delete(ingestion, "/patients")
        await delete(ingestion, "/gbu-alerts")

        await run_good_tests(ingestion, search, results, verbose)
        await run_bad_tests (ingestion, search, results, verbose)
        await run_ugly_tests(ingestion, search, results, verbose)

    _render_report(results, verbose)

    failed_count = sum(1 for r in results if not r.passed)
    return 0 if failed_count == 0 else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Tracelet GBU Test Agent")
    parser.add_argument("--verbose", "-v", action="store_true",
                        help="Print raw HTTP responses after the summary table")
    args = parser.parse_args()

    exit_code = asyncio.run(main(verbose=args.verbose))
    sys.exit(exit_code)
