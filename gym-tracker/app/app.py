import bisect
import functools
import hmac
import html
import importlib.metadata
import json
import os
import re
import platform
import signal
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import date, datetime, time as dtime, timedelta

from flask import Flask, Response, g, jsonify, render_template, request, send_file

import garmin_client
import meals

APP_VERSION = "1.64.1"  # keep in sync with the "version" field in config.yaml

DB_PATH = os.environ.get("GYM_DB_PATH", "/data/gym.db")
OPTIONS_PATH = os.environ.get("GYM_OPTIONS_PATH", "/data/options.json")

SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN")
HA_API_BASE = "http://supervisor/core/api"

# Monday..Sunday, index matches datetime.weekday() (Monday == 0). Used to
# resolve the weighin_reminder_weekday option to a comparable index.
WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

# Canonical list, shared by the celebration toast (handed to the page as
# window.GYM.quotes) and the daily quote notification. Short enough to read in
# a toast or a phone notification, plain enough to not need footnotes.
STOIC_QUOTES = [
    ["You have power over your mind — not outside events.", "Marcus Aurelius"],
    ["Waste no more time arguing what a good man should be. Be one.", "Marcus Aurelius"],
    ["We suffer more often in imagination than in reality.", "Seneca"],
    ["Difficulties strengthen the mind, as labor does the body.", "Seneca"],
    ["He who fears death will never do anything worthy of a living man.", "Seneca"],
    ["It's not what happens to you, but how you react that matters.", "Epictetus"],
    ["No man is free who is not master of himself.", "Epictetus"],
    ["First say to yourself what you would be, then do what you have to do.", "Epictetus"],
    ["The impediment to action advances action. What stands in the way becomes the way.", "Marcus Aurelius"],
    ["Every new beginning comes from some other beginning's end.", "Seneca"],
    ["Wealth consists not in having great possessions, but in having few wants.", "Epictetus"],
    ["If it is not right, do not do it. If it is not true, do not say it.", "Marcus Aurelius"],
    ["Man conquers the world by conquering himself.", "Zeno of Citium"],
    ["While we wait for life, life passes.", "Seneca"],
    ["Don't explain your philosophy. Embody it.", "Epictetus"],
    ["The best revenge is to be unlike him who performed the injury.", "Marcus Aurelius"],
    # Everything below is traceable to a surviving text — Meditations, Seneca's
    # letters and dialogues, Arrian's Discourses and the Enchiridion. The
    # popular ones that are not are left out on purpose: "luck is what happens
    # when preparation meets opportunity" is not Seneca, and "a gem cannot be
    # polished without friction" is not anybody. A misattributed line in a
    # notification is a small lie repeated daily.
    ["Confine yourself to the present.", "Marcus Aurelius"],
    ["Very little is needed to make a happy life.", "Marcus Aurelius"],
    ["The soul becomes dyed with the colour of its thoughts.", "Marcus Aurelius"],
    ["Never let the future disturb you.", "Marcus Aurelius"],
    ["How much time he gains who does not look to see what his neighbour does.", "Marcus Aurelius"],
    ["You could leave life right now. Let that determine what you do.", "Marcus Aurelius"],
    ["Do every act of your life as though it were the last.", "Marcus Aurelius"],
    ["Look within. Within is the fountain of good.", "Marcus Aurelius"],
    ["It is not that we have a short time to live, but that we waste much of it.", "Seneca"],
    ["Begin at once to live, and count each day as a separate life.", "Seneca"],
    ["As long as you live, keep learning how to live.", "Seneca"],
    ["The greatest obstacle to living is expectancy, which hangs upon tomorrow and loses today.", "Seneca"],
    ["No man was ever wise by chance.", "Seneca"],
    ["Sometimes even to live is an act of courage.", "Seneca"],
    ["Make the best use of what is in your power, and take the rest as it happens.", "Epictetus"],
    ["No great thing is created suddenly.", "Epictetus"],
    ["It is impossible to learn that which one thinks one already knows.", "Epictetus"],
    ["Seek not that things should happen as you wish, but wish them as they are.", "Epictetus"],
    ["If you wish to improve, be content to be thought foolish.", "Epictetus"],
    ["One who is training must attend to both soul and body.", "Musonius Rufus"],
    ["Well-being is realised by small steps, but is truly no small thing.", "Zeno of Citium"],
]

# Seeded on a fresh database so the app opens onto a populated, meaningful
# home screen instead of empty state. All editable afterwards.
SEED_START_DATE = "2026-07-03"
DEFAULT_CHALLENGE_NAME = "Daily challenge"
# Scoring. A challenge can keep a running score: a due day kept earns points, a
# due day missed deducts them. Ten and ten because equal weights are the only
# ones that need no explaining — a day kept is worth exactly a day dropped, and
# the score reads as "days ahead, times ten".
DEFAULT_POINTS_PER_DAY = 10
DEFAULT_PENALTY_PER_MISS = 10
# Bounds. Zero is allowed on either side — a penalty of 0 makes the score a
# pure reward tally, and points of 0 makes it a pure penalty count — but a
# five-figure swing per day is a typo, not an intention.
MAX_SCORE_WEIGHT = 1000
# How many scored days the home card's sparkline carries. Trends shows the run.
CARD_SCORE_DAYS = 30
# The forfeit: what a missed day costs outside the app, as opposed to the
# points it costs inside one. Money into a jar, reps owed, whatever you have
# agreed with yourself. Ten because a stake you would not notice is not a
# stake, and the unit is free text because the app has no business deciding
# what you owe yourself in.
DEFAULT_FORFEIT_AMOUNT = 10
DEFAULT_FORFEIT_UNIT = "kr"
MAX_FORFEIT_AMOUNT = 10000
MAX_FORFEIT_UNIT_LEN = 12
# How many payments the card and the stats carry. The rest stay in the table,
# where the export and the change feed can see them.
FORFEIT_PAYMENTS_SHOWN = 10
# How far ahead a day can be kept in advance. There is no principled limit —
# the point is only that a mistyped year is a typo, not a plan.
AHEAD_HORIZON_DAYS = 30
SEED_START_WEIGHT = 99.7
SEED_GOAL = {
    "target_date": "2027-12-28",
    "target_weight_kg": 105.0,
    "target_body_fat_pct": 15.0,
    "start_date": SEED_START_DATE,
    "start_weight_kg": SEED_START_WEIGHT,
}
# (name, dose_amount, dose_unit, quantity, timing, brand) — a small starter
# supplements library, editable. Quantity is units per serving (e.g. 2
# capsules); dose amount/unit is the size of one unit.
SEED_SUPPLEMENTS = [
    ("Creatine", 5, "g", 1, "Anytime", None),
    ("Protein powder", 30, "g", 1, "Post-workout", None),
]
# Suggested timing tags surfaced in the UI (free text still allowed).
SUPPLEMENT_TIMINGS = ["Morning", "Midday", "Pre-workout", "Post-workout", "Evening", "With meal", "Anytime"]
# The default daily challenge, now typed: each item references a library
# entry (an exercise with a rep target, or a supplement with a dose) rather
# than free text, so the data stays clean and links back to the libraries.
SEED_CHALLENGE = [
    {"type": "supplement", "name": "Creatine", "dose": "5 g"},
    {"type": "exercise", "name": "Push-up", "target_reps": 40},
    {"type": "exercise", "name": "Squat", "target_reps": 40},
]

# (name, equipment, category) — a home-friendly starter library. The user
# extends this as they buy equipment (POST /api/exercises).
# Presets that are held rather than counted. Kept beside the list rather than
# as a fourth tuple element, so the common case stays a three-tuple.
TIMED_PRESETS = {"Plank"}

PRESET_EXERCISES = [
    ("Push-up", "Bodyweight", "Push"),
    ("Squat", "Bodyweight", "Legs"),
    ("Lunge", "Bodyweight", "Legs"),
    ("Plank", "Bodyweight", "Core"),
    ("Glute bridge", "Bodyweight", "Legs"),
    ("Mountain climber", "Bodyweight", "Core"),
    ("Burpee", "Bodyweight", "Full body"),
    ("Chair dip", "Bodyweight", "Push"),
    ("Pull-up", "Pull-up bar", "Pull"),
    ("Chin-up", "Pull-up bar", "Pull"),
    ("Hanging knee raise", "Pull-up bar", "Core"),
    ("Dumbbell curl", "Dumbbells", "Pull"),
    ("Dumbbell shoulder press", "Dumbbells", "Push"),
    ("Dumbbell floor press", "Dumbbells", "Push"),
    ("One-arm dumbbell row", "Dumbbells", "Pull"),
    ("Goblet squat", "Dumbbells", "Legs"),
    ("Romanian deadlift", "Dumbbells", "Legs"),
    ("Lateral raise", "Dumbbells", "Push"),
]
# Order equipment groups consistently in the API response.
EQUIPMENT_ORDER = ["Bodyweight", "Pull-up bar", "Dumbbells"]

app = Flask(__name__)


def _log(msg):
    # Timestamped and flushed so lines actually appear in the add-on log
    # (Flask's default logger is WARNING-level and would swallow info).
    print(f"[Goal Tracker] {datetime.now().isoformat()} {msg}", flush=True)


def _read_options():
    try:
        with open(OPTIONS_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


# --- Access control (per-user allowlist over the ingress user-ID header) ---

# Ingress passes the authenticated Home Assistant user's ID in this header.
# HA does not expose the user's admin/owner flag to add-ons, so a per-user
# allowlist is how "restrict who can use this" is enforced. Mirrors the
# Coop Tracker add-on.
INGRESS_USER_ID_HEADER = "X-Remote-User-ID"


def get_allowed_user_ids():
    raw = _read_options().get("restrict_to_user_ids", "") or ""
    return {uid.strip() for uid in raw.replace("\n", ",").replace(" ", ",").split(",") if uid.strip()}


def get_api_token():
    return (_read_options().get("api_token") or "").strip()


def _api_access_summary():
    """One line saying whether token auth is usable, for the add-on log.

    A pipeline that presents a token gets a flat 403 when none is configured
    here, which looks identical to presenting the wrong one. Saying so at
    startup turns that into something you can read off rather than deduce. The
    length is included so it can be compared against the caller's copy — the
    value itself is never logged.
    """
    token = get_api_token()
    if not token:
        return (
            "API token auth: OFF — no api_token configured, so the published "
            "port (if you mapped one) refuses every request. Ingress is "
            "unaffected. A data pipeline needs this set."
        )
    return (
        f"API token auth: ON — api_token is set ({len(token)} characters). "
        "The published port accepts it and nothing else."
    )


def _request_has_api_token():
    """A pipeline can't hold a Home Assistant session, so a bearer token is how
    it authenticates. Off unless a token is configured."""
    token = get_api_token()
    if not token:
        return False
    header = request.headers.get("Authorization", "")
    presented = header[7:].strip() if header.lower().startswith("bearer ") else ""
    if not presented:
        return False
    # Compared as bytes: compare_digest refuses non-ASCII str, so a token with
    # an accent in it would raise rather than simply not match. Constant-time,
    # because the comparison is against a secret.
    return hmac.compare_digest(presented.encode("utf-8"), token.encode("utf-8"))


@app.before_request
def _enforce_access():
    """Two doors into this app, and each needs its own key.

    Through **ingress**, the Supervisor's proxy has already authenticated a Home
    Assistant user and passes their ID in a header; `restrict_to_user_ids`
    narrows that further when it is set.

    Through the **published port**, nothing has authenticated anybody. That door
    is only open if you mapped a host port, and the only credential that exists
    on it is `api_token` — so a request arriving without one is refused,
    *including when no token is configured at all*. "No credential is set" was
    previously read as "no check is needed", which left `/api/backup` (the whole
    database) and `/api/restore` answering anyone who could route to the port.

    The cost of being strict is small and legible: a caller that needs the port
    sets a token on both ends, and the refusal says exactly that.
    """
    if _request_has_api_token():
        return None  # authenticated as the pipeline, not as an ingress user

    user_id = request.headers.get(INGRESS_USER_ID_HEADER)
    if not user_id:
        # No ingress header means this did not come through Home Assistant's
        # proxy, so it arrived on the published port.
        return Response(
            json.dumps({
                "error": "unauthorized",
                "detail": (
                    "This port requires a bearer token. Set api_token in the "
                    "add-on's Configuration tab and send it as "
                    "'Authorization: Bearer <token>'. Requests through Home "
                    "Assistant's ingress do not need one."
                ),
            }),
            status=401,
            mimetype="application/json",
            headers={"WWW-Authenticate": "Bearer"},
        )

    allowed = get_allowed_user_ids()
    if not allowed:
        return None  # feature off — any authenticated ingress user may access
    if user_id in allowed:
        return None
    return Response(_access_denied_html(user_id), status=403, mimetype="text/html")


def _ingress_only(view):
    """Refuse this route on the published port, token or no token.

    The port exists so a data pipeline can read training data, and its only
    credential is a shared token that lives in another add-on's configuration.
    That is a reasonable key for weights and workouts and the wrong one
    entirely for photographs of somebody's body, so these routes are reachable
    only through Home Assistant's own authenticated proxy.

    Note what this does and does not buy: it keeps the photos off the network.
    They are still in the database, so they are still in any backup of it.
    """
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        if not request.headers.get(INGRESS_USER_ID_HEADER):
            return jsonify({
                "error": "not available on this port",
                "detail": (
                    "Progress photos are reachable only through Home Assistant, "
                    "not over the published API port — a pipeline token is not "
                    "the right key for them. Open the add-on in Home Assistant, "
                    "or read them out of a backup with tools/extract_photos.py."
                ),
            }), 403
        return view(*args, **kwargs)
    return wrapper


def _access_denied_html(user_id):
    shown = html.escape(user_id) if user_id else "(unknown — not opened through Home Assistant)"
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<title>Goal Tracker — access restricted</title>"
        "<style>body{font-family:system-ui,sans-serif;background:#111;color:#eee;"
        "display:flex;min-height:100vh;margin:0;align-items:center;justify-content:center;padding:1.5rem}"
        ".card{max-width:26rem;text-align:center;line-height:1.5}"
        "code{background:#222;padding:.15rem .4rem;border-radius:5px;word-break:break-all}</style>"
        "</head><body><div class='card'><h1>💪 Access restricted</h1>"
        "<p>This Goal Tracker is limited to specific Home Assistant users. "
        "Your account isn't on the list.</p>"
        f"<p>Your user ID is:<br><code>{shown}</code></p>"
        "<p>Ask whoever set up the add-on to add this ID to "
        "<strong>restrict_to_user_ids</strong> on the add-on's Configuration tab.</p>"
        "</div></body></html>"
    )


# --- Options getters ---


# How long a started session may sit untouched before it asks whether you are
# still going. Long enough to cover a set and its rest plus a conversation,
# short enough that the nudge still arrives while you are at the gym.
TRAINING_IDLE_MINUTES = 25


def get_reminders_config():
    opts = _read_options()
    return {
        "notify_service": (opts.get("notify_service") or "").strip(),
        "challenge_enabled": bool(opts.get("challenge_reminder_enabled", False)),
        "challenge_time": opts.get("challenge_reminder_time", "18:00"),
        "weighin_enabled": bool(opts.get("weighin_reminder_enabled", False)),
        "weighin_weekday": (opts.get("weighin_reminder_weekday", "sunday") or "sunday").strip().lower(),
        "weighin_time": opts.get("weighin_reminder_time", "08:00"),
        "quote_enabled": bool(opts.get("stoic_quote_enabled", True)),
        "quote_time": opts.get("stoic_quote_time", "07:00"),
        "training_enabled": bool(opts.get("training_reminder_enabled", False)),
        "training_idle_minutes": _bounded_int(
            opts.get("training_reminder_idle_minutes"), TRAINING_IDLE_MINUTES, 5, 180
        ),
    }


def _bounded_int(raw, default, lo, hi):
    """An option read from options.json, clamped. Anything unreadable falls back
    to the default rather than taking the add-on down at start-up."""
    try:
        return max(lo, min(hi, int(raw)))
    except (TypeError, ValueError):
        return default


def get_meals_config():
    """The meal names to track, from the add-on options."""
    return meals.configured_meals(_read_options().get("meals"))


def get_garmin_config():
    opts = _read_options()
    try:
        interval = int(opts.get("garmin_sync_interval_hours", 6))
    except (TypeError, ValueError):
        interval = 6
    try:
        hr_window = int(opts.get("garmin_hr_window_minutes", 30))
    except (TypeError, ValueError):
        hr_window = 30
    try:
        backfill = int(opts.get("garmin_backfill_days", GARMIN_BACKFILL_DAYS))
    except (TypeError, ValueError):
        backfill = GARMIN_BACKFILL_DAYS
    return {
        "auto_sync": bool(opts.get("garmin_auto_sync", True)),
        "interval_hours": max(1, interval),
        # Window used for an entry that carries no duration of its own.
        "hr_window_minutes": min(180, max(5, hr_window)),
        # How far back holes are chased. Garmin keeps your history
        # indefinitely, so this is only a limit on how much we ask for.
        "backfill_days": min(730, max(7, backfill)),
    }


# --- Database ---


class _AttributedConnection(sqlite3.Connection):
    """A connection that records who its changes came from.

    The triggers write change_log rows with a null actor; this stamps them on
    the way out. Doing it here rather than at the ~40 write sites means no site
    can forget, and doing it inside the write transaction means the unstamped
    rows are provably ours — SQLite holds the write lock from a connection's
    first write until it commits, so nobody else can have left rows in that
    state meanwhile.

    A trigger can't read this itself: SQLite rejects a trigger referencing a
    TEMP table, and a shared ordinary table would have a connection that forgot
    to set a value silently inherit the previous one, which is worse than
    recording nothing.
    """

    # Overwritten by whichever helper opened the connection. Left honest rather
    # than optimistic for any path that goes through neither.
    actor = "unknown"

    def commit(self):
        try:
            self.execute(
                "UPDATE change_log SET actor = ? WHERE actor IS NULL", (self.actor,)
            )
        except sqlite3.OperationalError:
            pass  # change_log not created yet, i.e. the very first init_db
        super().commit()


# Note on what is deliberately NOT set here, since Detection Hub's store.py does
# set it: this database stays on the rollback journal rather than WAL.
#
# `busy_timeout` needs nothing either way — Python's sqlite3.connect defaults
# `timeout` to 5.0, so it is already 5000 ms, not the C library's own 0.
#
# WAL would buy a little: on the rollback journal a commit and a read still take
# turns, so the background loop landing rows is a brief stall for a page load.
# But it would also oblige two things this add-on does not currently do —
# /api/restore replaces the database file without removing the `-wal`/`-shm`
# beside it, which under WAL risks recovering the old log over the restored
# file, and nothing here checkpoints, so Home Assistant's own backup could copy
# a database and a log that disagree. Detection Hub pays both of those costs
# because it has a camera worker per stream writing at once. Here the
# contention was never the journal mode: it was one transaction held open
# across a sync's worth of HTTP calls, which _garmin_do_sync no longer does.


def get_db():
    if "db" not in g:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        g.db = sqlite3.connect(DB_PATH, factory=_AttributedConnection)
        g.db.actor = "user"
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def _db_connect_standalone():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH, factory=_AttributedConnection)
    conn.actor = "automation"
    conn.row_factory = sqlite3.Row
    return conn


def _get_app_state(conn, key):
    row = conn.execute("SELECT value FROM app_state WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def _set_app_state(conn, key, value):
    conn.execute(
        "INSERT INTO app_state (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    conn.commit()


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    # Everything this runs — schema changes, seeds, one-off data fixes — is
    # attributed to the upgrade rather than to whoever happened to start it.
    conn = sqlite3.connect(DB_PATH, factory=_AttributedConnection)
    conn.actor = "migration"
    conn.row_factory = sqlite3.Row  # seeds use column-name access
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS weight_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            weight_kg REAL NOT NULL,
            body_fat_pct REAL,
            notes TEXT,
            device TEXT,
            ts_exact INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS goal (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            target_date TEXT,
            target_weight_kg REAL,
            target_body_fat_pct REAL,
            start_date TEXT,
            start_weight_kg REAL
        )
        """
    )
    # What's typed into the scale itself (age, sex, activity level) — kept for
    # reference only, never used in a local calculation, since the scale's own
    # bioimpedance formula is proprietary and unavailable to this app.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS profile (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            sex TEXT CHECK (sex IN ('male', 'female')),
            age INTEGER,
            activity_level INTEGER CHECK (activity_level BETWEEN 1 AND 5),
            activity_level_set_at TEXT,
            updated_at TEXT
        )
        """
    )
    # Paired body-fat readings (old scale setting vs. corrected setting) taken
    # back-to-back, used to derive the empirical offset applied to historical
    # weigh-ins recorded under the wrong setting.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bf_calibration_readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            recorded_at TEXT NOT NULL,
            old_bf_pct REAL NOT NULL,
            new_bf_pct REAL NOT NULL,
            notes TEXT
        )
        """
    )
    # One row per bulk body-fat correction applied to weight_logs. Exists so a
    # later change to the calibration set can't silently reinterpret a past
    # correction, and so a correction can be undone: weight_logs.bf_correction_id
    # points back here.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS bf_correction_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            applied_at TEXT NOT NULL,
            cutoff_ts TEXT NOT NULL,
            offset_pct REAL NOT NULL,
            reading_count INTEGER NOT NULL,
            rows_affected INTEGER NOT NULL,
            reverted_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS exercises (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            equipment TEXT NOT NULL DEFAULT 'Bodyweight',
            category TEXT,
            is_custom INTEGER NOT NULL DEFAULT 0,
            archived INTEGER NOT NULL DEFAULT 0,
            notes TEXT,
            created_at TEXT,
            updated_at TEXT,
            -- How this exercise is counted: repetitions, or time held.
            measure TEXT NOT NULL DEFAULT 'reps',
            -- A routine is an exercise made of timed steps. Derived, never set
            -- by hand: saving steps raises it, removing the last one clears it.
            -- It exists so a listing can say "this is a routine" without an
            -- EXISTS subquery per row.
            is_routine INTEGER NOT NULL DEFAULT 0,
            routine_rounds INTEGER NOT NULL DEFAULT 1
        )
        """
    )
    # The steps of a routine. Deliberately not a third `measure` value: every
    # branch on measure in this app and in app.js is written as
    # `duration ? seconds : reps`, so a third value falls silently into the reps
    # arm. A routine is `measure = 'duration'` — it is timed, and logs a
    # duration — and `is_routine` carries the rest.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS routine_steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            exercise_id INTEGER NOT NULL REFERENCES exercises(id),
            sort_order INTEGER NOT NULL DEFAULT 0,
            -- 'work' or 'rest'. A rest step needs neither a reference nor a name.
            kind TEXT NOT NULL DEFAULT 'work',
            seconds INTEGER NOT NULL,
            -- A work step is *either* a reference to a library exercise —
            -- reusing its live name and picture, the way a challenge item does —
            -- or free text. Never both: a column meaning two things is a trap
            -- for whatever reads it next.
            step_exercise_id INTEGER REFERENCES exercises(id),
            label TEXT,
            created_at TEXT,
            updated_at TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_routine_steps_exercise "
        "ON routine_steps(exercise_id, sort_order)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS supplements (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            dose TEXT,
            dose_amount REAL,
            dose_unit TEXT,
            quantity REAL,
            timing TEXT,
            brand TEXT,
            is_custom INTEGER NOT NULL DEFAULT 0,
            archived INTEGER NOT NULL DEFAULT 0,
            created_at TEXT,
            updated_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS workout_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts TEXT NOT NULL,
            exercise_id INTEGER NOT NULL REFERENCES exercises(id),
            sets INTEGER,
            reps INTEGER,
            weight_kg REAL,
            duration_sec INTEGER,
            notes TEXT,
            source TEXT NOT NULL DEFAULT 'manual',
            challenge_item_id INTEGER,
            ts_exact INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    # Typed challenge items: each references either an exercise (with a
    # sets/reps target) or a supplement (with a dose). `label` is a display
    # fallback; the live name comes from the referenced library row.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS challenge_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            label TEXT NOT NULL,
            sort_order INTEGER NOT NULL DEFAULT 0,
            archived INTEGER NOT NULL DEFAULT 0,
            item_type TEXT,
            exercise_id INTEGER,
            supplement_id INTEGER,
            target_sets INTEGER,
            target_reps INTEGER,
            -- Held for this long, for exercises measured in time. Kept apart
            -- from target_reps rather than overloading it: a column that means
            -- two things is a trap for anything reading this later.
            target_seconds INTEGER,
            dose TEXT,
            challenge_id INTEGER REFERENCES challenges(id),
            created_at TEXT,
            updated_at TEXT,
            archived_at TEXT,
            moved_from INTEGER REFERENCES challenge_items(id),
            joined_on TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS challenge_completions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            item_id INTEGER NOT NULL REFERENCES challenge_items(id),
            day TEXT NOT NULL,
            -- When it was actually ticked, not just which day. Needed to line
            -- an exercise up with the heart rate Garmin recorded for it.
            ts TEXT,
            -- The day the work was really done, when that is not the day it
            -- counts for. Sunday's session done on Saturday is still one
            -- session: it is logged on Saturday, where the heart rate is, and
            -- credited to Sunday. NULL — almost every row — means the two are
            -- the same day.
            done_on TEXT,
            UNIQUE(item_id, day)
        )
        """
    )
    # Progress photos: the body, over time. Stored here rather than as files
    # because there are few of them and keeping them in the database means they
    # travel with a backup — which is also the thing to be aware of, since that
    # backup is a single file people copy around.
    #
    # Never reachable over the published port, and deliberately absent from
    # TRACKED_TABLES so neither the images nor the fact of them reaches the
    # change feed and the lakehouse behind it.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS progress_photos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            taken_on TEXT NOT NULL,
            -- front / side / back. Comparing a front photo with a side one
            -- says nothing, so the angle is part of the record rather than
            -- left to whoever is looking.
            angle TEXT NOT NULL DEFAULT 'front',
            image BLOB NOT NULL,
            mime TEXT NOT NULL,
            notes TEXT,
            created_at TEXT,
            updated_at TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_progress_photos_day "
        "ON progress_photos(taken_on DESC, angle)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS app_state (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )
    # A stretch of time you called training. Deliberately not linked to a
    # challenge: it is a window, and which exercises fall inside it is a
    # question the timestamps already answer. Linking would mean deciding what
    # a session means when you tick an item from a different challenge during
    # it, and there is no good answer to that.
    #
    # It exists because duration was being inferred — the first exercise's tick
    # minus the configured heart-rate window, i.e. a guessed thirty minutes
    # before the first thing you logged. A start you press is a measurement.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS training_sessions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            -- NULL while it is still running. At most one row is ever in that
            -- state; starting a second closes the first.
            ended_at TEXT,
            -- Why it ended: 'finished' pressed, 'auto' when everything due got
            -- ticked, 'superseded' when a new session started over an open one.
            ended_by TEXT,
            notes TEXT,
            created_at TEXT,
            updated_at TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_training_open ON training_sessions(ended_at)"
    )
    # A challenge is a named set of items you tick off daily. Several can run
    # at once, and one can be time-boxed: start_date/end_date bound the period
    # it counts over, so a 30-day challenge finishes rather than running on.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS challenges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            start_date TEXT NOT NULL,
            end_date TEXT,
            sort_order INTEGER NOT NULL DEFAULT 0,
            archived INTEGER NOT NULL DEFAULT 0,
            created_at TEXT,
            updated_at TEXT,
            repeat_of INTEGER REFERENCES challenges(id),
            schedule_kind TEXT NOT NULL DEFAULT 'daily',
            schedule_interval INTEGER,
            schedule_weekdays TEXT,
            celebrated_at TEXT,
            scoring_enabled INTEGER NOT NULL DEFAULT 0,
            points_per_day INTEGER NOT NULL DEFAULT 10,
            penalty_per_miss INTEGER NOT NULL DEFAULT 10,
            scoring_from TEXT,
            -- The forfeit a missed day costs in the world: the stake, what it
            -- is counted in, and the day the tab opened. Kept apart from the
            -- score's weights because they are different currencies — one is
            -- a number on a card, the other is money you actually owe.
            forfeit_enabled INTEGER NOT NULL DEFAULT 0,
            forfeit_amount INTEGER NOT NULL DEFAULT 10,
            forfeit_unit TEXT,
            forfeit_from TEXT
        )
        """
    )
    # Every insert, update and delete on a tracked table, in order. The
    # sequence is the watermark a pipeline reads from: monotonic, with none of
    # a clock's ambiguity, and unlike a timestamp column it records deletes.
    # What you have actually paid off the tab. The charge itself is never
    # stored — it is recomputed from the ticks, so backfilling a day repays it
    # — but a payment is something that happened in the world, and nothing in
    # the completion record could ever imply it.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS challenge_forfeit_payments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            challenge_id INTEGER NOT NULL REFERENCES challenges(id),
            paid_at TEXT NOT NULL,
            amount INTEGER NOT NULL,
            note TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS change_log (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            table_name TEXT NOT NULL,
            row_id TEXT NOT NULL,
            op TEXT NOT NULL,
            changed_at TEXT NOT NULL,
            -- Who the change came from: user, automation or migration. Set on
            -- commit, not by the trigger — see _AttributedConnection.
            actor TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_change_log_table ON change_log(table_name, seq)"
    )
    # Exercise pictures, kept out of the exercises table so the ordinary
    # queries never drag a blob around — and in the database rather than on
    # disk, because a backup is the database file: images saved beside it
    # would vanish on restore.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS exercise_images (
            exercise_id INTEGER PRIMARY KEY REFERENCES exercises(id),
            image BLOB NOT NULL,
            mime TEXT NOT NULL,
            updated_at TEXT
        )
        """
    )
    # Every version of the goal, appended. The goal itself is a single row
    # that edits overwrite, so without this a change to your target leaves no
    # trace that it ever changed.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS goal_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            changed_at TEXT NOT NULL,
            source TEXT NOT NULL,
            target_date TEXT,
            target_weight_kg REAL,
            target_body_fat_pct REAL,
            start_date TEXT,
            start_weight_kg REAL
        )
        """
    )
    # Garmin Connect: one wellness row per day (sleep / stress / Body Battery),
    # keyed by day so a re-sync upserts rather than duplicating.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS garmin_daily (
            day TEXT PRIMARY KEY,
            sleep_seconds INTEGER,
            sleep_deep_seconds INTEGER,
            sleep_light_seconds INTEGER,
            sleep_rem_seconds INTEGER,
            sleep_awake_seconds INTEGER,
            stress_avg INTEGER,
            stress_max INTEGER,
            body_battery_high INTEGER,
            body_battery_low INTEGER,
            body_battery_charged INTEGER,
            body_battery_drained INTEGER,
            resting_hr INTEGER,
            steps INTEGER,
            -- The goal Garmin had set that day, which on an adaptive goal is
            -- not the goal it has now. Stored per day for the same reason the
            -- steps are: it is what makes the number mean anything, and it
            -- cannot be recovered later.
            step_goal INTEGER,
            distance_m INTEGER,
            floors_up INTEGER,
            floors_goal INTEGER,
            synced_at TEXT
        )
        """
    )
    # Days Garmin was asked about and had nothing for. Kept out of
    # garmin_daily on purpose: a day with no data must never be stored as a
    # day of zeros. Tracking the attempts here is what stops the backfill
    # re-asking about the same empty days forever.
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS garmin_day_probe (
            day TEXT PRIMARY KEY,
            attempts INTEGER NOT NULL DEFAULT 0,
            last_attempt TEXT,
            device_upload TEXT
        )
        """
    )
    # Garmin activities, keyed by Garmin's own activity id (natural dedup key).
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS garmin_activities (
            activity_id INTEGER PRIMARY KEY,
            start_time TEXT,
            activity_type TEXT,
            name TEXT,
            duration_sec INTEGER,
            distance_m REAL,
            calories INTEGER,
            avg_hr INTEGER,
            max_hr INTEGER,
            synced_at TEXT
        )
        """
    )

    _migrate_columns(conn)
    _drop_placeholder_heart_rates(conn)
    _install_change_triggers(conn)
    _seed_defaults(conn)
    conn.commit()
    conn.close()


# --- Change data capture ---------------------------------------------------

# What a downstream pipeline cares about, and the column identifying a row.
# Primary keys are not uniform here, which is why row_id is stored as TEXT.
# app_state and garmin_day_probe are deliberately absent: internal bookkeeping
# that churns on every sync and means nothing to a consumer.
TRACKED_TABLES = {
    "weight_logs": "id",
    "workout_logs": "id",
    "exercises": "id",
    "supplements": "id",
    "challenges": "id",
    "challenge_items": "id",
    "challenge_completions": "id",
    "challenge_forfeit_payments": "id",
    # Without these a 240-second workout logged by a routine is unexplainable
    # downstream: you could see the time but not what was actually done.
    "routine_steps": "id",
    "goal": "id",
    "goal_history": "id",
    "profile": "id",
    "bf_calibration_readings": "id",
    "bf_correction_events": "id",
    "garmin_daily": "day",
    "garmin_activities": "activity_id",
    "exercise_images": "exercise_id",
    "meal_logs": "id",
    # Session duration is a figure the lakehouse should be able to report on,
    # and it is the only place an explicit start time exists.
    "training_sessions": "id",
}
# Never serialised into the feed: a picture is fetched from its own endpoint.
BLOB_COLUMNS = {("exercise_images", "image")}
CHANGE_LOG_KEEP_DAYS = 90


def _install_change_triggers(conn):
    """Recreate the triggers that record every insert, update and delete.

    Dropped and recreated on each start rather than created IF NOT EXISTS, so a
    trigger can never be left behind from an older definition. They exist
    because the alternative — stamping an updated_at at every write site — can
    be forgotten, and cannot express a delete at all.
    """
    for table, pk in TRACKED_TABLES.items():
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
        ).fetchone():
            continue  # a table this version doesn't have yet
        for op, when, ref in (("I", "INSERT", "NEW"), ("U", "UPDATE", "NEW"), ("D", "DELETE", "OLD")):
            name = f"trg_{table}_{op.lower()}_changelog"
            conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            conn.execute(
                f"CREATE TRIGGER {name} AFTER {when} ON {table} BEGIN "
                f"INSERT INTO change_log (table_name, row_id, op, changed_at) "
                f"VALUES ('{table}', CAST({ref}.{pk} AS TEXT), '{op}', "
                f"strftime('%Y-%m-%dT%H:%M:%S', 'now', 'localtime')); END"
            )


def _prune_change_log(conn, keep_days=CHANGE_LOG_KEEP_DAYS):
    """Drop change entries older than the retention window, but never the most
    recent entry for a row — a consumer rebuilding from the feed still needs to
    know that row's latest state."""
    cutoff = (date.today() - timedelta(days=keep_days)).isoformat()
    conn.execute(
        "DELETE FROM change_log WHERE changed_at < ? AND seq NOT IN "
        "(SELECT MAX(seq) FROM change_log GROUP BY table_name, row_id)",
        (cutoff,),
    )


