"""Replay bounded failures through the CLI, adapter, worker and report without a browser."""
import json
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import grubhub_control_evidence as proof
import grubhub_order_mode as modes
import recover_shallow_menus as recovery
from report_shallow_pilot import report_row, dish_note
import shallow_harvest as worker
from test_grubhub_menu import gh
from test_grubhub_order_mode import _terminal_state, clock
from test_shallow_grubhub import TARGET


@pytest.mark.parametrize("fields,reason,status", [
    (dict(listing_unavailable=True), "grubhub_listing_unavailable", "ordering_unavailable"),
    (dict(menu_unavailable_banner=True), "delivery_menu_unavailable", "failed"),
    (dict(menu_unavailable_banner=True, last_request_mode="PICKUP"), "menu_unavailable", "ordering_unavailable"),
    (dict(delivery_address_prompt=True, menu_unavailable_banner=True, last_request_mode="PICKUP"),
     "pickup_switch_unconfirmed", "failed"),
    (dict(region_unavailable=True), "grubhub_region_unavailable", "failed"),
    (dict(selected="DELIVERY", pickup_disabled=True, order_mode_closed=["PICKUP"], offered=["PICKUP", "DELIVERY"]),
     "pickup_closed_now", "ordering_unavailable"),
    (dict(restaurant_id="99", listing_unavailable=True), "grubhub_branch_mismatch", "failed"),
    (dict(menu_cards=28, category_tabs=13, last_request_mode=None, restaurant_requests=0),
     "menu_without_order_controls", "failed"),
    (dict(restaurant_requests=0, last_request_mode=None), "no_menu_or_restaurant_request", "failed"),
    (dict(delivery_only=True), "delivery_only", "ordering_unavailable"),
    (dict(delivery_only=True, delivery_switch=True, dialog_visible=True), "delivery_only", "ordering_unavailable"),
    (dict(order_settings_closed=False, last_request_mode="PICKUP"), "empty_pickup_page", "failed"),
    (dict(order_settings_closed=False), "empty_delivery_page", "failed"),
    (dict(order_settings_closed=False, restaurant_requests=0, last_request_mode=None),
     "no_menu_or_restaurant_request", "failed"),
    (dict(order_settings_closed=False, menu_cards=28, category_tabs=13, restaurant_requests=0, last_request_mode=None),
     "menu_without_order_controls", "failed"),
])
def test_capture_to_report(clock, tmp_path, monkeypatch, fields, reason, status):
    p = tmp_path / "grubhub" / TARGET["canonical_id"] / "attempts/one"
    p.mkdir(parents=True)
    (p / "target.json").write_text(json.dumps(TARGET))
    proxy = {"host": "proxy.test", "port": "8080", "username": "fixture", "password": "fixture"}
    for key, val in proxy.items():
        monkeypatch.setenv("CAMOUFOX_PROXY_" + key.upper(), val)
    client = Mock(route_verified=True, proxy=proxy)
    client.open_tab.return_value = "tab"
    client.dismiss_modal.return_value = False
    def evaluate(tab, js):
        if js == "location.href":
            return TARGET["url"]
        if js == modes.ORDER_MODE_STATE_JS:
            if client.click.called:
                return _terminal_state(restaurant_id="12")
            return _terminal_state(**dict({"restaurant_id": "12"}, **fields))
        assert "url:location.href" in js
        return dict(url=TARGET["url"], title="Shop", y=0, blocked=False)

    client.evaluate.side_effect = evaluate
    client.screenshot.return_value = b"\x89PNG\r\n\x1a\nfixture"
    monkeypatch.setattr(worker, "route_environment", lambda args: {})
    monkeypatch.setattr(worker, "profile_tabs", lambda _: [])
    monkeypatch.setattr(worker, "close_current_tab_only", lambda _: None)
    monkeypatch.setattr(gh, "CamoufoxRestClient", lambda *a: client)

    def run(command, *, env, check):
        monkeypatch.setattr(sys, "argv", command[1:])
        try:
            gh.main()
        except (modes.ControlFailure, SystemExit) as exc:
            raise subprocess.CalledProcessError(getattr(exc, "code", 1), command) from exc
        pytest.fail("Unexpected successful visit")

    monkeypatch.setattr(subprocess, "run", run)
    assert worker.run_worker(SimpleNamespace(attempt=p, profile_id="fixture")) != 0
    receipt = json.loads((p / "result.json").read_text())
    assert (receipt["status"], receipt["failure_kind"]) == (status, reason)
    record = receipt["metrics"]["grubhub_controls"]
    assert record["raw_sha256"] == worker.evidence(p, record["raw_path"])
    evidence = json.loads((p / record["raw_path"]).read_text())
    assert "private" not in str(evidence) and "secret" not in str(evidence)
    assert (p / proof.RAW / evidence["screenshot"]).is_file()
    assert not (p.parent.parent / "menu.json").exists()
    client.open_tab.assert_called_once()
    client.close_tab.assert_called_once()
    if fields.get("delivery_switch"):
        client.click.assert_called_once_with("tab", modes.DELIVERY_ONLY_SWITCH)
        assert record["state"]["delivery_prompt_dismissed"] is True
    else:
        client.click.assert_not_called()
    if fields.get("order_settings_closed") is False:
        client.refresh.assert_called_once_with("tab")
        assert record["state"]["control_reload"] == reason
        assert clock[0] >= 2*modes.CONTROL_READY_TIMEOUT_S
    else:
        client.refresh.assert_not_called()
        assert "control_reload" not in record["state"]
    report = report_row(tmp_path, TARGET)
    assert report["status"] == status and report["failure_kind"] == reason
    if status == "ordering_unavailable":
        assert report["ordering_status"] == reason and report["ordering_notice"] == proof.NOTICES[reason]
    else:
        assert not report["ordering_notice"] and not report["ordering_status"]


