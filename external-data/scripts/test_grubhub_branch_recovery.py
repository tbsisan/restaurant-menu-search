"""Exercise Grubhub redirects and pickup resets, including price and store isolation."""
import json
from unittest.mock import Mock

import pytest

import grubhub_branch_recovery as branch
import grubhub_order_mode as modes
import shallow_grubhub
from test_grubhub_menu import gh
from test_grubhub_order_mode import clock
from test_shallow_grubhub import TARGET, visit


OTHER = "https://www.grubhub.com/restaurant/other/99"
ROW = dict(id="12", street="123 Main Street", buttons=["12"])
OTHER_ROW = dict(id="99", street="880 Main St", buttons=["99"])
PIN = "5 Outer Drive West, Allen Park, MI"


def mismatch():
    return modes.ControlFailure("Redirected", "grubhub_branch_mismatch", {"restaurant_id": "99"})


class Browser:
    proxy = {"host": "fixture"}
    route_verified = True

    def __init__(self):
        self.url = OTHER
        self.ui = dict(picker=0, switchable=True, blocked=False, signed_out=True, pin=True,
                       input=False, suggestions=[])
        self.rows = [OTHER_ROW, ROW]
        self.options = [PIN]
        self.clicks = []
        self.typed = []
        self.reopened = []
        self.final = dict(restaurant_id="12", request_matches_restaurant=True, last_request_mode="PICKUP",
                          request_started_ms=2001, selected="PICKUP")
        self.select = Mock(return_value=dict(selected_mode="pickup", ui_verified=True))

    def evaluate(self, tab, js):
        assert tab == "tab"
        if js == "location.href":
            return self.url
        if js == branch.STATE_JS:
            return dict(self.ui, url=self.url, rows=self.rows if self.ui["picker"] else [])
        if js == modes.ORDER_MODE_STATE_JS:
            return self.final
        assert js == "performance.timeOrigin + performance.now()"
        return 2000

    def click(self, tab, selector, timeout_ms):
        self.clicks.append(selector)
        if selector == branch.SWITCH:
            self.ui.update(picker=1, blocked=True)
        elif selector == branch.PIN:
            assert self.ui["signed_out"] and not self.ui["blocked"]
            self.ui.update(input=True)
        elif selector.startswith(branch.OPTION):
            assert PIN in selector
            self.ui.update(input=False)
        else:
            assert self.ui["picker"] == 1 and 'data-testid="select-location-12"' in selector
            self.url = TARGET["url"]

    def press(self, tab, key):
        assert key == "Escape" and self.ui["picker"]
        self.ui.update(picker=0, blocked=False)

    def type_address(self, tab, selector, text):
        assert selector == branch.ADDRESS and self.ui["input"]
        self.typed.append(text)
        self.ui.update(suggestions=self.options)

    def reopen_branch(self, tab, url):
        self.reopened.append(url)
        self.url = url

    def recover(self):
        return branch.recover_pickup_branch(self, "tab", TARGET["url"], TARGET["street"],
                                            (42.3, -83.21), self.select, mismatch())