def _drop_placeholder_heart_rates(conn):
    """Clear heart rates that were read against a midday placeholder.

    Before ts_exact existed, an entry filed at {day}T12:00:00 had its heart
    rate read over 11:30–12:00 — a real measurement of the wrong window. Those
    readings sit in the resting range and are indistinguishable from correct
    ones once stored, which makes them worse than no reading at all. They can
    never be corrected either: the real time was never recorded.

    Runs once; entries logged since are unaffected, and the sync will not
    refill these because it requires ts_exact = 1.
    """
    if _get_app_state(conn, "placeholder_hr_cleared"):
        return
    cur = conn.execute(
        "UPDATE workout_logs SET hr_avg = NULL, hr_max = NULL, hr_min = NULL, hr_samples = NULL, "
        "hr_synced_at = NULL, hr_attempts = 0, hr_upload = NULL, "
        "session_start = NULL, session_end = NULL "
        "WHERE ts_exact = 0 AND hr_avg IS NOT NULL"
    )
    _set_app_state(conn, "placeholder_hr_cleared", datetime.now().isoformat(timespec="seconds"))
    if cur.rowcount:
        _log(f"cleared {cur.rowcount} heart rate(s) read from a placeholder timestamp")


def _migrate_columns(conn):
    """Bring an older database (1.0.0's untyped challenge, no supplements)
    up to the current schema. CREATE TABLE handles fresh installs; these
    ALTERs handle in-place upgrades."""
    challenge_cols = {row[1] for row in conn.execute("PRAGMA table_info(challenge_items)")}
    for col, decl in (
        ("item_type", "TEXT"),
        ("exercise_id", "INTEGER"),
        ("supplement_id", "INTEGER"),
        ("target_sets", "INTEGER"),
        ("target_reps", "INTEGER"),
        ("dose", "TEXT"),
    ):
        if col not in challenge_cols:
            conn.execute(f"ALTER TABLE challenge_items ADD COLUMN {col} {decl}")
    exercise_cols = {row[1] for row in conn.execute("PRAGMA table_info(exercises)")}
    # Routines, added in 1.34.0. Both carry a non-null default, so the ALTER is
    # accepted and every existing exercise reads as "not a routine" — which is
    # what it is. No backfill: nothing before this release had steps.
    for col, decl in (
        ("is_routine", "INTEGER NOT NULL DEFAULT 0"),
        ("routine_rounds", "INTEGER NOT NULL DEFAULT 1"),
    ):
        if col not in exercise_cols:
            conn.execute(f"ALTER TABLE exercises ADD COLUMN {col} {decl}")
    if "measure" not in exercise_cols:
        conn.execute(
            "ALTER TABLE exercises ADD COLUMN measure TEXT NOT NULL DEFAULT 'reps'"
        )
        # The one seeded exercise that is obviously a hold rather than a count.
        conn.executemany(
            "UPDATE exercises SET measure = 'duration' WHERE name = ? AND is_custom = 0",
            [(name,) for name in TIMED_PRESETS],
        )

    item_measure_cols = {row[1] for row in conn.execute("PRAGMA table_info(challenge_items)")}
    if "target_seconds" not in item_measure_cols:
        conn.execute("ALTER TABLE challenge_items ADD COLUMN target_seconds INTEGER")
        # Before this existed, a timed target had to be expressed as reps —
        # a 60-second plank stored as "1 × 60". Move those across so the label
        # and the logged workout agree about what the number means.
        moved = conn.execute(
            "UPDATE challenge_items SET target_seconds = target_reps, target_reps = NULL "
            "WHERE target_seconds IS NULL AND target_reps IS NOT NULL AND exercise_id IN "
            "(SELECT id FROM exercises WHERE measure = 'duration')"
        ).rowcount
        if moved:
            _log(f"moved {moved} timed challenge target(s) from reps to seconds")

    weight_cols = {row[1] for row in conn.execute("PRAGMA table_info(weight_logs)")}
    if "device" not in weight_cols:
        conn.execute("ALTER TABLE weight_logs ADD COLUMN device TEXT")
    if "ts_exact" not in weight_cols:
        conn.execute("ALTER TABLE weight_logs ADD COLUMN ts_exact INTEGER NOT NULL DEFAULT 0")
        # Every dated entry used to be stored at midday, so that is exactly the
        # set whose time is unknown; anything else was a real clock reading.
        conn.execute("UPDATE weight_logs SET ts_exact = 1 WHERE ts NOT LIKE '%T12:00:00'")
        # ...except the seeded starting weight, which is a stand-in rather than
        # a weigh-in anyone actually took at 08:00.
        conn.execute(
            "UPDATE weight_logs SET ts_exact = 0 WHERE ts = ? AND notes = 'Starting weight'",
            (f"{SEED_START_DATE}T08:00:00",),
        )
    if "body_fat_pct_raw" not in weight_cols:
        conn.execute("ALTER TABLE weight_logs ADD COLUMN body_fat_pct_raw REAL")
    if "bf_correction_id" not in weight_cols:
        conn.execute(
            "ALTER TABLE weight_logs ADD COLUMN bf_correction_id INTEGER "
            "REFERENCES bf_correction_events(id)"
        )

    workout_cols = {row[1] for row in conn.execute("PRAGMA table_info(workout_logs)")}
    if "source" not in workout_cols:
        conn.execute("ALTER TABLE workout_logs ADD COLUMN source TEXT NOT NULL DEFAULT 'manual'")
    if "challenge_item_id" not in workout_cols:
        conn.execute("ALTER TABLE workout_logs ADD COLUMN challenge_item_id INTEGER")
    if "ts_exact" not in workout_cols:
        conn.execute("ALTER TABLE workout_logs ADD COLUMN ts_exact INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE workout_logs SET ts_exact = 1 WHERE ts NOT LIKE '%T12:00:00'")
    # Heart rate for the window the exercise was done in, filled from Garmin
    # once the watch has uploaded. hr_attempts / hr_upload bound the retries
    # the same way garmin_day_probe does for whole days.
    for col, decl in (
        ("hr_avg", "INTEGER"),
        ("hr_max", "INTEGER"),
        ("hr_min", "INTEGER"),
        ("hr_samples", "INTEGER"),
        ("hr_synced_at", "TEXT"),
        ("hr_attempts", "INTEGER NOT NULL DEFAULT 0"),
        ("hr_upload", "TEXT"),
    ):
        if col not in workout_cols:
            conn.execute(f"ALTER TABLE workout_logs ADD COLUMN {col} {decl}")

    # When definitions were created and last changed. Left NULL on existing
    # rows: their real creation time was never recorded and inventing one
    # would be worse than admitting it is unknown.
    for table in ("exercises", "supplements", "challenge_items"):
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        for col in ("created_at", "updated_at"):
            if col not in cols:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")

    # Items used to belong to a single implicit challenge; give them a real
    # one so several can coexist. The default's start date is backdated to the
    # earliest completion so its statistics cover the history that exists.
    # Meal adherence. Its own module and its own table rather than challenge
    # items, because a challenge tick means "done" by its presence and "not
    # done" by its absence — a two-state model that cannot say "nobody
    # recorded this", which is the distinction meals exist to preserve.
    meals.create_schema(conn)

    change_cols = {row[1] for row in conn.execute("PRAGMA table_info(change_log)")}
    if "actor" not in change_cols:
        # Those changes genuinely predate the record, so they are marked
        # 'unknown' — the same value the connection class uses for any path
        # that does not say who it is.
        #
        # Not left null, even though null reads as the natural "no idea": the
        # commit that ends this migration stamps every null-actor row with its
        # own actor, and a column added a moment earlier is null on the whole
        # table. Leaving them null therefore attributed the entire history to
        # 'migration' — precisely the invented history this avoids. The
        # stamping is right about rows written inside its own transaction and
        # cannot tell them from rows a new column just emptied, so the
        # migration has to put these beyond its reach itself.
        conn.execute("ALTER TABLE change_log ADD COLUMN actor TEXT")
        conn.execute("UPDATE change_log SET actor = 'unknown' WHERE actor IS NULL")

    daily_cols = {row[1] for row in conn.execute("PRAGMA table_info(garmin_daily)")}
    if "sleep_score" in daily_cols:
        # Dropped rather than left to sit empty. This watch's sleep response
        # carries no sleepScores key at all, so the column never held anything
        # but NULL, and a column that can only ever be empty is worse than no
        # column: it reads as a metric that stopped working. Nothing is lost —
        # SQLite has had DROP COLUMN since 3.35 and the bookworm base is well
        # past that.
        conn.execute("ALTER TABLE garmin_daily DROP COLUMN sleep_score")
        daily_cols.discard("sleep_score")
    if "resting_hr" not in daily_cols:
        conn.execute("ALTER TABLE garmin_daily ADD COLUMN resting_hr INTEGER")
    if "steps" not in daily_cols:
        conn.execute("ALTER TABLE garmin_daily ADD COLUMN steps INTEGER")
    if "step_goal" not in daily_cols:
        conn.execute("ALTER TABLE garmin_daily ADD COLUMN step_goal INTEGER")
    if "distance_m" not in daily_cols:
        conn.execute("ALTER TABLE garmin_daily ADD COLUMN distance_m INTEGER")
    if "floors_up" not in daily_cols:
        conn.execute("ALTER TABLE garmin_daily ADD COLUMN floors_up INTEGER")
    if "floors_goal" not in daily_cols:
        conn.execute("ALTER TABLE garmin_daily ADD COLUMN floors_goal INTEGER")

    challenge_cols = {row[1] for row in conn.execute("PRAGMA table_info(challenges)")}
    if "repeat_of" not in challenge_cols:
        # Which challenge this one is another run of.
        conn.execute("ALTER TABLE challenges ADD COLUMN repeat_of INTEGER")
    if "schedule_kind" not in challenge_cols:
        # Which days a challenge is actually due. Existing ones are daily,
        # which is exactly how they behaved before.
        conn.execute(
            "ALTER TABLE challenges ADD COLUMN schedule_kind TEXT NOT NULL DEFAULT 'daily'"
        )
        conn.execute("ALTER TABLE challenges ADD COLUMN schedule_interval INTEGER")
        conn.execute("ALTER TABLE challenges ADD COLUMN schedule_weekdays TEXT")
    if "celebrated_at" not in challenge_cols:
        # When the end-of-challenge celebration was shown. Recorded so it shows
        # once and not on every page load — and NULL for challenges that ended
        # before this existed, which would otherwise all celebrate at once.
        conn.execute("ALTER TABLE challenges ADD COLUMN celebrated_at TEXT")
        conn.execute(
            "UPDATE challenges SET celebrated_at = ? "
            "WHERE end_date IS NOT NULL AND end_date < ?",
            (_now_ts(), date.today().isoformat()),
        )
    if "scoring_enabled" not in challenge_cols:
        # Points for a day kept, a deduction for one missed. Off for every
        # existing challenge: a score nobody asked for, arriving with a
        # backdated deficit already on it, is not a feature.
        conn.execute("ALTER TABLE challenges ADD COLUMN scoring_enabled INTEGER NOT NULL DEFAULT 0")
        conn.execute(
            f"ALTER TABLE challenges ADD COLUMN points_per_day INTEGER NOT NULL "
            f"DEFAULT {DEFAULT_POINTS_PER_DAY}"
        )
        conn.execute(
            f"ALTER TABLE challenges ADD COLUMN penalty_per_miss INTEGER NOT NULL "
            f"DEFAULT {DEFAULT_PENALTY_PER_MISS}"
        )
        # The day the ledger opens. NULL until scoring is switched on.
        conn.execute("ALTER TABLE challenges ADD COLUMN scoring_from TEXT")

    if "forfeit_enabled" not in challenge_cols:
        conn.execute(
            "ALTER TABLE challenges ADD COLUMN forfeit_enabled INTEGER NOT NULL DEFAULT 0"
        )
    if "forfeit_amount" not in challenge_cols:
        conn.execute(
            f"ALTER TABLE challenges ADD COLUMN forfeit_amount INTEGER NOT NULL "
            f"DEFAULT {DEFAULT_FORFEIT_AMOUNT}"
        )
    if "forfeit_unit" not in challenge_cols:
        conn.execute("ALTER TABLE challenges ADD COLUMN forfeit_unit TEXT")
    if "forfeit_from" not in challenge_cols:
        conn.execute("ALTER TABLE challenges ADD COLUMN forfeit_from TEXT")

    item_cols = {row[1] for row in conn.execute("PRAGMA table_info(challenge_items)")}
    if "challenge_id" not in item_cols:
        conn.execute("ALTER TABLE challenge_items ADD COLUMN challenge_id INTEGER")
    if "session_start" not in workout_cols:
        # The extent of the training session an entry belongs to, so heart rate
        # is read over the session rather than per exercise.
        conn.execute("ALTER TABLE workout_logs ADD COLUMN session_start TEXT")
        conn.execute("ALTER TABLE workout_logs ADD COLUMN session_end TEXT")

    if "hr_scope" not in workout_cols:
        # How an entry's heart rate was read. 'exercise' means the window
        # between its own tick and the one before it; 'session' means the
        # whole-session window, which was the only rule before 1.58.0.
        #
        # The two are not comparable — a session reading is the same number on
        # every exercise in it — so the column exists to say which one a row
        # holds rather than leaving a mixed column nobody can reason about.
        # Existing readings are stamped 'session', which is what they are; the
        # Garmin sync re-reads them per exercise as it works back through the
        # history.
        conn.execute("ALTER TABLE workout_logs ADD COLUMN hr_scope TEXT")
        conn.execute("UPDATE workout_logs SET hr_scope = 'session' WHERE hr_avg IS NOT NULL")

    if "joined_on" not in item_cols:
        # An explicit "part of the challenge from this day", for when the
        # inferred one is wrong — usually because the item predates creation
        # times being recorded at all.
        conn.execute("ALTER TABLE challenge_items ADD COLUMN joined_on TEXT")
    if "moved_from" not in item_cols:
        # Which item this one continues, when it was moved between challenges.
        conn.execute("ALTER TABLE challenge_items ADD COLUMN moved_from INTEGER")
    if "archived_at" not in item_cols:
        # When an item stopped being part of its challenge. Needed to judge a
        # past day by the items that existed then; updated_at can't stand in
        # for it because any edit moves that.
        conn.execute("ALTER TABLE challenge_items ADD COLUMN archived_at TEXT")
    orphans = conn.execute(
        "SELECT COUNT(*) FROM challenge_items WHERE challenge_id IS NULL"
    ).fetchone()[0]
    if orphans:
        existing = conn.execute(
            "SELECT id FROM challenges ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if existing:
            default_id = existing["id"]
        else:
            first_day = conn.execute(
                "SELECT MIN(day) AS d FROM challenge_completions"
            ).fetchone()["d"]
            cur = conn.execute(
                "INSERT INTO challenges (name, start_date, end_date, sort_order, archived, "
                "created_at, updated_at) VALUES (?, ?, NULL, 0, 0, ?, ?)",
                (DEFAULT_CHALLENGE_NAME, first_day or SEED_START_DATE, _now_ts(), _now_ts()),
            )
            default_id = cur.lastrowid
        conn.execute(
            "UPDATE challenge_items SET challenge_id = ? WHERE challenge_id IS NULL", (default_id,)
        )

    completion_cols = {row[1] for row in conn.execute("PRAGMA table_info(challenge_completions)")}
    if "ts" not in completion_cols:
        conn.execute("ALTER TABLE challenge_completions ADD COLUMN ts TEXT")
    if "done_on" not in completion_cols:
        # No backfill: NULL already means "done on the day it counts for",
        # which is what every row written before this existed meant.
        conn.execute("ALTER TABLE challenge_completions ADD COLUMN done_on TEXT")

    supplement_cols = {row[1] for row in conn.execute("PRAGMA table_info(supplements)")}
    added_supplement_cols = False
    for col, decl in (
        ("dose_amount", "REAL"),
        ("dose_unit", "TEXT"),
        ("quantity", "REAL"),
        ("timing", "TEXT"),
        ("brand", "TEXT"),
    ):
        if col not in supplement_cols:
            conn.execute(f"ALTER TABLE supplements ADD COLUMN {col} {decl}")
            added_supplement_cols = True
    if added_supplement_cols:
        # Backfill structured dosage by parsing the old free-text `dose`
        # (e.g. "5 g" -> amount 5, unit "g") for rows not yet migrated.
        for row in conn.execute(
            "SELECT id, dose FROM supplements WHERE dose_amount IS NULL AND dose IS NOT NULL"
        ).fetchall():
            amount, unit = _parse_dose_text(row["dose"])
            conn.execute(
                "UPDATE supplements SET dose_amount = ?, dose_unit = ? WHERE id = ?",
                (amount, unit, row["id"]),
            )


def _seed_defaults(conn):
    """Populate a fresh database so it opens onto a usable state. Each seed
    is guarded on emptiness, so it runs once and never fights the user's
    later edits/deletions."""
    if conn.execute("SELECT COUNT(*) FROM goal").fetchone()[0] == 0:
        conn.execute(
            "INSERT INTO goal (id, target_date, target_weight_kg, target_body_fat_pct, "
            "start_date, start_weight_kg) VALUES (1, ?, ?, ?, ?, ?)",
            (
                SEED_GOAL["target_date"],
                SEED_GOAL["target_weight_kg"],
                SEED_GOAL["target_body_fat_pct"],
                SEED_GOAL["start_date"],
                SEED_GOAL["start_weight_kg"],
            ),
        )
    # The goal's first version, so its history starts from a known baseline.
    if conn.execute("SELECT COUNT(*) FROM goal_history").fetchone()[0] == 0:
        row = conn.execute("SELECT * FROM goal WHERE id = 1").fetchone()
        if row:
            # On an existing database the current goal is all there is to go
            # on, and when it was last changed is unknowable — 'migrated' says
            # changed_at is when tracking began, not when the goal moved.
            seeded = dict(row) == dict(SEED_GOAL, id=1)
            _record_goal_history(conn, dict(row), "seed" if seeded else "migrated")
    if conn.execute("SELECT COUNT(*) FROM weight_logs").fetchone()[0] == 0:
        conn.execute(
            "INSERT INTO weight_logs (ts, weight_kg, body_fat_pct, notes) VALUES (?, ?, NULL, ?)",
            (f"{SEED_START_DATE}T08:00:00", SEED_START_WEIGHT, "Starting weight"),
        )
    if conn.execute("SELECT COUNT(*) FROM exercises").fetchone()[0] == 0:
        for name, equipment, category in PRESET_EXERCISES:
            conn.execute(
                "INSERT INTO exercises (name, equipment, category, is_custom, archived, "
                "created_at, updated_at, measure) VALUES (?, ?, ?, 0, 0, ?, ?, ?)",
                (
                    name, equipment, category, _now_ts(), _now_ts(),
                    "duration" if name in TIMED_PRESETS else "reps",
                ),
            )
    if conn.execute("SELECT COUNT(*) FROM supplements").fetchone()[0] == 0:
        for name, amount, unit, quantity, timing, brand in SEED_SUPPLEMENTS:
            conn.execute(
                "INSERT INTO supplements (name, dose, dose_amount, dose_unit, quantity, timing, brand, "
                "is_custom, archived, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)",
                (name, _supplement_dose_text(amount, unit, quantity), amount, unit, quantity, timing,
                 brand, _now_ts(), _now_ts()),
            )
    _seed_typed_challenge(conn)


def _default_challenge_id(conn, start_date=None):
    """The challenge new items land in when none is named: the first active
    one, created on demand so a fresh database always has somewhere to put
    them. It has no end date — the open-ended daily habit."""
    row = conn.execute(
        "SELECT id FROM challenges WHERE archived = 0 ORDER BY sort_order ASC, id ASC LIMIT 1"
    ).fetchone()
    if row:
        return row["id"]
    cur = conn.execute(
        "INSERT INTO challenges (name, start_date, end_date, sort_order, archived, created_at, "
        "updated_at) VALUES (?, ?, NULL, 0, 0, ?, ?)",
        (DEFAULT_CHALLENGE_NAME, start_date or date.today().isoformat(), _now_ts(), _now_ts()),
    )
    return cur.lastrowid


def _seed_typed_challenge(conn):
    """Seed the default typed challenge, once, referencing the seeded
    library rows. Also converts a 1.0.0 database: any legacy free-text
    (untyped) items are archived so only clean, typed items remain."""
    typed = conn.execute(
        "SELECT COUNT(*) FROM challenge_items WHERE item_type IS NOT NULL AND archived = 0"
    ).fetchone()[0]
    if typed:
        return
    conn.execute("UPDATE challenge_items SET archived = 1 WHERE item_type IS NULL")
    challenge_id = _default_challenge_id(conn, SEED_START_DATE)
    for order, spec in enumerate(SEED_CHALLENGE):
        if spec["type"] == "supplement":
            row = conn.execute(
                "SELECT id FROM supplements WHERE name = ? AND archived = 0", (spec["name"],)
            ).fetchone()
            if row is None:
                continue
            dose = spec.get("dose")
            conn.execute(
                "INSERT INTO challenge_items (label, sort_order, archived, item_type, supplement_id, "
                "dose, challenge_id, created_at, updated_at) "
                "VALUES (?, ?, 0, 'supplement', ?, ?, ?, ?, ?)",
                (f"{spec['name']}{' · ' + dose if dose else ''}", order, row["id"], dose,
                 challenge_id, _now_ts(), _now_ts()),
            )
        else:
            row = conn.execute(
                "SELECT id FROM exercises WHERE name = ? AND archived = 0", (spec["name"],)
            ).fetchone()
            if row is None:
                continue
            reps = spec.get("target_reps")
            conn.execute(
                "INSERT INTO challenge_items (label, sort_order, archived, item_type, exercise_id, "
                "target_reps, challenge_id, created_at, updated_at) "
                "VALUES (?, ?, 0, 'exercise', ?, ?, ?, ?, ?)",
                (f"{spec['name']}{' × ' + str(reps) if reps else ''}", order, row["id"], reps,
                 challenge_id, _now_ts(), _now_ts()),
            )


# --- Notifications (Home Assistant Supervisor Core API) ---


def _ha_api_request(method, path, payload=None, timeout=5):
    if not SUPERVISOR_TOKEN:
        return None, "SUPERVISOR_TOKEN not set (not running under Supervisor)"
    req = urllib.request.Request(f"{HA_API_BASE}{path}", method=method)
    req.add_header("Authorization", f"Bearer {SUPERVISOR_TOKEN}")
    req.add_header("Content-Type", "application/json")
    data = json.dumps(payload).encode() if payload is not None else None
    try:
        with urllib.request.urlopen(req, data=data, timeout=timeout) as resp:
            body = resp.read()
            return (json.loads(body) if body else None), None
    except urllib.error.HTTPError as e:
        return None, f"HTTP {e.code}: {e.read().decode('utf-8', 'ignore')}"
    except urllib.error.URLError as e:
        return None, f"connection error: {e.reason}"
    except Exception as e:  # noqa: BLE001 - never let a notify failure crash a caller
        return None, str(e)


def send_notification(message, title="Goal Tracker"):
    service = get_reminders_config()["notify_service"]
    if not service:
        return False, "no notify service configured"
    _, err = _ha_api_request(
        "POST", f"/services/notify/{service}", {"message": message, "title": title}
    )
    return err is None, err


def get_notify_services():
    data, err = _ha_api_request("GET", "/services")
    if err or not data:
        return [], err
    for entry in data:
        if entry.get("domain") == "notify":
            return sorted(entry.get("services", {}).keys()), None
    return [], None


def _parse_hhmm(value):
    try:
        hh, mm = value.split(":")
        return dtime(int(hh), int(mm))
    except (ValueError, AttributeError, TypeError):
        return None


def _opt_int(data, key):
    """Optional integer field: None/'' -> None; bad value raises ValueError(key)."""
    val = data.get(key)
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        raise ValueError(key)


def _opt_float(data, key):
    val = data.get(key)
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        raise ValueError(key)


def _redate_ts(existing_ts, existing_exact, day, time_of_day=None):
    """Work out the timestamp for an edited entry. Returns (ts, exact, error).

    Changing the date re-resolves the timestamp; leaving it alone keeps the
    original, so editing a note on something logged at 07:41 today doesn't
    quietly restamp it with the time you did the editing.

    A **time** may be given too, and it is the one way to correct when something
    happened. It exists because the heart-rate window ends at the moment an
    exercise was logged: tick the last exercise of a session an hour after
    leaving the gym and the window covers the drive home, which produces a
    confident number about the wrong half-hour. Nothing but the person who was
    there can know, so there has to be a way to say.

    A stated time is exact by definition — somebody is telling us when it was —
    so it clears the midday placeholder a backfilled entry carries.
    """
    day = (day or "").strip()
    time_of_day = (time_of_day or "").strip()
    base = day or (existing_ts or "")[:10]

    if time_of_day:
        try:
            at = dtime.fromisoformat(time_of_day)
        except ValueError:
            return None, None, "time must be HH:MM"
        try:
            stamp = datetime.combine(date.fromisoformat(base), at)
        except ValueError:
            return None, None, "date must be YYYY-MM-DD"
        if stamp > datetime.now():
            # A window cannot be read over minutes that have not happened.
            return None, None, "that time is in the future"
        return stamp.isoformat(timespec="seconds"), 1, None

    if not day or day == (existing_ts or "")[:10]:
        return existing_ts, existing_exact, None
    ts, exact, err = _resolve_ts(day)
    if err:
        return None, None, err
    return ts, exact, None


def _resolve_ts(day):
    """Turn an optional YYYY-MM-DD into a stored timestamp. Returns
    (ts, exact, None) or (None, None, error-message).

    `exact` records whether the time part is real. Logging against today reads
    the clock; an entry filed against an earlier day cannot know when it
    actually happened, so it keeps a midday placeholder and is marked inexact.
    Anything that reads the clock — heart rate, time-of-day analysis — must
    check this rather than trust the timestamp.
    """
    day = (day or "").strip()
    now = datetime.now()
    if not day:
        return now.isoformat(timespec="seconds"), 1, None
    try:
        date.fromisoformat(day)
    except ValueError:
        return None, None, "date must be YYYY-MM-DD"
    if day == now.date().isoformat():
        return now.isoformat(timespec="seconds"), 1, None
    return f"{day}T12:00:00", 0, None


# --- Garmin Connect sync ---

# How many trailing days each sync refreshes. A rolling window (rather than
# "since last sync") means transient gaps or late-arriving data self-heal.
GARMIN_SYNC_DAYS = 7
# ...but a watch that goes unsynced for longer than that window would otherwise
# lose those days for good, so each sync also chases holes further back. This is
# the default reach; `garmin_backfill_days` overrides it, and raising it is how
# you pull in history from before the add-on was installed.
GARMIN_BACKFILL_DAYS = 60
# Holes filled per sync, nearest-first: a fortnight off the charger heals on the
# next sync, while older history fills in over the following few.
GARMIN_BACKFILL_MAX = 10
# How many times a hole is re-asked about before it waits for the watch to
# upload again.
GARMIN_PROBE_ATTEMPTS = 3
# A day counts as filled once it has all three daily metrics. A day missing one
# of them is chased like a hole, so a metric that starts working (or arrives
# late from the watch) fills in across the history rather than only in the
# refresh window.
# resting_hr is listed because it arrives in the same response as sleep and is
# therefore worth chasing for days stored without it.
# steps is listed for that reason too: it rides in the same summary as Body
# Battery, so days already stored have it empty through no fault of the watch,
# and this is what fills it in backwards. A day Garmin genuinely has nothing
# for is still asked about only GARMIN_PROBE_ATTEMPTS times. distance_m is
# listed for the same reason, and covers the days that were synced knowing
# about steps but not yet about distance.
#
# Floors are deliberately absent. They need an altimeter, and a watch without
# one would have every day it ever recorded marked incomplete over a number it
# is not built to produce. That was the sleep score's mistake — it was listed
# here, this watch never reported one, and the backfill re-asked about two
# months of days forever. The column is gone now; the lesson is not.
GARMIN_DAY_METRICS = (
    "sleep_seconds", "resting_hr", "stress_avg", "body_battery_high", "steps",
    "distance_m",
)


def _garmin_upsert_day(conn, day, fields):
    """Store the metrics Garmin actually returned for `day`. Returns True if
    anything was stored.

    Only non-null metrics are written. When the watch hasn't uploaded yet
    Garmin answers with the fields present but empty, and writing those would
    erase a day already synced — so a missing metric leaves the stored one
    alone instead of nulling it.
    """
    present = {k: v for k, v in (fields or {}).items() if v is not None}
    if not present:
        return False
    cols = ["day", "synced_at"] + list(present.keys())
    vals = [day, datetime.now().isoformat(timespec="seconds")] + list(present.values())
    placeholders = ", ".join("?" for _ in cols)
    updates = ", ".join(f"{c} = excluded.{c}" for c in cols if c != "day")
    conn.execute(
        f"INSERT INTO garmin_daily ({', '.join(cols)}) VALUES ({placeholders}) "
        f"ON CONFLICT(day) DO UPDATE SET {updates}",
        vals,
    )
    return True


def _garmin_record_probe(conn, day, device_upload):
    conn.execute(
        "INSERT INTO garmin_day_probe (day, attempts, last_attempt, device_upload) "
        "VALUES (?, 1, ?, ?) "
        "ON CONFLICT(day) DO UPDATE SET attempts = attempts + 1, "
        "last_attempt = excluded.last_attempt, device_upload = excluded.device_upload",
        (day, datetime.now().isoformat(timespec="seconds"), device_upload),
    )


def _garmin_day_is_filled(conn, day):
    row = conn.execute(
        f"SELECT {', '.join(GARMIN_DAY_METRICS)} FROM garmin_daily WHERE day = ?", (day,)
    ).fetchone()
    return bool(row) and all(row[c] is not None for c in GARMIN_DAY_METRICS)


def _garmin_sync_one_day(conn, client, day, device_upload):
    """Fetch one day and store whatever came back. A day left without all its
    metrics stays on the probe list, so it keeps being chased — that covers a
    day the watch hasn't finished uploading as well as a metric that was
    failing to parse and later starts working."""
    fields = garmin_client.fetch_day(client, day)
    stored = _garmin_upsert_day(conn, day, fields)
    if _garmin_day_is_filled(conn, day):
        conn.execute("DELETE FROM garmin_day_probe WHERE day = ?", (day,))
    else:
        _garmin_record_probe(conn, day, device_upload)
    return stored


def _garmin_backfill_days(conn, today, device_upload, horizon=None):
    """Days behind the refresh window that are still missing data, nearest day
    first, capped at GARMIN_BACKFILL_MAX.

    A hole is re-asked about a few times and then left alone until the watch
    uploads again — an upload is the only thing that can turn a permanently
    empty day (one the watch wasn't worn) into a day with data, so it is what
    re-opens the retries.
    """
    have = {
        r["day"]
        for r in conn.execute(
            f"SELECT day, {', '.join(GARMIN_DAY_METRICS)} FROM garmin_daily"
        )
        if all(r[c] is not None for c in GARMIN_DAY_METRICS)
    }
    probes = {r["day"]: r for r in conn.execute("SELECT * FROM garmin_day_probe")}
    out = []
    for offset in range(GARMIN_SYNC_DAYS, (horizon or GARMIN_BACKFILL_DAYS) + 1):
        day = (today - timedelta(days=offset)).isoformat()
        if day in have:
            continue
        probe = probes.get(day)
        if (
            probe
            and probe["attempts"] >= GARMIN_PROBE_ATTEMPTS
            and (probe["device_upload"] or "") == (device_upload or "")
        ):
            continue
        out.append(day)
        if len(out) >= GARMIN_BACKFILL_MAX:
            break
    return out


def _garmin_upsert_activity(conn, a):
    payload = {**a, "synced_at": datetime.now().isoformat(timespec="seconds")}
    conn.execute(
        "INSERT INTO garmin_activities "
        "(activity_id, start_time, activity_type, name, duration_sec, distance_m, calories, avg_hr, max_hr, synced_at) "
        "VALUES (:activity_id, :start_time, :activity_type, :name, :duration_sec, :distance_m, :calories, :avg_hr, :max_hr, :synced_at) "
        "ON CONFLICT(activity_id) DO UPDATE SET "
        "start_time = excluded.start_time, activity_type = excluded.activity_type, name = excluded.name, "
        "duration_sec = excluded.duration_sec, distance_m = excluded.distance_m, calories = excluded.calories, "
        "avg_hr = excluded.avg_hr, max_hr = excluded.max_hr, synced_at = excluded.synced_at",
        payload,
    )


# How far back logged exercises are chased for heart rate, and how many times
# each is re-asked about before it waits for the watch to upload again.
GARMIN_HR_BACKFILL_DAYS = 21
# How far back the one-off re-read of session-wide readings reaches. Wider than
# the backfill window because it is catching up on history rather than chasing
# a watch that has not uploaded yet, and self-limiting: a row re-read per
# exercise is stamped and never looked at again.
GARMIN_HR_RESCOPE_DAYS = 180
# Days of history re-read per sync. One Garmin heart-rate call per day, so an
# unbounded pass would turn a routine sync into a hundred requests.
GARMIN_HR_RESCOPE_DAYS_PER_SYNC = 8
GARMIN_HR_ATTEMPTS = 3
# Fewer samples than this in the window is noise, not a heart rate.
GARMIN_HR_MIN_SAMPLES = 2


# Exercises logged more than this far apart are separate sessions. Logging five
# exercises after one workout should be one heart-rate window, not five
# overlapping ones over the same period.
SESSION_GAP_MINUTES = 90


def _session_groups(rows, gap_minutes=SESSION_GAP_MINUTES):
    """Split entries (ordered by ts, real times only) into training sessions on
    the gaps between them."""
    sessions, current, previous = [], [], None
    for row in rows:
        try:
            at = datetime.fromisoformat(row["ts"])
        except (ValueError, TypeError):
            continue
        if previous is not None and (at - previous).total_seconds() > gap_minutes * 60:
            sessions.append(current)
            current = []
        current.append(row)
        previous = at
    if current:
        sessions.append(current)
    return sessions


def _session_extent(session, default_minutes, declared_start=None):
    """(start, end) of a session: back from the first exercise by its own
    duration, forward to when the last one was logged.

    A start somebody pressed replaces the guess, on the same terms as the
    per-exercise windows — only when it precedes the first tick and is not
    further back than the configured window, so a session left open since the
    morning cannot stretch the extent across the day.
    """
    first, last = session[0], session[-1]
    window = _hr_window(first, default_minutes)
    if window is None:
        return None
    start, _ = window
    if declared_start:
        try:
            at = datetime.fromisoformat(first["ts"])
        except (ValueError, TypeError):
            at = None
        # Used whenever it falls inside the capped window — it may narrow it (a
        # start pressed after the guess reaches back) or widen it (a warm-up
        # begun before the first tick). The cap is what rejects a session left
        # open since the morning.
        if at and at - timedelta(minutes=default_minutes) <= declared_start < at:
            start = declared_start
    try:
        end = datetime.fromisoformat(last["ts"])
    except (ValueError, TypeError):
        return None
    return start, max(end, start)


def _exact_workouts_on(conn, day):
    return conn.execute(
        "SELECT id, ts, duration_sec FROM workout_logs "
        "WHERE substr(ts, 1, 10) = ? AND ts_exact = 1 ORDER BY ts ASC, id ASC",
        (day,),
    ).fetchall()


def _hr_window(row, default_minutes):
    """The window an exercise was performed in: it ends when the entry was
    logged (you log after finishing) and runs back by the entry's own duration,
    or by the configured default when it has none."""
    try:
        end = datetime.fromisoformat(row["ts"])
    except (ValueError, TypeError):
        return None
    seconds = row["duration_sec"] if row["duration_sec"] else default_minutes * 60
    return end - timedelta(seconds=int(seconds)), end


def _training_start_for(conn, day):
    """When training was declared started on `day`, if it was.

    The first exercise of a session has nothing before it, so its window runs
    back by a guessed default. A start somebody pressed is better than a guess,
    and it is the only thing that can include a warm-up done before the first
    tick.
    """
    row = conn.execute(
        "SELECT started_at FROM training_sessions WHERE substr(started_at, 1, 10) = ? "
        "ORDER BY started_at ASC LIMIT 1",
        (day,),
    ).fetchone()
    if row is None:
        return None
    try:
        return datetime.fromisoformat(row["started_at"])
    except (ValueError, TypeError):
        return None


def _exercise_windows(session, default_minutes, declared_start=None):
    """Per-exercise heart-rate windows for one session: {row_id: (start, end)}.

    You log an exercise as you finish it, so the stretch between the previous
    tick and this one *is* the exercise that sat between them. That makes the
    gaps between ticks real boundaries, and a session of six exercises ticked
    twenty minutes apart holds six different heart rates rather than one
    repeated six times.

    Three rules keep it honest:

    * The **first** entry of a session has no predecessor. If training was
      declared started that day, the window runs from there — a pressed start
      beats a guess, and it is the only thing that covers a warm-up done before
      the first tick. Otherwise it keeps the original rule: back by its own
      duration, or by the configured default.
    * Entries sharing a timestamp **share a window**. Two exercises ticked in
      the same second were ticked together, and nothing in the data can say
      which of them the preceding minutes belonged to.
    * A window never reaches back further than `default_minutes`. A two-hour
      gap between ticks is a break, not a two-hour exercise, and averaging the
      break into it would drag every reading toward resting.
    """
    stamps = []
    for row in session:
        try:
            at = datetime.fromisoformat(row["ts"])
        except (ValueError, TypeError):
            continue
        if not stamps or stamps[-1][0] != at:
            stamps.append((at, [row]))
        else:
            stamps[-1][1].append(row)
    if not stamps:
        return {}

    cap = timedelta(minutes=default_minutes)
    windows = {}
    for i, (at, rows) in enumerate(stamps):
        if i == 0:
            first = rows[0]
            seconds = first["duration_sec"] if first["duration_sec"] else default_minutes * 60
            start = at - timedelta(seconds=int(seconds))
            # Same rule as the session extent: inside the capped window it
            # replaces the guess, narrowing or widening; outside it is a stale
            # start and ignored.
            if declared_start and at - cap <= declared_start < at:
                start = declared_start
        else:
            start = max(stamps[i - 1][0], at - cap)
        if start >= at:
            continue  # no measurable stretch; the caller falls back
        for row in rows:
            windows[row["id"]] = (start, at)
    return windows


def _hr_summary(series, start, end):
    """avg / max / min over the samples inside [start, end]."""
    lo, hi = start.timestamp(), end.timestamp()
    beats = [bpm for at, bpm in series if lo <= at <= hi]
    if len(beats) < GARMIN_HR_MIN_SAMPLES:
        return None
    return {
        "hr_avg": round(sum(beats) / len(beats)),
        "hr_max": max(beats),
        "hr_min": min(beats),
        "hr_samples": len(beats),
    }


def _garmin_hr_candidates(conn, today):
    """Logged exercises still without a heart rate, newest first.

    An entry is re-asked about a few times and then left alone until the watch
    uploads again — the same rule the daily backfill uses, for the same reason:
    only an upload can turn an empty window into real samples.
    """
    since = (today - timedelta(days=GARMIN_HR_BACKFILL_DAYS)).isoformat()
    rescope_since = (today - timedelta(days=GARMIN_HR_RESCOPE_DAYS)).isoformat()
    return conn.execute(
        "SELECT id, ts, duration_sec, hr_attempts, hr_upload FROM workout_logs "
        # ts_exact = 0 means the time is a midday placeholder, so there is no
        # real window to read a heart rate from. Filling one in would be
        # inventing data.
        "WHERE ts_exact = 1 AND ("
        #   a reading that was never taken, within the usual backfill window
        "  (hr_avg IS NULL AND substr(ts, 1, 10) >= ?)"
        #   or one taken under the old session-wide rule, which is re-read per
        #   exercise. This reaches back further than the backfill window
        #   because it is a one-off pass over history, and it stops on its own:
        #   once a row is stamped 'exercise' it stops matching.
        "  OR (hr_avg IS NOT NULL AND COALESCE(hr_scope, 'session') <> 'exercise'"
        "      AND substr(ts, 1, 10) >= ?)"
        ") ORDER BY ts DESC LIMIT 200",
        (since, rescope_since),
    ).fetchall()


def _garmin_sync_heart_rates(conn, client, today, device_upload):
    """Fill in heart rate for logged exercises. Returns how many were filled.

    One heart-rate call per day covers every entry logged that day.
    """
    filled = 0
    by_day = {}
    # Read once: get_garmin_config() parses options.json off disk.
    window_minutes = get_garmin_config()["hr_window_minutes"]

    wanted = {}
    for row in _garmin_hr_candidates(conn, today):
        if row["hr_attempts"] >= GARMIN_HR_ATTEMPTS and (row["hr_upload"] or "") == (
            device_upload or ""
        ):
            continue
        wanted.setdefault(row["ts"][:10], set()).add(row["id"])

    # Newest first, and only a few days of history per sync: each day costs one
    # heart-rate call, and the re-read of older sessions must not turn a routine
    # sync into a hundred requests.
    for day in sorted(wanted, reverse=True)[:GARMIN_HR_RESCOPE_DAYS_PER_SYNC]:
        # Each iteration can fetch a day's series, so the previous day's updates
        # are committed rather than held under the write lock across that call.
        conn.commit()
        ids = wanted[day]
        # Sessions are built from every exercise logged that day, not only the
        # ones missing a heart rate, so a session's extent is the real one.
        for session in _session_groups(_exact_workouts_on(conn, day)):
            member_ids = [row["id"] for row in session]
            if not ids.intersection(member_ids):
                continue
            declared = _training_start_for(conn, day)
            extent = _session_extent(session, window_minutes, declared)
            if extent is None:
                continue
            if day not in by_day:
                by_day[day] = garmin_client.fetch_heart_rate_series(client, day)
            series = by_day[day]
            session_summary = _hr_summary(series, *extent)
            # Whether the session reading means anything, which decides if it
            # can stand in for an exercise whose own window was too thin.
            session_is_plausible = (
                (extent[1] - extent[0]).total_seconds() <= SESSION_GAP_MINUTES * 60
            )
            start_iso = extent[0].isoformat(timespec="seconds")
            end_iso = extent[1].isoformat(timespec="seconds")
            windows = _exercise_windows(session, window_minutes, declared)

            for row in session:
                window = windows.get(row["id"])
                summary = _hr_summary(series, *window) if window else None
                scope = "exercise"
                if summary is None and session_is_plausible:
                    # Too few samples in this exercise's own stretch — a short
                    # gap between ticks, or a watch that was off the wrist for
                    # it. The session reading is what the previous versions
                    # would have given, so fall back to it rather than drop a
                    # reading, and say which one this is.
                    summary, scope = session_summary, "session"
                elif summary is None:
                    # ...but only while the session is one. Sessions chain on a
                    # 90-minute gap, so an evening of Kegels, a gym session and
                    # more Kegels becomes a single 155-minute block, and its
                    # average is a reading of nothing in particular — it put the
                    # barbell work's peak on a Kegel done two hours earlier.
                    # Past that, no reading is the honest answer.
                    summary, scope = None, None
                if summary:
                    conn.execute(
                        "UPDATE workout_logs SET hr_avg = ?, hr_max = ?, hr_min = ?, "
                        "hr_samples = ?, hr_scope = ?, hr_synced_at = ?, "
                        "hr_attempts = hr_attempts + 1, hr_upload = ?, "
                        "session_start = ?, session_end = ? WHERE id = ?",
                        (
                            summary["hr_avg"], summary["hr_max"], summary["hr_min"],
                            summary["hr_samples"], scope,
                            datetime.now().isoformat(timespec="seconds"), device_upload,
                            start_iso, end_iso, row["id"],
                        ),
                    )
                    filled += 1
                else:
                    conn.execute(
                        "UPDATE workout_logs SET hr_attempts = hr_attempts + 1, hr_upload = ?, "
                        "session_start = ?, session_end = ? WHERE id = ?",
                        (device_upload, start_iso, end_iso, row["id"]),
                    )
    return filled


def _garmin_do_sync(conn):
    """Refresh the trailing GARMIN_SYNC_DAYS of wellness data, chase any holes
    behind that window, pull activities over the whole span, and fill in heart
    rate for logged exercises (idempotent upserts). Records the last-sync
    timestamp; on failure records the error and re-raises.

    Committed in stages rather than once at the end. SQLite takes the write lock
    at a connection's first write and holds it until commit, so a single
    transaction around the whole function held it across every HTTP call in
    here — seven days of wellness, up to ten backfill days, the activities
    call, and eight heart-rate calls. Anything the person did in the app
    meanwhile waited on it and then failed: Python's sqlite3 gives a 5-second
    busy timeout, and this routinely runs longer than that, so logging a
    workout mid-sync hung for five seconds and raised "database is locked".

    Staged commits also mean a sync that dies on day five keeps days one to
    four. Every write in here is an idempotent upsert, so the next run redoes
    the window regardless and there is nothing to be gained by holding it all
    back.
    """
    try:
        client = garmin_client.get_client()
        today = date.today()
        # Fetched once per sync: every day stored or probed is stamped with the
        # watch upload it was fetched under.
        device_upload = garmin_client.device_last_upload(client)
        start = today - timedelta(days=GARMIN_SYNC_DAYS - 1)
        days = 0
        for offset in range(GARMIN_SYNC_DAYS):
            d = (start + timedelta(days=offset)).isoformat()
            if _garmin_sync_one_day(conn, client, d, device_upload):
                days += 1
            conn.commit()  # before the next day's fetch, not after all of them
        backfilled = 0
        holes = _garmin_backfill_days(
            conn, today, device_upload, get_garmin_config()["backfill_days"]
        )
        for d in holes:
            if _garmin_sync_one_day(conn, client, d, device_upload):
                backfilled += 1
            conn.commit()
        # One activities call covering the refresh window and any holes: they
        # are keyed by Garmin's own id, so a wider range just re-upserts.
        act_start = min([start.isoformat()] + holes)
        activities = garmin_client.fetch_activities(client, act_start, today.isoformat())
        for a in activities:
            _garmin_upsert_activity(conn, a)
        # No network call between these writes, so one commit covers them, and
        # it has to land before the heart-rate pass starts fetching.
        conn.commit()
        heart_rates = _garmin_sync_heart_rates(conn, client, today, device_upload)
        conn.commit()
        _set_app_state(conn, "garmin_last_sync", datetime.now().isoformat(timespec="seconds"))
        _set_app_state(conn, "garmin_device_last_upload", device_upload or "")
        _set_app_state(conn, "garmin_last_error", "")
        return {
            "days": days,
            "backfilled": backfilled,
            "activities": len(activities),
            "heart_rates": heart_rates,
        }
    except Exception as e:  # noqa: BLE001 - surface the message, never crash the caller
        _set_app_state(conn, "garmin_last_error", str(e))
        raise


# --- Domain helpers ---


def _now_ts():
    return datetime.now().isoformat(timespec="seconds")


def _record_goal_history(conn, goal, source):
    """Append the goal as it now stands. `source` says why: 'seed' for the
    starting goal, 'migrated' for the state found when history started being
    kept (its changed_at is when tracking began, not when the goal changed),
    'edit' for a real change."""
    conn.execute(
        "INSERT INTO goal_history (changed_at, source, target_date, target_weight_kg, "
        "target_body_fat_pct, start_date, start_weight_kg) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            _now_ts(),
            source,
            goal.get("target_date"),
            goal.get("target_weight_kg"),
            goal.get("target_body_fat_pct"),
            goal.get("start_date"),
            goal.get("start_weight_kg"),
        ),
    )


