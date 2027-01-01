"""Easee's hourly meter readings, and costing a charge from them.

Why this source exists at all: on 2026-09-01 Easee withdrew
`GET /api/chargers/{id}/state`, the endpoint the five-minute sampler was built
on. The add-on went on running — the failure is caught, logged and returned
from — so completed charges kept arriving from the session endpoint while the
shape of every one of them was lost. A session total with no shape is costed by
spreading the energy evenly from plug-in to unplug, and a car that charged for
two hours of a twelve-hour overnight plug-in is then billed for ten hours it
never drew.

Easee keeps hourly readings for about thirteen months and serves them from a
route that is still live, so the shape is recoverable after the fact. That is
what these cover: fetching the readings, storing them once per hour however
Easee formats the stamp, and preferring them over the spread when costing.
"""
from datetime import datetime, timedelta, timezone

import pytest

import app as et
import easee

UTC = timezone.utc
LOCAL = et.LOCAL_TZ


def _utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def _cloud(connected, disconnected, energy):
    return {
        "connected_at": connected,
        "disconnected_at": disconnected,
        "energy_kwh": energy,
        "_start": _utc(connected),
        "_end": _utc(disconnected) if disconnected else None,
    }


def _hours(start, values):
    """{hour_iso: kwh} the way hourly_energy_map returns it."""
    base = _utc(start)
    return {(base + timedelta(hours=i)).isoformat(): v for i, v in enumerate(values)}


NOW = _utc("2026-12-23T18:00:00")


# --- the API call -------------------------------------------------------------


def test_hourly_usage_reads_the_documented_shape(monkeypatch):
    """Easee documents a bare array of {from, to, totalEnergy}, kWh."""
    captured = {}

    def fake_request(path, **kwargs):
        captured["path"] = path
        return [
            {"from": "2026-12-22T01:00:00Z", "to": "2026-12-22T02:00:00Z", "totalEnergy": 10.5},
            {"from": "2026-12-22T02:00:00Z", "to": "2026-12-22T03:00:00Z", "totalEnergy": 7.25},
        ]

    monkeypatch.setattr(easee, "_request", fake_request)
    rows = easee.get_hourly_usage("tok", "EH123", _utc("2026-12-22T00:00:00"), _utc("2026-12-23T00:00:00"))

    assert captured["path"] == (
        "/api/chargers/EH123/usage/hourly/2026-12-22T00:00:00/2026-12-23T00:00:00"
    )
    assert [r["energy_kwh"] for r in rows] == [10.5, 7.25]


def test_hourly_usage_sorts_oldest_first(monkeypatch):
    monkeypatch.setattr(easee, "_request", lambda path, **kw: [
        {"from": "2026-12-22T05:00:00Z", "totalEnergy": 1.0},
        {"from": "2026-12-22T03:00:00Z", "totalEnergy": 2.0},
    ])
    rows = easee.get_hourly_usage("tok", "EH123", NOW - timedelta(days=1), NOW)
    assert [r["from"] for r in rows] == ["2026-12-22T03:00:00Z", "2026-12-22T05:00:00Z"]


def test_an_hour_with_no_reading_is_skipped_not_zeroed(monkeypatch):
    """Absent is not zero. An hour Easee has no figure for was not measured,
    which is a different claim from nothing having been delivered."""
    monkeypatch.setattr(easee, "_request", lambda path, **kw: [
        {"from": "2026-12-22T01:00:00Z", "totalEnergy": None},
        {"from": None, "totalEnergy": 4.0},
        {"from": "2026-12-22T03:00:00Z", "totalEnergy": "not a number"},
        {"from": "2026-12-22T04:00:00Z", "totalEnergy": 4.0},
    ])
    rows = easee.get_hourly_usage("tok", "EH123", NOW - timedelta(days=1), NOW)
    assert len(rows) == 1 and rows[0]["energy_kwh"] == 4.0


def test_a_non_list_response_is_no_hours(monkeypatch):
    monkeypatch.setattr(easee, "_request", lambda path, **kw: {"message": "nope"})
    assert easee.get_hourly_usage("tok", "EH123", NOW - timedelta(days=1), NOW) == []