@pytest.mark.parametrize("route, target_mode", [
    ("picker", "pickup"), ("blocked_picker", "pickup"), ("blocked_picker", "delivery"), ("pin", "delivery")
])
def test_redirect_through_actual_pickup_cli(tmp_path, visit, clock, monkeypatch, route, target_mode):
    # Switching the wrong store to delivery must not determine the target's mode.
    import shallow_harvest as harvest

    client = gh.CamoufoxRestClient()
    menu_eval = client.evaluate.side_effect
    browser = Browser()
    browser.ui.update(blocked=route == "blocked_picker", switchable=route != "pin")
    delivery_target = target_mode == "delivery"
    if route == "pin":
        monkeypatch.setattr(branch, "public_address", lambda _: ("5 W Outer Dr", "Allen Park"))
        client.type_address.side_effect = browser.type_address
        client.reopen_branch.side_effect = browser.reopen_branch
    if delivery_target:
        visit[1]["selected_mode"] = "DELIVERY"
    fetch = Mock(wraps=gh.fetch_full_catalog)
    monkeypatch.setattr(gh, "fetch_full_catalog", fetch)

    def read(tab, js):
        if js == "performance.now()":
            return clock[0] * 1000
        if js == modes.ORDER_MODE_STATE_JS:
            store = branch._branch(browser.url)
            # Taco Bell showed the delivery-only modal at the requested
            # store after the pin change, with a pickup request still visible.
            if (store == "99" and browser.ui["blocked"]) or (
                    store == "12" and route == "pin" and modes.DELIVERY_ONLY_SWITCH not in browser.clicks):
                return dict(document_state="complete", restaurant_id=store, delivery_only=True,
                            delivery_switch=True, blocked=True, request_matches_restaurant=True,
                            last_request_mode="PICKUP")
            if store == "12" and delivery_target:
                return dict(document_state="complete", restaurant_id=store, delivery_header=True,
                            offered=[], blocked=False, request_matches_restaurant=True,
                            last_request_mode="DELIVERY", request_started_ms=2200)
            mode = "PICKUP" if pickup in browser.clicks else "DELIVERY"
            return dict(document_state="complete", restaurant_id=store, selected=mode,
                        offered=["DELIVERY", "PICKUP"], actionable=["DELIVERY", "PICKUP"],
                        blocked=False, last_request_mode=mode, request_started_ms=2200,
                        request_matches_restaurant=True)
        if js in (gh.CATEGORY_TABS_JS, gh.SCROLL_STATE_JS, gh.EXTRACT_JS):
            assert browser.url == TARGET["url"] and (delivery_target or pickup in browser.clicks)
            return menu_eval(tab, js)
        return browser.evaluate(tab, js)

    pickup = '[data-testid="order-method-radio-option-PICKUP"]'

    def click(tab, selector, **kwargs):
        if selector == modes.DELIVERY_ONLY_SWITCH:
            assert browser.url == (TARGET["url"] if route == "pin" else OTHER)
            browser.ui["blocked"] = False
            browser.clicks.append(selector)
        elif selector == pickup:
            assert browser.url == TARGET["url"] and not delivery_target
            browser.clicks.append(selector)
        else:
            assert selector != branch.SWITCH or not browser.ui["blocked"]
            browser.click(tab, selector, **kwargs)

    client.click.side_effect = click
    client.evaluate.side_effect = read
    monkeypatch.setattr(gh, "select_order_mode", modes.select_order_mode)
    attempt = tmp_path / "attempts/one"
    doc = shallow_grubhub.capture(TARGET, attempt, "fixture", lookahead=delivery_target)
    assert harvest.publish(attempt, TARGET, doc, 30, doc["captured_at"])
    assert harvest.completed(tmp_path / "menu.json", TARGET)
    assert doc["branch_recovery"] == ("public_address" if route == "pin" else "switch_location")
    assert doc["redirected_from"] == "99" and doc["source_url"] == TARGET["url"]
    if route == "pin":
        assert doc["public_pin_applied"] and browser.clicks[-1] == modes.DELIVERY_ONLY_SWITCH
        client.reopen_branch.assert_called_once_with("tab", TARGET["url"])
    else:
        before = [modes.DELIVERY_ONLY_SWITCH] if route == "blocked_picker" else []
        assert browser.clicks[:len(before)+1] == before + [branch.SWITCH]
        assert browser.clicks[len(before)+2:] == ([] if delivery_target else [pickup])
        client.reopen_branch.assert_not_called()
    assert fetch.call_args.args[-1] == target_mode
    if delivery_target:
        assert doc["scope"] == "catalog_only" and doc["ordering_status"] == "delivery_catalog"
        assert doc["ordering_notice"] == "Delivery only" and "pickup_calendar" not in doc
        assert doc["price_basis"] == "delivery" and all(i["available"] is False for i in doc["items"])
        assert not (attempt / "pickup/menus/grubhub-menu-12.json").exists()
    else:
        assert doc["scope"] == "pickup_inventory" and not (attempt / "pickup/delivery-catalog").exists()
    client.open_tab.assert_called_once()


@pytest.mark.parametrize("case", ["signed_in", "missing_picker", "wrong_store", "no_request",
                                  "unknown_modal", "no_unique_button"])
