import os
import hmac
import sqlite3
import logging
from datetime import datetime, timedelta, timezone
from functools import wraps

import jwt
from flask import request, jsonify, g, current_app

log = logging.getLogger("tabi.pin")

OWNER_PIN = os.getenv("OWNER_PIN", "").strip()
try:
    UNLOCK_MINUTES = max(1, int(os.getenv("OWNER_PIN_MINUTES", "10")))
except ValueError:
    UNLOCK_MINUTES = 10
MAX_FAILS = 5
LOCK_MINUTES = 15
HEADER = "X-Owner-Unlock"

if OWNER_PIN and len(OWNER_PIN) < 6:
    log.warning("OWNER_PIN is shorter than 6 characters, so the PIN lock is DISABLED. Use 6 or more.")


def enabled():
    return len(OWNER_PIN) >= 6


def _pin_ok(supplied):
    return hmac.compare_digest(str(supplied).encode("utf-8"), OWNER_PIN.encode("utf-8"))


def is_unlocked():
    """True if no PIN is configured, or this request carries a valid unlock token."""
    if not enabled():
        return True
    user = g.get("user")
    token = request.headers.get(HEADER, "")
    if not user or not token:
        return False
    try:
        data = jwt.decode(token, current_app.config["SECRET_KEY"], algorithms=["HS256"],
                          options={"require": ["user_id", "scope", "exp"]})
    except jwt.InvalidTokenError:
        return False
    return data.get("scope") == "owner_pin" and data.get("user_id") == user.get("id")


def _deny():
    return jsonify({"success": False, "error": "Owner PIN required. Unlock owner mode first.",
                    "code": "pin_required"}), 403


def check_request():
    """Use inside a route: returns None if allowed, else a ready-made error response."""
    return None if is_unlocked() else _deny()


def pin_required(fn):
    """Decorator for owner-only routes. Put it BELOW @owner_required."""
    @wraps(fn)
    def wrapped(*args, **kwargs):
        blocked = check_request()
        if blocked:
            return blocked
        return fn(*args, **kwargs)
    return wrapped


def register(app, get_db, login_required, is_owner, database_path):
    """Adds /api/owner/status and /api/owner/unlock. Call once, near the bottom of app.py."""
    if enabled():
        db = sqlite3.connect(database_path, timeout=20)
        db.execute("CREATE TABLE IF NOT EXISTS pin_attempts("
                   "user_id INTEGER PRIMARY KEY, fails INTEGER DEFAULT 0, locked_until TEXT)")
        db.commit()
        db.close()
    else:
        log.warning("OWNER_PIN not set (or too short). Owner PIN lock is off.")

    @app.route("/api/owner/status")
    @login_required
    def owner_pin_status():
        u = g.user
        return jsonify({"success": True, "is_owner": is_owner(u), "pin_enabled": enabled(),
                        "unlocked": bool(is_owner(u) and is_unlocked())})

    @app.route("/api/owner/unlock", methods=["POST"])
    @login_required
    def owner_pin_unlock():
        u = g.user
        if not is_owner(u):
            return jsonify({"success": False, "error": "Only the owner can unlock owner mode."}), 403
        if not enabled():
            return jsonify({"success": True, "unlock_token": "", "expires_in": 0,
                            "message": "No PIN is set, so owner mode is already open."})
        db = get_db()
        now = datetime.now(timezone.utc)
        row = db.execute("SELECT fails,locked_until FROM pin_attempts WHERE user_id=?", (u["id"],)).fetchone()
        if row and row["locked_until"]:
            try:
                until = datetime.fromisoformat(row["locked_until"])
            except ValueError:
                until = now
            if until > now:
                mins = int((until - now).total_seconds() // 60) + 1
                return jsonify({"success": False, "error": f"Too many wrong tries. Try again in {mins} minute(s)."}), 429
        supplied = str((request.get_json(silent=True) or {}).get("pin") or "")
        if supplied and _pin_ok(supplied):
            db.execute("INSERT INTO pin_attempts(user_id,fails,locked_until) VALUES(?,0,NULL) "
                       "ON CONFLICT(user_id) DO UPDATE SET fails=0, locked_until=NULL", (u["id"],))
            db.commit()
            exp = now + timedelta(minutes=UNLOCK_MINUTES)
            token = jwt.encode({"user_id": u["id"], "scope": "owner_pin", "iat": now, "exp": exp},
                               current_app.config["SECRET_KEY"], algorithm="HS256")
            if isinstance(token, bytes):
                token = token.decode()
            return jsonify({"success": True, "unlock_token": token, "expires_in": UNLOCK_MINUTES * 60})
        fails = (row["fails"] if row else 0) + 1
        locked_until = None
        left = MAX_FAILS - fails
        if fails >= MAX_FAILS:
            locked_until = (now + timedelta(minutes=LOCK_MINUTES)).isoformat()
            fails = 0
        db.execute("INSERT INTO pin_attempts(user_id,fails,locked_until) VALUES(?,?,?) "
                   "ON CONFLICT(user_id) DO UPDATE SET fails=excluded.fails, locked_until=excluded.locked_until",
                   (u["id"], fails, locked_until))
        db.commit()
        msg = (f"Wrong PIN. {left} try(s) left." if left > 0
               else f"Too many wrong tries. Locked for {LOCK_MINUTES} minutes.")
        return jsonify({"success": False, "error": msg}), 403
