"""Exercise initial Grubhub redirects, including price and store isolation."""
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


def test_redirect_through_actual_pickup_cli(tmp_path, visit, clock, monkeypatch):
    # Use the real mode selector twice, with delivery selected after switching.
    client = gh.CamoufoxRestClient()
    menu_eval = client.evaluate.side_effect
    browser = Browser()

    def read(tab, js):
        if js == "performance.now()":
            return clock[0] * 1000
        if js == modes.ORDER_MODE_STATE_JS:
            store = branch._branch(browser.url)
            mode = "PICKUP" if pickup in browser.clicks else "DELIVERY"
            return dict(document_state="complete", restaurant_id=store, selected=mode,
                        offered=["DELIVERY", "PICKUP"], actionable=["DELIVERY", "PICKUP"],
                        blocked=False, last_request_mode=mode, request_started_ms=2200,
                        request_matches_restaurant=True)
        if js in (gh.CATEGORY_TABS_JS, gh.SCROLL_STATE_JS, gh.EXTRACT_JS):
            assert browser.url == TARGET["url"] and pickup in browser.clicks
            return menu_eval(tab, js)
        return browser.evaluate(tab, js)

    pickup = '[data-testid="order-method-radio-option-PICKUP"]'

    def click(tab, selector, **kwargs):
        if selector == pickup:
            browser.clicks.append(selector)
        else:
            browser.click(tab, selector, **kwargs)

    client.click.side_effect = click
    client.evaluate.side_effect = read
    monkeypatch.setattr(gh, "select_order_mode", modes.select_order_mode)
    doc = shallow_grubhub.capture(TARGET, tmp_path, "fixture")
    assert doc["inventory_complete"] and doc["branch_recovery"] == "switch_location"
    assert doc["redirected_from"] == "99" and doc["source_url"] == TARGET["url"]
    assert browser.clicks[0] == branch.SWITCH and browser.clicks[2:] == [pickup]
    client.open_tab.assert_called_once()
    client.reopen_branch.assert_not_called()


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
