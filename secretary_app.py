"""
secretary_app.py  —  Tracelet Unified Demo Server
==================================================
Role model — determined by IP address:

  SECRETARY (first phone to hit /register or /):
    Scanning a QR → pushes 'scan:BID' via SSE → dashboard opens
    the admission form with bracelet pre-filled.

  STATION (every other phone):
    On first visit → /register → one-time ward-selection page.
    After ward is chosen → that IP is bound to that ward forever
    (until server restarts).
    Scanning a bracelet QR → patient moved to station's ward instantly,
    confirmation page shown on the station phone.

Endpoints:
  GET  /                        → secretary dashboard HTML
  GET  /register                → role/ward selection page for new phones
  GET  /register/secretary      → claim the secretary role
  GET  /register/station/{ward} → claim a ward as a station
  GET  /station                 → station home page (shows assigned ward)
  GET  /scan/{bid}              → QR landing; behaviour depends on caller's role
  GET  /scan-events             → SSE stream for the dashboard
  POST /event                   → ingest a UHF event (JSON)
  GET  /ward-occupancy          → {ward: count}
  GET  /patients                → list of patient records
  GET  /admin/qr                → printable QR sheet
  GET  /admin/roles             → current IP→role assignments (debug)
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import socket
import time
from collections import defaultdict
from pathlib import Path
from typing import Any, AsyncGenerator, Dict, List, Optional
from urllib.parse import quote, unquote

import qrcode
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("tracelet")

# ── Ward maps ──────────────────────────────────────────────────────────────
VALID_WARDS: List[str] = [
    "מיון טראומה", "דימות CT",   "מיון ילדים", "חדרי ניתוח",
    "טיפול נמרץ",  "אורתופדיה",  "פנימית",     "מרפאות חוץ",
    "עמדת משפחות",
]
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
WARD_TO_READER: Dict[str, str] = {v: k for k, v in READER_TO_WARD.items()}
WARD_ADJACENCY: Dict[str, set] = {
    "מיון טראומה": {"דימות CT", "חדרי ניתוח", "טיפול נמרץ", "עמדת משפחות"},
    "דימות CT":    {"מיון טראומה", "מיון ילדים", "חדרי ניתוח"},
    "מיון ילדים":  {"דימות CT", "עמדת משפחות"},
    "חדרי ניתוח": {"מיון טראומה", "דימות CT", "טיפול נמרץ", "אורתופדיה"},
    "טיפול נמרץ": {"מיון טראומה", "חדרי ניתוח", "פנימית"},
    "אורתופדיה":   {"חדרי ניתוח", "פנימית", "מרפאות חוץ"},
    "פנימית":      {"טיפול נמרץ", "אורתופדיה", "מרפאות חוץ"},
    "מרפאות חוץ": {"אורתופדיה", "פנימית", "עמדת משפחות"},
    "עמדת משפחות":{"מיון טראומה", "מיון ילדים", "מרפאות חוץ"},
}
BRACELET_IDS: List[str] = (
    [f"UHF-{1000+i}" for i in range(1, 21)]   # seeded patients
    + ["UHF-2001", "UHF-2002", "UHF-2003",     # unregistered — new admissions
       "UHF-2004", "UHF-2005", "UHF-2006"]
)

# ── Role registry  (ip → role/ward) ───────────────────────────────────────
# role is "secretary" or a ward name string (station)
ROLES: Dict[str, str] = {}          # ip → "secretary" | "<ward>"
SECRETARY_IP: Optional[str] = None  # first phone to claim secretary

# ── Patient + alert state ──────────────────────────────────────────────────
PATIENT_STATE: Dict[str, Dict[str, Any]] = {}
GBU_ALERTS:    List[Dict[str, Any]]      = []
RECENT_EVENTS: Dict[str, Dict[str, Any]] = {}

# ── Demo seed data ─────────────────────────────────────────────────────────
def _seed_demo_patients() -> None:
    """Pre-populate the system with realistic patients for demo purposes."""
    _now = time.time()
    _demo = [
        # (bracelet_id, patient_id, name,               ward,              age, minutes_ago)
        ("UHF-1001", "123456782", "דוד כהן",            "מיון טראומה",     54,  12),
        ("UHF-1002", "234567891", "נועה לוי",           "מיון ילדים",       8,   7),
        ("UHF-1003", "345678900", "יעל מור",            "דימות CT",        38,  22),
        ("UHF-1004", "456789019", "עמוס נבון",          "טיפול נמרץ",      71,   3),
        ("UHF-1005", "567890128", "שרה גולד",           "אורתופדיה",       45,  40),
        ("UHF-1006", "678901237", "רון שפירו",          "חדרי ניתוח",      60,  55),
        ("UHF-1007", "789012346", "מיה כץ",             "פנימית",          33,  90),
        ("UHF-1008", "890123455", "אלי פרץ",            "מרפאות חוץ",      29,  18),
        ("UHF-1009", "901234564", "תמר בן-דוד",         "עמדת משפחות",     62,   5),
        ("UHF-1010", "112345673", "ג'ורג' חדאד",        "מיון טראומה",     41,   9),
        ("UHF-1011", "223456782", "ריינא עבאס",         "מיון ילדים",      11,  14),
        ("UHF-1012", "334567891", "משה ביטון",          "פנימית",          78,  120),
        ("UHF-1013", "445678900", "לינה כרמי",          "דימות CT",        52,  31),
        ("UHF-1014", "556789019", "ח'אלד מנסור",        "אורתופדיה",       37,  44),
        ("UHF-1015", "667890128", "אסתר אזולאי",        "טיפול נמרץ",      83,   1),
        ("UHF-1016", "778901237", "זמני-016",           "מיון טראומה",     None, 2),
        ("UHF-1017", "889012346", "יוסי גרוס",          "חדרי ניתוח",      49,  67),
        ("UHF-1018", "990123455", "פאדי נאסר",          "מרפאות חוץ",      25,  15),
        ("UHF-1019", "101234564", "חנה רוזנברג",        "פנימית",          69,  200),
        ("UHF-1020", "211345673", "כרים סאלח",          "עמדת משפחות",     55,   8),
    ]
    for bid, pid, name, ward, _age, mins_ago in _demo:
        ts = _now - (mins_ago * 60)
        PATIENT_STATE[bid] = {
            "id":           pid,
            "name":         name,
            "bracelet_id":  bid,
            "current_ward": ward,
            "timestamp":    ts,
            "status":       "active",
        }
        RECENT_EVENTS[bid] = {"ward": ward, "timestamp": ts}

_seed_demo_patients()

# SSE queues (one per open dashboard tab)
_SSE_QUEUES: List[asyncio.Queue] = []

# ── Utilities ──────────────────────────────────────────────────────────────
def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80)); return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"

def client_ip(request: Request) -> str:
    """Get the caller's IP, respecting X-Forwarded-For for proxied setups."""
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"

