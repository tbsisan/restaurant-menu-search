import csv
import io
import json
from contextlib import nullcontext
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

import holiday_pickup as holiday

DAY = date(2026, 12, 25)
STORE = "12345678-1234-1234-1234-123456789012"
URL = f"https://www.ubereats.com/store/diner/{STORE}"


def slot(start=690, *, state="PRIMARY", day=DAY, stamp=None):
    window = {"date": day.isoformat(), "startTime": start, "startTimeSeconds": stamp}
    return {"timeWindowViewModel": {"viewState": state, "timeWindow": window}}


def calendar(items, state="PRIMARY"):
    return {
        "uuid": STORE, "title": "Diner", "location": {"address": "1 Main St"},
        "scheduledOrderInfo": {"isSchedulable": True},
        "timeWindowPicker": {
            "headerText": {"accessibilityText": "Schedule pickup"},
            "dates": [{"date": DAY.isoformat(), "viewState": state, "listItems": items}],
        },
    }


def test_distinct_enabled_local_pickup_starts_only():
    data = calendar([slot(), slot(), slot(700, state="DISABLED"), slot(720),
                     slot(day=date(2026, 12, 24)), slot(-1), slot(1440)])
    assert holiday.pickup_signal(data, DAY) == ("offered", 2, False)


def test_only_explicit_disabled_empty_day_is_negative():
    assert holiday.pickup_signal(calendar([], "DISABLED"), DAY) == ("disabled", 0, False)
    assert holiday.pickup_signal(calendar([]), DAY)[0] == "unknown"
    assert holiday.pickup_signal(calendar([slot()], "DISABLED"), DAY)[0] == "unknown"
    assert holiday.pickup_signal(calendar([slot()]), date(2026, 12, 26))[0] == "unknown"


def test_missing_and_delivery_calendars_are_uninformative():
    data = calendar([slot()])
    data["timeWindowPicker"]["headerText"]["accessibilityText"] = "Schedule delivery"
    assert holiday.pickup_signal(data, DAY)[0] == "unknown"
    del data["timeWindowPicker"]
    data["adaptedDeliveryHoursInfos"] = {"dates": [DAY.isoformat()]}
    assert holiday.pickup_signal(data, DAY)[0] == "unknown"
    paused = calendar([slot()])
    paused["scheduledOrderInfo"]["isSchedulable"] = False
    assert holiday.pickup_signal(paused, DAY)[0] == "unknown"


def test_clock_conflict_and_local_date_boundary():
    def stamp(hour):
        return int(datetime(2026, 12, 26, hour, tzinfo=timezone.utc).timestamp())

    # 23:00 Detroit is already the 26th UTC. Midnight Detroit is the following day.
    assert holiday.pickup_signal(calendar([slot(1380, stamp=stamp(4))]), DAY) == ("offered", 1, False)
    assert holiday.pickup_signal(calendar([slot(1320, stamp=stamp(4))]), DAY) == ("offered", 1, True)
    assert holiday.pickup_signal(calendar([slot(1380, stamp=stamp(5))]), DAY) == ("unknown", None, True)


@pytest.mark.parametrize("offset,label,expected", [
    (1, "11:30 PM–12:00 AM", [1410]),
    (2, "11:30 PM–12:00 AM", [1410]),
    (1, "11:30 AM–12:00 PM", []),
    (1, "11:15 PM–11:45 PM", []),
    (3, "11:30 PM–12:00 AM", []),
])
def test_displayed_late_starts_keep_clock_warning(offset, label, expected):
    stamp = datetime(2026, 12, 26, 4 + offset, 30, tzinfo=timezone.utc)
    item = slot(1410, stamp=int(stamp.timestamp()))
    item["timeWindowViewModel"]["text"] = {"accessibilityText": label}
    data = calendar([item, item])
    assert holiday.pickup_slots(data, DAY) == ("offered" if expected else "unknown", expected, True)
    assert holiday.pickup_signal(data, date(2026, 12, 26)) == ("unknown", None, False)


def receipt(path: Path, data, **changes):
    request = {"diningMode": "PICKUP", "storeUuid": STORE, "time": {"asap": True}}
    doc = {"endpoint": "getStoreV1", "request_body": request | changes,
           "response": {"http_status": 200, "body": {"status": "success", "data": data}}}
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(doc))
    return path


@pytest.mark.parametrize("changes", [{"storeUuid": "elsewhere"}, {"diningMode": "DELIVERY"},
                                     {"time": {"scheduled": True}}])
