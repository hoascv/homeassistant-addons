"""Tariffs that change on a date, and history priced at the rates of its time.

The add-on held one set of tariffs and applied them to every hour it had ever
recorded. That was invisible until a rate actually moved: Elektrus roughly
doubled Nettarif C on 2027-01-01 — the evening band went from 40.79 to 83.50
øre including VAT — and entering the new figures repriced the whole of 2026
at them. Nothing warned, because nothing in the model knew a tariff has a
date.

These cover recording a period, resolving an hour to the rates in force then,
and the deliberate fallback: an hour earlier than every recorded period is
priced at the current settings, exactly as the add-on did before periods
existed.
"""
from datetime import date, datetime

import pytest

import app as electricityapp


OLD = {"grid_tariff_low": 0.03832, "grid_tariff_normal": 0.1088,
       "grid_tariff_high": 0.32632}
NEW = {"grid_tariff_low": 0.0742, "grid_tariff_normal": 0.2227,
       "grid_tariff_high": 0.668}
BASE = {
    "grid_tariff_low": 0.0, "grid_tariff_normal": 0.0, "grid_tariff_high": 0.0,
    "grid_tariff_low_start": "00:00", "grid_tariff_low_end": "06:00",
    "grid_tariff_high_start": "17:00", "grid_tariff_high_end": "21:00",
    "grid_tariff_high_weekdays": "", "grid_tariff_high_months": "",
    "transmission_tariff": 0.105, "electricity_tax": 0.008, "vat_rate": 0.25,
    "supplier_markup": 0.0,
}


def _period(valid_from, values, note=None):
    return {"valid_from": valid_from, "note": note, **values}


# --- resolving ------------------------------------------------------------

def test_no_periods_leaves_every_hour_on_the_current_settings():
    at = electricityapp.tariff_resolver(BASE, [])
    assert at(datetime(2026, 6, 1, 12)) is BASE
    assert at(datetime(2027, 6, 1, 12)) is BASE


def test_an_hour_is_priced_at_the_rates_in_force_that_day():
    at = electricityapp.tariff_resolver(BASE, [
        _period("2024-01-01", OLD), _period("2027-01-01", NEW)])
    assert at(datetime(2026, 12, 31, 18))["grid_tariff_high"] == OLD["grid_tariff_high"]
    assert at(datetime(2027, 1, 1, 18))["grid_tariff_high"] == NEW["grid_tariff_high"]


def test_the_change_takes_effect_from_the_first_moment_of_its_date():
    at = electricityapp.tariff_resolver(BASE, [
        _period("2024-01-01", OLD), _period("2027-01-01", NEW)])
    assert at(datetime(2026, 12, 31, 23, 59))["grid_tariff_low"] == OLD["grid_tariff_low"]
    assert at(datetime(2027, 1, 1, 0, 0))["grid_tariff_low"] == NEW["grid_tariff_low"]


def test_an_hour_before_every_period_falls_back_to_the_settings():
    at = electricityapp.tariff_resolver(BASE, [_period("2027-01-01", NEW)])
    assert at(datetime(2026, 5, 1, 12))["grid_tariff_high"] == BASE["grid_tariff_high"]


def test_a_period_only_overrides_what_it_records():
    # A period that notes one changed rate must not blank the rest.
    at = electricityapp.tariff_resolver(BASE, [
        _period("2027-01-01", {"grid_tariff_high": 0.668})])
    resolved = at(datetime(2027, 1, 2, 18))
    assert resolved["grid_tariff_high"] == 0.668
    assert resolved["transmission_tariff"] == BASE["transmission_tariff"]
    assert resolved["vat_rate"] == BASE["vat_rate"]


def test_the_newest_applicable_period_wins():
    at = electricityapp.tariff_resolver(BASE, [
        _period("2024-01-01", OLD),
        _period("2026-06-01", {"grid_tariff_high": 0.5}),
        _period("2027-01-01", NEW)])
    assert at(datetime(2026, 8, 1, 18))["grid_tariff_high"] == 0.5


def test_resolving_does_not_mutate_the_settings_it_was_given():
    base = dict(BASE)
    at = electricityapp.tariff_resolver(base, [_period("2024-01-01", NEW)])
    at(datetime(2026, 1, 1, 18))
    assert base == BASE


# --- what it is actually for ----------------------------------------------

def test_december_is_not_repriced_by_januarys_increase():
    at = electricityapp.tariff_resolver(BASE, [
        _period("2024-01-01", OLD), _period("2027-01-01", NEW)])
    dec = datetime(2026, 12, 15, 18)
    jan = datetime(2027, 1, 15, 18)
    dec_total, _ = electricityapp.compute_total_price(0.50, dec, at(dec))
    jan_total, _ = electricityapp.compute_total_price(0.50, jan, at(jan))
    # The evening band more than doubled, so the same spot hour must not cost
    # the same in both months.
    assert jan_total > dec_total + 0.40
    assert dec_total == pytest.approx((0.50 + 0.32632 + 0.105 + 0.008) * 1.25)


# --- storing --------------------------------------------------------------

def test_periods_round_trip_through_the_database(conn):
    conn.execute(
        "INSERT INTO tariff_periods (valid_from, grid_tariff_high, created_at) "
        "VALUES (?, ?, ?)", ("2027-01-01", 0.668, "2027-01-02T00:00:00+00:00"))
    conn.commit()
    periods = electricityapp.load_tariff_periods(conn)
    assert len(periods) == 1
    assert periods[0]["valid_from"] == "2027-01-01"
    assert periods[0]["grid_tariff_high"] == 0.668
    # Unset columns are absent rather than None, so they fall through.
    assert "transmission_tariff" not in periods[0]


