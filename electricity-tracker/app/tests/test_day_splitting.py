"""Splitting a charge across the days it actually ran over.

A session used to be filed whole under the day the cable went in, and the
daily chart and the monthly roll-up both bucketed on that one date. An
overnight plug-in — 22:40 on the 30th to 11:33 on the 31st, which is a
perfectly ordinary way to charge a car — put all of its energy on the 30th
and left the 31st reading zero. The charge was in the history the whole
time; the chart simply drew it on the wrong day.

These cover the split itself, the two aggregations that consume it, and the
invariant that keeps them honest: the day totals add up to the session total
no matter which costing path produced them.
"""
from datetime import date, datetime, timedelta, timezone

import pytest

import app as et

UTC = timezone.utc


def _utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def _flat(_hour):
    return 1.0


def _session(day, energy, cost, daily=None, partial=False, covers=None):
    return {
        "day": day,
        "energy_kwh": energy,
        "cost_dkk": cost,
        "cost_is_partial": partial,
        "cost_covers_kwh": energy if covers is None else covers,
        "daily": daily,
    }


# --- the bucket itself ------------------------------------------------------

def test_bucket_day_files_an_hour_under_the_local_date():
    per_day = {}
    # 23:30 UTC on the 30th is already 00:30 on the 31st in Copenhagen.
    et._bucket_day(per_day, _utc("2026-12-30T23:30:00"), 2.0, 3.0)
    assert list(per_day) == ["2026-12-31"]


def test_bucket_day_ignores_a_zero_reading():
    per_day = {}
    et._bucket_day(per_day, _utc("2026-12-30T10:00:00"), 0.0, 0.0)
    assert per_day == {}


def test_bucket_day_without_a_price_marks_the_day_unpriced():
    per_day = {}
    et._bucket_day(per_day, _utc("2026-12-30T10:00:00"), 2.0, None)
    assert et._rounded_days(per_day) == [
        {"day": "2026-12-30", "kwh": 2.0, "cost": None}
    ]


def test_bucket_day_is_a_no_op_when_nobody_asked_for_a_split():
    # The producers pass per_day=None on paths that do not want one; that must
    # not become a crash.
    et._bucket_day(None, _utc("2026-12-30T10:00:00"), 2.0, 3.0)


def test_rounded_days_returns_none_when_nothing_was_bucketed():
    assert et._rounded_days({}) is None


def test_rounded_days_is_ordered_oldest_first():
    per_day = {}
    et._bucket_day(per_day, _utc("2026-12-31T08:00:00"), 1.0, 1.0)
    et._bucket_day(per_day, _utc("2026-12-29T08:00:00"), 1.0, 1.0)
    assert [d["day"] for d in et._rounded_days(per_day)] == [
        "2026-12-29", "2026-12-31"]


# --- the even spread --------------------------------------------------------

def test_spread_splits_an_overnight_charge_at_local_midnight():
    per_day = {}
    et._spread_cost(_utc("2026-12-30T21:40:00"), _utc("2026-12-31T10:33:00"),
                    36.93, _flat, per_day=per_day)
    days = {d["day"]: d["kwh"] for d in et._rounded_days(per_day)}
    assert set(days) == {"2026-12-30", "2026-12-31"}
    # 22:40 to midnight is 1h20m of a 12h53m plug-in.
    assert days["2026-12-30"] == pytest.approx(3.82, abs=0.05)
    assert days["2026-12-31"] == pytest.approx(33.11, abs=0.05)


def test_spread_split_sums_to_the_session_energy():
    per_day = {}
    et._spread_cost(_utc("2026-12-30T21:40:00"), _utc("2026-12-31T10:33:00"),
                    36.93, _flat, per_day=per_day)
    assert sum(d["kwh"] for d in et._rounded_days(per_day)) == pytest.approx(36.93, abs=0.01)


def test_spread_keeps_a_same_day_charge_on_its_one_day():
    per_day = {}
    et._spread_cost(_utc("2026-12-20T07:35:00"), _utc("2026-12-20T10:29:00"),
                    29.81, _flat, per_day=per_day)
    assert [d["day"] for d in et._rounded_days(per_day)] == ["2026-12-20"]


