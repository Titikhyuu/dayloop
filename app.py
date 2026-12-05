import csv
import io
import os
import re
import uuid
from datetime import date, datetime, timedelta
from functools import wraps

from bson import ObjectId
from bson.errors import InvalidId
from flask import (Flask, Response, jsonify, redirect, render_template, request,
                   send_from_directory, session)
from pymongo import MongoClient
from pymongo.errors import DuplicateKeyError
from werkzeug.security import check_password_hash, generate_password_hash
from zoneinfo import ZoneInfo

app = Flask(__name__)
# Change this to any long random text before sharing/deploying the project
app.secret_key = os.environ.get("SECRET_KEY", "dayloop-dev-secret-change-me")

# The database address can be set with the MONGO_URI environment variable (for example a MongoDB Atlas link),
# so passwords never have to be written in the code or uploaded to GitHub.
client = MongoClient(os.environ.get("MONGO_URI", "mongodb://localhost:27017"))
db = client["dayloop"]
users = db["users"]
routines = db["routines"]
logs = db["logs"]
users.create_index("email", unique=True)

DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
DEFAULT_DURATION = 30      # minutes, used when a routine has no duration yet
MAX_BACKFILL_DAYS = 90     # how far back a past day can be filled in
MAX_AHEAD_DAYS = 30        # how far ahead the Today page can preview upcoming days
MAX_STEPS = 20             # most checklist steps one routine can have
# Used for accounts that have not chosen a time zone yet (the browser sets one on the first visit).
DEFAULT_TZ = os.environ.get("DEFAULT_TZ", "UTC")


# ---------- helpers ----------
def serialize(doc):
    doc["_id"] = str(doc["_id"])
    if "created_at" in doc:
        doc["created_at"] = doc["created_at"].isoformat()
    return doc


def is_due(routine, day):
    """Is this routine scheduled on this date? Repeat is "daily", a list of day names, or "once" (one date)."""
    repeat = routine.get("repeat", "daily")
    if repeat == "once":
        return routine.get("date") == day.isoformat()
    return repeat == "daily" or DAYS[day.weekday()] in repeat


def days_of(repeat):
    """Turn a repeat rule ("daily" or ["mon", "wed"]) into a set of day names."""
    if repeat == "daily":
        return set(DAYS)
    if repeat == "once":
        return set()
    return {d for d in repeat if d in DAYS}


def paused_on(routine, d, ignore_by=None):
    """Was this routine paused on date d? Pauses are stored as ranges [from, to) so history stays correct.
    A pause can carry "by": the id of the routine that caused it (ignore_by skips those)."""
    iso = d.isoformat()
    for p in routine.get("paused_ranges", []):
        if ignore_by and p.get("by") == ignore_by:
            continue
        if p.get("days") and DAYS[d.weekday()] not in p["days"]:   # a weekly pause only covers its own weekdays
            continue
        if p["from"] <= iso and (p.get("to") is None or iso < p["to"]):
            return True
    return False


def paused_weekday(routine, day_key, today, ignore_by=None):
    """Is this routine paused every week on this weekday (because another routine took its slot)?"""
    for p in routine.get("paused_ranges", []):
        if ignore_by and p.get("by") == ignore_by:
            continue
        if day_key in (p.get("days") or []) and (p.get("to") is None or p["to"] > today.isoformat()):
            return True
    return False