def test_identity_mode_and_time_must_match(tmp_path, changes):
    with pytest.raises(ValueError, match="matching pickup"):
        holiday.read_receipt(receipt(tmp_path / "a", calendar([slot()]), **changes), DAY)


def test_pair_latest_per_store_without_counting_unknown_as_withdrawn(tmp_path):
    def sample(day, data):
        return receipt(tmp_path / f"202612{day}T010203000000Z" / "store-end.json", data)

    old = sample(19, calendar([], "DISABLED"))
    recent = sample(20, calendar([slot()]))
    baseline = holiday.load([recent, old, recent], DAY)
    newer = holiday.load([sample(23, calendar([], "DISABLED"))], DAY)
    output = io.StringIO()
    assert holiday.report(baseline, newer, DAY, output) == {("offered", "disabled"): 1}
    assert list(csv.DictReader(io.StringIO(output.getvalue())))[0]["previous_et"].startswith("2026-12-19T20")
    assert holiday.report(baseline, {}, DAY, io.StringIO()) == {("offered", "missing"): 1}
    missing = holiday.load([sample(24, calendar([]))], DAY)
    assert holiday.report(baseline, missing, DAY, io.StringIO()) == {("offered", "unknown"): 1}
    with pytest.raises(ValueError, match="newer"):
        holiday.report(newer, baseline, DAY, io.StringIO())


def test_no_live_mode_without_explicit_route():
    with patch("sys.argv", ["holiday_pickup", DAY.isoformat(), "old.json", "--refresh-into", "new"]):
        with pytest.raises(SystemExit) as exc:
            holiday.main()
    assert exc.value.code == 2


def query(data, *, uid=STORE, mode="PICKUP", time=None):
    time = time or {"asap": True}
    return {"queryKey": ["getStoreV1", {"storeUuid": uid, "diningMode": mode, "time": time},
                         {"diningMode": mode, "deliveryTime": time}], "data": data}


@pytest.fixture
def storefront(monkeypatch):
    page = Mock(url=URL, queries=[], mode={"selected": ["PICKUP"], "offered": ["PICKUP"]})
    page.title.return_value = "Diner"
    page.evaluate.side_effect = lambda js, *args: page.mode if js == holiday.MODE_STATE_JS else page.queries
    page.landing.return_value = Mock(status=200, ok=True)
    monkeypatch.setattr(holiday, "goto_storefront", page.landing)
    monkeypatch.setattr(holiday, "post_read", page.api)
    return page


@pytest.mark.parametrize("data,expected", [
    (calendar([slot()]), "offered"), (calendar([], "DISABLED"), "disabled"),
])
def test_embedded_day_needs_no_request_or_visible_scheduler(storefront, tmp_path, data, expected):
    storefront.queries = [query(calendar([slot()]), mode="DELIVERY"), query(data)]
    doc = holiday.capture_calendar(storefront, URL + "?diningMode=DELIVERY#order", STORE, DAY)
    storefront.landing.assert_called_once_with(storefront, URL + "?diningMode=PICKUP", timeout=35000, evidence={})
    storefront.api.assert_not_called()
    storefront.remove_listener.assert_called_once_with(*storefront.on.call_args.args)
    assert doc["calendar_source"] == "storefront"
    doc.update(source_url=URL, observed_at="2026-12-24T11:00:00-05:00")
    path = tmp_path / "pickup.ue.json"
    path.write_text(json.dumps(doc))
    assert holiday.read_receipt(path, DAY).signal == expected


@pytest.mark.parametrize("queries", [
    [], [query(calendar([]))], [query(calendar([slot()]), mode="DELIVERY")],
    [query(calendar([slot()]), time={"scheduledAt": 123})],
    [query(calendar([slot()]), uid="different")],
    [query(dict(calendar([slot()]), uuid="different"))],
    [query(calendar([slot()])), query(calendar([], "DISABLED"))],
    [query(dict(calendar([slot()]), timeWindowPicker={"headerText": "malformed"}))],
])
def test_unusable_embed_falls_back_once_on_verified_pickup_page(storefront, queries):
    storefront.queries = queries
    storefront.api.return_value = {"response": {"body": {"data": calendar([slot()])}}}
    doc = holiday.capture_calendar(storefront, URL, STORE, DAY)
    assert doc["calendar_source"] == "api"
    storefront.api.assert_called_once()
    assert storefront.api.call_args.args[1:] == (
        storefront, "getStoreV1", {"storeUuid": STORE, "time": {"asap": True},
                                   "diningMode": "PICKUP", "cbType": "EATER_ENDORSED"})