def test_spread_still_returns_its_cost_when_no_split_was_asked_for():
    cost, covered = et._spread_cost(_utc("2026-12-20T07:00:00"),
                                    _utc("2026-12-20T09:00:00"), 10.0, _flat)
    assert cost == pytest.approx(10.0)
    assert covered == pytest.approx(10.0)


# --- the metered hours ------------------------------------------------------

def test_hourly_split_files_each_reading_under_its_own_day():
    # The map is keyed by the hour's ISO stamp, the way hourly_energy_map
    # builds it — not by a datetime.
    hourly = {
        _utc("2026-12-30T22:00:00").isoformat(): 3.0,
        _utc("2026-12-30T23:00:00").isoformat(): 4.0,   # 00:00 local on the 31st
        _utc("2026-12-31T00:00:00").isoformat(): 5.0,
    }
    per_day = {}
    et._cost_from_hourly(_utc("2026-12-30T21:40:00"), _utc("2026-12-31T10:33:00"),
                         _flat, hourly, set(), per_day=per_day)
    days = {d["day"]: d["kwh"] for d in et._rounded_days(per_day)}
    assert days == {"2026-12-30": 3.0, "2026-12-31": 9.0}


def test_hourly_split_skips_an_hour_another_session_already_claimed():
    stamp = _utc("2026-12-30T22:00:00").isoformat()
    per_day = {}
    et._cost_from_hourly(_utc("2026-12-30T21:40:00"), _utc("2026-12-31T02:00:00"),
                         _flat, {stamp: 3.0}, {stamp}, per_day=per_day)
    assert et._rounded_days(per_day) is None


# --- reading a split back ---------------------------------------------------

def test_session_days_falls_back_to_the_start_day():
    parts = et._session_days(_session("2026-12-30", 36.93, 49.49))
    assert parts == [{"day": "2026-12-30", "kwh": 36.93, "cost": 49.49}]


def test_session_days_passes_an_exact_split_through_untouched():
    daily = [{"day": "2026-12-30", "kwh": 4.0, "cost": 4.0},
             {"day": "2026-12-31", "kwh": 6.0, "cost": 6.0}]
    assert et._session_days(_session("2026-12-30", 10.0, 10.0, daily)) is daily


def test_session_days_scales_a_split_that_misses_energy_added_later():
    # A polled session topped up from Easee's own total: we metered 10 kWh of
    # a charge Easee says was 20. The shape is still the best one we have, so
    # it is stretched over the real total rather than thrown away.
    daily = [{"day": "2026-12-30", "kwh": 4.0, "cost": 4.0},
             {"day": "2026-12-31", "kwh": 6.0, "cost": 6.0}]
    parts = et._session_days(_session("2026-12-30", 20.0, 20.0, daily))
    assert [p["kwh"] for p in parts] == [8.0, 12.0]
    assert [p["cost"] for p in parts] == [8.0, 12.0]


def test_session_days_scaling_keeps_an_unpriced_day_unpriced():
    daily = [{"day": "2026-12-30", "kwh": 4.0, "cost": None},
             {"day": "2026-12-31", "kwh": 6.0, "cost": 6.0}]
    parts = et._session_days(_session("2026-12-30", 20.0, 20.0, daily))
    assert parts[0]["cost"] is None
    assert parts[1]["cost"] == 12.0


def test_session_days_falls_back_when_the_split_is_all_zero():
    daily = [{"day": "2026-12-30", "kwh": 0.0, "cost": 0.0}]
    parts = et._session_days(_session("2026-12-30", 5.0, 5.0, daily))
    assert parts == [{"day": "2026-12-30", "kwh": 5.0, "cost": 5.0}]


def test_session_days_always_sums_to_the_session_energy():
    daily = [{"day": "2026-12-30", "kwh": 1.0, "cost": 1.0},
             {"day": "2026-12-31", "kwh": 2.0, "cost": 2.0}]
    for energy in (3.0, 7.5, 0.4):
        parts = et._session_days(_session("2026-12-30", energy, 1.0, daily))
        assert sum(p["kwh"] for p in parts) == pytest.approx(energy)


# --- the daily chart --------------------------------------------------------

def test_daily_chart_puts_the_overnight_energy_on_the_second_day():
    daily = [{"day": "2026-12-30", "kwh": 3.82, "cost": 5.12},
             {"day": "2026-12-31", "kwh": 33.11, "cost": 44.36}]
    rows = et.easee_daily_charging([_session("2026-12-30", 36.93, 49.48, daily)],
                                   today=date(2026, 12, 31))
    by_day = {r["day"]: r for r in rows}
    assert by_day["2026-12-31"]["kwh"] == pytest.approx(33.11)
    assert by_day["2026-12-31"]["cost"] == pytest.approx(44.36)


