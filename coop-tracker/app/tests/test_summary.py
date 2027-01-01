from datetime import datetime, timedelta


def test_summary_empty_db(client):
    body = client.get("/api/summary").get_json()
    assert body["eggs_today"] == 0
    assert body["eggs_available"] == 0
    assert body["revenue_total"] == 0
    assert body["net_total"] == 0


def test_summary_eggs_today_and_week(client):
    now = datetime.now()
    client.post("/api/log", json={"type": "egg", "count": 4, "ts": now.isoformat()})
    client.post(
        "/api/log",
        json={"type": "egg", "count": 2, "ts": (now - timedelta(days=1)).isoformat()},
    )
    body = client.get("/api/summary").get_json()
    assert body["eggs_today"] == 4
    assert body["eggs_week"] >= 4


def test_summary_eggs_available_subtracts_sold_and_used(client):
    client.post("/api/log", json={"type": "egg", "count": 10})
    client.post("/api/log", json={"type": "sale", "count": 3, "price": 9})
    client.post("/api/log", json={"type": "used", "count": 2})
    body = client.get("/api/summary").get_json()
    assert body["eggs_available"] == 5


def test_summary_month_param_scopes_finances(client):
    client.post(
        "/api/log", json={"type": "sale", "count": 1, "price": 5, "ts": "2026-01-15T10:00:00"}
    )
    client.post(
        "/api/log", json={"type": "sale", "count": 1, "price": 7, "ts": "2026-02-15T10:00:00"}
    )
    jan = client.get("/api/summary?month=2026-01").get_json()
    feb = client.get("/api/summary?month=2026-02").get_json()
    assert jan["revenue_month"] == 5
    assert jan["month"] == "2026-01"
    assert feb["revenue_month"] == 7


def test_summary_bad_month_param_falls_back_to_current(client):
    body = client.get("/api/summary?month=not-a-month").get_json()
    assert body["month"] == datetime.now().strftime("%Y-%m")


def test_summary_net_is_revenue_minus_cost(client):
    client.post(
        "/api/log", json={"type": "sale", "count": 1, "price": 10, "ts": "2026-03-01T10:00:00"}
    )
    client.post(
        "/api/log", json={"type": "expense", "cost": 4, "ts": "2026-03-02T10:00:00"}
    )
    body = client.get("/api/summary?month=2026-03").get_json()
    assert body["revenue_month"] == 10
    assert body["cost_month"] == 4
    assert body["net_month"] == 6


def test_summary_all_time_totals_span_every_month(client):
    client.post(
        "/api/log", json={"type": "sale", "count": 1, "price": 5, "ts": "2020-01-15T10:00:00"}
    )
    client.post(
        "/api/log", json={"type": "sale", "count": 1, "price": 7, "ts": "2026-06-15T10:00:00"}
    )
    client.post(
        "/api/log", json={"type": "expense", "cost": 4, "ts": "2021-03-01T10:00:00"}
    )
    body = client.get("/api/summary?month=2026-06").get_json()
    assert body["revenue_total"] == 12
    assert body["cost_total"] == 4
    assert body["net_total"] == 8
    assert body["revenue_month"] == 7  # scoped to June 2026 only


def test_summary_savings_zero_with_no_used_eggs(client):
    body = client.get("/api/summary").get_json()
    assert body["savings_month"] == 0
    assert body["savings_total"] == 0


def test_summary_savings_uses_default_price_per_egg(client):
    now = datetime.now()
    client.post("/api/log", json={"type": "used", "count": 6, "ts": now.isoformat()})
    body = client.get("/api/summary").get_json()
    assert body["savings_month"] == 6 * 2.5  # default price is 2.5/egg
    assert body["savings_total"] == 6 * 2.5


def test_summary_savings_respects_configured_price(client, set_options):
    set_options(supermarket_egg_price=3.5)
    client.post("/api/log", json={"type": "used", "count": 6})
    body = client.get("/api/summary").get_json()
    assert body["savings_month"] == 6 * 3.5


def test_summary_savings_only_counts_used_eggs_not_sold(client):
    client.post("/api/log", json={"type": "used", "count": 6})
    client.post("/api/log", json={"type": "sale", "count": 10, "price": 20})
    client.post("/api/log", json={"type": "egg", "count": 20})  # collected, not used or sold
    body = client.get("/api/summary").get_json()
    assert body["savings_month"] == 6 * 2.5


def test_summary_savings_month_scoped_separately_from_total(client):
    now = datetime.now()
    last_month = (now.replace(day=1) - timedelta(days=1))
    client.post("/api/log", json={"type": "used", "count": 6, "ts": now.isoformat()})
    client.post("/api/log", json={"type": "used", "count": 3, "ts": last_month.isoformat()})

    body = client.get("/api/summary").get_json()
    assert body["savings_month"] == 6 * 2.5
    assert body["savings_total"] == 9 * 2.5


def test_summary_savings_excludes_given_away_eggs(client):
    client.post("/api/log", json={"type": "used", "count": 6})
    client.post("/api/log", json={"type": "used", "count": 4, "given_away": True})
    body = client.get("/api/summary").get_json()
    assert body["savings_month"] == 6 * 2.5
    assert body["savings_total"] == 6 * 2.5


