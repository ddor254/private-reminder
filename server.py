"""
Hebrew voice -> WhatsApp reminder server (multi-user: Dor + Shimrit).

Pipeline:
  browser mic (webm) -> Whisper (he) -> GPT-4o-mini (extract text + datetime + user)
  -> SQLite + APScheduler -> Web Push or WhatsApp (via local whatsapp-web.js bridge).
"""
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import time as _time
import urllib.request
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.background import BackgroundScheduler
from dotenv import load_dotenv
from flask import (
    Flask, jsonify, redirect, render_template, request, session, url_for,
)
from openai import OpenAI

load_dotenv()

# -------- Config --------
TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Jerusalem"))
OPENAI_API_KEY = os.environ["OPENAI_API_KEY"]

# Local WhatsApp Web bridge (whatsapp-web.js). The 'whatsapp' and 'voice_note'
# channels route through this. Default: localhost:3000.
WA_BRIDGE_URL = (os.getenv("WA_BRIDGE_URL") or "http://127.0.0.1:3000").rstrip("/")

# Prefix prepended to every outgoing reminder message.
REMINDER_PREFIX = os.getenv("REMINDER_PREFIX", "🔔 תזכורת: ")

# Daily digest time (24h "HH:MM"). Default 08:00. Set DIGEST_TIME='' to disable.
DIGEST_TIME = (os.getenv("DIGEST_TIME") or "08:00").strip()

CHANNELS = ("whatsapp", "voice_note", "push")
DEFAULT_CHANNEL = "push"

# Subject contact for VAPID. Push services require a non-empty mailto: or URL
# so they have someone to reach out to about misuse.
# `os.getenv(..., default)` only returns the default when the var is UNSET —
# an empty `VAPID_SUBJECT=` in .env returns "", which then trips py_vapid.
# Using `or default` to coerce empty strings to the fallback as well.
VAPID_SUBJECT = (os.getenv("VAPID_SUBJECT") or "").strip() or "mailto:reminder@local"
print(f"[vapid] subject = {VAPID_SUBJECT!r}", flush=True)

# Per-user phone numbers (E.164 with leading +).
# Reads PHONE_<NAME> first, falls back to legacy TWILIO_TO_<NAME>. Strips any
# leading "whatsapp:" prefix that came from older Twilio-era config.
USERS: dict[str, str] = {}
for key, env_new, env_old in [
    ("Dor", "PHONE_DOR", "TWILIO_TO_DOR"),
    ("Shimrit", "PHONE_SHIMRIT", "TWILIO_TO_SHIMRIT"),
]:
    val = os.getenv(env_new) or os.getenv(env_old)
    if val:
        if val.startswith("whatsapp:"):
            val = val[len("whatsapp:"):]
        USERS[key] = val
if not USERS:
    raise RuntimeError(
        "No user phone numbers configured. Set PHONE_DOR and/or PHONE_SHIMRIT in .env"
    )

DEFAULT_USER = "Dor" if "Dor" in USERS else next(iter(USERS))

BASE_DIR = Path(__file__).parent.resolve()
DB_PATH = BASE_DIR / "reminders.db"
TMP_DIR = BASE_DIR / "tmp"
AUDIO_DIR = BASE_DIR / "static" / "audio"
AUDIO_DIR.mkdir(parents=True, exist_ok=True)

# -------- VAPID keypair for Web Push --------
# Auto-generate on first run; persist to .vapid_keys.json so they survive restarts.
VAPID_KEYS_FILE = BASE_DIR / ".vapid_keys.json"


def _generate_vapid_keys() -> dict:
    """Make a fresh ECDH-P256 keypair in the format py_vapid / pywebpush expects:
       - private key:  SEC1 PEM ('-----BEGIN EC PRIVATE KEY-----')
       - public key:   raw 65-byte uncompressed point, URL-safe base64, no padding."""
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization
    import base64

    priv = ec.generate_private_key(ec.SECP256R1())
    pub_numbers = priv.public_key().public_numbers()
    raw_pub = b"\x04" + pub_numbers.x.to_bytes(32, "big") + pub_numbers.y.to_bytes(32, "big")
    pub_b64 = base64.urlsafe_b64encode(raw_pub).rstrip(b"=").decode()

    priv_pem = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        # SEC1 (TraditionalOpenSSL for EC) is what py_vapid loads. PKCS8 trips
        # ASN.1 parsing in some versions.
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    return {"public_key": pub_b64, "private_pem": priv_pem}


def _load_or_generate_vapid_keys() -> dict:
    if VAPID_KEYS_FILE.exists():
        try:
            keys = json.loads(VAPID_KEYS_FILE.read_text())
            pem = keys.get("private_pem", "")
            # Old PKCS8 format -> regenerate. py_vapid wants the EC PRIVATE KEY form.
            if "BEGIN EC PRIVATE KEY" not in pem:
                print("[vapid] old PKCS8 keyfile detected, regenerating in SEC1 format", flush=True)
            else:
                return keys
        except Exception as e:
            print(f"[vapid] keyfile unreadable, regenerating: {e}", flush=True)

    keys = _generate_vapid_keys()
    VAPID_KEYS_FILE.write_text(json.dumps(keys))
    try:
        VAPID_KEYS_FILE.chmod(0o600)
    except OSError:
        pass
    print("[vapid] generated new VAPID keypair (saved to .vapid_keys.json)", flush=True)
    return keys


_VAPID = _load_or_generate_vapid_keys()
VAPID_PUBLIC_KEY = _VAPID["public_key"]
VAPID_PRIVATE_PEM = _VAPID["private_pem"]

# pywebpush's `vapid_private_key` argument is fussy about string-vs-bytes
# detection. The most robust input form is a real file path. Write the PEM to
# disk once and reuse on every send.
VAPID_PRIVATE_PEM_FILE = BASE_DIR / ".vapid_private.pem"
VAPID_PRIVATE_PEM_FILE.write_text(VAPID_PRIVATE_PEM)
try:
    VAPID_PRIVATE_PEM_FILE.chmod(0o600)
except OSError:
    pass

# Fail-fast sanity check: load the PEM right now so any format issue surfaces
# at startup instead of on the first push attempt.
try:
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    _key = load_pem_private_key(VAPID_PRIVATE_PEM.encode(), password=None)
    print(f"[vapid] private key loads cleanly ({type(_key).__name__})", flush=True)
except Exception as e:
    print(f"[vapid] ⚠️ private key fails to load: {e}", flush=True)
    print(f"[vapid] regenerating now…", flush=True)
    _VAPID = _generate_vapid_keys()
    VAPID_KEYS_FILE.write_text(json.dumps(_VAPID))
    VAPID_PUBLIC_KEY = _VAPID["public_key"]
    VAPID_PRIVATE_PEM = _VAPID["private_pem"]
    VAPID_PRIVATE_PEM_FILE.write_text(VAPID_PRIVATE_PEM)
    print(f"[vapid] regenerated. ⚠️ all existing browser subscriptions are now invalid; "
          f"users must re-allow notifications.", flush=True)


# -------- Helpers: ngrok URL detection + Hebrew TTS --------
_NGROK_CACHE: dict = {"url": None, "ts": 0.0}


def detect_public_base_url() -> str | None:
    """Return PUBLIC_BASE_URL if set, otherwise query the local ngrok agent.
    Result is cached for 30 seconds to avoid hammering ngrok's local API."""
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL.rstrip("/")
    now = _time.time()
    if _NGROK_CACHE["url"] and now - _NGROK_CACHE["ts"] < 30:
        return _NGROK_CACHE["url"]
    try:
        with urllib.request.urlopen("http://localhost:4040/api/tunnels", timeout=2) as r:
            data = json.loads(r.read().decode())
            for t in data.get("tunnels", []):
                pu = t.get("public_url", "")
                if pu.startswith("https://"):
                    _NGROK_CACHE.update({"url": pu, "ts": now})
                    return pu
    except Exception as e:
        print(f"[ngrok] auto-detect failed: {e}", flush=True)
    return None


