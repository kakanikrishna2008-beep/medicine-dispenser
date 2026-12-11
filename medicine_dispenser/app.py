"""
Smart Medicine Dispenser - Flask backend

Serves the web dashboard, the dashboard JSON API (/api/...) and the ESP32 API
(/api/device/...). Data lives in SQLite. Telegram alerts and Gemini prescription
scanning are optional and configured with environment variables.
"""
import base64
import hmac
import json
import os
import re
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta

from flask import Flask, g, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("DB_PATH", os.path.join(BASE_DIR, "dispenser.db"))
DEVICE_KEY = os.environ.get("DEVICE_KEY", "change-me-device-key")
TELEGRAM_TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
PATIENT_CHAT = os.environ.get("TELEGRAM_CHAT_ID", "")
CAREGIVER_CHAT = os.environ.get("CAREGIVER_CHAT_ID", "") or PATIENT_CHAT
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")
LOW_STOCK = int(os.environ.get("LOW_STOCK", "3"))
ONLINE_SECONDS = 180

TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

FREQ_TIMES = {
    "OD": ["08:00"], "QD": ["08:00"], "HS": ["21:00"],
    "BD": ["08:00", "20:00"], "BID": ["08:00", "20:00"],
    "TDS": ["08:00", "14:00", "20:00"], "TID": ["08:00", "14:00", "20:00"],
    "QID": ["08:00", "12:00", "16:00", "20:00"],
}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 8 * 1024 * 1024
app.json.sort_keys = False

