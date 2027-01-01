import json
import urllib.error
from io import BytesIO
from unittest.mock import patch

import pytest

import easee


class _FakeResponse(BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _token_body(access="acc-1", refresh="ref-1", expires_in=3600):
    return {"accessToken": access, "refreshToken": refresh, "expiresIn": expires_in, "tokenType": "Bearer"}


def test_login_parses_tokens():
    with patch("urllib.request.urlopen", return_value=_FakeResponse(json.dumps(_token_body()).encode())):
        token = easee.login("user@example.com", "hunter2")
    assert token["access_token"] == "acc-1"
    assert token["refresh_token"] == "ref-1"
    assert token["expires_at"] > 0


def test_login_raises_without_tokens():
    with patch("urllib.request.urlopen", return_value=_FakeResponse(json.dumps({}).encode())):
        with pytest.raises(easee.EaseeError):
            easee.login("user@example.com", "hunter2")


def test_login_raises_on_http_error():
    err = urllib.error.HTTPError("url", 401, "Unauthorized", {}, BytesIO(b"bad credentials"))
    with patch("urllib.request.urlopen", side_effect=err):
        with pytest.raises(easee.EaseeError):
            easee.login("user@example.com", "wrong")


def test_refresh_token_parses_new_tokens():
    body = _token_body(access="acc-2", refresh="ref-2")
    with patch("urllib.request.urlopen", return_value=_FakeResponse(json.dumps(body).encode())):
        token = easee.refresh_token("acc-1", "ref-1")
    assert token["access_token"] == "acc-2"
    assert token["refresh_token"] == "ref-2"


def test_get_chargers_returns_list():
    chargers = [{"id": "EH123456", "name": "Garage", "productCode": 1, "levelOfAccess": 1}]
    with patch("urllib.request.urlopen", return_value=_FakeResponse(json.dumps(chargers).encode())):
        result = easee.get_chargers("acc-1")
    assert result == chargers


def test_get_chargers_tolerates_non_list_response():
    with patch("urllib.request.urlopen", return_value=_FakeResponse(json.dumps({}).encode())):
        assert easee.get_chargers("acc-1") == []


IDS = easee.OBSERVATION_IDS
STAMP = "2026-12-23T12:00:00Z"


def _observations(values, stamp=STAMP):
    """An observations response. `values` is {field name: value}; any field
    left out is one Easee did not report, which is not the same as zero."""
    return {"observations": [
        {"id": IDS[name], "value": value, "timestamp": stamp}
        for name, value in values.items()
    ]}


def _serve(body):
    return patch("urllib.request.urlopen",
                 return_value=_FakeResponse(json.dumps(body).encode()))


def test_get_charger_state_maps_fields():
    """Easee withdrew /api/chargers/{id}/state on 2026-09-01, so the same five
    fields now come from the observations endpoint. The mapping is expected to
    be identical: the op mode is the same integer and power is still kW."""
    body = _observations({
        "chargerOpMode": 3,      # CHARGING
        "totalPower": 7.2,       # kW
        "sessionEnergy": 4.5,
        "lifetimeEnergy": 1234.5,
    })
    with _serve(body):
        state = easee.get_charger_state("acc-1", "EH123456")
    assert state == {
        "status": "CHARGING",
        "total_power_w": 7200.0,
        "session_energy_kwh": 4.5,
        "lifetime_energy_kwh": 1234.5,
        "reason_for_no_current": None,  # this body carries no reason at all
        "observed_at": STAMP,
    }


def test_get_charger_state_asks_the_observations_endpoint():
    """The first call asks for all five ids at once. Later calls may follow if
    that one answers short, so it is the first URL that describes the intent."""
    urls = []

    def fake_urlopen(req, **kwargs):
        urls.append(req.full_url)
        return _FakeResponse(json.dumps(_observations({name: 1 for name in IDS})).encode())

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        easee.get_charger_state("acc-1", "EH123456")

    assert len(urls) == 1
    assert "/state/EH123456/observations?ids=" in urls[0]
    for obs_id in IDS.values():
        assert str(obs_id) in urls[0]


def test_get_charger_state_unknown_op_mode():
    with _serve(_observations({"chargerOpMode": 999})):
        state = easee.get_charger_state("acc-1", "EH123456")
    assert state["status"] == "UNKNOWN(999)"
    assert state["total_power_w"] is None


def test_get_charger_state_keeps_the_reason_code():
    with _serve(_observations({"chargerOpMode": 3, "totalPower": 0.0,
                               "sessionEnergy": 4.5, "reasonForNoCurrent": 81})):
        state = easee.get_charger_state("acc-1", "EH1")
    assert state["reason_for_no_current"] == 81
    assert state["status"] == "CHARGING"  # the raw opMode is stored unchanged


def test_get_charger_state_ignores_a_non_integer_reason():
    with _serve(_observations({"chargerOpMode": 3, "reasonForNoCurrent": "dunno"})):
        assert easee.get_charger_state("acc-1", "EH1")["reason_for_no_current"] is None


def test_observed_at_is_the_newest_stamp_across_the_fields():
    """Each observation carries its own timestamp — they are last-reported
    values, not a snapshot — and the caller judges the reading's age on the
    freshest of them."""
    body = {"observations": [
        {"id": IDS["chargerOpMode"], "value": 3, "timestamp": "2026-12-23T11:00:00Z"},
        {"id": IDS["sessionEnergy"], "value": 4.5, "timestamp": "2026-12-23T12:30:00Z"},
        {"id": IDS["totalPower"], "value": 7.2, "timestamp": "2026-12-23T09:00:00Z"},
    ]}
    with _serve(body):
        assert easee.get_charger_state("acc-1", "EH1")["observed_at"] == "2026-12-23T12:30:00Z"


def test_a_reading_with_no_stamps_at_all_reports_none():
    """Not a pass. The caller cannot judge an age it was not given, and is
    expected to treat that as a reason to store nothing."""
    body = {"observations": [{"id": IDS["chargerOpMode"], "value": 3}]}
    with _serve(body):
        assert easee.get_charger_state("acc-1", "EH1")["observed_at"] is None


def test_ids_that_the_combined_call_drops_are_fetched_singly():
    """Easee documents the `ids` parameter but not how several are separated.
    A separator they do not accept would most likely come back as a subset,
    which would silently null the fields that fell off rather than fail — so
    a short answer is completed one id at a time."""
    responses = [
        # The combined call answers with only the op mode.
        _FakeResponse(json.dumps(_observations({"chargerOpMode": 3})).encode()),
    ] + [
        _FakeResponse(json.dumps(_observations({name: 1.5})).encode())
        for name in ("reasonForNoCurrent", "totalPower", "sessionEnergy", "lifetimeEnergy")
    ]
    with patch("urllib.request.urlopen", side_effect=responses) as opened:
        state = easee.get_charger_state("acc-1", "EH1")
    assert opened.call_count == 5
    assert state["session_energy_kwh"] == 1.5
    assert state["status"] == "CHARGING"


def test_one_call_is_enough_when_it_answers_in_full():
    body = _observations({name: 1 for name in IDS})
    with patch("urllib.request.urlopen",
               return_value=_FakeResponse(json.dumps(body).encode())) as opened:
        easee.get_charger_state("acc-1", "EH1")
    assert opened.call_count == 1


def test_a_non_list_observations_payload_is_no_reading():
    with _serve({"observations": "unavailable"}):
        state = easee.get_charger_state("acc-1", "EH1")
    assert state["observed_at"] is None
    assert state["session_energy_kwh"] is None


# --- What the charger is actually doing ---


def test_charging_with_no_power_is_a_pause_not_a_charge():
    """The reported complaint: Easee holds chargerOpMode at CHARGING while the
    car is full, paused by its own schedule, or throttled to zero."""
    assert easee.effective_status("CHARGING", 0.0) == "PAUSED"
    assert easee.effective_status("CHARGING", 0.0, reason_code=81) == "PAUSED"


def test_charging_with_real_power_stays_charging():
    assert easee.effective_status("CHARGING", 7200.0) == "CHARGING"


def test_a_trickle_below_the_threshold_is_still_a_pause():
    assert easee.effective_status("CHARGING", 12.0) == "PAUSED"
    assert easee.effective_status("CHARGING", easee.CHARGING_POWER_THRESHOLD_W) == "CHARGING"


def test_no_power_reading_leaves_the_charger_s_own_word_alone():
    """Nothing to contradict it with — inventing a pause would be worse."""
    assert easee.effective_status("CHARGING", None) == "CHARGING"


def test_other_statuses_are_never_rewritten():
    for status in ("DISCONNECTED", "COMPLETED", "AWAITING_START", "READY_TO_CHARGE", "ERROR"):
        assert easee.effective_status(status, 0.0) == status
        assert easee.effective_status(status, 7200.0) == status


def test_a_reason_code_never_overrides_visible_power():
    """The reason table is reverse-engineered, so a mis-mapped code must not be
    able to turn a charge that is visibly happening into a pause."""
    assert easee.effective_status("CHARGING", 7200.0, reason_code=50) == "CHARGING"


def test_describe_reason_reads_the_table():
    assert easee.describe_reason(81) == "limited by EV"
    assert easee.describe_reason(50).startswith("no car connected")


def test_describe_reason_is_silent_when_there_is_nothing_to_explain():
    assert easee.describe_reason(None) is None
    assert easee.describe_reason(0) is None  # "no reason — charging or ready"


def test_describe_reason_survives_a_code_outside_the_table():
    assert easee.describe_reason(4242) == "unknown reason (4242)"
