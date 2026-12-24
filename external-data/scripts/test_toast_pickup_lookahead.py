"""Regression checks for the schedule-only Toast reader."""
import json
import shutil
import subprocess
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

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
    js = """
    const button = {innerText:'ASAP Only', disabled:true, getClientRects:()=>[{}]};
    const window={innerWidth:390,innerHeight:844}, getComputedStyle=()=>({visibility:'visible'});
    const document={querySelectorAll:s=>s.includes('fulfillment-time-summary')?[button]:[],
      body:{innerText:'Pickup Only\\nASAP Only\\nSample menu item'},
      scripts:[{textContent:""" + json.dumps(script) + "}]};"
    js += "console.log(JSON.stringify((" + toast.CALENDAR_JS + ")()))"
    projection = subprocess.check_output(["node", "-e", js], text=True)
    assert "paginatedMenuItems" not in projection and "DELIVERY" not in projection
    assert "Sample menu item" not in projection
    data = json.loads(projection)
    ui = toast._ordering_ui(data["surface"])
    assert ui["status"] == "asap_only" and ui["timing_enabled"] is False
    assert ui["viewport"] == [390, 844]
    assert fake_capture(data["ROOT_QUERY"])["starts"] == ["08:15"]


GUID = "01234567-89ab-cdef-0123-456789abcdef"


@pytest.mark.parametrize("url", [
    "https://example.toast.site/order",
    "https://example.toast.site/order/example-123/",
])
def test_toast_hosted_redirect_requires_independent_location_match(url):
    evidence = {**schedule(), "resolved_url": url, "restaurant_guid": GUID}
    assert toast.interpret(evidence, STORE, DAY)["signal"] == "unknown"
    assert toast.interpret(evidence, STORE, DAY, expected_guid=GUID)["signal"] == "offered"
    evidence["future_schedule_dates"] = []
    evidence["daily_schedules"][0].update(service_periods=[], override_description="Holiday")
    assert toast.interpret(evidence, STORE, DAY, expected_guid=GUID)["signal"] == "disabled"
    assert toast.interpret(evidence, STORE, DAY, expected_guid="1" + GUID[1:])["signal"] == "unknown"


@pytest.mark.parametrize("url", [
    "http://example.org/order/example-123", "https://example.org/order/other",
    "https://user@example.org/order/example-123", "https://example.org:8443/order/example-123",
    "https://example.org/order", "https://example.org/", URL + "4",
])
def test_guid_does_not_override_unrecognized_route(url):
    evidence = {**schedule(), "resolved_url": url, "restaurant_guid": GUID}
    assert toast.interpret(evidence, STORE, DAY, expected_guid=GUID)["signal"] == "unknown"


def test_guid_checked_even_without_redirect():
    evidence = {**schedule(), "restaurant_guid": GUID}
    assert toast.interpret(evidence, STORE, DAY, expected_guid="2" + GUID[1:])["reason"] == "restaurant_guid_mismatch"
    assert toast.interpret(schedule(), STORE, DAY, expected_guid="abc")["signal"] == "unknown"


@pytest.mark.parametrize("path", ["/order", "/order/", "/order/example-123"])
def test_merchant_redirect_bound_to_original_store_host_guid_and_dated_service(path):
    host = "order.example.org"
    evidence = {**schedule(), "resolved_url": "https://" + host + path, "restaurant_guid": GUID,
                "requested_url": URL}
    trust = {"expected_guid": GUID, "expected_host": host}
    assert toast.interpret(evidence, STORE, DAY, **trust)["signal"] == "offered"
    assert toast.interpret(evidence, STORE, DAY, expected_guid=GUID)["signal"] == "unknown"
    assert toast.interpret(evidence, STORE, DAY, expected_host=host)["signal"] == "unknown"
    for key, value in [
        ("requested_url", URL + "-elsewhere"), ("store_id", STORE + "-elsewhere"),
        ("restaurant_guid", "3" + GUID[1:]), ("timezone", "America/Chicago"),
        ("behavior", "DELIVERY"), ("daily_schedules", []),
        ("resolved_url", "https://order.example.org.evil.test" + path),
        ("resolved_url", "https://example.org" + path),
        ("resolved_url", "https://order.example.org/order/elsewhere"),
        ("resolved_url", "https://order.example.org/order?location=other"),
        ("resolved_url", "https://order.example.org:443" + path),
        ("resolved_url", "http://order.example.org" + path),
    ]:
        assert toast.interpret({**evidence, key: value}, STORE, DAY, **trust)["signal"] == "unknown"
    evidence["future_schedule_dates"] = []
    assert toast.interpret(evidence, STORE, DAY, **trust)["reason"] == "hours_only"
    evidence["daily_schedules"][0].update(service_periods=[], override_description="Closed for the holiday")
    assert toast.interpret(evidence, STORE, DAY, **trust)["signal"] == "disabled"