def test_wrong_store_delivery_choice_requires_matching_prompt_and_picker(clock, case):
    browser = Browser()
    browser.ui.update(blocked=True, signed_out=case != "signed_in", switchable=case != "missing_picker")
    browser.dismiss_modal = Mock(return_value=False)
    browser.final.update(restaurant_id="12" if case == "wrong_store" else "99",
                         request_matches_restaurant=case != "no_request",
                         delivery_only=case != "unknown_modal", delivery_switch=case != "no_unique_button")
    with pytest.raises(modes.ControlFailure, match="Redirected"):
        browser.recover()
    assert not browser.clicks and not browser.typed and not browser.select.called


@pytest.mark.parametrize("bad", [dict(request_started_ms=1999), dict(request_matches_restaurant=False),
                                 dict(restaurant_id="99"), dict(last_request_mode="PICKUP"), dict(blocked=True),
                                 dict(offered=["DELIVERY", "PICKUP"]), dict(delivery_address_prompt=True)])
def test_redirect_delivery_fallback_requires_fresh_target_evidence(clock, bad):
    browser = Browser()
    browser.select.side_effect = modes.PickupUnavailable("Delivery only", "delivery_only", dict(
        restaurant_id="12", delivery_only=True, delivery_prompt_dismissed=True))
    browser.final.update(last_request_mode="DELIVERY", selected=None, delivery_header=True)
    browser.final.update(bad)
    with pytest.raises(modes.ControlFailure) as exc:
        browser.recover()
    assert exc.value.reason == ("grubhub_branch_mismatch" if "restaurant_id" in bad else "pickup_selection_unverified")
    assert not browser.reopened


@pytest.mark.parametrize("picker", [True, False])
def test_public_restaurant_address_when_no_store_button(clock, monkeypatch, picker):
    browser = Browser()
    browser.rows = [OTHER_ROW]
    browser.ui.update(switchable=picker)
    monkeypatch.setattr(branch, "public_address", lambda _: ("5 W Outer Dr", "Allen Park"))
    browser.options = ["5 W Outer Drive, Lincoln Park, MI", "5 Outer Drive East, Allen Park, MI", PIN]
    result = browser.recover()
    assert result["branch_recovery"] == "public_address" and result["redirected_from"] == "99"
    assert browser.typed == ["5 W Outer Dr, Allen Park, MI"]
    assert browser.reopened == [TARGET["url"]]
    browser.select.assert_called_once()


@pytest.mark.parametrize("case", ["duplicate", "disabled", "conflict", "not_signed_out", "untrusted",
                                  "proxy", "empty", "nothing_nearby", "duplicate_address", "other_city"])
def test_no_guess_when_controls_or_address_are_uncertain(clock, monkeypatch, case):
    browser = Browser()
    browser.rows = [OTHER_ROW]
    address = ("5 W Outer Dr", "Allen Park")
    if case == "duplicate":
        browser.rows = [ROW, ROW]
    elif case == "disabled":
        browser.rows = [dict(ROW, buttons=[])]
    elif case == "conflict":
        browser.rows = [dict(ROW, street="999 Main St")]
    elif case == "not_signed_out":
        browser.ui["signed_out"] = False
    elif case == "untrusted":
        browser.url = OTHER.replace("www.grubhub.com", "example.org")
    elif case == "proxy":
        browser.route_verified = False
    elif case == "empty":
        browser.rows = []
    elif case == "nothing_nearby":
        address = None
    elif case == "duplicate_address":
        browser.options = [PIN, PIN]
    elif case == "other_city":
        browser.options = ["5 W Outer Dr, Detroit, MI"]
    monkeypatch.setattr(branch, "public_address", lambda _: address)
    with pytest.raises(modes.ControlFailure) as exc:
        browser.recover()
    assert exc.value.reason == "grubhub_branch_mismatch"
    assert not browser.reopened and not browser.select.called
    if case not in ("duplicate_address", "other_city"):
        assert not browser.typed


