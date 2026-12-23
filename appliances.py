"""
appliances.py - the Tabi appliance registry.

Every product unit has:
  * model_number   what the product is (e.g. UGI-PLG-01)
  * batch_number   the production batch it came from (e.g. B2612A)
  * serial_number  unique per unit (auto-made as MODEL-BATCH-0001 if you leave it empty)
  * claim code     a secret code printed in the box; the customer uses it once to
                   add the product to their own account

Access rules:
  * The owner sees and manages every appliance.
  * A customer sees only the appliances claimed by (or assigned to) their account.

Nothing here pretends to control hardware. On/off commands are saved in a queue and
are delivered to the device when it next checks in through the telemetry endpoint.
"""
import re
import secrets
import hashlib
import hmac
import logging
import sqlite3
from datetime import datetime, timedelta, timezone

from flask import request, jsonify, g, current_app

log = logging.getLogger("tabi.appliances")

CATEGORIES = {
    "smart_plug": "Smart plug", "light": "Light controller", "fan": "Fan",
    "ac": "Air conditioner", "home_box": "Tabi home box", "solar_monitor": "Solar / power monitor",
    "camera": "Camera", "tv": "Television", "watch": "Smart watch", "glasses": "Smart glasses",
    "other": "Other",
}
SWITCHABLE = {"smart_plug", "light", "fan", "ac", "home_box", "tv", "other"}
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
ONLINE_WINDOW_MIN = 5
MAX_CLAIM_FAILS = 5
CLAIM_LOCK_MIN = 15
_ID_RE = re.compile(r"^[A-Z0-9][A-Z0-9._\-/ ]*$")
TOOL_FIELDS = ["id", "name", "category", "model_number", "batch_number", "serial_number", "room",
               "power_state", "desired_state", "status", "watts", "voltage", "battery_pct",
               "temperature", "last_seen", "customer_name"]

_h = {}

_SELECT = ("SELECT a.*, u.name AS customer_name, u.email AS customer_email "
           "FROM appliances a LEFT JOIN users u ON u.id=a.user_id")


def _norm(v):
    return re.sub(r"\s+", " ", str(v or "")).strip().upper()


def _ok_id(v, limit=40):
    return bool(v) and len(v) <= limit and bool(_ID_RE.match(v))


def _code_hash(code):
    c = re.sub(r"[^A-Z0-9]", "", str(code or "").upper())
    return hashlib.sha256((current_app.config["SECRET_KEY"] + ":claim:" + c).encode()).hexdigest()


def _new_code():
    c = "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))
    return c[:4] + "-" + c[4:]


def _status(d):
    ls = d.get("last_seen")
    if not ls:
        return "not_connected"
    try:
        dt = datetime.fromisoformat(ls)
    except ValueError:
        return "offline"
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return "online" if datetime.now(timezone.utc) - dt <= timedelta(minutes=ONLINE_WINDOW_MIN) else "offline"


def _public(row, owner):
    d = dict(row)
    d.pop("claim_hash", None)
    d["status"] = _status(d)
    d["category_label"] = CATEGORIES.get(d.get("category"), "Other")
    d["can_switch"] = d.get("category") in SWITCHABLE
    d["claimed"] = bool(d.get("user_id"))
    if not owner:
        for k in ("notes", "owner_id", "customer_email", "customer_name"):
            d.pop(k, None)
    return d


def _query(user, category=None, q=None, limit=200):
    db = _h["get_db"]()
    owner = _h["is_owner"](user)
    where, args = [], []
    if not owner:
        where.append("a.user_id=?")
        args.append(user["id"])
    if category in CATEGORIES:
        where.append("a.category=?")
        args.append(category)
    q = (q or "").strip()[:60]
    if q:
        like = "%" + q.upper() + "%"
        parts = ["UPPER(a.name) LIKE ?", "a.model_number LIKE ?", "a.batch_number LIKE ?",
                 "a.serial_number LIKE ?", "UPPER(COALESCE(a.room,'')) LIKE ?"]
        args += [like] * 5
        if owner:
            parts += ["UPPER(COALESCE(u.name,'')) LIKE ?", "UPPER(COALESCE(u.email,'')) LIKE ?"]
            args += [like] * 2
        where.append("(" + " OR ".join(parts) + ")")
    sql = _SELECT + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY a.id DESC LIMIT ?"
    return db.execute(sql, args + [limit]).fetchall()


