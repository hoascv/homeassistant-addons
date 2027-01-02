import bisect
import calendar
import hmac
import html
import io
import json
import re
import os
import signal
import sqlite3
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from flask import Flask, Response, g, jsonify, render_template, request, send_file

import energidataservice
import eloverblik
import saveeye
import easee

APP_VERSION = "1.27.0"  # keep in sync with the "version" field in config.yaml

DB_PATH = os.environ.get("ELECTRICITY_DB_PATH", "/data/electricity.db")
OPTIONS_PATH = os.environ.get("ELECTRICITY_OPTIONS_PATH", "/data/options.json")

SUPERVISOR_TOKEN = os.environ.get("SUPERVISOR_TOKEN")
CORE_API = "http://supervisor/core/api"

LOCAL_TZ = ZoneInfo("Europe/Copenhagen")

# How often the background loop wakes up. Prices are cheap and public, so
# every tick asks for them; consumption goes through Eloverblik's rate limits
# and a 24h access token, so it is only actually fetched every
# CONSUMPTION_SYNC_INTERVAL_SECONDS.
BACKGROUND_TICK_SECONDS = 300
CONSUMPTION_SYNC_INTERVAL_SECONDS = 3600
# Easee's session endpoint is throttled in their own client, so it gets its own
# slow schedule rather than riding the sampling tick. Sessions are history: a
# charge that finished an hour ago is no less true for being fetched late.
EASEE_SESSIONS_SYNC_INTERVAL_SECONDS = 3600
# How far back to re-fetch each time. Comfortably past the 30-day view so a
# session that was still running at the last sync gets its final energy and
# unplug time filled in, and any gap from a restart heals on its own.
EASEE_SESSIONS_SYNC_DAYS = 35
# Easee's hourly meter readings, on the same slow schedule as the sessions for
# the same reason. Only a short window is re-fetched each tick: an hour, once
# settled, does not change, and the backfill endpoint exists for the rest.
EASEE_HOURLY_SYNC_INTERVAL_SECONDS = 3600
# Three days of overlap per tick. Easee revises recent hours as late readings
# land, and a restart that costs a day heals without anyone noticing.
EASEE_HOURLY_SYNC_DAYS = 3
# Backfill chunk. pyeasee's docstring says the range "seems to be" capped at a
# month; that is an observation, not a documented limit, so the chunk stays
# comfortably under it rather than finding the edge in production.
EASEE_HOURLY_CHUNK_DAYS = 28
# How old a charger reading may be and still be written as a current sample.
# The observations endpoint returns the *last reported* value per field, so a
# charger that fell off the network a month ago still answers — cheerfully,
# with last month's numbers. Three ticks of slack absorbs a missed poll or a
# charger that reports lazily while idle; past that the reading is not a
# reading of now, and storing it under the current timestamp would put a
# fiction in the history that nothing downstream could detect.
EASEE_OBSERVATION_MAX_AGE_SECONDS = 900
# A reading that claims no power makes no claim that can go stale dangerously:
# an idle charger that has not changed is still idle. It is kept far longer, so
# a parked car does not look like a dead poll. Past this, the charger is not
# reporting at all and the gap is the honest record.
EASEE_IDLE_OBSERVATION_MAX_AGE_SECONDS = 6 * 3600

app = Flask(__name__)


def _log(msg):
    print(f"[Electricity Tracker] {datetime.now().isoformat()} {msg}", flush=True)