def make_qr_b64(url: str) -> str:
    qr = qrcode.QRCode(version=None,
                       error_correction=qrcode.constants.ERROR_CORRECT_M,
                       box_size=8, border=2)
    qr.add_data(url); qr.make(fit=True)
    img = qr.make_image(fill_color="#0b0f14", back_color="white")
    buf = io.BytesIO(); img.save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()

def detect_ugly(bid: str, new_ward: str, ts: float) -> Optional[Dict]:
    prev = RECENT_EVENTS.get(bid)
    if not prev or prev["ward"] == new_ward: return None
    delta = abs(ts - prev["timestamp"])
    adj = WARD_ADJACENCY.get(prev["ward"], set())
    if delta == 0.0 or (new_ward not in adj and delta < 5.0):
        return {"alert_id": f"UGLY-{bid}-{int(ts)}", "severity": "UGLY",
                "bracelet_id": bid,
                "description": f"Teleportation: '{prev['ward']}' → '{new_ward}' in {delta:.1f}s",
                "from_ward": prev["ward"], "to_ward": new_ward,
                "delta_seconds": delta, "detected_at": time.time()}
    return None

def push_sse(event_type: str, payload: str) -> None:
    msg = f"data: {event_type}:{payload}\n\n"
    for q in list(_SSE_QUEUES):
        try: q.put_nowait(msg)
        except asyncio.QueueFull: pass
    logger.info("📡 SSE %s → %d client(s): %s", event_type, len(_SSE_QUEUES), payload)

