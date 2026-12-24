"""Offline examples of the DoorDash pickup schedule response."""
from datetime import date
from unittest.mock import Mock

import pytest

import doordash_pickup_lookahead as dd

DAY = date(2026, 12, 25)
STORE = "https://www.doordash.com/store/42/"
CALENDAR = ("https://www.doordash.com/unified-gateway/schedule/v1/schedule_availability"
            "?store_id=42&menu_id=&asap_minutes_estimate=30&fulfillment_type=PICKUP")
ASAP = {"display_string": "30 min", "range_min": None, "range_max": None}


def slot(day=25, start="13:00", end="13:10", label="8:00 AM-8:10 AM", **flags):
    return {"display_string": label, "range_min": f"2026-12-{day}T{start}:00Z",
            "range_max": f"2026-12-{day}T{end}:00Z", **flags}


def row(*windows, day=25, disabled=None):
    return {"day_timestamp": {"year": 2026, "month": 12, "day": day},
            "is_disabled": disabled, "time_windows": list(windows)}


def evidence(*days):
    return {"day": DAY.isoformat(), "store_url": STORE, "pickup_selected": True,
            "schedule_url": CALENDAR, "status": 200, "available_days": list(days)}


def result(*days):
    return dd.interpret(evidence(*days), "42", DAY)


@pytest.mark.parametrize("url", [
    STORE, "https://doordash.com/store/test-42/?pickup=true",
    "https://www.doordash.com/store/test-grill-42/888/?pickup=true#top",
    "https://www.doordash.com/convenience/store/42/",
])
def test_store_url(url):
    assert dd.store_id_from_url(url) == "42"


@pytest.mark.parametrize("url", [
    "http://www.doordash.com/store/42/", "https://www.doordash.com.example/store/42/",
    "https://user@www.doordash.com/store/42/", "https://www.doordash.com/store/other/42/",
    "https://www.doordash.com/store/42/cart", "https://www.doordash.com/store/42/../43/",
])
def test_reject_wrong_store_url(url):
    with pytest.raises(ValueError):
        dd.store_id_from_url(url)


def test_touching_and_overlapping_windows_keep_unique_starts_and_breaks():
    data = result(row(
        ASAP, slot(start="13:10", end="13:20", label="8:10 AM-8:20 AM"),
        slot(), slot(), slot(start="13:15", end="13:25", label="8:15 AM-8:25 AM"),
        slot(start="13:25", end="13:35", label="8:25 AM-8:35 AM", is_disabled=True),
        slot(26, "04:50", "05:00", "11:50 PM-12:00 AM"),
    ))
    assert data["signal"] == "offered"
    assert data["starts"] == ["08:00", "08:10", "08:15", "23:50"]
    assert data["windows"] == [
        {"start": "08:00", "end": "08:25", "end_day_offset": 0},
        {"start": "23:50", "end": "00:00", "end_day_offset": 1},
    ]
    assert "hours" not in data


def test_open_store_asap_requires_real_timestamped_windows():
    assert result(row(ASAP))["signal"] == "unknown"
    assert result(row(ASAP, day=23), row(slot()))["starts"] == ["08:00"]


def test_summer_utc_boundaries_use_detroit_daylight_time():
    data = evidence(row({"display_string": "8:00 AM-8:10 AM",
                         "range_min": "2027-07-04T12:00:00Z", "range_max": "2027-07-04T12:10:00Z"}))
    data["day"] = "2027-07-04"
    data["available_days"][0]["day_timestamp"] = {"year": 2027, "month": 7, "day": 4}
    assert dd.interpret(data, "42", date(2027, 7, 4))["starts"] == ["08:00"]


def test_only_missing_date_bracketed_by_actual_pickup_windows_is_a_gap():
    before, after = row(slot(24), day=24), row(slot(26), day=26)
    assert result(before, after)["signal"] == "not_listed"
    assert result(before)["reason"] == "outside_pickup_horizon"
    assert result(row(ASAP, day=24), after)["signal"] == "unknown"
    assert result(row(day=24, disabled=True), after)["signal"] == "unknown"
    assert result(before, row(), after)["signal"] == "unknown"
    assert result()["signal"] == "unknown"


def test_disabled_must_be_explicit_and_consistent():
    assert result(row(disabled=True))["signal"] == "disabled"
    assert result(row(slot(), disabled=True))["signal"] == "unknown"
    assert result(row(disabled=True), row(slot()))["signal"] == "unknown"
    assert result(row(slot(is_disabled=True)))["signal"] == "unknown"
    assert result(row(disabled="true"))["signal"] == "unknown"


@pytest.mark.parametrize("change", [
    {"schedule_url": CALENDAR.replace("PICKUP", "DELIVERY")},
    {"schedule_url": CALENDAR + "&fulfillment_type=DELIVERY"},
    {"schedule_url": CALENDAR.replace("store_id=42", "store_id=444")},
    {"schedule_url": CALENDAR.replace("www.doordash.com", "example.org")},
    {"pickup_selected": False}, {"store_url": STORE.replace("42", "99")},
    {"status": 403}, {"day": "2027-12-25"}, {"error": "challenge"},
])
def test_unverified_calendar_cannot_offer_times(change):
    data = dd.interpret({**evidence(row(slot())), **change}, "42", DAY)
    assert data["signal"] == "unknown" and data["starts"] == [] and data["windows"] == []


@pytest.mark.parametrize("item", [
    slot(24), slot(end="12:59"), slot(label="7:00 AM-7:10 AM"),
    {**slot(), "range_max": None}, {**slot(), "range_min": "2026-12-25T08:00:00"},
    {**slot(), "range_min": "2026-12-25T13:00:17Z"}, {},
])
def test_malformed_wrong_date_or_wrong_zone(item):
    assert result(row(item))["signal"] == "unknown"


def test_capture_makes_one_pickup_read_and_limits_evidence():
    page = Mock(url=STORE + "?pickup=true&tracking=ignored")
    page.wait_for_function.return_value.json_value.return_value = "pickup"
    page.evaluate.return_value = {
        "schedule_url": CALENDAR, "status": 200, "available_days": [
            row(ASAP, slot(24), slot(24), day=24), row(slot(extra="ignore"), slot()),
        ],
    }
    data = dd.capture(page, STORE, "42", DAY)
    page.goto.assert_called_once_with(STORE + "?pickup=true", wait_until="domcontentloaded",
                                      timeout=36000)
    page.evaluate.assert_called_once_with(dd._SCHEDULE_READ, {"store": page.url, "url": CALENDAR})
    assert data == evidence(row(slot(24), day=24), row(slot(), slot()))


def test_stops_before_calendar_at_challenge_or_wrong_store():
    page = Mock(url=STORE.replace("42", "99"))
    for ready in ("challenge", "pickup"):
        page.wait_for_function.return_value.json_value.return_value = ready
        data = dd.capture(page, STORE, "42", DAY)
        assert dd.interpret(data, "42", DAY)["signal"] == "unknown"
        page.evaluate.assert_not_called()


def test_no_missing_state_or_network_failure_is_a_closure():
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    page = Mock(url=STORE)
    page.wait_for_function.side_effect = PlaywrightTimeout("absent pickup control")
    data = dd.capture(page, STORE, "42", DAY)
    assert dd.interpret(data, "42", DAY)["signal"] == "unknown"
    page.evaluate.assert_not_called()
