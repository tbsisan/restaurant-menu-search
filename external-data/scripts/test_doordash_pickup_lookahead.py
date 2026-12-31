"""Offline DoorDash scheduling and storefront status checks."""
import json
import subprocess
from datetime import date, datetime
from unittest.mock import Mock, call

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


def view(mode="pickup", **overrides):
    return {"mode": mode, "ready": True, "store_id": "42", "name": "Test store",
            "offers_pickup": True, "offers_delivery": True, "status": [],
            "observed_at": "2026-12-24T15:30:00-05:00", **overrides}


@pytest.mark.parametrize("url", [
    STORE, "https://doordash.com/store/test-42/?pickup=true",
    "https://www.doordash.com/en/store/pizza-42/78/?pickup=true",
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
    page.evaluate.side_effect = [view(), {
        "schedule_url": CALENDAR, "status": 200, "available_days": [
            row(ASAP, slot(24), slot(24), day=24), row(slot(extra="ignore"), slot()),
        ],
    }]
    data = dd.capture(page, STORE, "42", DAY)
    page.goto.assert_called_once_with(STORE + "?pickup=true", wait_until="domcontentloaded",
                                      timeout=36000)
    assert page.evaluate.call_args_list == [
        call(dd._STOREFRONT, "42"), call(dd._SCHEDULE_READ, {"store": page.url, "url": CALENDAR})]
    assert data["mode"] == "pickup"
    assert datetime.fromisoformat(data["storefront"]["observed_at"]).tzinfo is not None
    assert data == {**evidence(row(slot(24), day=24), row(slot(), slot())),
                    "mode": "pickup", "storefront": data["storefront"]}
    assert dd.interpret(data, "42", DAY)["starts"] == ["08:00"]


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
    page.evaluate.return_value = view(None)
    data = dd.capture(page, STORE, "42", DAY)
    assert dd.interpret(data, "42", DAY)["signal"] == "unknown"
    page.evaluate.assert_called_once_with(dd._STOREFRONT, "42")
    assert dd.should_compare_layout(data)
    assert not dd.should_compare_layout({**data, "navigation_wait": {"initial_status": 403}})


def test_comparisons_keep_all_selected_days_in_one_read():
    page = Mock(url=STORE)
    page.wait_for_function.return_value.json_value.return_value = "pickup"
    page.evaluate.side_effect = [view(), {
        "schedule_url": CALENDAR, "status": 200, "available_days": [
            row(slot(n), slot(n, "13:10", "13:20", "8:10 AM-8:20 AM"), day=n)
            for n in (24, 26, 28)
        ],
    }]
    thursday, monday = date(2026, 12, 24), date(2026, 12, 28)
    data = dd.capture(page, STORE, "42", DAY, comparison_days=(monday, thursday, monday),
                      pickup_timeout_ms=28000)
    page.goto.assert_called_once()
    assert page.evaluate.call_args_list == [
        call(dd._STOREFRONT, "42"), call(dd._SCHEDULE_READ, {"store": STORE, "url": CALENDAR})]
    page.wait_for_function.assert_called_once_with(dd._PICKUP_READY, timeout=28000)
    assert data["comparison_days"] == ["2026-12-24", "2026-12-28"]
    assert dd.interpret(data, "42", DAY)["signal"] == "not_listed"
    for day in (thursday, monday):
        assert dd.interpret(data, "42", day)["starts"] == ["08:00", "08:10"]
    assert len(data["available_days"][1]["time_windows"]) == 1
    assert dd.interpret(data, "42", date(2026, 12, 26))["reason"] == "date_mismatch"
    for changes in ({"comparison_days": None}, {"comparison_days": "2026-12-24"},
                    {"comparison_days": []}):
        assert dd.interpret({**data, **changes}, "42", thursday)["signal"] == "unknown"


@pytest.mark.parametrize("snapshot, reason", [
    (view(None, ready=False), "storefront_not_ready"),
    (view(None, blocked=True), "challenge"),
    (view(None, offers_pickup=False), "pickup_not_supported"),
    (view("pickup", offers_pickup=False), "pickup_not_supported"),
    (view(None, status=["Unavailable"]), "ordering_unavailable"),
    (view(None, status=["Carters Gourmet Popcorn is not active"]), "inactive_listing"),
    (view("pickup", status=["This restaurant you are trying to reach is not available on DoorDash right now."]),
     "inactive_listing"),
    (view(None, status=["Opens Dec 26"]), "dated_reopening"),
    (view(None, offers_scheduling=False), "scheduling_not_supported"),
    (view("delivery"), "mode_mismatch"),
    (view("ambiguous"), "mode_mismatch"),
    (view("pickup", store_id="99"), "store_mismatch"),
])
def test_explained_missing_controls_do_not_trigger_profile_retry(snapshot, reason):
    from playwright.sync_api import TimeoutError as PlaywrightTimeout

    page = Mock(url=STORE)
    page.wait_for_function.side_effect = PlaywrightTimeout("control missing")
    page.evaluate.return_value = snapshot
    data = dd.capture(page, STORE, "42", DAY)
    page.evaluate.assert_called_once_with(dd._STOREFRONT, "42")
    assert data["error"] == reason
    assert dd.interpret(data, "42", DAY)["signal"] == "unknown"
    assert not dd.should_compare_layout(data)


@pytest.mark.parametrize("line, expected", [
    ("Opens Dec 26", "2026-12-26"), ("Reopens on January 20", "2027-01-20"),
    ("Opens Jan 20, 2028", "2028-01-20"), ("Opens 7 PM", None), ("Opens Feb 30", None),
])
def test_dated_reopening_retained_without_asserting_closure(line, expected):
    data = {**evidence(row(slot(26), day=26)), "storefront": view(status=["Closed", line]),
            "mode": "pickup"}
    out = dd.interpret(data, "42", DAY)
    assert out["reason"] == "outside_pickup_horizon" and out["signal"] == "unknown"
    assert out["first_available"] == "2026-12-26" and out.get("reopens_on") == expected
    assert out["storefront_status"] == ["Closed", line]


def test_delivery_is_explicit_and_cannot_be_replayed_as_pickup():
    page = Mock(url=STORE)
    url = CALENDAR.replace("PICKUP", "DELIVERY")
    page.wait_for_function.return_value.json_value.return_value = "delivery"
    page.evaluate.side_effect = [view("delivery", offers_pickup=False),
                                 {"schedule_url": url, "status": 200,
                                  "available_days": [row(slot(), slot(start="15:00", end="15:10",
                                                                      label="10:00 AM-10:10 AM"))]}]
    data = dd.capture(page, STORE, "42", DAY, mode="delivery")
    page.goto.assert_called_once_with(STORE, wait_until="domcontentloaded", timeout=36000)
    page.evaluate.assert_called_with(dd._SCHEDULE_READ, {"store": STORE, "url": url})
    assert data["mode"] == "delivery" and "pickup_selected" not in data
    assert dd.interpret(data, "42", DAY)["signal"] == "unknown"
    with pytest.raises(ValueError, match="pickup"):
        dd.pickup_slots(data)
    with pytest.raises(ValueError, match="pickup"):
        dd.pickup_slots({"schedule_url": url, "available_days": data["available_days"]})
    report = dd.interpret(data, "42", DAY, mode="delivery")
    assert report["signal"] == "offered" and report["starts"] == ["08:00", "10:00"]
    assert len(report["windows"]) == 2 and report["mode"] == "delivery" and report["advisory"]
    days = [row(slot(i), day=i) for i in (24, 26)]
    gap = dd.interpret({**data, "available_days": days}, "42", DAY, mode="delivery")
    assert gap["reason"] == "gap_in_delivery_calendar" and gap["signal"] == "not_listed"
    for change in ({"mode": "pickup"}, {"pickup_selected": True}, {"schedule_url": CALENDAR},
                   {"storefront": view("pickup")}, {"storefront": None},
                   {"storefront": view("delivery", offers_delivery=False)}):
        assert dd.interpret({**data, **change}, "42", DAY, mode="delivery")["signal"] == "unknown"
    assert dd.interpret(evidence(row(slot())), "42", DAY, mode="delivery")["signal"] == "unknown"


@pytest.mark.parametrize("selected", [None, "ambiguous", "pickup"])
def test_no_delivery_request_without_unambiguous_delivery(selected):
    page = Mock(url=STORE)
    page.evaluate.return_value = view(selected)
    data = dd.capture(page, STORE, "42", DAY, mode="delivery")
    assert data["mode"] == "delivery" and "schedule_url" not in data
    page.evaluate.assert_called_once_with(dd._STOREFRONT, "42")


def storefront(header, *, lines="", controls=(), convenience=False, frame=None, dialog="", query_key=None):
    """Exercise the production snapshot with reduced DoorDash UI and Flight data."""
    if convenience or query_key is not None:
        query = {"queryKey": query_key or ["storepageFeed"], "state": {"data": {"page_metadata": header}}}
        props = {"initialReactQueryState": {"queries": [query]}}
    else:
        query = {"variables": {"storeId": "42", "fulfillmentType": "Pickup"},
                 "data": {"storepageFeed": {"storeHeader": header}}}
        props = {"additionalPlatformProps": {"apolloCacheData": [query]}}
    record = "4:" + json.dumps([[None, None, None, {"platformProps": props}]]) + "\n"
    fixture = {"chunks": frame(record) if frame else [record], "text": lines, "dialog": dialog,
               "controls": controls, "path": "/convenience/store/42/" if convenience else "/store/42/"}
    harness = r"""
    const f = JSON.parse(require('fs').readFileSync(0, 'utf8'));
    const innerWidth=415, innerHeight=835, location={pathname:f.path};
    const getComputedStyle = e => ({visibility:'visible'});
    const document = {
      readyState:'complete', title:'Test Store', body:{innerText:f.text}, querySelector:()=>null,
      scripts:f.chunks.map(c=>({textContent:'self.__next_f.push(' + JSON.stringify([1,c]) + ')'})),
      querySelectorAll: s => s.includes('role=dialog') && f.dialog ?
        [{getClientRects:()=>[{}], innerText:f.dialog}] : s.includes('Toggle') ? f.controls.map(c => ({
        getClientRects:()=>c.hidden ? [] : [{}], innerText:c.name,
        closest:s=>!c.outside && s==='[data-testid="scheduling-container"]',
        getAttribute:k=>c[k] || null
      })) : []
    };
    console.log(JSON.stringify((""" + dd._STOREFRONT + """)('42')));
    """
    return json.loads(subprocess.check_output(["node", "-e", harness], input=json.dumps(fixture), text=True))


def flight_text(value):
    return f"7c:T{len(value.encode('utf-8')):x},{value}"


def test_delivery_header_after_length_prefixed_text_without_newline():
    header = dict(id="42", name="Cake Slice", offersDelivery=True, offersPickup=False,
                  offersScheduling=True)
    info = storefront(header, lines="delivery time",
                      frame=lambda row: [flight_text("Café 🥧\nhttps://example.org/location"), row])
    assert info["name"] == "Cake Slice" and info["mode"] == "delivery"
    assert info["offers_scheduling"] is True
    assert dd._control_error(info, "delivery") is None
    assert dd._control_error(info, "pickup") == "pickup_not_supported"


def test_split_mosaic_header_and_text_in_same_chunk():
    def frame(row):
        text = flight_text("hello")
        return [text[:4], text[4:] + row[:35], row[35:]]

    info = storefront({"store_id": "42", "store_name": "Store", "offers_scheduling": False,
                       "selected_fulfillment_method": "FULFILLMENT_METHOD_PICKUP"},
                      convenience=True, frame=frame)
    assert info["name"] == "Store" and info["mode"] == "pickup"
    assert dd._control_error(info, "pickup") == "scheduling_not_supported"


@pytest.mark.parametrize("frame", [
    lambda row: [flight_text("description\n" + row + "footer")],
    lambda row: ["7c:Tffff,partial\n", row],
])
def test_text_is_never_treated_as_a_store_header(frame):
    info = storefront(dict(id="42", name="Fake", offersDelivery=True, offersPickup=False),
                      lines="delivery time", frame=frame)
    assert info["name"] == "" and info["mode"] is None
    assert info["offers_delivery"] is None


def test_visible_toggle_beats_requested_mode_and_ambiguous_modes_stop():
    header = dict(id="42", name="Store", offersDelivery=True, offersPickup=True)
    delivery = {"name": "Delivery", "aria-checked": "true"}
    pickup = {"name": "Pickup", "aria-checked": "true"}
    info = storefront(header, controls=[delivery], lines="Closed\nOpens Dec 26\nOrder for later")
    assert info["name"] == "Store" and info["mode"] == "delivery" and info["viewport"] == [415, 835]
    assert "Opens Dec 26" in info["status"]
    assert storefront(header, controls=[pickup, delivery])["mode"] == "ambiguous"
    assert storefront(header)["mode"] is None


def section(mode, pressed=True, **attrs):
    return {"role": "button", "data-testid": mode + "-section", "aria-pressed": str(pressed).lower(),
            "aria-label": mode.title() + ", Schedule", "name": mode.title() + "\nSchedule", **attrs}


def schedule(controls, *, store="42", selected="PICKUP"):
    # Mosaic omits page_metadata.store_id. The query key also contains the *requested* mode.
    header = {"offered_fulfillment_methods": ["FULFILLMENT_METHOD_PICKUP", "FULFILLMENT_METHOD_DELIVERY"]}
    if selected:
        header["selected_fulfillment_method"] = "FULFILLMENT_METHOD_" + selected
    return storefront(header, controls=controls, lines="Delivery\nSchedule\nPickup\nSchedule",
                      query_key=["storepageFeed", store, "FULFILLMENT_METHOD_PICKUP"])


@pytest.mark.parametrize("mode", ["pickup", "delivery"])
def test_mosaic_schedule_uses_visible_pressed_section_and_matching_store(mode):
    other = "delivery" if mode == "pickup" else "pickup"
    controls = [section(other, hidden=True), section(mode, hidden=True), section(other, False), section(mode)]
    info = schedule(controls, selected=mode.upper())
    assert info["mode"] == mode and info["store_id"] == "42"
    assert info["offers_pickup"] is True and info["offers_delivery"] is True
    assert [c["id"] for c in info["controls"] if c["selected"]] == [mode + "-section"]
    assert dd._control_error(info, mode) is None
    assert dd._control_error(info, other) == "mode_mismatch"


def test_mosaic_schedule_rejects_conflicts_and_missing_proof():
    pickup = section("pickup")
    assert schedule([pickup], store="99")["store_id"] is None
    assert schedule([pickup], selected="DELIVERY")["mode"] == "ambiguous"
    assert schedule([pickup, section("delivery")])["mode"] == "ambiguous"
    for controls in ([], [section("pickup", False)], [section("pickup", hidden=True)],
                     [section("pickup", outside=True)], [section("pickup", **{"aria-disabled": "true"})]):
        assert dd._control_error(schedule(controls), "pickup") is not None
    assert schedule([pickup], selected=None)["mode"] is None


def test_mosaic_cannot_use_single_method_fallback_without_pressed_section():
    header = {"offered_fulfillment_methods": ["FULFILLMENT_METHOD_PICKUP"],
              "selected_fulfillment_method": "FULFILLMENT_METHOD_PICKUP"}
    info = storefront(header, lines="Pickup", query_key=["storepageFeed", "42"],
                      controls=[section("pickup", hidden=True)])
    assert info["mode"] is None


def test_mosaic_schedule_respects_unsupported_service_and_conflicting_store_id():
    header = {"offered_fulfillment_methods": ["FULFILLMENT_METHOD_DELIVERY"],
              "selected_fulfillment_method": "FULFILLMENT_METHOD_PICKUP"}
    controls = [section("pickup")]
    info = storefront(header, controls=controls, query_key=["storepageFeed", "42"])
    assert dd._control_error(info, "pickup") == "pickup_not_supported"
    info = storefront({**header, "store_id": "42"}, controls=controls, query_key=["storepageFeed", "99"])
    assert info["store_id"] is None


def test_visible_solo_method_requires_matching_store_and_support():
    header = dict(id="42", name="Store", offersDelivery=True, offersPickup=False)
    assert storefront(header, lines="Delivery")["mode"] == "delivery"
    assert storefront(header, lines="Delivery\nPickup")["mode"] is None
    other = storefront({**header, "id": "7"}, lines="Delivery")
    assert other["mode"] is None and other["store_id"] is None
    assert storefront(header)["mode"] is None


def test_inactive_listing_stops_before_rechecking_a_labeled_pickup_address():
    msg = "Boston Market Catering is not active"
    snapshot = storefront({"id": "42"}, lines="Pick up this order at:\n" + msg)
    assert msg in snapshot["status"]
    assert dd._control_error(snapshot, "pickup") == "inactive_listing"


def test_unavailable_store_dialog_without_header_or_controls():
    snapshot = storefront({}, frame=lambda row: [], dialog="This store isn't available\nBrowse other stores")
    assert dd._control_error(snapshot, "pickup") == "inactive_listing"
    assert dd._control_error(snapshot, "delivery") == "inactive_listing"
    assert not dd._INACTIVE.search("This store isn't available for delivery")


def test_delivery_address_prompt_has_no_bearing_on_pickup():
    snap = storefront({"id": "42"}, lines="Enter address\nto see delivery time",
                      controls=[{"name": "Pickup", "aria-checked": "true"}])
    assert dd._control_error(snap, "delivery") == "delivery_address_required"
    assert dd._control_error(snap, "pickup") is None


def test_convenience_selected_method_and_ambiguous_label():
    info = storefront({"store_id": "42", "selected_fulfillment_method": "FULFILLMENT_METHOD_PICKUP",
                       "store_name": "Corner shop"}, convenience=True, lines="Unavailable")
    assert info["layout"] == "convenience" and info["mode"] == "pickup"
    assert info["status"] == ["Unavailable"]
    assert storefront({}, convenience=True, lines="delivery time")["mode"] is None