def _get_goal(conn):
    row = conn.execute("SELECT * FROM goal WHERE id = 1").fetchone()
    return dict(row) if row else dict(SEED_GOAL, id=1)


def _get_profile(conn):
    row = conn.execute("SELECT * FROM profile WHERE id = 1").fetchone()
    if row:
        return dict(row)
    return {
        "id": 1,
        "sex": None,
        "age": None,
        "activity_level": None,
        "activity_level_set_at": None,
        "updated_at": None,
    }


def _weight_progress(conn):
    """Everything the home screen needs to render goal progress, derived
    from the weight log plus the goal row."""
    goal = _get_goal(conn)
    logs = [
        dict(r)
        for r in conn.execute(
            "SELECT id, ts, weight_kg, body_fat_pct, body_fat_pct_raw, bf_correction_id, "
            "notes, device FROM weight_logs ORDER BY ts ASC, id ASC"
        )
    ]
    latest = logs[-1] if logs else None
    current_weight = latest["weight_kg"] if latest else goal.get("start_weight_kg")
    latest_bf = next(
        (l["body_fat_pct"] for l in reversed(logs) if l["body_fat_pct"] is not None), None
    )
    first_bf = next((l["body_fat_pct"] for l in logs if l["body_fat_pct"] is not None), None)

    lean_mass = (
        round(current_weight * (1 - latest_bf / 100.0), 1)
        if current_weight is not None and latest_bf is not None
        else None
    )

    def pct(start, current, target):
        if start is None or current is None or target is None or start == target:
            return None
        return max(0, min(100, round((current - start) / (target - start) * 100, 1)))

    weight_progress = pct(goal.get("start_weight_kg"), current_weight, goal.get("target_weight_kg"))
    bf_progress = pct(first_bf, latest_bf, goal.get("target_body_fat_pct"))

    days_remaining = None
    if goal.get("target_date"):
        try:
            days_remaining = (date.fromisoformat(goal["target_date"]) - date.today()).days
        except ValueError:
            days_remaining = None

    return {
        "goal": goal,
        "current_weight_kg": current_weight,
        "current_body_fat_pct": latest_bf,
        "lean_mass_kg": lean_mass,
        "weight_to_target_kg": (
            round(goal["target_weight_kg"] - current_weight, 1)
            if current_weight is not None and goal.get("target_weight_kg") is not None
            else None
        ),
        "weight_progress_pct": weight_progress,
        "body_fat_progress_pct": bf_progress,
        "days_remaining": days_remaining,
        "forecast": _forecast(logs, goal),
        "logs": logs,
    }


def _forecast(logs, goal):
    """Weight forecast plus the body-fat trend that shares its target date.
    Body fat gets projected even when the weight trend can't be defined (they
    fail independently: bf is logged less often than weight)."""
    forecast = _weight_forecast(logs, goal)
    target_date = None
    if goal.get("target_date"):
        try:
            target_date = date.fromisoformat(goal["target_date"])
        except ValueError:
            target_date = None
    if target_date is None:
        return {**forecast, "bf_available": False}
    combined = {**forecast, **_body_fat_forecast(logs, goal, target_date)}
    return {**combined, **_composition_implication(logs, combined, target_date)}


# Lean mass a natural trainee can add, per month, being generous. Published
# figures cluster around 0.25-0.5 kg for anyone past their first year, and up
# to about 1 kg for a true novice. The ceiling here is the generous end on
# purpose: this exists to catch the arithmetically impossible, not to referee
# anybody's training.
PLAUSIBLE_LEAN_GAIN_KG_PER_MONTH = 1.0


def _composition_implication(logs, forecast, target_date):
    """What the weight and body-fat projections jointly imply about fat and
    lean mass — and whether that implication is physically possible.

    The two trends are fitted independently, which is right (they are logged at
    different rates and fail separately) but leaves nothing checking that the
    pair makes sense together. They can and do imply nonsense: a projection of
    +3.2 kg alongside a fall from 27.6% to 16.8% means losing 10.3 kg of fat
    while adding 13.5 kg of lean, which is roughly seven times any rate a
    natural trainee achieves.

    Rather than silently correcting either fit, this states the implication in
    the physical quantities — kilograms of fat and lean, which a person can
    sanity-check — and flags it when the lean figure is not achievable. The
    projections are the thing at fault in that case, not the body.
    """
    if not forecast.get("available") or not forecast.get("bf_available"):
        return {}

    latest_w = latest_bf = None
    for l in logs:
        if l.get("weight_kg") is not None:
            latest_w = l["weight_kg"]
        if l.get("body_fat_pct") is not None:
            latest_bf = l["body_fat_pct"]
    if latest_w is None or latest_bf is None:
        return {}

    proj_w = forecast.get("projected_weight_kg")
    proj_bf = forecast.get("bf_projected_pct")
    if proj_w is None or proj_bf is None:
        return {}

    fat_now, fat_then = latest_w * latest_bf / 100.0, proj_w * proj_bf / 100.0
    lean_now, lean_then = latest_w - fat_now, proj_w - fat_then
    lean_delta = lean_then - lean_now

    months = max((target_date - date.today()).days, 1) / 30.44
    lean_per_month = lean_delta / months

    return {
        "implied_fat_change_kg": round(fat_then - fat_now, 1),
        "implied_lean_change_kg": round(lean_delta, 1),
        "implied_lean_kg_per_month": round(lean_per_month, 2),
        # Only a gain is checked. Losing lean quickly is unfortunate and
        # entirely possible; gaining it quickly is not.
        "implied_lean_implausible": bool(
            lean_per_month > PLAUSIBLE_LEAN_GAIN_KG_PER_MONTH
        ),
        "plausible_lean_kg_per_month": PLAUSIBLE_LEAN_GAIN_KG_PER_MONTH,
    }


# How much history a trend is fitted over. A projection four months out is a
# statement about the current trend, and a fit over everything since July lets a
# long-abandoned starting point drag on it — with weight, where day-to-day noise
# is larger than the weekly signal, the whole answer can hinge on which early
# readings happen to be included.
TREND_WINDOW_DAYS = 28
# Below this the window is not used at all. Fewer than four points is too few to
# be selective about, and dropping any of them would make the fit worse rather
# than more current.
TREND_MIN_POINTS = 4


def _recent_points(points, window_days=TREND_WINDOW_DAYS, min_points=TREND_MIN_POINTS):
    """The trailing window of a (date, value) series, widened when it is sparse.

    Anchored on the most recent reading rather than on today: someone who
    stopped logging a month ago should still get a fit over their last month of
    data, rather than an empty window and no forecast at all.

    If the window holds fewer than `min_points`, the most recent `min_points`
    are used regardless of age — a slightly stale fit beats refusing to answer.
    """
    if len(points) <= min_points:
        return points
    cutoff = points[-1][0] - timedelta(days=window_days)
    recent = [p for p in points if p[0] >= cutoff]
    return recent if len(recent) >= min_points else points[-min_points:]


# Two-tailed t at 95%, by degrees of freedom. A lookup rather than a dependency:
# this add-on ships flask, waitress and garminconnect, and pulling in scipy to
# read one number off a table would be the largest thing in the image.
_T95 = {
    1: 12.706, 2: 4.303, 3: 3.182, 4: 2.776, 5: 2.571, 6: 2.447, 7: 2.365,
    8: 2.306, 9: 2.262, 10: 2.228, 11: 2.201, 12: 2.179, 13: 2.160, 14: 2.145,
    15: 2.131, 16: 2.120, 17: 2.110, 18: 2.101, 19: 2.093, 20: 2.086,
    21: 2.080, 22: 2.074, 23: 2.069, 24: 2.064, 25: 2.060, 26: 2.056,
    27: 2.052, 28: 2.048, 29: 2.045, 30: 2.042,
}


def _t95(df):
    return _T95.get(df, 1.96)  # normal approximation past 30


def _trend_band(points, slope, intercept, d0, at_days, samples=14):
    """95% confidence band for the fitted line, sampled across `at_days`.

    This is the interval for the **mean response** — where the underlying trend
    plausibly sits — not a prediction interval for a single future weigh-in.
    The distinction matters and the narrower one is the right choice here: the
    question a goal answers is "where is this heading", and a prediction
    interval would additionally carry the two or three kilos of day-to-day water
    movement, producing a band so wide it says nothing about the trend at all.

    The band is a hyperbola, narrowest at the centre of the fitted data and
    flaring with distance from it — which is the honest shape. Extrapolating
    four months from four weeks of readings is uncertain in a way a straight
    dashed line has no way of showing.

    Returns [] when there is nothing to say: fewer than three points leaves no
    residuals to estimate scatter from.
    """
    n = len(points)
    if n < 3 or not at_days:
        return []
    xs = [(d - d0).days for d, _ in points]
    xbar = sum(xs) / n
    sxx = sum((x - xbar) ** 2 for x in xs)
    if sxx == 0:
        return []
    residuals = [v - (intercept + slope * x) for x, (_, v) in zip(xs, points)]
    s = (sum(r * r for r in residuals) / (n - 2)) ** 0.5
    t = _t95(n - 2)

    lo_day, hi_day = min(at_days), max(at_days)
    step = (hi_day - lo_day) / (samples - 1) if samples > 1 else 0
    out = []
    for i in range(samples):
        x = lo_day + step * i
        half = t * s * ((1.0 / n) + ((x - xbar) ** 2) / sxx) ** 0.5
        centre = intercept + slope * x
        out.append((d0 + timedelta(days=round(x)), centre - half, centre + half))
    return out


def _slope_stderr(points, slope, intercept, d0):
    """Standard error of the fitted slope, per day.

    The trend is only worth reporting a direction for when it is larger than
    its own uncertainty. Weight carries several kilos of day-to-day water
    movement against a weekly signal of a few hundred grams, so a short window
    can easily produce a slope whose *sign* is arbitrary — and a badge that
    flips between "behind" and "off track" on nothing teaches people to ignore
    it. Comparing the slope to this is the cheapest honest guard against that.

    Needs three points: with two the line passes through both exactly, there
    are no residuals, and the uncertainty is unknowable rather than zero.
    """
    n = len(points)
    if n < 3:
        return None
    xs = [(d - d0).days for d, _ in points]
    xbar = sum(xs) / n
    sxx = sum((x - xbar) ** 2 for x in xs)
    if sxx == 0:
        return None
    residuals = [v - (intercept + slope * x) for x, (_, v) in zip(xs, points)]
    variance = sum(r * r for r in residuals) / (n - 2)
    return (variance / sxx) ** 0.5


def _linear_trend(points):
    """Least-squares fit over (date, value) points. Returns (fit_fn, d0, slope)
    where fit_fn(date) -> value, or None if a line can't be defined (fewer than
    two points, or all on the same day)."""
    if len(points) < 2:
        return None
    d0 = points[0][0]
    xs = [(d - d0).days for d, _ in points]
    ys = [v for _, v in points]
    n = len(xs)
    xbar = sum(xs) / n
    ybar = sum(ys) / n
    sxx = sum((x - xbar) ** 2 for x in xs)
    if sxx == 0:
        return None
    slope = sum((x - xbar) * (y - ybar) for x, y in zip(xs, ys)) / sxx
    intercept = ybar - slope * xbar
    return (lambda d: intercept + slope * (d - d0).days), d0, slope


def _body_fat_forecast(logs, goal, target_date):
    """Body-fat linear trend projected to the same goal date as the weight
    forecast, so both can be drawn on one chart. Independent of the weight
    trend (body fat is logged less often), but shares the target date."""
    bf_points = []
    for l in logs:
        bf = l["body_fat_pct"]
        if bf is None:
            continue
        try:
            d = date.fromisoformat(l["ts"][:10])
        except (ValueError, TypeError):
            continue
        bf_points.append((d, bf))
    # Same trailing window as the weight trend. Body fat is logged less often,
    # so the sparse fallback in _recent_points does most of the work here — it
    # will usually take the last four readings whatever their age.
    fitted = _recent_points(bf_points)
    fit = _linear_trend(fitted)
    if fit is None:
        return {"bf_available": False}
    fit_fn, d0, slope = fit
    projected = fit_fn(target_date)

    out = {
        "bf_available": True,
        "bf_slope_per_week": round(slope * 7, 2),
        "bf_projected_pct": round(projected, 1),
        # Two points for drawing the body-fat trend across the same chart.
        "bf_trend": [
            {"ts": d0.isoformat(), "body_fat_pct": round(fit_fn(d0), 1)},
            {"ts": target_date.isoformat(), "body_fat_pct": round(projected, 1)},
        ],
        "bf_status": None,
        "bf_required_per_week": None,
        "bf_projected_date": None,
        "bf_fit_days": (fitted[-1][0] - d0).days,
        "bf_fit_points": len(fitted),
        "bf_trend_unclear": False,
        "bf_trend_band": [
            {"ts": d.isoformat(), "lo": round(lo, 1), "hi": round(hi, 1)}
            for d, lo, hi in _trend_band(
                fitted, slope, fit_fn(d0), d0, [0, (target_date - d0).days]
            )
        ],
    }

    target_bf = goal.get("target_body_fat_pct")
    if target_bf is None:
        # A trend is still worth drawing and stating; there is simply nothing
        # to be ahead of or behind.
        return out

    current_bf = bf_points[-1][1]
    # No start_body_fat_pct on the goal, so the first reading ever stands in —
    # from the full series, not the window, for the same reason as the weight
    # forecast: which way counts as progress is a property of the goal.
    start_bf = bf_points[0][1]
    direction = 1.0 if target_bf >= start_bf else -1.0
    signed_margin = (projected - target_bf) * direction

    # A wider band than the weight forecast's 0.3 kg. Body fat is measured far
    # less precisely — bioimpedance drifts with hydration by more than this in
    # a morning — so a tighter band would flip the badge on noise rather than
    # on progress.
    bf_stderr = _slope_stderr(fitted, slope, fit_fn(d0), d0)
    out["bf_trend_unclear"] = bool(bf_stderr is not None and abs(slope) < bf_stderr)

    if out["bf_trend_unclear"]:
        out["bf_status"] = "unclear"
    elif slope * direction < 0:
        out["bf_status"] = "off_track"
    elif signed_margin >= 0.5:
        out["bf_status"] = "ahead"
    elif signed_margin <= -0.5:
        out["bf_status"] = "behind"
    else:
        out["bf_status"] = "on_track"

    days_left = (target_date - date.today()).days
    if days_left > 0:
        out["bf_required_per_week"] = round((target_bf - current_bf) / (days_left / 7.0), 2)

    # When the trend reaches the target, if it does and it is still ahead.
    if slope != 0:
        cross = d0 + timedelta(days=round((target_bf - fit_fn(d0)) / slope))
        if (cross - date.today()).days >= 0 and slope * direction > 0:
            out["bf_projected_date"] = cross.isoformat()

    return out


def _weight_forecast(logs, goal):
    """Least-squares linear trend over the logged weights, projected to the
    goal date — enough to answer 'am I on track?' without any heavy stats
    dependency. Weekly weigh-ins are sparse and roughly linear over a few
    months, so a straight line is the honest model here."""
    target_weight = goal.get("target_weight_kg")
    target_date_str = goal.get("target_date")
    points = []
    for l in logs:
        try:
            d = date.fromisoformat(l["ts"][:10])
        except (ValueError, TypeError):
            continue
        points.append((d, l["weight_kg"]))
    # Need at least two weigh-ins on different days to define a trend.
    if len(points) < 2 or target_weight is None or not target_date_str:
        return {"status": "insufficient", "available": False}
    try:
        target_date = date.fromisoformat(target_date_str)
    except ValueError:
        return {"status": "insufficient", "available": False}

    # `points` stays the full history — the start weight and the direction of
    # improvement are facts about the whole goal. `fitted` is the trailing
    # window the line is actually drawn through.
    fitted = _recent_points(points)
    d0 = fitted[0][0]
    xs = [(d - d0).days for d, _ in fitted]
    ys = [w for _, w in fitted]
    n = len(xs)
    xbar = sum(xs) / n
    ybar = sum(ys) / n
    sxx = sum((x - xbar) ** 2 for x in xs)
    if sxx == 0:  # all weigh-ins on the same day
        return {"status": "insufficient", "available": False}
    slope = sum((x - xbar) * (y - ybar) for x, y in zip(xs, ys)) / sxx
    intercept = ybar - slope * xbar

    def fit(d):
        return intercept + slope * (d - d0).days

    current_weight = ys[-1]
    start_weight = goal.get("start_weight_kg")
    if start_weight is None:
        # The first weigh-in ever, not the first in the window: which way
        # counts as progress is a property of the goal, and windowing it would
        # let a fortnight of noise reverse the definition of "ahead".
        start_weight = points[0][1]
    # Direction of improvement: bulking (target above start) vs cutting.
    direction = 1.0 if target_weight >= start_weight else -1.0

    projected = fit(target_date)
    # How far the projection lands past the target, measured the "good" way.
    signed_margin = (projected - target_weight) * direction

    # A slope smaller than its own standard error is not a direction, it is
    # noise. Say so rather than picking a verdict that will reverse next week.
    stderr = _slope_stderr(fitted, slope, intercept, d0)
    unclear = stderr is not None and abs(slope) < stderr

    if unclear:
        status = "unclear"
    elif slope * direction < 0:
        status = "off_track"  # trending away from the target
    elif signed_margin >= 0.3:
        status = "ahead"
    elif signed_margin <= -0.3:
        status = "behind"
    else:
        status = "on_track"

    # When the trend line reaches the target (if it does, in the future).
    projected_date = None
    if slope != 0:
        cross_day = (target_weight - intercept) / slope
        cross = d0 + timedelta(days=round(cross_day))
        if (cross - date.today()).days >= 0 and slope * direction > 0:
            projected_date = cross.isoformat()

    today = date.today()
    days_left = (target_date - today).days
    required_per_week = None
    if days_left > 0:
        required_per_week = round((target_weight - current_weight) / (days_left / 7.0), 2)

    return {
        "available": True,
        "status": status,
        # How much history the line was fitted through, so the page can say so
        # rather than implying the trend describes everything on the chart.
        "fit_days": (fitted[-1][0] - d0).days,
        "fit_points": len(fitted),
        # True when the slope is smaller than its own standard error — the data
        # does not establish a direction, whatever the fitted line happens to do.
        "trend_unclear": bool(unclear),
        # The 95% band around the projection, widening with distance from the
        # fitted data. Drawn behind the dashed line so the reader can see how
        # much the number is worth.
        "trend_band": [
            {"ts": d.isoformat(), "lo": round(lo, 1), "hi": round(hi, 1)}
            for d, lo, hi in _trend_band(
                fitted, slope, intercept, d0, [0, (target_date - d0).days]
            )
        ],
        "slope_per_week": round(slope * 7, 2),
        "required_per_week": required_per_week,
        "projected_weight_kg": round(projected, 1),
        "projected_date": projected_date,
        # Two points for drawing the trend line across the chart.
        "trend": [
            {"ts": d0.isoformat(), "weight_kg": round(fit(d0), 1)},
            {"ts": target_date.isoformat(), "weight_kg": round(projected, 1)},
        ],
    }


def _requested_challenge_id():
    """The challenge_id query argument as an int. Returns (value, error) so a
    junk value answers 400 rather than raising out of the view."""
    raw = request.args.get("challenge_id")
    if raw in (None, ""):
        return None, None
    try:
        return int(raw), None
    except (TypeError, ValueError):
        return None, "challenge_id must be a number"