def synth_hebrew(text: str, out_path: Path) -> bool:
    """Generate a Hebrew TTS audio file at out_path (.m4a). Returns True on success.
    Tries macOS `say -v Carmit` first; falls back to edge-tts if installed."""
    # Strategy 1: macOS say with Carmit voice.
    if shutil.which("say") and shutil.which("afconvert"):
        aiff = out_path.with_suffix(".aiff")
        try:
            r = subprocess.run(
                ["say", "-v", "Carmit", "-o", str(aiff), text],
                capture_output=True, timeout=30,
            )
            if r.returncode == 0 and aiff.exists() and aiff.stat().st_size > 0:
                subprocess.run(
                    ["afconvert", str(aiff), str(out_path), "-f", "m4af", "-d", "aac"],
                    check=True, timeout=30,
                )
                aiff.unlink(missing_ok=True)
                print(f"[tts] generated via macOS say (Carmit) -> {out_path.name}", flush=True)
                return True
            else:
                err = (r.stderr or b"").decode(errors="replace")[:200]
                print(f"[tts] say returned {r.returncode}: {err}", flush=True)
        except Exception as e:
            print(f"[tts] say failed: {e}", flush=True)

    # Strategy 2: edge-tts (cloud-based, free, very natural Hebrew).
    try:
        import asyncio
        import edge_tts
        async def _gen():
            comm = edge_tts.Communicate(text, "he-IL-HilaNeural")
            await comm.save(str(out_path))
        asyncio.run(_gen())
        print(f"[tts] generated via edge-tts (Hila) -> {out_path.name}", flush=True)
        return True
    except ImportError:
        print("[tts] edge-tts not installed (pip install edge-tts) — voice notes won't work", flush=True)
    except Exception as e:
        print(f"[tts] edge-tts failed: {e}", flush=True)
    return False


