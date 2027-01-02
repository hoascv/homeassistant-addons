"""What an egg actually cost, per calendar year.

The app could say what the eggs were worth — eggs eaten times the supermarket
price, which is Est. savings — but never what they cost. That is the half of
the sum that can tell you the hens are not paying for themselves, and without
it the Finances tab only ever reports good news.

Costs are `expense.cost`, the same definition the tiles and both money charts
use, so the four cannot disagree about what went out.
"""


def _log(client, kind, ts, **fields):
    res = client.post("/api/log", json={"type": kind, "ts": ts, **fields})
    assert res.status_code in (200, 201), res.get_json()


def _years(client):
    return client.get("/api/egg-cost-by-year").get_json()["years"]


def _by_year(client):
    return {row["year"]: row for row in _years(client)}


# --- the arithmetic -------------------------------------------------------

def test_cost_per_egg_is_what_went_out_over_what_was_laid(client):
    _log(client, "egg", "2026-03-01T08:00:00", count=100)
    _log(client, "expense", "2026-04-01T08:00:00", cost=250.0)
    row = _by_year(client)["2026"]
    assert row["eggs"] == 100
    assert row["costs"] == 250.0
    assert row["cost_per_egg"] == 2.5


def test_each_year_is_counted_on_its_own(client):
    _log(client, "egg", "2025-03-01T08:00:00", count=100)
    _log(client, "expense", "2025-04-01T08:00:00", cost=400.0)
    _log(client, "egg", "2026-03-01T08:00:00", count=200)
    _log(client, "expense", "2026-04-01T08:00:00", cost=200.0)
    years = _by_year(client)
    assert years["2025"]["cost_per_egg"] == 4.0
    assert years["2026"]["cost_per_egg"] == 1.0


def test_years_come_back_newest_first(client):
    _log(client, "egg", "2024-03-01T08:00:00", count=10)
    _log(client, "egg", "2026-03-01T08:00:00", count=10)
    _log(client, "egg", "2025-03-01T08:00:00", count=10)
    assert [row["year"] for row in _years(client)] == ["2026", "2025", "2024"]


def test_several_entries_in_a_year_are_summed(client):
    _log(client, "egg", "2026-03-01T08:00:00", count=30)
    _log(client, "egg", "2026-04-01T08:00:00", count=70)
    _log(client, "expense", "2026-03-02T08:00:00", cost=100.0)
    _log(client, "expense", "2026-05-02T08:00:00", cost=150.0)
    row = _by_year(client)["2026"]
    assert row["eggs"] == 100
    assert row["cost_per_egg"] == 2.5


# --- the comparison that is the point -------------------------------------

def test_an_egg_under_the_shop_price_reads_as_cheaper(client, set_options):
    set_options(supermarket_egg_price=2.5)
    _log(client, "egg", "2026-03-01T08:00:00", count=100)
    _log(client, "expense", "2026-04-01T08:00:00", cost=150.0)
    row = _by_year(client)["2026"]
    assert row["cost_per_egg"] == 1.5
    assert row["cheaper_than_shop"] is True
    assert row["vs_shop"] == -1.0


def test_an_egg_over_the_shop_price_reads_as_dearer(client, set_options):
    set_options(supermarket_egg_price=2.5)
    _log(client, "egg", "2026-03-01T08:00:00", count=100)
    _log(client, "expense", "2026-04-01T08:00:00", cost=600.0)
    row = _by_year(client)["2026"]
    assert row["cost_per_egg"] == 6.0
    assert row["cheaper_than_shop"] is False
    assert row["vs_shop"] == 3.5


def test_the_shop_price_comes_from_the_configured_one(client, set_options):
    set_options(supermarket_egg_price=4.0)
    _log(client, "egg", "2026-03-01T08:00:00", count=10)
    _log(client, "expense", "2026-04-01T08:00:00", cost=30.0)
    row = _by_year(client)["2026"]
    assert row["shop_price"] == 4.0
    assert row["cheaper_than_shop"] is True


# --- the cases that would otherwise lie -----------------------------------

def test_a_year_with_costs_and_no_eggs_has_no_cost_per_egg(client):
    # Dividing by nothing is infinity; reporting 0.00 would read as free eggs
    # rather than as no eggs, which is the opposite of the truth.
    _log(client, "expense", "2026-04-01T08:00:00", cost=500.0)
    row = _by_year(client)["2026"]
    assert row["cost_per_egg"] is None
    assert row["cheaper_than_shop"] is None
    assert row["costs"] == 500.0


def test_a_year_with_eggs_and_no_costs_is_free_and_says_so(client):
    _log(client, "egg", "2026-03-01T08:00:00", count=50)
    row = _by_year(client)["2026"]
    assert row["cost_per_egg"] == 0.0
    assert row["cheaper_than_shop"] is True


def test_a_year_with_neither_is_not_listed(client):
    _log(client, "egg", "2026-03-01T08:00:00", count=10)
    assert [row["year"] for row in _years(client)] == ["2026"]


def test_nothing_logged_gives_no_years(client):
    assert _years(client) == []


# --- what counts as a cost ------------------------------------------------

def test_a_sale_is_not_a_cost(client):
    _log(client, "egg", "2026-03-01T08:00:00", count=100)
    _log(client, "expense", "2026-04-01T08:00:00", cost=200.0)
    _log(client, "sale", "2026-04-02T08:00:00", price=500.0)
    assert _by_year(client)["2026"]["costs"] == 200.0


def test_a_feeding_is_not_a_cost(client):
    # Feeding records the birds being fed; only the expense entry says what
    # was paid. Counting both would charge the feed twice.
    _log(client, "egg", "2026-03-01T08:00:00", count=100)
    _log(client, "expense", "2026-04-01T08:00:00", cost=200.0)
    _log(client, "feeding", "2026-04-02T08:00:00", food_type="layers pellets", amount=2.0)
    assert _by_year(client)["2026"]["costs"] == 200.0


def test_eggs_used_or_sold_do_not_reduce_the_count_laid(client):
    # The question is what a laid egg cost to produce, not how many are left.
    _log(client, "egg", "2026-03-01T08:00:00", count=100)
    _log(client, "used", "2026-03-02T08:00:00", count=40)
    _log(client, "expense", "2026-04-01T08:00:00", cost=250.0)
    row = _by_year(client)["2026"]
    assert row["eggs"] == 100
    assert row["cost_per_egg"] == 2.5


# --- the panel ------------------------------------------------------------

def test_the_page_has_somewhere_to_put_it():
    import pathlib
    import app as coopapp
    page = (pathlib.Path(coopapp.__file__).parent / "templates/index.html").read_text()
    script = (pathlib.Path(coopapp.__file__).parent / "static/app.js").read_text()
    assert 'id="egg-cost-years"' in page
    assert "loadEggCostByYear" in script
    assert 'fetch("api/egg-cost-by-year")' in script