def _active_challenge_items(conn, challenge_id=None):
    """Active items, optionally for one challenge. Without a challenge id this
    spans every challenge, which is what the reminder needs."""
    where = "WHERE ci.archived = 0"
    params = ()
    if challenge_id is not None:
        where += " AND ci.challenge_id = ?"
        params = (challenge_id,)
    rows = conn.execute(
        "SELECT ci.id, ci.sort_order, ci.item_type, ci.exercise_id, ci.supplement_id, "
        "ci.target_sets, ci.target_reps, ci.target_seconds, ci.dose, ci.label AS stored_label, "
        "ci.challenge_id, ci.joined_on, e.name AS exercise_name, e.measure AS measure, "
        "e.is_routine, e.routine_rounds, "
        "(SELECT COALESCE(SUM(rs.seconds), 0) FROM routine_steps rs"
        " WHERE rs.exercise_id = e.id) * e.routine_rounds AS routine_seconds, "
        # What this exercise was last loaded with, whoever logged it. The weight
        # field starts here, so a session is confirm-or-nudge rather than retyping
        # the same number every week.
        "(SELECT w.weight_kg FROM workout_logs w WHERE w.exercise_id = e.id "
        " AND w.weight_kg IS NOT NULL ORDER BY w.ts DESC, w.id DESC LIMIT 1) AS last_weight_kg, "
        "s.name AS supplement_name, i.updated_at AS image_v "
        "FROM challenge_items ci "
        "LEFT JOIN exercises e ON e.id = ci.exercise_id "
        "LEFT JOIN supplements s ON s.id = ci.supplement_id "
        "LEFT JOIN exercise_images i ON i.exercise_id = ci.exercise_id "
        f"{where} ORDER BY ci.sort_order ASC, ci.id ASC",
        params,
    ).fetchall()
    return [_challenge_item_view(r) for r in rows]


def _challenges(conn, include_archived=False):
    where = "" if include_archived else "WHERE archived = 0"
    return [
        dict(r)
        for r in conn.execute(
            f"SELECT * FROM challenges {where} ORDER BY sort_order ASC, id ASC"
        )
    ]


def _challenge_membership(conn, challenge_id, challenge=None):
    """Every item that has ever belonged to the challenge, paired with the days
    it was a member for: (row, joined_day, left_day). Either end can be None,
    meaning open.

    This is what stops a day being judged against items that didn't exist yet.
    Without it, adding an item today makes every past day incomplete.
    """
    rows = conn.execute(
        "SELECT ci.id, ci.sort_order, ci.item_type, ci.exercise_id, ci.supplement_id, "
        "ci.target_sets, ci.target_reps, ci.dose, ci.label AS stored_label, ci.challenge_id, "
        "ci.archived, ci.created_at, ci.archived_at, ci.joined_on, ci.target_seconds, "
        "e.name AS exercise_name, e.measure AS measure, s.name AS supplement_name, "
        "e.is_routine, e.routine_rounds, "
        "(SELECT COALESCE(SUM(rs.seconds), 0) FROM routine_steps rs"
        " WHERE rs.exercise_id = e.id) * e.routine_rounds AS routine_seconds, "
        "i.updated_at AS image_v "
        "FROM challenge_items ci "
        "LEFT JOIN exercises e ON e.id = ci.exercise_id "
        "LEFT JOIN supplements s ON s.id = ci.supplement_id "
        "LEFT JOIN exercise_images i ON i.exercise_id = ci.exercise_id "
        "WHERE ci.challenge_id = ? ORDER BY ci.sort_order ASC, ci.id ASC",
        (challenge_id,),
    ).fetchall()
    # Ticking an earlier day is a statement that the item belonged to the
    # challenge then — backfilling history has to count, so membership starts
    # at the earlier of "created" and "first ticked".
    first_tick = {}
    ids = [r["id"] for r in rows]
    if ids:
        placeholders = ",".join("?" for _ in ids)
        first_tick = {
            r["item_id"]: r["first_day"]
            for r in conn.execute(
                f"SELECT item_id, MIN(day) AS first_day FROM challenge_completions "
                f"WHERE item_id IN ({placeholders}) GROUP BY item_id",
                tuple(ids),
            )
        }
    # Items that were there when the challenge was set up count from its start
    # date, even if the challenge itself was backdated. Only an item added
    # *later* has a join date of its own — that is the whole point, so that
    # adding one today cannot make yesterday incomplete.
    if challenge is None:
        challenge = conn.execute(
            "SELECT * FROM challenges WHERE id = ?", (challenge_id,)
        ).fetchone()
    setup_day = None
    if challenge is not None:
        setup_day = (challenge["created_at"] or challenge["start_date"] or "")[:10] or None

    keys = rows[0].keys() if rows else ()
    out = []
    for row in rows:
        # An explicit join date wins outright: it is the user telling us
        # something the timestamps cannot.
        override = (row["joined_on"] or "")[:10] if "joined_on" in keys else None
        if override:
            left = (row["archived_at"] or "")[:10] or None
            if row["archived"] and left is None:
                continue
            out.append((row, override, left))
            continue
        # No creation time recorded (items predating 1.12.0): treat as having
        # been there from the start, which is what they were.
        created = (row["created_at"] or "")[:10] or None
        if created and setup_day and created <= setup_day:
            created = None
        ticked = first_tick.get(row["id"])
        # A tick on an earlier day is an explicit statement that the item
        # applied then, so it pulls a known join date back — but it can never
        # introduce one for an item that was there from the start.
        if created is None:
            joined = None
        else:
            joined = min(created, ticked) if ticked else created
        left = (row["archived_at"] or "")[:10] or None
        if row["archived"] and left is None:
            # Archived before archive times were recorded — it can't be placed
            # in time, so it is left out rather than allowed to rewrite days.
            continue
        out.append((row, joined, left))
    return out


def _members_on(membership, day):
    ids = set()
    for row, joined, left in membership:
        if joined and day < joined:
            continue
        if left and day > left:
            continue
        ids.add(row["id"])
    return ids


def _challenge_day_range(ch, today=None):
    """The days a challenge counts over: from its start to today, or to its end
    date once that has passed. A challenge that hasn't started yet is empty."""
    today = today or date.today()
    try:
        start = date.fromisoformat(ch["start_date"])
    except (ValueError, TypeError):
        return None, None
    last = today
    if ch.get("end_date"):
        try:
            last = min(today, date.fromisoformat(ch["end_date"]))
        except ValueError:
            pass
    return start, last


SCHEDULE_KINDS = ("daily", "interval", "weekdays", "rolling")


def _parse_weekdays(raw):
    """"0,2,4" -> {0, 2, 4}. Mon=0 … Sun=6, matching date.weekday()."""
    out = set()
    for part in str(raw or "").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            value = int(part)
        except ValueError:
            continue
        if 0 <= value <= 6:
            out.add(value)
    return out


def _challenge_scheduled_on(ch, day, last_done=None):
    """Whether the challenge is due on `day`.

    `last_done` is the last day the challenge was fully completed, and only a
    **rolling** schedule reads it. The caller supplies it because this function
    has no database: every other kind answers from the calendar alone, and
    threading a connection through all of them to serve one would be the wrong
    trade.

    Anything unrecognised falls back to daily: a challenge that quietly stopped
    asking for anything would be worse than one that asks too often.
    """
    kind = (ch.get("schedule_kind") or "daily") if hasattr(ch, "get") else "daily"
    if kind == "rolling":
        # "Every N days after you last did it", rather than on fixed dates.
        #
        # This exists because a fixed schedule cannot describe a rotation of
        # sessions done whenever you reach the gym. Pinned to weekdays, a
        # session trained on Saturday lands on a day the challenge does not
        # consider due, so it counts as neither hit nor missed — three
        # challenges reported 0% adherence while being trained regularly.
        # Anchoring on the last completion instead means the day you actually
        # train is always a day that counts.
        try:
            every = int(ch.get("schedule_interval") or 0)
        except (TypeError, ValueError):
            return True
        if every < 1:
            return True
        if last_done is None:
            # Never done: due from the day it starts, and every day after
            # until it is.
            try:
                return day >= date.fromisoformat(ch["start_date"])
            except (KeyError, TypeError, ValueError):
                return True
        return (day - last_done).days >= every
    if kind == "weekdays":
        wanted = _parse_weekdays(ch.get("schedule_weekdays"))
        return day.weekday() in wanted if wanted else True
    if kind == "interval":
        try:
            every = int(ch.get("schedule_interval") or 0)
            start = date.fromisoformat(ch["start_date"])
        except (TypeError, ValueError):
            return True
        if every < 2:
            return True
        # Anchored on the start date, so the pattern moves with it.
        return (day - start).days % every == 0
    return True


def _last_complete_day(conn, ch, before=None):
    """The last day every item then in the challenge was ticked, before `before`.

    Only a rolling schedule needs this, and it is the one question that cannot
    be answered from the calendar — so it is computed on demand rather than
    carried on every challenge.
    """
    membership = _challenge_membership(conn, ch["id"])
    if not membership:
        return None
    by_day = _completions_by_day(conn, [row["id"] for row, _, _ in membership])
    best = None
    for iso, done in by_day.items():
        if before is not None and iso >= before.isoformat():
            continue
        members = _members_on(membership, iso)
        if members and done >= members:
            day = date.fromisoformat(iso)
            if best is None or day > best:
                best = day
    return best


def _challenge_next_due(ch, from_day=None, last_done=None):
    """The next day the challenge is due, or None if it ends first. Looks two
    weeks ahead, which covers every schedule this supports."""
    cursor = (from_day or date.today()) + timedelta(days=1)
    end = None
    if ch.get("end_date"):
        try:
            end = date.fromisoformat(ch["end_date"])
        except ValueError:
            end = None
    for _ in range(14):
        if end and cursor > end:
            return None
        if _challenge_scheduled_on(ch, cursor, last_done):
            return cursor.isoformat()
        cursor += timedelta(days=1)
    return None


def _challenge_over(ch, complete_today, today=None):
    """Whether a challenge has run its course — the moment worth celebrating.

    Its last day counts the instant it is completed, not the following morning:
    finishing a 31-day challenge on the 31st should be congratulated then, while
    it still feels like an achievement. A challenge with no end date never ends,
    so there is nothing to celebrate; the daily completion carries it instead.
    """
    today = today or date.today()
    if not ch.get("end_date"):
        return False
    try:
        end = date.fromisoformat(ch["end_date"])
    except (ValueError, TypeError):
        return False
    return end < today or (end == today and complete_today)


def _challenge_finished(ch, today=None):
    today = today or date.today()
    if not ch.get("end_date"):
        return False
    try:
        return date.fromisoformat(ch["end_date"]) < today
    except ValueError:
        return False


def _challenge_days(conn, ch, membership=None):
    """One entry per calendar day the challenge has run: how many of the items
    that were part of it *that day* were ticked, whether that completed the day,
    and whether the day was one the challenge was due at all.

    Rest days are still emitted so the adherence chart can show them; every
    figure derived from this filters on `scheduled`.

    A due day that is *today* and not yet complete is marked `pending`. It is
    not a miss — there is still time — and counting it as one makes every figure
    wrong in the discouraging direction, worst first thing in the morning. The
    streak already forgives an unfinished today; this is what lets the rest of
    the numbers agree with it.
    """
    membership = membership if membership is not None else _challenge_membership(conn, ch["id"])
    by_day = _completions_by_day(conn, [row["id"] for row, _, _ in membership])
    start, last = _challenge_day_range(ch)
    days = []
    if start is None:
        return days
    today = date.today().isoformat()
    cursor = start
    # A rolling schedule's due-ness depends on when it was last completed, so
    # the walk carries that forward rather than asking the database per day.
    last_done = None
    while cursor <= last:
        iso = cursor.isoformat()
        members = _members_on(membership, iso)
        done = len(by_day.get(iso, set()) & members)
        scheduled = _challenge_scheduled_on(ch, cursor, last_done)
        complete = scheduled and bool(members) and done == len(members)
        if bool(members) and done == len(members):
            # Recorded even on a day the challenge was not due: doing it early
            # still resets the clock, which is the whole point of rolling.
            last_done = cursor
        days.append(
            {
                "day": iso,
                "done": done,
                "total": len(members),
                # Only meaningful on a day the challenge was actually due.
                "complete": complete,
                "scheduled": scheduled,
                "pending": scheduled and not complete and iso == today,
            }
        )
        cursor += timedelta(days=1)
    return days


MEASURES = ("reps", "duration")

ROUTINE_STEP_KINDS = ("work", "rest")
# Bounds, so a typo cannot produce a routine nobody can finish or a timeline the
# player has to flatten into tens of thousands of entries.
MAX_ROUTINE_STEPS = 50
MAX_ROUTINE_ROUNDS = 99
MAX_STEP_SECONDS = 3600


def _resolve_measure(value, current="reps", is_routine=False):
    value = (value or "").strip().lower()
    if not value:
        return current, None
    if value not in MEASURES:
        return None, f"measure must be one of {', '.join(MEASURES)}"
    # A routine is a sequence of timed steps and logs a duration; counting one
    # in reps would leave every target and every logged row meaning the wrong
    # thing. Remove its steps first if it is really meant to be counted.
    if is_routine and value != "duration":
        return None, "a routine is timed; it cannot be counted in reps"
    return value, None


def _routine_total_seconds(step_seconds, rounds):
    """How long a routine takes: the rounds times the sum of its steps.

    Every step runs, including a trailing rest, so the total is always
    `rounds × round` — 8 rounds of 20s work and 10s rest is 4 minutes exactly.
    Dropping the last rest would read a little better and make the arithmetic
    un-checkable.
    """
    return int(step_seconds or 0) * max(1, int(rounds or 1))


def _routine_target_text(rounds, total_seconds, sets=None):
    """'4m · 8 rounds' — what a routine reads as on a challenge card.

    A routine run more than once carries its set count too ('2 sets · 3m 20s ·
    10 rounds'): the player counts one run, so a two-set item has to say so
    somewhere or the second set is invisible.
    """
    if not total_seconds:
        return None
    held = _format_seconds(total_seconds)
    text = f"{held} · {rounds} rounds" if rounds and rounds > 1 else held
    return f"{sets} sets · {text}" if sets and sets > 1 else text


def _format_seconds(seconds):
    """60 -> '60s', 90 -> '1m 30s', 120 -> '2m'."""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s"
    minutes, rest = divmod(seconds, 60)
    return f"{minutes}m {rest}s" if rest else f"{minutes}m"


def _exercise_target_text(sets, reps, seconds=None):
    if seconds:
        held = _format_seconds(seconds)
        return f"{sets} × {held}" if sets and sets > 1 else held
    if sets and reps:
        return f"{sets}×{reps}"
    if reps:
        return f"{reps} reps"
    if sets:
        return f"{sets} sets"
    return None


def _row_value(row, column, default=None):
    """A column that only some of the queries feeding this select."""
    return row[column] if column in row.keys() else default


def _challenge_item_view(r):
    """Present a challenge-item row for the API — the display label uses the
    referenced library row's *live* name, so renaming an exercise or
    supplement updates the challenge everywhere."""
    item_type = r["item_type"]
    if item_type == "exercise":
        name = r["exercise_name"] or r["stored_label"]
        # A routine's target is the routine itself — its steps and rounds — not
        # the sets and reps a counted exercise carries.
        if _row_value(r, "is_routine"):
            target = _routine_target_text(
                _row_value(r, "routine_rounds", 1), _row_value(r, "routine_seconds"),
                r["target_sets"],
            )
        else:
            target = _exercise_target_text(
                r["target_sets"], r["target_reps"], _row_value(r, "target_seconds")
            )
        label = f"{name}{' · ' + target if target else ''}"
    elif item_type == "supplement":
        name = r["supplement_name"] or r["stored_label"]
        label = f"{name}{' · ' + r['dose'] if r['dose'] else ''}"
    else:  # legacy/untyped fallback (should be archived, but stay safe)
        name = r["stored_label"]
        label = r["stored_label"]
    keys = r.keys()
    return {
        "id": r["id"],
        "sort_order": r["sort_order"],
        "item_type": item_type,
        "exercise_id": r["exercise_id"],
        # Present only where the query joined it; absent is simply "no picture".
        "image_v": r["image_v"] if "image_v" in keys else None,
        "joined_on": r["joined_on"] if "joined_on" in keys else None,
        "supplement_id": r["supplement_id"],
        "target_sets": r["target_sets"],
        "target_reps": r["target_reps"],
        "target_seconds": _row_value(r, "target_seconds"),
        "measure": _row_value(r, "measure") or "reps",
        # Absent from a query that did not join them is simply "not a routine",
        # so an older call site degrades rather than raising.
        "is_routine": bool(_row_value(r, "is_routine")),
        "routine_rounds": _row_value(r, "routine_rounds", 1),
        "routine_seconds": _row_value(r, "routine_seconds"),
        "dose": r["dose"],
        "last_weight_kg": _row_value(r, "last_weight_kg"),
        "name": name,
        "label": label,
    }


def _logged_effort_on(conn, item_ids, day):
    """{item_id: {sets, reps, weight_kg}} for the workouts today's ticks created.

    Keyed on the day the session was *done* rather than the day it counts for,
    which is where `_record_completion` files it — a day kept in advance logs
    its workout under today.
    """
    if not item_ids:
        return {}
    placeholders = ",".join("?" for _ in item_ids)
    rows = conn.execute(
        f"SELECT w.challenge_item_id AS item_id, w.sets, w.reps, w.weight_kg "
        f"FROM workout_logs w "
        f"JOIN challenge_completions cc ON cc.item_id = w.challenge_item_id "
        f"  AND cc.day = ? AND COALESCE(cc.done_on, cc.day) = substr(w.ts, 1, 10) "
        f"WHERE w.source = 'challenge' AND w.challenge_item_id IN ({placeholders})",
        (day, *item_ids),
    )
    return {
        r["item_id"]: {"sets": r["sets"], "reps": r["reps"], "weight_kg": r["weight_kg"]}
        for r in rows
    }


def _completions_by_day(conn, item_ids):
    """{day: set(item_id)} for the given active items — the basis for both
    'is today done' and the streak."""
    if not item_ids:
        return {}
    placeholders = ",".join("?" for _ in item_ids)
    rows = conn.execute(
        f"SELECT day, item_id FROM challenge_completions WHERE item_id IN ({placeholders})",
        tuple(item_ids),
    )
    by_day = defaultdict(set)
    for r in rows:
        by_day[r["day"]].add(r["item_id"])
    return by_day


def _done_on_by_day(conn, item_ids):
    """{day: {item_id: done_on}} for ticks kept in advance only.

    Everything else stores NULL and means the obvious thing, so an empty map is
    the normal case and the caller can treat a missing entry as "done that day".
    """
    if not item_ids:
        return {}
    placeholders = ",".join("?" for _ in item_ids)
    rows = conn.execute(
        f"SELECT day, item_id, done_on FROM challenge_completions "
        f"WHERE item_id IN ({placeholders}) AND done_on IS NOT NULL AND done_on <> day",
        tuple(item_ids),
    )
    out = defaultdict(dict)
    for r in rows:
        out[r["day"]][r["item_id"]] = r["done_on"]
    return out


def _challenge_streak(conn, challenge_id=None):
    if challenge_id is None:
        challenge_id = _default_challenge_id(conn)
    challenge = conn.execute("SELECT * FROM challenges WHERE id = ?", (challenge_id,)).fetchone()
    membership = _challenge_membership(conn, challenge_id, challenge)
    if not membership:
        return 0
    by_day = _completions_by_day(conn, [row["id"] for row, _, _ in membership])

    def complete(day):
        members = _members_on(membership, day)
        return bool(members) and members <= by_day.get(day, set())

    # _challenge_day_range works on a mapping; a sqlite3.Row has no .get().
    start, last = _challenge_day_range(dict(challenge)) if challenge else (None, date.today())
    if start is None or last < start:
        return 0  # hasn't started
    # Counted from the challenge's last day, which for one that has finished is
    # its end date — otherwise a challenge that ended on a perfect run would
    # report a streak of zero, today being past it.
    challenge_map = dict(challenge) if challenge else {}
    # A rolling schedule is due relative to the last completion, and this walk
    # runs backwards — so the complete days are collected once and bisected,
    # rather than rescanning the history for every day stepped over.
    complete_days = sorted(
        date.fromisoformat(iso) for iso in by_day if complete(iso)
    )

    def due(day):
        if (challenge_map.get("schedule_kind") or "") != "rolling":
            return _challenge_scheduled_on(challenge_map, day)
        i = bisect.bisect_left(complete_days, day)
        return _challenge_scheduled_on(
            challenge_map, day, complete_days[i - 1] if i else None
        )

    # Rest days are stepped over: they neither extend the streak nor break it.
    cursor = last
    while cursor >= start and not due(cursor):
        cursor -= timedelta(days=1)
    if cursor >= start and not complete(cursor.isoformat()):
        # An unfinished due day doesn't break the run behind it.
        cursor -= timedelta(days=1)
    streak = 0
    while cursor >= start:
        if not due(cursor):
            cursor -= timedelta(days=1)
            continue
        if not complete(cursor.isoformat()):
            break
        streak += 1
        cursor -= timedelta(days=1)
    return streak


def _longest_streak(days):
    """Longest run of completed due days. A rest day is skipped rather than
    treated as a miss, so a schedule can't cap the streak at its interval."""
    best = run = 0
    for entry in days:
        if not entry.get("scheduled", True):
            continue
        run = run + 1 if entry["complete"] else 0
        best = max(best, run)
    return best


def _scoring_view(ch):
    """The scoring settings as the API states them."""
    per_day = ch.get("points_per_day")
    penalty = ch.get("penalty_per_miss")
    return {
        "enabled": bool(ch.get("scoring_enabled")),
        "points_per_day": DEFAULT_POINTS_PER_DAY if per_day is None else int(per_day),
        "penalty_per_miss": DEFAULT_PENALTY_PER_MISS if penalty is None else int(penalty),
        "since": ch.get("scoring_from"),
    }


def _forfeit_view(ch):
    """The forfeit settings as the API states them."""
    amount = ch.get("forfeit_amount")
    unit = str(ch.get("forfeit_unit") or "").strip()
    return {
        "enabled": bool(ch.get("forfeit_enabled")),
        "amount": DEFAULT_FORFEIT_AMOUNT if amount is None else int(amount),
        "unit": unit or DEFAULT_FORFEIT_UNIT,
        "since": ch.get("forfeit_from"),
    }


def _challenge_forfeit(conn, ch, days):
    """What the missed days have cost you in the world, and what is still owed.

    The charge is derived, exactly as the score is: every settled due day
    missed since the tab opened costs the stake, recomputed from the ticks
    every time it is asked for. So backfilling a day you did after all wipes
    its charge, and un-ticking one adds it back.

    The payments are the one part that is stored. Paying is something that
    happened in the world — the jar is heavier — and nothing in the completion
    record could ever imply it.

    Today is never charged while it is still winnable, and rest days are free:
    the same two rules the score and the streak already follow.
    """
    view = _forfeit_view(ch)
    if not view["enabled"]:
        return None
    stake = view["amount"]
    since = view["since"]

    missed = 0
    at_stake = False
    for entry in days or []:
        if not entry["scheduled"]:
            continue
        if since and entry["day"] < since:
            continue
        if entry["pending"]:
            at_stake = True
            continue
        if not entry["complete"]:
            missed += 1

    rows = conn.execute(
        "SELECT id, paid_at, amount, note FROM challenge_forfeit_payments "
        "WHERE challenge_id = ? ORDER BY paid_at DESC, id DESC",
        (ch["id"],),
    ).fetchall()
    paid = sum(r["amount"] for r in rows)
    charged = missed * stake
    return {
        "enabled": True,
        "amount": stake,
        "unit": view["unit"],
        "since": since,
        "days_missed": missed,
        "charged": charged,
        "paid": paid,
        # Allowed to go below zero. Settle up, then backfill a day you were
        # charged for, and you are in credit — which is what the record now
        # says, and better than quietly keeping what you no longer owe.
        "owed": charged - paid,
        # What today adds if it goes unfinished, while it can still be won.
        "at_stake": stake if at_stake else None,
        "payments": [dict(r) for r in rows[:FORFEIT_PAYMENTS_SHOWN]],
        "payment_count": len(rows),
    }


def _challenge_score(ch, days, cap=180):
    """The running score: a due day kept earns points, a due day missed deducts
    them. Returns None for a challenge that is not scored.

    Nothing is stored. The ledger is recomputed from the completion record every
    time it is asked for, which is what makes it *correctable*: backfilling a
    day in History repays its penalty, and un-ticking one charges it. A stored
    running total would drift away from the record the first time either
    happened, and there would be no way to tell which of the two was lying.

    A miss is only charged once the day is over. Today, still open, is neither
    kept nor missed — it is at stake, and the card says so. Charging it from
    midnight would put the day's penalty on the board before the day had a
    chance to earn anything, which is both wrong and the most discouraging
    possible moment to be wrong at.
    """
    scoring = _scoring_view(ch)
    if not scoring["enabled"]:
        return None
    gain = scoring["points_per_day"]
    cost = scoring["penalty_per_miss"]
    since = scoring["since"]

    score = earned = lost = kept = missed = 0
    series = []
    last_change = None
    at_stake = False
    for entry in days:
        if not entry["scheduled"]:
            continue  # a rest day owes nothing and so is worth nothing
        # The ledger opens the day scoring was switched on: turning it on for a
        # challenge already months old must not hand you a backdated deficit
        # for days nobody was keeping score of.
        if since and entry["day"] < since:
            continue
        if entry["pending"]:
            at_stake = True
            continue
        if entry["complete"]:
            kept += 1
            earned += gain
            delta = gain
        else:
            missed += 1
            lost += cost
            delta = -cost
        score += delta
        series.append({"day": entry["day"], "score": score, "delta": delta})
        if delta:
            last_change = {"day": entry["day"], "delta": delta}
    return {
        "enabled": True,
        "score": score,
        "earned": earned,
        "lost": lost,
        "days_kept": kept,
        "days_missed": missed,
        "points_per_day": gain,
        "penalty_per_miss": cost,
        "since": since,
        # The last settled day that moved the score, so the card can say what
        # just happened rather than only where you stand.
        "last_change": last_change,
        # What today is worth either way, while it is still winnable.
        "at_stake": {"gain": gain, "risk": cost} if at_stake else None,
        "series": series[-cap:],
    }


def _challenge_complete_on(conn, day_iso, challenge_id=None):
    if challenge_id is None:
        challenge_id = _default_challenge_id(conn)
    membership = _challenge_membership(conn, challenge_id)
    members = _members_on(membership, day_iso)
    if not members:
        return False
    by_day = _completions_by_day(conn, [row["id"] for row, _, _ in membership])
    return members <= by_day.get(day_iso, set())


def _weighed_in_on(conn, day_iso):
    row = conn.execute(
        "SELECT 1 FROM weight_logs WHERE substr(ts, 1, 10) = ? LIMIT 1", (day_iso,)
    ).fetchone()
    return row is not None


# --- Routes: pages ---


@app.route("/")
def index():
    db = get_db()
    reminders = get_reminders_config()
    return render_template(
        "index.html",
        app_version=APP_VERSION,
        goal=_get_goal(db),
        challenge_reminder_enabled=reminders["challenge_enabled"],
        weighin_reminder_enabled=reminders["weighin_enabled"],
        stoic_quotes=STOIC_QUOTES,
    )


# --- Routes: weight ---


@app.route("/api/weight")
def api_weight():
    return jsonify(_weight_progress(get_db()))


@app.route("/api/weight", methods=["POST"])
def api_add_weight():
    data = request.get_json(force=True, silent=True) or {}
    try:
        weight = float(data.get("weight_kg"))
    except (TypeError, ValueError):
        return jsonify({"error": "weight_kg is required and must be a number"}), 400
    if not (0 < weight < 700):
        return jsonify({"error": "weight_kg out of range"}), 400
    body_fat = data.get("body_fat_pct")
    if body_fat is not None and body_fat != "":
        try:
            body_fat = float(body_fat)
        except (TypeError, ValueError):
            return jsonify({"error": "body_fat_pct must be a number"}), 400
        if not (0 <= body_fat <= 100):
            return jsonify({"error": "body_fat_pct out of range"}), 400
    else:
        body_fat = None
    ts, ts_exact, err = _resolve_ts(data.get("date"))
    if err:
        return jsonify({"error": err}), 400
    notes = (data.get("notes") or "").strip() or None
    device = (data.get("device") or "").strip() or None

    db = get_db()
    cur = db.execute(
        "INSERT INTO weight_logs (ts, weight_kg, body_fat_pct, notes, device, ts_exact) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (ts, weight, body_fat, notes, device, ts_exact),
    )
    db.commit()
    return jsonify({"status": "created", "id": cur.lastrowid}), 201


@app.route("/api/weight/<int:log_id>", methods=["PUT"])
def api_update_weight(log_id):
    data = request.get_json(force=True, silent=True) or {}
    db = get_db()
    existing = db.execute(
        "SELECT ts, ts_exact FROM weight_logs WHERE id = ?", (log_id,)
    ).fetchone()
    if existing is None:
        return jsonify({"error": "no such weight log"}), 404
    try:
        weight = float(data.get("weight_kg"))
    except (TypeError, ValueError):
        return jsonify({"error": "weight_kg is required and must be a number"}), 400
    if not (0 < weight < 700):
        return jsonify({"error": "weight_kg out of range"}), 400
    body_fat = data.get("body_fat_pct")
    if body_fat is not None and body_fat != "":
        try:
            body_fat = float(body_fat)
        except (TypeError, ValueError):
            return jsonify({"error": "body_fat_pct must be a number"}), 400
    else:
        body_fat = None
    notes = (data.get("notes") or "").strip() or None
    device = (data.get("device") or "").strip() or None
    ts, ts_exact, err = _redate_ts(existing["ts"], existing["ts_exact"], data.get("date"))
    if err:
        return jsonify({"error": err}), 400
    db.execute(
        "UPDATE weight_logs SET weight_kg = ?, body_fat_pct = ?, notes = ?, device = ?, "
        "ts = ?, ts_exact = ? WHERE id = ?",
        (weight, body_fat, notes, device, ts, ts_exact, log_id),
    )
    db.commit()
    return jsonify({"status": "updated"})


@app.route("/api/weight/<int:log_id>", methods=["DELETE"])
def api_delete_weight(log_id):
    db = get_db()
    cur = db.execute("DELETE FROM weight_logs WHERE id = ?", (log_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "no such weight log"}), 404
    return "", 204


# --- Routes: goal ---


@app.route("/api/goal")
def api_goal():
    return jsonify(_get_goal(get_db()))


@app.route("/api/goal", methods=["PUT"])
def api_update_goal():
    data = request.get_json(force=True, silent=True) or {}
    try:
        target_weight = float(data.get("target_weight_kg"))
        target_bf = float(data.get("target_body_fat_pct"))
    except (TypeError, ValueError):
        return jsonify({"error": "target_weight_kg and target_body_fat_pct must be numbers"}), 400
    target_date = (data.get("target_date") or "").strip()
    try:
        date.fromisoformat(target_date)
    except ValueError:
        return jsonify({"error": "target_date must be YYYY-MM-DD"}), 400

    db = get_db()
    goal = _get_goal(db)
    # Start date/weight are optional in the payload; keep the existing seed
    # values when the client only edits the target.
    start_date = (data.get("start_date") or goal.get("start_date") or "").strip() or None
    start_weight = data.get("start_weight_kg", goal.get("start_weight_kg"))
    try:
        start_weight = float(start_weight) if start_weight is not None else None
    except (TypeError, ValueError):
        return jsonify({"error": "start_weight_kg must be a number"}), 400

    db.execute(
        "INSERT INTO goal (id, target_date, target_weight_kg, target_body_fat_pct, start_date, start_weight_kg) "
        "VALUES (1, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET target_date = excluded.target_date, "
        "target_weight_kg = excluded.target_weight_kg, target_body_fat_pct = excluded.target_body_fat_pct, "
        "start_date = excluded.start_date, start_weight_kg = excluded.start_weight_kg",
        (target_date, target_weight, target_bf, start_date, start_weight),
    )
    updated = _get_goal(db)
    # Only a real change is an event; re-saving the same numbers is not.
    if any(updated.get(k) != goal.get(k) for k in (
        "target_date", "target_weight_kg", "target_body_fat_pct", "start_date", "start_weight_kg"
    )):
        _record_goal_history(db, updated, "edit")
    db.commit()
    return jsonify({"status": "updated", "goal": updated})


@app.route("/api/goal/history")
def api_goal_history():
    rows = get_db().execute(
        "SELECT * FROM goal_history ORDER BY changed_at ASC, id ASC"
    ).fetchall()
    return jsonify([dict(r) for r in rows])


# --- Routes: profile ---


@app.route("/api/profile")
def api_profile():
    return jsonify(_get_profile(get_db()))


@app.route("/api/profile", methods=["PUT"])
def api_update_profile():
    data = request.get_json(force=True, silent=True) or {}

    sex = data.get("sex") or None
    if sex is not None and sex not in ("male", "female"):
        return jsonify({"error": "sex must be 'male' or 'female'"}), 400

    age = data.get("age")
    if age is not None and age != "":
        try:
            age = int(age)
        except (TypeError, ValueError):
            return jsonify({"error": "age must be a number"}), 400
        if not (0 <= age <= 120):
            return jsonify({"error": "age out of range"}), 400
    else:
        age = None

    activity_level = data.get("activity_level")
    if activity_level is not None and activity_level != "":
        try:
            activity_level = int(activity_level)
        except (TypeError, ValueError):
            return jsonify({"error": "activity_level must be a number"}), 400
        if not (1 <= activity_level <= 5):
            return jsonify({"error": "activity_level must be between 1 and 5"}), 400
    else:
        activity_level = None

    activity_level_set_at = (data.get("activity_level_set_at") or "").strip() or None
    if activity_level_set_at is not None:
        try:
            date.fromisoformat(activity_level_set_at)
        except ValueError:
            return jsonify({"error": "activity_level_set_at must be YYYY-MM-DD"}), 400

    db = get_db()
    db.execute(
        "INSERT INTO profile (id, sex, age, activity_level, activity_level_set_at, updated_at) "
        "VALUES (1, ?, ?, ?, ?, ?) "
        "ON CONFLICT(id) DO UPDATE SET sex = excluded.sex, age = excluded.age, "
        "activity_level = excluded.activity_level, "
        "activity_level_set_at = excluded.activity_level_set_at, updated_at = excluded.updated_at",
        (sex, age, activity_level, activity_level_set_at, _now_ts()),
    )
    db.commit()
    return jsonify({"status": "updated", "profile": _get_profile(db)})