def do_move(bid: str, new_ward: str) -> Dict[str, Any]:
    """Move an existing patient to new_ward; update state and push SSE."""
    existing = PATIENT_STATE[bid]
    old_ward = existing["current_ward"]
    ts    = time.time()
    alert = detect_ugly(bid, new_ward, ts)
    if alert: GBU_ALERTS.append(alert)
    existing.update(current_ward=new_ward, timestamp=ts,
                    status="anomaly" if alert else "active")
    RECENT_EVENTS[bid] = {"ward": new_ward, "timestamp": ts}
    logger.info("🔀 %s: %s → %s", existing["name"], old_ward, new_ward)
    push_sse("move", f"{bid}:{quote(new_ward, safe='')}")
    return existing

# ── FastAPI ────────────────────────────────────────────────────────────────
app = FastAPI(title="Tracelet Demo", version="3.0.0")
app.add_middleware(CORSMiddleware, allow_origins=["*"],
                   allow_methods=["*"], allow_headers=["*"])

# ── Dashboard HTML ─────────────────────────────────────────────────────────
def _find_html() -> Optional[Path]:
    for p in [
        Path(__file__).parent / "secretary_view.html",
        Path(__file__).parent / "backend/modules/_example/src/secretary_view.html",
        Path.cwd() / "secretary_view.html",
        Path.cwd() / "backend/modules/_example/src/secretary_view.html",
        Path.cwd().parent / "secretary_view.html",
    ]:
        if p.exists(): logger.info("HTML: %s", p.resolve()); return p.resolve()
    for p in Path.cwd().rglob("secretary_view.html"):
        return p
    return None

@app.get("/", response_class=HTMLResponse)
def serve_dashboard():
    p = _find_html()
    if not p:
        return HTMLResponse(
            "<h1 style='font-family:sans-serif;color:#c00'>secretary_view.html not found</h1>"
            "<p>Place secretary_view.html next to secretary_app.py</p>", 404)
    return HTMLResponse(p.read_text(encoding="utf-8"))

# ── SSE stream ─────────────────────────────────────────────────────────────
@app.get("/scan-events")
async def scan_events():
    q: asyncio.Queue = asyncio.Queue(maxsize=20)
    _SSE_QUEUES.append(q)
    logger.info("SSE connected (%d total)", len(_SSE_QUEUES))
    async def generate() -> AsyncGenerator[str, None]:
        yield ": connected\n\n"
        try:
            while True:
                try:
                    yield await asyncio.wait_for(q.get(), timeout=20)
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            _SSE_QUEUES.remove(q)
            logger.info("SSE disconnected (%d remaining)", len(_SSE_QUEUES))
    return StreamingResponse(generate(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache",
                                      "X-Accel-Buffering": "no"})