def to_minutes(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def fmt_minutes(m):
    return f"{m // 60:02d}:{m % 60:02d}"


def get_tz(name):
    """A ZoneInfo for an IANA name like "Asia/Kolkata", or None if it is unknown.
    On Windows this needs the tzdata package (pip install tzdata)."""
    try:
        return ZoneInfo(str(name))
    except Exception:
        return None


def current_tz_name():
    """The logged-in user's time zone name (cached in the session)."""
    name = session.get("tz")
    if not name:
        try:
            user = users.find_one({"_id": ObjectId(session["user_id"])}, {"timezone": 1})
        except InvalidId:
            user = None
        name = (user or {}).get("timezone") or DEFAULT_TZ
        session["tz"] = name
    return name


def now_local():
    """The current date and time for the logged-in user, in their time zone."""
    tz = get_tz(current_tz_name())
    return datetime.now(tz) if tz else datetime.now()


def today_local():
    return now_local().date()


def now_local_naive():
    """Local wall-clock time without a zone, the way dates are stored in the database."""
    return now_local().replace(tzinfo=None)


def parse_day(value, ahead=0):
    """A YYYY-MM-DD string sent by the page. Empty means today. None if invalid, too old, or more than
    `ahead` days in the future (ticking, skipping and notes allow no future days; previews allow some)."""
    today = today_local()
    if not value:
        return today
    try:
        d = date.fromisoformat(str(value))
    except ValueError:
        return None
    if d > today + timedelta(days=ahead) or d < today - timedelta(days=MAX_BACKFILL_DAYS):
        return None
    return d


def clean_note(value):
    return " ".join(str(value or "").split())[:200]


def by_category(mine, category):
    return [r for r in mine if r.get("category", "general") == category] if category else mine


def login_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            return jsonify({"error": "login required"}), 401
        return f(*args, **kwargs)
    return wrapper


def get_owned(routine_id):
    """Return the routine only if it belongs to the logged-in user."""
    try:
        oid = ObjectId(routine_id)
    except InvalidId:
        return None
    return routines.find_one({"_id": oid, "user_id": session["user_id"]})


# ---------- pages ----------
@app.route("/")
def home():
    if "user_id" not in session:
        return redirect("/login")
    return render_template("index.html")


@app.route("/login")
def login_page():
    if "user_id" in session:
        return redirect("/")
    return render_template("auth.html")


# ---------- PWA files (must be served from the site root) ----------
@app.route("/service-worker.js")
def service_worker():
    resp = send_from_directory("static", "service-worker.js", mimetype="application/javascript")
    resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.route("/manifest.webmanifest")
def manifest():
    return send_from_directory("static", "manifest.webmanifest", mimetype="application/manifest+json")


@app.route("/offline")
def offline():
    return render_template("offline.html")


# ---------- auth API ----------
@app.route("/api/signup", methods=["POST"])
def signup():
    data = request.get_json() or {}
    name = data.get("name", "").strip()
    email = data.get("email", "").strip().lower()
    password = data.get("password", "")
    if not name or "@" not in email or len(password) < 6:
        return jsonify({"error": "Enter your name, a valid email and a password of 6+ characters."}), 400
    if users.find_one({"email": email}):
        return jsonify({"error": "An account with this email already exists."}), 409
    result = users.insert_one({
        "name": name,
        "email": email,
        "password_hash": generate_password_hash(password),
        "created_at": datetime.now(),
    })
    session["user_id"] = str(result.inserted_id)
    session["name"] = name
    session["tz"] = DEFAULT_TZ
    return jsonify({"ok": True}), 201


@app.route("/api/login", methods=["POST"])
def login():
    data = request.get_json() or {}
    email = data.get("email", "").strip().lower()
    user = users.find_one({"email": email})
    if not user or not check_password_hash(user["password_hash"], data.get("password", "")):
        return jsonify({"error": "Wrong email or password."}), 401
    session["user_id"] = str(user["_id"])
    session["name"] = user["name"]
    session["tz"] = user.get("timezone") or DEFAULT_TZ
    return jsonify({"ok": True})


@app.route("/api/logout", methods=["POST"])
def logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/me")
@login_required
def me():
    try:
        user = users.find_one({"_id": ObjectId(session["user_id"])}, {"name": 1, "timezone": 1})
    except InvalidId:
        user = None
    if not user:  # the account was removed while the user was logged in
        session.clear()
        return jsonify({"error": "login required"}), 401
    tz = user.get("timezone") or DEFAULT_TZ
    session["tz"] = tz
    session["name"] = user["name"]
    return jsonify({"name": user["name"], "timezone": tz, "timezone_set": bool(user.get("timezone")),
                    "today": today_local().isoformat()})


# ---------- account settings ----------
def account_user():
    """The logged-in user's document, or None (and the session is cleared) if it no longer exists."""
    try:
        user = users.find_one({"_id": ObjectId(session["user_id"])})
    except InvalidId:
        user = None
    if not user:
        session.clear()
    return user


@app.route("/api/account", methods=["GET"])
@login_required
def get_account():
    user = account_user()
    if not user:
        return jsonify({"error": "login required"}), 401
    return jsonify({"name": user["name"], "email": user["email"],
                    "timezone": user.get("timezone") or DEFAULT_TZ, "timezone_set": bool(user.get("timezone"))})


@app.route("/api/account", methods=["PUT"])
@login_required
def update_account():
    """Change name, email and/or time zone. Only the fields that are sent are changed."""
    user = account_user()
    if not user:
        return jsonify({"error": "login required"}), 401
    data = request.get_json(silent=True) or {}
    change = {}
    if "name" in data:
        name = " ".join(str(data["name"]).split())[:60]
        if not name:
            return jsonify({"error": "Enter your name."}), 400
        change["name"] = name
    if "email" in data:
        email = str(data["email"]).strip().lower()
        if "@" not in email or len(email) > 120:
            return jsonify({"error": "Enter a valid email address."}), 400
        if email != user["email"] and users.find_one({"email": email}):
            return jsonify({"error": "An account with this email already exists."}), 409
        change["email"] = email
    if "timezone" in data:
        tz = str(data["timezone"]).strip()
        if not tz or len(tz) > 64 or get_tz(tz) is None:
            if get_tz("UTC") is None:
                return jsonify({"error": "This server has no time zone data. Run: pip install tzdata"}), 400
            return jsonify({"error": "Unknown time zone."}), 400
        change["timezone"] = tz
    if change:
        try:
            users.update_one({"_id": user["_id"]}, {"$set": change})
        except DuplicateKeyError:
            return jsonify({"error": "An account with this email already exists."}), 409
    if "name" in change:
        session["name"] = change["name"]
    if "timezone" in change:
        session["tz"] = change["timezone"]
    user.update(change)
    return jsonify({"name": user["name"], "email": user["email"],
                    "timezone": user.get("timezone") or DEFAULT_TZ, "timezone_set": bool(user.get("timezone")),
                    "today": today_local().isoformat()})


# Wrong passwords answer 400, not 401: the page treats 401 as "you were signed out".
@app.route("/api/account/password", methods=["POST"])
@login_required
def change_password():
    user = account_user()
    if not user:
        return jsonify({"error": "login required"}), 401
    data = request.get_json(silent=True) or {}
    if not check_password_hash(user["password_hash"], str(data.get("current") or "")):
        return jsonify({"error": "Your current password is wrong."}), 400
    new = str(data.get("new") or "")
    if len(new) < 6:
        return jsonify({"error": "The new password needs 6 or more characters."}), 400
    users.update_one({"_id": user["_id"]}, {"$set": {"password_hash": generate_password_hash(new)}})
    return jsonify({"ok": True})


@app.route("/api/account", methods=["DELETE"])
@login_required
def delete_account():
    """Permanently removes the account with all of its routines and history."""
    user = account_user()
    if not user:
        return jsonify({"error": "login required"}), 401
    data = request.get_json(silent=True) or {}
    if not check_password_hash(user["password_hash"], str(data.get("password") or "")):
        return jsonify({"error": "That password is wrong."}), 400
    uid = str(user["_id"])
    logs.delete_many({"user_id": uid})
    routines.delete_many({"user_id": uid})
    users.delete_one({"_id": user["_id"]})
    session.clear()
    return jsonify({"ok": True})


# ---------- routines API (always scoped to the logged-in user) ----------
def read_routine_input(data, existing=None):
    """Validate and clean the routine fields sent by the page. Returns (fields, error).
    repeat is "daily", a list of day names, or "once" together with a date (YYYY-MM-DD).
    """
    title = (data.get("title") or "").strip()
    if not title:
        return None, "Title is required."

    time = str(data.get("time") or "08:00")
    if not TIME_RE.match(time):
        return None, "Enter a valid time."

    try:
        duration = int(data.get("duration") or DEFAULT_DURATION)
    except (TypeError, ValueError):
        return None, "Duration must be a number of minutes."
    if not 5 <= duration <= 720:
        return None, "Duration must be between 5 minutes and 12 hours."

    repeat = data.get("repeat", "daily")
    when = None
    if repeat == "once":
        try:
            when = date.fromisoformat(str(data.get("date") or ""))
        except ValueError:
            return None, "Choose a valid date."
        today = today_local()
        keeps_old_date = existing is not None and existing.get("date") == when.isoformat()
        if when < today and not keeps_old_date:
            return None, "Choose today or a later date."
        if when > today + timedelta(days=3 * 365):
            return None, "Choose a date within the next 3 years."
    elif repeat != "daily":
        chosen = set(repeat) if isinstance(repeat, list) else set()
        repeat = [d for d in DAYS if d in chosen]  # keep valid day names, in week order
        if not repeat:
            return None, "Pick at least one valid day."

    steps = []
    raw_steps = data.get("steps")
    if isinstance(raw_steps, list):
        if len(raw_steps) > MAX_STEPS:
            return None, f"A checklist can have up to {MAX_STEPS} steps."
        known = {st["id"] for st in (existing or {}).get("steps", [])}   # keep ids so past progress still matches
        seen = set()
        for item in raw_steps:
            if not isinstance(item, dict):
                continue
            text = " ".join(str(item.get("text") or "").split())[:80]
            if not text:
                continue
            sid = str(item.get("id") or "")
            if sid not in known or sid in seen:
                sid = uuid.uuid4().hex[:8]
            seen.add(sid)
            steps.append({"id": sid, "text": text})

    # The user types the category themselves: trim extra spaces, lowercase it so "Fitness" and
    # "fitness" are the same category, cap it at 30 characters, and fall back to "general" if empty.
    category = " ".join(str(data.get("category") or "").split()).lower()[:30] or "general"
    fields = {
        "title": title,
        "category": category,
        "time": time,
        "duration": duration,
        "repeat": repeat,
    }
    if when:
        fields["date"] = when.isoformat()
    if steps:
        fields["steps"] = steps
    return fields, None


def describe_day(d):
    return d.strftime("%a %d %b %Y")


def clash_detail(fields, other, today, ignore_by=None):
    """How two routines overlap, or None. Returns {"label": text, "date": iso or None, "days": [names] or None}.
    A routine that is paused on a date, or on a weekday, does not overlap anything then."""
    mine_once, other_once = fields["repeat"] == "once", other.get("repeat") == "once"
    if mine_once and other_once:
        if fields["date"] != other.get("date"):
            return None
        d = date.fromisoformat(fields["date"])
        if paused_on(other, d, ignore_by):
            return None
        return {"label": describe_day(d), "date": d.isoformat(), "days": None}
    if mine_once or other_once:
        one, repeating = (fields, other) if mine_once else (other, fields)
        d = date.fromisoformat(one["date"])
        if d < today or paused_on(other, d, ignore_by):  # a past date, or a paused one, blocks nothing
            return None
        if DAYS[d.weekday()] not in days_of(repeating["repeat"]):
            return None
        return {"label": describe_day(d), "date": d.isoformat(), "days": None}
    shared = [d for d in DAYS if d in days_of(fields["repeat"]) and d in days_of(other.get("repeat", "daily"))
              and not paused_weekday(other, d, today, ignore_by)]
    if not shared:
        return None
    return {"label": ", ".join(d.title() for d in shared), "date": None, "days": shared}


def clash_fields(routine):
    """The parts of a saved routine that clash checking needs."""
    return {"time": routine["time"], "duration": routine.get("duration", DEFAULT_DURATION),
            "repeat": routine.get("repeat", "daily"), "date": routine.get("date")}


def span_text(routine):
    start = to_minutes(routine["time"])
    end = min(start + routine.get("duration", DEFAULT_DURATION), 1440)
    return f"{fmt_minutes(start)}-{fmt_minutes(end)}"


def find_clashes(fields, exclude_id=None, ignore_pauses_by=None):
    """Every other routine that overlaps in time on a shared day or date, as [(routine, detail), ...].
    Two routines overlap when their time ranges (start to start + duration) cross.
    Routines that are paused, or paused on that date or weekday, never block anything."""
    today = today_local()
    start = to_minutes(fields["time"])
    end = min(start + fields["duration"], 1440)
    query = {"user_id": session["user_id"], "active": True, "paused": {"$ne": True}}
    if exclude_id is not None:
        query["_id"] = {"$ne": exclude_id}  # when editing, ignore the routine itself
    found = []
    for other in routines.find(query):
        o_start = to_minutes(other["time"])
        o_end = min(o_start + other.get("duration", DEFAULT_DURATION), 1440)
        if start >= o_end or o_start >= end:
            continue
        detail = clash_detail(fields, other, today, ignore_pauses_by)
        if detail:
            found.append((other, detail))
    return found


def clash_message(fields, other, where):
    start = to_minutes(fields["time"])
    end = min(start + fields["duration"], 1440)
    return (f'"{other["title"]}" ({span_text(other)}) overlaps with this routine '
            f'({fmt_minutes(start)}-{fmt_minutes(end)}) on {where}. '
            "Change the time, duration or day, or delete the other one.")


def clash_response(fields, found):
    """409 reply for a clash. The page asks Yes / No: Yes sends the request again with pause_conflicts,
    which pauses the routines it overlaps, only on the dates or weekdays where they overlap."""
    other, detail = found[0]
    return jsonify({"error": clash_message(fields, other, detail["label"]), "needs_confirm": True,
                    "clashes": [{"title": o["title"], "time": span_text(o), "where": d["label"]}
                                for o, d in found]}), 409


def pause_others_on(found, by_id):
    """Pause the overlapping routines only where they overlap: one date, or the shared weekdays every week.
    They carry on as normal at other times. Each pause remembers which routine caused it (by)."""
    today_iso = today_local().isoformat()
    for other, detail in found:
        kept = [r for r in other.get("paused_ranges", []) if r.get("by") != by_id]   # drop this routine's older pauses
        if detail["date"]:
            nxt = (date.fromisoformat(detail["date"]) + timedelta(days=1)).isoformat()
            new = {"from": detail["date"], "to": nxt, "by": by_id}
        else:
            new = {"from": today_iso, "to": None, "days": detail["days"], "by": by_id}
        routines.update_one({"_id": other["_id"]}, {"$set": {"paused_ranges": kept + [new]}})


def release_pauses_by(by_id):
    """Undo the pauses a routine caused (it was deleted, moved, paused itself, or changed)."""
    routines.update_many({"user_id": session["user_id"]}, {"$pull": {"paused_ranges": {"by": by_id}}})


def release_pauses_on(routine_oid):
    """A routine that is being saved or resumed takes priority again: remove the pauses others put on it."""
    routines.update_one({"_id": routine_oid}, {"$pull": {"paused_ranges": {"by": {"$exists": True}}}})


@app.route("/api/routines", methods=["POST"])
@login_required
def add_routine():
    data = request.get_json() or {}
    fields, error = read_routine_input(data)
    if error:
        return jsonify({"error": error}), 400
    found = find_clashes(fields)
    if found and not data.get("pause_conflicts"):
        return clash_response(fields, found)
    routine = {"user_id": session["user_id"], **fields, "active": True, "paused": False,
               "paused_ranges": [], "created_at": now_local_naive()}
    routine["_id"] = routines.insert_one(routine).inserted_id
    if found:
        pause_others_on(found, str(routine["_id"]))
    return jsonify(serialize(routine)), 201


@app.route("/api/routines/<routine_id>", methods=["PUT"])
@login_required
def update_routine(routine_id):
    routine = get_owned(routine_id)
    if not routine:
        return jsonify({"error": "Not found"}), 404
    data = request.get_json() or {}
    fields, error = read_routine_input(data, existing=routine)
    if error:
        return jsonify({"error": error}), 400
    rid = str(routine["_id"])
    same_slot = (routine.get("repeat") == fields["repeat"] and routine.get("date") == fields.get("date")
                 and routine.get("time") == fields["time"]
                 and routine.get("duration", DEFAULT_DURATION) == fields["duration"])
    found = []
    if not same_slot:   # a new day, date or time: check again, and re-ask about anything it would now overlap
        if not routine.get("paused"):
            found = find_clashes(fields, exclude_id=routine["_id"], ignore_pauses_by=rid)
            if found and not data.get("pause_conflicts"):
                return clash_response(fields, found)
        release_pauses_by(rid)
        release_pauses_on(routine["_id"])
        if found:
            pause_others_on(found, rid)
    change = {"$set": fields}
    gone = [k for k in ("date", "weekly_target", "steps") if k not in fields]  # no longer one-time / no checklist
    if gone:
        change["$unset"] = {k: "" for k in gone}
        for k in gone:
            routine.pop(k, None)
    routines.update_one({"_id": routine["_id"]}, change)
    routine.update(fields)
    return jsonify(serialize(routine))


@app.route("/api/routines", methods=["GET"])
@login_required
def list_routines():
    docs = routines.find({"user_id": session["user_id"], "active": True}).sort("time", 1)
    return jsonify([serialize(d) for d in docs])


@app.route("/api/routines/today", methods=["GET"])
@login_required
def today_routines():
    """Routines for today, for a recent past day (so it can be filled in), or for an upcoming day
    (a read-only preview) when ?date=YYYY-MM-DD is given."""
    uid = session["user_id"]
    d = parse_day(request.args.get("date"), ahead=MAX_AHEAD_DAYS)
    if d is None:
        return jsonify({"error": "Choose a date from the last 90 days up to 30 days ahead."}), 400
    log_by_routine = {l["routine_id"]: l for l in logs.find({"user_id": uid, "date": d.isoformat()})}
    items = []
    for doc in routines.find({"user_id": uid, "active": True}).sort("time", 1):
        if doc["created_at"].date() > d or paused_on(doc, d) or not is_due(doc, d):
            continue
        rid = str(doc["_id"])
        log = log_by_routine.get(rid)
        status = log.get("status") if log else None
        steps = doc.get("steps") or []
        ticked = set((log or {}).get("steps_done", []))
        doc = serialize(doc)
        if steps:   # a finished routine has every step ticked
            doc["steps"] = [{"id": st["id"], "text": st["text"], "done": status == "done" or st["id"] in ticked}
                            for st in steps]
        doc["done"] = status == "done"
        doc["skipped"] = status == "skipped"
        doc["note"] = (log or {}).get("note", "")
        items.append(doc)
    return jsonify(items)


def checked_log_request(routine_id):
    """Shared checks for complete / skip / undo / note. Returns (routine, day, data, error_response)."""
    routine = get_owned(routine_id)
    if not routine:
        return None, None, None, (jsonify({"error": "Not found"}), 404)
    data = request.get_json(silent=True) or {}
    d = parse_day(data.get("date"))
    if d is None:
        return None, None, None, (jsonify({"error": "Choose today or a recent past date."}), 400)
    if routine["created_at"].date() > d:
        return None, None, None, (jsonify({"error": "That routine did not exist yet on that day."}), 400)
    return routine, d, data, None


def set_status(routine, d, status, data):
    fields = {"status": status, "completed_at": now_local_naive()}
    if status == "done" and routine.get("steps"):
        fields["steps_done"] = [st["id"] for st in routine["steps"]]   # ticking the routine ticks every step
    if "note" in data:
        fields["note"] = clean_note(data.get("note"))
    logs.update_one(
        {"user_id": session["user_id"], "routine_id": str(routine["_id"]), "date": d.isoformat()},
        {"$set": fields},
        upsert=True,
    )


@app.route("/api/routines/<routine_id>/complete", methods=["POST"])
@login_required
def complete_routine(routine_id):
    routine, d, data, err = checked_log_request(routine_id)
    if err:
        return err
    set_status(routine, d, "done", data)
    return jsonify({"status": "done"})


@app.route("/api/routines/<routine_id>/step", methods=["POST"])
@login_required
def toggle_step(routine_id):
    """Tick or untick one checklist step for a day. When every step is ticked the routine is done;
    unticking a step on a finished routine makes it 'in progress' again."""
    routine, d, data, err = checked_log_request(routine_id)
    if err:
        return err
    step_ids = [st["id"] for st in routine.get("steps") or []]
    sid = str(data.get("step_id") or "")
    if sid not in step_ids:
        return jsonify({"error": "Unknown step."}), 404
    key = {"user_id": session["user_id"], "routine_id": str(routine["_id"]), "date": d.isoformat()}
    log = logs.find_one(key) or {}
    if log.get("status") == "done":
        ticked = set(step_ids)
    else:
        ticked = {i for i in log.get("steps_done", []) if i in step_ids}
    if data.get("checked"):
        ticked.add(sid)
    else:
        ticked.discard(sid)
    note = clean_note(data["note"]) if "note" in data else log.get("note", "")
    if not ticked and not note:   # nothing left to remember for this day
        logs.delete_one(key)
        return jsonify({"status": "pending", "steps_done": []})
    status = "done" if len(ticked) == len(step_ids) else "progress"
    logs.update_one(key, {"$set": {"status": status, "steps_done": sorted(ticked), "note": note,
                                   "completed_at": now_local_naive()}}, upsert=True)
    return jsonify({"status": status, "steps_done": sorted(ticked)})


@app.route("/api/routines/<routine_id>/skip", methods=["POST"])
@login_required
def skip_routine(routine_id):
    """Skipping a day (sick, travelling) does not count as missed and does not break the streak."""
    routine, d, data, err = checked_log_request(routine_id)
    if err:
        return err
    set_status(routine, d, "skipped", data)
    return jsonify({"status": "skipped"})


@app.route("/api/routines/<routine_id>/undo", methods=["POST"])
@login_required
def undo_routine(routine_id):
    routine, d, data, err = checked_log_request(routine_id)
    if err:
        return err
    logs.delete_one({"user_id": session["user_id"], "routine_id": str(routine["_id"]), "date": d.isoformat()})
    return jsonify({"status": "pending"})


@app.route("/api/routines/<routine_id>/note", methods=["POST"])
@login_required
def note_routine(routine_id):
    routine, d, data, err = checked_log_request(routine_id)
    if err:
        return err
    res = logs.update_one(
        {"user_id": session["user_id"], "routine_id": str(routine["_id"]), "date": d.isoformat()},
        {"$set": {"note": clean_note(data.get("note"))}})
    if not res.matched_count:
        return jsonify({"error": "Mark it done or skipped first."}), 404
    return jsonify({"ok": True})


@app.route("/api/routines/<routine_id>/pause", methods=["POST"])
@login_required
def pause_routine(routine_id):
    """Pause from today on. Past days keep their history; paused days are not counted as missed.
    Routines this one had paused to take their slot get that time back."""
    routine = get_owned(routine_id)
    if not routine:
        return jsonify({"error": "Not found"}), 404
    if not routine.get("paused"):
        release_pauses_by(routine_id)
        ranges = routine.get("paused_ranges", []) + [{"from": today_local().isoformat(), "to": None}]
        routines.update_one({"_id": routine["_id"]}, {"$set": {"paused": True, "paused_ranges": ranges}})
    return jsonify({"paused": True})


@app.route("/api/routines/<routine_id>/resume", methods=["POST"])
@login_required
def resume_routine(routine_id):
    """Resume a paused routine. If something else took its time slot meanwhile, the page asks Yes / No
    and Yes pauses that other routine where they overlap."""
    routine = get_owned(routine_id)
    if not routine:
        return jsonify({"error": "Not found"}), 404
    if routine.get("paused"):
        data = request.get_json(silent=True) or {}
        fields = clash_fields(routine)
        found = find_clashes(fields, exclude_id=routine["_id"])
        if found and not data.get("pause_conflicts"):
            return clash_response(fields, found)
        today_iso = today_local().isoformat()
        ranges = routine.get("paused_ranges", [])
        for p in ranges:
            if p.get("to") is None and not p.get("days"):   # the pause being ended; weekly pauses by others are cleared below
                p["to"] = today_iso
        routines.update_one({"_id": routine["_id"]}, {"$set": {"paused": False, "paused_ranges": ranges}})
        release_pauses_on(routine["_id"])
        if found:
            pause_others_on(found, str(routine["_id"]))
    return jsonify({"paused": False})


@app.route("/api/routines/<routine_id>", methods=["DELETE"])
@login_required
def delete_routine(routine_id):
    routine = get_owned(routine_id)
    if not routine:
        return jsonify({"error": "Not found"}), 404
    release_pauses_by(routine_id)
    routines.delete_one({"_id": routine["_id"]})
    logs.delete_many({"user_id": session["user_id"], "routine_id": routine_id})
    return jsonify({"deleted": routine_id})


# ---------- export ----------
def safe_cell(value):
    """Stop spreadsheet programs from treating text as a formula."""
    s = str(value or "")
    return "'" + s if s[:1] in ("=", "+", "-", "@", "\t", "\r") else s


@app.route("/api/export.csv")
@login_required
def export_csv():
    uid = session["user_id"]
    mine = {str(r["_id"]): r for r in routines.find({"user_id": uid})}
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["date", "routine", "category", "status", "steps", "note", "logged_at"])
    for l in logs.find({"user_id": uid}).sort("date", 1):
        r = mine.get(l["routine_id"])
        if not r:
            continue
        logged = l["completed_at"].isoformat(timespec="seconds") if l.get("completed_at") else ""
        step_ids = {st["id"] for st in r.get("steps") or []}
        got = len(step_ids) if l.get("status") == "done" else len(step_ids & set(l.get("steps_done", [])))
        writer.writerow([l["date"], safe_cell(r["title"]), safe_cell(r.get("category", "general")),
                         l.get("status", ""), f"{got}/{len(step_ids)}" if step_ids else "",
                         safe_cell(l.get("note", "")), logged])
    return Response("\ufeff" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=dayloop-history.csv"})


# ---------- progress ----------
# ---------- progress helpers (shared by /api/stats and /api/summary) ----------
def load_history(uid):
    """The user's active routines, and two maps of date -> set of routine ids: completed and skipped."""
    mine = list(routines.find({"user_id": uid, "active": True}))
    done_by_day, skipped_by_day = {}, {}
    for l in logs.find({"user_id": uid}):
        status = l.get("status")
        if status == "done":
            done_by_day.setdefault(l["date"], set()).add(l["routine_id"])
        elif status == "skipped":
            skipped_by_day.setdefault(l["date"], set()).add(l["routine_id"])
    return mine, done_by_day, skipped_by_day


def day_counts(mine, done_by_day, skipped_by_day, d, today, now_hhmm):
    """Routines scheduled on day d, how many were done, and how many are still to come today.
    A routine counts from the day it was created. Paused days and skipped routines
    are left out. Today only counts a routine once its time has
    arrived (or it is done), so the morning is not treated as 'missed'."""
    done_ids = done_by_day.get(d.isoformat(), set())
    skipped_ids = skipped_by_day.get(d.isoformat(), set())
    due = [r for r in mine
           if r["created_at"].date() <= d and is_due(r, d)
           and not paused_on(r, d) and str(r["_id"]) not in skipped_ids]
    upcoming = 0
    if d == today:
        kept = [r for r in due if str(r["_id"]) in done_ids or r["time"] <= now_hhmm]
        upcoming = len(due) - len(kept)
        due = kept
    done = sum(1 for r in due if str(r["_id"]) in done_ids)
    return due, done, upcoming, done_ids


def rate_of(chunk):
    total_due = sum(x["due"] for x in chunk)
    total_done = sum(x["done"] for x in chunk)
    return round(total_done / total_due * 100) if total_due else None


def category_rates(all_mine, done_by_day, skipped_by_day, today, now_hhmm):
    """Completion rate per category over the last 28 days."""
    cats = {}
    for i in range(27, -1, -1):
        d = today - timedelta(days=i)
        due, _, _, done_ids = day_counts(all_mine, done_by_day, skipped_by_day, d, today, now_hhmm)
        for r in due:
            c = cats.setdefault(r.get("category", "general"),
                                {"category": r.get("category", "general"), "due": 0, "done": 0})
            c["due"] += 1
            if str(r["_id"]) in done_ids:
                c["done"] += 1
    out = [dict(c, rate=round(c["done"] / c["due"] * 100)) for c in cats.values() if c["due"]]
    return sorted(out, key=lambda c: (c["rate"], c["category"]))


def count_perfect_weeks(all_mine, done_by_day, skipped_by_day, today, now_hhmm):
    """Finished weeks (Mon-Sun) where every scheduled routine was done, with at least 3 scheduled."""
    if not all_mine:
        return 0
    first = min(r["created_at"].date() for r in all_mine)
    last_monday = today - timedelta(days=today.weekday())
    monday = max(first - timedelta(days=first.weekday()), last_monday - timedelta(weeks=156))
    perfect = 0
    while monday < last_monday:
        due = done = 0
        for i in range(7):
            dd, dn, _, _ = day_counts(all_mine, done_by_day, skipped_by_day,
                                      monday + timedelta(days=i), today, now_hhmm)
            due += len(dd)
            done += dn
        if due >= 3 and done == due:
            perfect += 1
        monday += timedelta(weeks=1)
    return perfect


BADGES = [
    ("first", "First step", "Complete a routine", "total", 1),
    ("done10", "Getting going", "Complete 10 routines", "total", 10),
    ("done50", "Fifty strong", "Complete 50 routines", "total", 50),
    ("done100", "Century", "Complete 100 routines", "total", 100),
    ("done500", "Habit machine", "Complete 500 routines", "total", 500),
    ("streak3", "Warming up", "Reach a 3-day streak", "streak", 3),
    ("streak7", "One full week", "Reach a 7-day streak", "streak", 7),
    ("streak30", "Unstoppable", "Reach a 30-day streak", "streak", 30),
    ("streak100", "Legend", "Reach a 100-day streak", "streak", 100),
    ("perfectweek", "Perfect week", "Finish a week with every routine done (3 or more)", "perfect", 1),
]


def build_achievements(uid, today, total_done, longest, perfect_weeks):
    """Badge progress. Once earned, a badge is remembered on the user so it never disappears."""
    values = {"total": total_done, "streak": longest, "perfect": perfect_weeks}
    items = []
    for bid, name, desc, kind, goal in BADGES:
        value = values[kind]
        items.append({"id": bid, "name": name, "desc": desc, "goal": goal,
                      "value": min(value, goal), "earned": value >= goal})
    try:
        oid = ObjectId(uid)
    except InvalidId:
        return items
    saved = (users.find_one({"_id": oid}, {"achievements": 1}) or {}).get("achievements", {})
    fresh = {a["id"]: today.isoformat() for a in items if a["earned"] and a["id"] not in saved}
    if fresh:
        users.update_one({"_id": oid}, {"$set": {"achievements." + k: v for k, v in fresh.items()}})
        saved = {**saved, **fresh}
    for a in items:
        if a["id"] in saved:
            a["earned"] = True
            a["value"] = a["goal"]
            a["earned_on"] = saved[a["id"]]
    return items


@app.route("/api/stats")
@login_required
def stats():
    uid = session["user_id"]
    today = today_local()
    now_hhmm = now_local().strftime("%H:%M")
    category = request.args.get("category", "").strip().lower() or None
    all_mine, done_by_day, skipped_by_day = load_history(uid)
    mine = by_category(all_mine, category)

    # last 28 days, oldest first
    days, due_ids = [], []
    for i in range(27, -1, -1):
        d = today - timedelta(days=i)
        due, done, upcoming, _ = day_counts(mine, done_by_day, skipped_by_day, d, today, now_hhmm)
        days.append({"date": d.isoformat(), "weekday": d.weekday(), "label": DAYS[d.weekday()].title(),
                     "due": len(due), "done": done, "upcoming": upcoming})
        due_ids.append([str(r["_id"]) for r in due])

    # per routine over the same 28 days
    per = {str(r["_id"]): {"title": r["title"], "category": r.get("category", "general"),
                           "time": r["time"], "due": 0, "done": 0} for r in mine}
    for day, ids in zip(days, due_ids):
        done_ids = done_by_day.get(day["date"], set())
        for rid in ids:
            per[rid]["due"] += 1
            if rid in done_ids:
                per[rid]["done"] += 1
    routine_stats = []
    for item in per.values():
        if item["due"]:
            item["rate"] = round(item["done"] / item["due"] * 100)
            routine_stats.append(item)

    # per weekday over the same 28 days
    weekday = [{"label": DAYS[i].title(), "due": 0, "done": 0} for i in range(7)]
    for day in days:
        weekday[day["weekday"]]["due"] += day["due"]
        weekday[day["weekday"]]["done"] += day["done"]

    # current streak: consecutive days (ending today) with at least one routine completed.
    # A day that was skipped neither adds to the streak nor breaks it.
    streak, d = 0, today
    if not done_by_day.get(d.isoformat()):
        d -= timedelta(days=1)  # today not started yet: do not break the streak
    for _ in range(3660):
        iso = d.isoformat()
        if done_by_day.get(iso):
            streak += 1
        elif not skipped_by_day.get(iso):
            break
        d -= timedelta(days=1)

    # longest streak ever (skipped days keep a run alive but do not add to it)
    longest, run, prev = 0, 0, None
    for d in sorted(date.fromisoformat(k) for k in set(done_by_day) | set(skipped_by_day)):
        if prev is not None and (d - prev).days != 1:
            run = 0
        if done_by_day.get(d.isoformat()):
            run += 1
            longest = max(longest, run)
        prev = d

    total_done = sum(len(v) for v in done_by_day.values())
    perfect_weeks = count_perfect_weeks(all_mine, done_by_day, skipped_by_day, today, now_hhmm)

    # recent notes
    titles = {str(r["_id"]): r["title"] for r in all_mine}
    notes = []
    for l in logs.find({"user_id": uid, "note": {"$nin": [None, ""]}}).sort(
            [("date", -1), ("completed_at", -1)]).limit(10):
        if l["routine_id"] in titles:
            notes.append({"date": l["date"], "title": titles[l["routine_id"]],
                          "status": l.get("status", "done"), "note": l["note"]})

    last7 = days[-7:]
    return jsonify({
        "streak": streak,
        "longest_streak": longest,
        "rate": rate_of(last7) or 0,            # last 7 days
        "prev_rate": rate_of(days[-14:-7]),     # the 7 days before that (None if no data)
        "month_rate": rate_of(days),            # last 28 days (None if no data)
        "week": [{"label": x["label"], "due": x["due"], "done": x["done"]} for x in last7],
        "days": days,
        "weekday": weekday,
        "routines": routine_stats,
        "categories": category_rates(all_mine, done_by_day, skipped_by_day, today, now_hhmm),
        "achievements": build_achievements(uid, today, total_done, longest, perfect_weeks),
        "notes": notes,
    })


# ---------- weekly / monthly / yearly summaries ----------
def period_bounds(period, offset, today):
    """First and last date of the calendar week (Mon-Sun), month or year that is `offset` periods
    from the current one (0 = current, -1 = previous, ...)."""
    if period == "week":
        start = today - timedelta(days=today.weekday()) + timedelta(weeks=offset)
        return start, start + timedelta(days=6)
    if period == "month":
        total = today.year * 12 + (today.month - 1) + offset
        y, m0 = divmod(total, 12)
        ny, nm0 = divmod(total + 1, 12)
        return date(y, m0 + 1, 1), date(ny, nm0 + 1, 1) - timedelta(days=1)
    y = today.year + offset
    return date(y, 1, 1), date(y, 12, 31)


def summarize_range(mine, done_by_day, skipped_by_day, start, end, today, now_hhmm):
    """Totals, per-day figures, per-routine and per-weekday results for start..end (days after today are future)."""
    per = {str(r["_id"]): {"title": r["title"], "category": r.get("category", "general"),
                           "time": r["time"], "due": 0, "done": 0} for r in mine}
    weekday = [{"label": DAYS[i].title(), "due": 0, "done": 0} for i in range(7)]
    days = []
    d = start
    while d <= end:
        item = {"date": d.isoformat(), "weekday": d.weekday(), "label": DAYS[d.weekday()].title(),
                "due": 0, "done": 0, "upcoming": 0, "future": d > today}
        if d <= today:
            due, done, upcoming, done_ids = day_counts(mine, done_by_day, skipped_by_day, d, today, now_hhmm)
            item.update(due=len(due), done=done, upcoming=upcoming)
            for r in due:
                rid = str(r["_id"])
                per[rid]["due"] += 1
                if rid in done_ids:
                    per[rid]["done"] += 1
            weekday[d.weekday()]["due"] += len(due)
            weekday[d.weekday()]["done"] += done
        days.append(item)
        d += timedelta(days=1)

    counted = [x for x in days if not x["future"]]
    today_iso = today.isoformat()
    longest = run = 0
    for x in counted:  # longest run of days with at least one completion inside this period
        run = run + 1 if done_by_day.get(x["date"]) else 0
        longest = max(longest, run)
    routine_stats = []
    for item in per.values():
        if item["due"]:
            item["rate"] = round(item["done"] / item["due"] * 100)
            routine_stats.append(item)
    return {
        "days": days,
        "due": sum(x["due"] for x in counted),
        "done": sum(x["done"] for x in counted),
        "rate": rate_of(counted),
        "perfect_days": sum(1 for x in counted if x["due"] and x["done"] == x["due"] and not x["upcoming"]),
        "missed_days": sum(1 for x in counted if x["due"] and x["done"] == 0 and x["date"] < today_iso),
        "active_days": sum(1 for x in counted if done_by_day.get(x["date"])),
        "scheduled_days": sum(1 for x in counted if x["due"]),
        "longest_streak": longest,
        "weekday": weekday,
        "routines": routine_stats,
    }


@app.route("/api/summary")
@login_required
def summary():
    period = request.args.get("period", "week")
    if period not in ("week", "month", "year"):
        return jsonify({"error": "Period must be week, month or year."}), 400
    try:
        offset = int(request.args.get("offset", 0))
    except ValueError:
        offset = 0
    offset = max(min(offset, 0), {"week": -520, "month": -240, "year": -20}[period])  # never into the future
    category = request.args.get("category", "").strip().lower() or None

    today = today_local()
    now_hhmm = now_local().strftime("%H:%M")
    all_mine, done_by_day, skipped_by_day = load_history(session["user_id"])
    mine = by_category(all_mine, category)

    start, end = period_bounds(period, offset, today)
    prev_start, prev_end = period_bounds(period, offset - 1, today)
    current = summarize_range(mine, done_by_day, skipped_by_day, start, end, today, now_hhmm)
    previous = summarize_range(mine, done_by_day, skipped_by_day, prev_start, prev_end, today, now_hhmm)
    earliest = min((r["created_at"].date() for r in mine), default=None)

    result = {"period": period, "offset": offset, "today": today.isoformat(),
              "start": start.isoformat(), "end": end.isoformat(), "in_progress": end >= today,
              "has_prev": earliest is not None and earliest < start,
              "prev_rate": previous["rate"], **current}
    if period == "year":
        months = []
        for m in range(1, 13):
            chunk = [x for x in current["days"] if int(x["date"][5:7]) == m]
            counted = [x for x in chunk if not x["future"]]
            months.append({"month": m, "label": date(start.year, m, 1).strftime("%b"),
                           "due": sum(x["due"] for x in counted), "done": sum(x["done"] for x in counted),
                           "future": not counted})
        result["months"] = months
    return jsonify(result)


if __name__ == "__main__":
    app.run(debug=True)
