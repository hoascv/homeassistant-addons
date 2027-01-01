"""Client for Easee's cloud REST API (api.easee.com), for an Easee Home
charger. Read-only here — no charging control, only state.

Endpoints and field names verified against Easee's own official Python
client (github.com/nordicopen/pyeasee) rather than guessed: this repository
has no free/public API documentation to fetch directly, and pyeasee's source
is the closest thing to one.
"""
import json
import time
from datetime import timezone as datetime_timezone
import urllib.error
import urllib.request

API_BASE = "https://api.easee.com"

# chargerOpMode -> human-readable status, from pyeasee's STATUS table.
STATUS = {
    0: "OFFLINE",
    1: "DISCONNECTED",
    2: "AWAITING_START",
    3: "CHARGING",
    4: "COMPLETED",
    5: "ERROR",
    6: "READY_TO_CHARGE",
    7: "AWAITING_AUTHORIZATION",
    8: "DE_AUTHORIZING",
}


# reasonForNoCurrent -> why the charger is not delivering, from pyeasee's own
# table. That table carries the caveat that it is reverse-engineered from
# observation rather than documented by Easee, so it is used only to *explain*
# a state, never to decide one — the decision below rests on measured power.
REASON_FOR_NO_CURRENT = {
    0: "no reason — charging or ready to charge",
    1: "max circuit limit too low",
    2: "max dynamic circuit limit too low",
    3: "max dynamic offline limit too low",
    4: "circuit fuse too low",
    5: "waiting in queue",
    6: "waiting in fully",
    7: "illegal grid type",
    8: "no current request received",
    9: "not connected to master",
    10: "EQ current too low",
    11: "phase not connected",
    25: "limited by circuit fuse",
    26: "limited by circuit max limit",
    27: "limited by circuit dynamic limit",
    28: "limited by equalizer",
    29: "limited by load balancing",
    30: "limited by offline settings",
    50: "no car connected, or the secondary unit is not requesting current",
    51: "max charger limit too low",
    52: "max dynamic charger limit too low",
    53: "charger disabled",
    54: "waiting for schedule/auth",
    55: "pending auth",
    56: "charger in error state",
    57: "EV erratic",
    75: "limited by cable rating",
    76: "limited by schedule",
    77: "limited by charger max limit",
    78: "limited by charger dynamic limit",
    79: "EV is not charging",
    80: "limited by local adjustment",
    81: "limited by EV",
    100: "undefined",
}

# The observation ids behind the five fields this add-on reads. Easee
# withdrew GET /api/chargers/{id}/state on 2026-09-01 — it now answers 403
# with an AWS SigV4 parse error, which is what a route that no longer exists
# looks like from outside — and the per-observation endpoint is what replaces
# it. All five are device observations, so nothing this add-on uses is lost;
# the fields the old endpoint derived cloud-side (isOnline, voltage,
# connectedToCloud, latestPulse, fatalErrorCode, errors) have no equivalent
# here and were never read.
OBSERVATION_IDS = {
    "chargerOpMode": 109,
    "reasonForNoCurrent": 96,
    "totalPower": 120,
    "sessionEnergy": 121,
    "lifetimeEnergy": 124,
}

# Below this, nothing is meaningfully flowing. A charger delivering the legal
# minimum (6 A at 230 V) is drawing about 1.4 kW, so there is no real charging
# anywhere near this figure — it only has to clear measurement noise.
CHARGING_POWER_THRESHOLD_W = 50.0


class EaseeError(Exception):
    pass


def describe_reason(code):
    """Human-readable `reasonForNoCurrent`, or None when there is nothing to
    explain (no code, or the code that means "nothing is wrong")."""
    if code is None or code == 0:
        return None
    return REASON_FOR_NO_CURRENT.get(code, f"unknown reason ({code})")


def effective_status(status, total_power_w, reason_code=None):
    """What the charger is *doing*, as opposed to what `chargerOpMode` says.

    Easee holds a session in CHARGING while delivering nothing at all — the car
    is full but still plugged in, the car's own schedule has paused it, load
    balancing has throttled to zero. `chargerOpMode` stays 3 throughout, so a
    dashboard that trusts it alone reports "CHARGING" next to 0.00 kW, which is
    the complaint that started this.

    Measured power is the arbiter because it is the one field that cannot be
    wrong about whether energy is moving. `reasonForNoCurrent` only supplies the
    explanation, and is deliberately not consulted for the decision: its codes
    are reverse-engineered, and a mis-mapped code should never be able to turn a
    charge that is visibly happening into a pause.
    """
    if status != "CHARGING":
        return status
    if total_power_w is None:
        # No power reading at all — nothing to contradict the charger with.
        return status
    return "CHARGING" if total_power_w >= CHARGING_POWER_THRESHOLD_W else "PAUSED"


