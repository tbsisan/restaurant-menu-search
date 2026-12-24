"""Offline Grubhub checks using the browser timepicker's response shape."""
from datetime import date
from types import SimpleNamespace

import pytest

import grubhub_pickup_lookahead as gh


DAY = date(2026, 12, 25)
BEFORE, TARGET, AFTER = "2026-12-24", DAY.isoformat(), "2026-12-26"
STORE = "1055037"
URL = f"https://www.grubhub.com/restaurant/red-lobster-13999-eureka-rd-southgate/{STORE}"
ENDPOINT = f"https://api-gtm.grubhub.com/restaurants/v4/timepicker/{STORE}"


def source(url=ENDPOINT):
    return gh._picker_response(SimpleNamespace(
        url=url + "?orderType=standard&locationMode=PICKUP&location=private",
        request=SimpleNamespace(method="POST"), status=200,
    ))


@pytest.fixture
def evidence():
    return {
        "day": TARGET, "store_id": STORE,
        "calendar": {
            "mode": "pickup", "today": "2026-12-23", "timezone": "America/Detroit", "horizon": 7,
            "disabled": {BEFORE: False, TARGET: False, AFTER: False},
        },
        "source": source(),
        **gh._schedule({
            "request": {"restaurant_id": STORE, "order_type": "standard",
                        "location_mode": "PICKUP", "location": "private"},
            "pickup_times": {
                BEFORE: [{"hour": 23, "intervals": [45]}],
                TARGET: [{"hour": 12, "intervals": [30, 15, 30], "dst": False},
                         {"hour": 17, "intervals": [0, 10]}],
                AFTER: [{"hour": 0, "intervals": [0]}],
            },
            "delivery_times": {TARGET: [{"hour": 11, "intervals": [30]}]},
        }),
    }


def test_storefront_and_timepicker_hosts():
    assert gh.store_id_from_url(URL + "/?tracking=true") == STORE
    for bad in (URL.replace("https", "http"), URL.replace(".com", ".com.example"),
                URL + "/menu", URL.removesuffix(STORE), URL.replace("restaurant", "location")):
        with pytest.raises(ValueError):
            gh.store_id_from_url(bad)
    assert source(ENDPOINT.replace("api-gtm", "x")) is None
    assert source(ENDPOINT.replace("timepicker", "hours")) is None


def test_only_dated_pickup_starts_no_filled_breaks_hours_or_location(evidence):
    assert "private" not in str(evidence)
    assert "delivery_times" not in evidence
    assert gh.interpret(evidence, STORE, DAY) == {
        "signal": "offered", "starts": ["12:15", "12:30", "17:00", "17:10"],
        "reason": "pickup_times",
    }


def test_disabled_requires_explicit_disable_and_no_slots(evidence):
    evidence["calendar"]["disabled"][TARGET] = True
    assert gh.interpret(evidence, STORE, DAY)["signal"] == "unknown"  # UI/API conflict
    del evidence["pickup_times"][TARGET]
    assert gh.interpret(evidence, STORE, DAY) == {
        "signal": "disabled", "starts": [], "reason": "pickup_day_disabled",
    }
    evidence["calendar"]["horizon"] = 1
    assert gh.interpret(evidence, STORE, DAY)["signal"] == "unknown"


def test_unlisted_requires_verified_offers_on_both_sides(evidence):
    del evidence["pickup_times"][TARGET]
    assert gh.interpret(evidence, STORE, DAY)["signal"] == "unknown"  # enabled, no times
    del evidence["calendar"]["disabled"][TARGET]
    assert gh.interpret(evidence, STORE, DAY)["signal"] == "not_listed"
    del evidence["calendar"]["disabled"][AFTER]
    assert gh.interpret(evidence, STORE, DAY)["signal"] == "unknown"
    evidence["calendar"]["disabled"][AFTER] = False
    evidence["pickup_times"][BEFORE] = []
    assert gh.interpret(evidence, STORE, DAY)["signal"] == "unknown"


def test_later_calendar_disables_today_even_for_open_stores(evidence):
    evidence["calendar"]["today"] = TARGET
    evidence["calendar"]["disabled"][TARGET] = True
    del evidence["pickup_times"][TARGET]
    assert gh.interpret(evidence, STORE, DAY)["signal"] == "unknown"


@pytest.mark.parametrize(("section", "key", "wrong"), [
    ("source", "restaurant_id", "1005168"),
    ("source", "status", 403),
    ("source", "pickup", False),
    ("source", "standard", False),
    ("request", "restaurant_id", "1005168"),
    ("request", "location_mode", "DELIVERY"),
    ("request", "order_type", "catering"),
    ("calendar", "mode", "delivery"),
    ("calendar", "timezone", "America/Chicago"),
    ("calendar", "today", AFTER),
    ("calendar", "horizon", None),
    ("calendar", "disabled", {}),
    ("pickup_times", TARGET, [{"hour": 24, "intervals": [0]}]),
    ("pickup_times", TARGET, [{"hour": 8, "intervals": [0, 60]}]),
    ("pickup_times", TARGET, [{"hour": 8, "intervals": [True]}]),
    ("pickup_times", TARGET, None),
])
def test_inconsistent_evidence_is_inconclusive(evidence, section, key, wrong):
    evidence[section][key] = wrong
    result = gh.interpret(evidence, STORE, DAY)
    assert result["signal"] == "unknown" and result["starts"] == []


def test_no_retargeting_a_receipt_or_using_a_default_preorder(evidence):
    assert gh.interpret(evidence, "1005168", DAY)["signal"] == "unknown"
    assert gh.interpret(evidence, STORE, date.fromisoformat(AFTER))["signal"] == "unknown"
    evidence["error"] = "challenge"
    assert gh.interpret(evidence, STORE, DAY)["signal"] == "unknown"
    assert gh.interpret({"day": TARGET, "preorder": "Dec 25 at 12:15pm"}, STORE, DAY)["signal"] == "unknown"