# --- storage ------------------------------------------------------------------


def test_the_hour_key_is_normalised_whatever_easee_sends(conn):
    """Their stamps have arrived both with a Z and bare. Storing the key
    normalised means a re-fetch corrects an hour in place rather than adding a
    second row for the same hour under a different spelling."""
    et._store_hourly_usage(conn, "EH123", [
        {"from": "2026-12-22T01:00:00Z", "energy_kwh": 5.0},
        {"from": "2026-12-22T02:00:00", "energy_kwh": 6.0},
        {"from": "2026-12-22T03:17:42+00:00", "energy_kwh": 7.0},
    ], "stamp")
    conn.commit()
    rows = dict(conn.execute(
        "SELECT hour_utc, energy_kwh FROM easee_hourly_energy ORDER BY hour_utc").fetchall())
    assert list(rows) == [
        "2026-12-22T01:00:00+00:00",
        "2026-12-22T02:00:00+00:00",
        "2026-12-22T03:00:00+00:00",
    ]


def test_refetching_an_hour_corrects_it_rather_than_doubling_it(conn):
    et._store_hourly_usage(conn, "EH123", [{"from": "2026-12-22T01:00:00Z", "energy_kwh": 5.0}], "first")
    et._store_hourly_usage(conn, "EH123", [{"from": "2026-12-22T01:00:00Z", "energy_kwh": 5.4}], "second")
    conn.commit()
    rows = conn.execute("SELECT energy_kwh FROM easee_hourly_energy").fetchall()
    assert [r["energy_kwh"] for r in rows] == [5.4]


def test_an_unreadable_stamp_is_dropped_not_stored_under_a_wrong_hour(conn):
    stored = et._store_hourly_usage(conn, "EH123", [
        {"from": "whenever", "energy_kwh": 5.0},
        {"from": "2026-12-22T01:00:00Z", "energy_kwh": 6.0},
    ], "stamp")
    conn.commit()
    assert stored == 1


# --- backfill -----------------------------------------------------------------


def _configure_easee(set_options):
    set_options(easee_enabled=True, easee_username="u", easee_password="p",
                easee_charger_id="EH123")


def test_the_backfill_chunks_a_long_range(conn, set_options, monkeypatch):
    """pyeasee reports the range 'seems to be' capped at a month, so a
    four-month repair has to be asked for in pieces."""
    _configure_easee(set_options)
    monkeypatch.setattr(et, "_get_easee_access_token", lambda u, p: "tok")
    asked = []

    def fake_hourly(token, charger, start, end, **kw):
        asked.append((start, end))
        return [{"from": start.isoformat(), "energy_kwh": 1.0}]

    monkeypatch.setattr(easee, "get_hourly_usage", fake_hourly)
    result = et.backfill_easee_hourly(
        conn, et._read_options(), _utc("2026-09-01T00:00:00"), _utc("2026-12-31T00:00:00"), now=NOW)

    assert result["chunks"] == len(asked) > 1
    assert all((end - start).days <= et.EASEE_HOURLY_CHUNK_DAYS for start, end in asked)
    # Contiguous, with no hour falling between two chunks.
    for earlier, later in zip(asked, asked[1:]):
        assert earlier[1] == later[0]
    assert asked[-1][1] == _utc("2026-12-31T00:00:00")


def test_a_backfill_that_fails_partway_keeps_what_it_got(conn, set_options, monkeypatch):
    """Four months is a long way to get before failing, and throwing away
    three of them because the fourth broke helps nobody."""
    _configure_easee(set_options)
    monkeypatch.setattr(et, "_get_easee_access_token", lambda u, p: "tok")
    calls = {"n": 0}

    def flaky(token, charger, start, end, **kw):
        calls["n"] += 1
        if calls["n"] > 2:
            raise easee.EaseeError("HTTP 429: slow down")
        return [{"from": start.isoformat(), "energy_kwh": 3.0}]

    monkeypatch.setattr(easee, "get_hourly_usage", flaky)
    result = et.backfill_easee_hourly(
        conn, et._read_options(), _utc("2026-09-01T00:00:00"), _utc("2026-12-31T00:00:00"), now=NOW)

    assert "429" in result["error"]
    assert result["hours"] == 2
    assert conn.execute("SELECT COUNT(*) AS n FROM easee_hourly_energy").fetchone()["n"] == 2


