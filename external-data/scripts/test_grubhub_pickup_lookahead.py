"""Offline Grubhub checks using the browser timepicker's response shape."""
import json
import shutil
import subprocess
from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock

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


def test_stop_before_interacting_after_branch_redirect():
    pytest.importorskip("playwright.sync_api")
    page = MagicMock(url=URL.replace(STORE, "123"))
    assert gh.capture(page, URL, STORE, DAY)["error"] == "wrong_store"
    page.wait_for_function.assert_not_called()
    assert page.on.call_count == 2
    assert page.remove_listener.call_args_list == page.on.call_args_list[::-1]


@pytest.mark.skipif(not shutil.which("node"), reason="Requires Node for offline picker state")
def test_distance_warning_behind_pickup_dialog_does_not_hide_later():
    script = """
    const visible = {getClientRects: () => [1], getBoundingClientRect: () => ({}),
        classList: {contains: () => false}, getAttribute: () => null};
    const controls = {'out-of-delivery-switch-pickup': visible};
    const document = {
        title: '', querySelector: () => null, elementFromPoint: () => null,
        querySelectorAll: selector => [controls[selector.split('"')[1]]].filter(Boolean)
    };
    const before = next([]);
    controls['when-for-header'] = visible;
    controls['apply-when-for'] = {...visible, innerText: 'Pickup'};
    controls['when-for-tab-later'] = visible;
    const after = next([before.click]);
    console.log(JSON.stringify([before, after]));
    """
    result = subprocess.check_output(["node", "-e", "const next = " + gh._NEXT + ";\n" + script], text=True)
    assert json.loads(result) == [{"click": "out-of-delivery-switch-pickup"}, {"click": "when-for-tab-later"}]


def _steps(*states):
    return [SimpleNamespace(json_value=lambda value=state: value) for state in states]


@pytest.mark.parametrize("interrupted", [False, True])
def test_automatic_modal_displaces_order_method_before_click(evidence, interrupted):
    timeout = pytest.importorskip("playwright.sync_api").TimeoutError
    page = MagicMock(url=URL)
    radio, later = MagicMock(), MagicMock()
    page.locator.side_effect = [radio, later]
    first = {"click": "order-method-radio-option-PICKUP"}
    second = {"click": "when-for-tab-later"}
    page.wait_for_function.side_effect = _steps(first, first, second, evidence["calendar"])
    if interrupted:
        radio.hover.side_effect = timeout("covered")
    page.evaluate.side_effect = [second, second]
    trace = {"actions": []}
    assert gh._open_calendar(page, STORE, trace) == evidence["calendar"]
    waits = [call.kwargs["timeout"] for call in page.wait_for_function.call_args_list]
    assert waits == [35000, 12000, 12000, 12000]
    assert trace["displaced"] == [first["click"]]
    assert trace["actions"] == [second["click"]]
    radio.click.assert_not_called()
    later.click.assert_called_once()


def test_never_reissues_ambiguous_click_or_clicks_after_redirect():
    timeout = pytest.importorskip("playwright.sync_api").TimeoutError
    page = MagicMock(url=URL)
    first = {"click": "schedule-order-button"}
    page.wait_for_function.side_effect = _steps(first, first, first)
    page.evaluate.side_effect = [first, False]
    page.locator.return_value.click.side_effect = timeout("interrupted")
    assert gh._open_calendar(page, STORE, {"actions": []}) == {"error": "unstable_picker"}
    page.locator.return_value.click.assert_called_once()
    page = MagicMock(url=URL)
    page.wait_for_function.side_effect = _steps(first, first)
    page.locator.return_value.hover.side_effect = lambda **kw: setattr(page, "url", URL.replace(STORE, "55"))
    assert gh._open_calendar(page, STORE, {"actions": []}) == {"error": "wrong_store"}
    page.locator.return_value.click.assert_not_called()


@pytest.mark.skipif(not shutil.which("node"), reason="Requires Node for offline picker state")
@pytest.mark.parametrize("ack,controls,reason", [
    (STORE, [], "closed_now_no_preorder"),
    ("2345", [], "picker_unavailable"),
    (STORE, ["schedule-order-button"], "picker_unavailable"),
    (STORE, ["order-method-radio-option-PICKUP"], "pickup_no_schedule_control"),
])
def test_missing_preorder_does_not_disable_a_date(monkeypatch, ack, controls, reason):
    timeout = pytest.importorskip("playwright.sync_api").TimeoutError
    script = """
    const el = {getClientRects: () => [1], innerText: 'Closed'};
    const getComputedStyle = () => ({visibility: 'visible'});
    const ids = controls.length ? controls : ['restaurant-order-settings'];
    const document = {
        readyState: 'complete', querySelector: () => ({value:'PICKUP'}),
        querySelectorAll: sel => ids.includes(sel.split('"')[1]) ? [el] : []
    };
    const performance = {getEntriesByType: () => [
        {name:'https://api-gtm.grubhub.com/restaurants/'+ack+'?location=private'}
    ]};
    console.log(JSON.stringify(inspect(store)));
    """
    params = json.dumps([ack, controls, STORE])
    js = f"const [ack, controls, store] = {params}; const inspect = " + gh._CONTROLS + ";\n" + script
    page = MagicMock(url=URL)
    page.evaluate.return_value = json.loads(subprocess.check_output(["node", "-e", js], text=True))
    monkeypatch.setattr(gh, "goto_storefront", lambda *a, **kw: SimpleNamespace(ok=True))
    page.wait_for_function.side_effect = timeout("initial control")
    captured = gh.capture(page, URL, STORE, DAY)
    assert captured["stage"] == "initial_control"
    assert captured["failure"] == "TimeoutError" and "private" not in json.dumps(captured)
    assert gh.interpret(captured, STORE, DAY) == {"reason": reason, "signal": "unknown", "starts": []}


@pytest.mark.skipif(not shutil.which("node"), reason="Requires Node for offline picker state")
def test_do_not_reopen_delivery_when_pickup_selector_is_absent():
    script = """
    const button = {getClientRects: () => [1], getBoundingClientRect: () => ({}),
        classList: {contains: () => false}, getAttribute: () => null};
    const controls = {'cart-edit-modal': button, 'whenfor-launcher': button};
    const document = {
        title: '', querySelector: () => null, elementFromPoint: () => null,
        querySelectorAll: selector => [controls[selector.split('"')[1]]].filter(Boolean)
    };
    const used = ['close-cart-edit-modal'];
    const initial = next(used);
    controls['single-order-method-available-header'] = {...button, innerText:'Delivery only'};
    const delivery = next(used);
    controls.togglePickup = button;
    console.log(JSON.stringify([initial, delivery, next(used)]));
    """
    result = subprocess.check_output(["node", "-e", "const next = " + gh._NEXT + ";\n" + script], text=True)
    assert json.loads(result) == [{"unavailable": "no_pickup_selector"},
                                  {"unavailable": "delivery_only"}, {"click": "togglePickup"}]