def test_daily_chart_counts_the_charge_once_on_the_day_it_was_plugged_in():
    daily = [{"day": "2026-12-30", "kwh": 3.82, "cost": 5.12},
             {"day": "2026-12-31", "kwh": 33.11, "cost": 44.36}]
    rows = et.easee_daily_charging([_session("2026-12-30", 36.93, 49.48, daily)],
                                   today=date(2026, 12, 31))
    by_day = {r["day"]: r for r in rows}
    assert by_day["2026-12-30"]["sessions"] == 1
    assert by_day["2026-12-31"]["sessions"] == 0
    assert sum(r["sessions"] for r in rows) == 1


def test_daily_chart_is_unchanged_for_a_session_with_no_split():
    rows = et.easee_daily_charging([_session("2026-12-20", 29.81, 29.81)],
                                   today=date(2026, 12, 20))
    assert rows == [{"day": "2026-12-20", "kwh": 29.81, "cost": 29.81,
                     "cost_known": True, "sessions": 1}]


def test_daily_chart_marks_a_day_unknown_when_its_share_was_unpriced():
    daily = [{"day": "2026-12-30", "kwh": 4.0, "cost": None},
             {"day": "2026-12-31", "kwh": 6.0, "cost": 6.0}]
    rows = et.easee_daily_charging([_session("2026-12-30", 10.0, 6.0, daily)],
                                   today=date(2026, 12, 31))
    by_day = {r["day"]: r for r in rows}
    assert by_day["2026-12-30"]["cost_known"] is False
    assert by_day["2026-12-31"]["cost_known"] is True


def test_daily_chart_energy_total_is_preserved_across_the_split():
    daily = [{"day": "2026-12-30", "kwh": 3.82, "cost": 5.12},
             {"day": "2026-12-31", "kwh": 33.11, "cost": 44.36}]
    rows = et.easee_daily_charging([_session("2026-12-30", 36.93, 49.48, daily)],
                                   today=date(2026, 12, 31))
    assert sum(r["kwh"] for r in rows) == pytest.approx(36.93, abs=0.01)


# --- the monthly roll-up ----------------------------------------------------

def test_monthly_splits_a_charge_across_a_year_boundary():
    daily = [{"day": "2026-12-31", "kwh": 4.0, "cost": 4.0},
             {"day": "2027-01-01", "kwh": 6.0, "cost": 6.0}]
    out = et.easee_monthly_charging([_session("2026-12-31", 10.0, 10.0, daily)],
                                    today=date(2027, 1, 1))
    by_month = {m["month"]: m for m in out["months"]}
    assert set(by_month) == {"2026-12", "2027-01"}
    assert by_month["2026-12"]["energy_kwh"] == pytest.approx(4.0)
    assert by_month["2027-01"]["energy_kwh"] == pytest.approx(6.0)


def test_monthly_counts_a_split_charge_once_in_its_starting_month():
    daily = [{"day": "2026-12-31", "kwh": 4.0, "cost": 4.0},
             {"day": "2027-01-01", "kwh": 6.0, "cost": 6.0}]
    out = et.easee_monthly_charging([_session("2026-12-31", 10.0, 10.0, daily)],
                                    today=date(2027, 1, 1))
    by_month = {m["month"]: m for m in out["months"]}
    assert by_month["2026-12"]["sessions"] == 1
    assert by_month["2027-01"]["sessions"] == 0


def test_monthly_is_unchanged_for_a_session_with_no_split():
    out = et.easee_monthly_charging([_session("2026-12-20", 29.81, 29.81)],
                                    today=date(2026, 12, 20))
    assert [m["month"] for m in out["months"]] == ["2026-12"]
    assert out["months"][0]["energy_kwh"] == pytest.approx(29.81)
    assert out["months"][0]["sessions"] == 1


def test_monthly_partial_cost_still_poisons_both_months():
    daily = [{"day": "2026-12-31", "kwh": 4.0, "cost": 4.0},
             {"day": "2027-01-01", "kwh": 6.0, "cost": 6.0}]
    out = et.easee_monthly_charging(
        [_session("2026-12-31", 10.0, 10.0, daily, partial=True)],
        today=date(2027, 1, 1))
    assert all(m["cost_dkk"] is None for m in out["months"])