def test_nothing_is_fetched_while_easee_is_off(conn, set_options, monkeypatch):
    set_options(easee_enabled=False)
    monkeypatch.setattr(easee, "get_hourly_usage", lambda *a, **kw: pytest.fail("should not call"))
    result = et.backfill_easee_hourly(conn, et._read_options(), NOW - timedelta(days=1), NOW, now=NOW)
    assert result["hours"] == 0 and result["error"]


# --- costing from the hours ---------------------------------------------------


def test_a_charge_is_costed_from_the_hours_it_actually_drew():
    """The case this whole source exists for. The cable was in for twelve
    hours; the car drew for three of them, overnight, when power was cheap.
    Spreading would price the other nine at the same rate and call an expensive
    evening the car slept through part of the bill."""
    cloud = _cloud("2026-12-22T20:00:00", "2026-12-23T08:00:00", 30.0)
    # Cheap at night, dear in the evening.
    price = lambda when: 0.50 if when.hour < 6 else 3.00
    hourly = _hours("2026-12-23T01:00:00", [10.0, 10.0, 10.0])

    [session] = et.reconcile_sessions([], [cloud], price, LOCAL, now_utc=NOW, hourly=hourly)

    assert session["cost_is_estimated"] is False
    assert session["metered_kwh"] == 30.0
    assert session["cost_dkk"] == pytest.approx(15.0)   # 30 kWh all at 0.50
    assert session["avg_dkk_kwh"] == pytest.approx(0.50)


def test_without_hourly_readings_it_still_spreads_and_says_so():
    cloud = _cloud("2026-12-22T20:00:00", "2026-12-23T08:00:00", 30.0)
    [session] = et.reconcile_sessions([], [cloud], lambda when: 1.00, LOCAL, now_utc=NOW, hourly={})
    assert session["cost_is_estimated"] is True
    assert session["metered_kwh"] is None


def test_an_hour_with_a_reading_but_no_price_makes_the_cost_partial():
    """The same refusal to guess the spread makes: an unpriced hour was
    measured but cannot be costed, and a cost covering less energy than was
    delivered has to say so rather than read as a cheap charge."""
    cloud = _cloud("2026-12-23T01:00:00", "2026-12-23T04:00:00", 30.0)
    price = lambda when: 2.00 if when.hour == 1 else None
    hourly = _hours("2026-12-23T01:00:00", [10.0, 10.0, 10.0])

    [session] = et.reconcile_sessions([], [cloud], price, LOCAL, now_utc=NOW, hourly=hourly)

    assert session["metered_kwh"] == 30.0
    assert session["cost_covers_kwh"] == 10.0
    assert session["cost_is_partial"] is True
    assert session["cost_dkk"] == pytest.approx(20.0)


def test_two_plug_ins_sharing_an_hour_do_not_both_bill_it():
    """Energy is metered per hour, not per session. Without a claim the same
    kWh would be paid for twice and the month would not add up."""
    first = _cloud("2026-12-23T01:00:00", "2026-12-23T02:30:00", 12.0)
    second = _cloud("2026-12-23T02:30:00", "2026-12-23T04:00:00", 8.0)
    hourly = _hours("2026-12-23T01:00:00", [10.0, 5.0, 5.0])

    sessions = et.reconcile_sessions([], [first, second], lambda when: 1.00, LOCAL,
                                     now_utc=NOW, hourly=hourly)
    billed = sum(s["metered_kwh"] or 0 for s in sessions)
    assert billed == 20.0  # the three hours once each, not 25