def test_summary_given_away_eggs_still_reduce_eggs_available(client):
    client.post("/api/log", json={"type": "egg", "count": 20})
    client.post("/api/log", json={"type": "used", "count": 4, "given_away": True})
    body = client.get("/api/summary").get_json()
    assert body["eggs_available"] == 16
    assert body["savings_total"] == 0


def test_summary_savings_given_away_false_counts_normally(client):
    client.post("/api/log", json={"type": "used", "count": 6, "given_away": False})
    body = client.get("/api/summary").get_json()
    assert body["savings_total"] == 6 * 2.5


def test_summary_savings_excludes_broken_eggs(client):
    """A broken egg kept nothing off the shopping list — you still have to buy
    one. Counting it as a saving would pay you for the breakage."""
    client.post("/api/log", json={"type": "used", "count": 6})
    client.post("/api/log", json={"type": "used", "count": 2, "broken": True})
    body = client.get("/api/summary").get_json()
    assert body["savings_month"] == 6 * 2.5
    assert body["savings_total"] == 6 * 2.5


def test_summary_savings_excludes_corrections(client):
    """A correction says the eggs were never there. Nothing was eaten, so
    nothing was saved."""
    client.post("/api/log", json={"type": "used", "count": 6})
    client.post("/api/log", json={"type": "used", "count": 3, "correction": True})
    body = client.get("/api/summary").get_json()
    assert body["savings_month"] == 6 * 2.5
    assert body["savings_total"] == 6 * 2.5


def test_summary_broken_eggs_still_reduce_eggs_available(client):
    """The egg is gone whatever became of it, and that is the whole point of
    logging the breakage rather than leaving it in the count."""
    client.post("/api/log", json={"type": "egg", "count": 20})
    client.post("/api/log", json={"type": "used", "count": 2, "broken": True})
    body = client.get("/api/summary").get_json()
    assert body["eggs_available"] == 18
    assert body["savings_total"] == 0


def test_summary_a_correction_reduces_eggs_available(client):
    client.post("/api/log", json={"type": "egg", "count": 20})
    client.post("/api/log", json={"type": "used", "count": 3, "correction": True})
    body = client.get("/api/summary").get_json()
    assert body["eggs_available"] == 17
    assert body["savings_total"] == 0


def test_summary_broken_and_correction_false_count_normally(client):
    """An explicit no is not a yes. Saving the sheet with the boxes untouched
    sends false, not null, and that must stay an ordinary omelette."""
    client.post(
        "/api/log",
        json={"type": "used", "count": 6, "given_away": False,
              "broken": False, "correction": False},
    )
    body = client.get("/api/summary").get_json()
    assert body["savings_total"] == 6 * 2.5


def test_summary_net_with_savings_ignores_broken_eggs(client):
    """The tile is built on the same figure, so it has to move with it."""
    client.post("/api/log", json={"type": "used", "count": 4})
    client.post("/api/log", json={"type": "used", "count": 4, "broken": True})
    body = client.get("/api/summary").get_json()
    assert body["net_with_savings_total"] == body["net_total"] + 4 * 2.5


# --- net once the eggs you ate count as money not spent ------------------------


def test_net_with_savings_adds_the_estimate_to_the_net(client):
    """A keeper who never sells an egg has a net that only ever falls, which
    says the flock is a pure cost — true of the bank account and false about
    the household."""
    now = datetime.now()
    client.post("/api/log", json={"type": "expense", "cost": 100, "ts": now.isoformat()})
    client.post("/api/log", json={"type": "used", "count": 20, "ts": now.isoformat()})
    body = client.get("/api/summary").get_json()

    assert body["net_month"] == -100, "the money that actually moved is unchanged"
    assert body["savings_month"] == 50  # 20 eggs at the default 2.5
    assert body["net_with_savings_month"] == -50
    assert body["net_with_savings_total"] == -50


def test_net_with_savings_can_be_positive_while_the_plain_net_is_not(client):
    """The whole reason for the tile: sales alone say one thing, the household
    another, and both are true."""
    now = datetime.now()
    client.post("/api/log", json={"type": "expense", "cost": 40, "ts": now.isoformat()})
    client.post("/api/log", json={"type": "used", "count": 20, "ts": now.isoformat()})
    body = client.get("/api/summary").get_json()
    assert body["net_month"] < 0 < body["net_with_savings_month"]


def test_net_with_savings_is_just_the_net_when_no_eggs_were_eaten(client):
    now = datetime.now()
    client.post("/api/log", json={"type": "sale", "count": 6, "price": 12, "ts": now.isoformat()})
    body = client.get("/api/summary").get_json()
    assert body["net_with_savings_month"] == body["net_month"] == 12


def test_net_with_savings_is_scoped_to_the_month_like_the_rest(client):
    client.post("/api/log", json={"type": "used", "count": 4, "ts": "2026-06-15T10:00:00"})
    client.post("/api/log", json={"type": "used", "count": 6, "ts": "2021-03-01T10:00:00"})
    body = client.get("/api/summary?month=2026-06").get_json()
    assert body["net_with_savings_month"] == 4 * 2.5
    assert body["net_with_savings_total"] == 10 * 2.5