SCHEMA = """
CREATE TABLE IF NOT EXISTS slots(
    slot INTEGER PRIMARY KEY CHECK(slot BETWEEN 1 AND 6),
    medicine TEXT NOT NULL,
    stock INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS doses(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    slot INTEGER NOT NULL REFERENCES slots(slot) ON DELETE CASCADE,
    time TEXT NOT NULL,
    UNIQUE(slot, time)
);
CREATE TABLE IF NOT EXISTS logs(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    dose_id INTEGER NOT NULL,
    slot INTEGER NOT NULL,
    medicine TEXT NOT NULL,
    sched_time TEXT NOT NULL,
    status TEXT NOT NULL,
    via TEXT,
    event_time TEXT,
    created TEXT NOT NULL,
    UNIQUE(day, dose_id, status)
);
CREATE TABLE IF NOT EXISTS alerts(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created TEXT NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    sent INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


def connect():
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    return con


def init_db():
    con = connect()
    con.executescript(SCHEMA)
    con.commit()
    con.close()


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    con = g.pop("db", None)
    if con is not None:
        con.close()


class ApiError(Exception):
    def __init__(self, message, status=400, **extra):
        super().__init__(message)
        self.message = message
        self.status = status
        self.extra = extra


@app.errorhandler(ApiError)
def handle_api_error(e):
    return jsonify(error=e.message, **e.extra), e.status


@app.errorhandler(HTTPException)
def handle_http_error(e):
    if request.path.startswith("/api/"):
        msg = {413: "File too large (max 8 MB)"}.get(e.code, e.description)
        return jsonify(error=msg), e.code
    return e


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today():
    return datetime.now().strftime("%Y-%m-%d")


def get_meta(db, key, default=None):
    row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(db, key, value):
    db.execute(
        "INSERT INTO meta(key,value) VALUES(?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


def bump_version(db):
    set_meta(db, "schedule_version", int(get_meta(db, "schedule_version", 0)) + 1)


def norm_time(v):
    v = str(v or "").strip()
    if re.match(r"^\d:\d\d$", v):
        v = "0" + v
    return v if TIME_RE.match(v) else None


# --------------------------------------------------------------------------
# Telegram
# --------------------------------------------------------------------------
def send_telegram(chat_id, text):
    if not TELEGRAM_TOKEN or not chat_id:
        return False
    url = "https://api.telegram.org/bot%s/sendMessage" % TELEGRAM_TOKEN
    body = json.dumps({"chat_id": chat_id, "text": text}).encode()
    req = urllib.request.Request(url, body, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return r.status == 200
    except Exception:
        print("Telegram send failed")
        return False


def _send_all(pending):
    for alert_id, chat, text in pending:
        if send_telegram(chat, text):
            con = connect()
            con.execute("UPDATE alerts SET sent=1 WHERE id=?", (alert_id,))
            con.commit()
            con.close()


def add_alert(db, kind, text, chat):
    cur = db.execute(
        "INSERT INTO alerts(created,kind,text) VALUES(?,?,?)", (now_str(), kind, text)
    )
    g.setdefault("pending", []).append((cur.lastrowid, chat, text))


def flush_alerts():
    pending = g.pop("pending", [])
    if pending and TELEGRAM_TOKEN:
        threading.Thread(target=_send_all, args=(pending,), daemon=True).start()


# --------------------------------------------------------------------------
# Schedule helpers
# --------------------------------------------------------------------------
def apply_item(db, item, overwrite=False):
    """Insert or update one medicine and its dose times. Does not commit."""
    if not isinstance(item, dict):
        raise ApiError("Each item must be an object")
    name = str(item.get("medicine", "")).strip()
    if not 1 <= len(name) <= 60:
        raise ApiError("Medicine name must be 1 to 60 characters")
    try:
        slot = int(item.get("slot"))
    except (TypeError, ValueError):
        raise ApiError("Slot must be a number from 1 to 6")
    if not 1 <= slot <= 6:
        raise ApiError("Slot must be a number from 1 to 6")

    times = item.get("times")
    if times is None:
        times = [item.get("time")]
    if not isinstance(times, list):
        raise ApiError("times must be a list like [\"08:00\", \"20:00\"]")
    clean = []
    for t in times:
        nt = norm_time(t)
        if not nt:
            raise ApiError("Invalid time: %s (use HH:MM, 24-hour)" % t)
        if nt not in clean:
            clean.append(nt)
    if not clean:
        raise ApiError("Add at least one dose time")

    stock = item.get("stock")
    if stock is not None:
        try:
            stock = int(stock)
        except (TypeError, ValueError):
            raise ApiError("Stock must be a whole number")
        if not 0 <= stock <= 999:
            raise ApiError("Stock must be between 0 and 999")

    row = db.execute("SELECT * FROM slots WHERE slot=?", (slot,)).fetchone()
    if row and row["medicine"].lower() != name.lower():
        if not overwrite:
            raise ApiError(
                "Slot %d already holds %s" % (slot, row["medicine"]),
                409, conflict=True, current=row["medicine"], slot=slot,
            )
        db.execute("DELETE FROM slots WHERE slot=?", (slot,))
        row = None
    if row is None:
        if stock is None:
            raise ApiError("Stock quantity is required for a new slot")
        db.execute(
            "INSERT INTO slots(slot,medicine,stock) VALUES(?,?,?)", (slot, name, stock)
        )
    else:
        db.execute("UPDATE slots SET medicine=? WHERE slot=?", (name, slot))
        if stock is not None:
            db.execute("UPDATE slots SET stock=? WHERE slot=?", (stock, slot))
    for t in clean:
        db.execute("INSERT OR IGNORE INTO doses(slot,time) VALUES(?,?)", (slot, t))
    bump_version(db)
    return slot, clean


def slot_state(medicine, doses):
    if not medicine:
        return "empty"
    statuses = [d["status"] for d in doses]
    if "due" in statuses:
        return "due"
    if "missed" in statuses:
        return "missed"
    if statuses and all(s == "taken" for s in statuses):
        return "taken"
    return "scheduled"


def build_status(db):
    day = today()
    slot_rows = {r["slot"]: r for r in db.execute("SELECT * FROM slots")}
    dose_rows = db.execute("SELECT * FROM doses ORDER BY time, slot").fetchall()

    latest = {}
    for r in db.execute("SELECT dose_id,status FROM logs WHERE day=? ORDER BY id", (day,)):
        latest[r["dose_id"]] = r["status"]

    slots = []
    candidates = []
    for n in range(1, 7):
        row = slot_rows.get(n)
        doses = [
            {"id": d["id"], "time": d["time"], "status": latest.get(d["id"], "scheduled")}
            for d in dose_rows if d["slot"] == n
        ]
        med = row["medicine"] if row else None
        stock = row["stock"] if row else 0
        slots.append({
            "slot": n, "medicine": med, "stock": stock,
            "low": bool(row) and stock <= LOW_STOCK,
            "state": slot_state(med, doses), "doses": doses,
        })
        for d in doses:
            candidates.append((d["time"], n, med, d["status"]))

    nowhm = datetime.now().strftime("%H:%M")
    upcoming = sorted(c for c in candidates if c[0] > nowhm and c[3] == "scheduled")
    nxt = None
    if upcoming:
        c = upcoming[0]
        nxt = {"time": c[0], "slot": c[1], "medicine": c[2], "tomorrow": False}
    elif candidates:
        c = min(candidates)
        nxt = {"time": c[0], "slot": c[1], "medicine": c[2], "tomorrow": True}

    since = (datetime.now() - timedelta(days=6)).strftime("%Y-%m-%d")
    final = {}
    for r in db.execute("SELECT day,dose_id,status FROM logs WHERE day>=? ORDER BY id", (since,)):
        final[(r["day"], r["dose_id"])] = r["status"]
    taken = sum(1 for s in final.values() if s == "taken")
    missed = sum(1 for s in final.values() if s == "missed")
    percent = round(100 * taken / (taken + missed)) if taken + missed else None

    seen = get_meta(db, "device_last_seen")
    age = int(time.time() - float(seen)) if seen else None

    alerts = [dict(r) for r in db.execute(
        "SELECT id,created,kind,text,sent FROM alerts ORDER BY id DESC LIMIT 8")]

    return {
        "server_time": now_str(),
        "device": {"online": age is not None and age <= ONLINE_SECONDS, "last_seen_age_s": age},
        "slots": slots,
        "next": nxt,
        "adherence": {"percent": percent, "taken": taken, "missed": missed, "days": 7},
        "alerts": alerts,
        "config": {"telegram": bool(TELEGRAM_TOKEN and PATIENT_CHAT), "gemini": bool(GEMINI_KEY)},
    }


# --------------------------------------------------------------------------
# Pages and dashboard API
# --------------------------------------------------------------------------
@app.get("/")
def index():
    return render_template("index.html")


@app.get("/api/status")
def api_status():
    return jsonify(build_status(get_db()))


@app.get("/api/schedule")
def api_schedule():
    rows = get_db().execute(
        "SELECT d.id, d.slot, s.medicine, s.stock, d.time FROM doses d "
        "JOIN slots s ON s.slot=d.slot ORDER BY d.time, d.slot"
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/schedule")
def api_schedule_add():
    db = get_db()
    body = request.get_json(silent=True) or {}
    slot, times = apply_item(db, body, bool(body.get("overwrite")))
    db.commit()
    return jsonify(ok=True, slot=slot, times=times), 201


@app.post("/api/schedule/bulk")
def api_schedule_bulk():
    db = get_db()
    body = request.get_json(silent=True) or {}
    items = body.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= 12:
        raise ApiError("Send between 1 and 12 items")
    saved = []
    for item in items:
        slot, times = apply_item(db, item, bool(body.get("overwrite")))
        saved.append({"slot": slot, "times": times})
    db.commit()
    return jsonify(ok=True, saved=saved), 201


@app.delete("/api/schedule/<int:dose_id>")
def api_dose_delete(dose_id):
    db = get_db()
    cur = db.execute("DELETE FROM doses WHERE id=?", (dose_id,))
    if cur.rowcount == 0:
        raise ApiError("Dose not found", 404)
    bump_version(db)
    db.commit()
    return jsonify(ok=True)


@app.put("/api/slot/<int:slot>")
def api_slot_update(slot):
    db = get_db()
    body = request.get_json(silent=True) or {}
    row = db.execute("SELECT * FROM slots WHERE slot=?", (slot,)).fetchone()
    if not row:
        raise ApiError("Slot is empty", 404)
    if "stock" in body:
        try:
            stock = int(body["stock"])
        except (TypeError, ValueError):
            raise ApiError("Stock must be a whole number")
        if not 0 <= stock <= 999:
            raise ApiError("Stock must be between 0 and 999")
        db.execute("UPDATE slots SET stock=? WHERE slot=?", (stock, slot))
    if "medicine" in body:
        name = str(body["medicine"]).strip()
        if not 1 <= len(name) <= 60:
            raise ApiError("Medicine name must be 1 to 60 characters")
        db.execute("UPDATE slots SET medicine=? WHERE slot=?", (name, slot))
        bump_version(db)
    db.commit()
    return jsonify(ok=True)


@app.delete("/api/slot/<int:slot>")
def api_slot_delete(slot):
    db = get_db()
    cur = db.execute("DELETE FROM slots WHERE slot=?", (slot,))
    if cur.rowcount == 0:
        raise ApiError("Slot is empty", 404)
    bump_version(db)
    db.commit()
    return jsonify(ok=True)


@app.get("/api/logs")
def api_logs():
    try:
        limit = max(1, min(200, int(request.args.get("limit", 50))))
    except ValueError:
        limit = 50
    rows = get_db().execute(
        "SELECT id,day,slot,medicine,sched_time,status,via,event_time,created "
        "FROM logs ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.post("/api/demo/seed")
def api_demo_seed():
    db = get_db()
    if db.execute("SELECT COUNT(*) c FROM slots").fetchone()["c"]:
        raise ApiError("Slots are not empty, so demo data was not added", 409)
    for item in (
        {"medicine": "Paracetamol 500mg", "slot": 1, "times": ["08:00", "20:00"], "stock": 10},
        {"medicine": "Amoxicillin 250mg", "slot": 2, "times": ["14:00"], "stock": 8},
        {"medicine": "Cetirizine 10mg", "slot": 3, "times": ["21:00"], "stock": 6},
    ):
        apply_item(db, item)
    db.commit()
    return jsonify(ok=True), 201


# --------------------------------------------------------------------------
# Prescription scan (Gemini Vision)
# --------------------------------------------------------------------------
SCAN_PROMPT = (
    "You read medical prescriptions. Extract every medicine you can read clearly. "
    "Return only JSON: {\"medicines\":[{\"name\":string,\"dose\":string or null,"
    "\"frequency\":string or null (copy as written, e.g. OD, BD, TDS, QID, 1-0-1),"
    "\"times\":[\"HH:MM\"] (24-hour, only if clock times are written, else empty),"
    "\"notes\":string or null (e.g. after food, for 5 days)}]}. "
    "Skip anything you cannot read. Do not guess and do not give medical advice."
)


def times_from_frequency(freq):
    if not freq:
        return []
    f = re.sub(r"[\s.]", "", str(freq)).upper()
    if f in FREQ_TIMES:
        return FREQ_TIMES[f]
    m = re.match(r"^(\d)-(\d)-(\d)$", f)
    if m:
        slots = ["08:00", "14:00", "20:00"]
        return [t for t, n in zip(slots, m.groups()) if int(n) > 0]
    return []


def gemini_extract(image_bytes, mime):
    payload = {
        "contents": [{"parts": [
            {"text": SCAN_PROMPT},
            {"inline_data": {"mime_type": mime, "data": base64.b64encode(image_bytes).decode()}},
        ]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0},
    }
    url = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent" % GEMINI_MODEL
    req = urllib.request.Request(
        url, json.dumps(payload).encode(),
        {"Content-Type": "application/json", "x-goog-api-key": GEMINI_KEY},
    )
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        raise ApiError("Gemini request failed (HTTP %d)" % e.code, 502)
    except Exception:
        raise ApiError("Could not reach Gemini. Check the internet connection.", 502)
    try:
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        return json.loads(text)["medicines"]
    except (KeyError, IndexError, ValueError, TypeError):
        raise ApiError("Could not read the AI response. Try a clearer photo or add medicines manually.", 502)


@app.post("/api/scan")
def api_scan():
    if not GEMINI_KEY:
        raise ApiError("Gemini API key is not set. Set GEMINI_API_KEY, or add medicines manually.", 503)
    f = request.files.get("image")
    if not f:
        raise ApiError("Attach a prescription photo in the 'image' field")
    if f.mimetype not in ("image/jpeg", "image/png", "image/webp"):
        raise ApiError("Use a JPEG, PNG or WebP image")
    data = f.read()
    if not data:
        raise ApiError("The image is empty")

    meds = gemini_extract(data, f.mimetype)
    db = get_db()
    used = {r["slot"] for r in db.execute("SELECT slot FROM slots")}
    free = [n for n in range(1, 7) if n not in used]
    items = []
    for m in (meds if isinstance(meds, list) else [])[:12]:
        if not isinstance(m, dict) or not str(m.get("name") or "").strip():
            continue
        times = [t for t in (norm_time(x) for x in (m.get("times") or [])) if t]
        source = "written" if times else "unknown"
        if not times:
            times = times_from_frequency(m.get("frequency"))
            source = "from frequency" if times else "unknown"
        name = str(m["name"]).strip()
        if m.get("dose"):
            name += " " + str(m["dose"]).strip()
        items.append({
            "medicine": name[:60],
            "frequency": m.get("frequency"),
            "times": times,
            "times_source": source,
            "notes": m.get("notes"),
            "suggested_slot": free.pop(0) if free else None,
        })
    return jsonify(
        items=items,
        warning="AI can misread handwriting. Check every row against the original prescription before saving.",
    )


# --------------------------------------------------------------------------
# ESP32 API (all routes need the device key)
# --------------------------------------------------------------------------
def require_device():
    key = request.headers.get("X-API-Key") or request.args.get("key") or ""
    if not hmac.compare_digest(key.encode(), DEVICE_KEY.encode()):
        raise ApiError("Invalid or missing device key", 401)
    db = get_db()
    set_meta(db, "device_last_seen", time.time())
    db.commit()
    return db


@app.get("/api/device/schedule")
def device_schedule():
    db = require_device()
    version = int(get_meta(db, "schedule_version", 0))
    base = {"version": version, "server_time": now_str(), "epoch": int(time.time())}
    if request.args.get("version") == str(version):
        return jsonify(changed=False, **base)
    rows = db.execute(
        "SELECT d.id, d.slot, d.time, s.medicine AS name FROM doses d "
        "JOIN slots s ON s.slot=d.slot ORDER BY d.time, d.slot"
    ).fetchall()
    return jsonify(changed=True, count=len(rows), doses=[dict(r) for r in rows], **base)


@app.post("/api/device/event")
def device_event():
    db = require_device()
    body = request.get_json(silent=True) or {}

    status = body.get("status")
    if status not in ("due", "taken", "missed"):
        raise ApiError("status must be due, taken or missed")
    try:
        dose_id = int(body.get("dose_id"))
    except (TypeError, ValueError):
        raise ApiError("dose_id must be a number")
    via = str(body.get("via") or "")[:12] or None
    event_time = norm_time(body.get("time")) or datetime.now().strftime("%H:%M")
    day = body.get("date") if DATE_RE.match(str(body.get("date") or "")) else today()

    dose = db.execute(
        "SELECT d.id, d.slot, d.time, s.medicine, s.stock FROM doses d "
        "JOIN slots s ON s.slot=d.slot WHERE d.id=?", (dose_id,)
    ).fetchone()
    if not dose:
        raise ApiError("Unknown dose_id. Fetch the schedule again.", 404, resync=True)

    existing = {r["status"] for r in db.execute(
        "SELECT status FROM logs WHERE day=? AND dose_id=?", (day, dose_id))}
    stale = (
        (status == "due" and existing & {"taken", "missed"})
        or (status == "missed" and "taken" in existing)
    )
    cur = None
    if not stale:
        cur = db.execute(
            "INSERT OR IGNORE INTO logs(day,dose_id,slot,medicine,sched_time,status,via,event_time,created) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            (day, dose_id, dose["slot"], dose["medicine"], dose["time"], status, via, event_time, now_str()),
        )
    inserted = bool(cur and cur.rowcount == 1)
    stock = dose["stock"]

    if inserted:
        med, slot = dose["medicine"], dose["slot"]
        if status == "due":
            add_alert(db, "due", "Time to take %s (Slot %d) - %s" % (med, slot, dose["time"]), PATIENT_CHAT)
        elif status == "taken":
            stock = max(0, stock - 1)
            db.execute("UPDATE slots SET stock=? WHERE slot=?", (stock, slot))
            add_alert(db, "taken", "%s taken at %s" % (med, event_time), CAREGIVER_CHAT)
            if stock <= LOW_STOCK:
                add_alert(db, "low_stock",
                          "Low stock: %s has %d left in slot %d. Please refill." % (med, stock, slot),
                          CAREGIVER_CHAT)
        else:
            add_alert(db, "missed",
                      "MISSED DOSE: %s (Slot %d) at %s was not taken. Please check on the patient."
                      % (med, slot, dose["time"]), CAREGIVER_CHAT)
    db.commit()
    flush_alerts()
    return jsonify(ok=True, duplicate=not inserted, stock=stock)


init_db()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