def test_periods_come_back_oldest_first(conn):
    for day in ("2027-01-01", "2024-01-01", "2026-06-01"):
        conn.execute("INSERT INTO tariff_periods (valid_from, grid_tariff_high, created_at) "
                     "VALUES (?, ?, ?)", (day, 0.1, "x"))
    conn.commit()
    assert [p["valid_from"] for p in electricityapp.load_tariff_periods(conn)] == [
        "2024-01-01", "2026-06-01", "2027-01-01"]


# --- the API --------------------------------------------------------------

def test_posting_a_period_records_it(client):
    res = client.post("/api/tariff-periods",
                      json={"valid_from": "2027-01-01", "grid_tariff_high": 0.668,
                            "note": "Elektrus new rates"})
    assert res.status_code == 200
    assert res.get_json()["periods"][0]["grid_tariff_high"] == 0.668


def test_posting_the_same_date_corrects_it_rather_than_duplicating(client):
    client.post("/api/tariff-periods", json={"valid_from": "2027-01-01", "grid_tariff_high": 0.5})
    res = client.post("/api/tariff-periods", json={"valid_from": "2027-01-01", "grid_tariff_high": 0.668})
    periods = res.get_json()["periods"]
    assert len(periods) == 1
    assert periods[0]["grid_tariff_high"] == 0.668


def test_a_period_needs_a_real_date(client):
    res = client.post("/api/tariff-periods", json={"valid_from": "soon", "grid_tariff_high": 0.5})
    assert res.status_code == 400


def test_a_period_has_to_set_something(client):
    res = client.post("/api/tariff-periods", json={"valid_from": "2027-01-01"})
    assert res.status_code == 400


def test_a_tariff_value_has_to_be_a_number(client):
    res = client.post("/api/tariff-periods",
                      json={"valid_from": "2027-01-01", "grid_tariff_high": "dear"})
    assert res.status_code == 400


def test_listing_reports_the_fallback_used_before_the_first_period(client, set_options):
    set_options(transmission_tariff=0.105, electricity_tax=0.008)
    body = client.get("/api/tariff-periods").get_json()
    assert body["fallback"]["transmission_tariff"] == 0.105
    assert "grid_tariff_high" in body["fields"]


def test_a_period_can_be_deleted(client):
    client.post("/api/tariff-periods", json={"valid_from": "2027-01-01", "grid_tariff_high": 0.668})
    assert client.delete("/api/tariff-periods/2027-01-01").status_code == 200
    assert client.get("/api/tariff-periods").get_json()["periods"] == []


def test_deleting_a_date_with_no_period_is_a_404(client):
    assert client.delete("/api/tariff-periods/2027-01-01").status_code == 404


# --- the pricing path, which is the only place any of this matters --------

def _seed_price(conn, time_dk, spot=0.50, price_area="DK2"):
    conn.execute(
        "INSERT INTO prices (time_dk, price_area, spot_price_dkk_kwh, fetched_at) "
        "VALUES (?, ?, ?, ?)", (time_dk, price_area, spot, "2027-01-02T00:00:00+00:00"))


def _price_at(conn, time_dk, opts):
    start = datetime.fromisoformat(time_dk).replace(hour=0, minute=0)
    rows = electricityapp.quarter_prices_with_total(
        conn, start, start.replace(hour=23, minute=59), "DK2", opts)
    return next(r["total_dkk_kwh"] for r in rows if r["time_dk"] == time_dk)


def test_the_pricing_path_uses_the_period_in_force(conn):
    _seed_price(conn, "2026-12-15T18:00:00")
    _seed_price(conn, "2027-01-15T18:00:00")
    for day, values in (("2024-01-01", OLD), ("2027-01-01", NEW)):
        conn.execute(
            "INSERT INTO tariff_periods (valid_from, grid_tariff_low, "
            "grid_tariff_normal, grid_tariff_high, created_at) VALUES (?, ?, ?, ?, ?)",
            (day, values["grid_tariff_low"], values["grid_tariff_normal"],
             values["grid_tariff_high"], "x"))
    conn.commit()
    december = _price_at(conn, "2026-12-15T18:00:00", BASE)
    january = _price_at(conn, "2027-01-15T18:00:00", BASE)
    assert december == pytest.approx((0.50 + 0.32632 + 0.105 + 0.008) * 1.25, abs=1e-4)   # the endpoint rounds to 4 decimals
    assert january == pytest.approx((0.50 + 0.668 + 0.105 + 0.008) * 1.25, abs=1e-4)   # the endpoint rounds to 4 decimals


def test_the_pricing_path_is_unchanged_when_no_periods_are_recorded(conn):
    # The regression that matters most: every existing install has an empty
    # table and must price exactly as it did before.
    _seed_price(conn, "2026-12-15T18:00:00")
    conn.commit()
    opts = {**BASE, "grid_tariff_high": 0.2965}
    assert _price_at(conn, "2026-12-15T18:00:00", opts) == pytest.approx(
        (0.50 + 0.2965 + 0.105 + 0.008) * 1.25, abs=1e-4)   # the endpoint rounds to 4 decimals