@pytest.mark.parametrize("bad", [
    dict(request_started_ms=1999), dict(request_matches_restaurant=False), dict(last_request_mode="DELIVERY"),
    dict(selected="DELIVERY"), dict(selected=None), dict(delivery_address_prompt=True), dict(blocked=True),
    dict(restaurant_id="88"),
])
def test_reject_stale_or_mismatched_pickup(clock, bad):
    browser = Browser()
    browser.final.update(bad)
    with pytest.raises(modes.ControlFailure) as exc:
        browser.recover()
    assert exc.value.reason == ("grubhub_branch_mismatch" if "restaurant_id" in bad else "pickup_selection_unverified")
    assert exc.value.diagnostics["branch_recovery"] == "switch_location"
    assert not browser.reopened
    browser.select.assert_called_once()


def test_second_redirect_does_not_loop(clock):
    browser = Browser()
    browser.select.side_effect = mismatch()
    with pytest.raises(modes.ControlFailure) as exc:
        browser.recover()
    assert exc.value.reason == "grubhub_branch_mismatch"
    assert browser.clicks.count(branch.SWITCH) == 1 and not browser.reopened


@pytest.mark.parametrize("outcome", ["new_row", "absent", "redirect_again", "immediate_redirect", "no_switch"])
def test_public_pin_bounce_rechecks_picker_once(clock, monkeypatch, outcome):
    # Cold Stone 1700655 returned to 1700656 after the pin and reopen.
    browser = Browser()
    browser.ui["switchable"] = False
    monkeypatch.setattr(branch, "public_address", lambda _: ("5 W Outer Dr", "Allen Park"))

    def bounce():
        browser.url = OTHER
        browser.ui["switchable"] = outcome != "no_switch"
        if outcome == "absent":
            browser.rows = [OTHER_ROW]

    def select():
        if len(browser.clicks) == 2 or outcome == "redirect_again":
            bounce()
            raise mismatch()
        return dict(selected_mode="pickup", ui_verified=True)

    browser.select.side_effect = select
    if outcome == "immediate_redirect":
        def reopen(tab, url):
            browser.reopened.append(url)
            bounce()
        browser.reopen_branch = reopen
    if outcome in ("new_row", "immediate_redirect"):
        result = browser.recover()
        assert result["branch_recovery"] == "switch_location" and result["public_pin_applied"]
    else:
        with pytest.raises(modes.ControlFailure) as exc:
            browser.recover()
        assert exc.value.reason == "grubhub_branch_mismatch"
        assert exc.value.diagnostics["public_pin_applied"] is True
        if outcome in ("absent", "no_switch"):
            assert exc.value.diagnostics["post_pin_picker"] == ("target_absent" if outcome == "absent" else "no_switch")
    assert browser.clicks.count(branch.SWITCH) == (0 if outcome == "no_switch" else 1)
    assert browser.reopened == [TARGET["url"]] and len(browser.typed) == 1


@pytest.mark.parametrize("notice", [False, True])
def test_intercepted_switch_needs_verified_notice_and_only_retries_once(clock, monkeypatch, notice):
    browser = Browser()

    def intercept(client, tab, selector):
        assert selector == branch.SWITCH
        browser.clicks.append(selector)
        browser.ui["blocked"] = True
        return False

    def dismiss(tab, *, preorder_notice_only):
        assert preorder_notice_only
        browser.ui["blocked"] = not notice
        return notice

    monkeypatch.setattr(branch, "_click", intercept)
    browser.dismiss_modal = Mock(side_effect=dismiss)
    with pytest.raises(modes.ControlFailure, match="Redirected"):
        browser.recover()
    browser.dismiss_modal.assert_called_once()
    assert len(browser.clicks) == (2 if notice else 1)
    assert not browser.reopened and not browser.select.called


def test_reopen_preserves_optional_pickup_observer():
    client = Mock(proxy=True, route_verified=True, pickup_observer_tab="tab")
    client._post.return_value = {"observingPickup": True}
    gh.CamoufoxRestClient.reopen_branch(client, "tab", TARGET["url"])
    client._post.assert_called_once_with("/tabs/tab/navigate", {"url": TARGET["url"], "observeGrubhubPickup": "12"})
    client.route_verified = False
    with pytest.raises(ValueError):
        gh.CamoufoxRestClient.reopen_branch(client, "tab", TARGET["url"])
    client._post.assert_called_once()