# --- Routes: body-fat calibration + correction ---


def _bf_calibration_summary(conn):
    readings = [
        dict(r)
        for r in conn.execute(
            "SELECT id, recorded_at, old_bf_pct, new_bf_pct, notes "
            "FROM bf_calibration_readings ORDER BY recorded_at ASC, id ASC"
        )
    ]
    deltas = [r["new_bf_pct"] - r["old_bf_pct"] for r in readings]
    offset_pct = round(sum(deltas) / len(deltas), 2) if deltas else None
    spread_pct = round(max(deltas) - min(deltas), 2) if deltas else None
    return {
        "readings": readings,
        "offset_pct": offset_pct,
        "count": len(readings),
        "spread_pct": spread_pct,
    }


@app.route("/api/bf-calibration")
def api_bf_calibration():
    return jsonify(_bf_calibration_summary(get_db()))


@app.route("/api/bf-calibration", methods=["POST"])
def api_add_bf_calibration():
    data = request.get_json(force=True, silent=True) or {}
    try:
        old_bf = float(data.get("old_bf_pct"))
        new_bf = float(data.get("new_bf_pct"))
    except (TypeError, ValueError):
        return jsonify({"error": "old_bf_pct and new_bf_pct must be numbers"}), 400
    if not (0 <= old_bf <= 100) or not (0 <= new_bf <= 100):
        return jsonify({"error": "old_bf_pct and new_bf_pct must be between 0 and 100"}), 400
    notes = (data.get("notes") or "").strip() or None

    db = get_db()
    db.execute(
        "INSERT INTO bf_calibration_readings (recorded_at, old_bf_pct, new_bf_pct, notes) "
        "VALUES (?, ?, ?, ?)",
        (_now_ts(), old_bf, new_bf, notes),
    )
    db.commit()
    return jsonify({"status": "created", **_bf_calibration_summary(db)}), 201


@app.route("/api/bf-calibration/<int:reading_id>", methods=["DELETE"])
def api_delete_bf_calibration(reading_id):
    db = get_db()
    cur = db.execute("DELETE FROM bf_calibration_readings WHERE id = ?", (reading_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "no such calibration reading"}), 404
    return jsonify(_bf_calibration_summary(db))


@app.route("/api/bf-correction/apply", methods=["POST"])
def api_apply_bf_correction():
    data = request.get_json(force=True, silent=True) or {}
    cutoff_date = (data.get("cutoff_date") or "").strip()
    try:
        date.fromisoformat(cutoff_date)
    except ValueError:
        return jsonify({"error": "cutoff_date must be YYYY-MM-DD"}), 400
    cutoff_ts = f"{cutoff_date}T00:00:00"

    db = get_db()
    summary = _bf_calibration_summary(db)
    offset_pct = data.get("offset_pct")
    if offset_pct is not None and offset_pct != "":
        try:
            offset_pct = float(offset_pct)
        except (TypeError, ValueError):
            return jsonify({"error": "offset_pct must be a number"}), 400
    else:
        offset_pct = summary["offset_pct"]
    if offset_pct is None:
        return jsonify({"error": "no calibration readings yet — enter some, or supply offset_pct"}), 400
    if not (-50 <= offset_pct <= 50):
        return jsonify({"error": "offset_pct out of range"}), 400

    cur = db.execute(
        "INSERT INTO bf_correction_events (applied_at, cutoff_ts, offset_pct, reading_count, rows_affected) "
        "VALUES (?, ?, ?, ?, 0)",
        (_now_ts(), cutoff_ts, offset_pct, summary["count"]),
    )
    event_id = cur.lastrowid
    updated = db.execute(
        "UPDATE weight_logs SET body_fat_pct_raw = body_fat_pct, "
        "body_fat_pct = MAX(0, MIN(100, body_fat_pct + ?)), bf_correction_id = ? "
        "WHERE ts < ? AND body_fat_pct IS NOT NULL AND bf_correction_id IS NULL",
        (offset_pct, event_id, cutoff_ts),
    )
    db.execute(
        "UPDATE bf_correction_events SET rows_affected = ? WHERE id = ?",
        (updated.rowcount, event_id),
    )
    db.commit()
    event = dict(db.execute("SELECT * FROM bf_correction_events WHERE id = ?", (event_id,)).fetchone())
    return jsonify({"status": "applied", "event": event, "rows_affected": updated.rowcount})


@app.route("/api/bf-correction/events")
def api_bf_correction_events():
    rows = get_db().execute(
        "SELECT * FROM bf_correction_events ORDER BY applied_at DESC, id DESC"
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/bf-correction/<int:event_id>/revert", methods=["POST"])
def api_revert_bf_correction(event_id):
    db = get_db()
    event = db.execute("SELECT * FROM bf_correction_events WHERE id = ?", (event_id,)).fetchone()
    if event is None:
        return jsonify({"error": "no such correction event"}), 404
    if event["reverted_at"] is not None:
        return jsonify({"status": "already reverted", "event": dict(event)})

    cur = db.execute(
        "UPDATE weight_logs SET body_fat_pct = body_fat_pct_raw, body_fat_pct_raw = NULL, "
        "bf_correction_id = NULL WHERE bf_correction_id = ?",
        (event_id,),
    )
    db.execute(
        "UPDATE bf_correction_events SET reverted_at = ? WHERE id = ?",
        (_now_ts(), event_id),
    )
    db.commit()
    updated_event = dict(db.execute("SELECT * FROM bf_correction_events WHERE id = ?", (event_id,)).fetchone())
    return jsonify({"status": "reverted", "event": updated_event, "rows_reverted": cur.rowcount})


# --- Routes: exercises + workouts ---


@app.route("/api/exercises")
def api_exercises():
    db = get_db()
    rows = [
        dict(r)
        for r in db.execute(
            "SELECT e.id, e.name, e.equipment, e.category, e.is_custom, e.notes, e.measure, "
            # A correlated subquery rather than a GROUP BY: it leaves the shape
            # of every existing listing query untouched.
            "e.is_routine, e.routine_rounds, "
            "(SELECT COALESCE(SUM(rs.seconds), 0) FROM routine_steps rs"
            " WHERE rs.exercise_id = e.id) * e.routine_rounds AS routine_seconds, "
            # How often this has actually been logged. The picker orders on it
            # so the handful of exercises somebody really does rise to the top
            # of their group, instead of an alphabet that puts "Arnold press"
            # above the squat they do three times a week.
            "(SELECT COUNT(*) FROM workout_logs wl WHERE wl.exercise_id = e.id) AS log_count, "
            "i.updated_at AS image_v FROM exercises e "
            "LEFT JOIN exercise_images i ON i.exercise_id = e.id "
            "WHERE e.archived = 0 "
            # Name remains the tie-break, so everything never logged keeps the
            # alphabetical order it has always had.
            "ORDER BY e.equipment ASC, log_count DESC, e.name ASC"
        )
    ]
    groups = defaultdict(list)
    for r in rows:
        groups[r["equipment"]].append(r)
    ordered = [eq for eq in EQUIPMENT_ORDER if eq in groups]
    ordered += sorted(eq for eq in groups if eq not in EQUIPMENT_ORDER)
    return jsonify([{"equipment": eq, "exercises": groups[eq]} for eq in ordered])


# Sniffed from the bytes rather than trusted from the upload's own claim.
_IMAGE_SIGNATURES = (
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
)
# The browser resizes before uploading, so anything approaching this is either
# a client that didn't, or not really an image.
MAX_IMAGE_BYTES = 1_000_000


def _sniff_image(data):
    """The image's real type, or None if it isn't one we serve."""
    for signature, mime in _IMAGE_SIGNATURES:
        if data.startswith(signature):
            return mime
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


@app.route("/api/exercises/<int:exercise_id>/image", methods=["POST"])
def api_set_exercise_image(exercise_id):
    db = get_db()
    if db.execute("SELECT 1 FROM exercises WHERE id = ?", (exercise_id,)).fetchone() is None:
        return jsonify({"error": "no such exercise"}), 404
    uploaded = request.files.get("file")
    if uploaded is None or uploaded.filename == "":
        return jsonify({"error": "no file provided"}), 400
    data = uploaded.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        return jsonify({"error": "image is too large"}), 400
    mime = _sniff_image(data)
    if mime is None:
        return jsonify({"error": "not a JPEG, PNG or WebP image"}), 400
    db.execute(
        "INSERT INTO exercise_images (exercise_id, image, mime, updated_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(exercise_id) DO UPDATE SET image = excluded.image, mime = excluded.mime, "
        "updated_at = excluded.updated_at",
        (exercise_id, data, mime, _now_ts()),
    )
    db.commit()
    return jsonify({"status": "saved", "bytes": len(data)})


@app.route("/api/exercises/<int:exercise_id>/image")
def api_get_exercise_image(exercise_id):
    row = get_db().execute(
        "SELECT image, mime FROM exercise_images WHERE exercise_id = ?", (exercise_id,)
    ).fetchone()
    if row is None:
        return jsonify({"error": "no image"}), 404
    # The client asks with ?v=<updated_at>, so a stored image can be cached
    # hard and still change the moment it is replaced.
    return Response(
        row["image"],
        mimetype=row["mime"],
        headers={"Cache-Control": "private, max-age=31536000"},
    )


@app.route("/api/exercises/<int:exercise_id>/image", methods=["DELETE"])
def api_delete_exercise_image(exercise_id):
    db = get_db()
    cur = db.execute("DELETE FROM exercise_images WHERE exercise_id = ?", (exercise_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "no image"}), 404
    return jsonify({"status": "removed"})


@app.route("/api/exercises", methods=["POST"])
def api_add_exercise():
    data = request.get_json(force=True, silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name is required"}), 400
    equipment = (data.get("equipment") or "Bodyweight").strip() or "Bodyweight"
    category = (data.get("category") or "").strip() or None
    measure, err = _resolve_measure(data.get("measure"))
    if err:
        return jsonify({"error": err}), 400
    db = get_db()
    cur = db.execute(
        "INSERT INTO exercises (name, equipment, category, is_custom, archived, created_at, "
        "updated_at, measure) VALUES (?, ?, ?, 1, 0, ?, ?, ?)",
        (name, equipment, category, _now_ts(), _now_ts(), measure),
    )
    db.commit()
    return jsonify({"status": "created", "id": cur.lastrowid}), 201


# --- Routines: an exercise made of timed steps -------------------------------


def _routine_steps(conn, exercise_id):
    """A routine's steps, with each referenced exercise's live name and picture.

    Resolved here rather than in the browser for two reasons: the player must
    not depend on the exercise cache being loaded, and that cache excludes
    archived rows — a routine that names an exercise archived later still has to
    say what the step is. Hence no `archived = 0` filter on the join.
    """
    rows = conn.execute(
        "SELECT rs.*, e.name AS step_name, i.updated_at AS image_v "
        "FROM routine_steps rs "
        "LEFT JOIN exercises e ON e.id = rs.step_exercise_id "
        "LEFT JOIN exercise_images i ON i.exercise_id = rs.step_exercise_id "
        "WHERE rs.exercise_id = ? ORDER BY rs.sort_order ASC, rs.id ASC",
        (exercise_id,),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "sort_order": r["sort_order"],
            "kind": r["kind"],
            "seconds": r["seconds"],
            "step_exercise_id": r["step_exercise_id"],
            "name": r["step_name"] or r["label"],
            "image_v": r["image_v"],
        }
        for r in rows
    ]


def _routine_view(conn, row):
    steps = _routine_steps(conn, row["id"])
    round_seconds = sum(s["seconds"] for s in steps)
    rounds = _row_value(row, "routine_rounds", 1) or 1
    return {
        "exercise_id": row["id"],
        "name": row["name"],
        "is_routine": bool(_row_value(row, "is_routine")),
        "rounds": rounds,
        "round_seconds": round_seconds,
        "total_seconds": _routine_total_seconds(round_seconds, rounds),
        "steps": steps,
    }


def _clean_routine_steps(conn, exercise_id, raw):
    """Validate a posted step list. Returns (steps, error).

    Each refusal names the thing that is wrong with it: these arrive from a
    canvas somebody has just built by hand, and "invalid" would send them back
    to guess which of ten steps it meant.
    """
    if not isinstance(raw, list):
        return None, "steps must be a list"
    if len(raw) > MAX_ROUTINE_STEPS:
        return None, f"a routine can have at most {MAX_ROUTINE_STEPS} steps"

    steps = []
    for entry in raw:
        if not isinstance(entry, dict):
            return None, "each step must be an object"
        kind = (entry.get("kind") or "work").strip().lower()
        if kind not in ROUTINE_STEP_KINDS:
            return None, f"a step's kind must be {' or '.join(ROUTINE_STEP_KINDS)}"
        try:
            seconds = int(entry.get("seconds"))
        except (TypeError, ValueError):
            return None, "a step's seconds must be a number"
        if not 1 <= seconds <= MAX_STEP_SECONDS:
            return None, f"a step must last between 1 and {MAX_STEP_SECONDS} seconds"

        step_exercise_id = entry.get("step_exercise_id")
        label = (entry.get("label") or "").strip()
        if kind == "rest":
            # A rest needs no name; calling it anything else invites a step that
            # says "Rest" twice.
            step_exercise_id, label = None, ""
        else:
            if bool(step_exercise_id) == bool(label):
                return None, "a work step needs either an exercise or a name, not both"
            if step_exercise_id:
                referenced = conn.execute(
                    "SELECT id, is_routine FROM exercises WHERE id = ?", (step_exercise_id,)
                ).fetchone()
                if referenced is None:
                    return None, "no such exercise for a step"
                if _row_value(referenced, "is_routine"):
                    # Nesting would be an unbounded timeline and an unbounded
                    # recursion in the total.
                    return None, "a step cannot reference another routine"
        steps.append({
            "id": entry.get("id"),
            "kind": kind,
            "seconds": seconds,
            "step_exercise_id": step_exercise_id or None,
            "label": label or None,
        })
    return steps, None


@app.route("/api/exercises/<int:exercise_id>/routine")
def api_get_routine(exercise_id):
    db = get_db()
    row = db.execute("SELECT * FROM exercises WHERE id = ?", (exercise_id,)).fetchone()
    if row is None:
        return jsonify({"error": "no such exercise"}), 404
    return jsonify(_routine_view(db, row))


@app.route("/api/exercises/<int:exercise_id>/routine", methods=["PUT"])
def api_save_routine(exercise_id):
    """Replace a routine's steps and round count, in one transaction.

    The whole list is sent because reordering on a phone is local list
    manipulation, and N move requests make the order non-atomic — a dropped
    connection halfway leaves a half-applied reorder.

    But it is *diffed by id* rather than deleted and re-inserted: a rewrite
    would emit two change-log rows per step on every edit and churn ids the
    lakehouse has already merged.
    """
    data = request.get_json(force=True, silent=True) or {}
    db = get_db()
    row = db.execute("SELECT * FROM exercises WHERE id = ?", (exercise_id,)).fetchone()
    if row is None:
        return jsonify({"error": "no such exercise"}), 404

    try:
        rounds = int(data.get("rounds", 1))
    except (TypeError, ValueError):
        return jsonify({"error": "rounds must be a number"}), 400
    if not 1 <= rounds <= MAX_ROUTINE_ROUNDS:
        return jsonify({"error": f"rounds must be between 1 and {MAX_ROUTINE_ROUNDS}"}), 400

    steps, err = _clean_routine_steps(db, exercise_id, data.get("steps"))
    if err:
        return jsonify({"error": err}), 400

    stamp = _now_ts()
    existing_ids = {
        r["id"] for r in db.execute(
            "SELECT id FROM routine_steps WHERE exercise_id = ?", (exercise_id,)
        )
    }
    kept = set()
    for order, step in enumerate(steps):
        step_id = step["id"] if step["id"] in existing_ids else None
        if step_id:
            kept.add(step_id)
            db.execute(
                "UPDATE routine_steps SET sort_order = ?, kind = ?, seconds = ?, "
                "step_exercise_id = ?, label = ?, updated_at = ? WHERE id = ?",
                (order, step["kind"], step["seconds"], step["step_exercise_id"],
                 step["label"], stamp, step_id),
            )
        else:
            db.execute(
                "INSERT INTO routine_steps (exercise_id, sort_order, kind, seconds, "
                "step_exercise_id, label, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (exercise_id, order, step["kind"], step["seconds"],
                 step["step_exercise_id"], step["label"], stamp),
            )
    for gone in existing_ids - kept:
        db.execute("DELETE FROM routine_steps WHERE id = ?", (gone,))

    # Derived, not declared: steps make it a routine, and removing the last one
    # makes it an ordinary exercise again. A routine is always timed — it logs a
    # duration — so saving steps also settles the measure.
    is_routine = 1 if steps else 0
    if is_routine:
        db.execute(
            "UPDATE exercises SET is_routine = 1, routine_rounds = ?, measure = 'duration', "
            "updated_at = ? WHERE id = ?",
            (rounds, stamp, exercise_id),
        )
    else:
        db.execute(
            "UPDATE exercises SET is_routine = 0, routine_rounds = 1, updated_at = ? "
            "WHERE id = ?",
            (stamp, exercise_id),
        )
    db.commit()
    fresh = db.execute("SELECT * FROM exercises WHERE id = ?", (exercise_id,)).fetchone()
    return jsonify(_routine_view(db, fresh))


@app.route("/api/exercises/<int:exercise_id>/routine/session", methods=["POST"])
def api_record_routine_session(exercise_id):
    """Record a guided run of a routine.

    Finishing ticks the challenge item and logs the workout, so guidance
    replaces the tap rather than adding a chore to it. Stopping early logs the
    seconds actually worked and does *not* tick — the effort is real, the day is
    not done.

    The server stamps the time from its own clock; only the elapsed seconds come
    from the browser. A phone's clock must not set a timestamp that a heart-rate
    window is later read back from.
    """
    data = request.get_json(force=True, silent=True) or {}
    db = get_db()
    exercise = db.execute(
        "SELECT id, name, is_routine FROM exercises WHERE id = ?", (exercise_id,)
    ).fetchone()
    if exercise is None:
        return jsonify({"error": "no such exercise"}), 404
    if not _row_value(exercise, "is_routine"):
        return jsonify({"error": "that exercise is not a routine"}), 400

    try:
        elapsed = int(data.get("elapsed_seconds"))
    except (TypeError, ValueError):
        return jsonify({"error": "elapsed_seconds must be a number"}), 400
    if not 0 <= elapsed <= 86400:
        return jsonify({"error": "elapsed_seconds must be between 0 and 86400"}), 400

    completed = bool(data.get("completed"))
    day = date.today().isoformat()

    item = None
    if data.get("item_id"):
        try:
            item_id = int(data["item_id"])
        except (TypeError, ValueError):
            return jsonify({"error": "item_id must be a number"}), 400
        item = db.execute(
            "SELECT id, item_type, exercise_id FROM challenge_items "
            "WHERE id = ? AND archived = 0",
            (item_id,),
        ).fetchone()
        if item is None:
            return jsonify({"error": "no such challenge item"}), 404
        # What stops a confused client ticking something else off.
        if item["exercise_id"] != exercise_id:
            return jsonify({"error": "that challenge item is not for this routine"}), 400

    if completed and item is not None:
        _, _, workout_id = _record_completion(db, item, day, duration_sec=elapsed)
        done = True
    else:
        # A partial is logged as a *manual* row on purpose. Marked 'challenge'
        # it would be replaced by a later completed run and deleted by a later
        # un-tick — so work somebody genuinely did would disappear because of
        # something they did afterwards.
        note = None
        if not completed:
            rounds_done = data.get("rounds_done")
            note = (
                f"Routine stopped during round {rounds_done}" if rounds_done
                else "Routine stopped early"
            )
        ts, ts_exact = _completion_stamp(day)
        cur = db.execute(
            "INSERT INTO workout_logs (ts, exercise_id, duration_sec, notes, source, ts_exact) "
            "VALUES (?, ?, ?, ?, 'manual', ?)",
            (ts, exercise_id, elapsed, note, ts_exact),
        )
        workout_id = cur.lastrowid
        done = False

    db.commit()
    return jsonify({
        "status": "ok", "done": done, "workout_id": workout_id,
        "streak": _challenge_streak(db),
    })


@app.route("/api/exercises/<int:exercise_id>", methods=["PUT"])
def api_update_exercise(exercise_id):
    data = request.get_json(force=True, silent=True) or {}
    db = get_db()
    existing = db.execute("SELECT * FROM exercises WHERE id = ?", (exercise_id,)).fetchone()
    if existing is None:
        return jsonify({"error": "no such exercise"}), 404
    # Every field falls back to what is already stored, so a caller changing
    # one thing — the measure, say — needn't resend the rest.
    name = (data.get("name") or "").strip() or existing["name"]
    equipment = (data.get("equipment") or "").strip() or existing["equipment"]
    category = (
        (data.get("category") or "").strip() or None if "category" in data else existing["category"]
    )
    measure, err = _resolve_measure(
        data.get("measure"), _row_value(existing, "measure") or "reps",
        is_routine=bool(_row_value(existing, "is_routine")),
    )
    if err:
        return jsonify({"error": err}), 400
    cur = db.execute(
        "UPDATE exercises SET name = ?, equipment = ?, category = ?, measure = ?, "
        "updated_at = ? WHERE id = ?",
        (name, equipment, category, measure, _now_ts(), exercise_id),
    )
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "no such exercise"}), 404
    return jsonify({"status": "updated"})


@app.route("/api/exercises/<int:exercise_id>", methods=["DELETE"])
def api_delete_exercise(exercise_id):
    db = get_db()
    if db.execute("SELECT 1 FROM exercises WHERE id = ?", (exercise_id,)).fetchone() is None:
        return jsonify({"error": "no such exercise"}), 404
    # Preserve history and challenge links: archive an exercise that's been
    # logged against or referenced by a challenge item; hard-delete an
    # otherwise-unused one.
    used = db.execute(
        "SELECT 1 FROM workout_logs WHERE exercise_id = ? LIMIT 1", (exercise_id,)
    ).fetchone() or db.execute(
        "SELECT 1 FROM challenge_items WHERE exercise_id = ? AND archived = 0 LIMIT 1", (exercise_id,)
    ).fetchone() or db.execute(
        # A step of somebody's routine counts as being used. Without this the
        # exercise would be hard-deleted and the step left pointing at nothing.
        "SELECT 1 FROM routine_steps WHERE step_exercise_id = ? LIMIT 1", (exercise_id,)
    ).fetchone()
    if used:
        db.execute(
            "UPDATE exercises SET archived = 1, updated_at = ? WHERE id = ?",
            (_now_ts(), exercise_id),
        )
        result = "archived"
    else:
        db.execute("DELETE FROM exercises WHERE id = ?", (exercise_id,))
        result = "deleted"
    db.commit()
    return jsonify({"status": result})


# --- Supplements ---


def _fmt_num(n):
    """Trim a whole-number float to an int for display (5.0 -> '5')."""
    if n is None:
        return None
    if isinstance(n, float) and n.is_integer():
        return str(int(n))
    return str(n)


def _parse_dose_text(text):
    """Best-effort split of a free-text dose like '5 g' into (5.0, 'g')."""
    if not text:
        return None, None
    m = re.match(r"^\s*([0-9]*\.?[0-9]+)\s*(.*)$", str(text))
    if not m:
        return None, (str(text).strip() or None)
    return float(m.group(1)), (m.group(2).strip() or None)


def _supplement_dose_text(amount, unit, quantity):
    """Human-readable dose, e.g. '5 g', '2× 500 mg', '1 scoop'."""
    amount_s = _fmt_num(amount)
    unit = (unit or "").strip()
    if amount_s and unit:
        base = f"{amount_s} {unit}"
    elif amount_s:
        base = amount_s
    elif unit:
        base = unit
    else:
        base = None
    if quantity not in (None, "", 1, 1.0):
        q = _fmt_num(quantity)
        return f"{q}× {base}" if base else q
    return base


def _supplement_view(r):
    return {
        "id": r["id"],
        "name": r["name"],
        "dose_amount": r["dose_amount"],
        "dose_unit": r["dose_unit"],
        "quantity": r["quantity"],
        "timing": r["timing"],
        "brand": r["brand"],
        "dose": _supplement_dose_text(r["dose_amount"], r["dose_unit"], r["quantity"]),
        "is_custom": r["is_custom"],
    }


def _supplement_fields_from_request(data):
    """Parse + validate the structured supplement fields from a request
    body. Returns (fields_dict, error_message)."""
    name = (data.get("name") or "").strip()
    if not name:
        return None, "name is required"
    try:
        dose_amount = _opt_float(data, "dose_amount")
        quantity = _opt_float(data, "quantity")
    except ValueError as e:
        return None, f"{e} must be a number"
    if dose_amount is not None and dose_amount < 0:
        return None, "dose_amount must be positive"
    if quantity is not None and quantity < 0:
        return None, "quantity must be positive"
    return (
        {
            "name": name,
            "dose_amount": dose_amount,
            "dose_unit": (data.get("dose_unit") or "").strip() or None,
            "quantity": quantity,
            "timing": (data.get("timing") or "").strip() or None,
            "brand": (data.get("brand") or "").strip() or None,
        },
        None,
    )


# --- Routes: supplements ---


@app.route("/api/supplements")
def api_supplements():
    db = get_db()
    rows = db.execute(
        "SELECT id, name, dose, dose_amount, dose_unit, quantity, timing, brand, is_custom "
        "FROM supplements WHERE archived = 0 ORDER BY name ASC"
    )
    return jsonify([_supplement_view(r) for r in rows])


@app.route("/api/supplement-timings")
def api_supplement_timings():
    return jsonify(SUPPLEMENT_TIMINGS)


@app.route("/api/supplements", methods=["POST"])
def api_add_supplement():
    data = request.get_json(force=True, silent=True) or {}
    fields, err = _supplement_fields_from_request(data)
    if err:
        return jsonify({"error": err}), 400
    dose = _supplement_dose_text(fields["dose_amount"], fields["dose_unit"], fields["quantity"])
    db = get_db()
    cur = db.execute(
        "INSERT INTO supplements (name, dose, dose_amount, dose_unit, quantity, timing, brand, "
        "is_custom, archived, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?)",
        (fields["name"], dose, fields["dose_amount"], fields["dose_unit"], fields["quantity"],
         fields["timing"], fields["brand"], _now_ts(), _now_ts()),
    )
    db.commit()
    return jsonify({"status": "created", "id": cur.lastrowid}), 201


@app.route("/api/supplements/<int:supplement_id>", methods=["PUT"])
def api_update_supplement(supplement_id):
    data = request.get_json(force=True, silent=True) or {}
    fields, err = _supplement_fields_from_request(data)
    if err:
        return jsonify({"error": err}), 400
    dose = _supplement_dose_text(fields["dose_amount"], fields["dose_unit"], fields["quantity"])
    db = get_db()
    cur = db.execute(
        "UPDATE supplements SET name = ?, dose = ?, dose_amount = ?, dose_unit = ?, quantity = ?, "
        "timing = ?, brand = ?, updated_at = ? WHERE id = ?",
        (fields["name"], dose, fields["dose_amount"], fields["dose_unit"], fields["quantity"],
         fields["timing"], fields["brand"], _now_ts(), supplement_id),
    )
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "no such supplement"}), 404
    return jsonify({"status": "updated"})


@app.route("/api/supplements/<int:supplement_id>", methods=["DELETE"])
def api_delete_supplement(supplement_id):
    db = get_db()
    if db.execute("SELECT 1 FROM supplements WHERE id = ?", (supplement_id,)).fetchone() is None:
        return jsonify({"error": "no such supplement"}), 404
    # Archive if a challenge item references it, else hard-delete.
    used = db.execute(
        "SELECT 1 FROM challenge_items WHERE supplement_id = ? AND archived = 0 LIMIT 1", (supplement_id,)
    ).fetchone()
    if used:
        db.execute(
            "UPDATE supplements SET archived = 1, updated_at = ? WHERE id = ?",
            (_now_ts(), supplement_id),
        )
        result = "archived"
    else:
        db.execute("DELETE FROM supplements WHERE id = ?", (supplement_id,))
        result = "deleted"
    db.commit()
    return jsonify({"status": result})


@app.route("/api/workouts")
def api_workouts():
    db = get_db()
    clauses, params = [], []
    exercise_id = request.args.get("exercise_id")
    if exercise_id:
        clauses.append("w.exercise_id = ?")
        params.append(exercise_id)
    day = request.args.get("date")
    if day:
        clauses.append("substr(w.ts, 1, 10) = ?")
        params.append(day)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = [
        dict(r)
        for r in db.execute(
            "SELECT w.id, w.ts, w.exercise_id, w.sets, w.reps, w.weight_kg, w.duration_sec, "
            "w.notes, w.source, w.ts_exact, w.hr_avg, w.hr_max, w.hr_min, w.hr_samples, "
            "e.name AS exercise_name, e.equipment "
            f"FROM workout_logs w JOIN exercises e ON e.id = w.exercise_id {where} "
            "ORDER BY w.ts DESC, w.id DESC LIMIT 200",
            tuple(params),
        )
    ]
    return jsonify(rows)


TRAINED_CHALLENGE_MIN_TICKS = 2


def _trained_challenge_complete(conn, session_started_at, day_iso):
    """Did the session you were actually training just finish?

    Replaces an "everything due today is ticked" rule that looked at every
    challenge *except* the one being trained. A gym session pinned to Monday
    and trained on a Saturday is not due, so it was skipped — meanwhile a
    part-ticked supplement list and two outstanding Kegels held the session
    open. The thing you came to do finished and nothing noticed.

    So: a challenge counts as the one being trained if at least
    TRAINED_CHALLENGE_MIN_TICKS of its items were ticked inside this session.
    Whether it was *due* is irrelevant — you did it, which is the only claim
    being made. The threshold is what stops a one-item Plank challenge ending
    a session seconds after it starts.

    Returns the challenge that finished, or None.
    """
    rows = conn.execute(
        "SELECT ci.challenge_id AS cid, COUNT(*) AS n FROM challenge_completions cc "
        "JOIN challenge_items ci ON ci.id = cc.item_id "
        "WHERE cc.day = ? AND cc.ts >= ? GROUP BY ci.challenge_id",
        (day_iso, session_started_at),
    ).fetchall()
    trained = {r["cid"]: r["n"] for r in rows if r["n"] >= TRAINED_CHALLENGE_MIN_TICKS}
    if not trained:
        return None
    for ch in _challenges(conn):
        if ch["id"] not in trained or _challenge_finished(ch):
            continue
        items = _active_challenge_items(conn, ch["id"])
        if not items:
            continue
        done = _completions_by_day(conn, [i["id"] for i in items]).get(day_iso, set())
        if len(done) >= len(items):
            return ch
    return None


def _open_training(conn):
    """The session still running, if there is one. At most one ever is."""
    return conn.execute(
        "SELECT * FROM training_sessions WHERE ended_at IS NULL "
        "ORDER BY started_at DESC, id DESC LIMIT 1"
    ).fetchone()


def _training_view(conn, row, now=None):
    if row is None:
        return None
    now = now or datetime.now()
    try:
        started = datetime.fromisoformat(row["started_at"])
    except (ValueError, TypeError):
        return None
    ended = None
    if row["ended_at"]:
        try:
            ended = datetime.fromisoformat(row["ended_at"])
        except (ValueError, TypeError):
            ended = None
    # Still running: the figure is how long it has been going, which is what the
    # card shows ticking upward.
    until = ended or now
    logged = conn.execute(
        "SELECT COUNT(*) AS n FROM workout_logs WHERE ts >= ? AND ts <= ?",
        (row["started_at"], (ended or now).isoformat(timespec="seconds")),
    ).fetchone()["n"]
    return {
        "id": row["id"],
        "started_at": row["started_at"],
        "ended_at": row["ended_at"],
        "ended_by": _row_value(row, "ended_by"),
        "running": ended is None,
        "seconds": max(0, int((until - started).total_seconds())),
        "exercises_logged": logged,
        "notes": row["notes"],
    }


def _close_training(conn, row, now, ended_by):
    stamp = now.isoformat(timespec="seconds")
    conn.execute(
        "UPDATE training_sessions SET ended_at = ?, ended_by = ?, updated_at = ? WHERE id = ?",
        (stamp, ended_by, stamp, row["id"]),
    )


@app.route("/api/training")
def api_training():
    """The session running now, and the recent ones with their durations."""
    db = get_db()
    try:
        limit = max(1, min(60, int(request.args.get("limit", 14))))
    except (TypeError, ValueError):
        limit = 14
    rows = db.execute(
        "SELECT * FROM training_sessions ORDER BY started_at DESC, id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    recent = [v for v in (_training_view(db, r) for r in rows) if v]
    done = [r["seconds"] for r in recent if not r["running"]]
    return jsonify({
        "current": _training_view(db, _open_training(db)),
        "recent": recent,
        "mean_seconds": round(sum(done) / len(done)) if done else None,
    })


@app.route("/api/training/start", methods=["POST"])
def api_training_start():
    """Begin a training session.

    Duration was previously inferred as the first exercise's tick minus the
    configured heart-rate window — a guessed thirty minutes before the first
    thing logged. A start you press is a measurement, and it also gives the
    unfinished-session reminder something definite to watch.

    Starting while one is already open closes the old one rather than refusing:
    an open session from yesterday is a forgotten one, and making you tidy it
    up before you can train is the wrong way round.
    """
    data = request.get_json(force=True, silent=True) or {}
    db = get_db()
    now = datetime.now()
    superseded = None
    open_row = _open_training(db)
    if open_row:
        _close_training(db, open_row, now, "superseded")
        superseded = open_row["id"]
    stamp = now.isoformat(timespec="seconds")
    cur = db.execute(
        "INSERT INTO training_sessions (started_at, notes, created_at, updated_at) "
        "VALUES (?, ?, ?, ?)",
        (stamp, (data.get("notes") or "").strip() or None, stamp, stamp),
    )
    db.commit()
    row = db.execute("SELECT * FROM training_sessions WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify({"status": "started", "superseded": superseded,
                    "current": _training_view(db, row, now)}), 201