# --- review findings on PR #4 ----------------------------------------------
#
# Both sat in the same place: what happens when `daily` and `energy_kwh`
# disagree because something upstream changed one and not the other.

def test_daily_chart_refuses_a_partial_cost_the_way_monthly_does():
    # 20 kWh delivered, only 10 kWh of it ever priced. _session_days scales
    # cost by energy/metered, so reporting it would claim 20.00 kr of priced
    # energy where 10.00 kr was priced.
    session = _session("2026-12-30", 20.0, 10.0,
                       [{"day": "2026-12-30", "kwh": 4.0, "cost": 4.0},
                        {"day": "2026-12-31", "kwh": 6.0, "cost": 6.0}],
                       partial=True, covers=10.0)
    rows = et.easee_daily_charging([session], today=date(2026, 12, 31))
    assert all(r["cost_known"] is False for r in rows if r["kwh"])
    assert all(r["cost"] == 0 for r in rows)


def test_daily_and_monthly_agree_about_a_partial_cost():
    session = _session("2026-12-30", 20.0, 10.0,
                       [{"day": "2026-12-30", "kwh": 4.0, "cost": 4.0},
                        {"day": "2026-12-31", "kwh": 6.0, "cost": 6.0}],
                       partial=True, covers=10.0)
    rows = et.easee_daily_charging([session], today=date(2026, 12, 31))
    months = et.easee_monthly_charging([session], today=date(2026, 12, 31))
    assert all(r["cost_known"] is False for r in rows if r["kwh"])
    assert months["months"][0]["cost_dkk"] is None


def test_daily_chart_still_reports_a_fully_priced_split():
    # The guard above must not swallow the ordinary case.
    session = _session("2026-12-30", 10.0, 10.0,
                       [{"day": "2026-12-30", "kwh": 4.0, "cost": 4.0},
                        {"day": "2026-12-31", "kwh": 6.0, "cost": 6.0}])
    rows = {r["day"]: r for r in
            et.easee_daily_charging([session], today=date(2026, 12, 31))}
    assert rows["2026-12-31"]["cost_known"] is True
    assert rows["2026-12-31"]["cost"] == pytest.approx(6.0)


def _polled(ended_at, daily, energy, cost):
    return {"day": daily[0]["day"], "energy_kwh": energy, "cost_dkk": cost,
            "cost_covers_kwh": energy, "cost_is_partial": False,
            "ended_at": ended_at, "daily": daily, "daily_is_estimated": False}


def test_tail_energy_is_filed_on_the_day_its_cost_was_charged_to():
    # _reconcile_one prices the missing energy at the hour the polls stopped
    # in. The split has to follow, or cost and energy land on different days.
    session = _polled("2026-12-31T08:00:00+00:00",
                      [{"day": "2026-12-30", "kwh": 4.0, "cost": 4.0},
                       {"day": "2026-12-31", "kwh": 6.0, "cost": 6.0}],
                      10.0, 10.0)
    out = et._daily_with_tail(session, 5.0, 5.0)
    assert out == [{"day": "2026-12-30", "kwh": 4.0, "cost": 4.0},
                   {"day": "2026-12-31", "kwh": 11.0, "cost": 11.0}]


def test_tail_opens_a_new_day_when_the_polls_never_reached_it():
    session = _polled("2026-12-31T08:00:00+00:00",
                      [{"day": "2026-12-30", "kwh": 4.0, "cost": 4.0}],
                      4.0, 4.0)
    out = et._daily_with_tail(session, 6.0, 6.0)
    assert [d["day"] for d in out] == ["2026-12-30", "2026-12-31"]
    assert out[1]["kwh"] == 6.0


def test_tail_without_a_price_leaves_its_day_unpriced():
    session = _polled("2026-12-30T12:00:00+00:00",
                      [{"day": "2026-12-30", "kwh": 4.0, "cost": 4.0}],
                      4.0, 4.0)
    assert et._daily_with_tail(session, 6.0, None)[0]["cost"] is None