# ── Role registration ──────────────────────────────────────────────────────
@app.get("/register", response_class=HTMLResponse)
def register_page(request: Request):
    """
    Any new phone that navigates here sees a role-selection screen.
    If the IP already has a role assigned, redirect straight to /station.
    """
    global SECRETARY_IP
    ip = client_ip(request)
    lan = get_lan_ip()

    # Already registered?
    if ip in ROLES:
        role = ROLES[ip]
        if role == "secretary":
            return HTMLResponse(_info_page("כבר רשום כמזכירה", ip))
        return RedirectResponse(f"/station?ip={ip}")

    ward_btns = ""
    for w in VALID_WARDS:
        wenc = quote(w, safe="")
        ward_btns += (
            f'<a class="btn station" href="http://{lan}:8000/register/station/{wenc}">'
            f'{w}</a>\n'
        )

    sec_disabled = "disabled" if SECRETARY_IP else ""
    sec_label    = "מזכירה (כבר נלקחה)" if SECRETARY_IP else "מזכירה — תחנת קבלה"

    return HTMLResponse(f"""<!DOCTYPE html>
<html lang="he" dir="rtl">
<head>
<meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1"/>
<title>Tracelet — הרשמה</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{min-height:100svh;background:#0b0f14;color:#e6edf3;
     font-family:-apple-system,'Heebo',sans-serif;
     display:flex;flex-direction:column;align-items:center;padding:28px 20px}}
h1{{font-size:20px;font-weight:700;margin-bottom:6px;text-align:center}}
.sub{{font-size:12px;color:#3d444d;margin-bottom:24px;text-align:center}}
.section-label{{font-size:10px;font-weight:700;color:#3d444d;letter-spacing:.8px;
                text-transform:uppercase;margin-bottom:10px;width:100%;max-width:360px}}
.btn{{display:flex;align-items:center;justify-content:center;width:100%;max-width:360px;
      padding:14px;border-radius:13px;font-family:'Heebo',sans-serif;font-size:14px;
      font-weight:600;text-decoration:none;margin-bottom:10px;
      border:1.5px solid rgba(255,255,255,.08);background:#13181f;color:#8b949e;
      transition:background .15s,border-color .15s,color .15s}}
.btn.secretary{{border-color:#1a5c3a;color:#4ade80;background:rgba(46,168,102,.08)}}
.btn.secretary:hover{{background:rgba(46,168,102,.16)}}
.btn.station{{border-color:rgba(255,255,255,.08)}}
.btn.station:hover{{border-color:#1a5c3a;color:#4ade80;background:rgba(46,168,102,.08)}}
.btn[disabled]{{opacity:.35;pointer-events:none}}
.ip{{margin-top:20px;font-size:10px;font-family:monospace;color:#3d444d}}
</style>
</head>
<body>
<h1>Tracelet</h1>
<div class="sub">בחר את תפקיד המכשיר הזה</div>
<div class="section-label">תפקיד מיוחד</div>
<a class="btn secretary" href="http://{lan}:8000/register/secretary" {sec_disabled}>
  🖥 {sec_label}
</a>
<div class="section-label" style="margin-top:10px">עמדת אגף</div>
{ward_btns}
<div class="ip">IP: {ip}</div>
</body></html>""")


@app.get("/register/secretary", response_class=HTMLResponse)
def register_secretary(request: Request):
    global SECRETARY_IP
    ip = client_ip(request)
    if SECRETARY_IP and SECRETARY_IP != ip:
        return HTMLResponse(_info_page(
            "תפקיד המזכירה כבר נלקח",
            f"IP {SECRETARY_IP} כבר רשום כמזכירה."))
    SECRETARY_IP = ip
    ROLES[ip] = "secretary"
    logger.info("👩‍💼 Secretary registered: %s", ip)
    return HTMLResponse(_info_page(
        "✓ נרשמת כמזכירה",
        "כעת סריקת QR מהמכשיר הזה תפתח טופס קבלה במסך הקבלה."))


@app.get("/register/station/{ward_enc}", response_class=HTMLResponse)
def register_station(ward_enc: str, request: Request):
    ip   = client_ip(request)
    ward = unquote(ward_enc)
    lan  = get_lan_ip()
    if ward not in VALID_WARDS:
        return HTMLResponse(_info_page("אגף לא תקין", f"'{ward}' אינו אגף מוכר."))
    ROLES[ip] = ward
    logger.info("🏥 Station registered: %s → %s", ip, ward)
    return RedirectResponse(f"http://{lan}:8000/station")


@app.get("/station", response_class=HTMLResponse)
def station_home(request: Request):
    """
    Home page shown on a station phone after registration.
    Displays the assigned ward and a reminder to scan patient QR codes.
    """
    ip   = client_ip(request)
    lan  = get_lan_ip()
    ward = ROLES.get(ip)

    if not ward or ward == "secretary":
        return RedirectResponse(f"http://{lan}:8000/register")

    return HTMLResponse(_station_page(ward, ip, lan))