@app.route("/api/training/finish", methods=["POST"])
def api_training_finish():
    """End the running session. Idempotent: nothing open is not an error, since
    a session can have been closed by finishing everything due."""
    db = get_db()
    now = datetime.now()
    row = _open_training(db)
    if row is None:
        return jsonify({"status": "nothing running", "current": None})
    _close_training(db, row, now, "finished")
    db.commit()
    fresh = db.execute("SELECT * FROM training_sessions WHERE id = ?", (row["id"],)).fetchone()
    return jsonify({"status": "finished", "session": _training_view(db, fresh, now)})


MAX_PHOTO_BYTES = 1_000_000
PHOTO_ANGLES = ("front", "side", "back")


def _photo_view(row, weights=None):
    day = row["taken_on"]
    seen = (weights or {}).get(day) or {}
    return {
        "id": row["id"],
        "taken_on": day,
        "angle": row["angle"],
        "notes": row["notes"],
        "bytes": len(row["image"]) if "image" in row.keys() else None,
        # The weigh-in from that day, if there was one. A photo next to the
        # number is the comparison; a photo on its own is a photo.
        "weight_kg": seen.get("weight_kg"),
        "body_fat_pct": seen.get("body_fat_pct"),
    }


@app.route("/api/progress-photos")
@_ingress_only
def api_progress_photos():
    """Every photo, newest first, with the weigh-in from the day it was taken."""
    db = get_db()
    rows = db.execute(
        "SELECT id, taken_on, angle, notes FROM progress_photos "
        "ORDER BY taken_on DESC, angle ASC, id DESC"
    ).fetchall()
    weights = {
        r["day"]: dict(r) for r in db.execute(
            "SELECT substr(ts, 1, 10) AS day, weight_kg, body_fat_pct FROM weight_logs "
            "GROUP BY day"
        )
    }
    photos = [_photo_view(r, weights) for r in rows]
    by_angle = defaultdict(list)
    for p in photos:
        by_angle[p["angle"]].append(p)
    return jsonify({
        "photos": photos,
        # What can actually be compared: an angle with at least two photos.
        "comparable_angles": sorted(a for a, v in by_angle.items() if len(v) >= 2),
        "days": sorted({p["taken_on"] for p in photos}, reverse=True),
    })


@app.route("/api/progress-photos", methods=["POST"])
@_ingress_only
def api_add_progress_photo():
    db = get_db()
    uploaded = request.files.get("file")
    if uploaded is None or uploaded.filename == "":
        return jsonify({"error": "no file provided"}), 400
    data = uploaded.read(MAX_PHOTO_BYTES + 1)
    if len(data) > MAX_PHOTO_BYTES:
        return jsonify({
            "error": f"photo is larger than {MAX_PHOTO_BYTES // 1000} KB — "
                     "these live in the database, which is also your backup"
        }), 400
    mime = _sniff_image(data)
    if mime is None:
        return jsonify({"error": "not a JPEG, PNG or WebP image"}), 400

    angle = (request.form.get("angle") or "front").strip().lower()
    if angle not in PHOTO_ANGLES:
        return jsonify({"error": f"angle must be one of {', '.join(PHOTO_ANGLES)}"}), 400
    taken_on = (request.form.get("taken_on") or "").strip() or date.today().isoformat()
    try:
        parsed = date.fromisoformat(taken_on)
    except ValueError:
        return jsonify({"error": "taken_on must be YYYY-MM-DD"}), 400
    if parsed > date.today():
        return jsonify({"error": "that date is in the future"}), 400
    notes = (request.form.get("notes") or "").strip() or None

    now = _now_ts()
    cur = db.execute(
        "INSERT INTO progress_photos (taken_on, angle, image, mime, notes, created_at, "
        "updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (taken_on, angle, data, mime, notes, now, now),
    )
    db.commit()
    return jsonify({"status": "saved", "id": cur.lastrowid, "bytes": len(data)}), 201


@app.route("/api/progress-photos/<int:photo_id>/image")
@_ingress_only
def api_progress_photo_image(photo_id):
    row = get_db().execute(
        "SELECT image, mime FROM progress_photos WHERE id = ?", (photo_id,)
    ).fetchone()
    if row is None:
        return jsonify({"error": "no such photo"}), 404
    return Response(row["image"], mimetype=row["mime"], headers={
        # Private: a body photo must not sit in a shared cache, and the
        # add-on is reached through a proxy.
        "Cache-Control": "private, max-age=86400",
    })


@app.route("/api/progress-photos/<int:photo_id>", methods=["DELETE"])
@_ingress_only
def api_delete_progress_photo(photo_id):
    db = get_db()
    cur = db.execute("DELETE FROM progress_photos WHERE id = ?", (photo_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "no such photo"}), 404
    return jsonify({"status": "deleted"})


@app.route("/api/sessions")
def api_sessions():
    """Training sessions: exercises logged close together, grouped, with the
    time under load and the heart rate over the whole session.

    Only entries with a real time can be grouped — a midday placeholder says
    nothing about what was done alongside what.
    """
    db = get_db()
    try:
        days = max(1, min(90, int(request.args.get("days", 14))))
    except (TypeError, ValueError):
        days = 14
    since = (date.today() - timedelta(days=days - 1)).isoformat()
    rows = db.execute(
        "SELECT w.id, w.ts, w.duration_sec, w.sets, w.reps, w.hr_avg, w.hr_max, w.hr_min, "
        "w.hr_samples, w.session_start, w.session_end, e.name AS exercise_name "
        "FROM workout_logs w JOIN exercises e ON e.id = w.exercise_id "
        "WHERE w.ts_exact = 1 AND substr(w.ts, 1, 10) >= ? ORDER BY w.ts ASC, w.id ASC",
        (since,),
    ).fetchall()

    by_day = defaultdict(list)
    for row in rows:
        by_day[row["ts"][:10]].append(row)

    out = []
    for day, day_rows in by_day.items():
        for session in _session_groups(day_rows):
            first, last = session[0], session[-1]
            start = first["session_start"] or first["ts"]
            end = last["session_end"] or last["ts"]
            try:
                minutes = round(
                    (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() / 60
                )
            except (ValueError, TypeError):
                minutes = None
            # Since 1.58.0 each exercise carries its own reading, so "the first
            # one that has a heart rate" is the warm-up's — the lowest number in
            # the session — wearing the session's label. Aggregate instead: the
            # peak is the highest peak, and the average is weighted by how many
            # samples each reading was taken from, so a two-sample exercise does
            # not count as much as a twenty-sample one.
            read = [r for r in session if r["hr_avg"] is not None]
            weights = [(r["hr_samples"] or 1) for r in read]
            hr_avg = round(
                sum(r["hr_avg"] * w for r, w in zip(read, weights)) / sum(weights)
            ) if read else None
            hr_max = max((r["hr_max"] for r in read if r["hr_max"] is not None), default=None)
            out.append(
                {
                    "day": day,
                    "start": start,
                    "end": end,
                    "minutes": minutes,
                    "exercises": [
                        {
                            "id": r["id"],
                            "name": r["exercise_name"],
                            "sets": r["sets"],
                            "reps": r["reps"],
                        }
                        for r in session
                    ],
                    "reps": sum((r["sets"] or 1) * (r["reps"] or 0) for r in session),
                    "hr_avg": hr_avg,
                    "hr_max": hr_max,
                }
            )
    out.sort(key=lambda x: x["start"], reverse=True)
    return jsonify(out)


@app.route("/api/exercises/<int:exercise_id>/timing")
def api_exercise_timing(exercise_id):
    """How long this exercise has been taking, session by session.

    Derived from the tick times, because that is all there is: the stretch from
    the previous log to this one. You log as you finish, so that stretch is the
    exercise — **including** its rest and its setup. It is not time under load
    and the UI says so; what makes it worth reading anyway is that it is
    measured the same way every week, so the comparison holds even though the
    absolute number is generous.

    Two cases carry no measurement and are returned marked rather than
    silently dropped:

    * the **first** exercise of a session has nothing before it;
    * exercises logged **within a minute** of each other were ticked together,
      so the time between them belongs to neither.
    """
    db = get_db()
    ex = db.execute(
        "SELECT id, name FROM exercises WHERE id = ?", (exercise_id,)
    ).fetchone()
    if ex is None:
        return jsonify({"error": "no such exercise"}), 404
    try:
        days = max(1, min(365, int(request.args.get("days", 120))))
    except (TypeError, ValueError):
        days = 120
    since = (date.today() - timedelta(days=days - 1)).isoformat()

    # Every exercise in the window, not just this one: the predecessor that
    # bounds the window is usually a different exercise.
    rows = db.execute(
        "SELECT w.id, w.ts, w.exercise_id FROM workout_logs w "
        "WHERE w.ts_exact = 1 AND substr(w.ts, 1, 10) >= ? ORDER BY w.ts ASC, w.id ASC",
        (since,),
    ).fetchall()
    by_day = defaultdict(list)
    for row in rows:
        by_day[row["ts"][:10]].append(row)

    out = []
    for day in sorted(by_day):
        for session in _session_groups(by_day[day]):
            for i, row in enumerate(session):
                if row["exercise_id"] != exercise_id:
                    continue
                entry = {"day": day, "at": row["ts"][11:16], "minutes": None,
                         "why": None}
                if i == 0:
                    entry["why"] = "first in the session"
                else:
                    # Both timestamps parse: _session_groups drops any row it
                    # could not read before a session is built, so there is no
                    # unreadable-timestamp case to handle here.
                    gap = (
                        datetime.fromisoformat(row["ts"])
                        - datetime.fromisoformat(session[i - 1]["ts"])
                    ).total_seconds() / 60
                    if gap * 60 < MIN_TIMED_GAP_SECONDS:
                        # Not only an identical timestamp: two rows ticked six
                        # seconds apart are the same act, and six seconds is not
                        # an exercise. Counted as a measurement it drags the
                        # whole trend — one such gap took a squat's fit from
                        # "steady" to "+7 minutes a session".
                        entry["why"] = "ticked together with the one before it"
                    else:
                        entry["minutes"] = round(gap, 1)
                out.append(entry)

    measured = [e for e in out if e["minutes"] is not None]
    # Fitted against session order rather than the calendar: the question is
    # whether it is taking longer each time you do it, and the gaps between
    # sessions are not even.
    trend = None
    if len(measured) >= 3:
        xs = list(range(len(measured)))
        ys = [e["minutes"] for e in measured]
        n = len(xs)
        xbar, ybar = sum(xs) / n, sum(ys) / n
        sxx = sum((x - xbar) ** 2 for x in xs)
        if sxx:
            trend = round(
                sum((x - xbar) * (y - ybar) for x, y in zip(xs, ys)) / sxx, 2
            )
    return jsonify({
        "exercise_id": exercise_id,
        "name": ex["name"],
        "sessions": list(reversed(out)),   # newest first, as the sheet reads
        "measured": len(measured),
        "mean_minutes": round(sum(e["minutes"] for e in measured) / len(measured), 1)
                        if measured else None,
        "last_minutes": measured[-1]["minutes"] if measured else None,
        "trend_minutes_per_session": trend,
        "includes_rest": True,
    })


@app.route("/api/workouts", methods=["POST"])
def api_add_workout():
    data = request.get_json(force=True, silent=True) or {}
    try:
        exercise_id = int(data.get("exercise_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "exercise_id is required"}), 400
    db = get_db()
    if db.execute("SELECT 1 FROM exercises WHERE id = ?", (exercise_id,)).fetchone() is None:
        return jsonify({"error": "no such exercise"}), 400

    try:
        sets, reps, duration = _opt_int(data, "sets"), _opt_int(data, "reps"), _opt_int(data, "duration_sec")
        weight = _opt_float(data, "weight_kg")
    except ValueError as e:
        return jsonify({"error": f"{e} must be a number"}), 400
    ts, ts_exact, err = _resolve_ts(data.get("date"))
    if err:
        return jsonify({"error": err}), 400
    notes = (data.get("notes") or "").strip() or None

    cur = db.execute(
        "INSERT INTO workout_logs (ts, exercise_id, sets, reps, weight_kg, duration_sec, notes, "
        "source, ts_exact) VALUES (?, ?, ?, ?, ?, ?, ?, 'manual', ?)",
        (ts, exercise_id, sets, reps, weight, duration, notes, ts_exact),
    )
    db.commit()
    return jsonify({"status": "created", "id": cur.lastrowid}), 201


@app.route("/api/workouts/<int:workout_id>", methods=["PUT"])
def api_update_workout(workout_id):
    data = request.get_json(force=True, silent=True) or {}
    db = get_db()
    existing = db.execute(
        "SELECT ts, ts_exact, exercise_id, source, challenge_item_id"
        " FROM workout_logs WHERE id = ?",
        (workout_id,),
    ).fetchone()
    if existing is None:
        return jsonify({"error": "no such workout"}), 404

    # The exercise is editable, like every other field. It was not until 1.32.1:
    # the form offered the choice and sent it, and this handler quietly dropped
    # it, so picking a different exercise appeared to save and changed nothing.
    exercise_id = existing["exercise_id"]
    if "exercise_id" in data:
        try:
            exercise_id = int(data["exercise_id"])
        except (TypeError, ValueError):
            return jsonify({"error": "exercise_id must be a number"}), 400
        if db.execute(
            "SELECT 1 FROM exercises WHERE id = ?", (exercise_id,)
        ).fetchone() is None:
            return jsonify({"error": "no such exercise"}), 400

    try:
        sets, reps, duration = _opt_int(data, "sets"), _opt_int(data, "reps"), _opt_int(data, "duration_sec")
        weight = _opt_float(data, "weight_kg")
    except ValueError as e:
        return jsonify({"error": f"{e} must be a number"}), 400
    ts, ts_exact, err = _redate_ts(
        existing["ts"], existing["ts_exact"], data.get("date"), data.get("time")
    )
    if err:
        return jsonify({"error": err}), 400
    notes = (data.get("notes") or "").strip() or None

    # A challenge-generated row stands for "this item, ticked on this day", and
    # un-ticking deletes it by item and date. Change either of those and it no
    # longer stands for that, so it stops being the challenge's row and becomes
    # an ordinary manual entry.
    #
    # The alternative is worse than untidy: leaving it attached means un-ticking
    # the challenge silently deletes a workout the user deliberately edited,
    # and leaves the log claiming a different exercise than the item it points
    # at. Detaching keeps their edit.
    source, challenge_item_id = existing["source"], existing["challenge_item_id"]
    detached = False
    if source == "challenge" and (
        exercise_id != existing["exercise_id"] or ts[:10] != existing["ts"][:10]
    ):
        source, challenge_item_id, detached = "manual", None, True

    # A heart rate is a reading of a particular stretch of clock. Move the
    # timestamp and it is a reading of the wrong one, so it is given up rather
    # than carried across — along with the attempt count, so the next sync
    # treats the entry as never having been asked about and reads the window
    # the corrected time actually names.
    rewindow = ts != existing["ts"]
    if rewindow:
        db.execute(
            "UPDATE workout_logs SET hr_avg = NULL, hr_max = NULL, hr_min = NULL, "
            "hr_samples = NULL, hr_scope = NULL, hr_synced_at = NULL, hr_attempts = 0, "
            "hr_upload = NULL, session_start = NULL, session_end = NULL WHERE id = ?",
            (workout_id,),
        )

    db.execute(
        "UPDATE workout_logs SET ts = ?, ts_exact = ?, exercise_id = ?, sets = ?, reps = ?,"
        " weight_kg = ?, duration_sec = ?, notes = ?, source = ?, challenge_item_id = ?"
        " WHERE id = ?",
        (ts, ts_exact, exercise_id, sets, reps, weight, duration, notes,
         source, challenge_item_id, workout_id),
    )
    db.commit()
    return jsonify({
        "status": "updated",
        "detached_from_challenge": detached,
        # So the UI can say the reading is coming back rather than leaving a
        # heart rate that silently vanished.
        "heart_rate_will_be_reread": bool(rewindow),
    })


@app.route("/api/workouts/<int:workout_id>", methods=["DELETE"])
def api_delete_workout(workout_id):
    db = get_db()
    cur = db.execute("DELETE FROM workout_logs WHERE id = ?", (workout_id,))
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "no such workout"}), 404
    return "", 204


# --- Routes: daily challenge ---


def _schedule_view(ch):
    return {
        "kind": ch.get("schedule_kind") or "daily",
        "interval": ch.get("schedule_interval"),
        "weekdays": sorted(_parse_weekdays(ch.get("schedule_weekdays"))),
    }


def _challenge_view(conn, ch):
    """One challenge as the app shows it: its items with today's state, its
    streak, and where it is in a fixed-length run."""
    items = _active_challenge_items(conn, ch["id"])
    ids = [i["id"] for i in items]
    by_day = _completions_by_day(conn, ids)
    today = date.today()
    today_iso = today.isoformat()
    done_today = by_day.get(today_iso, set())
    logged = _logged_effort_on(conn, ids, today_iso)
    # Two different questions, and they take different answers.
    #
    # "Was today a day it was due" is settled by what had been done *before*
    # today — otherwise completing it would retroactively make today a rest
    # day, and the card would collapse the list you just ticked.
    #
    # "When is it next due" is settled by everything done *including* today,
    # because today's session is exactly what the next one is counted from.
    last_done_before_today = _last_complete_day(conn, ch, today)
    last_done = _last_complete_day(conn, ch)
    for i in items:
        i["done_today"] = i["id"] in done_today
        # What today's tick actually recorded, so the row's fields show the
        # stored numbers rather than re-suggesting the target over them.
        i["logged"] = logged.get(i["id"])

    last_7 = []
    for offset in range(6, -1, -1):
        day = today - timedelta(days=offset)
        d = day.isoformat()
        last_7.append(
            {
                "day": d,
                "complete": bool(ids) and set(ids) <= by_day.get(d, set()),
                "scheduled": _challenge_scheduled_on(ch, day, _last_complete_day(conn, ch, day)),
            }
        )

    start, _ = _challenge_day_range(ch)
    total_days = None
    day_number = None
    if start and ch.get("end_date"):
        try:
            end = date.fromisoformat(ch["end_date"])
            total_days = (end - start).days + 1
            day_number = min(max((today - start).days + 1, 0), total_days)
        except ValueError:
            total_days = None
    complete_today = bool(ids) and set(ids) <= done_today
    # Days already kept in advance. They are inert until they arrive — every
    # figure here stops at today — but the card still has to say so, or the
    # session gets done twice.
    done_ahead = [
        d for d in sorted(by_day) if d > today_iso and ids and set(ids) <= by_day[d]
    ]
    # Only paid for when it is asked for: the ledger needs the whole membership
    # history, which is a good deal more work than the seven dots above. Both
    # readers share the one pass.
    ledger_days = (
        _challenge_days(conn, ch)
        if (ch.get("scoring_enabled") or ch.get("forfeit_enabled"))
        else None
    )
    score = (
        _challenge_score(ch, ledger_days, cap=CARD_SCORE_DAYS)
        if ch.get("scoring_enabled")
        else None
    )
    forfeit = _challenge_forfeit(conn, ch, ledger_days)
    return {
        "id": ch["id"],
        "name": ch["name"],
        "start_date": ch["start_date"],
        "end_date": ch["end_date"],
        "finished": _challenge_finished(ch),
        "not_started": bool(start and today < start),
        "day_number": day_number,
        "total_days": total_days,
        "today": today_iso,
        "schedule": _schedule_view(ch),
        # Rest days still show the card, with nothing owed.
        "due_today": _challenge_scheduled_on(ch, today, last_done_before_today),
        "next_due": _challenge_next_due(ch, today, last_done),
        "items": items,
        "streak": _challenge_streak(conn, ch["id"]),
        "complete_today": complete_today,
        "done_ahead": done_ahead[:7],
        # The end-of-challenge moment, shown once. The client marks it seen, so
        # a reload doesn't replay it and a missed one isn't lost.
        "awaiting_celebration": (
            not ch["celebrated_at"] and _challenge_over(ch, complete_today, today)
        ),
        "scoring": _scoring_view(ch),
        # None unless the challenge is scored; the card draws nothing then.
        "score": score,
        "forfeit_settings": _forfeit_view(ch),
        # None unless a forfeit is set; same rule.
        "forfeit": forfeit,
        "last_7_days": last_7,
    }


def _challenge_weight(conn, ch):
    """Weigh-ins over the challenge's own period, so its adherence can be read
    against what the scale did. Reported side by side, never as cause: a few
    weigh-ins over a few weeks can't establish that one moved the other.
    """
    start, last = _challenge_day_range(ch)
    empty = {"points": [], "start_kg": None, "end_kg": None, "delta_kg": None, "delta_bf": None}
    if start is None:
        return empty
    rows = conn.execute(
        "SELECT substr(ts, 1, 10) AS day, weight_kg, body_fat_pct FROM weight_logs "
        "WHERE substr(ts, 1, 10) BETWEEN ? AND ? ORDER BY ts ASC, id ASC",
        (start.isoformat(), last.isoformat()),
    ).fetchall()
    points = [
        {"day": r["day"], "weight_kg": r["weight_kg"], "body_fat_pct": r["body_fat_pct"]}
        for r in rows
    ]
    if not points:
        return empty
    first_bf = next((p["body_fat_pct"] for p in points if p["body_fat_pct"] is not None), None)
    last_bf = next(
        (p["body_fat_pct"] for p in reversed(points) if p["body_fat_pct"] is not None), None
    )
    return {
        "points": points,
        "start_kg": points[0]["weight_kg"],
        "end_kg": points[-1]["weight_kg"],
        "delta_kg": round(points[-1]["weight_kg"] - points[0]["weight_kg"], 1),
        "delta_bf": (
            round(last_bf - first_bf, 1)
            if first_bf is not None and last_bf is not None and len(points) > 1
            else None
        ),
    }


def _challenge_stats(conn, ch):
    """Per-challenge statistics: how often it is completed, the streaks, the
    day-by-day record, which items actually get done, and the volume logged
    through it."""
    membership = _challenge_membership(conn, ch["id"])
    ids = {row["id"] for row, _, _ in membership}
    days = _challenge_days(conn, ch, membership)
    by_day = _completions_by_day(conn, list(ids))
    # Rest days are in `days` for the chart, but every figure counts due days —
    # and today, while it is still open, is not one of them. Scoring an
    # unfinished today as a miss makes every number below wrong in the
    # discouraging direction, and worst first thing in the morning.
    due_days = [d for d in days if d["scheduled"] and not d["pending"]]
    elapsed = len(due_days)
    complete_days = sum(1 for d in due_days if d["complete"])

    # Each item is scored over the days it was actually part of the challenge,
    # so one added late isn't marked down for the days before it existed.
    per_item = []
    for row, joined, left in membership:
        member_days = [
            d["day"]
            for d in due_days
            if (not joined or d["day"] >= joined) and (not left or d["day"] <= left)
        ]
        hits = sum(1 for day in member_days if row["id"] in by_day.get(day, set()))
        view = _challenge_item_view(row)
        per_item.append(
            {
                "id": row["id"],
                "label": view["label"],
                "item_type": row["item_type"],
                "archived": bool(row["archived"]),
                "days_member": len(member_days),
                "days_done": hits,
                "rate_pct": round(hits / len(member_days) * 100, 1) if member_days else None,
            }
        )

    volume = {"sessions": 0, "reps": 0, "seconds": 0, "hr_avg": None, "hr_max": None}
    start, last = _challenge_day_range(ch)
    if ids and start is not None:
        placeholders = ",".join("?" for _ in ids)
        # Bounded by the challenge's own period, like every other figure here —
        # otherwise a finished challenge keeps accruing volume.
        row = conn.execute(
            "SELECT COUNT(*) AS sessions, "
            "SUM(COALESCE(sets, 1) * COALESCE(reps, 0)) AS reps, "
            # Held time, for the exercises measured that way — counting a plank
            # as zero reps would hide it entirely.
            "SUM(COALESCE(sets, 1) * COALESCE(duration_sec, 0)) AS seconds, "
            "AVG(hr_avg) AS hr_avg, MAX(hr_max) AS hr_max "
            f"FROM workout_logs WHERE challenge_item_id IN ({placeholders}) "
            "AND substr(ts, 1, 10) BETWEEN ? AND ?",
            tuple(ids) + (start.isoformat(), last.isoformat()),
        ).fetchone()
        volume = {
            "sessions": row["sessions"] or 0,
            "reps": int(row["reps"]) if row["reps"] else 0,
            "seconds": int(row["seconds"]) if row["seconds"] else 0,
            "hr_avg": round(row["hr_avg"]) if row["hr_avg"] is not None else None,
            "hr_max": row["hr_max"],
        }

    return {
        "id": ch["id"],
        "name": ch["name"],
        "start_date": ch["start_date"],
        "end_date": ch["end_date"],
        "finished": _challenge_finished(ch),
        "weight": _challenge_weight(conn, ch),
        "schedule": _schedule_view(ch),
        "scoring": _scoring_view(ch),
        "score": _challenge_score(ch, days),
        "forfeit_settings": _forfeit_view(ch),
        "forfeit": _challenge_forfeit(conn, ch, days),
        "days_elapsed": elapsed,
        "days_complete": complete_days,
        "completion_pct": round(complete_days / elapsed * 100, 1) if elapsed else None,
        # So the card can say why today is not in the count above.
        "pending_today": any(d["pending"] for d in days),
        "current_streak": _challenge_streak(conn, ch["id"]),
        # Needs no guard against a pending today: it is always the last entry,
        # so `best` is settled before the run resets to zero.
        "longest_streak": _longest_streak(days),
        "item_count": sum(1 for row, _, _ in membership if not row["archived"]),
        # Capped: the adherence chart only ever draws a window of this.
        "days": days[-180:],
        "items": per_item,
        "volume": volume,
    }


def _challenge_order(view):
    """Sort key: what still needs doing today, first.

    With one or two challenges the order never mattered. With several — and
    several resting on any given day — the ones that owe you something get
    pushed below the ones that do not, and the card you actually came to tick is
    the one you have to scroll for.

    Ordered by how much today asks of it:

    0. due today, not finished  — the reason the page is open
    1. due today, all ticked    — still today's, and the ticks are worth seeing
    2. resting                  — running, but owes nothing until next due
    3. not started, or over     — nothing to do about these at all

    Stable within each group, so the order challenges were created in survives.
    """
    if view["finished"] or view["not_started"]:
        return 3
    if view["due_today"] is False:
        return 2
    return 1 if view["complete_today"] else 0


# --- Meals -------------------------------------------------------------------


def _is_iso_date(value):
    try:
        date.fromisoformat(value)
        return True
    except (ValueError, TypeError):
        return False



def _meal_day_payload(db, day):
    summary = meals.day_summary(db, day, get_meals_config())
    summary["streak"] = meals.current_streak(db, get_meals_config(), today=date.today().isoformat())
    return summary


@app.route("/api/meals")
def api_meals_day():
    """One day's meals, each with a status or null for never recorded."""
    day = (request.args.get("day") or date.today().isoformat()).strip()
    if not _is_iso_date(day):
        return jsonify({"error": "day must be a date, as YYYY-MM-DD"}), 400
    return jsonify(_meal_day_payload(get_db(), day))


@app.route("/api/meals", methods=["POST"])
def api_log_meal():
    """Record a meal as eaten or skipped. Re-posting the same meal replaces it."""
    data = request.get_json(force=True, silent=True) or {}
    day = (data.get("day") or date.today().isoformat()).strip()
    if not _is_iso_date(day):
        return jsonify({"error": "day must be a date, as YYYY-MM-DD"}), 400
    db = get_db()
    try:
        meals.log_meal(db, day, data.get("meal"), data.get("status"), data.get("note"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    db.commit()
    return jsonify(_meal_day_payload(db, day))


@app.route("/api/meals", methods=["DELETE"])
def api_clear_meal():
    """Return a meal to unknown.

    Deliberately not the same as logging a skip: this says the record should
    not have been made, not that the meal did not happen.
    """
    data = request.get_json(force=True, silent=True) or {}
    day = (data.get("day") or date.today().isoformat()).strip()
    if not _is_iso_date(day):
        return jsonify({"error": "day must be a date, as YYYY-MM-DD"}), 400
    db = get_db()
    meals.clear_meal(db, day, data.get("meal"))
    db.commit()
    return jsonify(_meal_day_payload(db, day))


@app.route("/api/meals/summary")
def api_meals_summary():
    """Adherence over a window. Rates are out of what was recorded, never out
    of what could have been — see meals.py for why that distinction is the
    whole point."""
    end = (request.args.get("end") or date.today().isoformat()).strip()
    if not _is_iso_date(end):
        return jsonify({"error": "end must be a date, as YYYY-MM-DD"}), 400
    try:
        days = min(365, max(1, int(request.args.get("days", 30))))
    except (TypeError, ValueError):
        days = 30
    start = (date.fromisoformat(end) - timedelta(days=days - 1)).isoformat()
    db = get_db()
    body = meals.range_summary(db, start, end, get_meals_config())
    body["skipped_days"] = meals.skipped_days(db, start, end)
    body["notes"] = meals.recent_notes(db)
    return jsonify(body)


@app.route("/api/challenges")
def api_challenges():
    db = get_db()
    views = [_challenge_view(db, ch) for ch in _challenges(db)]
    return jsonify(sorted(views, key=_challenge_order))


@app.route("/api/challenges/stats")
def api_challenges_stats():
    db = get_db()
    return jsonify([_challenge_stats(db, ch) for ch in _challenges(db)])


@app.route("/api/challenges", methods=["POST"])
def api_add_challenge():
    data = request.get_json(force=True, silent=True) or {}
    name = (data.get("name") or "").strip()[:80]
    if not name:
        return jsonify({"error": "name is required"}), 400
    start = (data.get("start_date") or "").strip() or date.today().isoformat()
    end = (data.get("end_date") or "").strip() or None
    err = _validate_challenge_dates(start, end)
    if err:
        return jsonify({"error": err}), 400
    kind, interval, weekdays, err = _resolve_schedule(data)
    if err:
        return jsonify({"error": err}), 400
    scored, per_day, penalty, since, err = _resolve_scoring(data, start_date=start)
    if err:
        return jsonify({"error": err}), 400
    owing, stake, unit, owed_since, err = _resolve_forfeit(data, start_date=start)
    if err:
        return jsonify({"error": err}), 400
    db = get_db()
    order = db.execute("SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM challenges").fetchone()["n"]
    cur = db.execute(
        "INSERT INTO challenges (name, start_date, end_date, sort_order, archived, created_at, "
        "updated_at, schedule_kind, schedule_interval, schedule_weekdays, scoring_enabled, "
        "points_per_day, penalty_per_miss, scoring_from, forfeit_enabled, forfeit_amount, "
        "forfeit_unit, forfeit_from) "
        "VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (name, start, end, order, _now_ts(), _now_ts(), kind, interval, weekdays,
         int(scored), per_day, penalty, since, int(owing), stake, unit, owed_since),
    )
    db.commit()
    return jsonify({"status": "created", "id": cur.lastrowid}), 201


@app.route("/api/challenges/<int:challenge_id>", methods=["PUT"])
def api_update_challenge(challenge_id):
    data = request.get_json(force=True, silent=True) or {}
    db = get_db()
    existing = db.execute("SELECT * FROM challenges WHERE id = ?", (challenge_id,)).fetchone()
    if existing is None:
        return jsonify({"error": "no such challenge"}), 404
    name = (data.get("name") or "").strip()[:80] or existing["name"]
    start = (data.get("start_date") or "").strip() or existing["start_date"]
    # An empty string clears the end date; a missing key leaves it alone.
    end = data.get("end_date", existing["end_date"])
    end = (end or "").strip() or None
    err = _validate_challenge_dates(start, end)
    if err:
        return jsonify({"error": err}), 400
    kind, interval, weekdays, err = _resolve_schedule(data, dict(existing))
    if err:
        return jsonify({"error": err}), 400
    scored, per_day, penalty, since, err = _resolve_scoring(data, dict(existing), start_date=start)
    if err:
        return jsonify({"error": err}), 400
    owing, stake, unit, owed_since, err = _resolve_forfeit(data, dict(existing), start_date=start)
    if err:
        return jsonify({"error": err}), 400
    db.execute(
        "UPDATE challenges SET name = ?, start_date = ?, end_date = ?, updated_at = ?, "
        "schedule_kind = ?, schedule_interval = ?, schedule_weekdays = ?, scoring_enabled = ?, "
        "points_per_day = ?, penalty_per_miss = ?, scoring_from = ?, forfeit_enabled = ?, "
        "forfeit_amount = ?, forfeit_unit = ?, forfeit_from = ? WHERE id = ?",
        (name, start, end, _now_ts(), kind, interval, weekdays, int(scored), per_day, penalty,
         since, int(owing), stake, unit, owed_since, challenge_id),
    )
    db.commit()
    return jsonify({"status": "updated"})


@app.route("/api/challenges/<int:challenge_id>/repeat", methods=["POST"])
def api_repeat_challenge(challenge_id):
    """Start another run of a challenge: same items, fresh dates.

    A finished 30-day challenge repeats as another 30 days from today unless
    told otherwise. The original is left exactly as it was — this is a new
    challenge with its own record, not a reset of the old one.
    """
    data = request.get_json(force=True, silent=True) or {}
    db = get_db()
    source = db.execute("SELECT * FROM challenges WHERE id = ?", (challenge_id,)).fetchone()
    if source is None:
        return jsonify({"error": "no such challenge"}), 404

    start = (data.get("start_date") or "").strip() or date.today().isoformat()
    if "end_date" in data:
        end = (data.get("end_date") or "").strip() or None
    else:
        # Keep the original's length, so "30-day" stays 30 days.
        end = None
        if source["end_date"]:
            try:
                length = (
                    date.fromisoformat(source["end_date"]) - date.fromisoformat(source["start_date"])
                ).days
                end = (date.fromisoformat(start) + timedelta(days=length)).isoformat()
            except ValueError:
                end = None
    err = _validate_challenge_dates(start, end)
    if err:
        return jsonify({"error": err}), 400
    name = (data.get("name") or "").strip()[:80] or source["name"]

    now = _now_ts()
    order = db.execute("SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM challenges").fetchone()["n"]
    kind, interval, weekdays, err = _resolve_schedule(data, dict(source))
    if err:
        return jsonify({"error": err}), 400
    scored, per_day, penalty, since, err = _resolve_scoring(data, dict(source), start_date=start)
    if err:
        return jsonify({"error": err}), 400
    if "scoring_from" not in data:
        # A repeat is a new run: its ledger opens with it rather than
        # inheriting the original's, and stays shut until scoring is on.
        since = start if scored else None
    owing, stake, unit, owed_since, err = _resolve_forfeit(data, dict(source), start_date=start)
    if err:
        return jsonify({"error": err}), 400
    if "forfeit_from" not in data:
        # And a new tab with it. What you owed on the last run stays on the
        # last run — settling it is between you and the jar, and carrying the
        # debt over would make a repeat something you start out behind on.
        owed_since = start if owing else None
    cur = db.execute(
        "INSERT INTO challenges (name, start_date, end_date, sort_order, archived, created_at, "
        "updated_at, repeat_of, schedule_kind, schedule_interval, schedule_weekdays, "
        "scoring_enabled, points_per_day, penalty_per_miss, scoring_from, forfeit_enabled, "
        "forfeit_amount, forfeit_unit, forfeit_from) "
        "VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (name, start, end, order, now, now, challenge_id, kind, interval, weekdays,
         int(scored), per_day, penalty, since, int(owing), stake, unit, owed_since),
    )
    new_id = cur.lastrowid
    for item in db.execute(
        "SELECT * FROM challenge_items WHERE challenge_id = ? AND archived = 0 "
        "ORDER BY sort_order ASC, id ASC",
        (challenge_id,),
    ).fetchall():
        db.execute(
            "INSERT INTO challenge_items (label, sort_order, archived, item_type, exercise_id, "
            "supplement_id, target_sets, target_reps, dose, challenge_id, created_at, updated_at) "
            "VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                item["label"], item["sort_order"], item["item_type"], item["exercise_id"],
                item["supplement_id"], item["target_sets"], item["target_reps"], item["dose"],
                new_id, now, now,
            ),
        )
    db.commit()
    return jsonify({"status": "created", "id": new_id}), 201