def _request(path, method="GET", body=None, access_token=None, timeout=15):
    req = urllib.request.Request(f"{API_BASE}{path}", method=method)
    req.add_header("Accept", "application/json")
    if access_token:
        req.add_header("Authorization", f"Bearer {access_token}")
    data = None
    if body is not None:
        req.add_header("Content-Type", "application/json;charset=UTF-8")
        data = json.dumps(body).encode()
    try:
        with urllib.request.urlopen(req, data=data, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise EaseeError(f"HTTP {exc.code}: {detail}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise EaseeError(f"request failed: {exc}") from exc
    try:
        return json.loads(raw) if raw else {}
    except ValueError as exc:
        raise EaseeError(f"bad JSON: {exc}") from exc


def _parse_token(body):
    access_token = body.get("accessToken")
    refresh_token = body.get("refreshToken")
    expires_in = body.get("expiresIn")
    if not access_token or not refresh_token:
        raise EaseeError(f"no tokens in response: {body}")
    try:
        expires_in = int(expires_in)
    except (TypeError, ValueError):
        expires_in = 3600
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        # Refreshed a minute early to stay ahead of expiry.
        "expires_at": time.time() + max(60, expires_in - 60),
    }


def login(username, password, timeout=15):
    """Exchange an Easee account's email/password for a token pair."""
    body = _request(
        "/api/accounts/login", method="POST", body={"userName": username, "password": password}, timeout=timeout
    )
    return _parse_token(body)


def refresh_token(access_token, refresh_token_value, timeout=15):
    body = _request(
        "/api/accounts/refresh_token",
        method="POST",
        body={"accessToken": access_token, "refreshToken": refresh_token_value},
        timeout=timeout,
    )
    return _parse_token(body)


def get_chargers(access_token, timeout=15):
    """Every charger on the account: [{"id": str, "name": str, ...}]."""
    body = _request("/api/chargers", access_token=access_token, timeout=timeout)
    return body if isinstance(body, list) else []


def _fetch_observations(access_token, serial, ids_param, timeout):
    """One call to the observations endpoint, as {id: {value, timestamp}}."""
    body = _request(
        f"/state/{serial}/observations?ids={ids_param}",
        access_token=access_token,
        timeout=timeout,
    )
    entries = body.get("observations") if isinstance(body, dict) else body
    out = {}
    if not isinstance(entries, list):
        return out
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        try:
            obs_id = int(entry.get("id"))
        except (TypeError, ValueError):
            continue
        out[obs_id] = {"value": entry.get("value"), "timestamp": entry.get("timestamp")}
    return out


def get_observations(access_token, serial, ids, timeout=15):
    """Last reported value for each observation id, as {id: {value, timestamp}}.

    Asked for in one call, then checked. Easee documents the `ids` parameter
    but not how several are separated, and a separator they do not accept
    would most likely come back as a subset rather than an error — which would
    silently null out whichever fields fell off. So: if the single call does
    not return everything asked for, the rest are fetched one at a time. The
    fast path costs one request when the comma works, and the slow path is
    still five requests against a limit of a hundred per five minutes.
    """
    wanted = list(dict.fromkeys(int(i) for i in ids))
    found = _fetch_observations(
        access_token, serial, ",".join(str(i) for i in wanted), timeout)
    for obs_id in [i for i in wanted if i not in found]:
        found.update(_fetch_observations(access_token, serial, str(obs_id), timeout))
    return found


def get_charger_state(access_token, charger_id, timeout=15):
    """Live state for one charger, assembled from its observations.

    `session_energy_kwh` is the *current session's* accumulated energy —
    resets to (near) zero when a new charging session starts, which is what
    makes it possible to attribute cost to a session by diffing successive
    polls rather than needing Saveeye-style interpolation of an
    ever-increasing counter.

    One thing is materially different from the endpoint this replaces, and it
    is not a detail. `/api/chargers/{id}/state` returned a coherent snapshot:
    every field was current, or the call failed. Observations are the *last
    reported* value per id, each with its own timestamp, and a charger that
    dropped off the network months ago will still answer with whatever it last
    said. So `observed_at` is returned alongside — the newest timestamp among
    the readings — and the caller is expected to refuse a reading that is too
    old rather than store stale values under the current time. Trading a
    visible gap for invisible wrong data would be the worse bargain.
    """
    obs = get_observations(
        access_token, charger_id, OBSERVATION_IDS.values(), timeout=timeout)

    def _value(name):
        entry = obs.get(OBSERVATION_IDS[name])
        return entry["value"] if entry else None

    def _as_int(value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    op_mode = _as_int(_value("chargerOpMode"))
    total_power = _value("totalPower")
    try:
        total_power = None if total_power is None else float(total_power)
    except (TypeError, ValueError):
        total_power = None

    stamps = [e["timestamp"] for e in obs.values() if e.get("timestamp")]
    return {
        # Easee's own opMode, mapped by the same table as before: the
        # observation carries the integer the old endpoint also returned.
        "status": STATUS.get(op_mode, f"UNKNOWN({op_mode})"),
        # Still kW on the wire, so the conversion stays.
        "total_power_w": None if total_power is None else total_power * 1000,
        "session_energy_kwh": _value("sessionEnergy"),
        "lifetime_energy_kwh": _value("lifetimeEnergy"),
        "reason_for_no_current": _as_int(_value("reasonForNoCurrent")),
        # Newest of the per-observation stamps, or None if Easee sent none.
        # None means the age cannot be judged, which the caller must treat as
        # a reason for suspicion rather than a pass.
        "observed_at": max(stamps) if stamps else None,
    }


def get_sessions(access_token, charger_id, from_dt, to_dt, timeout=30):
    """Completed charging sessions Easee itself recorded, between two instants.

    This is the authoritative record, and it exists because the polled one is
    not. `get_charger_state` is sampled every few minutes and a session is
    reconstructed from those samples, so whatever the charger delivered between
    the last poll and the cable coming out is never seen — a systematic
    undercount bounded by the poll interval times the charge rate.

    Path and field names from pyeasee's `get_sessions_between_dates`, like the
    rest of this module. Two things about the shape are worth stating because
    they are easy to assume wrongly:

    - `carConnected`/`carDisconnected` are **plug-in and unplug** times, not
      when charging started and stopped. A car plugged in overnight on a
      schedule reports a twelve-hour session that charged for two of them.
    - `carDisconnected` is absent while the cable is still in.

    pyeasee throttles this endpoint, so Easee evidently rate-limits it. Call it
    on its own slow schedule rather than on the sampling tick.
    """
    # isoformat() of a naive datetime, which is what pyeasee passes: no offset
    # suffix. Converted to UTC first so the naive value still means one instant.
    def _stamp(value):
        if value.tzinfo is not None:
            value = value.astimezone(datetime_timezone.utc).replace(tzinfo=None)
        return value.strftime("%Y-%m-%dT%H:%M:%S")

    body = _request(
        f"/api/sessions/charger/{charger_id}/sessions/{_stamp(from_dt)}/{_stamp(to_dt)}",
        access_token=access_token,
        timeout=timeout,
    )
    if not isinstance(body, list):
        return []

    out = []
    for entry in body:
        connected = entry.get("carConnected")
        energy = entry.get("kiloWattHours")
        if not connected or energy is None:
            # A session with no start or no energy is nothing this can use, and
            # inventing a value for either would put a fiction in the history.
            continue
        try:
            energy = float(energy)
        except (TypeError, ValueError):
            continue
        out.append({
            "connected_at": connected,
            "disconnected_at": entry.get("carDisconnected") or None,
            "energy_kwh": energy,
        })
    return out


def get_hourly_usage(access_token, charger_id, from_dt, to_dt, timeout=30):
    """Energy the charger metered, hour by hour, between two instants.

    The third source, and the only one that can answer "when did the current
    actually flow" after the fact. `get_sessions` gives a session's total but
    not its shape, so a twelve-hour plug-in that charged for two reads as a
    twelve-hour trickle; the polled samples have the shape but are gone the
    moment the sampler stops. This endpoint has both, from Easee's own meter,
    and it can be asked about the past — which is what makes a gap in the
    polled history recoverable rather than merely regrettable.

    Path and parameter style from pyeasee's
    `get_hourly_consumption_between_dates`. Easee documents `from`/`to` as
    ISO8601 path parameters and the response as a bare array of
    `{from, to, totalEnergy}`, where totalEnergy is kWh. pyeasee's docstring
    says the range "seems to be" capped at a month, which is an observation
    rather than a documented limit — callers should chunk and not rely on a
    long range being honoured.

    Returns `[{"from": str, "to": str, "energy_kwh": float}]`, oldest first,
    skipping any entry without a start or a readable number. An hour Easee has
    no figure for is absent rather than zero: nothing was measured, which is
    not the same as nothing was delivered.
    """
    def _stamp(value):
        if value.tzinfo is not None:
            value = value.astimezone(datetime_timezone.utc).replace(tzinfo=None)
        return value.strftime("%Y-%m-%dT%H:%M:%S")

    body = _request(
        f"/api/chargers/{charger_id}/usage/hourly/{_stamp(from_dt)}/{_stamp(to_dt)}",
        access_token=access_token,
        timeout=timeout,
    )
    if not isinstance(body, list):
        return []

    out = []
    for entry in body:
        if not isinstance(entry, dict):
            continue
        started = entry.get("from")
        energy = entry.get("totalEnergy")
        if not started or energy is None:
            continue
        try:
            energy = float(energy)
        except (TypeError, ValueError):
            continue
        out.append({
            "from": started,
            "to": entry.get("to") or None,
            "energy_kwh": energy,
        })
    out.sort(key=lambda row: row["from"])
    return out