# ── QR scan landing ────────────────────────────────────────────────────────
@app.get("/scan/{bracelet_id}", response_class=HTMLResponse)
def qr_scan_landing(bracelet_id: str, request: Request):
    """
    Behaviour depends on the caller's registered role:

    SECRETARY IP  → push 'scan:BID' via SSE → dashboard opens admission form.
    STATION IP    → move patient to station's ward instantly.
    UNKNOWN IP    → redirect to /register first.
    """
    lan = get_lan_ip()
    ip  = client_ip(request)

    if not (bracelet_id.startswith("UHF-") or bracelet_id.startswith("RFID-")):
        return HTMLResponse(_phone_page(
            ok=False, bid=bracelet_id,
            title="צמיד לא תקין",
            body="פורמט מזהה לא מוכר. יש לסרוק צמיד Tracelet בלבד."))

    role = ROLES.get(ip)

    # ── Unregistered phone → send to registration ──────────────────────────
    if not role:
        logger.info("Unknown IP %s scanned %s — redirecting to /register", ip, bracelet_id)
        return RedirectResponse(f"http://{lan}:8000/register")

    # ── Secretary → open admission form on dashboard ───────────────────────
    if role == "secretary":
        existing = PATIENT_STATE.get(bracelet_id)
        if existing:
            # Already admitted — secretary gets a ward-picker to relocate
            return HTMLResponse(_ward_picker_page(
                bid=bracelet_id,
                patient_name=existing["name"],
                current_ward=existing["current_ward"],
                lan_ip=lan,
            ))
        push_sse("scan", bracelet_id)
        return HTMLResponse(_phone_page(
            ok=True, bid=bracelet_id,
            title="📡 צמיד נסרק",
            body="הצמיד זוהה ונשלח לתחנת הקבלה.<br>ממתין לרישום על-ידי הפקידה."))

    # ── Station → move patient to this station's ward ─────────────────────
    station_ward = role
    existing = PATIENT_STATE.get(bracelet_id)
    if not existing:
        # Patient not yet admitted — push scan to secretary and show a wait page
        push_sse("scan", bracelet_id)
        return HTMLResponse(_phone_page(
            ok=True, bid=bracelet_id,
            title="⏳ ממתין לרישום",
            body="המטופל טרם נרשם במערכת.<br>הודעה נשלחה לתחנת הקבלה."))

    if existing["current_ward"] == station_ward:
        return HTMLResponse(_phone_page(
            ok=True, bid=bracelet_id,
            title="✓ כבר כאן",
            body=f"{existing['name']} כבר נמצא/ת ב{station_ward}."))

    # Move the patient
    record = do_move(bracelet_id, station_ward)
    return HTMLResponse(_phone_page(
        ok=True, bid=bracelet_id,
        title="✓ מיקום עודכן",
        body=f"{record['name']}<br>הועבר/ה ל{station_ward}"))


# ── Secretary ward-picker (used when secretary re-scans existing patient) ──
@app.get("/move/{bracelet_id}/{ward_enc}", response_class=HTMLResponse)
def move_patient(bracelet_id: str, ward_enc: str, request: Request):
    new_ward = unquote(ward_enc)
    existing = PATIENT_STATE.get(bracelet_id)
    if not existing:
        return HTMLResponse(_phone_page(ok=False, bid=bracelet_id,
            title="מטופל לא נמצא", body="הצמיד אינו רשום במערכת."))
    if new_ward not in VALID_WARDS:
        return HTMLResponse(_phone_page(ok=False, bid=bracelet_id,
            title="אגף לא תקין", body=f"'{new_ward}' אינו אגף מוכר."))
    old_ward = existing["current_ward"]
    record   = do_move(bracelet_id, new_ward)
    return HTMLResponse(_phone_page(
        ok=True, bid=bracelet_id,
        title="✓ מיקום עודכן",
        body=f"{record['name']}<br>{old_ward} → {new_ward}"))