# --- Challenge templates -----------------------------------------------------
# A ready-made challenge: its schedule, its routines, and the items that tick
# off. Declared rather than seeded into the database, so a template can be
# added or corrected in a release without a migration, and so nothing exists
# until you actually start one.
#
# A routine's steps name their exercises rather than carrying ids: the library
# row is looked up by name when the template is started, and created only if it
# is missing. Starting the same template twice therefore reuses the exercises
# you already have — including any edits you have made to them.

CHALLENGE_TEMPLATES = [
    {
        "id": "kegel-advanced",
        "name": "Advanced Kegel",
        "summary": (
            "Fast-pulse warm-up, two endurance sets, then a cool-down — the full "
            "pelvic-floor routine, counted for you."
        ),
        "technique": [
            "Target the muscles you would use to stop the flow of urine midstream.",
            "Keep breathing steady. Don't flex your stomach, thighs, or buttocks.",
            "The endurance sets can be repeated up to 6 times a day, spread across "
            "morning, afternoon, and evening.",
        ],
        "days": 30,
        "schedule": {"schedule_kind": "daily"},
        "routines": [
            {
                "name": "Kegel warm-up",
                "rounds": 10,
                "steps": [
                    {"kind": "work", "exercise": "Contract", "seconds": 1},
                    {"kind": "work", "exercise": "Relax", "seconds": 1},
                ],
            },
            {
                "name": "Kegel endurance hold",
                "rounds": 10,
                "steps": [
                    {"kind": "work", "exercise": "Contract", "seconds": 10},
                    {"kind": "rest", "seconds": 10},
                ],
            },
            {
                # "Squeeze hard" in the guide is a cue, not a different movement,
                # so the cool-down reuses Contract/Relax rather than adding a
                # near-duplicate row to the exercise library.
                "name": "Kegel cool-down",
                "rounds": 20,
                "steps": [
                    {"kind": "work", "exercise": "Contract", "seconds": 1},
                    {"kind": "work", "exercise": "Relax", "seconds": 1},
                ],
            },
        ],
        # target_sets is left off a single-set item on purpose: the label builder
        # would render "1 sets".
        "items": [
            {"routine": "Kegel warm-up"},
            {"routine": "Kegel endurance hold", "target_sets": 2},
            {"routine": "Kegel cool-down"},
        ],
    },
]


def _template_by_id(template_id):
    for tpl in CHALLENGE_TEMPLATES:
        if tpl["id"] == template_id:
            return tpl
    return None


def _routine_seconds(routine):
    return sum(s["seconds"] for s in routine["steps"]) * routine["rounds"]


def _template_view(tpl):
    """What the picker shows: enough to judge a template without starting it."""
    routines = {r["name"]: r for r in tpl["routines"]}
    items = []
    for item in tpl["items"]:
        routine = routines[item["routine"]]
        items.append({
            "name": item["routine"],
            "sets": item.get("target_sets"),
            "rounds": routine["rounds"],
            "seconds": _routine_seconds(routine),
        })
    return {
        "id": tpl["id"],
        "name": tpl["name"],
        "summary": tpl["summary"],
        "technique": tpl.get("technique", []),
        "days": tpl["days"],
        "items": items,
        "total_seconds": sum(
            _routine_seconds(routines[i["routine"]]) * (i.get("target_sets") or 1)
            for i in tpl["items"]
        ),
    }


def _find_or_create_exercise(conn, name, measure="reps"):
    """The library row for a template's exercise, created if it is missing.

    Matched case-insensitively on name and never on an archived row, so a
    template started twice reuses the same exercise rather than accumulating
    near-duplicates.
    """
    row = conn.execute(
        "SELECT id FROM exercises WHERE archived = 0 AND LOWER(name) = LOWER(?) "
        "ORDER BY id ASC LIMIT 1",
        (name,),
    ).fetchone()
    if row is not None:
        return row["id"]
    cur = conn.execute(
        "INSERT INTO exercises (name, equipment, category, is_custom, archived, created_at, "
        "updated_at, measure) VALUES (?, 'Bodyweight', NULL, 1, 0, ?, ?, ?)",
        (name, _now_ts(), _now_ts(), measure),
    )
    return cur.lastrowid


def _find_or_create_routine(conn, spec):
    """The routine exercise for a template step-list, created if missing.

    An existing routine of the same name is returned untouched — its steps may
    have been tuned since, and a template start is not a reason to overwrite
    them.
    """
    row = conn.execute(
        "SELECT id, is_routine FROM exercises WHERE archived = 0 AND LOWER(name) = LOWER(?) "
        "ORDER BY id ASC LIMIT 1",
        (spec["name"],),
    ).fetchone()
    if row is not None and _row_value(row, "is_routine"):
        return row["id"]

    stamp = _now_ts()
    if row is not None:
        exercise_id = row["id"]  # same name, but not yet a routine — give it steps
    else:
        cur = conn.execute(
            "INSERT INTO exercises (name, equipment, category, is_custom, archived, created_at, "
            "updated_at, measure) VALUES (?, 'Bodyweight', NULL, 1, 0, ?, ?, 'duration')",
            (spec["name"], stamp, stamp),
        )
        exercise_id = cur.lastrowid

    for order, step in enumerate(spec["steps"]):
        step_exercise_id = (
            _find_or_create_exercise(conn, step["exercise"], measure="duration")
            if step.get("exercise")
            else None
        )
        conn.execute(
            "INSERT INTO routine_steps (exercise_id, sort_order, kind, seconds, "
            "step_exercise_id, label, created_at) VALUES (?, ?, ?, ?, ?, NULL, ?)",
            (exercise_id, order, step["kind"], step["seconds"], step_exercise_id, stamp),
        )
    conn.execute(
        "UPDATE exercises SET is_routine = 1, routine_rounds = ?, measure = 'duration', "
        "updated_at = ? WHERE id = ?",
        (spec["rounds"], stamp, exercise_id),
    )
    return exercise_id


@app.route("/api/challenge-templates")
def api_challenge_templates():
    return jsonify({"templates": [_template_view(t) for t in CHALLENGE_TEMPLATES]})


@app.route("/api/challenges/from-template", methods=["POST"])
def api_start_challenge_from_template():
    """Create a challenge, its items, and any exercises they need, in one go."""
    data = request.get_json(force=True, silent=True) or {}
    tpl = _template_by_id((data.get("template") or "").strip())
    if tpl is None:
        return jsonify({"error": "no such template"}), 400

    start = (data.get("start_date") or "").strip() or date.today().isoformat()
    try:
        start_date = date.fromisoformat(start)
    except ValueError:
        return jsonify({"error": "start_date must be YYYY-MM-DD"}), 400
    # "end_date" in the body wins, including an empty string for open-ended.
    if "end_date" in data:
        end = (data.get("end_date") or "").strip() or None
    else:
        end = (start_date + timedelta(days=tpl["days"] - 1)).isoformat()
    err = _validate_challenge_dates(start, end)
    if err:
        return jsonify({"error": err}), 400

    name = (data.get("name") or "").strip()[:80] or tpl["name"]
    kind, interval, weekdays, err = _resolve_schedule({**tpl["schedule"], **data})
    if err:
        return jsonify({"error": err}), 400
    scored, per_day, penalty, since, err = _resolve_scoring(data, start_date=start)
    if err:
        return jsonify({"error": err}), 400

    db = get_db()
    stamp = _now_ts()
    order = db.execute("SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM challenges").fetchone()["n"]
    cur = db.execute(
        "INSERT INTO challenges (name, start_date, end_date, sort_order, archived, created_at, "
        "updated_at, schedule_kind, schedule_interval, schedule_weekdays, scoring_enabled, "
        "points_per_day, penalty_per_miss, scoring_from) "
        "VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (name, start, end, order, stamp, stamp, kind, interval, weekdays,
         int(scored), per_day, penalty, since),
    )
    challenge_id = cur.lastrowid

    routines = {r["name"]: r for r in tpl["routines"]}
    next_order = db.execute(
        "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM challenge_items"
    ).fetchone()[0]
    for offset, item in enumerate(tpl["items"]):
        exercise_id = _find_or_create_routine(db, routines[item["routine"]])
        sets = item.get("target_sets")
        target = _exercise_target_text(sets, None, None)
        label = f"{item['routine']}{' · ' + target if target else ''}"
        db.execute(
            "INSERT INTO challenge_items (label, sort_order, archived, item_type, exercise_id, "
            "target_sets, challenge_id, created_at, updated_at) "
            "VALUES (?, ?, 0, 'exercise', ?, ?, ?, ?, ?)",
            (label, next_order + offset, exercise_id, sets, challenge_id, stamp, stamp),
        )
    db.commit()
    return jsonify({"status": "created", "id": challenge_id}), 201


def _forfeit_state(db, challenge_id):
    """The forfeit block for one challenge, or (None, error response)."""
    row = db.execute("SELECT * FROM challenges WHERE id = ?", (challenge_id,)).fetchone()
    if row is None:
        return None, None, (jsonify({"error": "no such challenge"}), 404)
    ch = dict(row)
    if not ch.get("forfeit_enabled"):
        return None, None, (jsonify({"error": "this challenge has no forfeit"}), 400)
    return ch, _challenge_forfeit(db, ch, _challenge_days(db, ch)), None


@app.route("/api/challenges/<int:challenge_id>/forfeit/payments", methods=["POST"])
def api_pay_forfeit(challenge_id):
    """Settle some or all of the tab.

    With no amount it pays off exactly what is owed right now, which is what
    the card's button does: a day can settle between the card being drawn and
    the button being pressed, and "Paid up" means what is owed now rather than
    what the screen last said.
    """
    data = request.get_json(force=True, silent=True) or {}
    db = get_db()
    ch, forfeit, err = _forfeit_state(db, challenge_id)
    if err:
        return err

    if "amount" in data:
        try:
            amount = int(data["amount"])
        except (TypeError, ValueError):
            return jsonify({"error": "amount must be a number"}), 400
    else:
        amount = forfeit["owed"]
    if amount <= 0:
        # Nothing owed, or an attempt to pay a negative sum into the jar. The
        # way to undo a payment is to delete it, which leaves a record of both.
        return jsonify({"error": "nothing to pay"}), 400
    if amount > MAX_FORFEIT_AMOUNT * 1000:
        return jsonify({"error": "amount is implausibly large"}), 400

    note = (str(data.get("note") or "").strip() or None)
    cur = db.execute(
        "INSERT INTO challenge_forfeit_payments (challenge_id, paid_at, amount, note) "
        "VALUES (?, ?, ?, ?)",
        (challenge_id, _now_ts(), amount, note[:200] if note else None),
    )
    db.commit()
    ch = dict(db.execute("SELECT * FROM challenges WHERE id = ?", (challenge_id,)).fetchone())
    return jsonify({
        "status": "ok",
        "payment_id": cur.lastrowid,
        "forfeit": _challenge_forfeit(db, ch, _challenge_days(db, ch)),
    })


@app.route("/api/challenges/<int:challenge_id>/forfeit/payments/<int:payment_id>",
           methods=["DELETE"])
def api_delete_forfeit_payment(challenge_id, payment_id):
    """Take a payment back off the tab, for one entered by mistake.

    The charge itself is never deleted — it is derived from the ticks, and the
    way to clear a charge you did not deserve is to backfill the day in
    History, which repays it honestly.
    """
    db = get_db()
    ch, _forfeit, err = _forfeit_state(db, challenge_id)
    if err:
        return err
    cur = db.execute(
        "DELETE FROM challenge_forfeit_payments WHERE id = ? AND challenge_id = ?",
        (payment_id, challenge_id),
    )
    if not cur.rowcount:
        return jsonify({"error": "no such payment"}), 404
    db.commit()
    return jsonify({
        "status": "deleted",
        "forfeit": _challenge_forfeit(db, ch, _challenge_days(db, ch)),
    })


@app.route("/api/challenges/<int:challenge_id>/forfeit/payments")
def api_forfeit_payments(challenge_id):
    """Every payment against this challenge, newest first."""
    db = get_db()
    if db.execute("SELECT 1 FROM challenges WHERE id = ?", (challenge_id,)).fetchone() is None:
        return jsonify({"error": "no such challenge"}), 404
    rows = db.execute(
        "SELECT id, paid_at, amount, note FROM challenge_forfeit_payments "
        "WHERE challenge_id = ? ORDER BY paid_at DESC, id DESC",
        (challenge_id,),
    ).fetchall()
    return jsonify({"payments": [dict(r) for r in rows]})


@app.route("/api/challenges/<int:challenge_id>/celebrated", methods=["POST"])
def api_mark_celebrated(challenge_id):
    """Record that the end-of-challenge celebration has been shown.

    Written when the client has actually displayed it, rather than when the
    challenge ends: a challenge that finished while you were away should still
    be celebrated the next time you open the app, not silently marked as seen.
    """
    db = get_db()
    row = db.execute("SELECT celebrated_at FROM challenges WHERE id = ?", (challenge_id,)).fetchone()
    if row is None:
        return jsonify({"error": "no such challenge"}), 404
    if row["celebrated_at"]:
        return jsonify({"ok": True, "already": True})
    db.execute(
        "UPDATE challenges SET celebrated_at = ?, updated_at = ? WHERE id = ?",
        (_now_ts(), _now_ts(), challenge_id),
    )
    db.commit()
    return jsonify({"ok": True})


@app.route("/api/challenges/<int:challenge_id>", methods=["DELETE"])
def api_delete_challenge(challenge_id):
    db = get_db()
    if db.execute("SELECT 1 FROM challenges WHERE id = ?", (challenge_id,)).fetchone() is None:
        return jsonify({"error": "no such challenge"}), 404
    # Archived, never deleted: its items and their completions are history.
    db.execute(
        "UPDATE challenges SET archived = 1, updated_at = ? WHERE id = ?", (_now_ts(), challenge_id)
    )
    db.commit()
    return jsonify({"status": "archived"})


def _resolve_schedule(data, existing=None):
    """Pull a schedule out of a request body. Returns (kind, interval, weekdays,
    error). Falls back to the existing schedule, then to daily."""
    base = existing or {}
    kind = (data.get("schedule_kind") or base.get("schedule_kind") or "daily").strip()
    if kind not in SCHEDULE_KINDS:
        return None, None, None, f"schedule_kind must be one of {', '.join(SCHEDULE_KINDS)}"
    if kind in ("interval", "rolling"):
        raw = data.get("schedule_interval", base.get("schedule_interval"))
        try:
            interval = int(raw)
        except (TypeError, ValueError):
            return None, None, None, "schedule_interval must be a number"
        # `interval` counts from the start date, so 1 is just "daily" spelled
        # oddly. `rolling` counts from the last completion, where 1 means
        # "again the day after you did it" — a real and different thing.
        low = 1 if kind == "rolling" else 2
        if not low <= interval <= 30:
            # Beyond a month it stops being a habit.
            return None, None, None, f"schedule_interval must be between {low} and 30"
        return kind, interval, None, None
    if kind == "weekdays":
        raw = data.get("schedule_weekdays", base.get("schedule_weekdays"))
        if isinstance(raw, (list, tuple)):
            raw = ",".join(str(v) for v in raw)
        days = _parse_weekdays(raw)
        if not days:
            return None, None, None, "schedule_weekdays must name at least one day (0=Mon…6=Sun)"
        return kind, None, ",".join(str(d) for d in sorted(days)), None
    return "daily", None, None, None


def _resolve_scoring(data, existing=None, start_date=None, today=None):
    """Pull the scoring settings out of a request body. Returns
    (enabled, points_per_day, penalty_per_miss, scoring_from, error).

    Falls back to the existing settings, then to off.
    """
    base = existing or {}
    current = _scoring_view(base) if base else {
        "enabled": False,
        "points_per_day": DEFAULT_POINTS_PER_DAY,
        "penalty_per_miss": DEFAULT_PENALTY_PER_MISS,
        "since": None,
    }
    raw = data.get("scoring_enabled", current["enabled"])
    if isinstance(raw, str):
        enabled = raw.strip().lower() in ("1", "true", "yes", "on")
    else:
        enabled = bool(raw)

    weights = {}
    for key, fallback in (
        ("points_per_day", current["points_per_day"]),
        ("penalty_per_miss", current["penalty_per_miss"]),
    ):
        value = data.get(key, fallback)
        try:
            value = int(value)
        except (TypeError, ValueError):
            return None, None, None, None, f"{key} must be a number"
        if not 0 <= value <= MAX_SCORE_WEIGHT:
            return None, None, None, None, f"{key} must be between 0 and {MAX_SCORE_WEIGHT}"
        weights[key] = value

    today = today or date.today()
    since = current["since"]
    if "scoring_from" in data:
        # An explicit reset of the ledger — what a repeat uses to start its own.
        raw_from = (data.get("scoring_from") or "").strip() or None
        if raw_from:
            try:
                date.fromisoformat(raw_from)
            except ValueError:
                return None, None, None, None, "scoring_from must be a date (YYYY-MM-DD)"
        since = raw_from
    elif enabled and not since:
        # The ledger opens today, or on the start date for a challenge that has
        # not begun — never before either, so switching scoring on cannot
        # retroactively charge for days nobody was keeping score of.
        opens = today
        if start_date:
            try:
                opens = max(today, date.fromisoformat(start_date))
            except ValueError:
                opens = today
        since = opens.isoformat()
    # Switching scoring off deliberately leaves `since` alone: an accidental
    # toggle would otherwise throw away the ledger with no way back.
    return enabled, weights["points_per_day"], weights["penalty_per_miss"], since, None


def _resolve_forfeit(data, existing=None, start_date=None, today=None):
    """Pull the forfeit settings out of a request body. Returns
    (enabled, amount, unit, forfeit_from, error).

    Shaped like _resolve_scoring, and for the same reasons: falls back to what
    is already set, opens the tab no earlier than today, and leaves the opening
    day alone when the forfeit is switched off so an accidental toggle cannot
    throw the tab away.
    """
    base = existing or {}
    current = _forfeit_view(base) if base else {
        "enabled": False,
        "amount": DEFAULT_FORFEIT_AMOUNT,
        "unit": DEFAULT_FORFEIT_UNIT,
        "since": None,
    }
    raw = data.get("forfeit_enabled", current["enabled"])
    if isinstance(raw, str):
        enabled = raw.strip().lower() in ("1", "true", "yes", "on")
    else:
        enabled = bool(raw)

    amount = data.get("forfeit_amount", current["amount"])
    try:
        amount = int(amount)
    except (TypeError, ValueError):
        return None, None, None, None, "forfeit_amount must be a number"
    if not 0 <= amount <= MAX_FORFEIT_AMOUNT:
        return None, None, None, None, f"forfeit_amount must be between 0 and {MAX_FORFEIT_AMOUNT}"

    unit = data.get("forfeit_unit", current["unit"])
    unit = str(unit or "").strip()[:MAX_FORFEIT_UNIT_LEN] or DEFAULT_FORFEIT_UNIT

    today = today or date.today()
    since = current["since"]
    if "forfeit_from" in data:
        raw_from = (data.get("forfeit_from") or "").strip() or None
        if raw_from:
            try:
                date.fromisoformat(raw_from)
            except ValueError:
                return None, None, None, None, "forfeit_from must be a date (YYYY-MM-DD)"
        since = raw_from
    elif enabled and not since:
        opens = today
        if start_date:
            try:
                opens = max(today, date.fromisoformat(start_date))
            except ValueError:
                opens = today
        since = opens.isoformat()
    return enabled, amount, unit, since, None


def _validate_challenge_dates(start, end):
    try:
        start_d = date.fromisoformat(start)
    except (ValueError, TypeError):
        return "start_date must be YYYY-MM-DD"
    if end:
        try:
            end_d = date.fromisoformat(end)
        except (ValueError, TypeError):
            return "end_date must be YYYY-MM-DD"
        if end_d < start_d:
            return "end_date must not be before start_date"
    return None


@app.route("/api/challenge")
def api_challenge():
    """The first active challenge, kept for callers that predate several."""
    db = get_db()
    active = _challenges(db)
    if not active:
        return jsonify({"today": date.today().isoformat(), "items": [], "streak": 0,
                        "complete_today": False, "last_7_days": []})
    return jsonify(_challenge_view(db, active[0]))


def _completion_stamp(day):
    """(ts, ts_exact) for ticking `day`.

    Ticking today records the moment; ticking an earlier day cannot know when it
    happened, so it keeps the day's midday placeholder.
    """
    now = datetime.now()
    today = day == now.date().isoformat()
    return (now.isoformat(timespec="seconds") if today else f"{day}T12:00:00"), (1 if today else 0)


MAX_LOGGED_WEIGHT_KG = 1000
# Below this, two logs are one act rather than two exercises — someone tapping
# down a list, not resting and lifting again.
MIN_TIMED_GAP_SECONDS = 60


def _logged_effort(data, fallback):
    """(sets, reps, weight_kg) from a request — what was done, not what was planned.

    Each is optional, and an absent key means "leave this alone", taking its
    value from `fallback`. What that should be depends on the caller, and the
    two are not the same thing:

    * **Ticking** falls back to the item's target, so a plain tap records
      exactly what it always did.
    * **Amending** falls back to what is already stored. The two fields each
      send one key on their own change event, so reading an absent key as the
      target would reset the reps every time a weight was typed — the same data
      loss editing an item's reps used to cause to its sets.

    An explicit null clears the value, which is how a field emptied in the UI
    gets back to "not recorded".
    """
    def num(key, cast, lo, hi, fallback):
        if key not in data:
            return fallback
        raw = data.get(key)
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None
        try:
            value = cast(raw)
        except (TypeError, ValueError):
            raise ValueError(f"{key} must be a number")
        if not lo <= value <= hi:
            raise ValueError(f"{key} must be between {lo:g} and {hi:g}")
        return value

    return (
        num("sets", int, 0, 999, fallback["sets"]),
        num("reps", int, 0, 99999, fallback["reps"]),
        num("weight_kg", float, 0, MAX_LOGGED_WEIGHT_KG, fallback["weight_kg"]),
    )


def _record_completion(
    db, item, day, done_on=None, duration_sec=None, sets=None, reps=None, notes=None,
    weight_kg=None,
):
    """Tick an item for a day, and log the workout it stands for.

    `day` is the day being credited. `done_on` is the day the session actually
    happened, which differs only when a day is kept in advance; it defaults to
    `day`. The workout belongs to `done_on`, because that is when the work was
    done — filing it under the day it counts for would put the entry on a day
    with no Garmin activity behind it, and a midday placeholder never gets a
    heart rate at all.

    One place knows the timestamp rule and the workout insert, because two
    callers need them identical: tapping an item, and finishing a guided
    routine. Returns (ts, ts_exact, workout_id).

    Idempotent on the workout: replaying replaces the row rather than adding a
    second one, which is what makes a retried session safe.
    """
    existing = db.execute(
        "SELECT id, COALESCE(done_on, day) AS logged FROM challenge_completions "
        "WHERE item_id = ? AND day = ?",
        (item["id"], day),
    ).fetchone()
    if existing is None:
        logged = done_on or day
    else:
        # The tick already stands, and its own `done_on` is the truth. A replay
        # that moved the workout somewhere else would leave the un-tick looking
        # for the session on a day it is not on.
        logged = existing["logged"]
    ts, ts_exact = _completion_stamp(logged)
    if existing is None:
        db.execute(
            "INSERT INTO challenge_completions (item_id, day, ts, done_on) VALUES (?, ?, ?, ?)",
            (item["id"], day, ts, logged if logged != day else None),
        )

    workout_id = None
    if item["item_type"] == "exercise" and item["exercise_id"]:
        db.execute(
            "DELETE FROM workout_logs WHERE source = 'challenge' AND challenge_item_id = ? "
            "AND substr(ts, 1, 10) = ?",
            (item["id"], logged),
        )
        cur = db.execute(
            "INSERT INTO workout_logs (ts, exercise_id, sets, reps, weight_kg, duration_sec, "
            "notes, source, challenge_item_id, ts_exact) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'challenge', ?, ?)",
            (ts, item["exercise_id"], sets, reps, weight_kg, duration_sec, notes,
             item["id"], ts_exact),
        )
        workout_id = cur.lastrowid
    return ts, ts_exact, workout_id


def _clear_completion(db, item, day):
    """Un-tick, and remove the workout the tick created.

    Manual entries are never touched — only rows this app wrote on the user's
    behalf, which is what `source = 'challenge'` marks.

    The workout is deleted from the day it was *done*, which for a day kept in
    advance is not the day being un-ticked. Keying the delete on `day` instead
    would leave the session behind as an orphan that no further tick can reach.
    """
    row = db.execute(
        "SELECT COALESCE(done_on, day) AS logged FROM challenge_completions "
        "WHERE item_id = ? AND day = ?",
        (item["id"], day),
    ).fetchone()
    logged = row["logged"] if row else day
    db.execute(
        "DELETE FROM challenge_completions WHERE item_id = ? AND day = ?", (item["id"], day)
    )
    if item["item_type"] == "exercise" and item["exercise_id"]:
        db.execute(
            "DELETE FROM workout_logs WHERE source = 'challenge' AND challenge_item_id = ? "
            "AND substr(ts, 1, 10) = ?",
            (item["id"], logged),
        )


