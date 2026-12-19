"""Regression tests for passive challenge waits and store/redirect verification."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

import menu_browser_interactions as browser
import orchestrate_doordash_harvests as dd_fleet
import scrape_toast_menu as toast
import spike_doordash_network_capture as dd
import toast_discovery as td
from toast_test_support import inventory_snapshot


DD_SOURCE = "https://www.doordash.com/store/la-pita-restaurant-dearborn-24687927/?pickup=true"
GOLCONDA = "https://www.doordash.com/store/golconda-nawabs-indian-cuisine-dearborn-691905/52959747/?pickup=true"
TOAST_SOURCE = "https://order.toasttab.com/online/avenue?diningOption=takeout"


@pytest.fixture
def clock(monkeypatch):
    now = 0.0

    def monotonic():
        return now

    def sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(browser.time, 'monotonic', monotonic)
    monkeypatch.setattr(browser.time, 'sleep', sleep)
    return monotonic


@pytest.mark.parametrize('clears', [True, False])
def test_doordash_open_waits_on_the_same_tab(clock, monkeypatch, capsys, clears) -> None:
    client = Mock()
    client.open_tab.return_value = "tab-cf"
    def evaluate(tab, expression, **kwargs):
        assert tab == "tab-cf" and expression == browser.PAGE_IDENTITY_JS
        return {"url": DD_SOURCE, "title": "Menu" if clears and clock() >= 18 else "Just a moment..."}
    client.evaluate.side_effect = evaluate
    dismiss = Mock()
    monkeypatch.setattr(dd, "dismiss_interstitials", dismiss)
    args = argparse.Namespace(
        url=DD_SOURCE, latitude=42.3, longitude=-83.2, timezone="America/Detroit",
    )
    if clears:
        dd.cmd_open(client, args)
        dismiss.assert_called_once_with(client, "tab-cf")
        assert clock() == 18
    else:
        with pytest.raises(SystemExit) as exc:
            dd.cmd_open(client, args)
        assert exc.value.code == 2
        assert "page challenge timed out" in capsys.readouterr().err
        dismiss.assert_not_called()
        assert clock() == 3 + browser.PAGE_CHALLENGE_TIMEOUT_S
    client.open_tab.assert_called_once()
    client.refresh.assert_not_called()
    client.click.assert_not_called()


def http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError("private tab URL", response=response)


def test_golconda_open_survives_interrupted_page_reads(clock, monkeypatch, capsys):
    client = Mock()
    client.open_tab.return_value = "original"
    reads = []

    def evaluate(tab, expression, *, timeout=None):
        assert (tab, expression) == ("original", browser.PAGE_IDENTITY_JS)
        reads.append((clock(), timeout))
        if clock() < 13:
            return {"url": GOLCONDA, "title": "Just a moment..."}
        if clock() < 15:
            raise http_error(502)
        if clock() == 15:
            return None
        return {"url": GOLCONDA, "title": "Golconda Nawab’s"}

    client.evaluate.side_effect = evaluate
    dismiss = Mock()
    monkeypatch.setattr(dd, "dismiss_interstitials", dismiss)
    args = argparse.Namespace(url=GOLCONDA, latitude=42.3, longitude=-83.2, timezone="America/Detroit")
    dd.cmd_open(client, args)
    assert clock() == 16
    assert all(0 < timeout <= 63 - at for at, timeout in reads[1:])
    client.open_tab.assert_called_once()
    client.refresh.assert_not_called()
    client.click.assert_not_called()
    dismiss.assert_called_once_with(client, "original")
    message = capsys.readouterr().err
    assert message.count("HTTP 502") == 1 and "private tab URL" not in message


@pytest.mark.parametrize("first_error", [True, False])
def test_doordash_initial_read_error_or_missing_tab_is_not_retried(clock, first_error):
    client = Mock()
    pending = {"url": GOLCONDA, "title": "Just a moment..."}
    client.evaluate.side_effect = [http_error(502)] if first_error else [pending, http_error(404)]
    assert dd.verify_tab_store(client, "original", "691905")["status"] == "unavailable"
    assert client.evaluate.call_count == (1 if first_error else 2)
    assert clock() == 0


def test_doordash_interrupted_discovery_cannot_reset_deadline_or_replace_checkpoint(tmp_path, clock):
    client = Mock()
    output = tmp_path / "items.json"
    output.write_text("prior items")
    client.evaluate.side_effect = [
        {"url": GOLCONDA, "title": "Just a moment..."}, *[requests.Timeout()] * 61
    ]
    items, diagnostics = dd.collect_items(client, "original", checkpoint_path=output)
    assert items == [] and diagnostics["stop_reason"] == "challenge_timeout"
    assert output.read_text() == "prior items"
    assert clock() == browser.PAGE_CHALLENGE_TIMEOUT_S
    client.scroll.assert_not_called()
    client.click.assert_not_called()


def test_doordash_late_read_cannot_confirm_clearance_after_deadline(clock):
    client = Mock()

    def evaluate(tab, expression, *, timeout=None):
        if timeout is None:
            return {"url": GOLCONDA, "title": "Just a moment..."}
        browser.time.sleep(timeout + 1)
        return {"url": GOLCONDA, "title": "Menu"}

    client.evaluate.side_effect = evaluate
    assert dd.verify_tab_store(client, "original", "691905")["status"] == "challenge_timeout"
    assert client.evaluate.call_count == 2


@pytest.mark.parametrize('destination, status', [(DD_SOURCE, 'match'), (DD_SOURCE.replace('24687927', '42'), 'mismatch')])
def test_doordash_verify_tab_store_rechecks_identity_after_challenge(clock, destination, status) -> None:
    client = Mock()
    client.evaluate.side_effect = [
        {"url": DD_SOURCE + "&__cf_chl_tk=abc", "title": "Just a moment..."},
        requests.ConnectionError(),
        {"url": DD_SOURCE, "title": "Checking your browser"},
        {"url": destination, "title": "Menu"},
    ]
    assert dd.verify_tab_store(client, "tab-1", "24687927")["status"] == status
    assert clock() == 2 * browser.PAGE_CHALLENGE_POLL_S
    client.refresh.assert_not_called()


def test_doordash_discovery_waits_for_challenge_then_hydration(clock, monkeypatch) -> None:
    client = Mock()
    dismiss = Mock(return_value=None)
    monkeypatch.setattr(dd, 'dismiss_interstitials', dismiss)
    def evaluate(tab, expression, **kwargs):
        assert expression == dd.DISCOVERY_PAGE_STATE_JS
        if 6 <= clock() < 9:
            raise http_error(502)
        return {"url": DD_SOURCE, "title": "Just a moment..." if clock() < 17 else "Menu",
                "rendered_menu_card_count": int(clock() >= 18)}
    client.evaluate.side_effect = evaluate
    state, diagnostics = dd.wait_for_initial_menu_render(client, 'tab-1')
    assert state["rendered_menu_card_count"] == 1
    assert diagnostics["outcome"] == "menu_cards_rendered"
    assert diagnostics["waited_ms"] >= 18000
    client.refresh.assert_not_called()


def test_doordash_discovery_timeout_preserves_prior_item_list(tmp_path, clock) -> None:
    output = tmp_path / 'items.json'
    output.write_text('prior items')
    client = Mock()
    client.evaluate.return_value = {"url": DD_SOURCE, "title": "Just a moment..."}
    assert dd.collect_items(client, "tab-1", checkpoint_path=output)[1]['stop_reason'] == 'challenge_timeout'
    assert output.read_text() == 'prior items'
    client.scroll.assert_not_called()
    client.click.assert_not_called()
    assert clock() == browser.PAGE_CHALLENGE_TIMEOUT_S


def test_doordash_worker_records_open_timeout_exit_status(tmp_path, monkeypatch) -> None:
    restaurant = dd_fleet.Restaurant("La Pita", "Dearborn", DD_SOURCE, "24687927")
    pool = tmp_path / 'pool.json'
    pool.write_text('{}')
    done = tmp_path / 'done.json'
    args = argparse.Namespace(restaurant_json=json.dumps(restaurant.__dict__), mode='pickup',
                              profile_id=['fixture'], done_file=str(done), output=str(tmp_path / 'menu.json'),
                              pool=str(pool), profile_map=str(pool), secrets=str(pool))
    for name in ('load_export_file', 'resolve_profile'):
        monkeypatch.setattr(dd_fleet, name, Mock(return_value={}))
    monkeypatch.setattr(dd_fleet, 'require_resolved_route', Mock())
    monkeypatch.setattr(dd_fleet, 'close_current_tab_only', Mock())
    run = Mock(return_value=argparse.Namespace(returncode=2))
    monkeypatch.setattr(dd_fleet.subprocess, 'run', run)
    assert dd_fleet.worker(args) == 2
    run.assert_called_once()
    report = json.loads(done.read_text())
    assert report['exit_code'] == 2 and report['unproductive']


def test_doordash_same_store_collection_url_allows_menu_id_but_rejects_mode_or_store_drift(tmp_path: Path) -> None:
    base = "https://www.doordash.com/store/la-pita-restaurant-dearborn-24687927/?pickup=true"
    with_menu_id = "https://www.doordash.com/store/la-pita-restaurant-dearborn-24687927/19220347/?pickup=true"
    delivery_with_menu_id = "https://www.doordash.com/store/la-pita-restaurant-dearborn-24687927/19220347/"
    other_store = "https://www.doordash.com/store/other-place-99999999/19220347/?pickup=true"

    assert dd.same_store_collection_url(with_menu_id, base) is True
    assert dd.same_store_collection_url(base, with_menu_id) is True
    assert dd.same_store_collection_url(delivery_with_menu_id, base) is False
    assert dd.same_store_collection_url(other_store, base) is False

    history_path = tmp_path / "la-pita.discovery-history.json"
    history = dd.update_discovery_history(
        history_path,
        store_url=base,
        store_id="24687927",
        items=[{"item_id": "10", "name": "Hummus", "section": "Appetizers"}],
        discovery={"status": "complete", "stop_reason": "bottom_stable", "collection_state": {"url": with_menu_id}},
        observed_at="2026-12-15T04:00:00Z",
        timezone="America/Detroit",
    )
    assert len(history["snapshots"]) == 1

    with pytest.raises(ValueError, match="pickup=true"):
        dd.update_discovery_history(
            history_path,
            store_url=base,
            store_id="24687927",
            items=[{"item_id": "10", "name": "Hummus", "section": "Appetizers"}],
            discovery={
                "status": "complete",
                "stop_reason": "bottom_stable",
                "collection_state": {"url": delivery_with_menu_id},
            },
            observed_at="2026-12-15T04:05:00Z",
            timezone="America/Detroit",
        )


def test_toast_verify_tab_target_detects_cloudflare_url_and_title() -> None:
    class UrlChallengeClient:
        def evaluate(self, tab_id, expr, **kwargs):
            assert expr == toast.PAGE_IDENTITY_JS
            return {"url": TOAST_SOURCE + "&__cf_chl_tk=xyz"}

    res = toast.verify_tab_target(
        UrlChallengeClient(),
        "tab-1",
        "https://order.toasttab.com/online/avenue?diningOption=takeout",
    )
    assert res["status"] == "challenge_pending"
    assert res["reason"] == "cloudflare_challenge_url"

    class BrandedTitleChallengeClient:
        def evaluate(self, tab_id, expr, **kwargs):
            if expr == toast.PAGE_IDENTITY_JS:
                return {"url": "https://malekalkabob.com/order/malek-al-kabob-taylor-22371-goddard-rd"}
            return {
                "hasFulfillmentPanel": False,
                "hasItemCard": False,
                "hasToastAsset": True,
                "title": "Just a moment...",
            }

    res2 = toast.verify_tab_target(
        BrandedTitleChallengeClient(),
        "tab-2",
        "https://order.toasttab.com/online/malek-al-kabob-taylor-22371-goddard-rd?diningOption=takeout",
    )
    assert res2["status"] == "challenge_pending"
    assert res2["reason"] == "just a moment"


@pytest.mark.parametrize('destination,status', [(TOAST_SOURCE, 'match'), (TOAST_SOURCE.replace('avenue', 'other'), 'mismatch')])
def test_toast_waits_for_title_challenge_on_exact_target(clock, destination, status) -> None:
    client = Mock()
    def evaluate(tab, expression):
        assert tab == 'tab-1' and expression == toast.PAGE_IDENTITY_JS
        if clock() >= 17:
            return {"url": destination, "title": "Menu"}
        return {"url": TOAST_SOURCE, "title": "Just a moment..."}
    client.evaluate.side_effect = evaluate
    assert toast.verify_or_wait_branded_target(client, "tab-1", TOAST_SOURCE)["status"] == status
    assert clock() == 17
    client.refresh.assert_not_called()
    client.click.assert_not_called()


def test_toast_target_reports_timeout_for_persistent_url_challenge(clock) -> None:
    client = Mock()
    client.evaluate.return_value = {"url": TOAST_SOURCE + "&__cf_chl_tk=xyz"}
    assert toast.verify_or_wait_branded_target(client, "tab-1", TOAST_SOURCE) == {
        "status": "challenge_timeout", "reason": "cloudflare_challenge_url",
    }
    assert clock() == browser.PAGE_CHALLENGE_TIMEOUT_S
    client.refresh.assert_not_called()


def test_toast_branded_redirect_hydrates_after_challenge_clears(clock) -> None:
    branded = "https://restaurant.example/order/avenue?diningOption=takeout"
    client = Mock()

    def evaluate(tab, expression):
        if expression == toast.PAGE_IDENTITY_JS:
            return {"url": branded}
        assert expression == toast.TOAST_ORDER_PAGE_SIGNATURE_JS
        return {
            "title": "Just a moment..." if clock() < 20 else "Menu",
            "hasToastAsset": True,
            "hasFulfillmentPanel": clock() >= 22,
            "hasItemCard": clock() >= 22,
        }

    client.evaluate.side_effect = evaluate
    identity = toast.verify_or_wait_branded_target(client, 'tab-1', TOAST_SOURCE)
    assert identity["redirect"] == "verified_toast_branded_domain"
    assert identity["url"] == branded
    assert clock() == 22
    client.refresh.assert_not_called()


@pytest.mark.parametrize('clears', [True, False])
def test_toast_discovery_waits_for_cloudflare_without_spending_hydration_budget(tmp_path, clock, clears) -> None:
    source = TOAST_SOURCE
    challenge_snapshot = {
        "source_url": source + "&__cf_chl_tk=CouzXt4CLrg",
        "cards": [],
        "signature": {"hasFulfillmentPanel": False, "hasItemCard": False, "hasToastAsset": True, "title": "Just a moment..."},
        "headings": [],
        "jsonld": [],
    }
    checks = td.coverage(challenge_snapshot, source, source)
    assert "challenge_blocked" in checks["reasons"]

    client = Mock()
    full = inventory_snapshot([{'item_id': 'one', 'section': 'Main', 'name': 'One', 'price': '$5'}], source)
    client.evaluate.side_effect = lambda *_: full if clears and clock() >= 20 else challenge_snapshot
    output = tmp_path / "toast.json"
    if clears:
        items, proof = td.discover_menu(client, "tab-1", "SNAPSHOT_JS", output, source, source)
        assert [item['item_id'] for item in items] == ['one']
        assert proof['complete'] and clock() > 20
    else:
        output.write_text('checkpoint')
        with pytest.raises(browser.InteractionError, match="challenge_timeout"):
            td.discover_menu(client, "tab-1", "SNAPSHOT_JS", output, source, source)
        assert clock() == browser.PAGE_CHALLENGE_TIMEOUT_S
        assert output.read_text() == 'checkpoint'
    client.refresh.assert_not_called()
    client.click.assert_not_called()


def test_toast_branded_redirect_waits_for_hydration_but_rejects_lookalike_immediately() -> None:
    source = "https://order.toasttab.com/online/west-dearborn?diningOption=takeout"
    branded = "https://order.paradisestreeteats.com/order/west-dearborn"

    class HydratingBrandedClient:
        def __init__(self) -> None:
            self.sig_calls = 0

        def evaluate(self, tab_id, expr, **kwargs):
            if expr == toast.PAGE_IDENTITY_JS:
                return {"url": branded}
            self.sig_calls += 1
            if self.sig_calls == 1:
                return {"hasFulfillmentPanel": False, "hasItemCard": False, "hasToastAsset": True, "title": "Paradise"}
            return {"hasFulfillmentPanel": True, "hasItemCard": True, "hasToastAsset": True, "title": "Paradise"}

    hydrating = HydratingBrandedClient()
    res = toast.verify_or_wait_branded_target(hydrating, "tab-1", source, timeout_s=1.0, poll_s=0.01)
    assert res["status"] == "match"
    assert res["url"] == branded
    assert hydrating.sig_calls == 2

    class LookalikeClient:
        def __init__(self) -> None:
            self.sig_calls = 0

        def evaluate(self, tab_id, expr, **kwargs):
            if expr == toast.PAGE_IDENTITY_JS:
                return {"url": "https://example.test/order/west-dearborn"}
            self.sig_calls += 1
            return {"hasFulfillmentPanel": False, "hasItemCard": False, "hasToastAsset": False, "title": "Fake"}

    lookalike = LookalikeClient()
    res2 = toast.verify_or_wait_branded_target(lookalike, "tab-2", source, timeout_s=1.0, poll_s=0.01)
    assert res2["status"] == "mismatch"
    assert lookalike.sig_calls == 1
