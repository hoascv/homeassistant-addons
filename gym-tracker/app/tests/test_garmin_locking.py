"""The Garmin sync must not hold SQLite's write lock across its HTTP calls.

SQLite takes the write lock at a connection's first write and holds it until
commit. _garmin_do_sync used to commit once, at the very end, so a single
transaction spanned every fetch in the sync — seven wellness days, the
backfill, activities, and up to eight heart-rate days. A request thread trying
to write meanwhile waited out Python's 5-second busy timeout and then raised
"database is locked", so logging a workout during a sync hung and failed.

These tests assert the structural property rather than race against a clock:
at the moment garmin_client is asked to fetch anything, a second connection
must be able to write. That is what "the lock is not held across the call"
means, and it fails deterministically against the old one-commit version.
"""
import sqlite3

import app as gymapp


class _FakeClient:
    pass


def _writes_from_another_connection(db_path):
    """True if a second connection can write right now.

    timeout=0 so this answers immediately instead of waiting out the busy
    timeout — the question is whether the lock is held, not for how long.
    """
    other = sqlite3.connect(db_path, timeout=0)
    try:
        other.execute(
            "INSERT INTO weight_logs (ts, weight_kg) VALUES ('2026-01-01T00:00:00', 80.0)"
        )
        other.commit()
        return True
    except sqlite3.OperationalError as exc:
        # Only a lock counts as a "no". Anything else — a column this probe got
        # wrong, say — must surface rather than be reported as contention, which
        # is exactly how the first draft of this file lied to itself.
        if "lock" not in str(exc).lower() and "busy" not in str(exc).lower():
            raise
        return False
    finally:
        other.close()


def _patch_with_probe(monkeypatch, db_path, blocked):
    """Canned Garmin data, with every fetch recording whether the database was
    writable at the moment it was called."""

    def _probe(label):
        if not _writes_from_another_connection(db_path):
            blocked.append(label)

    fields = {k: 1 for k in gymapp.GARMIN_DAY_METRICS}

    def _fetch_day(client, day):
        _probe(f"fetch_day {day}")
        return dict(fields)

    def _fetch_activities(client, start, end):
        _probe("fetch_activities")
        return []

    def _fetch_heart_rate_series(client, day):
        _probe(f"fetch_heart_rate_series {day}")
        return [[0, 100]]

    monkeypatch.setattr(gymapp.garmin_client, "is_connected", lambda: True)
    monkeypatch.setattr(gymapp.garmin_client, "get_client", lambda: _FakeClient())
    monkeypatch.setattr(gymapp.garmin_client, "fetch_day", _fetch_day)
    monkeypatch.setattr(gymapp.garmin_client, "fetch_activities", _fetch_activities)
    monkeypatch.setattr(
        gymapp.garmin_client, "fetch_heart_rate_series", _fetch_heart_rate_series
    )
    monkeypatch.setattr(gymapp.garmin_client, "device_last_upload", lambda client: "up-1")


def test_the_database_stays_writable_through_a_whole_sync(monkeypatch, conn, db_path):
    blocked = []
    _patch_with_probe(monkeypatch, db_path, blocked)

    gymapp._garmin_do_sync(conn)

    assert blocked == [], (
        "the write lock was held across these Garmin calls, so a workout "
        f"logged during a sync would fail: {blocked}"
    )


def test_the_database_stays_writable_through_the_heart_rate_pass(
    monkeypatch, conn, db_path
):
    """The heart-rate pass fetches a series per day inside its own loop, so it
    needs a commit point of its own rather than inheriting one from the caller.

    Two days of logged exercises, because that is what makes the loop iterate:
    with one day there is a single fetch and nothing written before it, so a
    missing commit point does not show.
    """
    from datetime import date, timedelta

    today = date.today()
    yesterday = today - timedelta(days=1)
    conn.execute("INSERT OR IGNORE INTO exercises (id, name) VALUES (1, 'Push-up')")
    for day in (today, yesterday):
        conn.execute(
            "INSERT INTO workout_logs (ts, exercise_id, sets, reps, duration_sec, source, ts_exact) "
            "VALUES (?, 1, 3, 15, ?, 'manual', 1)",
            (f"{day.isoformat()}T18:42:00", 12 * 60),
        )
    conn.commit()

    blocked = []
    _patch_with_probe(monkeypatch, db_path, blocked)

    gymapp._garmin_sync_heart_rates(conn, _FakeClient(), today, "up-1")
    conn.commit()

    assert blocked == [], f"write lock held across a heart-rate fetch: {blocked}"


def test_a_sync_that_fails_partway_keeps_the_days_it_already_got(monkeypatch, conn):
    """The flip side of staged commits, and the reason they are safe: the writes
    are idempotent upserts, so partial progress beats rolling seven days back
    because the eighth call failed.

    Not a regression test — this held before the commit points too, though only
    by accident: the failure path writes garmin_last_error through
    _set_app_state, which commits, carrying the pending days with it. Pinned
    here so the behaviour is intended rather than incidental.
    """
    fields = {k: 1 for k in gymapp.GARMIN_DAY_METRICS}
    calls = []

    def _fetch_day(client, day):
        calls.append(day)
        if len(calls) > 3:
            raise RuntimeError("Garmin went away")
        return dict(fields)

    monkeypatch.setattr(gymapp.garmin_client, "is_connected", lambda: True)
    monkeypatch.setattr(gymapp.garmin_client, "get_client", lambda: _FakeClient())
    monkeypatch.setattr(gymapp.garmin_client, "fetch_day", _fetch_day)
    monkeypatch.setattr(gymapp.garmin_client, "device_last_upload", lambda client: "up-1")

    try:
        gymapp._garmin_do_sync(conn)
    except RuntimeError:
        pass

    stored = conn.execute("SELECT COUNT(*) AS n FROM garmin_daily").fetchone()["n"]
    assert stored == 3, f"expected the 3 days fetched before the failure, got {stored}"