def cleanup_old_audio(max_age_hours: int = 24) -> None:
    cutoff = _time.time() - max_age_hours * 3600
    for f in AUDIO_DIR.glob("*"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


TMP_DIR.mkdir(exist_ok=True)

openai_client = OpenAI(api_key=OPENAI_API_KEY)

# -------- SQLite history table (separate from APScheduler's tables) --------
def db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with db() as c:
        c.execute("""
            CREATE TABLE IF NOT EXISTS reminders (
                id            TEXT PRIMARY KEY,
                user          TEXT NOT NULL,
                text          TEXT NOT NULL,
                when_iso      TEXT,
                created_at    TEXT NOT NULL,
                sent_at       TEXT,
                status        TEXT NOT NULL,
                sid           TEXT,
                error         TEXT,
                transcription TEXT,
                immediate     INTEGER NOT NULL DEFAULT 0
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_reminders_user ON reminders(user)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_reminders_when ON reminders(when_iso)")
        # Push subscriptions: one row per (user, browser/device).
        c.execute("""
            CREATE TABLE IF NOT EXISTS push_subscriptions (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user        TEXT NOT NULL,
                endpoint    TEXT NOT NULL UNIQUE,
                p256dh_key  TEXT NOT NULL,
                auth_key    TEXT NOT NULL,
                created_at  TEXT NOT NULL
            )
        """)
        c.execute("CREATE INDEX IF NOT EXISTS idx_push_user ON push_subscriptions(user)")
        # --- Migrations ---
        existing = {r[1] for r in c.execute("PRAGMA table_info(reminders)").fetchall()}
        if "channel" not in existing:
            c.execute(
                "ALTER TABLE reminders ADD COLUMN channel TEXT NOT NULL DEFAULT 'whatsapp'"
            )
        if "recurrence_rule" not in existing:
            # Format: NULL (one-off) | "daily" | "weekly:MO,TU,WE,TH,FR" | "monthly:15"
            c.execute(
                "ALTER TABLE reminders ADD COLUMN recurrence_rule TEXT DEFAULT NULL"
            )


init_db()


# -------- push_subscriptions helpers --------
def insert_subscription(user: str, endpoint: str, p256dh: str, auth: str) -> None:
    with db() as c:
        c.execute("""
            INSERT OR REPLACE INTO push_subscriptions
              (user, endpoint, p256dh_key, auth_key, created_at)
            VALUES (?, ?, ?, ?, ?)
        """, (user, endpoint, p256dh, auth, datetime.now(TZ).isoformat()))


def list_subscriptions_for_user(user: str) -> list[dict]:
    with db() as c:
        rows = c.execute(
            "SELECT * FROM push_subscriptions WHERE user = ?", (user,)
        ).fetchall()
    return [dict(r) for r in rows]


def delete_subscription_by_endpoint(endpoint: str) -> None:
    with db() as c:
        c.execute("DELETE FROM push_subscriptions WHERE endpoint = ?", (endpoint,))


def has_subscription(user: str) -> bool:
    with db() as c:
        row = c.execute(
            "SELECT 1 FROM push_subscriptions WHERE user = ? LIMIT 1", (user,)
        ).fetchone()
    return row is not None


def insert_reminder(row: dict) -> None:
    # Default recurrence_rule to None if caller didn't pass it.
    row.setdefault("recurrence_rule", None)
    with db() as c:
        c.execute("""
            INSERT INTO reminders
              (id, user, text, when_iso, created_at, sent_at, status, sid, error,
               transcription, immediate, channel, recurrence_rule)
            VALUES
              (:id, :user, :text, :when_iso, :created_at, :sent_at, :status, :sid, :error,
               :transcription, :immediate, :channel, :recurrence_rule)
        """, row)


def update_reminder(reminder_id: str, **fields) -> None:
    if not fields:
        return
    sets = ", ".join(f"{k} = :{k}" for k in fields)
    fields["id"] = reminder_id
    with db() as c:
        c.execute(f"UPDATE reminders SET {sets} WHERE id = :id", fields)


def delete_reminder_row(reminder_id: str) -> None:
    with db() as c:
        c.execute("DELETE FROM reminders WHERE id = ?", (reminder_id,))


def list_reminders_for_user(user: str, limit: int = 50) -> list[dict]:
    with db() as c:
        rows = c.execute("""
            SELECT * FROM reminders
            WHERE user = ?
            ORDER BY
              CASE status WHEN 'pending' THEN 0 ELSE 1 END,
              CASE WHEN status = 'pending' THEN when_iso END ASC,
              CASE WHEN status != 'pending' THEN COALESCE(sent_at, created_at) END DESC
            LIMIT ?
        """, (user, limit)).fetchall()
    return [dict(r) for r in rows]


# -------- Scheduler (persists across restarts) --------
scheduler = BackgroundScheduler(
    jobstores={"default": SQLAlchemyJobStore(url=f"sqlite:///{DB_PATH}")},
    timezone=TZ,
)
scheduler.start()


# -------- Recurrence helpers --------
WEEKDAY_MAP = {"SU": "sun", "MO": "mon", "TU": "tue", "WE": "wed",
               "TH": "thu", "FR": "fri", "SA": "sat"}


def parse_recurrence_rule(rule: str | None) -> dict | None:
    """Parse a recurrence rule string into a dict the scheduler/UI can use.
    Returns None for one-off reminders.

    Rule formats:
      • "daily"
      • "weekly:MO,TU,WE,TH,FR"  (any subset of SU MO TU WE TH FR SA)
      • "monthly:15"             (day-of-month 1..31)
    """
    if not rule:
        return None
    rule = rule.strip()
    if rule == "daily":
        return {"kind": "daily"}
    if rule.startswith("weekly:"):
        parts = rule.split(":", 1)[1].split(",")
        days = [d.strip().upper() for d in parts if d.strip()]
        days = [d for d in days if d in WEEKDAY_MAP]
        if not days:
            return None
        return {"kind": "weekly", "days": days}
    if rule.startswith("monthly:"):
        try:
            dom = int(rule.split(":", 1)[1])
            if 1 <= dom <= 31:
                return {"kind": "monthly", "day_of_month": dom}
        except ValueError:
            return None
    return None


def cron_trigger_for(rule: str, when_dt: datetime):
    """Build an APScheduler CronTrigger from a recurrence rule + the time-of-day
    encoded in `when_dt`."""
    from apscheduler.triggers.cron import CronTrigger
    parsed = parse_recurrence_rule(rule)
    if not parsed:
        raise ValueError(f"Invalid recurrence rule: {rule!r}")
    common = {"hour": when_dt.hour, "minute": when_dt.minute, "timezone": TZ}
    if parsed["kind"] == "daily":
        return CronTrigger(**common)
    if parsed["kind"] == "weekly":
        days = ",".join(WEEKDAY_MAP[d] for d in parsed["days"])
        return CronTrigger(day_of_week=days, **common)
    if parsed["kind"] == "monthly":
        return CronTrigger(day=parsed["day_of_month"], **common)
    raise ValueError(f"Unsupported recurrence: {parsed}")

app = Flask(__name__)

# -------- Auth (simple shared password) --------
APP_PASSWORD = os.getenv("APP_PASSWORD") or None
if not APP_PASSWORD:
    print("⚠️  APP_PASSWORD not set in .env — running WITHOUT authentication.", flush=True)
else:
    print(f"🔒 Password protection enabled.", flush=True)

# Persist a secret across restarts so login sessions survive `./run.sh` restarts.
SECRET_FILE = BASE_DIR / ".secret_key"
if SECRET_FILE.exists():
    app.secret_key = SECRET_FILE.read_bytes()
else:
    app.secret_key = secrets.token_bytes(32)
    SECRET_FILE.write_bytes(app.secret_key)
    try:
        SECRET_FILE.chmod(0o600)
    except OSError:
        pass
app.permanent_session_lifetime = timedelta(days=30)


_PUBLIC_PATHS = {"/login", "/logout", "/sw.js"}


@app.before_request
def _require_login():
    if not APP_PASSWORD:
        return
    p = request.path
    # Allow login, service worker, and all static assets without auth
    # (manifest + icons are fetched before/during login).
    if p in _PUBLIC_PATHS or p.startswith("/static/"):
        return
    if session.get("authed"):
        return
    # API calls get a 401 instead of an HTML redirect.
    if p.startswith("/api/"):
        return jsonify({"error": "auth required"}), 401
    return redirect(url_for("login", next=p))


@app.after_request
def _force_audio_mime(resp):
    """macOS often labels .m4a as 'audio/x-m4a' which WhatsApp silently rejects.
    Force the official 'audio/mp4' (the WhatsApp-accepted MIME for AAC audio)."""
    p = request.path
    if p.startswith("/static/audio/") and p.endswith(".m4a"):
        resp.headers["Content-Type"] = "audio/mp4"
    return resp


@app.route("/login", methods=["GET", "POST"])
def login():
    if not APP_PASSWORD:
        return redirect(url_for("index"))
    if request.method == "POST":
        if request.form.get("password", "") == APP_PASSWORD:
            session["authed"] = True
            session.permanent = True
            return redirect(request.args.get("next") or url_for("index"))
        return render_template("login.html", error="סיסמה שגויה"), 401
    return render_template("login.html", error=None)


@app.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("login"))

# Track most recent send for /api/diagnose.
LAST_SEND: dict = {}


# -------- Send + scheduled-job wrapper --------
def _bare_phone(stored: str) -> str:
    """Strip 'whatsapp:' prefix to get the bare E.164 phone number."""
    return stored.split(":", 1)[1] if stored.startswith("whatsapp:") else stored


# -------- WhatsApp bridge (whatsapp-web.js) --------
_WA_BRIDGE_CACHE: dict = {"ready": False, "ts": 0.0}


def wa_bridge_ready() -> bool:
    """Quick health check (cached for 30s) so we can route accordingly."""
    now = _time.time()
    if now - _WA_BRIDGE_CACHE["ts"] < 30:
        return _WA_BRIDGE_CACHE["ready"]
    try:
        with urllib.request.urlopen(f"{WA_BRIDGE_URL}/status", timeout=2) as r:
            data = json.loads(r.read().decode())
            ready = bool(data.get("ready"))
    except Exception:
        ready = False
    _WA_BRIDGE_CACHE.update({"ready": ready, "ts": now})
    return ready


def send_whatsapp_via_bridge(phone: str, message: str | None,
                             media_path: str | None = None) -> dict:
    """POST to the local Node bridge to send via whatsapp-web.js.
    Either `message` (text) or `media_path` (absolute path to audio/image/etc)
    must be provided. Both can be set to send media with a caption."""
    payload = {"phone": phone}
    if message:
        payload["message"] = message
    if media_path:
        payload["media_path"] = media_path
    req = urllib.request.Request(
        f"{WA_BRIDGE_URL}/send",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        err_body = e.read().decode(errors="replace")[:200]
        raise RuntimeError(f"WA bridge HTTP {e.code}: {err_body}") from None


def _full_message(message: str) -> str:
    """Apply the configured prefix to an outgoing reminder body."""
    msg = (message or "").strip()
    if REMINDER_PREFIX and not msg.startswith(REMINDER_PREFIX.strip()):
        return f"{REMINDER_PREFIX}{msg}"
    return msg


# Build VAPID JWT ourselves (skip py_vapid — its sign() has API quirks across
# 1.x versions). Only uses `cryptography`, which is already a hard dep.
def _b64url(data: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _make_vapid_jwt(private_key, claims: dict) -> str:
    """Produce a JWT signed with ES256 (the algorithm VAPID requires)."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    header = {"alg": "ES256", "typ": "JWT"}
    header_part = _b64url(json.dumps(header, separators=(",", ":")).encode())
    payload_part = _b64url(json.dumps(claims, separators=(",", ":")).encode())
    signing_input = f"{header_part}.{payload_part}".encode()
    der_sig = private_key.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    # JWT spec requires raw R||S (64 bytes for P-256), not DER.
    r, s = decode_dss_signature(der_sig)
    raw_sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return f"{header_part}.{payload_part}.{_b64url(raw_sig)}"


# Load the VAPID private key once at startup so each send doesn't re-read disk.
def _load_vapid_private_key():
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    with open(VAPID_PRIVATE_PEM_FILE, "rb") as f:
        return load_pem_private_key(f.read(), password=None)


_VAPID_PRIV_OBJ = _load_vapid_private_key()


def send_push_to_user(user: str, title: str, body: str,
                      reminder_id: str | None = None) -> dict:
    """Send a Web Push notification to every registered subscription for `user`.
    Auto-prunes subscriptions whose endpoint returns 410 Gone (unsubscribed).

    `reminder_id` is included in the payload so the service worker can attach
    snooze/done action buttons that reference the right reminder."""
    from pywebpush import WebPusher
    from urllib.parse import urlparse

    subs = list_subscriptions_for_user(user)
    if not subs:
        raise RuntimeError(f"No push subscriptions registered for user {user!r}. "
                           "Open the app on a device, tap 'Allow notifications'.")

    payload_data = {"title": title, "body": body}
    if reminder_id:
        payload_data["reminder_id"] = reminder_id
    payload = json.dumps(payload_data)
    sent, failed = 0, []
    for s in subs:
        sub_info = {
            "endpoint": s["endpoint"],
            "keys": {"p256dh": s["p256dh_key"], "auth": s["auth_key"]},
        }
        ep = urlparse(s["endpoint"])
        claims = {
            "sub": VAPID_SUBJECT,
            "aud": f"{ep.scheme}://{ep.netloc}",
            "exp": int(_time.time()) + 11 * 3600,
        }
        try:
            # 1) Sign the VAPID JWT ourselves (no py_vapid).
            jwt_token = _make_vapid_jwt(_VAPID_PRIV_OBJ, claims)
            vapid_auth = {"Authorization": f"vapid t={jwt_token},k={VAPID_PUBLIC_KEY}"}
            print(f"[push] vapid jwt issued len={len(jwt_token)} aud={claims['aud']}", flush=True)

            # 2) WebPusher handles the ECE encryption + the actual POST.
            response = WebPusher(sub_info).send(
                data=payload,
                headers=vapid_auth,
                ttl=300,
                content_encoding="aes128gcm",
            )
            status = response.status_code
            print(f"[push] response status={status}", flush=True)
            if 200 <= status < 300:
                sent += 1
            else:
                body_text = (response.text or "")[:200]
                failed.append({"endpoint": s["endpoint"], "code": status, "body": body_text})
                if status in (404, 410):
                    delete_subscription_by_endpoint(s["endpoint"])
                    print(f"[push] pruned dead subscription (HTTP {status})", flush=True)
        except Exception as e:
            print(f"[push] FAILED endpoint={s['endpoint'][:50]}... err={e}", flush=True)
            failed.append({"endpoint": s["endpoint"], "error": str(e)})

    if sent == 0:
        raise RuntimeError(f"All {len(subs)} push deliveries failed: {failed}")
    return {"ok": True, "sent": sent, "failed": failed, "total": len(subs)}


# -------- Daily digest --------
def send_daily_digest(user: str) -> None:
    """Push notification with today's pending reminders for `user`.
    APScheduler invokes this once per day per user."""
    today = datetime.now(TZ).date()
    today_iso = today.isoformat()
    tomorrow_iso = (today + timedelta(days=1)).isoformat()
    with db() as c:
        rows = c.execute("""
            SELECT text, when_iso, recurrence_rule
            FROM reminders
            WHERE user = ? AND status = 'pending'
              AND when_iso IS NOT NULL
              AND date(when_iso) >= ? AND date(when_iso) < ?
            ORDER BY when_iso ASC
        """, (user, today_iso, tomorrow_iso)).fetchall()

    if not rows:
        title = "סיכום היום"
        body  = "אין תזכורות להיום ✓"
    else:
        title = f"היום: {len(rows)} תזכורות"
        lines = []
        for r in rows:
            try:
                when = datetime.fromisoformat(r["when_iso"])
                t = when.astimezone(TZ).strftime("%H:%M")
            except (TypeError, ValueError):
                t = "—"
            tag = " 🔁" if r["recurrence_rule"] else ""
            lines.append(f"{t} — {r['text']}{tag}")
        body = "\n".join(lines)

    try:
        send_push_to_user(user, title, body)
        print(f"[digest] sent to {user}: {len(rows)} reminders today", flush=True)
    except Exception as e:
        print(f"[digest] failed for {user}: {e}", flush=True)


def build_summary_for(user: str, range_key: str = "today") -> dict:
    """Build a today/tomorrow summary for `user`. Returns:
       { title, body (lines for display), spoken (TTS-friendly text), items: [...] }"""
    today = datetime.now(TZ).date()
    target = today if range_key == "today" else today + timedelta(days=1)
    next_day = target + timedelta(days=1)
    label = "היום" if range_key == "today" else "מחר"

    with db() as c:
        rows = c.execute("""
            SELECT text, when_iso, recurrence_rule
            FROM reminders
            WHERE user = ? AND status = 'pending'
              AND when_iso IS NOT NULL
              AND date(when_iso) >= ? AND date(when_iso) < ?
            ORDER BY when_iso ASC
        """, (user, target.isoformat(), next_day.isoformat())).fetchall()

    if not rows:
        title = f"סיכום {label}"
        body = f"אין תזכורות {label} ✓"
        spoken = f"אין לך תזכורות {label}."
    else:
        n = len(rows)
        title = f"{label}: {n} תזכורות"
        display, spoken_lines = [], []
        spoken_lines.append(
            f"יש לך {n} תזכורות {label}." if n != 1 else f"יש לך תזכורת אחת {label}."
        )
        for r in rows:
            try:
                when = datetime.fromisoformat(r["when_iso"]).astimezone(TZ)
                t = when.strftime("%H:%M")
                t_spoken = when.strftime("%H:%M")
            except (TypeError, ValueError):
                t = t_spoken = "—"
            tag = " 🔁" if r["recurrence_rule"] else ""
            display.append(f"{t} — {r['text']}{tag}")
            spoken_lines.append(f"בשעה {t_spoken}: {r['text']}.")
        body = "\n".join(display)
        spoken = " ".join(spoken_lines)

    return {
        "title": title,
        "body": body,
        "spoken": spoken,
        "range": range_key,
        "user": user,
        "items": [
            {"text": r["text"], "when": r["when_iso"],
             "recurrence_rule": r["recurrence_rule"]}
            for r in rows
        ],
    }


def schedule_daily_digests() -> None:
    """Schedule a per-user daily digest at DIGEST_TIME (e.g. 08:00)."""
    if not DIGEST_TIME:
        print("[digest] DIGEST_TIME empty — daily digest disabled", flush=True)
        return
    try:
        hh, mm = DIGEST_TIME.split(":")
        hour, minute = int(hh), int(mm)
    except Exception:
        print(f"[digest] invalid DIGEST_TIME={DIGEST_TIME!r}, expected HH:MM", flush=True)
        return
    from apscheduler.triggers.cron import CronTrigger
    for user in USERS:
        scheduler.add_job(
            send_daily_digest,
            trigger=CronTrigger(hour=hour, minute=minute, timezone=TZ),
            args=[user],
            id=f"daily-digest-{user}",
            replace_existing=True,
        )
        print(f"[digest] scheduled daily {hour:02d}:{minute:02d} push for {user}", flush=True)


def send_message(user: str, message: str, channel: str = "whatsapp",
                 reminder_id: str | None = None) -> dict:
    """Route a reminder via Push / WhatsApp / SMS / Voice. Returns sid/status/error."""
    if user not in USERS:
        raise ValueError(f"Unknown user '{user}'. Configured: {list(USERS)}")
    if channel not in CHANNELS:
        raise ValueError(f"Unknown channel '{channel}'. Allowed: {CHANNELS}")

    body = _full_message(message)

    # Push channel is special — no phone number, no external HTTP call.
    if channel == "push":
        print(f"[push] sending: user={user} body={body!r}", flush=True)
        try:
            # Use the actual reminder as the bold title (most readable on lock
            # screen) and a generic subtitle as the body. The "site name" above
            # comes from the PWA manifest (need PWA to be installed).
            result = send_push_to_user(user, message, "תזכורת", reminder_id=reminder_id)
            result["status"] = "delivered" if result["sent"] else "failed"
            print(f"[push] sent={result['sent']}/{result['total']}", flush=True)
            LAST_SEND.update({**result, "user": user, "channel": channel, "body": body})
            return result
        except Exception as e:
            print(f"[push] FAILED user={user} err={e}", flush=True)
            LAST_SEND.update({"ok": False, "error": str(e),
                              "user": user, "channel": channel, "body": body})
            raise

    bare = _bare_phone(USERS[user])
    print(f"[wa-bridge] sending: user={user} channel={channel} to={bare} body={body!r}", flush=True)
    try:
        if channel == "whatsapp":
            if not wa_bridge_ready():
                raise RuntimeError(
                    "WhatsApp bridge not ready. Start it: "
                    "~/PROJECTS/reminder/whatsapp-bridge/start.sh"
                )
            bridge_resp = send_whatsapp_via_bridge(bare, body)
            print(f"[wa-bridge] sent: {bridge_resp}", flush=True)
            result = {"ok": True, "sid": bridge_resp.get("id"),
                      "status": "sent", "transport": "wa-bridge"}

        else:  # voice_note
            if not wa_bridge_ready():
                raise RuntimeError(
                    "WhatsApp bridge not ready (voice notes go through it too)."
                )
            # Generate Hebrew TTS audio and hand the file path to the bridge —
            # the bridge runs on the same machine so it can read the file.
            cleanup_old_audio()
            audio_filename = f"{uuid.uuid4()}.m4a"
            audio_path = AUDIO_DIR / audio_filename
            ok = synth_hebrew(message, audio_path)
            if not ok:
                raise RuntimeError(
                    "Hebrew TTS failed. Install Carmit voice (Settings → Accessibility → "
                    "Spoken Content → System Voice) or `pip install edge-tts`."
                )
            bridge_resp = send_whatsapp_via_bridge(
                bare, message=None, media_path=str(audio_path),
            )
            print(f"[wa-bridge] sent voice_note: {bridge_resp}", flush=True)
            result = {"ok": True, "sid": bridge_resp.get("id"),
                      "status": "sent", "transport": "wa-bridge"}

        LAST_SEND.update({**result, "user": user, "channel": channel, "body": body})
        return result
    except Exception as e:
        print(f"[wa-bridge] FAILED user={user} channel={channel} err={e}", flush=True)
        LAST_SEND.update({"ok": False, "error": str(e),
                          "user": user, "channel": channel, "body": body})
        raise


def fire_reminder(reminder_id: str, user: str, message: str, channel: str = "whatsapp") -> None:
    """APScheduler callback: send + update DB row.

    Module-level so APScheduler can pickle/import it across restarts.

    For recurring reminders, the row stays 'pending' so it shows in the list
    once (with the recurrence rule). The CronTrigger handles the next fire.
    """
    try:
        result = send_message(user, message, channel, reminder_id=reminder_id)
        # Look up the row to know whether it's recurring.
        with db() as c:
            row = c.execute(
                "SELECT recurrence_rule FROM reminders WHERE id = ?", (reminder_id,)
            ).fetchone()
        is_recurring = bool(row and row["recurrence_rule"])
        if is_recurring:
            # Just record the latest fire — keep status pending so the
            # recurring entry stays visible in the list.
            update_reminder(
                reminder_id,
                sent_at=datetime.now(TZ).isoformat(),
                sid=result.get("sid"),
            )
        else:
            update_reminder(
                reminder_id,
                status="sent",
                sid=result.get("sid"),
                sent_at=datetime.now(TZ).isoformat(),
            )
    except Exception as e:
        update_reminder(
            reminder_id,
            status="failed",
            error=str(e),
            sent_at=datetime.now(TZ).isoformat(),
        )
        # Re-raise so APScheduler logs it too.
        raise


# -------- LLM: parse transcription -> {reminder, when, user} --------
def parse_reminder_with_llm(transcription: str, default_user: str) -> dict:
    now = datetime.now(TZ)
    available_users = ", ".join(USERS.keys())
    # Pre-compute example timestamps for few-shot examples.
    in_2m  = (now + timedelta(minutes=2)).isoformat(timespec="seconds")
    in_10m = (now + timedelta(minutes=10)).isoformat(timespec="seconds")
    in_1h  = (now + timedelta(hours=1)).isoformat(timespec="seconds")
    today_15 = now.replace(hour=15, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")

    system = f"""You parse a Hebrew (or mixed Hebrew/English) voice transcription. The user is either CREATING a reminder OR QUERYING what they have. ALWAYS return JSON with exactly these keys:

  "intent":      "create"  (the user is making a new reminder)
                 "query"   (the user is asking what reminders they have)
  "query_range": "today" | "tomorrow"   (only when intent="query"; default "today")
  "user":        {available_users.split(', ')} or null
  "when":        ISO 8601 datetime with timezone, or null (only for intent="create")
  "reminder":    the ACTION ONLY — see strict rule below (only for intent="create")
  "recurrence":  "daily" | "weekly:DAYS" | "monthly:DOM" | null (only for intent="create")

Current time: {now.isoformat()} ({TZ}). Default user if not stated: {default_user}.

==============================================================
INTENT DETECTION (set "intent"):

QUERY phrases — anything asking "what" / "tell me" / "list":
  • "מה יש לי היום" / "מה יש לי מחר" / "מה התוכניות שלי"
  • "תקרא לי את התזכורות" / "מה אני צריך לעשות היום"
  • "תראה לי", "מה אני אמור", "מה התזכורות"
  • English: "what do I have today", "what's on tomorrow", "read me my reminders"
  → intent = "query"

CREATE phrases — anything with a future-action verb (לקנות, להתקשר, ללכת, לשלם...) or a clear thing-to-do:
  • "תזכיר לי לקנות חלב"  /  "תזכיר לי בעוד שעה ש..."
  • "פגישה עם דני מחר ב-10"
  • Any plain action: "לקנות חלב"
  → intent = "create"

Tiebreaker: if input has BOTH a query phrase AND an action verb, prefer "create"
(e.g. "תזכיר לי מה יש לי היום" → query, but "תזכיר לי לבדוק מה יש לי היום" → create).

When intent="query", also set "query_range":
  • Anything mentioning "מחר" / "tomorrow"  → "tomorrow"
  • Anything else (or "היום" / "today" / no time)  → "today"

==============================================================
🚨 STRICT RULE — the most important one:

The "reminder" field MUST be ONLY the action / topic.
It MUST NOT contain:
  ✗ the recipient name or "תזכורת ל..." / "תזכיר ל..." prefix
  ✗ "reminder to..." / "remind X to..."
  ✗ the time phrase ("בעוד 10 דקות", "מחר ב-9", "ב-18:00", etc.)
  ✗ separators like ":" between the prefix and the body

Reading the "reminder" alone (without "user" and "when") should make sense as a standalone WhatsApp message body. Imagine the recipient receives ONLY that text.
==============================================================

ROUTING PATTERNS (set "user"):
  → "Dor":     starts with "תזכיר/תזכורת לדור", "לדור", "דור צריך", "עבור דור",
               or English: "reminder to dor", "remind dor"
  → "Shimrit": starts with "תזכיר/תזכורת לשמרית", "לשמרית", "שמרית צריכה",
               "עבור שמרית", or English: "reminder to shimrit", "remind shimrit"
  → null:      "תזכיר לי..." / no name / unknown name

TIME PATTERNS (set "when"):
  Relative — add to current time:
    בעוד 2 דקות / בעוד X דקות / בעוד חצי שעה / בעוד שעה / בעוד שעתיים
    בעוד שעה וחצי / בעוד 3 שעות / בעוד יום / בעוד 3 ימים / בעוד שבוע
    English: "in 2 minutes", "in an hour", "in 3 hours", "in a week"
  Anchored:
    "מחר ב-9" → tomorrow 09:00 (24h)    "מחר בבוקר" → tomorrow 08:00
    "מחר בערב" → tomorrow 19:00          "הערב" → today 19:00
    "ב-18:00" / "בשש" → today 18:00 (or tomorrow if past)
    "ביום ראשון" → upcoming Sunday 09:00
  No time mentioned → null.

RECURRENCE PATTERNS (set "recurrence"):
  Daily:
    "כל יום ב-9", "כל יום בבוקר", "every day at 7" → "daily"
  Weekly (one or more weekdays):
    "כל יום שני" → "weekly:MO"
    "כל ראשון בערב" → "weekly:SU"
    "כל שני וחמישי" → "weekly:MO,TH"
    "every monday and wednesday" → "weekly:MO,WE"
    Hebrew weekday map: ראשון=SU, שני=MO, שלישי=TU, רביעי=WE, חמישי=TH, שישי=FR, שבת=SA
  Monthly:
    "ב-1 לכל חודש" → "monthly:1"
    "כל 15 לחודש" → "monthly:15"
  No recurrence phrase → null (one-off reminder).
  When recurrence is set, "when" should encode the FIRST occurrence (with the
  correct time-of-day) — the scheduler reuses that hour:minute for future fires.

==============================================================
EXAMPLES — pay attention to how the time/recipient phrases are STRIPPED from "reminder":

Input: "תזכורת לשמרית בעוד 2 דקות לקנות חלב"
Output: {{"user": "Shimrit", "when": "{in_2m}", "reminder": "לקנות חלב"}}

Input: "reminder to shimrit in 2 minutes: take out the trash"
Output: {{"user": "Shimrit", "when": "{in_2m}", "reminder": "להוציא את הזבל"}}

Input: "תזכיר לי לקנות חלב בעוד שעה"
Output: {{"user": null, "when": "{in_1h}", "reminder": "לקנות חלב"}}

Input: "תזכורת לשמרית לקחת ילד מהגן ב-15:00"
Output: {{"user": "Shimrit", "when": "{today_15}", "reminder": "לקחת ילד מהגן"}}

Input: "דור צריך להתקשר לאמא בעוד 10 דקות"
Output: {{"user": "Dor", "when": "{in_10m}", "reminder": "להתקשר לאמא"}}

Input: "לדור: בעוד 10 דקות פגישה עם רותם"
Output: {{"user": "Dor", "when": "{in_10m}", "reminder": "פגישה עם רותם"}}

Input: "לקנות חלב"
Output: {{"user": null, "when": null, "reminder": "לקנות חלב"}}

Input: "תזכיר לשמרית פגישה עם דני"
Output: {{"user": "Shimrit", "when": null, "reminder": "פגישה עם דני"}}

Input: "תזכיר לי כל יום ב-9 בבוקר לקחת תרופה"
Output: {{"user": null, "when": "{now.replace(hour=9, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")}", "reminder": "לקחת תרופה", "recurrence": "daily"}}

Input: "כל יום שני ב-10 פגישת צוות"
Output: {{"user": null, "when": "{now.replace(hour=10, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")}", "reminder": "פגישת צוות", "recurrence": "weekly:MO"}}

Input: "כל 1 לחודש לשלם שכר דירה"
Output: {{"intent": "create", "user": null, "when": "{now.replace(hour=9, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")}", "reminder": "לשלם שכר דירה", "recurrence": "monthly:1"}}

Input: "מה יש לי היום"
Output: {{"intent": "query", "query_range": "today", "user": null}}

Input: "מה יש לי מחר"
Output: {{"intent": "query", "query_range": "tomorrow", "user": null}}

Input: "תקרא לי את התזכורות של שמרית"
Output: {{"intent": "query", "query_range": "today", "user": "Shimrit"}}

⚠️ Counter-examples — do NOT do this:

Input: "תזכורת לשמרית בעוד 2 דקות לקנות חלב"
WRONG: {{"user": "Shimrit", "when": "{in_2m}", "reminder": "תזכורת לשמרית בעוד 2 דקות לקנות חלב"}}
RIGHT: {{"user": "Shimrit", "when": "{in_2m}", "reminder": "לקנות חלב"}}
"""
    resp = openai_client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {"role": "system", "content": system},
            {"role": "user", "content": transcription},
        ],
        response_format={"type": "json_object"},
        temperature=0,
    )
    return json.loads(resp.choices[0].message.content)


# -------- Routes --------
def _available_channels() -> list[str]:
    """Channels that are actually configured.
      • push       — always on (frontend handles permission flow)
      • whatsapp   — always on; needs WA bridge running to actually deliver
      • voice_note — same; bridge sends the m4a as a voice message
    """
    return ["push", "whatsapp", "voice_note"]


@app.route("/")
def index():
    from flask import make_response
    resp = make_response(render_template(
        "index.html",
        users=list(USERS.keys()),
        default_user=DEFAULT_USER,
        channels=_available_channels(),
    ))
    # Never cache the HTML — we want UI changes to land on first reload after
    # restarting the server, not after the browser feels like refreshing.
    resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp.headers["Pragma"] = "no-cache"
    return resp


@app.route("/sw.js")
def service_worker():
    """Serve the service worker from root so its scope is '/'.
    Without this, a SW at /static/sw.js would only control /static/ paths."""
    from flask import send_from_directory, make_response
    resp = make_response(send_from_directory(BASE_DIR / "static", "sw.js"))
    resp.headers["Content-Type"] = "application/javascript"
    resp.headers["Service-Worker-Allowed"] = "/"
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/api/users", methods=["GET"])
def api_users():
    return jsonify({"users": list(USERS.keys()), "default": DEFAULT_USER})


# -------- Web Push: VAPID key + subscribe / unsubscribe --------
@app.route("/api/push/vapid-public-key", methods=["GET"])
def push_vapid_key():
    return jsonify({"public_key": VAPID_PUBLIC_KEY})


@app.route("/api/push/subscribe", methods=["POST"])
def push_subscribe():
    """Body: {user, subscription: {endpoint, keys: {p256dh, auth}}}"""
    data = request.get_json(silent=True) or {}
    user = data.get("user") or DEFAULT_USER
    if user not in USERS:
        return jsonify({"error": f"unknown user {user}"}), 400
    sub = data.get("subscription") or {}
    endpoint = sub.get("endpoint")
    keys = sub.get("keys") or {}
    p256dh = keys.get("p256dh")
    auth = keys.get("auth")
    if not (endpoint and p256dh and auth):
        return jsonify({"error": "missing endpoint/p256dh/auth"}), 400
    insert_subscription(user, endpoint, p256dh, auth)
    print(f"[push] subscribed user={user} endpoint={endpoint[:50]}...", flush=True)
    return jsonify({"ok": True})


@app.route("/api/push/unsubscribe", methods=["POST"])
def push_unsubscribe():
    data = request.get_json(silent=True) or {}
    endpoint = data.get("endpoint")
    if not endpoint:
        return jsonify({"error": "missing endpoint"}), 400
    delete_subscription_by_endpoint(endpoint)
    return jsonify({"ok": True})


@app.route("/api/push/status", methods=["GET"])
def push_status():
    """Tell the frontend whether the current user already has a registered
    subscription — drives whether the 🔔 חalert chip appears."""
    user = request.args.get("user") or DEFAULT_USER
    if user not in USERS:
        return jsonify({"error": f"unknown user {user}"}), 400
    return jsonify({"user": user, "has_subscription": has_subscription(user)})


@app.route("/api/reminder", methods=["POST"])
def create_reminder():
    # Accept either an `audio` file (voice) OR a `text` field (typed input).
    has_audio = "audio" in request.files
    typed_text = (request.form.get("text") or "").strip()
    if not has_audio and not typed_text:
        return jsonify({"error": "no audio or text provided"}), 400

    # Default user comes from form or query string; LLM may override.
    default_user = request.form.get("user") or request.args.get("user") or DEFAULT_USER
    if default_user not in USERS:
        default_user = DEFAULT_USER

    # Channel from UI; never overridden by LLM. Falls back to default if not configured.
    channel = request.form.get("channel") or request.args.get("channel") or DEFAULT_CHANNEL
    if channel not in CHANNELS or channel not in _available_channels():
        channel = DEFAULT_CHANNEL

    path = None
    try:
        if has_audio:
            audio = request.files["audio"]
            suffix = ".webm"
            if audio.mimetype:
                if "mp4" in audio.mimetype: suffix = ".mp4"
                elif "ogg" in audio.mimetype: suffix = ".ogg"
                elif "wav" in audio.mimetype: suffix = ".wav"
            path = TMP_DIR / f"{uuid.uuid4()}{suffix}"
            audio.save(path)

            with open(path, "rb") as f:
                tr = openai_client.audio.transcriptions.create(
                    model="whisper-1", file=f, language="he",
                )
            transcription = (tr.text or "").strip()
            if not transcription:
                return jsonify({"error": "לא זוהה דיבור"}), 400
        else:
            # Typed input — skip Whisper, use the text verbatim.
            transcription = typed_text

        # 2. LLM parse — never refuses; if anything's wrong, fall back to raw transcription.
        try:
            parsed = parse_reminder_with_llm(transcription, default_user)
        except Exception as e:
            print(f"[llm] parse failed, falling back to raw transcription: {e}", flush=True)
            parsed = {"reminder": transcription, "when": None, "user": None, "intent": "create"}

        # Resolve user (used by both intents).
        user = parsed.get("user") or default_user
        if user not in USERS:
            user = default_user

        # === INTENT: query — return summary instead of creating a reminder ===
        if (parsed.get("intent") or "create") == "query":
            range_key = (parsed.get("query_range") or "today").lower()
            if range_key not in ("today", "tomorrow"):
                range_key = "today"
            summary = build_summary_for(user, range_key)
            cleanup_old_audio()
            audio_filename = f"summary-{uuid.uuid4()}.m4a"
            audio_path = AUDIO_DIR / audio_filename
            audio_url = None
            if synth_hebrew(summary["spoken"], audio_path):
                audio_url = f"/static/audio/{audio_filename}"
            else:
                print("[summary] TTS failed — returning text-only", flush=True)
            return jsonify({
                "kind": "query",
                "user": user,
                "range": range_key,
                "transcription": transcription,
                "summary": summary,
                "audio_url": audio_url,
            })

        # === INTENT: create (default) ===
        message = (parsed.get("reminder") or transcription).strip()
        if not message:
            message = transcription  # absolute last resort

        when_raw = parsed.get("when")
        # Validate recurrence (LLM may return junk).
        recurrence_rule = parsed.get("recurrence")
        if recurrence_rule and parse_recurrence_rule(recurrence_rule) is None:
            recurrence_rule = None

        reminder_id = str(uuid.uuid4())
        now_ts = datetime.now(TZ)

        # Decide: immediate or scheduled? (recurring is always scheduled)
        immediate = False
        when_dt = None
        if when_raw is None or (isinstance(when_raw, str) and not when_raw.strip()):
            immediate = not recurrence_rule  # recurring with no time -> use 09:00 today
            if recurrence_rule:
                when_dt = now_ts.replace(hour=9, minute=0, second=0, microsecond=0)
        else:
            try:
                when_dt = datetime.fromisoformat(when_raw)
                if when_dt.tzinfo is None:
                    when_dt = when_dt.replace(tzinfo=TZ)
                if when_dt <= now_ts and not recurrence_rule:
                    immediate = True
            except (TypeError, ValueError):
                immediate = not recurrence_rule
                when_dt = None if not recurrence_rule else now_ts.replace(hour=9, minute=0, second=0, microsecond=0)

        # Persist row first so even a delivery failure leaves a trail.
        insert_reminder({
            "id": reminder_id,
            "user": user,
            "text": message,
            "when_iso": (when_dt.isoformat() if when_dt and not immediate else None),
            "created_at": now_ts.isoformat(),
            "sent_at": None,
            "status": "pending",
            "sid": None,
            "error": None,
            "transcription": transcription,
            "immediate": 1 if immediate else 0,
            "channel": channel,
            "recurrence_rule": recurrence_rule,
        })

        if immediate:
            try:
                result = send_message(user, message, channel, reminder_id=reminder_id)
                update_reminder(
                    reminder_id,
                    status="sent", sid=result.get("sid"),
                    sent_at=datetime.now(TZ).isoformat(),
                )
            except Exception as e:
                update_reminder(reminder_id, status="failed", error=str(e),
                                sent_at=datetime.now(TZ).isoformat())
                return jsonify({
                    "id": reminder_id, "user": user, "channel": channel,
                    "transcription": transcription, "reminder": message,
                    "when": now_ts.isoformat(), "immediate": True,
                    "error": str(e),
                }), 502
            return jsonify({
                "id": reminder_id, "user": user, "channel": channel,
                "transcription": transcription, "reminder": message,
                "when": now_ts.isoformat(), "immediate": True,
            })

        # Scheduled — either one-off (date trigger) or recurring (cron trigger)
        if recurrence_rule:
            trigger = cron_trigger_for(recurrence_rule, when_dt)
        else:
            from apscheduler.triggers.date import DateTrigger
            trigger = DateTrigger(run_date=when_dt)
        scheduler.add_job(
            fire_reminder,
            trigger=trigger,
            args=[reminder_id, user, message, channel],
            id=reminder_id,
            replace_existing=False,
        )
        return jsonify({
            "id": reminder_id, "user": user, "channel": channel,
            "recurrence_rule": recurrence_rule,
            "transcription": transcription, "reminder": message,
            "when": when_dt.isoformat(), "immediate": False,
        })
    finally:
        if path is not None:
            try: path.unlink()
            except FileNotFoundError: pass


@app.route("/api/reminders", methods=["GET"])
def list_reminders():
    user = request.args.get("user", DEFAULT_USER)
    if user not in USERS:
        return jsonify({"error": f"unknown user {user}"}), 400
    rows = list_reminders_for_user(user)
    out = []
    for r in rows:
        out.append({
            "id": r["id"],
            "user": r["user"],
            "reminder": r["text"],
            "when": r["when_iso"],
            "created_at": r["created_at"],
            "sent_at": r["sent_at"],
            "status": r["status"],
            "immediate": bool(r["immediate"]),
            "channel": r["channel"] if "channel" in r.keys() else "whatsapp",
            "recurrence_rule": r["recurrence_rule"] if "recurrence_rule" in r.keys() else None,
            "error": r["error"],
        })
    return jsonify(out)


@app.route("/api/reminders/<reminder_id>", methods=["DELETE"])
def delete_reminder(reminder_id):
    """Mark a reminder as done: cancel the scheduled job (if any) and remove the row."""
    try:
        scheduler.remove_job(reminder_id)
    except Exception:
        pass
    delete_reminder_row(reminder_id)
    return jsonify({"ok": True})


@app.route("/api/reminders/<reminder_id>", methods=["PATCH"])
def patch_reminder(reminder_id):
    """Edit text / when / user / channel / recurrence_rule of an existing reminder.
    Reschedules the APScheduler job if when or recurrence_rule changed."""
    data = request.get_json(silent=True) or {}
    with db() as c:
        row = c.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404

    updates = {}
    if "text" in data and data["text"]:
        updates["text"] = str(data["text"]).strip()
    if "user" in data and data["user"] in USERS:
        updates["user"] = data["user"]
    if "channel" in data and data["channel"] in CHANNELS:
        updates["channel"] = data["channel"]
    if "when" in data:
        when_val = data["when"]
        if when_val is None or (isinstance(when_val, str) and not when_val.strip()):
            updates["when_iso"] = None
        else:
            try:
                w = datetime.fromisoformat(when_val)
                if w.tzinfo is None: w = w.replace(tzinfo=TZ)
                updates["when_iso"] = w.isoformat()
            except (TypeError, ValueError):
                return jsonify({"error": "invalid when format"}), 400
    if "recurrence_rule" in data:
        rr = data["recurrence_rule"]
        if rr is None or rr == "":
            updates["recurrence_rule"] = None
        elif parse_recurrence_rule(rr):
            updates["recurrence_rule"] = rr
        else:
            return jsonify({"error": f"invalid recurrence_rule {rr!r}"}), 400

    if not updates:
        return jsonify({"error": "nothing to update"}), 400

    update_reminder(reminder_id, **updates)

    # Reschedule if scheduling-relevant fields changed.
    if "when_iso" in updates or "recurrence_rule" in updates or "text" in updates \
       or "user" in updates or "channel" in updates:
        try:
            scheduler.remove_job(reminder_id)
        except Exception:
            pass
        # Re-read merged row.
        with db() as c:
            row = c.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
        if row and row["status"] == "pending":
            from apscheduler.triggers.date import DateTrigger
            try:
                if row["recurrence_rule"]:
                    when_dt = datetime.fromisoformat(row["when_iso"]) if row["when_iso"] else datetime.now(TZ)
                    trigger = cron_trigger_for(row["recurrence_rule"], when_dt)
                elif row["when_iso"]:
                    when_dt = datetime.fromisoformat(row["when_iso"])
                    if when_dt.tzinfo is None: when_dt = when_dt.replace(tzinfo=TZ)
                    if when_dt > datetime.now(TZ):
                        trigger = DateTrigger(run_date=when_dt)
                    else:
                        trigger = None  # past one-off — don't reschedule
                else:
                    trigger = None
                if trigger:
                    scheduler.add_job(
                        fire_reminder,
                        trigger=trigger,
                        args=[reminder_id, row["user"], row["text"],
                              row["channel"] if "channel" in row.keys() else "push"],
                        id=reminder_id,
                        replace_existing=True,
                    )
            except Exception as e:
                print(f"[patch] failed to reschedule {reminder_id}: {e}", flush=True)

    return jsonify({"ok": True, "updates": list(updates.keys())})


@app.route("/api/reminders/<reminder_id>/snooze", methods=["POST"])
def snooze_reminder(reminder_id):
    """Re-schedule a reminder for `minutes` (default 5) from now.
    Triggered by the 'snooze' button on push notifications. Creates a NEW
    pending reminder; the original sent row stays in history."""
    minutes = int(request.args.get("minutes") or request.form.get("minutes") or 5)
    minutes = max(1, min(minutes, 24 * 60))  # clamp 1 min .. 24 h
    with db() as c:
        row = c.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404

    new_id = str(uuid.uuid4())
    now_ts = datetime.now(TZ)
    new_when = now_ts + timedelta(minutes=minutes)
    # Snooze is invoked from a push notification action — always fire the
    # snoozed reminder via push too. Original channel is irrelevant here.
    orig_channel = (row["channel"] if "channel" in row.keys() else None) or "push"
    channel = "push"
    print(f"[snooze] orig channel={orig_channel!r}, snoozed channel={channel!r}", flush=True)

    insert_reminder({
        "id": new_id,
        "user": row["user"],
        "text": row["text"],
        "when_iso": new_when.isoformat(),
        "created_at": now_ts.isoformat(),
        "sent_at": None,
        "status": "pending",
        "sid": None,
        "error": None,
        "transcription": (row["transcription"] or "") + f" (snoozed {minutes}m)",
        "immediate": 0,
        "channel": channel,
    })
    scheduler.add_job(
        fire_reminder,
        "date",
        run_date=new_when,
        args=[new_id, row["user"], row["text"], channel],
        id=new_id,
        replace_existing=False,
    )
    print(f"[snooze] reminder={reminder_id} -> new={new_id} at {new_when.isoformat()}", flush=True)
    return jsonify({"ok": True, "new_id": new_id, "when": new_when.isoformat()})


@app.route("/api/reminders/<reminder_id>/ics", methods=["GET"])
def reminder_ics(reminder_id):
    """Return an iCalendar (.ics) file for a single reminder.
    Browsers download it; the OS hands it to whatever calendar app the user prefers
    (Samsung, Google, Apple — all handle .ics natively)."""
    from flask import make_response
    with db() as c:
        row = c.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
    if not row:
        return jsonify({"error": "not found"}), 404

    title = row["text"]
    when_iso = row["when_iso"] or row["sent_at"] or row["created_at"]
    try:
        start = datetime.fromisoformat(when_iso)
    except (TypeError, ValueError):
        start = datetime.now(TZ)
    if start.tzinfo is None:
        start = start.replace(tzinfo=TZ)
    end = start + timedelta(minutes=30)

    def fmt_utc(d):
        from datetime import timezone as _tz
        return d.astimezone(_tz.utc).strftime("%Y%m%dT%H%M%SZ")

    # Escape per RFC 5545: backslashes, semicolons, commas, newlines.
    def ics_escape(s: str) -> str:
        return (s or "").replace("\\", "\\\\").replace(";", r"\;") \
                        .replace(",", r"\,").replace("\n", r"\n")

    # CRLF line endings as required by RFC 5545.
    ics = "\r\n".join([
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//ReminderApp//Hebrew//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        "BEGIN:VEVENT",
        f"UID:{reminder_id}@reminders.local",
        f"DTSTAMP:{fmt_utc(datetime.now(TZ))}",
        f"DTSTART:{fmt_utc(start)}",
        f"DTEND:{fmt_utc(end)}",
        f"SUMMARY:{ics_escape(title)}",
        f"DESCRIPTION:{ics_escape(row['transcription'] or '')}",
        "END:VEVENT",
        "END:VCALENDAR",
        "",
    ])

    resp = make_response(ics)
    resp.headers["Content-Type"] = "text/calendar; charset=utf-8"
    # 'attachment' triggers download + chooser on Android; iOS opens Calendar.
    resp.headers["Content-Disposition"] = f'attachment; filename="reminder-{reminder_id[:8]}.ics"'
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/api/test-whatsapp", methods=["POST"])
def test_whatsapp():
    """Send an immediate test message via the chosen channel."""
    user = request.args.get("user") or request.form.get("user") or DEFAULT_USER
    channel = request.args.get("channel") or request.form.get("channel") or DEFAULT_CHANNEL
    if user not in USERS:
        return jsonify({"error": f"unknown user {user}"}), 400
    if channel not in CHANNELS:
        return jsonify({"error": f"unknown channel {channel}"}), 400
    try:
        body = f"בדיקת חיבור עבור {user} ({channel}) — הכל עובד 🎉"
        result = send_message(user, body, channel)
        return jsonify({"ok": True, "user": user, "channel": channel, "result": result})
    except Exception as e:
        return jsonify({"error": str(e), "last": LAST_SEND}), 500


@app.route("/api/summary", methods=["GET"])
def api_summary():
    """Return today's or tomorrow's reminder summary as JSON (text only)."""
    user = request.args.get("user", DEFAULT_USER)
    range_key = (request.args.get("range") or "today").lower()
    if user not in USERS:
        return jsonify({"error": f"unknown user {user}"}), 400
    if range_key not in ("today", "tomorrow"):
        return jsonify({"error": "range must be today|tomorrow"}), 400
    return jsonify(build_summary_for(user, range_key))


@app.route("/api/summary/audio", methods=["GET"])
def api_summary_audio():
    """Generate Carmit TTS of the summary and stream the m4a back."""
    from flask import send_file
    user = request.args.get("user", DEFAULT_USER)
    range_key = (request.args.get("range") or "today").lower()
    if user not in USERS:
        return jsonify({"error": f"unknown user {user}"}), 400
    if range_key not in ("today", "tomorrow"):
        return jsonify({"error": "range must be today|tomorrow"}), 400
    summary = build_summary_for(user, range_key)
    cleanup_old_audio()
    audio_path = AUDIO_DIR / f"summary-{uuid.uuid4()}.m4a"
    if not synth_hebrew(summary["spoken"], audio_path):
        return jsonify({"error": "TTS failed (Carmit / edge-tts unavailable)"}), 500
    return send_file(audio_path, mimetype="audio/mp4", conditional=True)


@app.route("/api/digest/test", methods=["POST"])
def digest_test():
    """Trigger the daily digest immediately for the current user (testing aid)."""
    user = request.args.get("user") or request.form.get("user") or DEFAULT_USER
    if user not in USERS:
        return jsonify({"error": f"unknown user {user}"}), 400
    try:
        send_daily_digest(user)
        return jsonify({"ok": True, "user": user})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/diagnose", methods=["GET"])
def diagnose():
    with db() as c:
        sub_counts = dict(c.execute(
            "SELECT user, COUNT(*) FROM push_subscriptions GROUP BY user"
        ).fetchall())
    return jsonify({
        "users": USERS,
        "default_user": DEFAULT_USER,
        "default_channel": DEFAULT_CHANNEL,
        "available_channels": _available_channels(),
        "wa_bridge_url": WA_BRIDGE_URL,
        "wa_bridge_ready": wa_bridge_ready(),
        "push_subscriptions_per_user": sub_counts,
        "timezone": str(TZ),
        "scheduled_jobs": len(scheduler.get_jobs()),
        "last_send": LAST_SEND or "no send attempts yet",
    })


if __name__ == "__main__":
    schedule_daily_digests()
    port = int(os.getenv("PORT", "5005"))
    use_https = os.getenv("HTTPS", "1") == "1"
    ssl_context = "adhoc" if use_https else None
    bridge = "ready" if wa_bridge_ready() else "not running (start whatsapp-bridge/start.sh)"
    print(f"Starting on port {port}, HTTPS={'yes' if use_https else 'no'}, "
          f"users={list(USERS.keys())}, wa-bridge={bridge}, "
          f"digest={'off' if not DIGEST_TIME else f'daily at {DIGEST_TIME}'}")
    app.run(host="0.0.0.0", port=port, debug=False, ssl_context=ssl_context)