@app.route("/api/challenge/toggle", methods=["POST"])
def api_challenge_toggle():
    data = request.get_json(force=True, silent=True) or {}
    try:
        item_id = int(data.get("item_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "item_id is required"}), 400
    db = get_db()
    item = db.execute(
        "SELECT id, item_type, exercise_id, target_sets, target_reps, target_seconds "
        "FROM challenge_items WHERE id = ? AND archived = 0",
        (item_id,),
    ).fetchone()
    if item is None:
        return jsonify({"error": "no such challenge item"}), 404
    day = (data.get("day") or "").strip() or date.today().isoformat()
    try:
        parsed = date.fromisoformat(day)
    except ValueError:
        return jsonify({"error": "day must be YYYY-MM-DD"}), 400
    today = date.today()
    if (parsed - today).days > AHEAD_HORIZON_DAYS:
        return jsonify(
            {"error": f"day is more than {AHEAD_HORIZON_DAYS} days ahead"}
        ), 400
    # Nobody trains in the future. Ticking a day ahead says the session is
    # happening now, so that is where its workout and its heart rate go; the
    # day itself is only credited. Backfilling a past day keeps meaning what it
    # always did — it happened then, and the time of day is unknowable.
    done_on = min(day, today.isoformat())

    finished_challenge = None
    finished_seconds = None
    existing = db.execute(
        "SELECT id FROM challenge_completions WHERE item_id = ? AND day = ?", (item_id, day)
    ).fetchone()
    if existing:
        _clear_completion(db, item, day)
        done = False
    else:
        # An exercise item ticked off also lands in the workout log; a timed one
        # logs the hold, so the entry means the same thing as one logged by hand.
        #
        # What was *actually* done may be sent with the tick, and otherwise the
        # item's target stands in — which is what every version before 1.58.0
        # recorded unconditionally. A target is a plan, so a session where the
        # reps fell short used to be logged as though it had not.
        try:
            sets, reps, weight = _logged_effort(data, {
                "sets": item["target_sets"],
                "reps": item["target_reps"],
                # A target carries no load, and the last session's weight is a
                # suggestion for the field — never a fact about today.
                "weight_kg": None,
            })
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        _record_completion(
            db, item, day, done_on=done_on,
            sets=sets, reps=reps, weight_kg=weight,
            duration_sec=_row_value(item, "target_seconds"),
        )
        done = True
        # The tick that finishes the session you were training also ends the
        # clock, so the common case needs no second press. Only ever closes a
        # session it could plausibly belong to — one started today.
        open_row = _open_training(db)
        if open_row and (open_row["started_at"] or "")[:10] == today.isoformat():
            finished_challenge = _trained_challenge_complete(
                db, open_row["started_at"], today.isoformat()
            )
            if finished_challenge is not None:
                finished_at = datetime.now()
                _close_training(db, open_row, finished_at, "auto")
                try:
                    finished_seconds = max(0, int(
                        (finished_at - datetime.fromisoformat(open_row["started_at"]))
                        .total_seconds()))
                except (ValueError, TypeError):
                    finished_seconds = None
    db.commit()
    return jsonify({
        "status": "ok", "done": done, "streak": _challenge_streak(db),
        # The session you were training just finished. Said explicitly rather
        # than left for the client to work out: only the server knows which
        # challenge the session's ticks belonged to, and it is the moment worth
        # marking — not whether every supplement was also remembered.
        "training_finished": (
            {"challenge": finished_challenge["name"], "challenge_id": finished_challenge["id"],
             # Reported here because the client's copy is a snapshot from
             # whenever it last refreshed, which mid-session is minutes stale.
             "seconds": finished_seconds}
            if finished_challenge is not None else None
        ),
    })


@app.route("/api/challenge/logged", methods=["PUT"])
def api_update_logged_effort():
    """Amend what a tick recorded — the sets, reps and weight actually done.

    Separate from the tick itself because ticking has to stay one tap: the row
    goes green immediately, and the numbers are filled in after, while the
    next set is being loaded. So this edits the workout the tick already
    created rather than creating anything.

    It will not invent a workout for an un-ticked day. Numbers without a tick
    would be a session that never happened.
    """
    data = request.get_json(force=True, silent=True) or {}
    try:
        item_id = int(data.get("item_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "item_id is required"}), 400
    db = get_db()
    item = db.execute(
        "SELECT id, item_type, exercise_id, target_sets, target_reps "
        "FROM challenge_items WHERE id = ? AND archived = 0",
        (item_id,),
    ).fetchone()
    if item is None:
        return jsonify({"error": "no such challenge item"}), 404
    if item["item_type"] != "exercise" or not item["exercise_id"]:
        return jsonify({"error": "only an exercise item logs sets, reps and weight"}), 400

    day = (data.get("day") or "").strip() or date.today().isoformat()
    try:
        date.fromisoformat(day)
    except ValueError:
        return jsonify({"error": "day must be YYYY-MM-DD"}), 400
    tick = db.execute(
        "SELECT COALESCE(done_on, day) AS logged FROM challenge_completions "
        "WHERE item_id = ? AND day = ?",
        (item_id, day),
    ).fetchone()
    if tick is None:
        return jsonify({"error": "tick the item first — there is no session to add numbers to"}), 404

    stored = db.execute(
        "SELECT sets, reps, weight_kg FROM workout_logs "
        "WHERE source = 'challenge' AND challenge_item_id = ? AND substr(ts, 1, 10) = ?",
        (item_id, tick["logged"]),
    ).fetchone()
    if stored is None:
        return jsonify({"error": "the tick has no workout behind it"}), 404
    try:
        sets, reps, weight = _logged_effort(data, {
            "sets": stored["sets"], "reps": stored["reps"], "weight_kg": stored["weight_kg"],
        })
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    cur = db.execute(
        "UPDATE workout_logs SET sets = ?, reps = ?, weight_kg = ? "
        "WHERE source = 'challenge' AND challenge_item_id = ? AND substr(ts, 1, 10) = ?",
        (sets, reps, weight, item_id, tick["logged"]),
    )
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "the tick has no workout behind it"}), 404
    return jsonify({"status": "updated", "sets": sets, "reps": reps, "weight_kg": weight})


@app.route("/api/challenge/items", methods=["GET"])
def api_challenge_items():
    challenge_id, err = _requested_challenge_id()
    if err:
        return jsonify({"error": err}), 400
    db = get_db()
    items = _active_challenge_items(db, challenge_id)
    if challenge_id is not None:
        # Say which date is actually being used, so the sheet can show the
        # inferred one as a placeholder rather than leaving it a mystery.
        effective = {
            row["id"]: joined for row, joined, _ in _challenge_membership(db, challenge_id)
        }
        for item in items:
            item["joined_effective"] = effective.get(item["id"])
    return jsonify(items)


@app.route("/api/challenge/items", methods=["POST"])
def api_add_challenge_item():
    """Add a typed challenge item — a reference to an exercise (with a
    sets/reps target) or a supplement (with a dose). Free text is not
    accepted, so the challenge always links back to a clean library row."""
    data = request.get_json(force=True, silent=True) or {}
    item_type = (data.get("item_type") or "").strip()
    if item_type not in ("exercise", "supplement"):
        return jsonify({"error": "item_type must be 'exercise' or 'supplement'"}), 400
    db = get_db()
    challenge_id = data.get("challenge_id")
    if challenge_id in (None, ""):
        challenge_id = _default_challenge_id(db)
    else:
        try:
            challenge_id = int(challenge_id)
        except (TypeError, ValueError):
            return jsonify({"error": "challenge_id must be a number"}), 400
        if db.execute(
            "SELECT 1 FROM challenges WHERE id = ? AND archived = 0", (challenge_id,)
        ).fetchone() is None:
            return jsonify({"error": "no such challenge"}), 400
    try:
        target_sets, target_reps = _opt_int(data, "target_sets"), _opt_int(data, "target_reps")
        target_seconds = _opt_int(data, "target_seconds")
    except ValueError as e:
        return jsonify({"error": f"{e} must be a number"}), 400
    next_order = db.execute(
        "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM challenge_items"
    ).fetchone()[0]

    if item_type == "exercise":
        try:
            exercise_id = int(data.get("exercise_id"))
        except (TypeError, ValueError):
            return jsonify({"error": "exercise_id is required"}), 400
        ex = db.execute(
            "SELECT name FROM exercises WHERE id = ? AND archived = 0", (exercise_id,)
        ).fetchone()
        if ex is None:
            return jsonify({"error": "no such exercise"}), 400
        label = f"{ex['name']}"
        target = _exercise_target_text(target_sets, target_reps, target_seconds)
        if target:
            label += f" · {target}"
        cur = db.execute(
            "INSERT INTO challenge_items (label, sort_order, archived, item_type, exercise_id, "
            "target_sets, target_reps, target_seconds, challenge_id, created_at, updated_at) "
            "VALUES (?, ?, 0, 'exercise', ?, ?, ?, ?, ?, ?, ?)",
            (label, next_order, exercise_id, target_sets, target_reps, target_seconds,
             challenge_id, _now_ts(), _now_ts()),
        )
    else:
        try:
            supplement_id = int(data.get("supplement_id"))
        except (TypeError, ValueError):
            return jsonify({"error": "supplement_id is required"}), 400
        sup = db.execute(
            "SELECT name, dose FROM supplements WHERE id = ? AND archived = 0", (supplement_id,)
        ).fetchone()
        if sup is None:
            return jsonify({"error": "no such supplement"}), 400
        dose = (data.get("dose") or "").strip() or sup["dose"]
        label = f"{sup['name']}{' · ' + dose if dose else ''}"
        cur = db.execute(
            "INSERT INTO challenge_items (label, sort_order, archived, item_type, supplement_id, "
            "dose, challenge_id, created_at, updated_at) "
            "VALUES (?, ?, 0, 'supplement', ?, ?, ?, ?, ?)",
            (label, next_order, supplement_id, dose, challenge_id, _now_ts(), _now_ts()),
        )
    db.commit()
    return jsonify({"status": "created", "id": cur.lastrowid}), 201


@app.route("/api/challenge/items/<int:item_id>", methods=["PUT"])
def api_update_challenge_item(item_id):
    """Edit an item's target (exercise) or dose (supplement). The referenced
    library row itself is changed in the exercises/supplements library."""
    data = request.get_json(force=True, silent=True) or {}
    db = get_db()
    item = db.execute(
        "SELECT * FROM challenge_items WHERE id = ? AND archived = 0", (item_id,)
    ).fetchone()
    if item is None:
        return jsonify({"error": "no such challenge item"}), 404
    # Only touch what was sent. The inline fields in Edit items each send one
    # key, so reading an absent one as "clear it" meant editing the reps of a
    # 3 x 40 item silently dropped the sets and left it reading "50 reps".
    # target_seconds already worked this way; the other two did not.
    def _keep(key):
        return _opt_int(data, key) if key in data else _row_value(item, key)

    try:
        target_sets = _keep("target_sets")
        target_reps = _keep("target_reps")
        target_seconds = _keep("target_seconds")
    except ValueError as e:
        return jsonify({"error": f"{e} must be a number"}), 400

    # An empty string clears the override and returns to the inferred date.
    if "joined_on" in data:
        joined_on = (data.get("joined_on") or "").strip() or None
        if joined_on:
            try:
                date.fromisoformat(joined_on)
            except ValueError:
                return jsonify({"error": "joined_on must be YYYY-MM-DD"}), 400
        db.execute(
            "UPDATE challenge_items SET joined_on = ?, updated_at = ? WHERE id = ?",
            (joined_on, _now_ts(), item_id),
        )

    if item["item_type"] == "exercise":
        name = db.execute("SELECT name FROM exercises WHERE id = ?", (item["exercise_id"],)).fetchone()
        target = _exercise_target_text(target_sets, target_reps, target_seconds)
        label = f"{name['name'] if name else 'Exercise'}{' · ' + target if target else ''}"
        db.execute(
            "UPDATE challenge_items SET target_sets = ?, target_reps = ?, target_seconds = ?, "
            "label = ?, updated_at = ? WHERE id = ?",
            (target_sets, target_reps, target_seconds, label, _now_ts(), item_id),
        )
    else:
        name = db.execute("SELECT name FROM supplements WHERE id = ?", (item["supplement_id"],)).fetchone()
        dose = (data.get("dose") or "").strip() or None
        label = f"{name['name'] if name else 'Supplement'}{' · ' + dose if dose else ''}"
        db.execute(
            "UPDATE challenge_items SET dose = ?, label = ?, updated_at = ? WHERE id = ?",
            (dose, label, _now_ts(), item_id),
        )
    db.commit()
    return jsonify({"status": "updated"})


@app.route("/api/challenge/history")
def api_challenge_history():
    """A per-day completion matrix for backfilling or correcting the streak.
    Accepts an explicit `from`/`to` date range (YYYY-MM-DD) for importing
    older records, or falls back to the last `days` (default 14). Newest day
    first; the span is capped at ~1 year to keep the payload sane."""
    db = get_db()
    today = date.today()
    MAX_SPAN = 370

    def _parse(arg):
        try:
            return date.fromisoformat(request.args.get(arg))
        except (ValueError, TypeError):
            return None

    to_date = _parse("to") or today
    from_date = _parse("from")
    if from_date is None:
        try:
            days = max(1, min(MAX_SPAN, int(request.args.get("days", 14))))
        except (TypeError, ValueError):
            days = 14
        from_date = to_date - timedelta(days=days - 1)
    if from_date > to_date:
        from_date, to_date = to_date, from_date
    # Clamp an over-wide range to the most recent MAX_SPAN days of it.
    if (to_date - from_date).days > MAX_SPAN - 1:
        from_date = to_date - timedelta(days=MAX_SPAN - 1)

    challenge_id, err = _requested_challenge_id()
    if err:
        return jsonify({"error": err}), 400
    items = _active_challenge_items(db, challenge_id)
    active_ids = [i["id"] for i in items]
    by_day = _completions_by_day(db, active_ids)
    ahead_by_day = _done_on_by_day(db, active_ids)
    history = []
    d = to_date
    while d >= from_date:
        iso = d.isoformat()
        done = by_day.get(iso, set())
        history.append(
            {
                "day": iso,
                "done": [i["id"] for i in items if i["id"] in done],
                "complete": bool(active_ids) and set(active_ids) <= done,
                # Only the ticks that were kept in advance, so the grid can say
                # when the work behind a future day actually happened.
                "done_on": ahead_by_day.get(iso, {}),
            }
        )
        d -= timedelta(days=1)
    return jsonify(
        {"items": items, "days": history, "from": from_date.isoformat(), "to": to_date.isoformat()}
    )


@app.route("/api/challenge/items/<int:item_id>/move", methods=["POST"])
def api_move_challenge_item(item_id):
    """Move an item to another challenge.

    Ticks belong to the item they were made against, and they happened under
    the old challenge — so this ends the item's membership there and starts a
    fresh one in the target, rather than dragging its history across. Each
    challenge then keeps the days it actually earned.
    """
    data = request.get_json(force=True, silent=True) or {}
    db = get_db()
    item = db.execute(
        "SELECT * FROM challenge_items WHERE id = ? AND archived = 0", (item_id,)
    ).fetchone()
    if item is None:
        return jsonify({"error": "no such challenge item"}), 404
    try:
        target_id = int(data.get("challenge_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "challenge_id is required"}), 400
    if target_id == item["challenge_id"]:
        return jsonify({"error": "already in that challenge"}), 400
    if db.execute(
        "SELECT 1 FROM challenges WHERE id = ? AND archived = 0", (target_id,)
    ).fetchone() is None:
        return jsonify({"error": "no such challenge"}), 400

    now = _now_ts()
    db.execute(
        "UPDATE challenge_items SET archived = 1, archived_at = ?, updated_at = ? WHERE id = ?",
        (now, now, item_id),
    )
    order = db.execute(
        "SELECT COALESCE(MAX(sort_order), -1) + 1 AS n FROM challenge_items "
        "WHERE challenge_id = ? AND archived = 0",
        (target_id,),
    ).fetchone()["n"]
    cur = db.execute(
        "INSERT INTO challenge_items (label, sort_order, archived, item_type, exercise_id, "
        "supplement_id, target_sets, target_reps, dose, challenge_id, created_at, updated_at, "
        "moved_from) VALUES (?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            item["label"], order, item["item_type"], item["exercise_id"], item["supplement_id"],
            item["target_sets"], item["target_reps"], item["dose"], target_id, now, now, item_id,
        ),
    )
    db.commit()
    return jsonify({"status": "moved", "id": cur.lastrowid})


@app.route("/api/challenges/<int:challenge_id>/items/order", methods=["POST"])
def api_reorder_challenge_items(challenge_id):
    """Set the order of one challenge's items, as a whole list in one write.

    The order matters because a card is a script for the session: a warm-up
    belongs above the working sets, and until now the only order available was
    the order things happened to be added in.

    The whole list is sent rather than a move-this-one-up request, for the same
    reason the routine editor sends all its steps: N requests make the reorder
    non-atomic, and a connection dropped halfway leaves a list nobody asked
    for.

    It must name exactly the challenge's active items — none missing, none
    twice, nothing from another challenge. A partial list would have to invent
    positions for whatever it left out, and every rule for doing that is a
    guess at what the caller meant.
    """
    data = request.get_json(force=True, silent=True) or {}
    db = get_db()
    if db.execute(
        "SELECT 1 FROM challenges WHERE id = ? AND archived = 0", (challenge_id,)
    ).fetchone() is None:
        return jsonify({"error": "no such challenge"}), 404

    raw = data.get("item_ids")
    if not isinstance(raw, list):
        return jsonify({"error": "item_ids must be a list"}), 400
    try:
        ordered = [int(i) for i in raw]
    except (TypeError, ValueError):
        return jsonify({"error": "item_ids must be a list of item ids"}), 400

    current = [
        row["id"] for row in db.execute(
            "SELECT id FROM challenge_items WHERE challenge_id = ? AND archived = 0 "
            "ORDER BY sort_order ASC, id ASC",
            (challenge_id,),
        )
    ]
    if sorted(ordered) != sorted(current):
        return jsonify({
            "error": "item_ids must name each of this challenge's items exactly once"
        }), 400

    stamp = _now_ts()
    for order, item_id in enumerate(ordered):
        db.execute(
            "UPDATE challenge_items SET sort_order = ?, updated_at = ? WHERE id = ?",
            (order, stamp, item_id),
        )
    db.commit()
    return jsonify(_active_challenge_items(db, challenge_id))


@app.route("/api/challenge/items/<int:item_id>", methods=["DELETE"])
def api_delete_challenge_item(item_id):
    db = get_db()
    # Archive rather than delete so past streak/history stays intact.
    cur = db.execute(
        "UPDATE challenge_items SET archived = 1, updated_at = ?, archived_at = ? "
        "WHERE id = ? AND archived = 0",
        (_now_ts(), _now_ts(), item_id),
    )
    db.commit()
    if cur.rowcount == 0:
        return jsonify({"error": "no such challenge item"}), 404
    return jsonify({"status": "archived"})


# --- Routes: reminders / notifications ---


@app.route("/api/reminders")
def api_reminders():
    db = get_db()
    cfg = get_reminders_config()
    return jsonify(
        {
            "notify_service": cfg["notify_service"],
            "challenge": {
                "enabled": cfg["challenge_enabled"],
                "time": cfg["challenge_time"],
                "last_sent": _get_app_state(db, "challenge_reminder_last_sent"),
            },
            "weighin": {
                "enabled": cfg["weighin_enabled"],
                "weekday": cfg["weighin_weekday"],
                "time": cfg["weighin_time"],
                "last_sent": _get_app_state(db, "weighin_reminder_last_sent"),
            },
            "quote": {
                "enabled": cfg["quote_enabled"],
                "time": cfg["quote_time"],
                "last_sent": _get_app_state(db, "stoic_quote_last_sent"),
            },
        }
    )


@app.route("/api/notify-services")
def api_notify_services():
    services, err = get_notify_services()
    return jsonify({"services": services, "error": err})


@app.route("/api/notify-test", methods=["POST"])
def api_notify_test():
    data = request.get_json(force=True, silent=True) or {}
    message = (data.get("message") or "").strip() or "Test notification from Goal Tracker 💪"
    ok, err = send_notification(message, title="Goal Tracker test")
    if ok:
        return jsonify({"status": "sent"})
    return jsonify({"status": "failed", "error": err}), 502


# --- Routes: Garmin Connect ---


def _garmin_status_payload(db):
    cfg = get_garmin_config()
    return {
        "connected": garmin_client.is_connected(),
        "last_sync": _get_app_state(db, "garmin_last_sync"),
        # When the watch last uploaded to Garmin, which is not the same thing
        # as when this add-on last talked to Garmin.
        "device_last_upload": _get_app_state(db, "garmin_device_last_upload") or None,
        "last_error": _get_app_state(db, "garmin_last_error") or None,
        "auto_sync": cfg["auto_sync"],
        "interval_hours": cfg["interval_hours"],
        "backfill_days": cfg["backfill_days"],
    }


@app.route("/api/garmin/status")
def api_garmin_status():
    return jsonify(_garmin_status_payload(get_db()))


@app.route("/api/garmin/connect", methods=["POST"])
def api_garmin_connect():
    data = request.get_json(force=True, silent=True) or {}
    email = (data.get("email") or "").strip()
    password = data.get("password") or ""
    if not email or not password:
        return jsonify({"error": "email and password are required"}), 400
    try:
        result = garmin_client.begin_login(email, password)
    except Exception as e:  # noqa: BLE001 - report the login failure to the user
        return jsonify({"error": f"Garmin login failed: {e}"}), 502
    return jsonify(result)


@app.route("/api/garmin/mfa", methods=["POST"])
def api_garmin_mfa():
    data = request.get_json(force=True, silent=True) or {}
    code = (data.get("code") or "").strip()
    if not code:
        return jsonify({"error": "code is required"}), 400
    try:
        result = garmin_client.complete_mfa(code)
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"2FA verification failed: {e}"}), 502
    return jsonify(result)


@app.route("/api/garmin/disconnect", methods=["POST"])
def api_garmin_disconnect():
    garmin_client.disconnect()
    db = get_db()
    _set_app_state(db, "garmin_last_sync", "")
    _set_app_state(db, "garmin_device_last_upload", "")
    _set_app_state(db, "garmin_last_error", "")
    return jsonify({"status": "disconnected"})


@app.route("/api/garmin/sync", methods=["POST"])
def api_garmin_sync():
    if not garmin_client.is_connected():
        return jsonify({"error": "Garmin is not connected"}), 409
    db = get_db()
    try:
        imported = _garmin_do_sync(db)
    except Exception as e:  # noqa: BLE001
        return jsonify({"status": "failed", "error": str(e)}), 502
    return jsonify({"status": "ok", "imported": imported})


@app.route("/api/garmin/diagnose")
def api_garmin_diagnose():
    """Why a Garmin metric is empty: what each source returns for one day, and
    the shape of the response, without dumping the raw payload."""
    if not garmin_client.is_connected():
        return jsonify({"error": "Garmin is not connected"}), 409
    day = request.args.get("day") or date.today().isoformat()
    try:
        client = garmin_client.get_client()
        return jsonify(
            {
                "body_battery": garmin_client.diagnose_body_battery(client, day),
                "sleep": garmin_client.diagnose_sleep(client, day),
                "steps": garmin_client.diagnose_steps(client, day),
            }
        )
    except Exception as e:  # noqa: BLE001 - a diagnostic must report, not raise
        return jsonify({"day": day, "error": str(e)}), 502


@app.route("/api/garmin/summary")
def api_garmin_summary():
    db = get_db()
    latest = db.execute(
        "SELECT * FROM garmin_daily ORDER BY day DESC LIMIT 1"
    ).fetchone()
    activities = db.execute(
        "SELECT * FROM garmin_activities ORDER BY start_time DESC LIMIT 10"
    ).fetchall()
    return jsonify(
        {
            "connected": garmin_client.is_connected(),
            "latest": dict(latest) if latest else None,
            "activities": [dict(a) for a in activities],
        }
    )


@app.route("/api/garmin/daily")
def api_garmin_daily():
    db = get_db()
    clauses, params = [], []
    if request.args.get("from"):
        clauses.append("day >= ?")
        params.append(request.args["from"])
    if request.args.get("to"):
        clauses.append("day <= ?")
        params.append(request.args["to"])
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = db.execute(
        f"SELECT * FROM garmin_daily {where} ORDER BY day DESC LIMIT 370", tuple(params)
    ).fetchall()
    return jsonify([dict(r) for r in rows])


# --- Routes: change feed (for an external pipeline) ---


def _serialisable_row(table, row):
    return {
        k: row[k] for k in row.keys() if (table, k) not in BLOB_COLUMNS
    }


def _table_rows(conn, table):
    return [_serialisable_row(table, r) for r in conn.execute(f"SELECT * FROM {table}")]


@app.route("/api/export")
def api_export():
    """A full snapshot plus the sequence it corresponds to.

    Installing the triggers doesn't backfill rows that already existed, so a
    consumer starts here and then follows /api/changes from `max_seq`.
    """
    db = get_db()
    max_seq = db.execute("SELECT COALESCE(MAX(seq), 0) AS n FROM change_log").fetchone()["n"]
    return jsonify(
        {
            "app_version": APP_VERSION,
            "taken_at": _now_ts(),
            "max_seq": max_seq,
            # Which column identifies a row in each table. A consumer cannot
            # infer this from the payload: jsonify sorts keys, so the id is
            # rarely the first one and for challenge_completions the first key
            # (day) repeats across rows.
            "keys": dict(TRACKED_TABLES),
            "tables": {table: _table_rows(db, table) for table in TRACKED_TABLES},
        }
    )


@app.route("/api/stats")
def api_stats():
    """Row counts per table, and how big the database is.

    /api/export answers this too, but only by serialising every row — several
    megabytes to learn a dozen integers, which is no way to poll on a timer.
    The Add-on Watchdog reads this every scan.

    Counts are over the same TRACKED_TABLES the change feed covers, so a number
    here and a number in the lakehouse are counting the same thing.
    """
    db = get_db()

    def count(table):
        try:
            return db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        except sqlite3.Error:
            # A table added in a later migration than the running schema is
            # absent rather than broken; reporting null beats failing the call.
            return None

    counts = {table: count(table) for table in TRACKED_TABLES}
    # Everything else in the file. `counts` covers what the change feed carries,
    # but the untracked tables still occupy the database and still grow, and
    # reporting a row count beside a file size that measures a wider scope
    # invites a division that does not hold.
    others = {
        row["name"]: count(row["name"])
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
        if row["name"] not in TRACKED_TABLES
    }
    try:
        size = os.path.getsize(DB_PATH)
    except OSError:
        size = None
    tracked_total = sum(n for n in counts.values() if n is not None)
    other_total = sum(n for n in others.values() if n is not None)
    return jsonify(
        {
            "app_version": APP_VERSION,
            "taken_at": _now_ts(),
            "db_bytes": size,
            "max_seq": db.execute(
                "SELECT COALESCE(MAX(seq), 0) AS n FROM change_log"
            ).fetchone()["n"],
            "counts": counts,
            "other_counts": others,
            # `total` keeps its original meaning — tracked tables only — so a
            # consumer written against the first release keeps its number.
            "total": tracked_total,
            "other_total": other_total,
            "total_all": tracked_total + other_total,
        }
    )


@app.route("/api/changes")
def api_changes():
    """Everything that happened after `since`, oldest first.

    Each entry carries the row's current state for an insert or update, and
    null for a delete, so one request is enough to apply the batch. `min_seq`
    tells a consumer whether its watermark has fallen off the retained window,
    in which case it needs /api/export again.
    """
    db = get_db()
    try:
        since = max(0, int(request.args.get("since", 0)))
    except (TypeError, ValueError):
        return jsonify({"error": "since must be a number"}), 400
    try:
        limit = max(1, min(5000, int(request.args.get("limit", 1000))))
    except (TypeError, ValueError):
        return jsonify({"error": "limit must be a number"}), 400

    bounds = db.execute(
        "SELECT COALESCE(MIN(seq), 0) AS lo, COALESCE(MAX(seq), 0) AS hi FROM change_log"
    ).fetchone()
    rows = db.execute(
        "SELECT seq, table_name, row_id, op, changed_at, actor FROM change_log "
        "WHERE seq > ? ORDER BY seq ASC LIMIT ?",
        (since, limit),
    ).fetchall()

    changes = []
    for r in rows:
        table = r["table_name"]
        payload = None
        if r["op"] != "D" and table in TRACKED_TABLES:
            # The row as it stands now, which for several updates in this batch
            # is the same final state — applying them in order is still correct.
            current = db.execute(
                f"SELECT * FROM {table} WHERE CAST({TRACKED_TABLES[table]} AS TEXT) = ?",
                (r["row_id"],),
            ).fetchone()
            payload = _serialisable_row(table, current) if current else None
        changes.append(
            {
                "seq": r["seq"],
                "table": table,
                "row_id": r["row_id"],
                "op": r["op"],
                "changed_at": r["changed_at"],
                # user, automation or migration — null for changes recorded
                # before this was tracked.
                "actor": r["actor"],
                "row": payload,
            }
        )
    return jsonify(
        {
            "changes": changes,
            "since": since,
            "min_seq": bounds["lo"],
            "max_seq": bounds["hi"],
            # True when `since` predates what is still retained, so the
            # consumer knows the feed alone can't bring it up to date.
            "full_reload_required": bool(since and bounds["lo"] and since < bounds["lo"] - 1),
        }
    )


# --- Routes: backup / restore ---


@app.route("/api/backup")
def api_backup():
    db = get_db()
    db.commit()
    filename = f"gym-tracker-backup-{datetime.now().strftime('%Y%m%d-%H%M%S')}.db"
    # Copied through SQLite's own backup API rather than sent straight off
    # disk: the background sync writes on its own connection, so streaming the
    # file could hand out a snapshot taken mid-write.
    snapshot = f"{DB_PATH}.snapshot"
    target = sqlite3.connect(snapshot)
    try:
        db.backup(target)
    finally:
        target.close()
    response = send_file(snapshot, as_attachment=True, download_name=filename)
    response.call_on_close(lambda: os.path.exists(snapshot) and os.remove(snapshot))
    return response


def _is_valid_backup(path):
    try:
        conn = sqlite3.connect(path)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        conn.close()
    except sqlite3.Error:
        return False
    return {"weight_logs", "challenge_items", "exercises"}.issubset(tables)


@app.route("/api/restore", methods=["POST"])
def api_restore():
    uploaded = request.files.get("file")
    if uploaded is None or uploaded.filename == "":
        return jsonify({"error": "no file provided"}), 400
    tmp_path = DB_PATH + ".upload"
    uploaded.save(tmp_path)
    if not _is_valid_backup(tmp_path):
        os.remove(tmp_path)
        return jsonify({"error": "not a valid Goal Tracker backup file"}), 400
    close_db()
    os.replace(tmp_path, DB_PATH)
    init_db()  # backfill any columns/seeds added since the backup was taken
    return jsonify({"status": "restored"}), 200


# --- Routes: debug ---


@app.route("/api/debug")
def api_debug():
    now = datetime.now()
    db = get_db()
    db_ok, db_error = True, None
    try:
        db.execute("SELECT COUNT(*) FROM weight_logs").fetchone()
    except sqlite3.Error as e:
        db_ok, db_error = False, str(e)
    ha_config, ha_error = _ha_api_request("GET", "/config")
    cfg = get_reminders_config()
    return jsonify(
        {
            "app_version": APP_VERSION,
            "container_time": now.isoformat(),
            "container_timezone": time.tzname,
            "supervisor_token_set": bool(SUPERVISOR_TOKEN),
            "ha_api_reachable": ha_error is None,
            "ha_api_error": ha_error,
            "ha_time_zone": (ha_config or {}).get("time_zone") if ha_config else None,
            "options_path": OPTIONS_PATH,
            "options_path_exists": os.path.exists(OPTIONS_PATH),
            # Whether a pipeline can authenticate at all, and how long the
            # token is so it can be compared with the caller's copy. Never the
            # value: this endpoint is reachable by any allowed ingress user.
            "api_token_set": bool(get_api_token()),
            "api_token_length": len(get_api_token()),
            "restrict_to_user_ids_set": bool(get_allowed_user_ids()),
            "db_path": DB_PATH,
            "db_ok": db_ok,
            "db_error": db_error,
            "reminders": cfg,
            "challenge_reminder_last_sent": _get_app_state(db, "challenge_reminder_last_sent"),
            "weighin_reminder_last_sent": _get_app_state(db, "weighin_reminder_last_sent"),
            "stoic_quote_last_sent": _get_app_state(db, "stoic_quote_last_sent"),
            "python_version": sys.version.split()[0],
            "flask_version": importlib.metadata.version("flask"),
            "platform": platform.platform(),
            "ingress_user_id": request.headers.get(INGRESS_USER_ID_HEADER),
            "access_restricted": bool(get_allowed_user_ids()),
        }
    )


# --- Background reminder loop ---


def _challenge_reminder_tick(now, conn):
    cfg = get_reminders_config()
    if not (cfg["challenge_enabled"] and cfg["notify_service"]):
        return
    target = _parse_hhmm(cfg["challenge_time"])
    if target is None or now.time() < target:
        return
    today_iso = now.date().isoformat()
    if _get_app_state(conn, "challenge_reminder_last_sent") == today_iso:
        return  # already evaluated today
    _set_app_state(conn, "challenge_reminder_last_sent", today_iso)
    # Only nag if something is still outstanding, across every challenge that
    # is running today — a finished one shouldn't keep asking.
    outstanding = []
    for ch in _challenges(conn):
        if _challenge_finished(ch) or not _active_challenge_items(conn, ch["id"]):
            continue
        start, _ = _challenge_day_range(ch, now.date())
        if start and now.date() < start:
            continue
        if not _challenge_scheduled_on(ch, now.date(), _last_complete_day(conn, ch, now.date())):
            continue  # a rest day owes nothing
        # Judged for the day being evaluated, which is not necessarily today.
        if not _challenge_complete_on(conn, today_iso, ch["id"]):
            outstanding.append(ch["name"])
    if outstanding:
        names = ", ".join(outstanding)
        send_notification(
            f"Still to do today: {names} 💪",
            title="Goal Tracker",
        )


def _training_reminder_tick(now, conn):
    """Nudge a session that was started and then left alone.

    This is the reminder that catches the thing a fixed-time one cannot: you
    ticked four of seven and then stopped, either because you are still between
    sets or because you left and will log the rest from the sofa — and the
    second one is how an exercise ends up stamped with the time you got home.

    Quiet by construction. It needs a session you started, something still
    outstanding, and nothing logged for the configured idle period; and it
    speaks once per session, so a long rest does not produce a stream of them.
    """
    cfg = get_reminders_config()
    if not (cfg["training_enabled"] and cfg["notify_service"]):
        return
    row = _open_training(conn)
    if row is None:
        return
    sent_for = _get_app_state(conn, "training_reminder_last_session")
    if sent_for == str(row["id"]):
        return  # already said something about this one

    # Idle is measured from the last thing logged, falling back to the start —
    # a session where nothing has been ticked yet is idle from when it began.
    last = conn.execute(
        "SELECT MAX(ts) AS ts FROM workout_logs WHERE ts >= ?", (row["started_at"],)
    ).fetchone()["ts"]
    try:
        since = datetime.fromisoformat(last or row["started_at"])
    except (ValueError, TypeError):
        return
    if (now - since).total_seconds() < cfg["training_idle_minutes"] * 60:
        return

    # What is actually outstanding, so the nudge names it rather than asking a
    # vague question. A challenge not due today owes nothing.
    outstanding = []
    today_iso = now.date().isoformat()
    for ch in _challenges(conn):
        items = _active_challenge_items(conn, ch["id"])
        if _challenge_finished(ch) or not items:
            continue
        start, _ = _challenge_day_range(ch, now.date())
        if start and now.date() < start:
            continue
        if not _challenge_scheduled_on(ch, now.date(), _last_complete_day(conn, ch, now.date())):
            continue
        done = _completions_by_day(conn, [i["id"] for i in items]).get(today_iso, set())
        if len(done) and len(done) < len(items):
            # Part-done is the signal. Nothing ticked at all is a session that
            # has not started in earnest; everything ticked needs no nudge.
            outstanding.append((ch["name"], len(done), len(items)))
    if not outstanding:
        return

    _set_app_state(conn, "training_reminder_last_session", str(row["id"]))
    name, done, total = outstanding[0]
    extra = f" (+{len(outstanding) - 1} more)" if len(outstanding) > 1 else ""
    send_notification(
        f"{name} — {done} of {total} ticked{extra}. Still going, or log the rest now? ⏱",
        title="Goal Tracker",
    )


def _weighin_reminder_tick(now, conn):
    cfg = get_reminders_config()
    if not (cfg["weighin_enabled"] and cfg["notify_service"]):
        return
    daily = cfg["weighin_weekday"] == "daily"
    if not daily:
        if (
            cfg["weighin_weekday"] not in WEEKDAYS
            or WEEKDAYS.index(cfg["weighin_weekday"]) != now.weekday()
        ):
            return  # not the configured weekday — leave the guard for next week
    target = _parse_hhmm(cfg["weighin_time"])
    if target is None or now.time() < target:
        return
    today_iso = now.date().isoformat()
    if _get_app_state(conn, "weighin_reminder_last_sent") == today_iso:
        return
    _set_app_state(conn, "weighin_reminder_last_sent", today_iso)
    # Skip if they already stepped on the scale today.
    if not _weighed_in_on(conn, today_iso):
        send_notification(
            "Weigh-in — log your weight in Goal Tracker."
            if daily
            else "Weekly weigh-in — log your weight in Goal Tracker.",
            title="Goal Tracker",
        )


def _next_stoic_quote(conn):
    """Walk the list in order rather than picking at random, so a quote can't
    repeat the next morning — every one is seen before any comes round again."""
    try:
        last = int(_get_app_state(conn, "stoic_quote_last_index") or -1)
    except ValueError:
        last = -1
    idx = (last + 1) % len(STOIC_QUOTES)
    _set_app_state(conn, "stoic_quote_last_index", str(idx))
    return STOIC_QUOTES[idx]


def _stoic_quote_tick(now, conn):
    cfg = get_reminders_config()
    if not (cfg["quote_enabled"] and cfg["notify_service"]):
        return
    target = _parse_hhmm(cfg["quote_time"])
    if target is None or now.time() < target:
        return
    today_iso = now.date().isoformat()
    if _get_app_state(conn, "stoic_quote_last_sent") == today_iso:
        return
    _set_app_state(conn, "stoic_quote_last_sent", today_iso)
    text, author = _next_stoic_quote(conn)
    send_notification(f"“{text}” — {author}", title="Goal Tracker")


def _garmin_sync_tick(now, conn):
    cfg = get_garmin_config()
    if not (cfg["auto_sync"] and garmin_client.is_connected()):
        return
    last = _get_app_state(conn, "garmin_last_sync")
    if last:
        try:
            if now - datetime.fromisoformat(last) < timedelta(hours=cfg["interval_hours"]):
                return  # synced recently enough
        except ValueError:
            pass  # unparseable marker — sync now and overwrite it
    try:
        _garmin_do_sync(conn)
    except Exception:  # noqa: BLE001 - error is recorded in app_state; keep looping
        app.logger.exception("garmin sync failed")


def _background_loop():
    # SUPERVISOR_TOKEN is injected whenever the add-on runs under Home Assistant
    # (homeassistant_api: true), so its absence means local/dev mode — where
    # there's neither notify nor a reason to reach out to Garmin.
    if not SUPERVISOR_TOKEN:
        _log("SUPERVISOR_TOKEN not set; background tasks disabled (local/dev mode)")
        return
    while True:
        try:
            conn = _db_connect_standalone()
            try:
                now = datetime.now()
                _garmin_sync_tick(now, conn)
                _training_reminder_tick(now, conn)
                _challenge_reminder_tick(now, conn)
                _weighin_reminder_tick(now, conn)
                _stoic_quote_tick(now, conn)
                _prune_change_log(conn)
                conn.commit()
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 - keep the loop alive across any single failure
            app.logger.exception("background loop iteration failed")
        time.sleep(60)


# --- Shutdown + entrypoint ---


_shutdown_signal_at = None


def _handle_shutdown_signal(signum, frame):
    global _shutdown_signal_at
    _shutdown_signal_at = time.monotonic()
    _log(f"received signal {signum}, shutting down")
    sys.exit(0)


if __name__ == "__main__":
    from waitress import serve

    signal.signal(signal.SIGTERM, _handle_shutdown_signal)
    init_db()
    _log(f"starting Goal Tracker {APP_VERSION}")
    _log(_api_access_summary())
    threading.Thread(target=_background_loop, daemon=True).start()
    port = int(os.environ.get("GYM_PORT", "8099"))
    _log(f"serving on 0.0.0.0:{port} (waitress)")
    serve(app, host="0.0.0.0", port=port)