# ── Page templates ─────────────────────────────────────────────────────────
def _phone_page(ok: bool, bid: str, title: str, body: str) -> str:
    col  = "#2ea866" if ok else "#dc2626"
    glow = "rgba(46,168,102,.12)" if ok else "rgba(220,38,38,.12)"
    icon = "📡" if ok else "✗"
    return f"""<!DOCTYPE html>
<html lang="he" dir="rtl">
<head><meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1"/>
<meta name="apple-mobile-web-app-capable" content="yes"/>
<title>Tracelet</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{min-height:100svh;background:#0b0f14;color:#e6edf3;
     font-family:-apple-system,'Heebo',sans-serif;
     display:flex;align-items:center;justify-content:center;padding:28px}}
.card{{background:#13181f;border:1.5px solid {col};border-radius:22px;
       padding:40px 28px;max-width:320px;width:100%;text-align:center;
       box-shadow:0 0 48px {glow}}}
.ring{{width:72px;height:72px;border-radius:50%;border:2.5px solid {col};
       display:flex;align-items:center;justify-content:center;
       margin:0 auto 20px;font-size:32px;box-shadow:0 0 0 12px {glow}}}
h1{{font-size:20px;font-weight:700;color:{col};margin-bottom:10px}}
p{{font-size:14px;color:#8b949e;line-height:1.6}}
.bid{{margin-top:18px;display:inline-block;padding:6px 16px;
      background:#1a2230;border:1px solid {col};border-radius:8px;
      font-family:monospace;font-size:14px;color:{col};letter-spacing:.6px}}
.foot{{margin-top:28px;font-size:11px;color:#3d444d;font-weight:600}}
</style></head>
<body><div class="card">
  <div class="ring">{icon}</div>
  <h1>{title}</h1><p>{body}</p>
  <div class="bid">{bid}</div>
  <div class="foot">Tracelet · רמב"ם</div>
</div></body></html>"""


def _info_page(title: str, body: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="he" dir="rtl">
<head><meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1"/>
<title>Tracelet</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{min-height:100svh;background:#0b0f14;color:#e6edf3;
     font-family:-apple-system,'Heebo',sans-serif;
     display:flex;align-items:center;justify-content:center;padding:28px}}
.card{{background:#13181f;border:1.5px solid #1a5c3a;border-radius:22px;
       padding:40px 28px;max-width:320px;width:100%;text-align:center;
       box-shadow:0 0 40px rgba(46,168,102,.1)}}