def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _read_options():
    try:
        with open(OPTIONS_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


# --- Access control (per-user allowlist over the ingress user-ID header) ---
# Mirrors Gym Tracker / Coop Tracker: ingress passes the authenticated Home
# Assistant user's ID in this header, which is the only thing that can narrow
# access, since HA does not expose the user's admin/owner flag to add-ons.
INGRESS_USER_ID_HEADER = "X-Remote-User-ID"


def get_allowed_user_ids():
    raw = _read_options().get("restrict_to_user_ids", "") or ""
    return {uid.strip() for uid in raw.replace("\n", ",").replace(" ", ",").split(",") if uid.strip()}


def get_api_token():
    return (_read_options().get("api_token") or "").strip()


def _request_has_api_token():
    token = get_api_token()
    if not token:
        return False
    header = request.headers.get("Authorization", "")
    presented = header[7:].strip() if header.lower().startswith("bearer ") else ""
    if not presented:
        return False
    return hmac.compare_digest(presented.encode("utf-8"), token.encode("utf-8"))


@app.before_request
def _enforce_access():
    """Two doors into this app, and each needs its own key — see Gym Tracker's
    app.py for the full reasoning; this is the same policy."""
    if _request_has_api_token():
        return None

    user_id = request.headers.get(INGRESS_USER_ID_HEADER)
    if not user_id:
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
        return None
    if user_id in allowed:
        return None
    return Response(_access_denied_html(user_id), status=403, mimetype="text/html")


def _access_denied_html(user_id):
    shown = html.escape(user_id) if user_id else "(unknown — not opened through Home Assistant)"
    return (
        "<!doctype html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<title>Electricity Tracker — access restricted</title>"
        "<style>body{font-family:system-ui,sans-serif;background:#111;color:#eee;"
        "display:flex;min-height:100vh;margin:0;align-items:center;justify-content:center;padding:1.5rem}"
        ".card{max-width:26rem;text-align:center;line-height:1.5}"
        "code{background:#222;padding:.15rem .4rem;border-radius:5px;word-break:break-all}</style>"
        "</head><body><div class='card'><h1>⚡ Access restricted</h1>"
        "<p>This Electricity Tracker is limited to specific Home Assistant users. "
        "Your account isn't on the list.</p>"
        f"<p>Your user ID is:<br><code>{shown}</code></p>"
        "<p>Ask whoever set up the add-on to add this ID to "
        "<strong>restrict_to_user_ids</strong> on the add-on's Configuration tab.</p>"
        "</div></body></html>"
    )


# --- Options ---


def get_price_options(options):
    """Coerced, clamped tariff/tax/VAT config, with the current 2026/2027
    elafgift as the electricity_tax default. Coercion matters here beyond
    config.yaml's schema because a malformed /data/options.json (hand-edited,
    or a dev run outside Supervisor) should degrade to sane defaults rather
    than crash every price calculation.
    """

    def f(key, default):
        try:
            return float(options.get(key, default))
        except (TypeError, ValueError):
            return default

    price_area = options.get("price_area")
    if price_area not in ("DK1", "DK2"):
        price_area = "DK2"
    return {
        "price_area": price_area,
        "grid_tariff_low": f("grid_tariff_low", 0.0),
        "grid_tariff_high": f("grid_tariff_high", 0.0),
        "grid_tariff_normal": f("grid_tariff_normal", 0.0),
        "grid_tariff_low_start": options.get("grid_tariff_low_start") or "00:00",
        "grid_tariff_low_end": options.get("grid_tariff_low_end") or "06:00",
        "grid_tariff_high_start": options.get("grid_tariff_high_start") or "17:00",
        "grid_tariff_high_end": options.get("grid_tariff_high_end") or "21:00",
        "grid_tariff_high_weekdays": options.get("grid_tariff_high_weekdays") or "",
        "grid_tariff_high_months": options.get("grid_tariff_high_months") or "",
        "transmission_tariff": f("transmission_tariff", 0.0),
        # What the supplier adds to the spot price. Energi Data Service gives
        # the raw market price; a bill shows spot plus the supplier's margin,
        # so without this every figure sits a few øre per kWh under reality.
        "supplier_markup": f("supplier_markup", 0.0),
        "electricity_tax": f("electricity_tax", 0.008),
        "vat_rate": f("vat_rate", 0.25),
        # A standing charge that does not depend on consumption at all — the
        # "Transport fast" or abonnement line on a Danish bill. Kept out of the
        # per-kWh price on purpose: dividing it by consumption would make a
        # quiet day look expensive per kWh, which is true but useless as a
        # price signal. It is added to cost totals instead.
        "fixed_charge_monthly": f("fixed_charge_monthly", 0.0),
    }


def get_eloverblik_config(options):
    try:
        backfill = int(options.get("eloverblik_backfill_days", 30))
    except (TypeError, ValueError):
        backfill = 30
    return {
        "refresh_token": (options.get("eloverblik_refresh_token") or "").strip(),
        "metering_point": (options.get("eloverblik_metering_point") or "").strip(),
        "backfill_days": min(730, max(1, backfill)),
    }


def get_saveeye_config(options):
    try:
        port = int(options.get("saveeye_mqtt_port", 1883))
    except (TypeError, ValueError):
        port = 1883
    return {
        "enabled": bool(options.get("saveeye_enabled", False)),
        "mqtt_host": (options.get("saveeye_mqtt_host") or "core-mosquitto").strip(),
        "mqtt_port": port,
        "mqtt_username": (options.get("saveeye_mqtt_username") or "").strip() or None,
        "mqtt_password": options.get("saveeye_mqtt_password") or None,
        "mqtt_topic": (options.get("saveeye_mqtt_topic") or saveeye.DEFAULT_TOPIC).strip(),
        "device_serial": (options.get("saveeye_device_serial") or "").strip() or None,
    }


def get_easee_config(options):
    return {
        "enabled": bool(options.get("easee_enabled", False)),
        "username": (options.get("easee_username") or "").strip(),
        "password": options.get("easee_password") or "",
        "charger_id": (options.get("easee_charger_id") or "").strip() or None,
    }


# --- Database ---


def get_db():
    if "db" not in g:
        os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db


def close_db():
    """Close this request's connection, so the file can be replaced under it.

    Only the restore path needs this: SQLite will happily let a file be swapped
    while a handle is open, and the handle then reads a database that no longer
    exists.
    """
    db = g.pop("db", None)
    if db is not None:
        db.close()


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def _db_connect_standalone():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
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


def init_db():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS prices (
            time_dk TEXT NOT NULL,     -- Danish local wall-clock, quarter-hour start, naive ISO
            price_area TEXT NOT NULL,
            spot_price_dkk_kwh REAL NOT NULL,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (time_dk, price_area)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS consumption (
            time_utc TEXT NOT NULL,    -- UTC, hour start, ISO
            metering_point TEXT NOT NULL,
            kwh REAL NOT NULL,
            quality TEXT,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (time_utc, metering_point)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS app_state (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS saveeye_samples (
            ts_utc TEXT NOT NULL,          -- when this add-on received the telemetry, UTC ISO
            device_serial TEXT NOT NULL,
            instant_power_w REAL,
            cumulative_wh REAL,            -- the meter's own ever-increasing counter
            PRIMARY KEY (ts_utc, device_serial)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS easee_samples (
            ts_utc TEXT NOT NULL,
            charger_id TEXT NOT NULL,
            status TEXT,                   -- Easee's own chargerOpMode name, stored raw
            session_energy_kwh REAL,       -- resets at the start of each charging session
            total_power_w REAL,
            reason_for_no_current INTEGER, -- Easee's reasonForNoCurrent code, when it gave one
            -- When Easee last refreshed the reading, as distinct from when we
            -- polled it. The observations endpoint serves last known values,
            -- so for an idle charger these are hours apart, and a row that
            -- recorded only the poll time asserted a measurement at a moment
            -- nothing was measured. Nullable: rows written before 1.26.0 have
            -- no honest value and backfilling the poll time would manufacture
            -- exactly the claim this column exists to expose.
            observed_at TEXT,
            fetched_at TEXT NOT NULL,
            PRIMARY KEY (ts_utc, charger_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS easee_cloud_sessions (
            charger_id TEXT NOT NULL,
            -- When the cable went in and came out, which is NOT when charging
            -- started and stopped: a car left on a schedule reports a
            -- twelve-hour session that charged for two of them.
            connected_at TEXT NOT NULL,
            disconnected_at TEXT,          -- absent while the cable is still in
            energy_kwh REAL NOT NULL,      -- Easee's own total, the authority
            fetched_at TEXT NOT NULL,
            -- Keyed on the start so a re-fetch updates a session in place
            -- rather than accumulating a copy per sync — an ongoing session
            -- gets its end filled in by a later fetch.
            PRIMARY KEY (charger_id, connected_at)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tariff_periods (
            -- Tariffs change on a date and apply from it until the next one.
            -- Without this, every hour ever recorded is priced at whatever
            -- the settings say today: when Elektrus doubled its rates on
            -- 2027-01-01, entering the new ones silently repriced all of
            -- 2026 at them. The figures were not slightly off, they were
            -- answering a different question.
            valid_from TEXT PRIMARY KEY,   -- local date, 'YYYY-MM-DD'
            grid_tariff_low REAL,
            grid_tariff_normal REAL,
            grid_tariff_high REAL,
            grid_tariff_low_start TEXT,
            grid_tariff_low_end TEXT,
            grid_tariff_high_start TEXT,
            grid_tariff_high_end TEXT,
            grid_tariff_high_weekdays TEXT,
            grid_tariff_high_months TEXT,
            transmission_tariff REAL,
            electricity_tax REAL,
            vat_rate REAL,
            supplier_markup REAL,
            note TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS easee_hourly_energy (
            charger_id TEXT NOT NULL,
            -- The hour this energy was metered in, normalised to the top of
            -- the hour in UTC, so a row is addressable without parsing
            -- whatever form Easee returned it in.
            hour_utc TEXT NOT NULL,
            energy_kwh REAL NOT NULL,      -- Easee's own meter, per hour
            fetched_at TEXT NOT NULL,
            -- Re-fetching an hour corrects it in place. Easee revises recent
            -- hours as late readings land, and a second row for the same hour
            -- would double the day.
            PRIMARY KEY (charger_id, hour_utc)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ev_trips (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            -- Local calendar days, not instants. A trip is "the weekend we
            -- drove to Aarhus", and pinning it to a timestamp would invite a
            -- precision the keeper does not have and does not need.
            started_on TEXT NOT NULL,
            ended_on TEXT NOT NULL,
            label TEXT NOT NULL,
            -- Optional. Without it the trip still explains a spike in the
            -- chart, which is most of the point; with it the charging can be
            -- put against the distance.
            distance_km REAL,
            notes TEXT,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ev_trips ON ev_trips(started_on, ended_on)")
    _migrate_columns(conn)
    conn.commit()
    conn.close()


def _migrate_columns(conn):
    """Bring an older database up to the current schema. CREATE TABLE handles
    fresh installs; these ALTERs handle in-place upgrades."""
    easee_cols = {row[1] for row in conn.execute("PRAGMA table_info(easee_samples)")}
    if "reason_for_no_current" not in easee_cols:
        # Added in 1.6.2. Nullable with no backfill: samples taken before this
        # release genuinely have no reason recorded, and inventing 0 ("nothing
        # wrong") for them would assert something never observed.
        conn.execute("ALTER TABLE easee_samples ADD COLUMN reason_for_no_current INTEGER")
    if "observed_at" not in easee_cols:
        # Added in 1.26.0, alongside the longer window for idle readings. Left
        # NULL for older rows for the same reason as above.
        conn.execute("ALTER TABLE easee_samples ADD COLUMN observed_at TEXT")


# --- Price calculation ---


def _parse_int_set(raw):
    out = set()
    for part in (raw or "").replace(" ", "").split(","):
        if part:
            try:
                out.add(int(part))
            except ValueError:
                pass
    return out


def _time_in_window(hm, start, end):
    """Whether "HH:MM" `hm` falls in [start, end), wrapping past midnight if
    start > end (e.g. a 22:00-06:00 low-tariff night window)."""
    if not start or not end:
        return False
    if start <= end:
        return start <= hm < end
    return hm >= start or hm < end


def _grid_tariff_band(dt_local, opts):
    """Which of the up to three configured grid-tariff bands a naive local
    datetime falls into. High only applies within its time window *and* on a
    configured weekday *and* in a configured month — all three are optional
    filters (an empty list means "every day"/"every month"), which is how
    most Danish grid companies define their winter weekday peak."""
    hm = dt_local.strftime("%H:%M")
    if _time_in_window(hm, opts["grid_tariff_high_start"], opts["grid_tariff_high_end"]):
        weekdays = _parse_int_set(opts["grid_tariff_high_weekdays"])
        months = _parse_int_set(opts["grid_tariff_high_months"])
        if (not weekdays or dt_local.isoweekday() in weekdays) and (not months or dt_local.month in months):
            return "high"
    if _time_in_window(hm, opts["grid_tariff_low_start"], opts["grid_tariff_low_end"]):
        return "low"
    return "normal"


def compute_total_price(spot_dkk_kwh, dt_local, opts):
    """Full end-user price: spot + grid tariff (time-of-day banded) +
    Energinet's transmission tariff + elafgift, all subject to Danish VAT."""
    band = _grid_tariff_band(dt_local, opts)
    grid = opts[f"grid_tariff_{band}"]
    markup = opts.get("supplier_markup", 0.0)
    subtotal = spot_dkk_kwh + markup + grid + opts["transmission_tariff"] + opts["electricity_tax"]
    total = subtotal * (1 + opts["vat_rate"])
    components = {
        "spot_dkk_kwh": round(spot_dkk_kwh, 4),
        # Reported separately from spot rather than folded into it: the market
        # price is a fact and the margin is a contract, and seeing them apart is
        # what lets a bill be checked against this.
        "supplier_markup_dkk_kwh": markup,
        "grid_tariff_dkk_kwh": grid,
        "grid_tariff_band": band,
        "transmission_tariff_dkk_kwh": opts["transmission_tariff"],
        "electricity_tax_dkk_kwh": opts["electricity_tax"],
        "vat_rate": opts["vat_rate"],
    }
    return total, components


def _price_rows(conn, start_local, end_local, price_area):
    return conn.execute(
        "SELECT time_dk, spot_price_dkk_kwh FROM prices "
        "WHERE price_area = ? AND time_dk >= ? AND time_dk < ? ORDER BY time_dk",
        (price_area, start_local.replace(tzinfo=None).isoformat(), end_local.replace(tzinfo=None).isoformat()),
    ).fetchall()


# Every field a tariff period may override. Anything absent from a period
# falls through to the add-on's current settings, so a period can record just
# the one rate that changed.
# A band window, as the config and the <input type="time"> both spell it.
_HHMM = re.compile(r"([01]\d|2[0-3]):[0-5]\d")

TARIFF_FIELDS = (
    "grid_tariff_low", "grid_tariff_normal", "grid_tariff_high",
    "grid_tariff_low_start", "grid_tariff_low_end",
    "grid_tariff_high_start", "grid_tariff_high_end",
    "grid_tariff_high_weekdays", "grid_tariff_high_months",
    "transmission_tariff", "electricity_tax", "vat_rate", "supplier_markup",
)


def load_tariff_periods(conn):
    """Recorded tariff periods, oldest first.

    Deliberately not in TRACKED_TABLES: this is configuration, not
    measurement. A downstream consumer reproducing a cost needs the rates,
    but it needs them as the reference data they are, not as a change feed
    of readings.
    """
    try:
        rows = conn.execute(
            "SELECT * FROM tariff_periods ORDER BY valid_from"
        ).fetchall()
    except sqlite3.Error:
        return []
    out = []
    for row in rows:
        keys = row.keys()
        period = {"valid_from": row["valid_from"],
                  "note": row["note"] if "note" in keys else None}
        for field in TARIFF_FIELDS:
            if field in keys and row[field] is not None:
                period[field] = row[field]
        out.append(period)
    return out


def tariff_resolver(opts, periods):
    """A function from a local datetime to the options in force then.

    Before the earliest recorded period there is nothing better to go on than
    the current settings, which is exactly what the add-on did everywhere
    before periods existed. Saying "we do not know what the rate was in 2024"
    by refusing to price it would be worse than pricing it the old way.
    """
    if not periods:
        return lambda _dt: opts
    starts = [p["valid_from"] for p in periods]
    resolved = []
    for period in periods:
        merged = dict(opts)
        merged.update({k: v for k, v in period.items()
                       if k in TARIFF_FIELDS})
        resolved.append(merged)

    def at(dt_local):
        day = dt_local.date().isoformat()
        index = bisect.bisect_right(starts, day) - 1
        return resolved[index] if index >= 0 else opts

    return at


def quarter_prices_with_total(conn, start_local, end_local, price_area, opts):
    """Quarter-hourly prices in [start_local, end_local), each with the full
    end-user total — the native resolution of the day-ahead market since
    2025-10-01."""
    out = []
    # Resolved once for the whole range rather than per row: the lookup is a
    # bisect, but rebuilding the merged option dicts for every quarter-hour of
    # a year would not be.
    at = tariff_resolver(opts, load_tariff_periods(conn))
    for row in _price_rows(conn, start_local, end_local, price_area):
        dt = datetime.fromisoformat(row["time_dk"])
        total, components = compute_total_price(row["spot_price_dkk_kwh"], dt, at(dt))
        out.append({"time_dk": row["time_dk"], "total_dkk_kwh": round(total, 4), **components})
    return out


# What a charge is assumed to need when there is no history to measure. Two
# hours is a typical overnight top-up on an 11 kW charger, and it is only ever
# a fallback — the real figure comes from the sessions already logged.
DEFAULT_CHARGE_HOURS = 2.0
# Below this a "session" is a plug-in that drew almost nothing, and letting it
# into the median would drag the suggested window towards useless.
MIN_SESSION_MINUTES_FOR_TYPICAL = 20


def cheapest_window(rows, slots, now_key=None):
    """The cheapest run of `slots` consecutive quarter-hours, and what now costs.

    Answers the question the price chart cannot: the single cheapest quarter is
    no use when a charge needs eight of them in a row, and the cheapest quarter
    is very often pressed against an expensive one. A run is scored by its mean,
    which is what the charge will actually pay.

    `now_key` is the row the charge would start on if started immediately — the
    comparison is what makes the answer actionable rather than merely true.

    Returns None when there are not enough rows to hold one window: a partial
    answer here would name a window that ends after the prices do.
    """
    priced = [r for r in rows if r.get("total_dkk_kwh") is not None]
    if slots <= 0 or len(priced) < slots:
        return None

    best_start = 0
    best_total = sum(r["total_dkk_kwh"] for r in priced[:slots])
    running = best_total
    for i in range(1, len(priced) - slots + 1):
        running += priced[i + slots - 1]["total_dkk_kwh"] - priced[i - 1]["total_dkk_kwh"]
        if running < best_total:
            best_total, best_start = running, i

    window = priced[best_start:best_start + slots]
    average = best_total / slots

    # What starting now would cost, over the same length of time. None when now
    # is not in the range, or when starting now would run off the end of the
    # published prices — there is no honest comparison to make there.
    now_average = None
    if now_key:
        index = next((i for i, r in enumerate(priced) if r["time_dk"] >= now_key), None)
        if index is not None and index + slots <= len(priced):
            now_average = sum(
                r["total_dkk_kwh"] for r in priced[index:index + slots]) / slots

    return {
        "start": window[0]["time_dk"],
        # The end of the last slot, not its start: a two-hour window beginning
        # at 02:00 ends at 04:00, and reporting 03:45 would be a quarter short.
        "end": _quarter_end(window[-1]["time_dk"]),
        "slots": slots,
        "hours": round(slots / 4.0, 2),
        "average_dkk_kwh": round(average, 4),
        "cheapest_dkk_kwh": round(min(r["total_dkk_kwh"] for r in window), 4),
        "priciest_dkk_kwh": round(max(r["total_dkk_kwh"] for r in window), 4),
        "now_average_dkk_kwh": round(now_average, 4) if now_average is not None else None,
        # Positive means waiting is cheaper. Per kWh, so it scales to whatever
        # the charge turns out to be.
        "saving_dkk_kwh": (round(now_average - average, 4)
                           if now_average is not None else None),
    }


def _quarter_end(time_dk):
    return (datetime.fromisoformat(time_dk) + timedelta(minutes=15)).isoformat(
        timespec="minutes")


def typical_charge_minutes(sessions):
    """How long this household's charges actually take, as a median.

    Median rather than mean: one session left plugged in overnight after it
    finished would otherwise stretch the suggested window past anything useful.
    Short plug-ins that drew almost nothing are dropped for the same reason.
    """
    lengths = sorted(
        s["duration_minutes"] for s in sessions
        if s.get("duration_minutes") and s["duration_minutes"] >= MIN_SESSION_MINUTES_FOR_TYPICAL
    )
    if not lengths:
        return None
    return lengths[len(lengths) // 2]


def _hourly_totals(quarter_rows):
    """Quarter-hour totals averaged into hour buckets, keyed by the naive
    local hour-start ISO string — the resolution consumption is metered at."""
    buckets = {}
    for row in quarter_rows:
        hour_key = datetime.fromisoformat(row["time_dk"]).replace(minute=0, second=0, microsecond=0).isoformat()
        buckets.setdefault(hour_key, []).append(row["total_dkk_kwh"])
    return {k: sum(v) / len(v) for k, v in buckets.items()}


def _current_price_row(quarter_rows, now_local):
    now_key = now_local.replace(tzinfo=None, second=0, microsecond=0).isoformat()
    candidates = [r for r in quarter_rows if r["time_dk"] <= now_key]
    return candidates[-1] if candidates else None


def price_config_warning(opts):
    """What is missing from the tariff configuration, or None if nothing is.

    The add-on's whole claim is a *full end-user price*: spot plus the grid
    company's tariff, plus Energinet's, plus tax, plus VAT. Every one of those
    is an option, and two of them default to 0.0 because nobody can guess them
    — they depend on which grid company you are behind.

    Left at zero the arithmetic is still correct, which is exactly the problem:
    the dashboard shows a confident, precise, and badly wrong number. A charge
    priced at 0.12 kr/kWh against a real 1.20 looks like a bug in the add-on
    rather than a gap in its configuration, and there is nothing on screen to
    suggest otherwise. This is that something.
    """
    # Either option alone is a complete answer. Many Danish suppliers bill the
    # grid company's tariff and Energinet's as a single combined "transport"
    # line, in which case the whole figure belongs in transmission_tariff and
    # the grid bands stay at zero — demanding both would nag forever at anyone
    # who configured it correctly.
    configured = any(opts.get(f"grid_tariff_{band}") for band in ("low", "normal", "high")) or bool(
        opts.get("transmission_tariff")
    )
    if configured:
        return None
    return {
        "missing": ["transmission_tariff", "or the grid_tariff_* bands"],
        "detail": (
            "Prices here are spot + VAT only — no pass-through tariff is set, so your grid "
            "company's and Energinet's charges are missing. Every cost in this add-on is "
            "understated until one is set in the Configuration tab. If your bill shows them as "
            "a single combined line, put the whole figure in transmission_tariff."
        ),
    }


# --- Consumption + cost ---


def _consumption_rows(conn, start_utc, end_utc, metering_point):
    return conn.execute(
        "SELECT time_utc, kwh, quality FROM consumption "
        "WHERE metering_point = ? AND time_utc >= ? AND time_utc < ? ORDER BY time_utc",
        (metering_point, start_utc.isoformat(), end_utc.isoformat()),
    ).fetchall()


def consumption_with_cost(conn, start_utc, end_utc, metering_point, price_area, opts):
    rows = _consumption_rows(conn, start_utc, end_utc, metering_point)
    if not rows:
        return []
    local_hours = [
        datetime.fromisoformat(r["time_utc"]).astimezone(LOCAL_TZ).replace(minute=0, second=0, microsecond=0)
        for r in rows
    ]
    price_start = min(local_hours)
    price_end = max(local_hours) + timedelta(hours=1)
    hourly_totals = _hourly_totals(quarter_prices_with_total(conn, price_start, price_end, price_area, opts))

    out = []
    for row, local_hour in zip(rows, local_hours):
        hour_key = local_hour.replace(tzinfo=None).isoformat()
        price = hourly_totals.get(hour_key)
        cost = round(row["kwh"] * price, 4) if price is not None else None
        out.append(
            {
                "time_utc": row["time_utc"],
                "time_dk": hour_key,
                "kwh": row["kwh"],
                "quality": row["quality"],
                "price_dkk_kwh": round(price, 4) if price is not None else None,
                "cost_dkk": cost,
            }
        )
    return out


def combined_consumption_with_cost(
    conn, start_local, end_local, metering_point, price_area, opts, saveeye_device_serial=None
):
    """Eloverblik's measured hours, with any hour in range Eloverblik hasn't
    reported yet filled in from Saveeye's live cumulative counter, if
    configured — a same-day estimate for the 1-3 days Eloverblik typically
    lags, clearly marked `"source": "saveeye_estimate"` rather than presented
    as equivalent to a measured reading. Eloverblik always wins once it has
    the hour; nothing here ever overrides a measured row.

    `kwh`/`source` stay that single blended series (what the totals and the
    tiles are built from). Alongside them every row also carries the two
    sources unblended — `measured_kwh` (Eloverblik, None when it hasn't
    reported the hour) and `saveeye_kwh` (None when Saveeye has no estimate
    for it) — so the chart can draw them as two comparable series, including
    for the hours where both exist and only Eloverblik's shows up in `kwh`.
    """
    rows = consumption_with_cost(
        conn, start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc), metering_point, price_area, opts
    )
    for row in rows:
        row["source"] = "eloverblik"
        row["measured_kwh"] = row["kwh"]
        row["saveeye_kwh"] = None
        row["saveeye_unrecorded_min"] = 0.0

    if not saveeye_device_serial:
        return rows

    by_hour = {row["time_dk"]: row for row in rows}
    covered = set(by_hour)
    estimates = saveeye_hourly_kwh(conn, start_local, end_local, saveeye_device_serial)
    # Where the estimate is covering a window nothing recorded. Carried on the
    # row beside the figure it qualifies, so a number built partly on a gap can
    # say so rather than presenting itself as a clean measurement.
    unrecorded = saveeye_unrecorded_minutes(conn, start_local, end_local, saveeye_device_serial)
    hourly_totals = _hourly_totals(quarter_prices_with_total(conn, start_local, end_local, price_area, opts))

    for hour_key, kwh in estimates.items():
        measured_row = by_hour.get(hour_key)
        if measured_row is not None:
            # Eloverblik owns this hour, so it stays the blended value; Saveeye's
            # own number rides along as the second series instead of being dropped.
            measured_row["saveeye_kwh"] = kwh
            measured_row["saveeye_unrecorded_min"] = unrecorded.get(hour_key, 0.0)
            continue
        price = hourly_totals.get(hour_key)
        cost = round(kwh * price, 4) if price is not None else None
        time_utc = datetime.fromisoformat(hour_key).replace(tzinfo=LOCAL_TZ).astimezone(timezone.utc).isoformat()
        rows.append(
            {
                "time_utc": time_utc,
                "time_dk": hour_key,
                "kwh": kwh,
                "quality": None,
                "price_dkk_kwh": round(price, 4) if price is not None else None,
                "cost_dkk": cost,
                "source": "saveeye_estimate",
                "measured_kwh": None,
                "saveeye_kwh": kwh,
                "saveeye_unrecorded_min": unrecorded.get(hour_key, 0.0),
            }
        )

    now_local = datetime.now(LOCAL_TZ)
    current_hour_start = now_local.replace(minute=0, second=0, microsecond=0)
    current_hour_key = current_hour_start.replace(tzinfo=None).isoformat()
    if start_local <= now_local < end_local and current_hour_key not in covered and current_hour_key not in estimates:
        partial = saveeye_partial_hour_kwh(conn, current_hour_start, now_local, saveeye_device_serial)
        if partial:
            price = hourly_totals.get(current_hour_key)
            cost = round(partial["kwh"] * price, 4) if price is not None else None
            rows.append(
                {
                    "time_utc": current_hour_start.astimezone(timezone.utc).isoformat(),
                    "time_dk": current_hour_key,
                    "kwh": partial["kwh"],
                    "quality": None,
                    "price_dkk_kwh": round(price, 4) if price is not None else None,
                    "cost_dkk": cost,
                    "source": "saveeye_partial",
                    "measured_kwh": None,
                    "saveeye_kwh": partial["kwh"],
                }
            )

    rows.sort(key=lambda r: r["time_dk"])
    return rows


def fixed_charge_for_window(opts, start_local, end_local):
    """The standing charge falling inside [start_local, end_local), incl. VAT.

    Accrued per day rather than dropped whole on the 1st: a month's charge
    divided by the days in *that* month, summed over the days the window
    touches. That way "today" carries one day of it, a week carries seven, and
    a part-month carries the part that has actually elapsed — which is what
    makes a running month-to-date total comparable with a bill.

    Charged on calendar days, so February's daily rate is higher than January's.
    That mirrors how the charge is actually levied: per month, not per day.
    """
    monthly = opts.get("fixed_charge_monthly", 0.0)
    if not monthly or end_local <= start_local:
        return 0.0
    total = 0.0
    day = start_local.date()
    last = (end_local - timedelta(microseconds=1)).date()
    while day <= last:
        days_in_month = calendar.monthrange(day.year, day.month)[1]
        total += monthly / days_in_month
        day += timedelta(days=1)
    return round(total * (1 + opts["vat_rate"]), 4)


def _consumption_totals(conn, start_local, end_local, metering_point, price_area, opts, saveeye_device_serial=None):
    rows = combined_consumption_with_cost(
        conn, start_local, end_local, metering_point, price_area, opts, saveeye_device_serial
    )
    kwh = round(sum(r["kwh"] for r in rows), 3)
    costed = [r["cost_dkk"] for r in rows if r["cost_dkk"] is not None]
    cost = round(sum(costed), 2) if costed else None
    return kwh, cost


def consumption_summary(conn, now_local, metering_point, price_area, opts, saveeye_device_serial=None):
    today_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday_start = today_start - timedelta(days=1)
    week_start = today_start - timedelta(days=7)
    month_start = today_start.replace(day=1)
    tomorrow_start = today_start + timedelta(days=1)

    today_kwh, today_cost = _consumption_totals(
        conn, today_start, tomorrow_start, metering_point, price_area, opts, saveeye_device_serial
    )
    yesterday_kwh, yesterday_cost = _consumption_totals(
        conn, yesterday_start, today_start, metering_point, price_area, opts, saveeye_device_serial
    )
    week_kwh, week_cost = _consumption_totals(
        conn, week_start, tomorrow_start, metering_point, price_area, opts, saveeye_device_serial
    )
    month_kwh, month_cost = _consumption_totals(
        conn, month_start, tomorrow_start, metering_point, price_area, opts, saveeye_device_serial
    )

    # The standing charge for each window, reported alongside the energy cost
    # rather than folded into it. Both numbers are real and they answer
    # different questions: what the electricity cost, and what the bill will
    # say. Hiding the split would make a zero-consumption day look like it cost
    # money for no reason.
    windows = (
        ("today", today_start, tomorrow_start, today_cost),
        ("yesterday", yesterday_start, today_start, yesterday_cost),
        ("week", week_start, tomorrow_start, week_cost),
        ("month", month_start, tomorrow_start, month_cost),
    )
    fixed = {name: fixed_charge_for_window(opts, a, b) for name, a, b, _ in windows}
    billed = {
        name: None if cost is None else round(cost + fixed[name], 2)
        for name, _, _, cost in windows
    }

    return {
        "today_kwh": today_kwh,
        "today_cost_dkk": today_cost,
        "yesterday_kwh": yesterday_kwh,
        "yesterday_cost_dkk": yesterday_cost,
        "week_kwh": week_kwh,
        "week_cost_dkk": week_cost,
        "month_kwh": month_kwh,
        "month_cost_dkk": month_cost,
        # Standing charge accrued in each window, and energy + standing charge
        # together — what the bill actually comes to.
        "today_fixed_dkk": fixed["today"],
        "yesterday_fixed_dkk": fixed["yesterday"],
        "week_fixed_dkk": fixed["week"],
        "month_fixed_dkk": fixed["month"],
        "today_billed_dkk": billed["today"],
        "yesterday_billed_dkk": billed["yesterday"],
        "week_billed_dkk": billed["week"],
        "month_billed_dkk": billed["month"],
        "has_fixed_charge": bool(opts.get("fixed_charge_monthly", 0.0)),
    }


# --- Sync: Energi Data Service (prices) ---


def sync_prices(conn, options, now_local=None):
    now_local = now_local or datetime.now(LOCAL_TZ)
    opts = get_price_options(options)
    # From yesterday (covers a gap left by a restart) through two days ahead
    # (today, tomorrow once published, and headroom) — the API simply returns
    # whatever of that window actually exists.
    start = now_local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    end = start + timedelta(days=4)
    try:
        rows = energidataservice.fetch_day_ahead_prices(
            opts["price_area"], start.strftime("%Y-%m-%dT%H:%M"), end.strftime("%Y-%m-%dT%H:%M")
        )
    except energidataservice.EnergiDataServiceError as exc:
        _log(f"price sync failed: {exc}")
        return
    ts = _now_iso()
    conn.executemany(
        "INSERT INTO prices (time_dk, price_area, spot_price_dkk_kwh, fetched_at) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(time_dk, price_area) DO UPDATE SET "
        "spot_price_dkk_kwh = excluded.spot_price_dkk_kwh, fetched_at = excluded.fetched_at",
        [(r["time_dk"], opts["price_area"], r["price_dkk_kwh"], ts) for r in rows],
    )
    _set_app_state(conn, "last_price_sync", ts)
    conn.commit()
    _log(f"price sync: {len(rows)} rows for {opts['price_area']}")


# --- Sync: Eloverblik (consumption) ---

_eloverblik_token_cache = {"refresh_token": None, "access_token": None, "expires_at": 0.0}


def _get_eloverblik_access_token(refresh_token, timeout=15):
    cache = _eloverblik_token_cache
    now = time.time()
    if cache["refresh_token"] == refresh_token and cache["access_token"] and now < cache["expires_at"]:
        return cache["access_token"]
    token = eloverblik.get_access_token(refresh_token, timeout=timeout)
    # Documented validity is 24h; refreshed a little early to stay safe.
    cache.update(refresh_token=refresh_token, access_token=token, expires_at=now + 23 * 3600)
    return token


def sync_consumption(conn, options, today_local=None):
    cfg = get_eloverblik_config(options)
    if not cfg["refresh_token"] or not cfg["metering_point"]:
        return
    today_local = today_local or date.today()
    date_from = today_local - timedelta(days=cfg["backfill_days"])
    date_to = today_local + timedelta(days=1)
    try:
        token = _get_eloverblik_access_token(cfg["refresh_token"])
        rows = eloverblik.get_hourly_consumption(token, cfg["metering_point"], date_from, date_to)
    except eloverblik.EloverblikError as exc:
        _log(f"consumption sync failed: {exc}")
        return
    ts = _now_iso()
    conn.executemany(
        "INSERT INTO consumption (time_utc, metering_point, kwh, quality, fetched_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(time_utc, metering_point) DO UPDATE SET "
        "kwh = excluded.kwh, quality = excluded.quality, fetched_at = excluded.fetched_at",
        [(r["time_utc"], cfg["metering_point"], r["kwh"], r.get("quality"), ts) for r in rows],
    )
    _set_app_state(conn, "last_consumption_sync", ts)
    conn.commit()
    _log(f"consumption sync: {len(rows)} rows")


# --- Saveeye (live MQTT telemetry, optional) ---

_saveeye_lock = threading.Lock()
_saveeye_latest = {"payload": None, "received_at": None}
_saveeye_status = {"connected": False, "detail": None}
_saveeye_client = None


def _handle_saveeye_telemetry(parsed):
    """Runs on the MQTT client's own thread — just records the latest
    reading. Persisting to SQLite happens on the background loop's thread
    instead, since sqlite3 connections are not safe to share across threads."""
    with _saveeye_lock:
        _saveeye_latest["payload"] = parsed
        _saveeye_latest["received_at"] = _now_iso()


def _handle_saveeye_status(connected, detail):
    with _saveeye_lock:
        _saveeye_status["connected"] = connected
        _saveeye_status["detail"] = detail
    _log(f"Saveeye MQTT: {detail}")


def get_saveeye_latest():
    with _saveeye_lock:
        payload = dict(_saveeye_latest["payload"]) if _saveeye_latest["payload"] else None
        return payload, _saveeye_latest["received_at"]


def get_saveeye_status():
    with _saveeye_lock:
        return dict(_saveeye_status)


def resolve_saveeye_device_serial(conn, configured_serial):
    """The device serial to query saveeye_samples with.

    `saveeye_device_serial` is deliberately left empty in the common
    single-Base-reader case, which is fine for *receiving* telemetry (the
    MQTT client accepts any device on the topic) but every read path below
    needs an actual string to filter the table by. Falls back to whichever
    device most recently sent telemetry — in memory if the add-on has seen a
    message since it started, otherwise the most recent row already in
    storage — so an empty config doesn't silently mean "match nothing",
    which is what happened before this existed.
    """
    if configured_serial:
        return configured_serial
    payload, _ = get_saveeye_latest()
    if payload and payload.get("device_serial"):
        return payload["device_serial"]
    row = conn.execute("SELECT device_serial FROM saveeye_samples ORDER BY ts_utc DESC LIMIT 1").fetchone()
    return row["device_serial"] if row else None


def start_saveeye_client(options):
    """Starts the background MQTT subscriber if saveeye_enabled. A no-op
    (returns None) otherwise — callers should treat that as "not configured",
    not as an error."""
    global _saveeye_client
    cfg = get_saveeye_config(options)
    if not cfg["enabled"]:
        return None
    _saveeye_client = saveeye.SaveeyeClient(
        host=cfg["mqtt_host"],
        port=cfg["mqtt_port"],
        topic=cfg["mqtt_topic"],
        on_telemetry=_handle_saveeye_telemetry,
        on_status=_handle_saveeye_status,
        username=cfg["mqtt_username"],
        password=cfg["mqtt_password"],
        device_serial=cfg["device_serial"],
    )
    _saveeye_client.start()
    _log(f"Saveeye MQTT client starting: {cfg['mqtt_host']}:{cfg['mqtt_port']} topic={cfg['mqtt_topic']}")
    return _saveeye_client


def _persist_saveeye_sample(conn):
    """Once per background-loop tick, if a newer telemetry reading has
    arrived than the last one written, appends it to saveeye_samples.

    5-minute granularity (the tick interval) is deliberately coarse: this
    data only needs to bracket hour boundaries closely enough to interpolate
    a hourly consumption estimate from, not to plot a smooth live power
    curve — that part reads straight from the in-memory latest reading.
    """
    payload, received_at = get_saveeye_latest()
    if not payload or payload.get("cumulative_wh") is None:
        return
    device_serial = payload["device_serial"]
    last = conn.execute(
        "SELECT ts_utc FROM saveeye_samples WHERE device_serial = ? ORDER BY ts_utc DESC LIMIT 1",
        (device_serial,),
    ).fetchone()
    ts = received_at or _now_iso()
    if last and last["ts_utc"] >= ts:
        return
    conn.execute(
        "INSERT OR REPLACE INTO saveeye_samples (ts_utc, device_serial, instant_power_w, cumulative_wh) "
        "VALUES (?, ?, ?, ?)",
        (ts, device_serial, payload.get("instant_power_w"), payload["cumulative_wh"]),
    )
    conn.commit()


def _interp_series(samples, target_ts):
    """Linear interpolation of `samples` (sorted ascending (epoch_seconds,
    value) pairs) at `target_ts`. Returns None rather than extrapolating
    when `target_ts` falls outside the sampled range — an hour not actually
    bracketed by real readings gets no estimate, not a guessed one."""
    if len(samples) < 2 or target_ts < samples[0][0] or target_ts > samples[-1][0]:
        return None
    for (t0, v0), (t1, v1) in zip(samples, samples[1:]):
        if t0 <= target_ts <= t1:
            if t1 == t0:
                return v0
            frac = (target_ts - t0) / (t1 - t0)
            return v0 + frac * (v1 - v0)
    return None


# The most any domestic supply could deliver between two polls, used to bound
# how much of a post-reset counter value can be believed. 25 kW is generous for
# a house; anything above what that allows is a counter doing something other
# than resetting to zero, and is not counted rather than guessed at.
MAX_PLAUSIBLE_KW = 25.0

# The floor a whole house cannot go below while its meter is running. A fridge
# and the standby draw of a lived-in home is 50-150 W; nothing occupied sits
# under this for an hour.
#
# It is used backwards, as a test of the *counter* rather than of the house.
# After a reset, the first reading is credited as the energy consumed since the
# reset — and if that reading divided by the silence before it implies a draw
# below this floor, the counter cannot have been running for the whole silence.
# It was down, and the consumption in that window was recorded by nothing and
# is not recoverable. Observed: 29 August 2026, 38 Wh credited across 65
# minutes — 35 W, in a house whose baseline is six times that.
MIN_PLAUSIBLE_STANDBY_W = 60.0

# Below this a gap is not worth mentioning even when it is unaccounted: five
# minutes of a house at 500 W is 42 Wh, which is nothing against a daily total,
# and a warning that fires on it is one you stop reading.
UNRECORDED_GAP_FLOOR_MIN = 10.0


def _is_counter_reset(previous_value, value):
    """Whether a backward step is the counter restarting, or just jitter.

    A reset restarts near zero, so it falls much further than where it lands:
    71,123 -> 9 dropped 71,114 to reach 9. A meter correction of 1,000 -> 900
    fell 100 to reach 900, and reading that as a reset would invent 900 Wh of
    consumption that never happened. Jitter is left to the existing guards,
    which decline to report rather than report something made up.
    """
    return value < previous_value - value


def _counter_segments(samples):
    """Split a counter series at each reset.

    Saveeye's cumulative counter is not a lifetime total: it resets to zero
    every few days. Observed in a real database — 71,123 Wh to 9 Wh, three
    times in eleven days.

    Differencing straight across that reset gives a large negative number, so
    the old code discarded the hour containing it. Safe, but it silently lost
    an hour of consumption per reset — about 120 hours a year at this device's
    rate. Splitting into runs that only ever increase means each side of a
    reset can be measured on its own and added up.
    """
    segments = []
    current = []
    for sample in samples:
        if current and _is_counter_reset(current[-1][1], sample[1]):
            segments.append(current)
            current = []
        current.append(sample)
    if current:
        segments.append(current)
    return segments


def _segment_energy(segment, window_start, window_end, is_first, previous_end_ts):
    """Watt-hours a single monotonic run contributes to [window_start, window_end).

    A run that *begins* inside the window follows a reset, so its first reading
    is energy consumed since that reset — counted, but only up to what the gap
    could physically have delivered, so a counter that wrapped to a large value
    rather than resetting to zero is not read as a huge burst of consumption.
    """
    total = 0.0
    counted = False

    lo = max(window_start, segment[0][0])
    hi = min(window_end, segment[-1][0])
    if hi > lo and len(segment) >= 2:
        v_lo = _interp_series(segment, lo)
        v_hi = _interp_series(segment, hi)
        if v_lo is not None and v_hi is not None and v_hi >= v_lo:
            total += v_hi - v_lo
            counted = True

    if not is_first and window_start <= segment[0][0] < window_end:
        gap_hours = max(0.0, (segment[0][0] - previous_end_ts) / 3600.0)
        total += min(max(0.0, segment[0][1]), MAX_PLAUSIBLE_KW * 1000.0 * gap_hours)
        counted = True

    return total, counted


def saveeye_hourly_kwh(conn, start_local, end_local, device_serial):
    """Same-day-ish hourly consumption for [start_local, end_local), derived
    from Saveeye's cumulative energy counter by interpolating its value at
    each hour boundary and taking the difference. Only hours actually
    bracketed by real samples on both sides get an estimate; a gap (add-on
    just started, broker down for a while) is simply missing from the
    result, not filled in with a guess. Returns {naive local hour ISO: kwh}.
    """
    if not device_serial:
        return {}
    query_start = (start_local - timedelta(hours=1)).astimezone(timezone.utc).isoformat()
    query_end = (end_local + timedelta(hours=1)).astimezone(timezone.utc).isoformat()
    rows = conn.execute(
        "SELECT ts_utc, cumulative_wh FROM saveeye_samples "
        "WHERE device_serial = ? AND ts_utc >= ? AND ts_utc <= ? ORDER BY ts_utc",
        (device_serial, query_start, query_end),
    ).fetchall()
    samples = [
        (datetime.fromisoformat(r["ts_utc"]).timestamp(), r["cumulative_wh"])
        for r in rows
        if r["cumulative_wh"] is not None
    ]
    if len(samples) < 2:
        return {}

    segments = _counter_segments(samples)
    out = {}
    hour = start_local.replace(minute=0, second=0, microsecond=0)
    while hour < end_local:
        boundary_start = hour.astimezone(timezone.utc).timestamp()
        boundary_end = (hour + timedelta(hours=1)).astimezone(timezone.utc).timestamp()
        # Unchanged from before: an hour not bracketed by real readings on both
        # sides gets no estimate rather than an extrapolated one.
        if boundary_start < samples[0][0] or boundary_end > samples[-1][0]:
            hour += timedelta(hours=1)
            continue

        total = 0.0
        counted = False
        for index, segment in enumerate(segments):
            previous_end = segments[index - 1][-1][0] if index else segment[0][0]
            energy, seen = _segment_energy(segment, boundary_start, boundary_end, index == 0, previous_end)
            total += energy
            counted = counted or seen
        if counted:
            out[hour.replace(tzinfo=None).isoformat()] = round(total / 1000.0, 4)
        hour += timedelta(hours=1)
    return out


def saveeye_unrecorded_minutes(conn, start_local, end_local, device_serial):
    """Minutes per hour the Saveeye estimate is covering without a record.

    Every hour bracketed by samples gets an estimate, which is why a day can
    read as fully covered and still be short: a counter reset with the device
    silent across it leaves the estimate crediting only what the counter had
    accumulated by its first reading back. The consumption before that was
    recorded by nothing.

    This finds those windows, so a figure built partly on one can say so
    instead of presenting itself as a clean measurement. It reports the gap,
    not a guess at the missing energy — the missing energy is exactly the thing
    nobody knows.

    Deliberately silent about resets the device counted straight through: a
    nine-minute silence that comes back holding 886 Wh is paid for, and warning
    about it would train the reader to ignore the warning that matters.
    Returns {naive local hour ISO: minutes}, hours with none omitted.
    """
    if not device_serial:
        return {}
    query_start = (start_local - timedelta(hours=1)).astimezone(timezone.utc).isoformat()
    query_end = (end_local + timedelta(hours=1)).astimezone(timezone.utc).isoformat()
    rows = conn.execute(
        "SELECT ts_utc, cumulative_wh FROM saveeye_samples "
        "WHERE device_serial = ? AND ts_utc >= ? AND ts_utc <= ? ORDER BY ts_utc",
        (device_serial, query_start, query_end),
    ).fetchall()
    samples = [
        (datetime.fromisoformat(r["ts_utc"]).timestamp(), r["cumulative_wh"])
        for r in rows
        if r["cumulative_wh"] is not None
    ]
    if len(samples) < 2:
        return {}

    segments = _counter_segments(samples)
    unrecorded = []
    for index, segment in enumerate(segments):
        if index == 0:
            continue
        gap_start = segments[index - 1][-1][0]
        gap_end = segment[0][0]
        gap_hours = (gap_end - gap_start) / 3600.0
        if gap_hours * 60.0 < UNRECORDED_GAP_FLOOR_MIN:
            continue
        credited_w = max(0.0, segment[0][1]) / gap_hours if gap_hours else 0.0
        if credited_w >= MIN_PLAUSIBLE_STANDBY_W:
            continue  # the counter ran through it; the energy is accounted for
        unrecorded.append((gap_start, gap_end))

    if not unrecorded:
        return {}

    out = {}
    hour = start_local.replace(minute=0, second=0, microsecond=0)
    while hour < end_local:
        hour_start = hour.astimezone(timezone.utc).timestamp()
        hour_end = (hour + timedelta(hours=1)).astimezone(timezone.utc).timestamp()
        overlap = sum(
            max(0.0, min(hour_end, gap_end) - max(hour_start, gap_start))
            for gap_start, gap_end in unrecorded
        )
        if overlap > 0:
            out[hour.replace(tzinfo=None).isoformat()] = round(overlap / 60.0, 1)
        hour += timedelta(hours=1)
    return out


def saveeye_partial_hour_kwh(conn, hour_start_local, now_local, device_serial):
    """Energy so far in the current, still-open hour — the counterpart to
    saveeye_hourly_kwh for an hour that hasn't finished yet.

    saveeye_hourly_kwh only ever fills a *completed* hour (samples bracket
    both ends), which means a freshly-connected Saveeye shows nothing at all
    for "today" until after the current hour ends — technically honest, but
    not what anyone watching a live power reading expects. This uses the
    earliest sample at-or-after the hour started as the baseline instead of
    interpolating backward past it, so a mid-hour connection undercounts
    that hour rather than guessing at energy used before it existed —
    `"partial": True` says so explicitly.
    """
    if not device_serial:
        return None
    rows = conn.execute(
        "SELECT ts_utc, cumulative_wh FROM saveeye_samples "
        "WHERE device_serial = ? AND ts_utc >= ? AND ts_utc <= ? ORDER BY ts_utc",
        (device_serial, hour_start_local.astimezone(timezone.utc).isoformat(), now_local.astimezone(timezone.utc).isoformat()),
    ).fetchall()
    usable = [
        (datetime.fromisoformat(r["ts_utc"]).timestamp(), r["cumulative_wh"])
        for r in rows
        if r["cumulative_wh"] is not None
    ]
    if len(usable) < 2:
        return None

    # Sum each monotonic run rather than differencing end to end: the counter
    # resets to zero every few days, and a reset mid-hour used to abandon the
    # whole hour rather than accounting for both sides of it.
    watt_hours = 0.0
    for index, segment in enumerate(_counter_segments(usable)):
        watt_hours += segment[-1][1] - segment[0][1]
        if index:
            previous_end = _counter_segments(usable)[index - 1][-1][0]
            gap_hours = max(0.0, (segment[0][0] - previous_end) / 3600.0)
            watt_hours += min(max(0.0, segment[0][1]), MAX_PLAUSIBLE_KW * 1000.0 * gap_hours)
    if watt_hours < 0:
        return None
    return {"kwh": round(watt_hours / 1000.0, 4), "partial": True}


# --- Easee (EV charger, optional, read-only) ---

_easee_token_cache = {
    "username": None,
    "access_token": None,
    "refresh_token": None,
    "expires_at": 0.0,
    "charger_id": None,
}


def _get_easee_access_token(username, password, timeout=15):
    cache = _easee_token_cache
    now = time.time()
    if cache["username"] == username and cache["access_token"] and now < cache["expires_at"]:
        return cache["access_token"]
    if cache["username"] == username and cache["refresh_token"]:
        try:
            token = easee.refresh_token(cache["access_token"], cache["refresh_token"], timeout=timeout)
            cache.update(username=username, **token)
            return token["access_token"]
        except easee.EaseeError:
            pass  # refresh token no longer valid — fall through to a fresh login
    token = easee.login(username, password, timeout=timeout)
    cache.update(username=username, **token)
    return token["access_token"]


def _resolve_easee_charger_id(access_token, configured_charger_id):
    if configured_charger_id:
        return configured_charger_id
    if _easee_token_cache["charger_id"]:
        return _easee_token_cache["charger_id"]
    chargers = easee.get_chargers(access_token)
    if not chargers:
        return None
    charger_id = chargers[0]["id"]
    _easee_token_cache["charger_id"] = charger_id
    return charger_id


def sync_easee(conn, options, now=None):
    """One poll of the charger's live state.

    Since 2026-09-01 this runs on Easee's observations endpoint, which reports
    each field's last known value rather than a snapshot of now. A reading has
    to prove it is current before it is stored: see
    EASEE_OBSERVATION_MAX_AGE_SECONDS.
    """
    cfg = get_easee_config(options)
    if not cfg["enabled"] or not cfg["username"] or not cfg["password"]:
        return
    now = now or datetime.now(timezone.utc)
    try:
        access_token = _get_easee_access_token(cfg["username"], cfg["password"])
        charger_id = _resolve_easee_charger_id(access_token, cfg["charger_id"])
        if not charger_id:
            _log("Easee sync: no chargers found on this account")
            return
        state = easee.get_charger_state(access_token, charger_id)
    except easee.EaseeError as exc:
        _log(f"Easee sync failed: {exc}")
        return
    observed_at = _parse_easee_stamp(state.get("observed_at"))
    if observed_at is None:
        _log("Easee sync: reading carries no timestamp, so its age cannot be "
             "judged; not stored")
        return
    # Two different risks, and one window cannot serve both. A stale reading
    # that claims power invents energy: believe a frozen "7 kW" for an hour and
    # the add-on records 7 kWh that never flowed, so it must be fresh or
    # discarded. A stale reading that claims nothing asserts nothing — the
    # observations endpoint returns last known values, so a charger sitting
    # idle simply stops restating itself, and discarding those left the
    # dashboard reporting a dead poll for a car that was merely parked.
    idle = not state["total_power_w"] and easee.effective_status(
        state["status"], state["total_power_w"],
        state.get("reason_for_no_current")) != "CHARGING"
    limit = (EASEE_IDLE_OBSERVATION_MAX_AGE_SECONDS if idle
             else EASEE_OBSERVATION_MAX_AGE_SECONDS)
    age = (now - observed_at).total_seconds()
    if age > limit:
        # Not an error and not worth a line every five minutes; the charger is
        # simply not talking to Easee. The gap in the samples is the honest
        # record of that, and the dashboard reports the silence from
        # last_easee_sync.
        _set_app_state(conn, "last_easee_stale_reading", observed_at.isoformat())
        conn.commit()
        return

    ts = _now_iso()
    conn.execute(
        "INSERT OR REPLACE INTO easee_samples "
        "(ts_utc, charger_id, status, session_energy_kwh, total_power_w, "
        "reason_for_no_current, observed_at, fetched_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (
            ts,
            charger_id,
            state["status"],
            state["session_energy_kwh"],
            state["total_power_w"],
            state.get("reason_for_no_current"),
            # The stamp Easee gave, not the one we made up. For an idle
            # charger accepted under the six-hour window these differ by
            # hours, and without this the row would claim a measurement that
            # was never taken, with nothing able to contradict it.
            observed_at.isoformat(),
            ts,
        ),
    )
    _set_app_state(conn, "last_easee_sync", ts)
    conn.commit()
    effective = easee.effective_status(state["status"], state["total_power_w"], state.get("reason_for_no_current"))
    reason = easee.describe_reason(state.get("reason_for_no_current"))
    _log(
        f"Easee sync: {effective}"
        + (f" ({state['status']}: {reason})" if effective != state["status"] else "")
        + f", {state['session_energy_kwh']} kWh this session"
    )


def sync_easee_cloud_sessions(conn, options, now=None, force=False):
    """Easee's own record of every session, fetched on a slow schedule.

    The polled samples cannot see the whole of a charge. A session is
    reconstructed from five-minute polls, so whatever was delivered between the
    last poll and the cable coming out is never observed — always missing,
    never over-counting, bounded by the poll interval times the charge rate.
    Easee knows the real total; this asks for it.

    Rows are replaced rather than appended, so a session still running at one
    sync gets its end and final energy from the next.
    """
    cfg = get_easee_config(options)
    if not cfg["enabled"] or not cfg["username"] or not cfg["password"]:
        return

    now = now or datetime.now(timezone.utc)
    if not force:
        last = _get_app_state(conn, "last_easee_sessions_sync")
        if last:
            try:
                elapsed = (now - datetime.fromisoformat(last)).total_seconds()
            except ValueError:
                elapsed = None
            if elapsed is not None and 0 <= elapsed < EASEE_SESSIONS_SYNC_INTERVAL_SECONDS:
                return

    try:
        access_token = _get_easee_access_token(cfg["username"], cfg["password"])
        charger_id = _resolve_easee_charger_id(access_token, cfg["charger_id"])
        if not charger_id:
            return
        sessions = easee.get_sessions(
            access_token, charger_id, now - timedelta(days=EASEE_SESSIONS_SYNC_DAYS), now
        )
    except easee.EaseeError as exc:
        _log(f"Easee session history sync failed: {exc}")
        return

    # From the same clock the throttle above reads, not _now_iso(). Mixing the
    # two makes the interval meaningless the moment `now` is anything but the
    # wall clock — which is every test, and any backfill.
    stamp = now.isoformat(timespec="seconds")
    for session in sessions:
        conn.execute(
            "INSERT OR REPLACE INTO easee_cloud_sessions "
            "(charger_id, connected_at, disconnected_at, energy_kwh, fetched_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (charger_id, session["connected_at"], session["disconnected_at"],
             session["energy_kwh"], stamp),
        )
    _set_app_state(conn, "last_easee_sessions_sync", stamp)
    conn.commit()
    _log(f"Easee session history: {len(sessions)} sessions in the last "
         f"{EASEE_SESSIONS_SYNC_DAYS} days")


def _store_hourly_usage(conn, charger_id, rows, stamp):
    """Write Easee's hourly readings, keyed on the top of the hour in UTC.

    Normalising the key here rather than storing Easee's own string means a
    re-fetch corrects an hour in place however they happened to format it that
    day, and the costing side can look an hour up without parsing anything.
    """
    stored = 0
    for row in rows:
        hour = _parse_easee_stamp(row["from"])
        if hour is None:
            continue
        key = hour.astimezone(timezone.utc).replace(
            minute=0, second=0, microsecond=0).isoformat()
        conn.execute(
            "INSERT OR REPLACE INTO easee_hourly_energy "
            "(charger_id, hour_utc, energy_kwh, fetched_at) VALUES (?, ?, ?, ?)",
            (charger_id, key, row["energy_kwh"], stamp),
        )
        stored += 1
    return stored


def sync_easee_hourly(conn, options, now=None, force=False):
    """Easee's hourly meter readings for the last few days.

    The third source, and the one that survives the other two failing. The
    polled sampler gives a charge its shape and stops the moment the add-on
    cannot reach the charger; the session endpoint gives a total with no shape
    at all. This gives shape after the fact, which is the only way a gap in the
    polled history can ever be costed properly rather than averaged over.
    """
    cfg = get_easee_config(options)
    if not cfg["enabled"] or not cfg["username"] or not cfg["password"]:
        return

    now = now or datetime.now(timezone.utc)
    if not force:
        last = _get_app_state(conn, "last_easee_hourly_sync")
        if last:
            try:
                elapsed = (now - datetime.fromisoformat(last)).total_seconds()
            except ValueError:
                elapsed = None
            if elapsed is not None and 0 <= elapsed < EASEE_HOURLY_SYNC_INTERVAL_SECONDS:
                return

    try:
        access_token = _get_easee_access_token(cfg["username"], cfg["password"])
        charger_id = _resolve_easee_charger_id(access_token, cfg["charger_id"])
        if not charger_id:
            return
        rows = easee.get_hourly_usage(
            access_token, charger_id, now - timedelta(days=EASEE_HOURLY_SYNC_DAYS), now
        )
    except easee.EaseeError as exc:
        _log(f"Easee hourly sync failed: {exc}")
        return

    stamp = now.isoformat(timespec="seconds")
    stored = _store_hourly_usage(conn, charger_id, rows, stamp)
    _set_app_state(conn, "last_easee_hourly_sync", stamp)
    conn.commit()
    _log(f"Easee hourly energy: {stored} hours in the last {EASEE_HOURLY_SYNC_DAYS} days")


def backfill_easee_hourly(conn, options, start, end, now=None):
    """Fetch hourly readings across an arbitrary past range, in chunks.

    Separate from the tick because it is a one-off repair, not upkeep: it exists
    to fill a stretch where the polled sampler was down, and asking for four
    months on the sampling schedule would be rude to an endpoint whose limits
    Easee does not document. Returns a summary rather than raising, so a
    partial fill reports what it got instead of losing it.
    """
    cfg = get_easee_config(options)
    if not cfg["enabled"] or not cfg["username"] or not cfg["password"]:
        return {"error": "Easee is not configured", "hours": 0, "chunks": 0}

    now = now or datetime.now(timezone.utc)
    stamp = now.isoformat(timespec="seconds")
    try:
        access_token = _get_easee_access_token(cfg["username"], cfg["password"])
        charger_id = _resolve_easee_charger_id(access_token, cfg["charger_id"])
        if not charger_id:
            return {"error": "no charger found on this account", "hours": 0, "chunks": 0}
    except easee.EaseeError as exc:
        return {"error": str(exc), "hours": 0, "chunks": 0}

    hours = 0
    chunks = 0
    cursor = start
    while cursor < end:
        chunk_end = min(cursor + timedelta(days=EASEE_HOURLY_CHUNK_DAYS), end)
        try:
            rows = easee.get_hourly_usage(access_token, charger_id, cursor, chunk_end)
        except easee.EaseeError as exc:
            # Keep what the earlier chunks got. A four-month fill that dies in
            # its last week should not throw away the first three months.
            conn.commit()
            _log(f"Easee hourly backfill stopped at {cursor.isoformat()}: {exc}")
            return {"error": str(exc), "hours": hours, "chunks": chunks,
                    "stopped_at": cursor.isoformat()}
        hours += _store_hourly_usage(conn, charger_id, rows, stamp)
        chunks += 1
        cursor = chunk_end

    conn.commit()
    _log(f"Easee hourly backfill: {hours} hours across {chunks} chunks "
         f"({start.date()} to {end.date()})")
    return {"hours": hours, "chunks": chunks, "charger_id": charger_id,
            "from": start.isoformat(), "to": end.isoformat()}


def hourly_energy_map(conn, charger_id, start, end):
    """Hourly readings covering [start, end), keyed by the hour's UTC isoformat.

    One dict for a whole reconcile pass rather than a query per session: the
    history endpoint costs thirty days of sessions at once, and the hours they
    need overlap heavily.
    """
    lo = start.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    hi = end.astimezone(timezone.utc)
    rows = conn.execute(
        "SELECT hour_utc, energy_kwh FROM easee_hourly_energy "
        "WHERE charger_id = ? AND hour_utc >= ? AND hour_utc < ?",
        (charger_id, lo.isoformat(), hi.isoformat()),
    ).fetchall()
    return {row["hour_utc"]: row["energy_kwh"] for row in rows}


def cloud_sessions(conn, charger_id, days=30, now_local=None):
    """Stored Easee sessions overlapping the window, oldest first."""
    now_local = now_local or datetime.now(LOCAL_TZ)
    window_start = (now_local - timedelta(days=days)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    # A day of lead-in, matching easee_sessions: a session that began just
    # before the window can still have finished inside it.
    query_start = (window_start - timedelta(days=1)).astimezone(timezone.utc)
    rows = conn.execute(
        "SELECT connected_at, disconnected_at, energy_kwh FROM easee_cloud_sessions "
        "WHERE charger_id = ? ORDER BY connected_at",
        (charger_id,),
    ).fetchall()

    out = []
    for row in rows:
        started = _parse_easee_stamp(row["connected_at"])
        if started is None or started < query_start:
            continue
        out.append({
            "connected_at": row["connected_at"],
            "disconnected_at": row["disconnected_at"],
            "energy_kwh": row["energy_kwh"],
            "_start": started,
            "_end": _parse_easee_stamp(row["disconnected_at"]),
        })
    return out


def _parse_easee_stamp(value):
    """Easee's timestamps, as an aware UTC datetime, or None.

    Their API has been seen returning both a 'Z' suffix and a bare naive
    stamp; fromisoformat rejects the first on older Pythons and reads the
    second as local time. Normalising here keeps that in one place.
    """
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# A DISCONNECTED sample means no car is attached, so whatever session was
# running is over. OFFLINE is deliberately not in here: it means the charger is
# unreachable, which says nothing about whether the cable is still in.
SESSION_ENDING_STATUSES = frozenset({"DISCONNECTED"})


def _split_sessions(rows):
    """Chronological samples cut into individual charging sessions.

    Two things end a session, and both are needed:

    - The counter decreasing, which is Easee resetting `sessionEnergy` for a
      new session.
    - A DISCONNECTED sample, which is the car being unplugged. Without this the
      counter simply holds its final value after a charge ends, no decrease
      ever arrives, and the "current session" grows for as long as the sample
      window is deep — reporting a start time that recedes further into the
      past every day while describing a charge that finished on Tuesday.
    """
    sessions = []
    current = []
    for row in rows:
        if row["status"] in SESSION_ENDING_STATUSES:
            if current:
                sessions.append(current)
                current = []
            continue
        if current:
            previous = current[-1]["session_energy_kwh"]
            energy = row["session_energy_kwh"]
            if previous is None or energy is None or energy < previous - 0.01:
                sessions.append(current)
                current = []
        current.append(row)
    if current:
        sessions.append(current)
    return sessions


def _price_session(conn, opts, price_area, session_rows, start_observed):
    """Energy and cost for one session's run of samples.

    Shared by the live card and the history, so a session cannot be costed one
    way on the dashboard and another way in the list underneath it.

    Cost is attributed by multiplying each poll-to-poll energy delta by the
    price at the later sample's hour — the same mechanism a spot meter reading
    would use, just applied to one appliance's session rather than the whole
    house. The subtlety is what the *first* sample of a session means, because
    deltas alone never price it:

    - If a session boundary was observed just before it, the session began in
      that gap and its energy belongs here — priced at that first sample's
      hour, the only hour it can have happened in.
    - If no boundary was observed, this run is simply where our samples start.
      The charger may have been going long before the add-on was installed,
      restarted, or before the window begins. That energy was consumed at
      prices nobody recorded, so it is left out and `cost_is_partial` says so,
      rather than the cost silently describing less energy than
      `session_energy_kwh` claims — which reads on screen as an implausibly
      cheap charge.
    """
    start_local = datetime.fromisoformat(session_rows[0]["ts_utc"]).astimezone(LOCAL_TZ).replace(
        minute=0, second=0, microsecond=0
    )
    end_local = datetime.fromisoformat(session_rows[-1]["ts_utc"]).astimezone(LOCAL_TZ).replace(
        minute=0, second=0, microsecond=0
    ) + timedelta(hours=1)
    hourly_totals = _hourly_totals(quarter_prices_with_total(conn, start_local, end_local, price_area, opts))

    def _price_at(ts_utc):
        hour_key = (
            datetime.fromisoformat(ts_utc)
            .astimezone(LOCAL_TZ)
            .replace(minute=0, second=0, microsecond=0, tzinfo=None)
            .isoformat()
        )
        return hourly_totals.get(hour_key)

    cost = 0.0
    covered_kwh = 0.0
    cost_known = True

    per_day = {}
    baseline_kwh = session_rows[0]["session_energy_kwh"]
    if start_observed and baseline_kwh:
        price = _price_at(session_rows[0]["ts_utc"])
        _bucket_day(per_day, datetime.fromisoformat(session_rows[0]["ts_utc"]),
                    baseline_kwh, baseline_kwh * price if price is not None else None)
        if price is None:
            cost_known = False
        else:
            cost += baseline_kwh * price
            covered_kwh += baseline_kwh

    for prev, cur in zip(session_rows, session_rows[1:]):
        if prev["session_energy_kwh"] is None or cur["session_energy_kwh"] is None:
            continue
        delta = cur["session_energy_kwh"] - prev["session_energy_kwh"]
        if delta <= 0:
            continue
        price = _price_at(cur["ts_utc"])
        _bucket_day(per_day, datetime.fromisoformat(cur["ts_utc"]), delta,
                    delta * price if price is not None else None)
        if price is None:
            cost_known = False
            continue
        cost += delta * price
        covered_kwh += delta

    session_energy = session_rows[-1]["session_energy_kwh"]
    # Nothing priced at all (a lone sample, say) is not "0 kr" — it is not
    # known, and 0.00 on screen would be a claim we cannot make.
    if covered_kwh <= 0:
        cost_dkk = 0.0 if not session_energy else None
    else:
        cost_dkk = round(cost, 2) if cost_known else None

    return {
        "session_energy_kwh": session_energy,
        "session_cost_dkk": cost_dkk,
        "cost_covers_kwh": round(covered_kwh, 3),
        "cost_is_partial": bool(session_energy and covered_kwh + 0.01 < session_energy),
        # Measured, not assumed: each figure is a real poll-to-poll delta,
        # filed under the day it was measured in. A charge that runs past
        # midnight is split where it actually crossed.
        "daily": _rounded_days(per_day),
        "daily_is_estimated": False,
    }


def _trim_session(session_rows):
    """A session's samples cut down to the stretch where energy actually moved,
    plus whether any movement was seen at all.

    Easee's counter holds its final value indefinitely after a charge, and a
    car can sit plugged in for days without drawing anything. Left untrimmed a
    "session" therefore runs from the moment the cable went in until the moment
    it came out — reporting a 4-hour charge as lasting 159 hours, which is not
    a charging session by any reading.

    The span kept is from the sample *before* the first increase (the baseline
    the cost is measured from) to the sample *at* the last increase. Trailing
    idle is not part of the charge, and neither is the waiting beforehand.

    Deliberately not a split: `session_energy_kwh` is a cumulative counter, so
    cutting a paused-then-resumed charge in two would make the second half
    report the whole session's energy as its own.
    """
    increases = [
        i for i in range(1, len(session_rows))
        if (session_rows[i]["session_energy_kwh"] or 0) > (session_rows[i - 1]["session_energy_kwh"] or 0)
    ]
    if not increases:
        # The counter never moved while we were watching. Whatever it reads is
        # a value we found, not a charge we observed.
        return session_rows, False
    return session_rows[increases[0] - 1 : increases[-1] + 1], True


# Below this, a claimed power is small enough that a poll's worth of it could
# plausibly round away in the counter. Above it, energy must visibly move.
STALE_READING_MIN_KWH = 0.1


def _stale_reading(rows):
    """Whether the newest sample is a frozen reading rather than a live one.

    Easee's cloud serves a charger's last known state when it cannot reach it,
    with no indication that it is doing so. Observed in the wild: `CHARGING` at
    10.64 kW for 158 hours straight with `sessionEnergy` unchanged at 26.510 —
    which, had it been real, would have been 1,677 kWh through one car.

    Neither earlier check catches it. The power is far above the pause
    threshold, and the add-on is polling perfectly happily, so the reading is
    fresh by every measure except the one that matters.

    The invariant that does catch it is physical: **if power is flowing, energy
    must accumulate**. A charger drawing 10.6 kW adds about 0.9 kWh every
    five-minute poll. So walk back over samples whose counter has not moved,
    work out how much energy the claimed power should have delivered in that
    span, and if it is more than a rounding error the charger is not doing what
    it says. Scaling by the claimed power rather than using a fixed time window
    is what keeps a genuine trickle charge from being called stale.
    """
    if not rows:
        return None
    newest = rows[-1]
    power_w = newest["total_power_w"]
    energy = newest["session_energy_kwh"]
    if not power_w or power_w < easee.CHARGING_POWER_THRESHOLD_W or energy is None:
        return None

    oldest_same = newest
    for row in reversed(rows[:-1]):
        if row["session_energy_kwh"] is None or abs(row["session_energy_kwh"] - energy) > 0.0001:
            break
        oldest_same = row
    if oldest_same is newest:
        return None

    seconds = (
        datetime.fromisoformat(newest["ts_utc"]) - datetime.fromisoformat(oldest_same["ts_utc"])
    ).total_seconds()
    expected_kwh = power_w / 1000.0 * (seconds / 3600.0)
    if expected_kwh <= STALE_READING_MIN_KWH:
        return None
    return {
        "since": oldest_same["ts_utc"],
        "hours": round(seconds / 3600.0, 1),
        "claimed_kw": round(power_w / 1000.0, 2),
        "expected_kwh": round(expected_kwh, 1),
    }


def easee_current_session(conn, opts, price_area, charger_id):
    """The current (or most recent) charging session's energy and cost, plus
    what the charger is doing right now.

    Those are two different questions and are answered from two different
    places. Status and power come from the newest sample, because "now" is
    now. Energy and cost come from the most recent session that actually drew
    something — so unplugging the car leaves the card showing what that charge
    cost, rather than blanking to a zero-energy segment.

    Cost is attributed by multiplying each poll-to-poll energy delta by the
    price at the later sample's hour — the same mechanism a spot meter reading
    would use, just applied to one appliance's session rather than the whole
    house. The subtlety is what the *first* sample of a session means, because
    deltas alone never price it:

    - If a session boundary was observed just before it, the session began in
      that gap and its energy belongs here — priced at that first sample's
      hour, the only hour it can have happened in.
    - If no boundary was observed, this run is simply where our samples start.
      The charger may have been going long before the add-on was installed,
      restarted, or before the window begins. That energy was consumed at
      prices nobody recorded, so it is left out and `cost_is_partial` says so,
      rather than the cost silently describing less energy than
      `session_energy_kwh` claims — which reads on screen as an implausibly
      cheap charge.
    """
    rows = conn.execute(
        "SELECT ts_utc, session_energy_kwh, total_power_w, status, reason_for_no_current FROM easee_samples "
        "WHERE charger_id = ? ORDER BY ts_utc DESC LIMIT 500",
        (charger_id,),
    ).fetchall()
    if not rows:
        return None
    rows = list(reversed(rows))  # chronological
    newest = rows[-1]

    sessions = _split_sessions(rows)
    # The most recent session that drew anything. A car sitting plugged in at
    # 0 kWh has not started a charge, and showing it would throw away the one
    # that just finished.
    session_rows = None
    fallback = None
    for candidate in reversed(sessions):
        trimmed, charging_seen = _trim_session(candidate)
        if charging_seen:
            session_rows = trimmed
            break
        if fallback is None and candidate[-1]["session_energy_kwh"]:
            # A counter reading with no movement behind it. Worth showing if
            # nothing better exists, since it is still Easee's own session
            # figure, but never in preference to a charge we saw happen.
            fallback = candidate
    if session_rows is None:
        session_rows = fallback or (sessions[-1] if sessions else [newest])

    # The session's start was observed if something closed a session before it,
    # rather than the sample window simply beginning mid-charge.
    start_observed = rows.index(session_rows[0]) > 0

    priced = _price_session(conn, opts, price_area, session_rows, start_observed)
    session_energy = priced["session_energy_kwh"]
    cost_dkk = priced["session_cost_dkk"]
    covered_kwh = priced["cost_covers_kwh"]

    raw_status = newest["status"]
    reason_code = newest["reason_for_no_current"] if "reason_for_no_current" in newest.keys() else None
    status = easee.effective_status(raw_status, newest["total_power_w"], reason_code)
    # A frozen reading outranks everything else: reporting CHARGING from numbers
    # that have not moved in days is worse than admitting we do not know.
    stale = _stale_reading(rows)
    if stale:
        status = "STALE"

    return {
        # What the charger is doing, which is not always what it says: Easee
        # holds chargerOpMode at CHARGING through a pause. See effective_status.
        "status": status,
        "raw_status": raw_status,
        "reason": easee.describe_reason(reason_code),
        "charging": status == "CHARGING",
        # Set when the charger's own numbers have stopped moving while still
        # claiming power — see _stale_reading.
        "stale_reading": stale,
        "session_energy_kwh": session_energy,
        "total_power_w": newest["total_power_w"],
        "session_cost_dkk": cost_dkk,
        "session_started_at": session_rows[0]["ts_utc"],
        "session_ended_at": None if session_rows[-1] is newest else session_rows[-1]["ts_utc"],
        "session_start_observed": start_observed,
        # What the cost figure actually accounts for, so the two numbers on
        # screen can be compared instead of silently disagreeing.
        "cost_covers_kwh": covered_kwh,
        "cost_is_partial": priced["cost_is_partial"],
        # When this reading was taken — a status is only as current as the
        # poll behind it, and a failed sync writes no row at all.
        "measured_at": newest["ts_utc"],
    }


def correct_current_session(conn, opts, price_area, charger_id, session, now_local=None):
    """Give the live card the same energy the history shows for that session.

    Without this the two disagree on one screen — the card reporting 20.06 kWh
    from the polls while the list underneath it reports Easee's 20.58 for the
    same charge. Reconciling behind only the history endpoint was not enough,
    because the card is a different endpoint reading the same event.

    **Only once the charge has finished.** While one is running, Easee's record
    is fetched hourly and is therefore behind the live counter; correcting from
    it would make the number on screen jump backwards between refreshes, which
    is worse than being a few hundred watt-hours low for an hour.

    Routed through the same `_reconcile_one` the history uses, rather than
    repeating the arithmetic here — two copies of this rule would eventually
    disagree, which is the bug being fixed.
    """
    if not session or session.get("session_ended_at") is None:
        return session

    cloud = cloud_sessions(conn, charger_id, days=7, now_local=now_local)
    if not cloud:
        return session

    as_sampled = {
        "started_at": session["session_started_at"],
        "ended_at": session["session_ended_at"],
        "energy_kwh": session["session_energy_kwh"],
        "cost_dkk": session["session_cost_dkk"],
        "cost_covers_kwh": session["cost_covers_kwh"],
        "cost_is_partial": session["cost_is_partial"],
    }
    now_utc = (now_local or datetime.now(LOCAL_TZ)).astimezone(timezone.utc)
    matches = [
        entry for entry in cloud
        if _overlaps(as_sampled, entry["_start"], entry["_end"] or now_utc)
    ]
    if len(matches) != 1:
        # No record yet, or one plug-in covering several charges. Same rule as
        # the history: say nothing rather than guess.
        return session

    start_local = datetime.fromisoformat(as_sampled["started_at"]).astimezone(LOCAL_TZ)
    end_local = datetime.fromisoformat(as_sampled["ended_at"]).astimezone(LOCAL_TZ)
    price_at = _hour_pricer(conn, opts, price_area,
                            start_local - timedelta(hours=1), end_local + timedelta(hours=2))
    merged = _reconcile_one(as_sampled, matches[0], price_at)
    return {
        **session,
        "session_energy_kwh": merged["energy_kwh"],
        "session_cost_dkk": merged["cost_dkk"],
        "cost_covers_kwh": merged["cost_covers_kwh"],
        "cost_is_partial": merged["cost_is_partial"],
        "energy_source": merged["energy_source"],
    }


def easee_sessions(conn, opts, price_area, charger_id, days=30, now_local=None):
    """Every charging session that ended (or is running) within `days`, newest
    first, each costed the same way the live card costs the current one.

    The query reaches a day further back than asked for, and sessions are then
    filtered by when they *ended*. Without that lead-in the oldest session in
    range would begin at the first row of the result and so look like one whose
    start was never observed — reported as partially costed purely because of
    where the window happened to be cut.
    """
    now_local = now_local or datetime.now(LOCAL_TZ)
    window_start = (now_local - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
    query_start = (window_start - timedelta(days=1)).astimezone(timezone.utc).isoformat()

    rows = conn.execute(
        "SELECT ts_utc, session_energy_kwh, total_power_w, status, reason_for_no_current FROM easee_samples "
        "WHERE charger_id = ? AND ts_utc >= ? ORDER BY ts_utc",
        (charger_id, query_start),
    ).fetchall()
    if not rows:
        return []

    out = []
    for index, raw_rows in _split_sessions_with_index(rows):
        if not raw_rows[-1]["session_energy_kwh"]:
            continue  # plugged in but never drew anything: not a charge
        session_rows, charging_seen = _trim_session(raw_rows)
        if not charging_seen:
            # The counter never moved across this whole run — a value left over
            # from a charge that happened before the samples begin. Listing it
            # would put a session in the history that nothing here ever saw.
            continue
        index += raw_rows.index(session_rows[0])
        energy = session_rows[-1]["session_energy_kwh"]
        ended_local = datetime.fromisoformat(session_rows[-1]["ts_utc"]).astimezone(LOCAL_TZ)
        if ended_local < window_start:
            continue

        start_observed = index > 0
        priced = _price_session(conn, opts, price_area, session_rows, start_observed)
        started_local = datetime.fromisoformat(session_rows[0]["ts_utc"]).astimezone(LOCAL_TZ)
        minutes = round((ended_local - started_local).total_seconds() / 60)
        covered = priced["cost_covers_kwh"]
        cost = priced["session_cost_dkk"]
        out.append(
            {
                "started_at": session_rows[0]["ts_utc"],
                "ended_at": session_rows[-1]["ts_utc"],
                "day": started_local.date().isoformat(),
                "energy_kwh": round(energy, 3),
                "cost_dkk": cost,
                # Against what the cost actually covers, not the full session —
                # otherwise a partially observed charge reports a rate it never
                # paid, which is the same trap the cost figure itself fell into.
                "avg_dkk_kwh": round(cost / covered, 4) if cost is not None and covered else None,
                "duration_minutes": minutes,
                "cost_covers_kwh": covered,
                "cost_is_partial": priced["cost_is_partial"],
                "ongoing": session_rows[-1] is rows[-1],
                "daily": priced["daily"],
                "daily_is_estimated": priced["daily_is_estimated"],
            }
        )
    out.reverse()
    return out


def _split_sessions_with_index(rows):
    """`_split_sessions`, but each session paired with its first row's index —
    which is what says whether anything preceded it, and therefore whether its
    start was observed rather than merely being where the samples begin."""
    positions = {id(row): i for i, row in enumerate(rows)}
    return [(positions[id(session[0])], session) for session in _split_sessions(rows)]


def _hour_pricer(conn, opts, price_area, start_local, end_local):
    """A callable giving the all-in price for the hour an instant falls in.

    Built once per request over the whole window rather than queried per hour:
    the reconciliation asks about scattered hours across thirty days, and one
    query beats several hundred.
    """
    hourly_totals = _hourly_totals(
        quarter_prices_with_total(conn, start_local, end_local, price_area, opts))

    def price_at(when):
        if when is None:
            return None
        key = (when.astimezone(LOCAL_TZ)
               .replace(minute=0, second=0, microsecond=0, tzinfo=None).isoformat())
        return hourly_totals.get(key)

    return price_at


def easee_sessions_reconciled(conn, opts, price_area, charger_id, days=30, now_local=None):
    """Charging history with Easee's own totals folded into the polled ones.

    The seam between the two lives here so that everything downstream — the
    daily chart, the monthly roll-up, the totals — sees one list of sessions
    and cannot disagree with the list printed underneath it.
    """
    now_local = now_local or datetime.now(LOCAL_TZ)
    sampled = easee_sessions(conn, opts, price_area, charger_id, days=days,
                             now_local=now_local)
    cloud = cloud_sessions(conn, charger_id, days=days, now_local=now_local)
    if not cloud:
        # Nothing fetched yet (or the option was only just turned on). The
        # polled history is what there is, and it is better than an empty page.
        return [{**session, "energy_source": "polled"} for session in sampled]

    window_start = (now_local - timedelta(days=days + 1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    price_at = _hour_pricer(conn, opts, price_area, window_start,
                            now_local + timedelta(hours=1))
    # One lookup for the whole window. Only sessions the polls never saw
    # consult it, but which those are is not known until the reconcile runs.
    hourly = hourly_energy_map(conn, charger_id, window_start,
                               now_local + timedelta(hours=1))
    return reconcile_sessions(sampled, cloud, price_at, LOCAL_TZ,
                              now_utc=now_local.astimezone(timezone.utc),
                              hourly=hourly)


def reconcile_sessions(sampled, cloud, price_at_hour, local_tz, now_utc=None, hourly=None):
    """The polled sessions corrected against Easee's own record.

    Two sources, each right about something different:

    - **Energy** is Easee's. The polled figure is the counter as of the last
      poll that saw it rising, so anything delivered between that poll and the
      cable coming out is missing — always low, never high, bounded by the poll
      interval times the charge rate.
    - **Timing** is the polls'. Easee reports `carConnected`/`carDisconnected`,
      which is plug-in to unplug: a car left on an overnight schedule reports
      twelve hours, of which it charged for two. The polled window is the one
      that actually describes charging, so it is kept wherever it exists.

    A session Easee knows about and the polls never saw at all — the add-on was
    down, or restarted mid-charge — is emitted from Easee's record alone, with
    its energy spread evenly across the plug-in span for costing and flagged so
    the screen can say the cost is an estimate rather than a measurement.

    Deliberately conservative where the two disagree in shape: if several
    polled sessions fall inside one plug-in, the polled ones are left exactly
    as they are. Attributing one cloud total across them would either
    double-count the energy or invent a split of it, and neither is better than
    saying nothing.
    """
    now_utc = now_utc or datetime.now(timezone.utc)
    remaining = list(sampled)
    out = []
    # Hours already spent on an earlier session, so two plug-ins sharing an
    # hour cannot both bill it. `cloud` arrives oldest first, so the session
    # that was running when the hour began is the one that claims it.
    claimed_hours = set()

    for entry in cloud:
        start = entry["_start"]
        end = entry["_end"] or now_utc
        matches = [
            session for session in remaining
            if _overlaps(session, start, end)
        ]
        if len(matches) == 1:
            out.append(_reconcile_one(matches[0], entry, price_at_hour))
            remaining.remove(matches[0])
        elif matches:
            # More than one polled session inside a single plug-in. Leave them
            # untouched rather than guess how the cloud total divides.
            for session in matches:
                out.append({**session, "energy_source": "polled"})
                remaining.remove(session)
        else:
            out.append(_session_from_cloud(entry, price_at_hour, local_tz, now_utc,
                                           hourly=hourly, claimed=claimed_hours))

    # Polled sessions with no cloud counterpart. Not an error: the hourly
    # session sync may simply not have run since the charge finished, and
    # dropping them would make a charge vanish for up to an hour.
    for session in remaining:
        out.append({**session, "energy_source": "polled"})

    out.sort(key=lambda session: session["started_at"], reverse=True)
    return out


def _overlaps(session, start, end):
    """Does a polled session's charging window fall within a plug-in span?

    A minute of slack at each end: the polls that bracket a charge sit up to
    one interval outside the plug-in moment, and an exact comparison would miss
    the match that matters most — the one at the boundary.
    """
    try:
        session_start = datetime.fromisoformat(session["started_at"])
        session_end = datetime.fromisoformat(session["ended_at"])
    except (ValueError, KeyError):
        return False
    slack = timedelta(minutes=10)
    return session_start >= start - slack and session_end <= end + slack


def _daily_plus(days, additions):
    """A day split with more per-day energy folded into it, oldest first."""
    if not days:
        return None
    out = {d["day"]: dict(d) for d in days}
    for add in additions:
        cur = out.setdefault(add["day"], {"day": add["day"], "kwh": 0.0, "cost": 0.0})
        cur["kwh"] = round(cur["kwh"] + add["kwh"], 3)
        if add["cost"] is None or cur["cost"] is None:
            cur["cost"] = None
        else:
            cur["cost"] = round(cur["cost"] + add["cost"], 2)
    return [out[key] for key in sorted(out)]


def _daily_with_tail(session, missing, tail_cost):
    """Energy the polls missed, all on the day the polls stopped.

    The fallback for when the tail cannot be spread: no unplug time, or an
    unplug at or before the last poll. It inherits `_reconcile_one`'s older
    premise that the missing energy belongs to the closing hour, which is
    sound only when the polls ran to within a tick of the unplug — but with
    no end time there is nothing better to reason from.
    """
    days = session.get("daily")
    if not days:
        return None
    end_day = (datetime.fromisoformat(session["ended_at"])
               .astimezone(LOCAL_TZ).date().isoformat())
    return _daily_plus(days, [{"day": end_day, "kwh": missing, "cost": tail_cost}])


def _reconcile_one(session, entry, price_at_hour):
    """One polled session, given Easee's energy total for it."""
    cloud_energy = entry["energy_kwh"]
    polled_energy = session["energy_kwh"] or 0.0
    missing = round(cloud_energy - polled_energy, 3)

    merged = {**session, "energy_kwh": round(cloud_energy, 3),
              "energy_source": "easee", "polled_energy_kwh": session["energy_kwh"]}
    if missing <= 0.01:
        # Easee agrees with the polls, or reports slightly less (a rounding
        # difference). Nothing to add, and nothing to explain on screen.
        merged["energy_kwh"] = round(max(cloud_energy, polled_energy), 3)
        return _recost(merged, session["cost_dkk"], session["cost_covers_kwh"])

    # Energy inferred rather than metered, so the split stops claiming to be
    # measured — whatever it is worth, it is no longer a reading.
    merged["daily_is_estimated"] = True

    # The missing energy was delivered between the last poll and the unplug.
    # That is a span, not an instant, and treating it as one hour was wrong in
    # the only case where `missing` is ever large: the polls stopping partway
    # through a charge. Then the closing hour is simply where the record ends,
    # not where the current flowed — an overnight charge polled to 23:00 and
    # unplugged at 11:33 had eleven hours of charging after the last sample,
    # and billing all of it at the 23:00 rate, on the 30th, is wrong twice
    # over.
    #
    # So the tail is spread across the span it actually covers and priced hour
    # by hour, which is what a cloud-only session already does with energy
    # nothing watched. Evenly, because nothing here knows the shape — the
    # honest admission is `daily_is_estimated`, set above, not a pretence of
    # precision about where in those eleven hours the energy went.
    tail_start = datetime.fromisoformat(session["ended_at"])
    tail_end = entry.get("_end")
    per_day = {}
    tail_cost = tail_covered = None
    if tail_end is not None and tail_end > tail_start:
        tail_cost, tail_covered = _spread_cost(
            tail_start, tail_end, missing, price_at_hour, per_day=per_day)

    if not per_day:
        # No unplug time, or an unplug no later than the last poll. Fall back
        # to the closing hour, which is all there is to go on.
        price = price_at_hour(tail_start)
        if price is None or session["cost_dkk"] is None:
            merged["daily"] = _daily_with_tail(session, missing, None)
            return _recost(merged, session["cost_dkk"], session["cost_covers_kwh"])
        merged["daily"] = _daily_with_tail(session, missing, missing * price)
        return _recost(
            merged,
            round(session["cost_dkk"] + missing * price, 2),
            round((session["cost_covers_kwh"] or 0.0) + missing, 3),
        )

    merged["daily"] = _daily_plus(session.get("daily"), _rounded_days(per_day))
    if tail_cost is None or session["cost_dkk"] is None:
        # Some or all of the tail's hours had no price. The energy is still
        # counted; the cost stays where it was and `_recost` marks it partial.
        return _recost(merged, session["cost_dkk"], session["cost_covers_kwh"])
    return _recost(
        merged,
        round(session["cost_dkk"] + tail_cost, 2),
        round((session["cost_covers_kwh"] or 0.0) + tail_covered, 3),
    )


def _recost(session, cost, covered):
    """Re-derive the figures that depend on energy, cost and coverage together.

    Kept in one place because they have to agree: an average rate computed
    against energy the cost does not cover reports a price that was never paid,
    which is the trap the cost figure itself already fell into once.
    """
    energy = session["energy_kwh"]
    session["cost_dkk"] = cost
    session["cost_covers_kwh"] = covered
    session["cost_is_partial"] = bool(energy and (covered or 0.0) + 0.01 < energy)
    session["avg_dkk_kwh"] = (
        round(cost / covered, 4) if cost is not None and covered else None
    )
    return session


def _session_from_cloud(entry, price_at_hour, local_tz, now_utc, hourly=None, claimed=None):
    """A session Easee recorded that the polls never saw.

    Its span is plug-in to unplug rather than a charging window, so the
    duration is not comparable with a polled session's.

    The cost depends on what is known about the shape. With Easee's hourly
    meter readings the shape is known after the fact and the cost is measured,
    hour by hour, which is the whole reason that source exists. Without them
    the energy is spread evenly across the span — what you would assume
    knowing nothing — and flagged as an assumption, because a twelve-hour
    plug-in that charged for two prices the other ten hours at a rate the car
    never drew.
    """
    start = entry["_start"]
    end = entry["_end"] or now_utc
    started_local = start.astimezone(local_tz)
    energy = entry["energy_kwh"]
    per_day = {}
    metered = _cost_from_hourly(start, end, price_at_hour, hourly,
                                claimed if claimed is not None else set(),
                                per_day=per_day)
    if metered is None:
        per_day = {}
        cost, covered = _spread_cost(start, end, energy, price_at_hour,
                                     per_day=per_day)
        metered_kwh = None
    else:
        cost, covered, metered_kwh = metered

    session = {
        "started_at": start.isoformat(),
        "ended_at": end.isoformat(),
        "day": started_local.date().isoformat(),
        "energy_kwh": round(energy, 3),
        "cost_dkk": cost,
        "avg_dkk_kwh": None,
        "duration_minutes": round((end - start).total_seconds() / 60),
        "cost_covers_kwh": covered,
        "cost_is_partial": False,
        "ongoing": entry["_end"] is None,
        "energy_source": "easee",
        "polled_energy_kwh": None,
        # Two separate warnings, and they are not the same thing: the cost was
        # assumed rather than measured, and the span is how long the cable was
        # in rather than how long it charged.
        "cost_is_estimated": metered is None,
        "span_is_plugged_in": True,
        # What Easee's own meter recorded inside the span, when it could be
        # asked. Kept beside the session total rather than replacing it: the
        # total is the authority on how much was delivered, and a gap between
        # the two is worth seeing rather than hiding.
        "metered_kwh": metered_kwh,
        # Where the energy actually fell, day by day. A charge is one row in
        # the history — it is one charge — but the chart underneath is a chart
        # of days, and an overnight plug-in belongs to both of them.
        "daily": _rounded_days(per_day),
        # True where that split is measured rather than assumed, which is the
        # same question as whether the cost is.
        "daily_is_estimated": metered is None,
    }
    return _recost(session, cost, covered)


def _cost_from_hourly(start, end, price_at_hour, hourly, claimed, per_day=None):
    """Cost of a span from Easee's hourly meter, or None if it cannot be.

    Returns `(cost, covered_kwh, metered_kwh)`. An hour with a reading but no
    price contributes to metered and not to covered, so `_recost` reports the
    cost as partial rather than as cheap — the same refusal to guess that
    `_spread_cost` makes.

    None means there is nothing measured to go on: no hourly rows at all in
    the span, or every one of them already claimed by an earlier session. The
    caller falls back to spreading, and says so.
    """
    if not hourly:
        return None
    cursor = start.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    limit = end.astimezone(timezone.utc)
    cost = 0.0
    covered = 0.0
    metered = 0.0
    while cursor < limit:
        key = cursor.isoformat()
        kwh = hourly.get(key)
        if kwh and key not in claimed:
            claimed.add(key)
            metered += kwh
            price = price_at_hour(cursor)
            _bucket_day(per_day, cursor, kwh, kwh * price if price is not None else None)
            if price is not None:
                cost += kwh * price
                covered += kwh
        cursor += timedelta(hours=1)
    if metered <= 0:
        return None
    return (round(cost, 2) if covered else None, round(covered, 3), round(metered, 3))


def _spread_cost(start, end, energy, price_at_hour, per_day=None):
    """Cost of `energy` spread evenly over [start, end) at each hour's price.

    Returns (cost, covered_kwh), and refuses to guess: an hour with no price
    contributes no cost and no coverage, so a span that is only half priced
    reports as partial rather than as cheap.

    `per_day`, if given, is filled with the local calendar day each hour's
    share fell on. Even spread is a poor guess at *when* the energy flowed,
    but it is a far better one than the alternative, which is to call the
    whole charge the start day's — an overnight plug-in delivering most of
    its energy after midnight would otherwise leave the next day reading
    zero.
    """
    total_seconds = (end - start).total_seconds()
    if total_seconds <= 0 or not energy:
        return None, 0.0

    cost = 0.0
    covered = 0.0
    cursor = start
    while cursor < end:
        hour_end = min((cursor + timedelta(hours=1)).replace(
            minute=0, second=0, microsecond=0), end)
        if hour_end <= cursor:
            break
        share = energy * ((hour_end - cursor).total_seconds() / total_seconds)
        price = price_at_hour(cursor)
        _bucket_day(per_day, cursor, share, share * price if price is not None else None)
        if price is not None:
            cost += share * price
            covered += share
        cursor = hour_end

    if covered <= 0:
        return None, 0.0
    return round(cost, 2), round(covered, 3)


def _bucket_day(per_day, when_utc, kwh, cost):
    """Add an hour's energy and cost to the local calendar day it fell on.

    Local, not UTC: a chart of days is read against the clock on the wall,
    and in winter an hour from 23:00 UTC already belongs to tomorrow here.
    """
    if per_day is None or not kwh:
        return
    key = when_utc.astimezone(LOCAL_TZ).date().isoformat()
    entry = per_day.setdefault(key, {"day": key, "kwh": 0.0, "cost": 0.0,
                                     "cost_known": True})
    entry["kwh"] += kwh
    if cost is None:
        entry["cost_known"] = False
    else:
        entry["cost"] += cost


def _rounded_days(per_day):
    """The day buckets as a list, oldest first, or None if there are none."""
    if not per_day:
        return None
    return [
        {"day": d["day"], "kwh": round(d["kwh"], 3),
         "cost": round(d["cost"], 2) if d["cost_known"] else None}
        for d in sorted(per_day.values(), key=lambda d: d["day"])
    ]


def trips_with_charging(trips, sessions):
    """Each trip with the charging that happened during it.

    **What this counts is charging within the trip's dates, not the energy the
    trip consumed.** They are not the same thing and the difference is not
    small: you arrive home empty and plug in that evening, so the charge that
    paid for the last 200 km falls on the day you got back. Ending a trip on
    the day you plugged in rather than the day you arrived is what makes the
    figure mean what you want it to — and that is a decision only the keeper
    can make, so the app does not guess it.

    `kwh_per_100km` inherits the same caveat and is offered because it is the
    number an EV owner actually compares between trips, not because it is a
    measurement of consumption.
    """
    out = []
    for trip in trips:
        during = [
            session for session in sessions
            if trip["started_on"] <= session["day"] <= trip["ended_on"]
        ]
        energy = round(sum(session["energy_kwh"] or 0 for session in during), 2)
        # One unpriced session makes the whole total unknown rather than low —
        # the same rule the monthly roll-up uses, for the same reason: a
        # partial figure sitting next to complete ones invites comparison.
        costs = [session["cost_dkk"] for session in during]
        cost = round(sum(costs), 2) if costs and all(c is not None for c in costs) else None
        distance = trip.get("distance_km")
        out.append({
            **trip,
            "sessions": len(during),
            "energy_kwh": energy,
            "cost_dkk": cost,
            "kwh_per_100km": (round(energy / distance * 100, 1)
                              if distance and energy else None),
            "dkk_per_100km": (round(cost / distance * 100, 2)
                              if distance and cost is not None else None),
        })
    return out


def trip_days(trips):
    """Every calendar day any trip covers, for marking the chart."""
    days = {}
    for trip in trips:
        start = _parse_day(trip["started_on"])
        end = _parse_day(trip["ended_on"])
        if start is None or end is None:
            continue
        current = start
        while current <= end:
            days.setdefault(current.isoformat(), trip["label"])
            current += timedelta(days=1)
    return days


def _parse_day(value):
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


def easee_charging_totals(sessions):
    """Roll a list of sessions up into the figures the history card shows.

    Sessions whose cost is partial contribute their energy but are counted
    separately, so a total that is missing some of its cost says so rather than
    reporting a suspiciously cheap month.
    """
    energy = round(sum(s["energy_kwh"] for s in sessions), 2)
    costed = [s for s in sessions if s["cost_dkk"] is not None]
    cost = round(sum(s["cost_dkk"] for s in costed), 2) if costed else None
    covered = round(sum(s["cost_covers_kwh"] for s in costed), 3)
    partial = [s for s in sessions if s["cost_is_partial"] or s["cost_dkk"] is None]
    return {
        "sessions": len(sessions),
        "energy_kwh": energy,
        "cost_dkk": cost,
        "avg_dkk_kwh": round(cost / covered, 4) if cost is not None and covered else None,
        "partial_sessions": len(partial),
        "longest_minutes": max((s["duration_minutes"] for s in sessions), default=0),
    }


def easee_monthly_charging(sessions, today=None):
    """Sessions rolled up per calendar month, newest first, plus the average
    across the complete ones.

    Calendar months rather than 30-day blocks: "how much did I charge in July"
    is the question people actually have, and a rolling window cannot answer it.

    Two things are kept honest here, both for the same reason — an average is
    only worth having if you know what went into it:

    - **The current month is partial** and is excluded from the average. It is
      still listed, because you want to see it, but a month that is four days
      old would otherwise drag the mean down and make every August look like a
      collapse in usage.
    - **Cost is dropped from a month's total if any session in it is not fully
      costed.** `easee_charging_totals` already refuses to report a
      "suspiciously cheap month" for this reason; a monthly table makes the
      trap worse, because a month missing half its spot prices sits next to
      complete ones and invites comparison.
    """
    if not sessions:
        return {"months": [], "average": None}

    today = today or datetime.now(LOCAL_TZ).date()
    current = today.strftime("%Y-%m")

    by_month = {}

    def month_entry(month):
        return by_month.setdefault(month, {
            "month": month, "sessions": 0, "energy_kwh": 0.0,
            "cost_dkk": 0.0, "cost_known": True, "covered_kwh": 0.0,
        })

    for session in sessions:
        # A charge that runs from 31 December into 1 January belongs to both
        # months, in the proportion it was actually drawn in each.
        parts = _session_days(session)
        partial = session["cost_dkk"] is None or session["cost_is_partial"]
        for part in parts:
            entry = month_entry(part["day"][:7])
            entry["energy_kwh"] += part["kwh"]
            if partial or part["cost"] is None:
                entry["cost_known"] = False
            else:
                entry["cost_dkk"] += part["cost"]
        if not partial and session["cost_covers_kwh"]:
            # Coverage follows the energy, so the share of a split charge each
            # month is credited with matches the energy it was given.
            total = sum(p["kwh"] for p in parts) or 1.0
            for part in parts:
                month_entry(part["day"][:7])["covered_kwh"] += (
                    session["cost_covers_kwh"] * part["kwh"] / total)
        month_entry(session["day"][:7])["sessions"] += 1

    months = []
    for entry in sorted(by_month.values(), key=lambda e: e["month"], reverse=True):
        known = entry["cost_known"]
        cost = round(entry["cost_dkk"], 2) if known else None
        covered = entry["covered_kwh"]
        months.append({
            "month": entry["month"],
            "sessions": entry["sessions"],
            "energy_kwh": round(entry["energy_kwh"], 2),
            "cost_dkk": cost,
            "avg_dkk_kwh": round(cost / covered, 4) if known and covered else None,
            # True for the month still being lived through: shown, but never
            # averaged, because it is not finished.
            "partial": entry["month"] == current,
        })

    complete = [m for m in months if not m["partial"]]
    average = None
    if complete:
        costed = [m for m in complete if m["cost_dkk"] is not None]
        average = {
            "months": len(complete),
            "sessions": round(sum(m["sessions"] for m in complete) / len(complete), 1),
            "energy_kwh": round(sum(m["energy_kwh"] for m in complete) / len(complete), 2),
            # Averaged over the months whose cost is fully known, and saying how
            # many those were — an average over three of five months is a fact,
            # an average presented as over five would be a guess.
            "cost_dkk": round(sum(m["cost_dkk"] for m in costed) / len(costed), 2) if costed else None,
            "cost_months": len(costed),
        }
    return {"months": months, "average": average}


def _session_days(session):
    """A session's energy and cost split across the local days it ran over.

    Falls back to the whole charge on its start day when no split was
    recorded, which is what every session looked like before the hourly
    readings existed.

    The split is scaled to the session's own energy total before it is used.
    A polled session whose energy is later topped up from Easee's record has
    a breakdown covering only the part we metered, and day totals that did
    not add up to the session total would be a worse bug than the one this
    fixes — the chart and the history would disagree and neither would say
    why.
    """
    days = session.get("daily")
    energy = session["energy_kwh"]
    if not days:
        return [{"day": session["day"], "kwh": energy, "cost": session["cost_dkk"]}]

    total = sum(d["kwh"] for d in days)
    if total <= 0:
        return [{"day": session["day"], "kwh": energy, "cost": session["cost_dkk"]}]
    scale = energy / total
    if abs(scale - 1.0) < 1e-9:
        return days
    return [{"day": d["day"], "kwh": d["kwh"] * scale,
             "cost": None if d["cost"] is None else d["cost"] * scale}
            for d in days]


def easee_daily_charging(sessions, today=None):
    """Per-day totals for the history chart, oldest first and with the empty
    days present — a gap in a time series has to be a zero, not a missing
    point, or the line implies charging on a day nothing was plugged in.

    The series runs to **today**, not to the last charge. Stopping at the last
    charge put that session's peak hard against the right edge of the plot,
    where the line rose to it and was cut off — so the most recent charge, the
    one most worth seeing, was the one you could not see. It also read as if
    the record ended there rather than as "nothing since Thursday", which is
    the actual state of affairs and worth showing.
    """
    if not sessions:
        return []
    by_day = {}
    for session in sessions:
        # A cost that covers only part of the session's energy cannot be
        # apportioned across days: _session_days scales it by
        # energy / metered, which would stretch money that was priced for
        # 10 kWh over all 20 and report twice what was actually priced. The
        # monthly roll-up has always refused this; the chart has to as well,
        # or the two disagree about the same charge.
        partial = session["cost_dkk"] is None or session["cost_is_partial"]
        for part in _session_days(session):
            entry = by_day.setdefault(
                part["day"], {"day": part["day"], "kwh": 0.0, "cost": 0.0,
                              "cost_known": True, "sessions": 0}
            )
            entry["kwh"] += part["kwh"]
            if partial or part["cost"] is None:
                entry["cost_known"] = False
            else:
                entry["cost"] += part["cost"]
        # Counted once, on the day the cable went in. A charge split across
        # midnight is still one charge, and a session count that rose to two
        # because of where the clock fell would be a plain lie.
        start = by_day.setdefault(
            session["day"], {"day": session["day"], "kwh": 0.0, "cost": 0.0,
                             "cost_known": True, "sessions": 0}
        )
        start["sessions"] += 1

    days = sorted(by_day)
    cursor = date.fromisoformat(days[0])
    last = max(date.fromisoformat(days[-1]),
               today or datetime.now(LOCAL_TZ).date())
    out = []
    while cursor <= last:
        key = cursor.isoformat()
        entry = by_day.get(key, {"day": key, "kwh": 0.0, "cost": 0.0, "cost_known": True, "sessions": 0})
        out.append({**entry, "kwh": round(entry["kwh"], 3), "cost": round(entry["cost"], 2)})
        cursor += timedelta(days=1)
    return out


# --- Insights ---
#
# Everything here is derived from rows that already exist. No new tables, no new
# sync: the value is in asking questions of what was already collected.


def _price_performance(rows):
    """What you actually paid per kWh, against what a flat consumer would have.

    This is the number that says whether being on a spot tariff is worth
    anything to you. Your average is weighted by when you used power; the
    comparison is the plain mean of the same hours' prices, which is what
    somebody consuming identically every hour would have paid. Beating it means
    your consumption is genuinely leaning into the cheap hours.

    Only hours with both a reading and a price count, on both sides — comparing
    a weighted average over one set of hours with a flat average over a
    different set would not be a comparison at all.
    """
    priced = [r for r in rows if r["cost_dkk"] is not None and r["price_dkk_kwh"] is not None]
    kwh = sum(r["kwh"] for r in priced)
    cost = sum(r["cost_dkk"] for r in priced)
    if not priced or kwh <= 0:
        return None
    paid = cost / kwh
    flat = sum(r["price_dkk_kwh"] for r in priced) / len(priced)
    return {
        "avg_paid_dkk_kwh": round(paid, 4),
        "flat_dkk_kwh": round(flat, 4),
        # Positive means cheaper than consuming evenly; negative means the
        # opposite, which is worth knowing and is not hidden.
        "difference_pct": round((flat - paid) / flat * 100, 1) if flat else None,
        "difference_dkk": round((flat - paid) * kwh, 2),
        "hours": len(priced),
        "kwh": round(kwh, 2),
    }


def _hourly_profile(rows):
    """Average consumption and average price paid, by hour of the day.

    A household's shape is remarkably stable, and seeing it next to the price
    curve is what turns "shift usage to cheap hours" from advice into a
    specific hour to move something to.
    """
    buckets = {}
    for row in rows:
        hour = int(row["time_dk"][11:13])
        entry = buckets.setdefault(hour, {"hour": hour, "kwh": 0.0, "cost": 0.0, "days": 0, "priced": 0})
        entry["kwh"] += row["kwh"]
        entry["days"] += 1
        if row["cost_dkk"] is not None:
            entry["cost"] += row["cost_dkk"]
            entry["priced"] += 1
    out = []
    for hour in range(24):
        entry = buckets.get(hour)
        if not entry or not entry["days"]:
            out.append({"hour": hour, "avg_kwh": 0.0, "avg_price": None, "samples": 0})
            continue
        out.append({
            "hour": hour,
            "avg_kwh": round(entry["kwh"] / entry["days"], 3),
            "avg_price": round(entry["cost"] / entry["kwh"], 4) if entry["kwh"] > 0 and entry["priced"] else None,
            "samples": entry["days"],
        })
    return out


def _baseline_load(rows):
    """The load that never goes away, estimated as the 10th percentile of
    hourly consumption.

    Not the minimum: a single hour of a power cut or a gap in reporting would
    define it, and the answer would be zero. The 10th percentile is the level
    the house sits at when nothing in particular is happening — standby draw,
    the fridge, the router, whatever is always on. Annualised it is usually a
    surprising number, which is the point of showing it.
    """
    values = sorted(r["kwh"] for r in rows)
    if len(values) < 24:
        return None  # less than a day of hours says nothing about a baseline
    index = max(0, int(len(values) * 0.10) - 1)
    kwh_per_hour = values[index]
    return {
        "kw": round(kwh_per_hour, 3),
        "annual_kwh": round(kwh_per_hour * 24 * 365, 0),
        "share_pct": round(kwh_per_hour * len(values) / sum(values) * 100, 1) if sum(values) else None,
    }


def _day_totals(rows):
    days = {}
    for row in rows:
        day = row["time_dk"][:10]
        entry = days.setdefault(day, {"day": day, "kwh": 0.0, "cost": 0.0, "cost_known": True})
        entry["kwh"] += row["kwh"]
        if row["cost_dkk"] is None:
            entry["cost_known"] = False
        else:
            entry["cost"] += row["cost_dkk"]
    return [
        {**d, "kwh": round(d["kwh"], 3), "cost": round(d["cost"], 2)}
        for d in sorted(days.values(), key=lambda d: d["day"])
    ]


def _day_extremes(daily):
    """The days worth looking at: most used, most spent, and the cheapest rate.

    A cheapest-rate day is a different question from a cheapest day, and the
    interesting one — it is the day the household's timing worked.
    """
    if not daily:
        return None
    costed = [d for d in daily if d["cost_known"] and d["kwh"] > 0]
    return {
        "most_kwh": max(daily, key=lambda d: d["kwh"]),
        "most_cost": max(costed, key=lambda d: d["cost"]) if costed else None,
        "best_rate": min(costed, key=lambda d: d["cost"] / d["kwh"]) if costed else None,
        "worst_rate": max(costed, key=lambda d: d["cost"] / d["kwh"]) if costed else None,
    }


def _cheapest_hours_of_day(quarter_rows, top=3):
    """Which hours of the day have been cheapest on average, from price history
    alone — true whether or not any consumption has ever been recorded."""
    buckets = {}
    for row in quarter_rows:
        hour = int(row["time_dk"][11:13])
        entry = buckets.setdefault(hour, [0.0, 0])
        entry[0] += row["total_dkk_kwh"]
        entry[1] += 1
    averages = [
        {"hour": hour, "avg_price": round(total / count, 4)}
        for hour, (total, count) in sorted(buckets.items())
        if count
    ]
    if not averages:
        return None
    ordered = sorted(averages, key=lambda a: a["avg_price"])
    return {"by_hour": averages, "cheapest": ordered[:top], "priciest": list(reversed(ordered[-top:]))}


def build_insights(conn, options, days=30, now_local=None):
    """Everything the Insights tab shows, from rows already collected."""
    now_local = now_local or datetime.now(LOCAL_TZ)
    opts = get_price_options(options)
    cfg = get_eloverblik_config(options)
    start = (now_local - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)
    end = now_local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)

    rows = []
    if cfg["metering_point"]:
        saveeye_cfg = get_saveeye_config(options)
        rows = combined_consumption_with_cost(
            conn, start, end, cfg["metering_point"], opts["price_area"], opts,
            resolve_saveeye_device_serial(conn, saveeye_cfg["device_serial"]),
        )

    quarter_rows = quarter_prices_with_total(conn, start, end, opts["price_area"], opts)
    daily = _day_totals(rows)

    ev = None
    easee_cfg = get_easee_config(options)
    if easee_cfg["enabled"]:
        charger_id = easee_cfg["charger_id"] or _easee_token_cache["charger_id"]
        if charger_id:
            sessions = easee_sessions_reconciled(conn, opts, opts["price_area"], charger_id,
                                                 days=days, now_local=now_local)
            totals = easee_charging_totals(sessions)
            house_kwh = sum(d["kwh"] for d in daily)
            share = round(totals["energy_kwh"] / house_kwh * 100, 1) if house_kwh > 0 else None
            ev = {
                **totals,
                # What share of everything the house used went into the car.
                # Only meaningful when there is a house figure to compare to.
                "share_of_house_pct": share,
                # The car draws through the house meter, so its share cannot
                # really exceed 100%. When the arithmetic says otherwise it is
                # because Eloverblik runs days behind Easee: the charging is
                # recorded and the meter reading covering it has not arrived.
                # Saying that is better than printing "102% of the house".
                "house_behind": bool(share is not None and share > 100),
                "house_kwh": round(house_kwh, 2),
            }

    # What a bill would show: energy plus the standing charge, over the energy
    # actually used. Deliberately separate from price_performance, which
    # compares timing and must stay on energy alone — the standing charge is
    # identical however you time your consumption, so including it there would
    # dilute the comparison without changing what it measures.
    priced = [r for r in rows if r["cost_dkk"] is not None]
    energy_cost = sum(r["cost_dkk"] for r in priced)
    energy_kwh = sum(r["kwh"] for r in priced)
    all_in = None
    if priced and energy_kwh > 0:
        # The standing charge is accrued over the span the *priced* energy
        # covers, not the whole requested range. Price history usually starts
        # later than consumption history, so charging a full month against ten
        # days of energy would inflate the rate several-fold and quietly make
        # this figure incomparable with the bill it exists to be compared with.
        covered_start = datetime.fromisoformat(priced[0]["time_dk"]).replace(tzinfo=LOCAL_TZ)
        covered_end = (
            datetime.fromisoformat(priced[-1]["time_dk"]).replace(tzinfo=LOCAL_TZ) + timedelta(hours=1)
        )
        fixed = fixed_charge_for_window(opts, covered_start, covered_end)
        all_in = {
            "energy_dkk": round(energy_cost, 2),
            "fixed_dkk": round(fixed, 2),
            "total_dkk": round(energy_cost + fixed, 2),
            "kwh": round(energy_kwh, 2),
            "all_in_dkk_kwh": round((energy_cost + fixed) / energy_kwh, 4),
            # Said out loud, because it is often shorter than the range asked
            # for and that changes how the figure should be read.
            "covers_from": covered_start.date().isoformat(),
            "covers_to": (covered_end - timedelta(hours=1)).date().isoformat(),
        }

    return {
        "days": days,
        "from": start.date().isoformat(),
        "to": (end - timedelta(days=1)).date().isoformat(),
        "consumption_hours": len(rows),
        "all_in": all_in,
        "price_performance": _price_performance(rows),
        "hourly_profile": _hourly_profile(rows),
        "baseline": _baseline_load(rows),
        "daily": daily,
        "extremes": _day_extremes(daily),
        "prices": _cheapest_hours_of_day(quarter_rows),
        "ev": ev,
        "price_config_warning": price_config_warning(opts),
    }


# --- Home Assistant sensors ---


def _ha_api(path, method="GET", payload=None, timeout=10):
    if not SUPERVISOR_TOKEN:
        return None, "SUPERVISOR_TOKEN not set (not running under Supervisor)"
    req = urllib.request.Request(f"{CORE_API}{path}", method=method)
    req.add_header("Authorization", f"Bearer {SUPERVISOR_TOKEN}")
    req.add_header("Content-Type", "application/json")
    data = json.dumps(payload).encode() if payload is not None else None
    try:
        with urllib.request.urlopen(req, data=data, timeout=timeout) as resp:
            body = resp.read()
            return (json.loads(body) if body else None), None
    except urllib.error.HTTPError as exc:
        return None, f"HTTP {exc.code}: {exc.read().decode('utf-8', 'ignore')[:200]}"
    except Exception as exc:  # noqa: BLE001 - a push failure must not kill the loop
        return None, str(exc)


def push_sensor(entity_id, state, attributes):
    return _ha_api(f"/states/{entity_id}", method="POST", payload={"state": state, "attributes": attributes})


def publish_sensors(conn, options):
    now_local = datetime.now(LOCAL_TZ)
    opts = get_price_options(options)
    today_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    quarters_today = quarter_prices_with_total(conn, today_start, today_start + timedelta(days=1), opts["price_area"], opts)
    current = _current_price_row(quarters_today, now_local)
    if current:
        cheapest = min(quarters_today, key=lambda r: r["total_dkk_kwh"])
        priciest = max(quarters_today, key=lambda r: r["total_dkk_kwh"])
        tomorrow_rows = _price_rows(
            conn, today_start + timedelta(days=1), today_start + timedelta(days=2), opts["price_area"]
        )
        push_sensor(
            "sensor.electricity_tracker_price_now",
            current["total_dkk_kwh"],
            {
                "friendly_name": "Electricity price now",
                "icon": "mdi:transmission-tower",
                "unit_of_measurement": "DKK/kWh",
                "price_area": opts["price_area"],
                "spot_price_dkk_kwh": current["spot_dkk_kwh"],
                "grid_tariff_dkk_kwh": current["grid_tariff_dkk_kwh"],
                "transmission_tariff_dkk_kwh": current["transmission_tariff_dkk_kwh"],
                "electricity_tax_dkk_kwh": current["electricity_tax_dkk_kwh"],
                "vat_rate": current["vat_rate"],
                "cheapest_today_dkk_kwh": cheapest["total_dkk_kwh"],
                "cheapest_today_time": cheapest["time_dk"],
                "priciest_today_dkk_kwh": priciest["total_dkk_kwh"],
                "priciest_today_time": priciest["time_dk"],
                "tomorrow_published": bool(tomorrow_rows),
            },
        )

    saveeye_cfg = get_saveeye_config(options)
    saveeye_device_serial = resolve_saveeye_device_serial(conn, saveeye_cfg["device_serial"])

    cfg = get_eloverblik_config(options)
    if cfg["metering_point"]:
        summary = consumption_summary(
            conn, now_local, cfg["metering_point"], opts["price_area"], opts, saveeye_device_serial
        )
        state = summary["today_kwh"] if summary["today_kwh"] is not None else "unknown"
        push_sensor(
            "sensor.electricity_tracker_consumption_today",
            state,
            {
                "friendly_name": "Electricity consumption today",
                "icon": "mdi:lightning-bolt",
                "unit_of_measurement": "kWh",
                **summary,
            },
        )

    if saveeye_cfg["enabled"]:
        payload, received_at = get_saveeye_latest()
        if payload and payload.get("instant_power_w") is not None:
            push_sensor(
                "sensor.electricity_tracker_power_now",
                payload["instant_power_w"],
                {
                    "friendly_name": "Electricity power now",
                    "icon": "mdi:flash",
                    "unit_of_measurement": "W",
                    "device_class": "power",
                    "state_class": "measurement",
                    "source": "saveeye",
                    "device_serial": payload["device_serial"],
                    "received_at": received_at,
                },
            )

    easee_cfg = get_easee_config(options)
    if easee_cfg["enabled"]:
        charger_id = easee_cfg["charger_id"] or _easee_token_cache["charger_id"]
        if charger_id:
            session = easee_current_session(conn, opts, opts["price_area"], charger_id)
            if session:
                state = session["total_power_w"] if session["total_power_w"] is not None else "unknown"
                push_sensor(
                    "sensor.electricity_tracker_ev_power",
                    state,
                    {
                        "friendly_name": "EV charging power",
                        "icon": "mdi:ev-station",
                        "unit_of_measurement": "W",
                        "device_class": "power",
                        "state_class": "measurement",
                        "status": session["status"],
                        "charger_op_mode": session["raw_status"],
                        "charging": session["charging"],
                        "reason": session["reason"],
                        "session_energy_kwh": session["session_energy_kwh"],
                        "session_cost_dkk": session["session_cost_dkk"],
                        "session_started_at": session["session_started_at"],
                    },
                )


# --- Background loop ---


def _background_loop():
    if not SUPERVISOR_TOKEN:
        _log("SUPERVISOR_TOKEN not set; sensor push disabled (local/dev mode)")
    last_consumption_sync = 0.0
    while True:
        try:
            conn = _db_connect_standalone()
            try:
                options = _read_options()
                sync_prices(conn, options)
                now = time.time()
                if now - last_consumption_sync >= CONSUMPTION_SYNC_INTERVAL_SECONDS:
                    sync_consumption(conn, options)
                    last_consumption_sync = now
                _persist_saveeye_sample(conn)
                sync_easee(conn, options)
                sync_easee_cloud_sessions(conn, options)
                sync_easee_hourly(conn, options)
                if SUPERVISOR_TOKEN:
                    publish_sensors(conn, options)
            finally:
                conn.close()
        except Exception:  # noqa: BLE001 - keep the loop alive across any single failure
            app.logger.exception("background loop iteration failed")
        time.sleep(BACKGROUND_TICK_SECONDS)


# --- Routes: pages ---


@app.route("/")
def index():
    return render_template("index.html", app_version=APP_VERSION)


# --- Routes: API ---


@app.route("/api/summary")
def api_summary():
    db = get_db()
    options = _read_options()
    opts = get_price_options(options)
    now_local = datetime.now(LOCAL_TZ)
    today_start = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow_start = today_start + timedelta(days=1)

    today = quarter_prices_with_total(db, today_start, tomorrow_start, opts["price_area"], opts)
    tomorrow = quarter_prices_with_total(db, tomorrow_start, tomorrow_start + timedelta(days=1), opts["price_area"], opts)
    current = _current_price_row(today, now_local)

    hourly_today = _hourly_totals(today)
    cheapest_today = min(hourly_today.items(), key=lambda kv: kv[1], default=(None, None))
    priciest_today = max(hourly_today.items(), key=lambda kv: kv[1], default=(None, None))

    cfg = get_eloverblik_config(options)
    saveeye_cfg = get_saveeye_config(options)
    saveeye_device_serial = resolve_saveeye_device_serial(db, saveeye_cfg["device_serial"])
    consumption = None
    if cfg["metering_point"]:
        consumption = consumption_summary(
            db, now_local, cfg["metering_point"], opts["price_area"], opts, saveeye_device_serial
        )

    saveeye_now = None
    if saveeye_cfg["enabled"]:
        payload, received_at = get_saveeye_latest()
        saveeye_now = {"payload": payload, "received_at": received_at, **get_saveeye_status()}

    easee_cfg = get_easee_config(options)
    easee_now = None
    if easee_cfg["enabled"]:
        charger_id = easee_cfg["charger_id"] or _easee_token_cache["charger_id"]
        easee_now = {
            "charger_id": charger_id,
            "session": easee_current_session(db, opts, opts["price_area"], charger_id) if charger_id else None,
            # Without this the page has no way to tell a 30-second-old status
            # from a three-day-old one, and a failed sync writes no row at all.
            "last_sync": _get_app_state(db, "last_easee_sync"),
        }

    return jsonify(
        {
            "app_version": APP_VERSION,
            "price_area": opts["price_area"],
            "now_local": now_local.isoformat(timespec="seconds"),
            "current_price": current,
            "today": today,
            "tomorrow": tomorrow or None,
            "cheapest_hour_today": {"time_dk": cheapest_today[0], "total_dkk_kwh": round(cheapest_today[1], 4)}
            if cheapest_today[0]
            else None,
            "priciest_hour_today": {"time_dk": priciest_today[0], "total_dkk_kwh": round(priciest_today[1], 4)}
            if priciest_today[0]
            else None,
            "consumption": consumption,
            "eloverblik_configured": bool(cfg["refresh_token"] and cfg["metering_point"]),
            "saveeye": saveeye_now,
            "easee": easee_now,
            "price_config_warning": price_config_warning(opts),
            "last_price_sync": _get_app_state(db, "last_price_sync"),
            "last_consumption_sync": _get_app_state(db, "last_consumption_sync"),
        }
    )


@app.route("/api/prices")
def api_prices():
    db = get_db()
    options = _read_options()
    opts = get_price_options(options)
    days = request.args.get("days", default=2, type=int) or 2
    days = min(14, max(1, days))
    now_local = datetime.now(LOCAL_TZ)
    start = now_local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    end = now_local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=2)
    return jsonify(quarter_prices_with_total(db, start, end, opts["price_area"], opts))


@app.route("/api/consumption")
def api_consumption():
    db = get_db()
    options = _read_options()
    opts = get_price_options(options)
    cfg = get_eloverblik_config(options)
    if not cfg["metering_point"]:
        return jsonify([])
    saveeye_cfg = get_saveeye_config(options)
    saveeye_device_serial = resolve_saveeye_device_serial(db, saveeye_cfg["device_serial"])
    days = request.args.get("days", default=14, type=int) or 14
    days = min(90, max(1, days))
    now_local = datetime.now(LOCAL_TZ)
    start = now_local.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    end = now_local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return jsonify(
        combined_consumption_with_cost(
            db, start, end, cfg["metering_point"], opts["price_area"], opts, saveeye_device_serial
        )
    )


# --- Querying the database directly -------------------------------------------
#
# For the questions the UI does not answer. "Why is 29 August 2.35 kWh short"
# is not a chart, it is a look at saveeye_samples for a counter reset — and
# without this the only way to that answer is pulling a backup down and opening
# it on a laptop.
#
# Read-only, and enforced by SQLite rather than by inspecting the string: the
# connection is opened with mode=ro, so a write is refused by the engine no
# matter how it is spelled. The statement allowlist on top of that is for the
# things a read-only connection still permits and this has no business doing —
# ATTACH reaching another file, PRAGMA changing how the engine behaves.

SQL_MAX_ROWS = 500

# How much work one query may do before it is cut off. SQLite counts virtual
# machine instructions rather than time, so this is a rough ceiling, not a
# stopwatch — enough for any honest question about a few hundred thousand rows,
# short of a cross join left running against the request thread.
SQL_MAX_STEPS = 40_000_000

# WITH for common table expressions, EXPLAIN for reading a plan. Everything
# else — including PRAGMA and ATTACH — is refused with its own message, because
# "not allowed" and "you have a typo" are different problems.
SQL_ALLOWED_STARTS = ("select", "with", "explain")


def _sql_strip_leading_comments(sql):
    """Drop comments and blank space before the first keyword.

    Otherwise `-- look at the samples\nSELECT ...` reads as starting with a
    dash and is refused for the wrong reason, which is a maddening thing to
    debug in a text box.
    """
    text = sql.strip()
    while True:
        if text.startswith("--"):
            _, _, text = text.partition("\n")
            text = text.lstrip()
            continue
        if text.startswith("/*"):
            _, _, text = text.partition("*/")
            text = text.lstrip()
            continue
        return text


@app.route("/api/debug/tables")
def api_debug_tables():
    """What there is to query. A console with no schema in front of it is a
    console you use by guessing table names."""
    conn = get_db()
    tables = []
    for row in conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ):
        count = conn.execute(f'SELECT COUNT(*) AS n FROM "{row["name"]}"').fetchone()["n"]
        tables.append({
            "name": row["name"],
            "rows": count,
            "columns": [c["name"] for c in conn.execute(f'PRAGMA table_info("{row["name"]}")')],
            "sql": row["sql"],
        })
    return jsonify({"tables": tables})


@app.route("/api/debug/query", methods=["POST"])
def api_debug_query():
    """Run one read-only statement and return its rows."""
    sql = (request.get_json(silent=True) or {}).get("sql") or ""
    first = _sql_strip_leading_comments(sql).split(None, 1)
    keyword = first[0].lower().rstrip(";") if first else ""
    if not keyword:
        return jsonify({"error": "Nothing to run."}), 400
    if keyword not in SQL_ALLOWED_STARTS:
        return jsonify({"error":
            f"Only {', '.join(s.upper() for s in SQL_ALLOWED_STARTS)} statements run here. "
            f"This one starts with {keyword.upper()!r}."}), 400

    if not os.path.exists(DB_PATH):
        return jsonify({"error": "There is no database yet."}), 400

    # mode=ro is the actual guarantee. Everything above is there to give a
    # better message than "attempt to write a readonly database".
    # pathname2url escapes the parts of a path that a URI would otherwise read
    # as syntax, so a directory with a '?' in it cannot silently drop the mode.
    uri = "file:" + urllib.request.pathname2url(os.path.abspath(DB_PATH)) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    steps = {"n": 0}

    def _watchdog():
        steps["n"] += 1
        return 1 if steps["n"] > SQL_MAX_STEPS / 1000 else 0

    conn.set_progress_handler(_watchdog, 1000)
    started = time.monotonic()
    try:
        cursor = conn.execute(sql)
        rows = cursor.fetchmany(SQL_MAX_ROWS + 1)
        columns = [d[0] for d in cursor.description] if cursor.description else []
    except sqlite3.OperationalError as exc:
        message = str(exc)
        if "interrupted" in message.lower():
            message = "That query was taking too long and was stopped."
        return jsonify({"error": message}), 400
    except sqlite3.Error as exc:
        return jsonify({"error": str(exc)}), 400
    finally:
        conn.set_progress_handler(None, 0)
        conn.close()

    truncated = len(rows) > SQL_MAX_ROWS
    return jsonify({
        "columns": columns,
        # Values as SQLite returned them, not reformatted. A console that
        # prettifies its output is one you cannot trust to show you what is
        # actually stored, which is the entire reason to open it.
        "rows": [[row[c] for c in columns] for row in rows[:SQL_MAX_ROWS]],
        "truncated": truncated,
        "row_limit": SQL_MAX_ROWS,
        "ms": round((time.monotonic() - started) * 1000, 1),
    })


@app.route("/api/saveeye/now")
def api_saveeye_now():
    """Live instant power/energy reading plus MQTT connection status — the
    Settings panel's "test" surface for Saveeye, the same role
    /api/eloverblik/diagnose plays for Eloverblik."""
    options = _read_options()
    cfg = get_saveeye_config(options)
    if not cfg["enabled"]:
        return jsonify({"enabled": False})
    payload, received_at = get_saveeye_latest()
    return jsonify({"enabled": True, "payload": payload, "received_at": received_at, **get_saveeye_status()})


@app.route("/api/easee/now")
def api_easee_now():
    """The current (or most recent) charging session's live state and cost
    so far, from the last poll — see easee_current_session for how that's
    derived."""
    db = get_db()
    options = _read_options()
    cfg = get_easee_config(options)
    if not cfg["enabled"]:
        return jsonify({"enabled": False})
    opts = get_price_options(options)
    charger_id = cfg["charger_id"] or _easee_token_cache["charger_id"]
    if not charger_id:
        return jsonify({"enabled": True, "charger_id": None, "session": None})
    session = correct_current_session(
        db, opts, opts["price_area"], charger_id,
        easee_current_session(db, opts, opts["price_area"], charger_id))
    return jsonify(
        {
            "enabled": True,
            "charger_id": charger_id,
            "session": session,
            "last_sync": _get_app_state(db, "last_easee_sync"),
        }
    )


@app.route("/api/insights")
def api_insights():
    """Everything the Insights tab shows. Derived on request from rows already
    collected — nothing here is stored or synced separately."""
    db = get_db()
    days = min(365, max(1, request.args.get("days", default=30, type=int) or 30))
    return jsonify(build_insights(db, _read_options(), days=days))


@app.route("/api/charge-window")
def api_charge_window():
    """When to plug in, for a charge of a given length.

    The dashboard already names the cheapest hour. That is the wrong unit: a
    charge needs several consecutive hours and the cheapest one is frequently
    next to an expensive one, so the cheapest *run* is the answer and its mean
    is what the charge pays.

    Length comes from this household's own sessions unless `?hours=` says
    otherwise — a suggestion built from a guess about somebody else's car is
    worth less than one built from theirs.
    """
    db = get_db()
    options = _read_options()
    opts = get_price_options(options)
    now_local = datetime.now(LOCAL_TZ)

    minutes = None
    source = "default"
    if request.args.get("hours"):
        try:
            minutes = max(15, min(24 * 60, round(float(request.args["hours"]) * 60)))
            source = "asked for"
        except (TypeError, ValueError):
            return jsonify({"error": "hours must be a number"}), 400

    if minutes is None:
        cfg = get_easee_config(options)
        charger_id = cfg["charger_id"] or _easee_token_cache["charger_id"]
        if cfg["enabled"] and charger_id:
            sessions = easee_sessions_reconciled(db, opts, opts["price_area"],
                                                 charger_id, days=90)
            measured = typical_charge_minutes(sessions)
            if measured:
                minutes, source = measured, "your usual charge"
    if minutes is None:
        minutes = int(DEFAULT_CHARGE_HOURS * 60)

    # From now to the end of whatever is published. Tomorrow's prices land
    # around 13:00 CET, so before then this can only see tonight — which is
    # worth saying rather than quietly answering over a shorter horizon.
    start = now_local.replace(minute=(now_local.minute // 15) * 15, second=0, microsecond=0)
    rows = quarter_prices_with_total(
        db, start, start + timedelta(days=2), opts["price_area"], opts)

    slots = max(1, round(minutes / 15))
    window = cheapest_window(rows, slots, now_key=start.strftime("%Y-%m-%dT%H:%M:%S"))
    return jsonify({
        "window": window,
        "minutes": minutes,
        "minutes_source": source,
        "priced_until": _quarter_end(rows[-1]["time_dk"]) if rows else None,
        "now": start.isoformat(timespec="minutes"),
    })


@app.route("/api/easee/history")
def api_easee_history():
    """Past charging sessions, their per-day totals, and the roll-up — the
    history card's whole payload in one request."""
    db = get_db()
    options = _read_options()
    opts = get_price_options(options)
    cfg = get_easee_config(options)
    if not cfg["enabled"]:
        return jsonify({"enabled": False, "sessions": [], "daily": [],
                        "monthly": {"months": [], "average": None}, "totals": None})
    charger_id = cfg["charger_id"] or _easee_token_cache["charger_id"]
    if not charger_id:
        return jsonify({"enabled": True, "charger_id": None, "sessions": [], "daily": [],
                        "monthly": {"months": [], "average": None}, "totals": None})

    days = min(365, max(1, request.args.get("days", default=30, type=int) or 30))
    sessions = easee_sessions_reconciled(db, opts, opts["price_area"], charger_id, days=days)
    return jsonify(
        {
            "enabled": True,
            "charger_id": charger_id,
            "days": days,
            "sessions": sessions,
            "daily": easee_daily_charging(sessions),
            "monthly": easee_monthly_charging(sessions),
            "totals": easee_charging_totals(sessions),
            "trip_days": trip_days(_read_trips(db)),
        }
    )


def _read_trips(db):
    return [dict(row) for row in db.execute(
        "SELECT * FROM ev_trips ORDER BY started_on DESC, id DESC")]


@app.route("/api/trips")
def api_trips():
    """Long trips, each with the charging that happened during it."""
    db = get_db()
    options = _read_options()
    opts = get_price_options(options)
    cfg = get_easee_config(options)
    charger_id = cfg["charger_id"] or _easee_token_cache["charger_id"]

    sessions = []
    if cfg["enabled"] and charger_id:
        days = min(730, max(1, request.args.get("days", default=365, type=int) or 365))
        sessions = easee_sessions_reconciled(db, opts, opts["price_area"],
                                             charger_id, days=days)
    return jsonify({"trips": trips_with_charging(_read_trips(db), sessions)})


@app.route("/api/trips", methods=["POST"])
def api_add_trip():
    data = request.get_json(force=True, silent=True) or {}
    label = (data.get("label") or "").strip()
    if not label:
        return jsonify({"error": "a trip needs a label"}), 400

    started = _parse_day(data.get("started_on"))
    if started is None:
        return jsonify({"error": "started_on must be a date, YYYY-MM-DD"}), 400
    # A one-day trip is the common case, so the end defaults to the start
    # rather than being a second thing to fill in every time.
    ended = _parse_day(data.get("ended_on")) or started
    if ended < started:
        return jsonify({"error": "the trip cannot end before it starts"}), 400

    distance = data.get("distance_km")
    if distance not in (None, ""):
        try:
            distance = float(distance)
        except (TypeError, ValueError):
            return jsonify({"error": "distance_km must be a number"}), 400
        if distance <= 0:
            return jsonify({"error": "distance_km must be positive"}), 400
    else:
        distance = None

    db = get_db()
    db.execute(
        "INSERT INTO ev_trips (started_on, ended_on, label, distance_km, notes, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (started.isoformat(), ended.isoformat(), label[:120], distance,
         (data.get("notes") or "").strip()[:500] or None, _now_iso()),
    )
    db.commit()
    return jsonify({"trips": trips_with_charging(_read_trips(db), [])}), 201


@app.route("/api/trips/<int:trip_id>", methods=["DELETE"])
def api_delete_trip(trip_id):
    db = get_db()
    if db.execute("SELECT id FROM ev_trips WHERE id = ?", (trip_id,)).fetchone() is None:
        return jsonify({"error": "no such trip"}), 404
    db.execute("DELETE FROM ev_trips WHERE id = ?", (trip_id,))
    db.commit()
    return jsonify({"deleted": trip_id})


@app.route("/api/easee/diagnose")
def api_easee_diagnose():
    """A live round-trip to Easee: logs in with the configured account and
    lists every charger it can see, so the right charger id can be copied
    into easee_charger_id without guessing — same role
    /api/eloverblik/diagnose plays for Eloverblik."""
    options = _read_options()
    cfg = get_easee_config(options)
    if not cfg["username"] or not cfg["password"]:
        return jsonify({"ok": False, "error": "easee_username/easee_password not set"}), 400
    try:
        access_token = _get_easee_access_token(cfg["username"], cfg["password"])
        chargers = easee.get_chargers(access_token)
    except easee.EaseeError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    return jsonify({"ok": True, "chargers": chargers, "configured_charger_id": cfg["charger_id"]})


@app.route("/api/easee/backfill-hourly", methods=["POST"])
def api_easee_backfill_hourly():
    """Fill in Easee's hourly meter readings for a past range.

    A repair, run by hand. The polled sampler can stop — an API change, a
    credential expiring, a charger off the network — and once it has, the
    shape of every charge while it was down is gone from this database. Easee
    keeps hourly readings for about thirteen months, so the shape is
    recoverable, and a session costed from them stops being an estimate
    smeared across the hours the cable happened to be in.

    Defaults to the stretch between the last polled sample and now, which is
    exactly the hole, so the common case needs no arguments.
    """
    data = request.get_json(force=True, silent=True) or {}
    db = get_db()
    now = datetime.now(timezone.utc)

    def _bound(value, fallback):
        if not value:
            return fallback
        parsed = _parse_easee_stamp(value)
        return parsed if parsed is not None else fallback

    last_sample = db.execute(
        "SELECT MAX(ts_utc) AS ts FROM easee_samples"
    ).fetchone()["ts"]
    default_start = _parse_easee_stamp(last_sample) if last_sample else None
    if default_start is None:
        default_start = now - timedelta(days=EASEE_HOURLY_CHUNK_DAYS)

    start = _bound(data.get("from"), default_start)
    end = _bound(data.get("to"), now)
    if start >= end:
        return jsonify({"ok": False, "error": "'from' must be before 'to'"}), 400
    # Thirteen months is Easee's stated retention; asking for more is a wasted
    # round trip rather than an error, but saying so beats a silent empty fill.
    if (now - start).days > 400:
        return jsonify({"ok": False, "error": (
            "Easee keeps hourly readings for about 13 months; "
            "'from' is older than that"
        )}), 400

    result = backfill_easee_hourly(db, _read_options(), start, end, now=now)
    status = 502 if result.get("error") else 200
    return jsonify({"ok": not result.get("error"), **result}), status


@app.route("/api/eloverblik/diagnose")
def api_eloverblik_diagnose():
    """A live round-trip to Eloverblik: exchanges the configured refresh token
    and lists every metering point it can see, so the right GSRN id can be
    copied into eloverblik_metering_point without guessing."""
    options = _read_options()
    cfg = get_eloverblik_config(options)
    if not cfg["refresh_token"]:
        return jsonify({"ok": False, "error": "eloverblik_refresh_token is not set"}), 400
    try:
        token = _get_eloverblik_access_token(cfg["refresh_token"])
        points = eloverblik.list_metering_points(token, include_all=True)
    except eloverblik.EloverblikError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 502
    return jsonify(
        {
            "ok": True,
            "metering_points": points,
            "configured_metering_point": cfg["metering_point"] or None,
        }
    )


@app.route("/api/health")
def api_health():
    try:
        get_db().execute("SELECT 1")
    except sqlite3.Error as exc:
        return jsonify({"ok": False, "error": str(exc)}), 503
    return jsonify({"ok": True, "version": APP_VERSION})


TRACKED_TABLES = ("prices", "consumption", "saveeye_samples", "easee_samples",
                  "easee_cloud_sessions", "easee_hourly_energy", "ev_trips")


@app.route("/api/tariff-periods", methods=["GET"])
def api_tariff_periods():
    """The recorded tariff periods, oldest first, with the settings that are
    used before the earliest one."""
    db = get_db()
    opts = get_price_options(_read_options())
    return jsonify({
        "periods": load_tariff_periods(db),
        "fields": list(TARIFF_FIELDS),
        # What an hour earlier than every recorded period is priced at.
        "fallback": {field: opts.get(field) for field in TARIFF_FIELDS},
    })


@app.route("/api/tariff-periods", methods=["POST"])
def api_put_tariff_period():
    """Record (or correct) the tariffs in force from a date.

    Upsert on the date: re-sending one fixes a number rather than leaving two
    rows claiming different rates for the same day.
    """
    body = request.get_json(silent=True) or {}
    valid_from = str(body.get("valid_from") or "").strip()
    try:
        date.fromisoformat(valid_from)
    except ValueError:
        return jsonify({"error": "valid_from must be a YYYY-MM-DD date"}), 400

    values = {}
    for field in TARIFF_FIELDS:
        if field not in body or body[field] is None:
            continue
        raw = body[field]
        if field.endswith(("_weekdays", "_months")):
            # Stored as the comma-separated string _parse_int_set reads, but a
            # list is the natural JSON shape and was being accepted by way of
            # str(): [1, 2, 3] became "[1, 2, 3]", of which only the 2 parsed,
            # and the period then claimed the peak rate applied on Tuesdays
            # only — wrong prices, reported as success. Silent mis-parsing is
            # the failure this whole feature exists to remove, so anything
            # that would not round-trip is refused.
            text = (",".join(str(part) for part in raw)
                    if isinstance(raw, (list, tuple)) else raw)
            if not isinstance(text, str):
                return jsonify({"error": f"{field} must be a list or a comma-separated string"}), 400
            parts = [part.strip() for part in text.split(",") if part.strip()]
            for part in parts:
                if not part.isdigit():
                    return jsonify({"error": f"{field} must be whole numbers, not {part!r}"}), 400
            values[field] = ",".join(parts)
            continue
        if field.endswith(("_start", "_end")):
            if not isinstance(raw, str) or not _HHMM.fullmatch(raw.strip()):
                return jsonify({"error": f"{field} must be a HH:MM time"}), 400
            values[field] = raw.strip()
            continue
        try:
            values[field] = float(raw)
        except (TypeError, ValueError):
            return jsonify({"error": f"{field} must be a number"}), 400
    if not values:
        return jsonify({"error": "a period must set at least one tariff field"}), 400

    columns = ["valid_from", "note", "created_at", *values]
    params = [valid_from, (body.get("note") or None), _now_iso(), *values.values()]
    db = get_db()
    db.execute(
        f"INSERT OR REPLACE INTO tariff_periods ({', '.join(columns)}) "
        f"VALUES ({', '.join('?' * len(columns))})",
        params,
    )
    db.commit()
    return jsonify({"ok": True, "periods": load_tariff_periods(db)})


@app.route("/api/tariff-periods/<valid_from>", methods=["DELETE"])
def api_delete_tariff_period(valid_from):
    db = get_db()
    cur = db.execute("DELETE FROM tariff_periods WHERE valid_from = ?", (valid_from,))
    db.commit()
    if not cur.rowcount:
        return jsonify({"error": "no period starts on that date"}), 404
    return jsonify({"ok": True, "periods": load_tariff_periods(db)})


@app.route("/api/stats")
def api_stats():
    db = get_db()

    def count(table):
        try:
            return db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()["n"]
        except sqlite3.Error:
            return None

    counts = {table: count(table) for table in TRACKED_TABLES}
    try:
        size = os.path.getsize(DB_PATH)
    except OSError:
        size = None
    return jsonify(
        {
            "app_version": APP_VERSION,
            "total": sum(v for v in counts.values() if v),
            "counts": counts,
            "db_bytes": size,
        }
    )


@app.route("/api/backup")
def api_backup():
    """The whole database as a file, for keeping or moving to another install.

    Copied through SQLite's own backup API rather than sent straight off disk:
    the background sync writes on its own connection, so streaming the file
    could hand out a snapshot taken mid-write.
    """
    db = get_db()
    db.commit()
    filename = f"electricity-tracker-backup-{datetime.now(LOCAL_TZ).strftime('%Y%m%d-%H%M%S')}.db"

    # A unique path per request, deleted before the response is built rather
    # than through response.call_on_close — that callback does not reliably
    # fire, which leaves a full copy of the database beside it after every
    # download. Reading it into memory first is a brief spike on a file this
    # size, and it is the only way the temporary copy is certain to go away.
    handle, snapshot = tempfile.mkstemp(prefix="electricity-backup-", suffix=".db")
    os.close(handle)
    try:
        target = sqlite3.connect(snapshot)
        try:
            db.backup(target)
        finally:
            target.close()
        with open(snapshot, "rb") as source:
            data = source.read()
    finally:
        if os.path.exists(snapshot):
            os.remove(snapshot)

    return send_file(
        io.BytesIO(data), as_attachment=True, download_name=filename,
        mimetype="application/vnd.sqlite3",
    )


def _is_valid_backup(path):
    """Whether this file is one of *this* add-on's databases.

    Checked before anything is replaced: restoring a Goal Tracker backup here
    would swap a working database for one with none of the right tables, and the
    add-on would come back up empty with no way back.
    """
    try:
        conn = sqlite3.connect(path)
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        conn.close()
    except sqlite3.Error:
        return False
    return {"prices", "consumption"}.issubset(tables)


@app.route("/api/restore", methods=["POST"])
def api_restore():
    """Replace the database with an uploaded backup.

    Validated before the swap and written to a temporary path first, so a
    truncated upload or somebody else's backup cannot leave this add-on without
    a database at all.
    """
    uploaded = request.files.get("file")
    if uploaded is None or uploaded.filename == "":
        return jsonify({"error": "no file provided"}), 400
    tmp_path = DB_PATH + ".upload"
    uploaded.save(tmp_path)
    if not _is_valid_backup(tmp_path):
        os.remove(tmp_path)
        return jsonify({"error": "not a valid Electricity Tracker backup file"}), 400
    close_db()
    os.replace(tmp_path, DB_PATH)
    init_db()  # backfill any columns added since the backup was taken
    return jsonify({"status": "restored"}), 200


@app.route("/api/export")
def api_export():
    db = get_db()

    def rows(table):
        return [dict(r) for r in db.execute(f"SELECT * FROM {table}")]

    return jsonify(
        {
            "app_version": APP_VERSION,
            "taken_at": _now_iso(),
            "tables": {table: rows(table) for table in TRACKED_TABLES},
        }
    )


# --- Shutdown + entrypoint ---


def _handle_shutdown_signal(signum, frame):
    _log(f"received signal {signum}, shutting down")
    sys.exit(0)


if __name__ == "__main__":
    from waitress import serve

    signal.signal(signal.SIGTERM, _handle_shutdown_signal)
    init_db()
    _log(f"starting Electricity Tracker {APP_VERSION}")
    start_saveeye_client(_read_options())
    threading.Thread(target=_background_loop, daemon=True).start()
    port = int(os.environ.get("ELECTRICITY_PORT", "8099"))
    _log(f"serving on 0.0.0.0:{port} (waitress)")
    serve(app, host="0.0.0.0", port=port)