def test_the_session_total_stays_easees_even_when_the_hours_disagree():
    """The hourly rows cost the charge; they do not restate how much was
    delivered. Easee's session total is the authority on that, and a gap
    between the two is worth seeing rather than quietly reconciling away."""
    cloud = _cloud("2026-12-23T01:00:00", "2026-12-23T03:00:00", 20.0)
    hourly = _hours("2026-12-23T01:00:00", [9.0, 9.0])

    [session] = et.reconcile_sessions([], [cloud], lambda when: 1.00, LOCAL,
                                      now_utc=NOW, hourly=hourly)
    assert session["energy_kwh"] == 20.0
    assert session["metered_kwh"] == 18.0
    assert session["cost_is_partial"] is True


def test_a_polled_session_is_not_touched_by_the_hourly_readings():
    """Where the polls saw the charge, they already have its shape at five
    times the resolution. The hours are for the gap, not for second-guessing."""
    polled = {
        "started_at": _utc("2026-12-23T01:00:00").isoformat(),
        "ended_at": _utc("2026-12-23T03:00:00").isoformat(),
        "day": "2026-12-23", "energy_kwh": 20.0, "cost_dkk": 40.0,
        "avg_dkk_kwh": 2.0, "duration_minutes": 120, "cost_covers_kwh": 20.0,
        "cost_is_partial": False, "ongoing": False,
    }
    cloud = _cloud("2026-12-23T00:55:00", "2026-12-23T03:05:00", 20.0)
    hourly = _hours("2026-12-23T01:00:00", [9.0, 9.0])

    [session] = et.reconcile_sessions([polled], [cloud], lambda when: 1.00, LOCAL,
                                      now_utc=NOW, hourly=hourly)
    assert session["energy_source"] == "easee"
    assert session.get("metered_kwh") is None


# --- the tick and the endpoint ------------------------------------------------


def test_the_hourly_sync_stores_what_easee_returns(conn, set_options, monkeypatch):
    _configure_easee(set_options)
    monkeypatch.setattr(et, "_get_easee_access_token", lambda u, p: "tok")
    monkeypatch.setattr(easee, "get_hourly_usage", lambda *a, **kw: [
        {"from": "2026-12-23T01:00:00Z", "energy_kwh": 4.0},
        {"from": "2026-12-23T02:00:00Z", "energy_kwh": 6.0},
    ])
    et.sync_easee_hourly(conn, et._read_options(), now=NOW)
    rows = conn.execute("SELECT SUM(energy_kwh) AS total FROM easee_hourly_energy").fetchone()
    assert rows["total"] == 10.0
    assert et._get_app_state(conn, "last_easee_hourly_sync")


def test_the_hourly_sync_is_throttled(conn, set_options, monkeypatch):
    """Settled hours do not change, so re-asking every tick would spend an
    undocumented rate limit on nothing."""
    _configure_easee(set_options)
    monkeypatch.setattr(et, "_get_easee_access_token", lambda u, p: "tok")
    calls = {"n": 0}

    def counted(*a, **kw):
        calls["n"] += 1
        return []

    monkeypatch.setattr(easee, "get_hourly_usage", counted)
    et.sync_easee_hourly(conn, et._read_options(), now=NOW)
    et.sync_easee_hourly(conn, et._read_options(), now=NOW + timedelta(minutes=5))
    assert calls["n"] == 1
    et.sync_easee_hourly(conn, et._read_options(), now=NOW + timedelta(seconds=
        et.EASEE_HOURLY_SYNC_INTERVAL_SECONDS + 1))
    assert calls["n"] == 2


def test_force_ignores_the_throttle(conn, set_options, monkeypatch):
    _configure_easee(set_options)
    monkeypatch.setattr(et, "_get_easee_access_token", lambda u, p: "tok")
    calls = {"n": 0}
    monkeypatch.setattr(easee, "get_hourly_usage",
                        lambda *a, **kw: calls.__setitem__("n", calls["n"] + 1) or [])
    et.sync_easee_hourly(conn, et._read_options(), now=NOW)
    et.sync_easee_hourly(conn, et._read_options(), now=NOW, force=True)
    assert calls["n"] == 2


def test_the_hourly_sync_does_nothing_while_easee_is_off(conn, set_options, monkeypatch):
    set_options(easee_enabled=False)
    monkeypatch.setattr(easee, "get_hourly_usage", lambda *a, **kw: pytest.fail("should not call"))
    et.sync_easee_hourly(conn, et._read_options(), now=NOW)