@pytest.mark.parametrize("host", [
    "example.org:443", "user@example.org", "http://example.org", "*.example.org", "-merchant.example",
    "example..org", "merchant.example/", "127.0.0.1", "", None,
])
def test_trust_requires_plain_dns_name(host):
    assert not toast.valid_host(host)


def surface(*messages, button=None, enabled=None, **flags):
    return {"messages": list(messages), "timing_button": button, "timing_enabled": enabled,
            "pickup": "Pickup from 2385 Fort St", "blank": False, "loading": False,
            "access_warning": False, **flags}


@pytest.mark.parametrize("observation,status", [
    (surface("Currently not accepting online orders"), "not_accepting"),
    (surface("Currently not accepting online orders",
             "Online ordering is currently unavailable. Please contact the restaurant to place an order."),
     "unavailable"),
    (surface("Opens Tuesday at 11am"), "opens_later"),
    (surface("Closed"), "closed_now"),
    (surface(button="ASAP Only\n•\nPickup in 20 - 25 min", enabled=False), "asap_only"),
    (surface(button="ASAP\n•\nPickup in 25 - 30 min", enabled=True), "timing_available"),
    (surface(blank=True), "blank"), (surface(loading=True), "loading"),
    (surface(access_warning=True), "access_warning"),
])
def test_ui_restrictions_are_distinct_from_dated_results(observation, status):
    ui = toast._ordering_ui(observation)
    assert ui["status"] == status
    evidence = {**schedule(), "future_schedule_dates": [], "ui": ui}
    result = toast.interpret(evidence, STORE, DAY)
    assert result["signal"] == "unknown"
    assert result["ui"]["timing_button"] == observation["timing_button"]
    assert not toast.needs_profile_check(evidence, STORE, DAY)


def test_ready_missing_timing_control_with_picker_dates_only():
    evidence = {**schedule(), "ui": toast._ordering_ui(surface())}
    assert toast.needs_profile_check(evidence, STORE, DAY)
    assert not toast.needs_profile_check(evidence, STORE + "2", DAY)
    assert not toast.needs_profile_check({**evidence, "future_schedule_dates": []}, STORE, DAY)
    assert not toast.needs_profile_check({**evidence, "error": "storefront_unavailable"}, STORE, DAY)
    evidence["ui"] = toast._ordering_ui(surface("Currently not accepting online orders"))
    assert not toast.needs_profile_check(evidence, STORE, DAY)


def test_capture_preserves_access_warning_and_rejects_merchant_routing_parameters():
    page = MagicMock(url=URL)
    page.goto.return_value.status = 429
    page.goto.return_value.ok = False
    evidence = toast.capture(page, URL, STORE, DAY)
    assert evidence["ui"]["status"] == "access_warning"
    assert not toast.needs_profile_check(evidence, STORE, DAY)
    page.goto.return_value.status = 200
    page.goto.return_value.ok = True
    page.url = "https://cafe.example/order?diningOption=delivery"
    assert toast.capture(page, URL, STORE, DAY)["error"] == "unverified_takeout"
    page.evaluate.assert_not_called()