def test_tail_is_nothing_to_add_to_when_no_split_was_recorded():
    session = _polled("2026-12-30T12:00:00+00:00",
                      [{"day": "2026-12-30", "kwh": 4.0, "cost": 4.0}], 4.0, 4.0)
    session["daily"] = None
    assert et._daily_with_tail(session, 6.0, 6.0) is None


def test_reconcile_stops_calling_a_topped_up_split_measured():
    # 9.7x extrapolation from a 20-minute sample is not a reading, and the
    # flag said it was.
    session = _polled("2026-12-30T22:00:00+00:00",
                      [{"day": "2026-12-30", "kwh": 3.82, "cost": 5.12}],
                      3.82, 5.12)
    merged = et._reconcile_one(session, {"energy_kwh": 36.93}, lambda _h: 1.34)
    assert merged["daily_is_estimated"] is True


def test_reconcile_leaves_the_flag_alone_when_easee_agrees():
    session = _polled("2026-12-30T22:00:00+00:00",
                      [{"day": "2026-12-30", "kwh": 10.0, "cost": 10.0}],
                      10.0, 10.0)
    merged = et._reconcile_one(session, {"energy_kwh": 10.0}, lambda _h: 1.0)
    assert merged["daily_is_estimated"] is False


def test_reconcile_keeps_the_split_adding_up_to_the_merged_total():
    session = _polled("2026-12-31T08:00:00+00:00",
                      [{"day": "2026-12-30", "kwh": 4.0, "cost": 4.0},
                       {"day": "2026-12-31", "kwh": 6.0, "cost": 6.0}],
                      10.0, 10.0)
    merged = et._reconcile_one(session, {"energy_kwh": 25.0}, lambda _h: 1.0)
    parts = et._session_days(merged)
    assert sum(p["kwh"] for p in parts) == pytest.approx(25.0)


def test_reconcile_does_not_inflate_the_days_the_polls_did_cover():
    # Scaling used to stretch every metered day; the tail belongs to one day.
    session = _polled("2026-12-31T08:00:00+00:00",
                      [{"day": "2026-12-30", "kwh": 4.0, "cost": 4.0},
                       {"day": "2026-12-31", "kwh": 6.0, "cost": 6.0}],
                      10.0, 10.0)
    merged = et._reconcile_one(session, {"energy_kwh": 25.0}, lambda _h: 1.0)
    by_day = {p["day"]: p["kwh"] for p in et._session_days(merged)}
    assert by_day["2026-12-30"] == pytest.approx(4.0)
    assert by_day["2026-12-31"] == pytest.approx(21.0)


# --- the unpolled tail, spread over the span it actually covers -------------
#
# The case the first round of these tests missed entirely: a polled session
# that ENDS ON A DIFFERENT LOCAL DAY from the unplug. Every tail test above
# either ends on the same day as the unplug or already starts on the second
# one, so the prefix case — polls stopping partway through an overnight
# charge, which is the only case where `missing` is ever large — went
# unexercised while reading as though it were covered.

def _unplug(text):
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def _prefix_session():
    """Polls stop at 23:00 local on the 30th; the car is unplugged at 11:33
    the next morning. 3.82 kWh seen, 36.93 kWh actually delivered."""
    return {"day": "2026-12-30", "energy_kwh": 3.82, "cost_dkk": 5.12,
            "cost_covers_kwh": 3.82, "cost_is_partial": False,
            "ended_at": "2026-12-30T22:00:00+00:00",
            "daily": [{"day": "2026-12-30", "kwh": 3.82, "cost": 5.12}],
            "daily_is_estimated": False}


def test_tail_reaches_the_day_the_polls_never_saw():
    merged = et._reconcile_one(
        _prefix_session(),
        {"energy_kwh": 36.93, "_end": _unplug("2026-12-31T10:33:00")},
        lambda _h: 1.34)
    by_day = {p["day"]: p["kwh"] for p in et._session_days(merged)}
    assert by_day["2026-12-31"] > 30.0
    assert by_day["2026-12-30"] == pytest.approx(6.46, abs=0.05)


def test_tail_spread_still_sums_to_the_merged_total():
    merged = et._reconcile_one(
        _prefix_session(),
        {"energy_kwh": 36.93, "_end": _unplug("2026-12-31T10:33:00")},
        lambda _h: 1.34)
    assert sum(p["kwh"] for p in et._session_days(merged)) == pytest.approx(36.93, abs=0.01)