def _find(aid, user):
    row = _h["get_db"]().execute(_SELECT + " WHERE a.id=?", (aid,)).fetchone()
    if not row:
        return None
    if _h["is_owner"](user) or row["user_id"] == user["id"]:
        return row
    return None


def tool_list(user, category=None, q=None):
    """Used by Tabi's AI tool. Same access rules as the screens."""
    owner = _h["is_owner"](user)
    out = []
    for r in _query(user, category, q, 40):
        d = _public(r, owner)
        out.append({k: d.get(k) for k in TOOL_FIELDS if k in d})
    return out


def register(app, h):
    """h = dict of helpers from app.py. Call once near the bottom of app.py."""
    _h.clear()
    _h.update(h)
    get_db, login_required, owner_required = h["get_db"], h["login_required"], h["owner_required"]
    is_owner, pin_required = h["is_owner"], h["pin_required"]
    clean, err, parse_json, now = h["clean"], h["err"], h["parse_json"], h["now"]
    device_or_owner = h["device_or_owner"]

    db = sqlite3.connect(h["database"], timeout=20)
    db.execute("""CREATE TABLE IF NOT EXISTS appliances(
      id INTEGER PRIMARY KEY, owner_id INTEGER, user_id INTEGER, name TEXT, category TEXT,
      model_number TEXT, batch_number TEXT, serial_number TEXT UNIQUE, claim_hash TEXT,
      room TEXT, notes TEXT, power_state TEXT DEFAULT 'unknown', desired_state TEXT,
      watts REAL, voltage REAL, battery_pct REAL, temperature REAL, firmware TEXT,
      last_seen TEXT, claimed_at TEXT, created_at TEXT)""")
    db.execute("""CREATE TABLE IF NOT EXISTS appliance_commands(
      id INTEGER PRIMARY KEY, appliance_id INTEGER, user_id INTEGER, command TEXT,
      status TEXT DEFAULT 'queued', result TEXT DEFAULT '', created_at TEXT)""")
    db.execute("CREATE TABLE IF NOT EXISTS claim_attempts(user_id INTEGER PRIMARY KEY, fails INTEGER DEFAULT 0, locked_until TEXT)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_appl_user ON appliances(user_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_appl_mb ON appliances(model_number,batch_number)")
    db.commit()
    db.close()

    @app.route("/api/appliances")
    @login_required
    def appl_list():
        u = g.user
        owner = is_owner(u)
        rows = _query(u, request.args.get("category"), request.args.get("q"), 200)
        return jsonify({"success": True, "is_owner": owner, "categories": CATEGORIES,
                        "appliances": [_public(r, owner) for r in rows]})

    @app.route("/api/appliances", methods=["POST"])
    @owner_required
    @pin_required
    def appl_create():
        u = g.user
        d = parse_json()
        db = get_db()
        name = clean(d.get("name"), 100) or "Appliance"
        category = d.get("category") if d.get("category") in CATEGORIES else "other"
        model, batch = _norm(clean(d.get("model_number"), 40)), _norm(clean(d.get("batch_number"), 40))
        if not (_ok_id(model) and _ok_id(batch)):
            return err("Enter a model number and a batch number (letters, numbers, - . / only).")
        serial = _norm(clean(d.get("serial_number"), 60))
        if serial:
            if not _ok_id(serial, 60):
                return err("Serial number can only use letters, numbers, - . /")
            if db.execute("SELECT id FROM appliances WHERE serial_number=?", (serial,)).fetchone():
                return err("That serial number is already registered.", 409)
        else:
            n = db.execute("SELECT COUNT(*) FROM appliances WHERE model_number=? AND batch_number=?",
                           (model, batch)).fetchone()[0] + 1
            while True:
                serial = f"{model}-{batch}-{n:04d}".replace(" ", "")
                if not db.execute("SELECT id FROM appliances WHERE serial_number=?", (serial,)).fetchone():
                    break
                n += 1
        user_id, claimed_at = None, None
        email = clean(d.get("customer_email"), 254).lower()
        if email:
            cu = db.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()
            if not cu:
                return err("No customer account with that email. Leave it empty and give the customer the claim code instead.")
            user_id, claimed_at = cu["id"], now()
        code = _new_code()
        stamp = now()
        cur = db.execute(
            """INSERT INTO appliances(owner_id,user_id,name,category,model_number,batch_number,serial_number,
               claim_hash,room,notes,claimed_at,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (u["id"], user_id, name, category, model, batch, serial, None if user_id else _code_hash(code),
             clean(d.get("room"), 60), clean(d.get("notes"), 500), claimed_at, stamp))
        db.commit()
        row = db.execute(_SELECT + " WHERE a.id=?", (cur.lastrowid,)).fetchone()
        out = {"success": True, "appliance": _public(row, True),
               "message": "Appliance registered."}
        if not user_id:
            out["claim_code"] = code
            out["message"] = "Appliance registered. Write the claim code on the product label now. It is shown only once."
        return jsonify(out)

    @app.route("/api/appliances/<int:aid>")
    @login_required
    def appl_detail(aid):
        u = g.user
        row = _find(aid, u)
        if not row:
            return err("Appliance not found.", 404)
        cmds = get_db().execute(
            "SELECT command,status,result,created_at FROM appliance_commands WHERE appliance_id=? ORDER BY id DESC LIMIT 10",
            (aid,)).fetchall()
        return jsonify({"success": True, "appliance": _public(row, is_owner(u)), "commands": [dict(c) for c in cmds]})

    @app.route("/api/appliances/<int:aid>/assign", methods=["POST"])
    @owner_required
    @pin_required
    def appl_assign(aid):
        row = _find(aid, g.user)
        if not row:
            return err("Appliance not found.", 404)
        db = get_db()
        email = clean(parse_json().get("customer_email"), 254).lower()
        if email:
            cu = db.execute("SELECT id,name FROM users WHERE email=?", (email,)).fetchone()
            if not cu:
                return err("No customer account with that email.")
            db.execute("UPDATE appliances SET user_id=?,claimed_at=?,claim_hash=NULL WHERE id=?", (cu["id"], now(), aid))
            db.commit()
            return jsonify({"success": True, "message": f"Assigned to {cu['name']}."})
        code = _new_code()
        db.execute("UPDATE appliances SET user_id=NULL,claimed_at=NULL,claim_hash=? WHERE id=?", (_code_hash(code), aid))
        db.commit()
        return jsonify({"success": True, "claim_code": code,
                        "message": "Unassigned. A new claim code was made. Write it on the label. It is shown only once."})

    @app.route("/api/appliances/<int:aid>", methods=["DELETE"])
    @owner_required
    @pin_required
    def appl_delete(aid):
        if not _find(aid, g.user):
            return err("Appliance not found.", 404)
        db = get_db()
        db.execute("DELETE FROM appliance_commands WHERE appliance_id=?", (aid,))
        db.execute("DELETE FROM appliances WHERE id=?", (aid,))
        db.commit()
        return jsonify({"success": True, "message": "Appliance removed."})

    @app.route("/api/appliances/claim", methods=["POST"])
    @login_required
    def appl_claim():
        u = g.user
        db = get_db()
        t = datetime.now(timezone.utc)
        att = db.execute("SELECT fails,locked_until FROM claim_attempts WHERE user_id=?", (u["id"],)).fetchone()
        if att and att["locked_until"]:
            try:
                until = datetime.fromisoformat(att["locked_until"])
            except ValueError:
                until = t
            if until > t:
                mins = int((until - t).total_seconds() // 60) + 1
                return err(f"Too many wrong tries. Try again in {mins} minute(s).", 429)
        d = parse_json()
        model, serial = _norm(clean(d.get("model_number"), 40)), _norm(clean(d.get("serial_number"), 60))
        a = db.execute("SELECT * FROM appliances WHERE serial_number=? AND model_number=?", (serial, model)).fetchone()
        if a and a["user_id"] == u["id"]:
            return jsonify({"success": True, "message": "This product is already in your account."})
        ok = bool(a) and bool(a["claim_hash"]) and hmac.compare_digest(_code_hash(d.get("claim_code")), a["claim_hash"])
        if not ok:
            fails = (att["fails"] if att else 0) + 1
            locked = None
            if fails >= MAX_CLAIM_FAILS:
                locked = (t + timedelta(minutes=CLAIM_LOCK_MIN)).isoformat()
                fails = 0
            db.execute("INSERT INTO claim_attempts(user_id,fails,locked_until) VALUES(?,?,?) "
                       "ON CONFLICT(user_id) DO UPDATE SET fails=excluded.fails, locked_until=excluded.locked_until",
                       (u["id"], fails, locked))
            db.commit()
            return err("Those details do not match a product. Check the label and try again.", 403)
        db.execute("UPDATE appliances SET user_id=?,claimed_at=?,claim_hash=NULL WHERE id=?", (u["id"], now(), a["id"]))
        db.execute("INSERT INTO claim_attempts(user_id,fails,locked_until) VALUES(?,0,NULL) "
                   "ON CONFLICT(user_id) DO UPDATE SET fails=0, locked_until=NULL", (u["id"],))
        db.commit()
        return jsonify({"success": True, "message": f"{a['name']} was added to your account."})

    @app.route("/api/appliances/<int:aid>/command", methods=["POST"])
    @login_required
    def appl_command(aid):
        u = g.user
        row = _find(aid, u)
        if not row:
            return err("Appliance not found.", 404)
        if row["category"] not in SWITCHABLE:
            return err("This type of product cannot be switched on or off.")
        cmd = clean(parse_json().get("command"), 10).lower()
        if cmd not in ("on", "off"):
            return err("Command must be on or off.")
        db = get_db()
        db.execute("UPDATE appliances SET desired_state=? WHERE id=?", (cmd, aid))
        online = _status(dict(row)) == "online"
        note = "Waiting for the device to check in."
        db.execute("INSERT INTO appliance_commands(appliance_id,user_id,command,status,result,created_at) VALUES(?,?,?,?,?,?)",
                   (aid, u["id"], cmd, "queued", note, now()))
        db.commit()
        msg = ("Command queued. The device applies it on its next check-in." if online
               else "The device is offline. Your command is saved and will apply when it reconnects.")
        return jsonify({"success": True, "message": msg})

    def _num(d, key, lo, hi):
        v = d.get(key)
        if v is None:
            return None
        v = float(v)
        if not (lo <= v <= hi):
            raise ValueError(key)
        return v

    @app.route("/api/appliance/<serial>/telemetry", methods=["POST"])
    def appl_telemetry(serial):
        if not device_or_owner():
            return err("Device token or owner authentication required.", 401)
        db = get_db()
        row = db.execute("SELECT * FROM appliances WHERE serial_number=?", (_norm(clean(serial, 60)),)).fetchone()
        if not row:
            return err("Unknown serial number. Register the appliance first.", 404)
        d = parse_json()
        try:
            watts, volts = _num(d, "watts", 0, 100000), _num(d, "voltage", 0, 1000)
            batt, temp = _num(d, "battery_pct", 0, 100), _num(d, "temperature", -50, 200)
        except (TypeError, ValueError):
            return err("Telemetry values are invalid.")
        state = d.get("power_state")
        if state not in (None, "on", "off"):
            return err("power_state must be on or off.")
        db.execute("""UPDATE appliances SET last_seen=?,
          power_state=COALESCE(?,power_state), watts=COALESCE(?,watts), voltage=COALESCE(?,voltage),
          battery_pct=COALESCE(?,battery_pct), temperature=COALESCE(?,temperature),
          firmware=COALESCE(?,firmware) WHERE id=?""",
                   (now(), state, watts, volts, batt, temp, clean(d.get("firmware"), 40) or None, row["id"]))
        db.execute("UPDATE appliance_commands SET status='delivered',result='Sent to the device.' "
                   "WHERE appliance_id=? AND status='queued'", (row["id"],))
        db.commit()
        return jsonify({"success": True, "desired_state": row["desired_state"]})