@pytest.mark.parametrize("case", ["no_switch", "target_absent", "signed_in", "blocked", "offered", "no_pin",
                                   "wrong_reason", "unverified", "late_switch", "ambiguous", "empty_picker"])
def test_fresh_session_only_after_confirmed_redirect(case):
    browser = Browser()
    browser.ui.update(switchable=case == "late_switch", switch_present=case == "ambiguous")
    failure = mismatch()
    failure.diagnostics.update(public_pin_applied=True, post_pin_picker="no_switch")
    if case in ("target_absent", "offered", "empty_picker"):
        browser.ui.update(picker=1, blocked=True)
        failure.diagnostics["post_pin_picker"] = "target_absent"
        if case == "target_absent":
            browser.rows = [OTHER_ROW]
        elif case == "empty_picker":
            browser.rows = []
    if case == "signed_in":
        browser.ui["signed_out"] = False
    if case == "blocked":
        browser.ui["blocked"] = True
    if case == "no_pin":
        failure.diagnostics.pop("public_pin_applied")
    if case == "wrong_reason":
        failure.reason = "pickup_selection_unverified"
    if case == "unverified":
        browser.route_verified = False
    assert branch.fresh_branch_candidate(browser, "tab", TARGET["url"], failure) == (
        case in ("no_switch", "target_absent"))


@pytest.mark.parametrize("changed", [True, False])
def test_isolated_session_verifies_original_egress_before_store(changed):
    proxy = dict(host="proxy.test", port=8000, username="test", password="test")
    client = gh.CamoufoxRestClient("http://service", "profile", proxy=proxy,
                                  direct_egress_resolver=lambda: "198.51.100.1")
    client.health = Mock(return_value=True)
    client.evaluate = Mock(side_effect=["192.0.2.5", "192.0.2.6" if changed else "192.0.2.5"])
    client._post = Mock(side_effect=[{"tabId": "original"}, {}, {"tabId": "fresh"}, {"observingPickup": True}])
    client.close_tab = Mock()
    client.close_session = Mock()
    client.open_tab(TARGET["url"], 42.3, -83.21, "America/Detroit")
    client.isolate_branch_visit("original")
    client.close_tab.assert_called_once_with("original", strict=True)
    client.close_session.assert_called_once_with(strict=True)

    def reopen():
        return client.open_tab(TARGET["url"], 42.3, -83.21, "America/Detroit", observe_grubhub_pickup="12")

    if changed:
        with pytest.raises(gh.BrowserProfileError, match="egress changed"):
            reopen()
        assert client._post.call_count == 3
        client.close_tab.assert_called_with("fresh")
    else:
        assert reopen() == "fresh" and client.pickup_observer_tab == "fresh"
        assert client._post.call_args.args == ("/tabs/fresh/navigate",
                                               {"url": TARGET["url"], "observeGrubhubPickup": "12"})
        with pytest.raises(gh.BrowserProfileError):
            client.isolate_branch_visit("fresh")
    old, new = [call.args[1] for call in client._post.call_args_list if call.args[0] == "/tabs"]
    assert old["sessionKey"] == "default" and new["sessionKey"].startswith("grubhub-branch-")
    assert old["proxy"] == new["proxy"] == proxy
    assert old["url"] == new["url"] != TARGET["url"]