def test_tail_is_priced_hour_by_hour_not_all_at_the_closing_rate():
    # Cheap overnight, dear in the morning. Billing the whole tail at the
    # 23:00 rate would come to missing * 0.10.
    def price(hour):
        return 0.10 if hour.astimezone(et.LOCAL_TZ).hour < 6 else 3.00
    merged = et._reconcile_one(
        _prefix_session(),
        {"energy_kwh": 36.93, "_end": _unplug("2026-12-31T10:33:00")},
        price)
    missing = 36.93 - 3.82
    assert merged["cost_dkk"] > 5.12 + missing * 0.10 * 1.5


def test_tail_spread_marks_the_split_estimated():
    merged = et._reconcile_one(
        _prefix_session(),
        {"energy_kwh": 36.93, "_end": _unplug("2026-12-31T10:33:00")},
        lambda _h: 1.34)
    assert merged["daily_is_estimated"] is True


def test_tail_spread_does_not_disturb_the_polled_days_own_energy():
    # The 3.82 kWh actually metered on the 30th stays; only the tail's share
    # of that day is added on top.
    merged = et._reconcile_one(
        _prefix_session(),
        {"energy_kwh": 36.93, "_end": _unplug("2026-12-31T10:33:00")},
        lambda _h: 1.34)
    by_day = {p["day"]: p["kwh"] for p in et._session_days(merged)}
    assert by_day["2026-12-30"] > 3.82


def test_tail_falls_back_to_the_closing_hour_with_no_unplug_time():
    merged = et._reconcile_one(
        _prefix_session(), {"energy_kwh": 36.93, "_end": None}, lambda _h: 1.34)
    assert [p["day"] for p in et._session_days(merged)] == ["2026-12-30"]
    assert sum(p["kwh"] for p in et._session_days(merged)) == pytest.approx(36.93)


def test_tail_falls_back_when_the_unplug_is_not_after_the_last_poll():
    merged = et._reconcile_one(
        _prefix_session(),
        {"energy_kwh": 36.93, "_end": _unplug("2026-12-30T21:00:00")},
        lambda _h: 1.34)
    assert [p["day"] for p in et._session_days(merged)] == ["2026-12-30"]


def test_tail_with_unpriced_hours_keeps_the_energy_and_flags_partial_cost():
    merged = et._reconcile_one(
        _prefix_session(),
        {"energy_kwh": 36.93, "_end": _unplug("2026-12-31T10:33:00")},
        lambda _h: None)
    assert merged["energy_kwh"] == pytest.approx(36.93)
    assert merged["cost_is_partial"] is True
    by_day = {p["day"]: p["kwh"] for p in et._session_days(merged)}
    assert by_day["2026-12-31"] > 30.0


def test_an_unpriced_tail_is_kept_out_of_the_daily_cost():
    session = _prefix_session()
    merged = et._reconcile_one(
        session,
        {"energy_kwh": 36.93, "_end": _unplug("2026-12-31T10:33:00")},
        lambda _h: None)
    rows = et.easee_daily_charging([merged], today=date(2026, 12, 31))
    assert all(r["cost_known"] is False for r in rows if r["kwh"])


# --- folding extra energy into a split --------------------------------------

def test_daily_plus_merges_into_an_existing_day():
    out = et._daily_plus([{"day": "2026-12-30", "kwh": 4.0, "cost": 4.0}],
                         [{"day": "2026-12-30", "kwh": 2.0, "cost": 2.0}])
    assert out == [{"day": "2026-12-30", "kwh": 6.0, "cost": 6.0}]


def test_daily_plus_opens_new_days_and_keeps_them_ordered():
    out = et._daily_plus([{"day": "2026-12-31", "kwh": 4.0, "cost": 4.0}],
                         [{"day": "2026-12-29", "kwh": 1.0, "cost": 1.0}])
    assert [d["day"] for d in out] == ["2026-12-29", "2026-12-31"]


def test_daily_plus_unpriced_addition_unprices_the_day():
    out = et._daily_plus([{"day": "2026-12-30", "kwh": 4.0, "cost": 4.0}],
                         [{"day": "2026-12-30", "kwh": 2.0, "cost": None}])
    assert out[0]["cost"] is None


def test_daily_plus_has_nothing_to_fold_into_an_absent_split():
    assert et._daily_plus(None, [{"day": "2026-12-30", "kwh": 2.0, "cost": 2.0}]) is None
