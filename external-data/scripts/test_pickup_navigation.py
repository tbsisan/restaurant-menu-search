"""Offline storefront transitions. The test clock advances without sleeping."""
from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import doordash_pickup_lookahead as dd
import menu_browser_interactions as interactions
from pickup_navigation import goto_storefront


pytest.importorskip("playwright.sync_api")
URL = "https://www.doordash.com/store/42/"


@pytest.fixture
def browser(monkeypatch):
    clock = SimpleNamespace(seconds=0)
    clock.monotonic = lambda: clock.seconds
    clock.sleep = lambda seconds: setattr(clock, "seconds", clock.seconds + seconds)
    monkeypatch.setattr(interactions, "time", clock)
    page = Mock(url=URL)
    page.is_closed.return_value = False
    page.evaluate.return_value = "complete"
    page.title.return_value = "Just a moment..."
    page.clock = clock
    page.initial = Mock(status=403, ok=False, headers={}, frame=page.main_frame)
    page.goto.return_value = page.initial
    return page


def transition(page, at, *, status=200, title="Restaurant", main=True, url=URL):
    document = Mock(status=status, ok=status == 200, headers={},
                    frame=page.main_frame if main else Mock())
    document.request.is_navigation_request.return_value = True

    def current_title():
        if page.clock.seconds < at:
            return "Just a moment..."
        if not document.sent_once:
            page.on.call_args.args[1](document)
            document.sent_once = True
        page.url = url
        return title

    document.sent_once = False
    page.title.side_effect = current_title
    return document


@pytest.mark.parametrize("seconds", [17, 18, 30, 33, 45, 51, 59, 75])
def test_one_navigation_gets_a_separate_wait_budget(browser, seconds):
    final = transition(browser, seconds, url=URL.replace("42", "name-42"))
    evidence = {}
    assert goto_storefront(browser, URL, timeout=4000, evidence=evidence) is final
    assert evidence["navigation_wait"] == {
        "initial_status": 403, "final_status": 200, "elapsed_s": seconds, "outcome": "ready"}
    browser.goto.assert_called_once_with(URL, wait_until="domcontentloaded", timeout=4000)
    browser.reload.assert_not_called()
    browser.locator.assert_not_called()
    browser.remove_listener.assert_called_once_with(*browser.on.call_args.args)


@pytest.mark.parametrize("status, title", [(403, "Forbidden"), (403, "Access denied"),
                                           (429, "Just a moment..."), (200, "Verify you are human")])
def test_hard_refusals_do_not_wait_or_continue(browser, status, title):
    browser.initial.status = status
    browser.initial.ok = status == 200
    browser.title.return_value = title
    response = goto_storefront(browser, URL, timeout=4000)
    assert response is None or not response.ok
    assert browser.clock.seconds == 0


def test_persistent_check_times_out_and_never_reads_calendar(browser):
    transition(browser, 76)
    evidence = dd.capture(browser, URL, "42", date(2026, 12, 25))
    assert browser.clock.seconds == 75
    assert evidence["navigation_wait"]["outcome"] == "timeout"
    assert dd.interpret(evidence, "42", date(2026, 12, 25))["signal"] == "unknown"
    browser.evaluate.assert_not_called()
    browser.goto.assert_called_once()


def test_embedded_frame_cannot_clear_a_document_refusal(browser):
    transition(browser, 4, main=False, title="Just a moment...")
    assert goto_storefront(browser, URL, timeout=4000) is None
    assert browser.clock.seconds == 75


@pytest.mark.parametrize("seconds", [5, 52])
def test_follow_up_rate_limit_stops_the_wait(browser, seconds):
    transition(browser, seconds, status=429)
    assert goto_storefront(browser, URL, timeout=4000) is None
    assert browser.clock.seconds == seconds


def test_cleared_wrong_branch_still_fails_identity_check(browser):
    transition(browser, 8, url=URL.replace("42", "43"))
    browser.wait_for_function.return_value.json_value.return_value = "pickup"
    evidence = dd.capture(browser, URL, "42", date(2026, 12, 25))
    assert evidence["error"] == "store_mismatch"
    browser.evaluate.assert_called_once_with("document.readyState")