@pytest.mark.parametrize("case", ["success", "second_redirect", "stale", "different_request", "mid_scroll"])
def test_one_isolated_branch_retry_in_pickup_capture(tmp_path, visit, clock, monkeypatch, case):
    browser = Browser()
    browser.ui.update(switchable=False)
    browser.url = TARGET["url"] if case == "mid_scroll" else OTHER
    monkeypatch.setattr(branch, "public_address", lambda _: ("5 W Outer Dr", "Allen Park"))
    client = gh.CamoufoxRestClient()
    client.open_tab.side_effect = ["tab", "fresh"]
    client.click.side_effect = browser.click
    client.type_address.side_effect = browser.type_address
    client.reopen_branch.side_effect = browser.reopen_branch
    menu_eval = client.evaluate.side_effect
    cards_read = []

    def evaluate(tab, js):
        if js == "window.scrollY > 0":
            return False
        if js == "performance.timeOrigin":
            assert tab == "fresh"
            return 2000
        if js in (gh.SCROLL_STATE_JS, gh.CATEGORY_TABS_JS, gh.EXTRACT_JS):
            result = menu_eval(tab, js)
            if js == gh.EXTRACT_JS:
                cards_read.append(tab)
                if tab != "fresh":
                    assert case == "mid_scroll"
                    if len(cards_read) == 2:
                        browser.url = OTHER
                        return [dict(result[0], page_url=OTHER)]
                    return [dict(result[0], id="old", name="Interrupted")]
            return result
        if tab == "fresh" and js == modes.ORDER_MODE_STATE_JS:
            return dict(browser.final, request_started_ms=1900 if case == "stale" else 2100,
                        request_matches_restaurant=case != "different_request")
        return browser.evaluate(tab, js)

    def select(client, tab, mode, **kwargs):
        assert mode == "pickup" and kwargs["expected_restaurant_id"] == "12"
        if tab == "tab" and (case != "mid_scroll" or cards_read):
            browser.url = OTHER
            raise mismatch()
        if case == "second_redirect":
            raise mismatch()
        return visit[2]

    client.evaluate.side_effect = evaluate
    monkeypatch.setattr(gh, "select_order_mode", select)
    if case in ("success", "mid_scroll"):
        doc = shallow_grubhub.capture(TARGET, tmp_path, "fixture")
        assert doc["branch_recovery"] == "fresh_session" and doc["redirected_from"] == "99"
        assert doc["public_pin_applied"] and doc["inventory_complete"]
        assert [i["item_id"] for i in doc["items"]] == ["11", "22"]
        assert cards_read[-1] == "fresh" and not list(tmp_path.rglob("grubhub-order-failure.json"))
        assert all(call.args[0] == "fresh" for call in client.scroll.call_args_list[1:])
    else:
        with pytest.raises(modes.ControlFailure):
            shallow_grubhub.capture(TARGET, tmp_path, "fixture")
        assert not cards_read and not list(tmp_path.rglob("grubhub-menu-*.json"))
        failure = json.loads(next(tmp_path.rglob("grubhub-order-failure.json")).read_text())
        assert failure["state"]["fresh_branch_attempted"]
    prior = json.loads(next(tmp_path.rglob("grubhub-branch-retry.json")).read_text())
    assert prior["previous"]["post_pin_picker"] == "no_switch"
    client.isolate_branch_visit.assert_called_once_with("tab")
    assert len(browser.typed) == 1 and browser.reopened == [TARGET["url"]]
    assert client.open_tab.call_count == 2 and client.open_tab.call_args_list[0] == client.open_tab.call_args_list[1]
    client.close_tab.assert_called_once_with("fresh")


@pytest.mark.parametrize("case", ["address", "radio", "branch", "redirect_on_select", "pin",
                                   "stale", "wrong_price", "lost_catalog", "late_delivery", "repeat"])