def test_fallback_rejects_wrong_store(storefront):
    storefront.api.return_value = {"response": {"body": {"data": {"uuid": "different"}}}}
    with pytest.raises(holiday.CaptureReadError, match="Unexpected store"):
        holiday.capture_calendar(storefront, URL, STORE, DAY)


@pytest.mark.parametrize("case", ["redirect", "delivery", "challenge", "refused", "missing"])
def test_unverified_page_never_probes_again(storefront, case):
    if case == "redirect":
        storefront.url = URL[:-1] + "0"
    elif case == "delivery":
        storefront.mode = {"selected": ["DELIVERY"], "offered": ["DELIVERY"]}
    elif case == "challenge":
        storefront.title.return_value = "Verify you are human"
    elif case == "refused":
        storefront.landing.return_value = Mock(status=403, ok=False)
    else:
        storefront.landing.return_value = None
    with pytest.raises((ValueError, holiday.CaptureReadError)):
        holiday.capture_calendar(storefront, URL, STORE, DAY)
    storefront.api.assert_not_called()
    storefront.remove_listener.assert_called_once_with(*storefront.on.call_args.args)


@pytest.mark.parametrize("status", [403, 429])
def test_native_refusal_prevents_fallback(storefront, status):
    def refuse(*args):
        callback = storefront.on.call_args.args[1]
        callback(Mock(status=status, url="https://www.ubereats.com/_p/api/getStoreV1"))

    storefront.wait_for_timeout.side_effect = refuse
    with pytest.raises(holiday.CaptureReadError) as exc:
        holiday.capture_calendar(storefront, URL, STORE, DAY)
    assert exc.value.http_status == status
    storefront.api.assert_not_called()


def test_refresh_reads_each_store_and_checks_the_requested_date(storefront, tmp_path):
    second = STORE[:-1] + "0"
    urls = [URL, URL.replace(STORE, second)]
    stores = {uid: Mock(url=url) for uid, url in zip([STORE, second], urls)}

    def land(page, url, **options):
        page.url = url
        uid = holiday.store_id_from_url(url)
        page.queries = [query(dict(calendar([slot()]), uuid=uid), uid=uid)]
        return Mock(ok=True, status=200)

    storefront.landing.side_effect = land
    with patch.object(holiday, "verified_page", return_value=nullcontext(storefront)):
        holiday.refresh(stores, "example", tmp_path / "new", DAY)
    assert storefront.landing.call_count == 2
    storefront.api.assert_not_called()
    assert set(holiday.load((tmp_path / "new").glob("*.ue.json"), DAY)) == set(stores)
    storefront.api.return_value = {"response": {"body": {"data": calendar([])}}}
    holiday.capture_calendar(storefront, URL, STORE, date(2026, 12, 26))
    storefront.api.assert_called_once()


def test_offline_compare_uses_store_id_and_timestamp(tmp_path, capsys):
    earlier = receipt(tmp_path / "20261221T220000000000Z" / "store-end.json", calendar([slot()]))
    newer = receipt(tmp_path / "later" / "other-name.ue.json", calendar([], "DISABLED"))
    doc = json.loads(newer.read_text())
    doc.update(source_url=f"https://www.ubereats.com/store/diner/{STORE}",
               observed_at="2026-12-24T00:00:00+00:00")
    newer.write_text(json.dumps(doc))
    argv = ["holiday_pickup", DAY.isoformat(), str(earlier), "--compare-with", str(newer.parent)]
    with patch("sys.argv", argv), patch.object(holiday, "refresh") as refresh:
        holiday.main()
        refresh.assert_not_called()
    output = capsys.readouterr()
    row, = csv.DictReader(io.StringIO(output.out))
    assert row["checked_et"] == "2026-12-23T19:00:00-05:00"
    assert row["signal"] == "disabled" and row["previous_signal"] == "offered"
    assert "offered -> disabled  1" in output.err
    doc["source_url"] = doc["source_url"][:-1] + "0"
    newer.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="URL mismatch"):
        holiday.read_receipt(newer, DAY)


def pending_calendar():
    items = []
    for minute, label in [(660, "11:00 AM–11:30 AM"), (675, "11:15 AM–11:45 AM")]:
        item = slot(minute)
        item["timeWindowViewModel"]["text"] = {"accessibilityText": label}
        items.append(item)
    data = calendar(items)
    data["timeWindowPicker"]["dates"][0]["secondaryText"] = {"accessibilityText": "Dec 25"}
    data["scheduledOrderInfo"]["isSchedulable"] = None
    return data