def test_a_failing_hourly_fetch_leaves_the_table_alone(conn, set_options, monkeypatch):
    _configure_easee(set_options)
    monkeypatch.setattr(et, "_get_easee_access_token", lambda u, p: "tok")

    def boom(*a, **kw):
        raise easee.EaseeError("HTTP 403: gone")

    monkeypatch.setattr(easee, "get_hourly_usage", boom)
    et.sync_easee_hourly(conn, et._read_options(), now=NOW)
    assert conn.execute("SELECT COUNT(*) AS n FROM easee_hourly_energy").fetchone()["n"] == 0
    # No stamp either: a failed sync must not look like a successful one, or
    # the throttle would hold off the retry for an hour.
    assert et._get_app_state(conn, "last_easee_hourly_sync") is None


def test_the_sync_stops_when_no_charger_can_be_resolved(conn, set_options, monkeypatch):
    _configure_easee(set_options)
    set_options(easee_enabled=True, easee_username="u", easee_password="p")
    monkeypatch.setattr(et, "_get_easee_access_token", lambda u, p: "tok")
    monkeypatch.setattr(et, "_resolve_easee_charger_id", lambda t, c: None)
    monkeypatch.setattr(easee, "get_hourly_usage", lambda *a, **kw: pytest.fail("should not call"))
    et.sync_easee_hourly(conn, et._read_options(), now=NOW)


def test_the_backfill_endpoint_defaults_to_the_gap(client, conn, set_options, monkeypatch):
    """The hole is, by definition, everything after the last polled sample."""
    _configure_easee(set_options)
    conn.execute(
        "INSERT INTO easee_samples (ts_utc, charger_id, status, fetched_at) VALUES (?, ?, ?, ?)",
        ("2026-09-01T10:13:14+00:00", "EH123", "COMPLETED", "2026-09-01T10:13:14+00:00"))
    conn.commit()
    monkeypatch.setattr(et, "_get_easee_access_token", lambda u, p: "tok")
    asked = []

    def fake(token, charger, start, end, **kw):
        asked.append(start)
        return []

    monkeypatch.setattr(easee, "get_hourly_usage", fake)
    res = client.post("/api/easee/backfill-hourly", json={})
    assert res.status_code == 200 and res.get_json()["ok"] is True
    assert asked[0].isoformat().startswith("2026-09-01T10")


def test_the_backfill_endpoint_rejects_a_backwards_range(client, set_options):
    _configure_easee(set_options)
    res = client.post("/api/easee/backfill-hourly",
                      json={"from": "2026-12-02T00:00:00Z", "to": "2026-12-01T00:00:00Z"})
    assert res.status_code == 400
    assert "before" in res.get_json()["error"]


def test_the_backfill_endpoint_refuses_beyond_easees_retention(client, set_options):
    """Easee keeps about thirteen months. Asking for 2019 is a wasted round
    trip, and an empty result would read as 'there was no charging'."""
    _configure_easee(set_options)
    res = client.post("/api/easee/backfill-hourly", json={"from": "2019-01-01T00:00:00Z"})
    assert res.status_code == 400
    assert "13 months" in res.get_json()["error"]


def test_the_backfill_endpoint_reports_a_refusal_from_easee(client, set_options, monkeypatch):
    _configure_easee(set_options)
    monkeypatch.setattr(et, "_get_easee_access_token", lambda u, p: "tok")

    def boom(*a, **kw):
        raise easee.EaseeError("HTTP 429: slow down")

    monkeypatch.setattr(easee, "get_hourly_usage", boom)
    res = client.post("/api/easee/backfill-hourly",
                      json={"from": (NOW - timedelta(days=2)).isoformat()})
    assert res.status_code == 502
    assert res.get_json()["ok"] is False and "429" in res.get_json()["error"]


def test_the_backfill_endpoint_says_when_easee_is_not_configured(client, set_options):
    set_options(easee_enabled=False)
    res = client.post("/api/easee/backfill-hourly", json={})
    assert res.status_code == 502 and res.get_json()["ok"] is False
