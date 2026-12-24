"""Offline Clover pre-cart scheduling examples. No network, menus or customer data."""
from datetime import date
from unittest.mock import Mock, call

import pytest

import clover_pickup_lookahead as clover


MID = "A1234567890B1"
SLUG = "sample-grill"
STORE = "https://sample-grill.cloveronline.com/menu/all"
LEGACY = f"https://www.clover.com/online-ordering/{MID}"
DAY = date(2026, 12, 25)
ZONE = "America/Detroit"
LATE = {"label": "9:30 PM", "at": "2026-12-26T02:30:00.000Z", "enabled": True}


def sample(**changes):
    # Date objects retain the local time of page load. At 8pm they fall on
    # the next UTC date. A late pickup time can do the same.
    tomorrow = {"label": "Tomorrow, Dec 24", "at": "2026-12-25T01:35:43.676Z"}
    target = {"label": "Dec 25", "at": "2026-12-26T01:35:43.676Z"}
    return {
        "url": STORE, "observed_at": "2026-12-24T01:35:43.676Z", "day": DAY.isoformat(),
        "merchant": {"id": MID, "uuid": MID, "slug": SLUG, "domain": SLUG + ".cloveronline.com",
                     "timezone": ZONE, "pickup": True, "online": True, "checkout": True,
                     "advance": True, "max_days": 3},
        "mode": "PICKUP", "timezone": ZONE, "timezone_times": ZONE,
        "calendar": {"from_ms": 1798002000000, "to_ms": 1798261199999, "disabled": ["2026-12-23"]},
        "dates": [tomorrow, target], "selected": target, "displayed": "Dec 25",
        "ready": True, "times": [LATE], **changes,
    }


@pytest.mark.parametrize("url, expected", [
    (LEGACY + "?slug=false", MID), (STORE, SLUG), ("https://sample-grill.cloveronline.com/", SLUG),
    ("https://clover.com/online-ordering/sample-grill/", SLUG),
])
def test_store_urls(url, expected):
    assert clover.store_id_from_url(url) == expected


@pytest.mark.parametrize("url", [
    "https://sample-grill.cloveronline.com.example.org/", "https://cloveronline.com/",
    "https://clover.com/online-ordering/not-found", "https://clover.com/online-ordering/",
    "https://other@sample-grill.cloveronline.com/", "http://sample-grill.cloveronline.com/",
    STORE + "/cart", LEGACY + "/checkout",
])
def test_reject_non_store_urls(url):
    with pytest.raises(ValueError):
        clover.store_id_from_url(url)


@pytest.mark.parametrize("store", [MID, SLUG])
def test_local_date_and_only_rendered_enabled_times(store):
    early = {"label": "10:15 AM", "at": "2026-12-25T15:15:00Z", "enabled": True}
    evidence = sample(times=[LATE, early, LATE, {
        "label": "12:00 PM", "at": "2026-12-25T17:00:00Z", "enabled": False}])
    assert clover.interpret(evidence, store, DAY) == {
        "signal": "offered", "starts": ["10:15", "21:30"], "reason": "pickup_time_options"}


@pytest.mark.parametrize("change", [
    {"mode": "DELIVERY"}, {"mode": "CURBSIDE"}, {"url": LEGACY},
    {"url": STORE.replace(SLUG, "other")}, {"timezone": "UTC"}, {"timezone_times": "UTC"},
    {"observed_at": "2026-12-26T19:00:00Z"}, {"day": "2027-12-25"}, {"displayed": "Dec 26"},
    {"selected": {"label": "Dec 25", "at": "2026-12-25T01:35:43Z"}},
    {"dates": []}, {"ready": False}, {"calendar": {}}, {"capture_error": "TimeoutError"},
    {"times": []}, {"times": [{**LATE, "enabled": False}]}, {"times": [{**LATE, "label": "9:15 PM"}]},
    {"times": [{**LATE, "at": "2026-12-25T02:30:00Z"}]}, {"times": [{**LATE, "at": "bad"}]},
    {"times": [{**LATE, "at": "2026-12-25T21:30:00"}]},
])
def test_stale_or_incomplete_picker_is_unknown(change):
    result = clover.interpret(sample(**change), MID, DAY)
    assert result["signal"] == "unknown" and result["starts"] == []


@pytest.mark.parametrize("observed, label, expected", [
    ("2026-12-25T12:15:00Z", "Today", "offered"),
    ("2026-12-25T01:30:00Z", "Tomorrow, Dec 25", "offered"),
    ("2026-12-24T12:15:00Z", "Tomorrow, Dec 26", "unknown"),
])
def test_picker_label_agrees_with_local_observation_date(observed, label, expected):
    evidence = sample(observed_at=observed, displayed=label)
    evidence["selected"]["label"] = label
    assert clover.interpret(evidence, MID, DAY)["signal"] == expected


@pytest.mark.parametrize("change", [
    {"domain": "other.cloveronline.com"}, {"id": "B1234567890B1"}, {"uuid": "B1234567890B1"},
    {"timezone": "America/Los_Angeles"}, {"pickup": False}, {"advance": False},
    {"checkout": False}, {"online": False}, {"max_days": 1}, {"max_days": 0},
])
def test_wrong_branch_or_unsupported_schedule(change):
    evidence = sample()
    evidence["merchant"].update(change)
    assert clover.interpret(evidence, SLUG, DAY)["signal"] == "unknown"


def test_disable_dates_is_date_specific_and_bounded():
    evidence = sample()
    evidence["calendar"]["disabled"].append(DAY.isoformat())
    assert clover.interpret(evidence, MID, DAY)["signal"] == "unknown"  # Conflicting calendar
    evidence["dates"].pop()
    evidence["selected"] = evidence["dates"][0]
    assert clover.interpret(evidence, MID, DAY) == {
        "signal": "disabled", "starts": [], "reason": "pickup_date_disabled"}
    evidence["calendar"]["to_ms"] = 1798174799999
    assert clover.interpret(evidence, MID, DAY)["reason"] == "outside_horizon"


def test_capture_only_clicks_date_and_time_controls():
    pytest.importorskip("playwright.sync_api")
    page = Mock()
    before = sample(times=[])
    before["selected"] = before["dates"][0]
    before["displayed"] = before["selected"]["label"]
    page.evaluate.side_effect = [before, sample(times=[]), sample()]
    controls = page.locator.return_value.get_by_role
    evidence = clover.capture(page, LEGACY + "?ref=ad", MID, DAY)
    assert clover.interpret(evidence, MID, DAY)["starts"] == ["21:30"]
    page.goto.assert_called_once_with(LEGACY + "?slug=false", wait_until="domcontentloaded",
                                      timeout=35000)
    assert controls.call_args_list == [
        call("button", name="Date", exact=True), call("option", name="Dec 25", exact=True),
        call("button", name="Time", exact=True), call("option")]
    assert controls.return_value.click.call_count == 3


def test_capture_stops_on_challenge_or_delivery_mode():
    pytest.importorskip("playwright.sync_api")
    page = Mock()
    page.goto.return_value = Mock(ok=False, status=403)
    assert clover.capture(page, STORE, SLUG, DAY)["http_status"] == 403
    page.evaluate.assert_not_called()
    page.goto.return_value = Mock(ok=True)
    page.evaluate.return_value = sample(mode="DELIVERY")
    evidence = clover.capture(page, STORE, SLUG, DAY)
    assert clover.interpret(evidence, SLUG, DAY)["signal"] == "unknown"
    page.locator.return_value.get_by_role.assert_not_called()