def ui_proof(**changes):
    return dict(status="actionable", store_id=STORE, ready=True, mode="PICKUP", timezone="America/Detroit",
                day=DAY.isoformat(), date_label="Dec 25", option="11:00AM-11:30AM", dismissed=True) | changes


def test_unset_flag_needs_an_actionable_matching_option(tmp_path):
    path = receipt(tmp_path / "20261224T120000000000Z" / "store-end.json", pending_calendar())
    doc = json.loads(path.read_text())
    result = holiday.inspect_calendar(doc, DAY)
    assert (result["signal"], result["reason"], result["pending_starts"]) == (
        "unknown", "scheduling_flag_unset", 2)
    assert not result["starts"] and not holiday.missing_controls(doc, DAY)
    doc["picker_validation"] = ui_proof()
    assert holiday.inspect_calendar(doc, DAY)["starts"] == ["11:00"]
    path.write_text(json.dumps(doc))
    actual = holiday.read_receipt(path, DAY)
    assert (actual.signal, actual.slots) == ("offered", 1)


@pytest.mark.parametrize("change", [
    {"mode": "DELIVERY"}, {"store_id": "other"}, {"day": "2026-12-26"},
    {"date_label": "Dec 26"}, {"timezone": "America/Chicago"}, {"dismissed": False},
    {"status": "disabled_option"}, {"option": "11:00AM-11:45AM"}, {"ready": False},
])
def test_unverified_ui_cannot_enable_raw_times(tmp_path, change):
    doc = json.loads(receipt(tmp_path / "test" / "data.json", pending_calendar()).read_text())
    doc["picker_validation"] = ui_proof(**change)
    assert holiday.inspect_calendar(doc, DAY)["signal"] == "unknown"


def test_day_disabled_current_outage_and_no_picker_are_distinct(tmp_path):
    doc = json.loads(receipt(tmp_path / "test" / "data.json", calendar([], "DISABLED")).read_text())
    data = doc["response"]["body"]["data"]
    data["closedMessage"] = "Currently unavailable"
    result = holiday.inspect_calendar(doc, DAY)
    assert result["reason"] == "disabled_in_picker"
    assert result["current_message"] == "Currently unavailable"
    data["timeWindowPicker"] = None
    assert holiday.inspect_calendar(doc, DAY)["reason"] == "current_outage"
    del data["closedMessage"]
    assert holiday.inspect_calendar(doc, DAY)["reason"] == "missing_picker"


@pytest.mark.parametrize("case", ["blocked", "wrong_label", "restricted", "explicit_false", "delivery"])
def test_do_not_open_unverified_or_restricted_picker(storefront, case):
    data = pending_calendar()
    if case == "blocked":
        data["closedMessage"] = "Not accepting orders right now"
    elif case == "wrong_label":
        data["timeWindowPicker"]["dates"][0]["secondaryText"]["accessibilityText"] = "Dec 26"
    elif case == "restricted":
        storefront.mode["ordering_banner"] = "Not accepting orders"
    elif case == "explicit_false":
        data["scheduledOrderInfo"]["isSchedulable"] = False
    else:
        data["timeWindowPicker"]["headerText"]["accessibilityText"] = "Schedule delivery"
    storefront.queries = [query(data)]
    request = storefront.queries[0]["queryKey"][1]
    storefront.api.return_value = {
        "endpoint": "getStoreV1", "request_body": request,
        "response": {"http_status": 200, "body": {"status": "success", "data": data}},
    }
    with patch.object(holiday, "check_picker") as check:
        doc = holiday.capture_calendar(storefront, URL, STORE, DAY, verify_picker=True)
        check.assert_not_called()
    assert holiday.inspect_calendar(doc, DAY)["signal"] == "unknown"
    assert not holiday.missing_controls(doc, DAY)