def test_restart_pickup_from_scratch_after_reset(tmp_path, visit, clock, monkeypatch, case):
    client = gh.CamoufoxRestClient()
    evaluate = client.evaluate.side_effect
    browser = Browser()
    browser.url = TARGET["url"]
    client.click.side_effect = browser.click
    client.reopen_branch.side_effect = browser.reopen_branch
    client.type_address.side_effect = browser.type_address
    if case == "pin":
        browser.ui.update(switchable=False)
        monkeypatch.setattr(branch, "public_address", lambda _: ("5 W Outer Dr", "Allen Park"))
    if case == "stale":
        browser.final.update(request_started_ms=1999)
    before = dict(restaurant_id="12", selected=None, menu_cards=0, address_present=False,
                  delivery_address_prompt=True, page_age_ms=64000, raw_address="private")
    reads = 0

    def read(tab, js):
        nonlocal reads
        if js == gh.EXTRACT_JS:
            reads += 1
            item = evaluate(tab, js)[0]
            if reads == 1:
                return [dict(item, id="101", price="$9.99", name="Interrupted pass")]
            if reads == 2:
                if case in ("branch", "pin"):
                    browser.url = OTHER
                    return [dict(item, page_url=OTHER, id="wrong-branch")]
                if case == "radio":
                    return [dict(item, selected_mode="DELIVERY", price="$6.65+")]
                return []  # Logan's footer appeared where the next cards should be.
            if case == "repeat" and reads == 4:
                return [dict(item, delivery_address_prompt=True)]
            return [dict(item, selected_mode="PICKUP", price="$6.65+" if case == "wrong_price" else "$4.50+")]
        if js == gh.SCROLL_STATE_JS:
            return dict(evaluate(tab, js), delivery_address_prompt=reads == 2,
                        address_present=reads != 2, page_age_ms=60000 if reads == 1 else 64000)
        if js == gh.CATEGORY_TABS_JS:
            return evaluate(tab, js)
        if js == "window.scrollY > 0":
            return not client.press.called
        if js == "window.scrollY === 0":
            return client.press.called
        if js == modes.ORDER_MODE_STATE_JS and not client.press.called:
            return before
        return browser.evaluate(tab, js)

    client.evaluate.side_effect = read

    def select(*args, **kwargs):
        assert kwargs["expected_restaurant_id"] == "12" and args[2] == "pickup"
        if case == "redirect_on_select" and reads and not browser.clicks:
            browser.url = OTHER
            raise mismatch()
        return visit[2]

    monkeypatch.setattr(gh, "select_order_mode", select)
    old_catalog = gh.fetch_full_catalog

    def catalog(*args):
        assert args[-2:] == ("12", "pickup") and browser.url == TARGET["url"]
        if not reads:
            return old_catalog(*args)
        if case == "lost_catalog":
            return dict(available=False)
        if case == "late_delivery":
            browser.final.update(last_request_mode="DELIVERY")
        return dict(available=True, categories=[dict(id="1", name="Tacos")], restaurant_id="12",
                    items=[dict(id="11", name="Taco", price="$4.50", category_id="1", category_name="Tacos",
                                distinct_delivery_cents=665, explicit_pickup_price=True)])

    monkeypatch.setattr(gh, "fetch_full_catalog", Mock(side_effect=catalog))
    if case in ("stale", "wrong_price", "lost_catalog", "late_delivery", "repeat"):
        with pytest.raises(modes.ControlFailure) as exc:
            shallow_grubhub.capture(TARGET, tmp_path, "fixture")
        assert exc.value.reason == ("pickup_mode_mismatch" if case in ("wrong_price", "repeat")
                                    else "pickup_selection_unverified")
        assert not list(tmp_path.rglob("grubhub-menu-*.json"))
        failure = json.loads(next(tmp_path.rglob("grubhub-order-failure.json")).read_text())
        assert failure["state"]["pickup_reset_attempted"]
    else:
        doc = shallow_grubhub.capture(TARGET, tmp_path, "fixture")
        assert doc["inventory_complete"] and doc["conflicting_prices"] == 0
        assert [(i["item_id"], i["price_text"]) for i in doc["items"]] == [("11", "$4.50+")]
        assert doc["pickup_reset"] == ("grubhub_branch_mismatch" if case in ("branch", "pin")
                                       else "pickup_mode_mismatch")
        if case in ("branch", "redirect_on_select", "pin"):
            assert doc["branch_recovery"] == ("public_address" if case == "pin" else "switch_location")
            assert doc["redirected_from"] == "99"
        assert not list(tmp_path.rglob("grubhub-order-failure.json"))
        history = json.loads(next(tmp_path.rglob("grubhub-discovery-history.json")).read_text())
        assert [s["complete"] for s in history["snapshots"]] == [False, True]
    record = json.loads(next(tmp_path.rglob("grubhub-pickup-reset.json")).read_text())
    assert record["previous"]["address_present"] and not record["before"]["address_present"]
    assert "private" not in str(record)
    assert gh.fetch_full_catalog.call_count == (1 if case == "stale" else 2)
    client.press.assert_called_once_with("tab", "Home")
    client.open_tab.assert_called_once()
