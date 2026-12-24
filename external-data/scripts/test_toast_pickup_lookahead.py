"""Regression checks for the schedule-only Toast reader."""
import json
import shutil
import subprocess
from datetime import date
from unittest.mock import MagicMock

import pytest

import toast_pickup_lookahead as toast


DAY = date(2026, 12, 25)
URL = "https://order.toasttab.com/online/example-123"
STORE = toast.store_id_from_url(URL)


def schedule():
    return {
        "store_id": STORE, "restaurant_guid": "abc", "resolved_url": URL,
        "behavior": "TAKE_OUT", "timezone": "America/New_York",
        "daily_schedules": [{"date": DAY.isoformat(), "override_description": None,
                             "service_periods": [{"start_time": "07:00", "end_time": "02:00"}]}],
        "future_schedule_dates": [{"date": DAY.isoformat(),
                                   "times": ["2026-12-25T12:15:00+0000",
                                             "2026-12-26T04:45:00Z", "2026-12-26T05:15:00Z"]}],
    }


def test_dated_periods_separate_from_orderable_times():
    result = toast.interpret(schedule(), STORE, DAY)
    assert result["signal"] == "offered"
    assert result["starts"] == ["07:15", "23:45"]
    assert result["hours"] == [{"start": "07:00", "end": "02:00", "end_day_offset": 1}]


def test_service_only_date_can_neither_confirm_nor_rule_out_pickup():
    evidence = schedule()
    evidence["future_schedule_dates"] = []
    result = toast.interpret(evidence, STORE, DAY)
    assert result["signal"] == "unknown" and result["hours"]
    row = evidence["daily_schedules"][0]
    row["service_periods"] = []
    assert toast.interpret(evidence, STORE, DAY)["signal"] == "unknown"
    row["override_description"] = " Christmas Day "
    result = toast.interpret(evidence, STORE, DAY)
    assert result["signal"] == "disabled"
    assert result["override"] == "Christmas Day"
    evidence["future_schedule_dates"] = schedule()["future_schedule_dates"]
    assert toast.interpret(evidence, STORE, DAY)["signal"] == "unknown"


def test_other_friday_does_not_count_and_horizon_is_not_a_gap():
    evidence = schedule()
    evidence["future_schedule_dates"] = [{"date": "2027-01-01", "times": ["2027-01-01T13:15:00Z"]}]
    assert toast.interpret(evidence, STORE, DAY)["signal"] == "unknown"
    evidence["future_schedule_dates"].append({"date": "2026-12-24", "times": ["2026-12-24T13:15:00Z"]})
    assert toast.interpret(evidence, STORE, DAY)["signal"] == "not_listed"


@pytest.mark.parametrize("key,value", [
    ("behavior", "DELIVERY"), ("timezone", "America/Chicago"), ("restaurant_guid", None),
    ("store_id", "another"), ("resolved_url", URL + "9"), ("resolved_url", "https://example.com/"),
    ("daily_schedules", schedule()["daily_schedules"] * 2),
    ("future_schedule_dates", schedule()["future_schedule_dates"] * 2),
])
def test_rejects_ambiguous_context(key, value):
    assert toast.interpret({**schedule(), key: value}, STORE, DAY)["signal"] == "unknown"


@pytest.mark.parametrize("timestamp", [
    "2026-12-25T12:15:00", "2026-12-25T12:15:01Z", "2026-12-25T01:00:00Z",
    "2026-12-26T05:00:00Z", "2026-12-27T16:00:00Z", None,
])
def test_rejects_bad_times_or_only_after_midnight(timestamp):
    evidence = schedule()
    evidence["future_schedule_dates"][0]["times"] = [timestamp]
    assert toast.interpret(evidence, STORE, DAY)["signal"] == "unknown"


def test_branded_url():
    assert toast.store_id_from_url("https://example.toast.site/order/cafe") == "example.toast.site/cafe"
    with pytest.raises(ValueError):
        toast.store_id_from_url("https://example.toast.site.other.test/order/cafe")


def fake_capture(root):
    page = MagicMock(url=URL)
    page.evaluate.return_value = {"ROOT_QUERY": root}
    result = toast.capture(page, URL, STORE, DAY)
    assert page.goto.call_count == 1
    assert page.goto.call_args.args[0].endswith("?diningOption=takeout")
    return toast.interpret(result, STORE, DAY)


def test_no_false_closure_from_dropped_period_or_ambiguous_restaurants():
    row = {"date": DAY.isoformat(), "servicePeriods": [{"startTime": "11:00"}],
           "overrideDescription": "holiday schedule"}
    restaurant = {"guid": "store", "__typename": "Restaurant", "timeZoneId": "America/Detroit",
                  "schedule": {"upcomingSchedules": [{"behavior": "TAKE_OUT", "dailySchedules": [row]}]}}
    root = {"restaurantV2(store)": restaurant}
    assert fake_capture(root)["signal"] == "unknown"
    row["servicePeriods"] = []
    assert fake_capture(root)["signal"] == "disabled"
    root["restaurantV2(other)"] = {**restaurant, "guid": "elsewhere"}
    assert fake_capture(root)["signal"] == "unknown"


@pytest.mark.skipif(not shutil.which("node"), reason="Requires Node for the offline JS projection")
def test_read_only_takeout_state_even_with_more_assignments_in_script():
    state = {"ROOT_QUERY": {
        "restaurantV2(id)": {"__ref": "store"},
        "diningOptions(id)": [
            {"behavior": "DELIVERY", "futureSchedule": {"dates": []}},
            {"behavior": "TAKE_OUT", "futureSchedule": {
                "dates": [{"date": DAY.isoformat(), "times": [{"time": "2026-12-25T13:15:00Z"}]}]}},
        ],
        "paginatedMenuItems:example": {"text": 'omit } and " this'},
        "diningOptions(another)": [{"behavior": "TAKE_OUT", "futureSchedule": {
            "dates": [{"date": DAY.isoformat(), "times": [{"time": "2026-12-25T13:45:00Z"}]}]}}],
    }, "store": {"__typename": "Restaurant", "guid": "id", "timeZoneId": "America/New_York"}}
    script = "window.__OO_STATE__ = " + json.dumps(state) + "; window.other = {};"
    js = ("const window={}, document={scripts:[{textContent:" + json.dumps(script) + "}]};"
          + "console.log(JSON.stringify((" + toast.CALENDAR_JS + ")()))")
    projection = subprocess.check_output(["node", "-e", js], text=True)
    assert "paginatedMenuItems" not in projection and "DELIVERY" not in projection
    assert fake_capture(json.loads(projection)["ROOT_QUERY"])["starts"] == ["08:15"]