@pytest.mark.parametrize("outcome", ["actionable", "disabled_option", "dismiss_failed"])
def test_guarded_ui_uses_a_trial_then_escapes_without_selecting_time(storefront, outcome):
    playwright = pytest.importorskip("playwright.sync_api")
    storefront.queries = [query(pending_calendar())]
    storefront.evaluate.side_effect = lambda js, *args: (
        storefront.mode if js == holiday.MODE_STATE_JS else
        "America/Detroit" if "resolvedOptions" in js else storefront.queries)
    dialog, opener, tab, time = Mock(), Mock(), Mock(), Mock()
    dialog.count.side_effect = [0, 1, 1]
    storefront.locator.side_effect = [dialog, Mock(filter=Mock(return_value=opener)), Mock()]
    storefront.get_by_text.return_value.filter.return_value.count.return_value = 0
    dialog.get_by_text.return_value.filter.return_value.count.return_value = 1
    dialog.locator.side_effect = [Mock(filter=Mock(return_value=tab)), Mock(filter=Mock(return_value=Mock(first=time, count=Mock(return_value=1))))]
    for control in [opener, tab]:
        control.count.return_value = 1
        control.evaluate.return_value = False
        control.get_attribute.return_value = None
    tab.and_.return_value.count.side_effect = [0, 1]
    time.inner_text.return_value = "11:00 AM – 11:30 AM"
    time.evaluate.return_value = outcome == "disabled_option"
    if outcome == "dismiss_failed":
        dialog.wait_for.side_effect = playwright.TimeoutError("still visible")
    doc = holiday.capture_calendar(storefront, URL, STORE, DAY, verify_picker=True)
    result = holiday.inspect_calendar(doc, DAY)
    assert result["picker_status"] == outcome
    assert result["starts"] == (["11:00"] if outcome == "actionable" else [])
    storefront.api.assert_not_called()
    opener.click.assert_called_once()
    tab.click.assert_called_once()
    if outcome == "disabled_option":
        time.click.assert_not_called()
    else:
        time.click.assert_called_once()
        assert time.click.call_args.kwargs["trial"] is True
    storefront.keyboard.press.assert_called_once_with("Escape")


@pytest.mark.parametrize("status,retry", [
    ("missing_opener", True), ("missing_option", True), ("missing_date", True),
    ("disabled_option", False), ("restricted", False), ("existing_dialog", False),
    ("picker_timeout", False), ("actionable", False),
])
def test_compare_layout_only_for_missing_controls(tmp_path, status, retry):
    doc = json.loads(receipt(tmp_path / "test" / "data.json", pending_calendar()).read_text())
    doc["picker_validation"] = ui_proof(status=status)
    assert not holiday.missing_controls({**doc, "navigation_wait": {"initial_status": 403}}, DAY)
    paths = tmp_path / "fresh"
    from contextlib import contextmanager
    visits = []

    @contextmanager
    def browser(route, *, viewport):
        assert route == "test-route"
        assert not visits or visits[-1] == "closed"
        visits.append(viewport)
        yield Mock()
        visits.append("closed")

    with patch.object(holiday, "verified_page", browser), patch.object(holiday, "capture_calendar", return_value=doc):
        holiday.refresh({STORE: Mock(url=URL)}, "test-route", paths, DAY, verify_picker=True, compare_layout=True)
    assert visits == [(1280, 800), "closed"] + ([(415, 835), "closed"] if retry else [])
    assert len(list(paths.glob("*.ue.json"))) == 1
    assert len(list((paths / "narrow").glob("*.ue.json"))) == int(retry)


@pytest.mark.parametrize("args", [["--verify-picker"], ["--compare-layout"]])
def test_picker_flags_require_explicit_refresh(args):
    with patch("sys.argv", ["holiday_pickup", DAY.isoformat(), "old.json", *args]):
        with pytest.raises(SystemExit):
            holiday.main()
    with pytest.raises(ValueError):
        holiday.refresh({STORE: Mock(), "other": Mock()}, "route", Path("."), DAY,
                        verify_picker=True, compare_layout=True)


@pytest.mark.parametrize("passive,expected", [(True, "missing_opener"), (False, "existing_dialog")])
def test_picker_leaves_privacy_choices_and_unrelated_dialogs_untouched(storefront, passive, expected):
    pytest.importorskip("playwright.sync_api")
    storefront.queries = [query(pending_calendar())]
    storefront.evaluate.side_effect = lambda js, *args: (
        storefront.mode if js == holiday.MODE_STATE_JS else
        "America/Detroit" if "resolvedOptions" in js else storefront.queries)
    notice, dialogs, opener = Mock(), Mock(), Mock()
    notice.count.return_value = 1
    notice.evaluate.return_value = passive
    dialogs.count.return_value = 0
    opener.filter.return_value.count.return_value = 0
    storefront.locator.side_effect = [notice, dialogs, opener]
    storefront.get_by_text.return_value.filter.return_value.count.return_value = 0
    doc = holiday.capture_calendar(storefront, URL, STORE, DAY, verify_picker=True)
    assert doc["picker_validation"]["status"] == expected
    assert holiday.missing_controls(doc, DAY) is passive
    assert holiday.inspect_calendar(doc, DAY)["signal"] == "unknown"
    notice.click.assert_not_called()
    storefront.keyboard.press.assert_not_called()