h1{{font-size:20px;font-weight:700;color:#4ade80;margin-bottom:12px}}
p{{font-size:14px;color:#8b949e;line-height:1.6}}
</style></head>
<body><div class="card"><h1>{title}</h1><p>{body}</p></div></body></html>"""


def _station_page(ward: str, ip: str, lan: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="he" dir="rtl">
<head><meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1"/>
<meta name="apple-mobile-web-app-capable" content="yes"/>
<title>Tracelet — {ward}</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{min-height:100svh;background:#0b0f14;color:#e6edf3;
     font-family:-apple-system,'Heebo',sans-serif;
     display:flex;flex-direction:column;align-items:center;
     justify-content:center;padding:28px;gap:20px;text-align:center}}
.ward-label{{font-size:32px;font-weight:700;color:#4ade80}}
.desc{{font-size:14px;color:#8b949e;line-height:1.6;max-width:280px}}
.badge{{padding:6px 16px;background:rgba(46,168,102,.1);
        border:1px solid #1a5c3a;border-radius:20px;
        font-size:12px;color:#4ade80;font-weight:600}}
.ip{{font-size:10px;font-family:monospace;color:#3d444d;margin-top:10px}}
.change{{margin-top:24px;font-size:12px;color:#3d444d}}
.change a{{color:#3d444d;text-decoration:underline}}
</style></head>
<body>
  <div class="badge">עמדת טרייסלט</div>
  <div class="ward-label">{ward}</div>
  <div class="desc">
    סרוק צמיד מטופל כדי להעביר אותו לאגף זה באופן מיידי.
  </div>
  <div class="ip">IP: {ip}</div>
  <div class="change">
    שינוי אגף? <a href="http://{lan}:8000/register">לחץ כאן</a>
  </div>
</body></html>"""


def _ward_picker_page(bid: str, patient_name: str,
                      current_ward: str, lan_ip: str) -> str:
    btns = ""
    for w in VALID_WARDS:
        active = " active" if w == current_ward else ""
        url    = f"http://{lan_ip}:8000/move/{bid}/{quote(w, safe='')}"
        btns  += f'<a class="ward-btn{active}" href="{url}">{w}</a>' + "\n"
    return f"""<!DOCTYPE html>
<html lang="he" dir="rtl">
<head><meta charset="UTF-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1"/>
<meta name="apple-mobile-web-app-capable" content="yes"/>
<title>Tracelet — העברה</title>
<style>
*{{box-sizing:border-box;margin:0;padding:0}}
body{{min-height:100svh;background:#0b0f14;color:#e6edf3;
     font-family:-apple-system,'Heebo',sans-serif;
     display:flex;flex-direction:column;align-items:center;padding:24px 20px}}
.top{{width:100%;max-width:360px;background:#13181f;
      border:1px solid rgba(255,255,255,.08);border-radius:16px;
      padding:18px 20px;margin-bottom:16px;text-align:center}}
.lbl{{font-size:10px;font-weight:600;color:#3d444d;letter-spacing:.8px;
      text-transform:uppercase;margin-bottom:6px}}
.pname{{font-size:18px;font-weight:700}}
.cur{{font-size:12px;color:#8b949e;margin-top:4px}}
.cur span{{color:#fbbf24;font-weight:600}}
.grid{{width:100%;max-width:360px;display:grid;
       grid-template-columns:1fr 1fr;gap:10px}}
a.ward-btn{{display:flex;align-items:center;justify-content:center;
            padding:14px 8px;border-radius:12px;background:#13181f;
            border:1.5px solid rgba(255,255,255,.08);color:#8b949e;
            font-size:13px;font-weight:600;text-decoration:none;
            text-align:center;line-height:1.3}}
a.ward-btn:active{{background:rgba(46,168,102,.15);border-color:#1a5c3a;color:#4ade80}}
a.ward-btn.active{{background:rgba(251,191,36,.08);border-color:#78420a;
                   color:#fbbf24;pointer-events:none}}
.bid{{margin-top:14px;font-family:monospace;font-size:11px;color:#3d444d}}
</style></head>
<body>
  <div class="top">
    <div class="lbl">העברת מטופל</div>
    <div class="pname">{patient_name}</div>
    <div class="cur">נמצא כעת: <span>{current_ward}</span></div>
  </div>
  <div class="grid">{btns}</div>
  <div class="bid">{bid}</div>
</body></html>"""


# ── RFID event ingest (from admission modal POST) ──────────────────────────
class RFIDEvent(BaseModel):
    bracelet_id:  str
    reader_id:    str
    patient_id:   Optional[str] = None
    patient_name: Optional[str] = None
    timestamp:    Optional[float] = None

@app.post("/event")
def post_event(ev: RFIDEvent):
    from fastapi import HTTPException
    ward = READER_TO_WARD.get(ev.reader_id)
    if not ward:
        raise HTTPException(422, f"Unknown reader_id '{ev.reader_id}'")
    ts    = ev.timestamp or time.time()
    alert = detect_ugly(ev.bracelet_id, ward, ts)
    if alert: GBU_ALERTS.append(alert)
    existing = PATIENT_STATE.get(ev.bracelet_id, {})
    record = {
        "id":           ev.patient_id   or existing.get("id",   ev.bracelet_id),
        "name":         ev.patient_name or existing.get("name", "Anonymous"),
        "bracelet_id":  ev.bracelet_id,
        "current_ward": ward,
        "timestamp":    ts,
        "status":       "anomaly" if alert else "active",
    }
    PATIENT_STATE[ev.bracelet_id] = record
    RECENT_EVENTS[ev.bracelet_id] = {"ward": ward, "timestamp": ts}
    logger.info("📍 %s → %s", record["name"], ward)
    return {"status": "ok", "patient": record,
            "gbu_alert": GBU_ALERTS[-1] if alert else None}

@app.get("/ward-occupancy")
def ward_occupancy():
    c: Dict[str, int] = defaultdict(int)
    for p in PATIENT_STATE.values(): c[p["current_ward"]] += 1
    return {w: c.get(w, 0) for w in VALID_WARDS}

@app.get("/patients")
def get_patients():
    return sorted(PATIENT_STATE.values(),
                  key=lambda p: p["timestamp"], reverse=True)

# ── Admin endpoints ────────────────────────────────────────────────────────
@app.get("/admin/roles")
def admin_roles():
    return {
        "secretary_ip": SECRETARY_IP,
        "roles": ROLES,
        "total_patients": len(PATIENT_STATE),
    }

@app.get("/admin/qr", response_class=HTMLResponse)
def admin_qr_sheet():
    ip    = get_lan_ip()
    cards = ""
    for bid in BRACELET_IDS:
        url  = f"http://{ip}:8000/scan/{bid}"
        b64  = make_qr_b64(url)
        cards += f"""<div class="card">
          <img src="data:image/png;base64,{b64}" alt="{bid}"/>
          <div class="bid">{bid}</div>
          <div class="url">{url}</div>
        </div>"""
    reg_url = f"http://{ip}:8000/register"
    reg_b64 = make_qr_b64(reg_url)
    return HTMLResponse(f"""<!DOCTYPE html>
<html lang="he" dir="rtl">
<head><meta charset="UTF-8"/>
<title>Tracelet QR</title>
<style>
body{{font-family:-apple-system,'Heebo',sans-serif;background:#0b0f14;
     color:#e6edf3;padding:32px;margin:0}}
h1{{font-size:18px;font-weight:700;margin-bottom:4px}}
h2{{font-size:14px;font-weight:600;color:#8b949e;margin:24px 0 10px}}
.sub{{font-size:12px;color:#3d444d;margin-bottom:20px}}
.sub code{{color:#4ade80;background:#1a2230;padding:2px 8px;border-radius:5px}}
.reg-card{{display:inline-flex;flex-direction:column;align-items:center;
           background:#13181f;border:1.5px solid #1a5c3a;border-radius:14px;
           padding:18px;margin-bottom:24px}}
.reg-card img{{width:130px;height:130px;border-radius:8px}}
.reg-label{{font-size:12px;font-weight:700;color:#4ade80;margin-top:8px}}
.grid{{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:14px}}
.card{{background:#13181f;border:1px solid rgba(255,255,255,.07);
       border-radius:14px;padding:16px;text-align:center}}
.card img{{width:140px;height:140px;border-radius:8px;border:2px solid #1a5c3a}}
.bid{{font-family:monospace;font-size:13px;color:#4ade80;margin-top:8px;font-weight:700}}
.url{{font-size:9px;color:#3d444d;margin-top:4px;word-break:break-all;direction:ltr}}
@media print{{body{{background:white;color:black;padding:10px}}
  .card{{border:1px solid #ddd;break-inside:avoid}}
  .bid{{color:#007a3d}}.url{{color:#aaa}}
}}
</style></head>
<body>
<h1>Tracelet — דף QR לדמו</h1>
<div class="sub">לוח קבלה: <code>http://{ip}:8000/</code></div>

<h2>📱 הרשמת עמדות — סרוק כדי לרשום טלפון כעמדה</h2>
<div class="reg-card">
  <img src="data:image/png;base64,{reg_b64}" alt="register"/>
  <div class="reg-label">http://{ip}:8000/register</div>
</div>

<h2>🔵 צמידי מטופלים</h2>
<div class="grid">{cards}</div>
</body></html>""")

@app.get("/health")
def health():
    return {"status": "healthy", "lan_ip": get_lan_ip(),
            "sse_clients": len(_SSE_QUEUES),
            "secretary": SECRETARY_IP, "stations": len(ROLES)}

# ── Boot ───────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    ip = get_lan_ip()
    logger.info("=" * 60)
    logger.info("  Tracelet Demo Server v3")
    logger.info("  Dashboard  : http://%s:8000/", ip)
    logger.info("  Register   : http://%s:8000/register", ip)
    logger.info("  QR Sheet   : http://%s:8000/admin/qr", ip)
    logger.info("  Roles      : http://%s:8000/admin/roles", ip)
    logger.info("=" * 60)
    uvicorn.run("secretary_app:app", host="0.0.0.0", port=8000, reload=True)