def test_comparison_service_errors_do_not_drop_valid_target_or_imply_closure():
    tomorrow = DAY + timedelta(days=1)
    invalid = {"date": str(tomorrow), "overrideDescription": "Holiday", "servicePeriods": [{"endTime": "13:00"}]}
    closed = {"date": str(DAY), "overrideDescription": "Holiday", "servicePeriods": []}
    restaurant = {"guid": GUID, "__typename": "Restaurant", "timeZoneId": "America/Detroit",
                  "schedule": {"upcomingSchedules": [{"behavior": "TAKE_OUT", "dailySchedules": [closed, invalid]}]}}
    page = MagicMock(url=URL)
    page.evaluate.return_value = {"ROOT_QUERY": {"restaurantV2(store)": restaurant},
                                  "surface": surface("Opens Tuesday at 11am")}
    evidence = toast.capture(page, URL, STORE, DAY, comparison_days=(tomorrow,))
    assert evidence["comparison_days"] == [str(tomorrow)]
    assert evidence["ui"]["banner"] == "Opens Tuesday at 11am"
    assert toast.interpret(evidence, STORE, DAY)["signal"] == "disabled"
    assert toast.interpret(evidence, STORE, tomorrow)["reason"] == "invalid_periods"
    page.goto.assert_called_once()


def test_overnight_late_starts_exclude_the_following_local_morning():
    # The real public-house picker grouped five next-day slots with 54 on the date itself.
    start = datetime(2026, 12, 25, 10, 30, tzinfo=ZoneInfo("America/Detroit"))
    evidence = schedule()
    evidence["future_schedule_dates"][0]["times"] = [
        (start + timedelta(minutes=15 * i)).isoformat() for i in range(59)
    ]
    result = toast.interpret(evidence, STORE, DAY)
    assert len(result["starts"]) == 54
    assert (result["starts"][0], result["starts"][-1]) == ("10:30", "23:45")


def local(stamp):
    return datetime.fromisoformat(stamp).replace(tzinfo=ZoneInfo("America/Detroit"))


def test_retry_only_during_unvisited_takeout_service():
    evidence = {**schedule(), "future_schedule_dates": []}
    periods = [{"start_time": "10:30", "end_time": "14:00"}, {"start_time": "17:00", "end_time": "22:00"}]
    evidence["daily_schedules"].append({"date": "2026-12-24", "override_description": None,
                                        "service_periods": periods})

    def eligible(at, *visits):
        return toast.service_retry_eligible(evidence, STORE, DAY, now=local("2026-12-24T" + at),
                                            previous_visits=visits)
    early = local("2026-12-24T03:19")
    lunch = local("2026-12-24T11:40")
    assert not eligible("17:00")
    assert not eligible("17:00", early.replace(tzinfo=None))
    assert not eligible("17:00", local("2026-12-24T17:05"))
    assert not eligible("14:00", early)
    assert not eligible("22:00", early)
    assert eligible("17:00", early, local("2026-12-24T16:00"))
    assert not eligible("17:00", early, lunch)
    assert not eligible("17:30", early, datetime.fromisoformat("2026-12-24T22:15:00Z"))
    for status in ("unavailable", "not_accepting", "asap_only", "access_warning", "blank"):
        evidence["ui"] = {"status": status}
        assert not eligible("17:00", early)
    del evidence["ui"]
    evidence["future_schedule_dates"] = schedule()["future_schedule_dates"]
    assert not eligible("17:00", early)


def test_retry_tracks_local_midnight_carryover():
    evidence = {**schedule(), "future_schedule_dates": []}
    evidence["daily_schedules"].append({"date": "2026-12-24", "override_description": None,
                                        "service_periods": [{"start_time": "16:00", "end_time": "01:00"}]})
    options = dict(now=local("2026-12-25T00:30"), previous_visits=[local("2026-12-24T01:15")])
    assert toast.service_retry_eligible(evidence, STORE, DAY, **options)
    options["previous_visits"].append(local("2026-12-24T23:45"))
    assert not toast.service_retry_eligible(evidence, STORE, DAY, **options)
    options["now"] = local("2026-12-25T10:00")
    assert toast.service_retry_eligible(evidence, STORE, DAY, **options)