def test_bad_screenshot_or_stale_receipt_cannot_create_unavailability(tmp_path):
    folder = tmp_path / proof.RAW
    folder.mkdir(parents=True)
    client = Mock()
    client.screenshot.side_effect = RuntimeError("Tab closed")
    proof.save_failure(folder, client, "tab", "run", "101", "grubhub_listing_unavailable",
                       _terminal_state(listing_unavailable=True))
    assert proof.read_failure(tmp_path, "run", "101").reason == "grubhub_listing_unavailable"
    path = folder / proof.ARTIFACT
    doc = json.loads(path.read_bytes())
    assert "screenshot" not in doc
    for change in (dict(run_id="other"), dict(store_id="222"), dict(order_mode="delivery"),
                   dict(proxy_egress_verified=False), dict(reason="invalid"), dict(state=_terminal_state()),
                   dict(state=_terminal_state(listing_unavailable=True, settings_whenfor_visible=True)),
                   dict(state=_terminal_state(listing_unavailable=True, settings_update_visible=True)),
                   dict(state=_terminal_state(listing_unavailable=True, restaurant_id="222"))):
        path.write_text(json.dumps(dict(doc, **change)))
        assert proof.read_failure(tmp_path, "run", "101") is None
    assert dish_note(dict(scope="pickup_inventory", pickup_closed_at_observation=True), {}) == "pickup closed at observation"


def test_review_old_timeout_is_diagnosis_only(tmp_path):
    log = tmp_path / "worker.log"
    state = dict(restaurant_id="12", restaurant_requests=1, last_request_mode="DELIVERY", menu_cards=0, category_tabs=0)
    old = "grubhub_order_mode.OrderControlsTimeout: Grubhub order controls did not load before the readiness timeout "
    command = f"{TARGET['url']} {tmp_path} '--order-mode', 'pickup'"
    receipt = dict(status="failed", failure_kind="order_controls_timeout", finished_at="2026-12-31T12:00:00Z")
    log.write_text(f"{old}{state}\n{command}\n")
    result = recovery.replay(tmp_path, TARGET, receipt, False)
    assert result["scope"] == "failed" and not result["items"] and result["failure_kind"] == "empty_delivery_page"
    for invalid in (dict(state, restaurant_id="99"), dict(state, restaurant_requests=1, last_request_mode=None)):
        log.write_text(f"{old}{invalid}\n{command}\n")
        with pytest.raises(ValueError):
            recovery.replay(tmp_path, TARGET, receipt, False)


def test_old_scroll_failure_records_redirect_only_for_same_attempt(tmp_path):
    folder = tmp_path / proof.RAW
    folder.mkdir(parents=True)
    path = folder / "grubhub-discovery-progress.json"
    run = "b" * 32
    doc = dict(source_url=TARGET["url"], order_mode="pickup", run_id=run,
               traversal=dict(stop_reason="browser_error"), scroll_diagnostics=dict(restaurant_id="33"))
    path.write_text(json.dumps(doc))
    (tmp_path / "worker.log").write_text(
        "502 Server Error: Bad Gateway for url: http://localhost:9377/tabs/tab/scroll\n"
        f"{TARGET['url']} {tmp_path} '--run-id', '{run}' '--order-mode', 'pickup'\n")
    receipt = dict(status="failed", failure_kind="CalledProcessError", finished_at="2026-12-31T12:00:00Z")
    result = recovery.replay(tmp_path, TARGET, receipt, False)
    assert result["failure_kind"] == "grubhub_branch_mismatch"
    assert result["grubhub_controls"]["secondary"] == "browser_scroll_bad_gateway"
    for change in (dict(run_id="a"*32), dict(order_mode="delivery"), dict(scroll_diagnostics=dict(restaurant_id="12"))):
        path.write_text(json.dumps(dict(doc, **change)))
        with pytest.raises(ValueError):
            recovery.replay(tmp_path, TARGET, receipt, False)


@pytest.mark.skipif(not shutil.which("node"), reason="Node required for DOM selector fixture")
def test_visible_notice_selectors_ignore_hidden_and_unrelated_copy():
    fixture = """
const location = {hostname:"www.grubhub.com", pathname:"/restaurant/shop/101"};
const getComputedStyle = e => ({visibility:e.hidden ? "hidden" : "visible"});
const notice = {innerText:"Not available on Grubhub right now", getClientRects:()=>[1], closest:()=>null};
const document = {title:"Restaurant",readyState:"complete",querySelector:()=>null,
  querySelectorAll:s=>s.startsWith('[data-testid="unorderable-menu-prompt"] ') ? [notice] : []};
const read = () => """ + modes.ORDER_MODE_STATE_JS + """;
const result = [read().listing_unavailable];
notice.hidden=true;
result.push(read().listing_unavailable);
notice.hidden=false;
notice.closest=()=>({nodeName:"ARTICLE"});
result.push(read().listing_unavailable);
document.title="Grubhub food delivery is not available in your country";
result.push(read().region_unavailable);
console.log(JSON.stringify(result));
"""
    assert json.loads(subprocess.check_output(["node", "-e", fixture])) == [True, False, False, True]
