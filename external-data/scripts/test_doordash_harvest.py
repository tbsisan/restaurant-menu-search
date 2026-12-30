"""Regression coverage for the DoorDash harvest artifact contract.

Run from the repository root with::

    pytest external-data/scripts/test_doordash_harvest.py

The tests use fakes for browser control and recorded public menu data, so they
exercise the artifact contract without making a live DoorDash request.
"""

from __future__ import annotations

import importlib.util
import argparse
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests


ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "external-data" / "scripts"
FIXTURE_PATH = SCRIPTS / "fixtures" / "doordash-china-1-item-page.json"


def load_module(filename: str, name: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


spike = load_module("spike_doordash_network_capture.py", "doordash_harvest_spike")
normalizer = load_module("normalize_menu_sizes.py", "doordash_size_normalizer")
item_parser = load_module("parse_doordash_itempage.py", "doordash_item_parser")
mode_audit = load_module("audit_doordash_fulfillment.py", "doordash_mode_audit")


@pytest.fixture(autouse=True)
def avoid_real_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scraper's pacing is not under test; keep its state tests fast."""
    monkeypatch.setattr(spike.time, "sleep", lambda *_: None)


@pytest.fixture
def recorded_item_page() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


class FetchClient:
    def __init__(self, response):
        self.response = response

    def evaluate(self, tab_id, expression, timeout=60):
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


@pytest.mark.parametrize(
    ("layer", "heading", "button", "visible", "expected_kind"),
    [
        ("modal", "This store is currently closed", "Browse menu", True, "closed-store modal"),
        ("dialog", "We're closed", " Browse\n menu ", True, "closed-store modal"),
        ("sheet", "Browse in app", "Keep using web", True, "app-install sheet"),
        ("modal", "This store is currently closed", "Browse menu", False, None),
        ("modal", "Choose a restaurant", "Browse menu", True, None),
        ("modal", "Esta tienda está cerrada actualmente", "Explorar el menú", True, "closed-store modal"),
        ("modal", "This store is currently closed", "Schedule order", True, None),
    ],
)
def test_interstitial_probe_recognizes_only_visible_matching_controls(
    layer, heading, button, visible, expected_kind,
) -> None:
    # Run the actual JS detection logic against the observed layer shapes.
    # A Python fake returning "visible: true" cannot catch the original missing
    # modal selector/button-label bug.
    harness = r"""
const input = JSON.parse(process.argv[1]);
const button = {
  textContent: input.button, disabled: false,
  getBoundingClientRect: () => ({width: input.visible ? 100 : 0, height: 30})
};
const root = {innerText: input.heading, querySelectorAll: () => [button]};
global.window = {getComputedStyle: () => ({visibility: 'visible', display: 'block'})};
global.document = {querySelectorAll: selector => {
  if (input.layer === 'sheet') return selector.includes('LAYER-MANAGER-SHEET') ? [root] : [];
  if (input.layer === 'modal') return selector.includes('LAYER-MANAGER-MODAL') ? [root] : [];
  return selector.includes('[role="dialog"]') ? [root] : [];
}};
console.log(eval(input.probe));
"""
    result = subprocess.run(
        ["node", "-e", harness, json.dumps({
            "layer": layer, "heading": heading, "button": button,
            "visible": visible, "probe": spike.DISMISS_PROBE_JS,
        })], capture_output=True, text=True, check=True,
    )
    found = json.loads(result.stdout)
    assert found["visible"] == (expected_kind is not None)
    if expected_kind:
        assert found["kind"] == expected_kind
        assert ':visible:has-text(' in found["selector"]


class InterstitialClient:
    def __init__(self, *, stuck=False, click_ok=True):
        self.stuck = stuck
        self.click_ok = click_ok
        self.clicked = []

    def evaluate(self, tab_id, expression, timeout=60):
        assert expression == spike.DISMISS_PROBE_JS
        if self.clicked and not self.stuck:
            return {"visible": False}
        return {
            "visible": True, "kind": "closed-store modal", "button": "Browse menu",
            "selector": '[data-testid="LAYER-MANAGER-MODAL"] button:visible:has-text("Browse menu")',
        }

    def click(self, tab_id, selector):
        self.clicked.append(selector)
        if not self.click_ok:
            raise requests.HTTPError('closed-store modal click failed')


def test_closed_store_dismissal_clicks_browse_and_verifies_it_disappeared() -> None:
    client = InterstitialClient()
    assert spike.dismiss_interstitials(client, "tab") == "closed-store modal"
    assert len(client.clicked) == 1
    assert 'has-text("Browse menu")' in client.clicked[0]


def test_app_sheet_and_closed_store_modal_are_dismissed_in_sequence() -> None:
    class SequentialClient(InterstitialClient):
        def evaluate(self, tab_id, expression, timeout=60):
            assert expression == spike.DISMISS_PROBE_JS
            if not self.clicked:
                return {
                    "visible": True, "kind": "app-install sheet", "button": "Keep using web",
                    "selector": '[data-testid="LAYER-MANAGER-SHEET"] button:visible:has-text("Keep using web")',
                }
            if len(self.clicked) == 1:
                return {
                    "visible": True, "kind": "closed-store modal", "button": "Browse menu",
                    "selector": '[data-testid="LAYER-MANAGER-MODAL"] button:visible:has-text("Browse menu")',
                }
            return {"visible": False}

    client = SequentialClient()
    assert spike.dismiss_interstitials(client, "tab") == "app-install sheet; closed-store modal"
    assert len(client.clicked) == 2


@pytest.mark.parametrize("stuck,click_ok", [(True, True), (False, False)])
def test_failed_closed_store_dismissal_does_not_silently_continue(stuck, click_ok) -> None:
    with pytest.raises((RuntimeError, requests.RequestException), match="closed-store modal"):
        spike.dismiss_interstitials(InterstitialClient(stuck=stuck, click_ok=click_ok), "tab")


def test_initial_render_handles_a_late_closed_store_modal() -> None:
    class LateModalClient(InterstitialClient):
        def __init__(self):
            super().__init__()
            self.probes = 0

        def evaluate(self, tab_id, expression, timeout=60):
            if expression == spike.DISMISS_PROBE_JS:
                self.probes += 1
                if self.probes == 1:
                    return {"visible": False}
                return super().evaluate(tab_id, expression, timeout)
            assert expression == spike.DISCOVERY_PAGE_STATE_JS
            return {"rendered_menu_card_count": 1 if self.clicked else 0, "problem_signals": []}

    client = LateModalClient()
    state, wait = spike.wait_for_initial_menu_render(client, "tab")
    assert client.clicked
    assert state["rendered_menu_card_count"] == 1
    assert wait["outcome"] == "menu_cards_rendered"





def item_page_response(page: dict) -> dict:
    return {"status": 200, "body": json.dumps({"data": {"itemPage": page}})}


def fetch(response, item_id="42") -> dict:
    return spike.fetch_item_page(FetchClient(response), "tab", "store", item_id, "query", fulfillment_type="Delivery")


@pytest.mark.parametrize(
    ("response", "expected_ok", "expected_kind"),
    [
        (item_page_response({"itemHeader": {"id": "42"}, "optionLists": []}), True, "success"),
        ({"status": 503, "body": "upstream unavailable"}, False, "http_error"),
        ({"status": 200, "body": json.dumps({"errors": [{"message": "boom"}]})}, False, "graphql_errors"),
        ({"status": 200, "body": "<html>not JSON"}, False, "response_not_json"),
        ({"status": 200, "body": json.dumps(["not a GraphQL object"])}, False, "malformed_graphql_payload"),
        ({"status": 200, "body": json.dumps({"data": {}})}, False, "missing_item_page"),
        ({"status": 200, "body": json.dumps({"data": {"itemPage": {}}})}, False, "malformed_item_page"),
        (
            {"status": 200, "body": json.dumps({"data": {"itemPage": {"itemHeader": {"id": "other"}}}})},
            False,
            "item_identity_mismatch",
        ),
        ({"fetch_error": "TypeError: failed"}, False, "network_fetch_error"),
        ({"status": "200", "body": "{}"}, False, "malformed_response_wrapper"),
        (requests.HTTPError("tab gone"), False, "camofox_evaluate_error"),
        ("not a response wrapper", False, "camofox_evaluate_invalid_result"),
    ],
    ids=[
        "success",
        "http_error",
        "graphql_errors",
        "response_not_json",
        "malformed_graphql_payload",
        "missing_item_page",
        "malformed_item_page",
        "item_identity_mismatch",
        "network_fetch_error",
        "malformed_wrapper",
        "camofox_evaluate_error",
        "camofox_invalid_result",
    ],
)
def test_fetch_item_page_diagnostics(response, expected_ok, expected_kind) -> None:
    result = fetch(response)
    diagnostic = result["diagnostic"]
    actual_kind = diagnostic.get("kind") or diagnostic.get("outcome")
    assert result["ok"] is expected_ok
    assert actual_kind == expected_kind


def test_fetch_item_page_accepts_trimmed_recorded_payload(recorded_item_page: dict) -> None:
    item_id = recorded_item_page["itemHeader"]["id"]
    result = fetch(item_page_response(recorded_item_page), item_id=item_id)

    assert result["ok"] is True
    assert result["item_page"] == recorded_item_page
    assert result["diagnostic"]["response_item_id"] == item_id
    assert result["item_page"]["optionLists"][0]["name"] == "Rice Choice"


@pytest.mark.parametrize("mode", ["Pickup", "Delivery"])
def test_fetch_sends_explicit_fulfillment_to_browser_and_records_it(mode: str) -> None:
    class InspectClient(FetchClient):
        def evaluate(self, tab_id, expression, timeout=60):
            # Inspect the actual request payload inserted into the fetch JS.
            body = json.JSONDecoder().raw_decode(expression.split("var body = ", 1)[1])[0]
            assert body["variables"]["fulfillmentType"] == mode
            return super().evaluate(tab_id, expression, timeout)

    result = spike.fetch_item_page(
        InspectClient(item_page_response({"itemHeader": {"id": "42"}})),
        "tab", "store", "42", "query", fulfillment_type=mode,
    )
    assert result["ok"]
    assert result["diagnostic"]["fulfillment_type"] == mode


def test_fetch_rejects_implicit_or_invalid_fulfillment() -> None:
    with pytest.raises(TypeError):
        spike.fetch_item_page(FetchClient(None), "tab", "store", "42", "query")
    with pytest.raises(ValueError):
        spike.fetch_item_page(FetchClient(None), "tab", "store", "42", "query", fulfillment_type="auto")


def test_recovery_cannot_treat_service_failure_as_a_missing_tab() -> None:
    client = Mock()
    client.current_tab.side_effect = requests.ConnectionError('service unavailable')
    assert spike.recover_tab(client, 'https://www.doordash.com/store/test-42/',
                             '42', 42.2, -83.2, 'America/Detroit') is None
    client.open_tab.assert_not_called()
    client.evaluate.assert_not_called()


def test_pickup_url_identity_and_recovery_preserve_mode(monkeypatch) -> None:
    requested = "https://www.doordash.com/store/test-42/?utm_source=test&pickup=true#menu"
    normalized = spike.canonical_store_url(requested)
    assert normalized == "https://www.doordash.com/store/test-42?pickup=true"
    assert normalized != spike.canonical_store_url(requested.replace("pickup=true", "pickup=false"))

    class RecoverClient:
        opened = False
        def current_tab(self):
            return "new-tab" if self.opened else None
        def open_tab(self, url, *args):
            assert url == normalized
            self.opened = True
            return "new-tab"
        def wait(self, *args, **kwargs):
            pass
        def evaluate(self, tab, expression):
            assert expression == spike.PAGE_IDENTITY_JS
            return {"url": normalized}

    monkeypatch.setattr(spike, "dismiss_interstitials", lambda *args: None)
    assert spike.recover_tab(RecoverClient(), normalized, "42", 0, 0, "America/Detroit") == "new-tab"

    class WrongModeClient(RecoverClient):
        opened = True
        def evaluate(self, tab, expression):
            return {"url": "https://www.doordash.com/store/test-42/"}

    assert spike.recover_tab(WrongModeClient(), normalized, "42", 0, 0, "America/Detroit") is None


@pytest.mark.parametrize("incremental", [False, True])
@pytest.mark.parametrize("mode_evidence", ["missing", "opposite", "mixed_items"])
def test_both_resume_paths_reject_unverified_or_mixed_fulfillment(tmp_path, incremental, mode_evidence) -> None:
    path = tmp_path / "old.json"
    selection = {"source": "live_discovery", "fulfillment_type": "Pickup"}
    diagnostic = {"fulfillment_type": "Pickup"}
    if mode_evidence == "missing":
        selection.pop("fulfillment_type")
    elif mode_evidence == "opposite":
        selection["fulfillment_type"] = "Delivery"
    else:
        diagnostic["fulfillment_type"] = "Delivery"
    path.write_text(json.dumps({
        "source_url": "https://www.doordash.com/store/test-42/?pickup=true", "store_id": "42",
        "harvest": {"schema_version": 2, "selection": selection},
        "items": [{"item_id": "1", "item_page": {"itemHeader": {"id": "1"}}, "item_page_capture": diagnostic}],
    }))
    kwargs = dict(path=path, store_url="https://www.doordash.com/store/test-42/?pickup=true", store_id="42")
    if incremental:
        result = spike.load_incremental_checkpoint(**kwargs, all_items=[{"item_id": "1"}],
                                                   incremental_per_section=2, incremental_mean_per_section=None)
    else:
        result = spike.load_previous(**kwargs, selection=selection, selected_items=[{"item_id": "1"}])
    assert result[0] == {}
    assert "fulfillment" in result[-1]


def test_cmd_harvest_infers_pickup_saves_mode_and_resumes_without_refetch(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(spike, "verify_existing_capture_profile", lambda *a: None)
    url = "https://www.doordash.com/store/test-42/?pickup=true"
    class Client:
        proxy={'host':'proxy.test','port':8000,'username':'fixture','password':'fixture'}
        def current_tab(self): return "tab"
        def evaluate(self, tab, expression):
            assert expression == spike.PAGE_IDENTITY_JS
            return {"url": url}
    args = argparse.Namespace(store_id="42", output=tmp_path / "capture.json", url=None, order_mode="auto",
        items_file=None, sample_per_section=0, incremental_per_section=0, incremental_mean_per_section=None,
        sample_seed=1, limit=0, resume=True, pacing="human", latitude=0, longitude=0, timezone="America/Detroit")
    from menu_capture_storage import capture_lock, CaptureLockedError
    original_write = spike.write_json_checkpoint
    def locked_write(path, value):
        # Every sidecar, history and final write must remain under the same
        # output lock, not just the initial checkpoint read.
        with pytest.raises(CaptureLockedError):
            with capture_lock(args.output.with_suffix('.json.lock')):
                pass
        return original_write(path, value)
    monkeypatch.setattr(spike, 'write_json_checkpoint', locked_write)
    monkeypatch.setattr(spike, "collect_items", lambda *a, **kw: (
        [{"item_id": "1", "name": "Test bowl", "section": "Bowls"}],
        {"status": "complete", "stop_reason": "bottom_stable"}))
    monkeypatch.setattr(spike, "browse_to_menu_section", lambda *a: None)
    monkeypatch.setattr(spike.Pacer, "maybe_browse_menu", lambda *a: None)
    calls = []
    def capture(*a, fulfillment_type):
        calls.append(fulfillment_type)
        return {"ok": True, "item_page": {"itemHeader": {"id": "1"}},
                "diagnostic": {"outcome": "success", "fulfillment_type": fulfillment_type}}
    monkeypatch.setattr(spike, "fetch_item_page", capture)
    spike.cmd_harvest(Client(), args)
    spike.cmd_harvest(Client(), args)
    assert calls == ["Pickup"]
    doc = json.loads(args.output.read_text())
    assert doc["source_url"].endswith("?pickup=true")
    assert doc["harvest"]["selection"]["fulfillment_type"] == "Pickup"
    assert doc["items"][0]["item_page_capture"]["fulfillment_type"] == "Pickup"
    history = spike.read_discovery_history(spike.discovery_history_path(args.output))
    assert len(history['snapshots']) == 2 and len(history['inventories']) == 1
    latest = history['snapshots'][-1]
    assert latest['timezone'] == args.timezone and latest['absence_supported']
    assert doc['harvest']['discovery']['observation']['observation_id'] == latest['observation_id']

    original = args.output.read_bytes()
    doc["harvest"]["selection"].pop("fulfillment_type")
    args.output.write_text(json.dumps(doc))
    legacy = args.output.read_bytes()
    with pytest.raises(SystemExit, match="Refusing to overwrite"):
        spike.cmd_harvest(Client(), args)
    assert args.output.read_bytes() == legacy
    assert calls == ["Pickup"]
    assert original != legacy
    args.output = tmp_path / "different-mode.json"
    args.order_mode = "delivery"
    with pytest.raises(SystemExit, match="does not match"):
        spike.cmd_harvest(Client(), args)


@pytest.mark.parametrize(
    ("selected_items", "results", "discovery", "selection", "finished", "expected_state", "expected_reason"),
    [
        (
            [{"item_id": "1"}, {"item_id": "2"}],
            [{"item_id": "1", "item_page": {}}, {"item_id": "2", "item_page": {}}],
            {"status": "complete", "stop_reason": "bottom_stable"},
            {"source": "live_discovery", "sample_per_section": None, "item_limit": None},
            True,
            "complete",
            None,
        ),
        (
            [{"item_id": "1"}, {"item_id": "2"}],
            [{"item_id": "1", "item_page": {}}],
            {"status": "complete", "stop_reason": "bottom_stable"},
            {"source": "live_discovery", "sample_per_section": None, "item_limit": None},
            True,
            "incomplete",
            "item_page_captures_pending",
        ),
        (
            [{"item_id": "1"}],
            [{"item_id": "1", "item_page": None, "error": "http_error"}],
            {"status": "complete", "stop_reason": "bottom_stable"},
            {"source": "live_discovery", "sample_per_section": None, "item_limit": None},
            True,
            "incomplete",
            "item_page_failures",
        ),
        (
            [{"item_id": "1"}],
            [{"item_id": "1", "item_page": {}}],
            {"status": "incomplete", "stop_reason": "scroll_limit_reached"},
            {"source": "live_discovery", "sample_per_section": None, "item_limit": None},
            True,
            "incomplete",
            "discovery_scroll_limit_reached",
        ),
        (
            [{"item_id": "1"}],
            [{"item_id": "1", "item_page": {}}],
            {"status": "complete", "stop_reason": "bottom_stable"},
            {"source": "live_discovery", "sample_per_section": None, "item_limit": 1},
            True,
            "incomplete",
            "item_selection_limited",
        ),
        (
            [{"item_id": "1"}],
            [{"item_id": "1", "item_page": {}}],
            {"status": "complete", "stop_reason": "bottom_stable"},
            {"source": "live_discovery", "sample_per_section": 3, "item_limit": None},
            True,
            "incomplete",
            "item_selection_sampled",
        ),
        (
            [{"item_id": "1"}],
            [{"item_id": "1", "item_page": {}}],
            {"status": "complete", "stop_reason": "bottom_stable"},
            {"source": "items_file", "sample_per_section": None, "item_limit": None},
            True,
            "incomplete",
            "item_selection_not_live_verified",
        ),
        (
            [],
            [],
            {"status": "complete", "stop_reason": "bottom_stable"},
            {"source": "live_discovery", "sample_per_section": None, "item_limit": None},
            True,
            "incomplete",
            "no_items_selected",
        ),
    ],
    ids=["clean", "pending", "failed_capture", "scroll_cap", "limit", "sample", "items_file", "empty_selection"],
)
def test_harvest_status_completeness_gates(
    selected_items, results, discovery, selection, finished, expected_state, expected_reason
) -> None:
    status = spike.build_harvest_status(
        selected_items=selected_items,
        results=results,
        discovery=discovery,
        selection=selection,
        finished=finished,
    )
    assert status["schema_version"] == 2
    assert status["state"] == expected_state
    if expected_reason is None:
        assert status["reasons"] == []
    else:
        assert expected_reason in status["reasons"]


class ScriptedDiscoveryClient:
    """Small fake of the browser calls made by ``collect_items``."""

    def __init__(
        self,
        *,
        cards,
        problem=None,
        grows=False,
        at_bottom=True,
        die_after=None,
        invalid_collection_steps=0,
        invalid_scroll_states=0,
    ):
        self.cards = cards
        self.problem = problem
        self.grows = grows
        self.at_bottom = at_bottom
        self.die_after = die_after
        self.invalid_collection_steps = invalid_collection_steps
        self.invalid_scroll_states = invalid_scroll_states
        self.calls = 0
        self.current_count = cards
        self.scrolls = []

    def scroll(self, tab_id, amount, direction='down'):
        self.scrolls.append((amount, direction))

    def evaluate(self, tab_id, expression, timeout=60):
        self.calls += 1
        if self.die_after is not None and self.calls > self.die_after:
            raise requests.HTTPError("tab disappeared")
        if expression == spike.DISMISS_PROBE_JS:
            return {"visible": False}
        if expression == spike.DISCOVERY_PAGE_STATE_JS:
            return {
                "ready_state": "complete",
                "rendered_menu_card_count": self.current_count,
                "visible_menu_card_count": self.current_count,
                "category_headings": ["Tacos"],
                "problem_signals": [self.problem] if self.problem else [],
            }
        if expression == spike.RESET_COLLECTION_JS:
            return {"url": "https://www.doordash.com/store/test-store-1/", "reset": True}
        if expression == spike.COLLECT_STEP_JS:
            if self.invalid_collection_steps:
                self.invalid_collection_steps -= 1
                return None
            if self.grows:
                self.current_count += 3
            return {"items": [{"item_id":str(index),"section":"Tacos","sections":["Tacos"]}
                              for index in range(self.current_count)],
                    "eligible_cards_in_view":self.current_count,"selector_counts":{}}
        if expression == spike.SCROLL_TOP_PROBE_JS:
            return {"found": True, "visible": True}
        if expression == spike.SCROLL_STATE_JS:
            if self.invalid_scroll_states:
                self.invalid_scroll_states -= 1
                return None
            return {"y": 0, "h": 800 if self.at_bottom else 2000, "viewport": 800, "at_bottom": self.at_bottom}
        return None


@pytest.mark.parametrize(
    ("client", "max_scrolls", "expected_status", "expected_stop"),
    [
        (ScriptedDiscoveryClient(cards=5), 60, "complete", "bottom_stable"),
        (ScriptedDiscoveryClient(cards=0, problem="verify you are human"), 60, "incomplete", "challenge_timeout"),
        (ScriptedDiscoveryClient(cards=0, problem="this store is closed"), 60, "incomplete", "page_problem_signaled"),
        (ScriptedDiscoveryClient(cards=3, grows=True, at_bottom=False), 6, "incomplete", "scroll_limit_reached"),
    ],
    ids=["small_menu", "bot_check", "closed_store", "growing_at_scroll_cap"],
)
def test_discovery_outcomes(client, max_scrolls, expected_status, expected_stop, monkeypatch) -> None:
    monkeypatch.setattr(spike, "PAGE_CHALLENGE_TIMEOUT_S", 0)
    items, discovery = spike.collect_items(client, "tab", max_scrolls=max_scrolls)
    assert discovery["status"] == expected_status
    assert discovery["stop_reason"] == expected_stop
    if expected_stop in {"challenge_timeout", "page_problem_signaled"}:
        assert items == []
        assert discovery["page_usable"] == "no"
    else:
        assert items


def test_discovery_retries_transient_invalid_collection_and_scroll_states() -> None:
    client = ScriptedDiscoveryClient(
        cards=5,
        invalid_collection_steps=1,
        invalid_scroll_states=1,
    )

    items, discovery = spike.collect_items(client, "tab")

    assert len(items) == 5
    assert discovery["status"] == "complete"
    assert discovery["stop_reason"] == "bottom_stable"
    assert discovery["transient_evaluation_retries"] == {
        "collection_step": 1,
        "scroll_state": 1,
    }
    assert client.scrolls == [(560, 'down')] * discovery['scrolls_attempted']


def test_browser_loss_during_discovery_returns_incomplete_record() -> None:
    class BrowserLostOnScrollClient(ScriptedDiscoveryClient):
        def evaluate(self, tab_id, expression, timeout=60):
            if expression == spike.SCROLL_STATE_JS:
                raise requests.HTTPError("tab disappeared")
            return super().evaluate(tab_id, expression, timeout)

    checkpoints: list[list[dict]] = []
    items, discovery = spike.collect_items(
        BrowserLostOnScrollClient(cards=4, grows=True),
        "tab",
        max_scrolls=60,
        checkpoint_callback=lambda observed: checkpoints.append(list(observed)),
    )
    assert items
    assert discovery["status"] == "incomplete"
    assert discovery["stop_reason"] == "browser_lost_during_discovery"
    assert discovery["browser_error"]["kind"] == "camofox_evaluate_error"
    assert checkpoints[-1] == items


def test_early_browser_loss_checkpoints_an_empty_discovery() -> None:
    checkpoints: list[list[dict]] = []
    items, discovery = spike.collect_items(
        ScriptedDiscoveryClient(cards=0, die_after=1),
        "tab",
        checkpoint_callback=lambda observed: checkpoints.append(list(observed)),
    )

    assert items == []
    assert discovery["status"] == "incomplete"
    assert discovery["stop_reason"] == "browser_lost_during_discovery"
    assert checkpoints == [[]]


def test_every_retryable_diagnostic_gets_one_more_attempt() -> None:
    responses = [
        {"status": 503, "body": "upstream unavailable"},
        {"fetch_error": "TypeError: failed"},
        requests.HTTPError("tab gone"),
        "not a response wrapper",
    ]
    diagnostics = [fetch(response)["diagnostic"] for response in responses]
    assert all(
        spike.should_retry_item_page_capture(diagnostic, attempt=1)
        for diagnostic in diagnostics
        if diagnostic["retryable"]
    )
    assert not any(spike.should_retry_item_page_capture(diagnostic, attempt=2) for diagnostic in diagnostics)


def test_human_pacer_uses_only_short_varied_pauses(monkeypatch: pytest.MonkeyPatch) -> None:
    delays: list[float] = []
    monkeypatch.setattr(spike.time, "sleep", delays.append)
    pacer = spike.Pacer("human")

    for _ in range(100):
        pacer.wait()

    assert len(delays) == 100
    assert min(delays) >= 1.51
    assert max(delays) <= 4.93


def test_human_breaks_pacing_preserves_the_opt_in_long_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    delays: list[float] = []
    monkeypatch.setattr(spike.time, "sleep", delays.append)
    pacer = spike.Pacer("human-breaks")
    pacer.next_long_break = 1

    pacer.wait()

    assert len(delays) == 1
    assert 45 <= delays[0] <= 130


class BrowseClient:
    def __init__(self) -> None:
        self.expressions: list[str] = []
        self.scrolls = []

    def scroll(self, tab_id, amount, direction='down'):
        self.scrolls.append((amount, direction))

    def evaluate(self, tab_id, expression, timeout=60):
        assert tab_id == "tab"
        assert timeout == 30
        self.expressions.append(expression)
        return {"y": 425, "h": 2_000, "viewport": 800}


def test_human_pacer_adds_an_occasional_small_menu_browse() -> None:
    pacer = spike.Pacer("human")
    pacer.count = pacer.next_browse
    client = BrowseClient()

    browse = pacer.maybe_browse_menu(client, "tab")

    assert browse is not None
    assert 180 <= abs(browse["pixels"]) <= 460
    assert 0.65 <= browse["settle_seconds"] <= 1.75
    assert browse["scroll_y"] == 425
    assert len(client.expressions) == 1
    assert "scrollBy" not in client.expressions[0]
    assert client.scrolls == [(abs(browse['pixels']), 'up' if browse['pixels'] < 0 else 'down')]


def test_failed_browse_scroll_defers_to_normal_browser_recovery() -> None:
    class FailingBrowseClient:
        def scroll(self, *args, **kwargs):
            raise requests.ConnectionError("browser disappeared")

    pacer = spike.Pacer("human")
    pacer.count = pacer.next_browse

    assert pacer.maybe_browse_menu(FailingBrowseClient(), "tab") is None
    assert pacer.next_browse > pacer.count


def test_sectioned_fetch_plan_prefers_the_ordinary_category_and_keeps_it_together() -> None:
    items = [
        {"item_id": "1", "sections": ["Most Ordered", "Bowls"]},
        {"item_id": "2", "sections": ["Bowls"]},
        {"item_id": "3", "sections": ["Drinks"]},
    ]

    plan = spike.sectioned_fetch_plan(items, shuffle=False)

    assert [(section, item["item_id"]) for section, item in plan] == [
        ("Bowls", "1"), ("Bowls", "2"), ("Drinks", "3"),
    ]


def test_browse_to_menu_section_uses_the_collected_h2_heading_name() -> None:
    class SectionClient:
        def __init__(self) -> None:
            self.expression = ""
            self.scrolls = []

        def scroll(self, tab_id, amount, direction='down'):
            self.scrolls.append((amount, direction))

        def evaluate(self, tab_id, expression, timeout=60):
            assert tab_id == "tab"
            if expression == spike.DISMISS_PROBE_JS:
                return {"visible": False}
            assert timeout == 30
            self.expression = expression
            return {"found": True, "visible": bool(self.scrolls), "direction": "up",
                    "amount": 400, "section": "Bowls", "y": 750}

    client = SectionClient()
    result = spike.browse_to_menu_section(client, "tab", "Bowls")
    assert result['found'] and result['visible'] and result['section'] == 'Bowls'
    assert client.scrolls == [(400, 'up')]
    assert "document.querySelectorAll('h2')" in client.expression
    assert '"Bowls"' in client.expression
    assert '.scrollIntoView(' not in client.expression


def test_ratings_file_only_overrides_present_non_null_values() -> None:
    entries = [
        {"item_id": "inline-only", "like_percent": 92, "like_review_count": 48},
        {"item_id": "supplemented", "like_percent": 84, "like_review_count": 11},
        {"item_id": "partial", "like_percent": 77, "like_review_count": 9},
    ]
    ratings = [
        {"item_id": "supplemented", "like_percent": 95, "like_review_count": 20},
        {"item_id": "partial", "like_percent": None, "like_review_count": 13},
        {"item_id": "not-in-harvest", "like_percent": 100, "like_review_count": 1},
    ]

    merged = item_parser.merge_card_ratings(entries, ratings)

    assert merged[0] == entries[0]
    assert merged[1]["like_percent"] == 95
    assert merged[1]["like_review_count"] == 20
    assert merged[2]["like_percent"] == 77
    assert merged[2]["like_review_count"] == 13


def test_sample_per_section_uses_all_memberships_without_duplicate_fetches() -> None:
    items = [
        {"item_id": "taco", "section": "Tacos", "sections": ["Tacos"]},
        {"item_id": "featured", "section": "Tacos", "sections": ["Tacos", "Most Ordered"]},
        {"item_id": "drink", "section": "Drinks", "sections": ["Drinks"]},
    ]

    sampled, section_count = spike.sample_items_by_section(items, sample_per_section=1, sample_seed=7)

    assert section_count == 3
    assert "featured" in {item["item_id"] for item in sampled}
    assert len(sampled) == len({item["item_id"] for item in sampled})


def test_diagnostic_sampling_uses_only_plus_or_minus_one_per_section() -> None:
    items = [
        {"item_id": f"taco-{index}", "section": "Tacos", "sections": ["Tacos"]}
        for index in range(20)
    ] + [
        {"item_id": f"drink-{index}", "section": "Drinks", "sections": ["Drinks"]}
        for index in range(20)
    ]

    sampled, section_count = spike.sample_items_by_section(items, sample_per_section=5, sample_seed=8, jitter=1)
    counts = {
        section: sum(section in item["sections"] for item in sampled)
        for section in ("Tacos", "Drinks")
    }
    assert section_count == 2
    assert all(4 <= count <= 6 for count in counts.values())


def test_incremental_sampling_excludes_prior_successes_and_uses_plus_or_minus_three() -> None:
    items = [
        {"item_id": f"taco-{index}", "section": "Tacos", "sections": ["Tacos"]}
        for index in range(20)
    ] + [
        {"item_id": f"drink-{index}", "section": "Drinks", "sections": ["Drinks"]}
        for index in range(20)
    ]
    excluded = {"taco-0", "drink-0"}

    sampled, section_count = spike.sample_items_by_section(
        items, sample_per_section=5, sample_seed=9, jitter=3, excluded_item_ids=excluded,
    )
    counts = {
        section: sum(section in item["sections"] for item in sampled)
        for section in ("Tacos", "Drinks")
    }
    assert section_count == 2
    assert not ({item["item_id"] for item in sampled} & excluded)
    assert all(2 <= count <= 8 for count in counts.values())


def test_poisson_count_can_draw_zero_or_multiple_items() -> None:
    class FixedRandom:
        def __init__(self, values: list[float]) -> None:
            self.values = iter(values)

        def random(self) -> float:
            return next(self.values)

    # With mean 1.2, one small first draw immediately crosses e^-1.2.
    assert spike.poisson_count(FixedRandom([0.1]), 1.2) == 0
    # Three draws cross the same threshold, returning a count of two.
    assert spike.poisson_count(FixedRandom([0.9, 0.9, 0.1]), 1.2) == 2


def test_poisson_incremental_sampling_allows_empty_sections() -> None:
    items = [
        {"item_id": "taco", "section": "Tacos", "sections": ["Tacos"]},
        {"item_id": "drink", "section": "Drinks", "sections": ["Drinks"]},
    ]

    sampled, section_count = spike.sample_items_by_section_poisson(
        items, mean_per_section=1e-9, sample_seed=7,
    )

    assert section_count == 2
    assert sampled == []


def test_near_completion_override_fetches_all_current_menu_items() -> None:
    items = [
        {"item_id": str(index), "section": "Menu", "sections": ["Menu"]}
        for index in range(1, 9)
    ]
    succeeded = {"1", "2", "3"}
    normal_sample = [items[3], items[4]]

    batch, would_leave = spike.complete_near_finished_current_menu_batch(
        items, normal_sample, succeeded,
    )

    assert would_leave == 3
    assert [item["item_id"] for item in batch] == ["4", "5", "6", "7", "8"]


def test_near_completion_override_does_not_expand_larger_active_menu() -> None:
    items = [
        {"item_id": str(index), "section": "Menu", "sections": ["Menu"]}
        for index in range(1, 16)
    ]
    succeeded = {"1", "2", "3"}
    normal_sample = [items[3], items[4]]

    batch, would_leave = spike.complete_near_finished_current_menu_batch(
        items, normal_sample, succeeded,
    )

    assert would_leave is None
    assert batch == normal_sample


def test_near_completion_override_ignores_daypart_hidden_historical_items() -> None:
    current_items = [
        {"item_id": str(index), "section": "Dinner", "sections": ["Dinner"]}
        for index in range(1, 7)
    ]
    # A lunch-only item from an older discovery is not in ``current_items``;
    # it must not be included merely because a historical checkpoint has it.
    batch, would_leave = spike.complete_near_finished_current_menu_batch(
        current_items, [current_items[1]], {"1"},
    )

    assert would_leave == 4
    assert [item["item_id"] for item in batch] == ["2", "3", "4", "5", "6"]


def test_incremental_checkpoint_preserves_active_batch_and_all_prior_successes(tmp_path: Path) -> None:
    path = tmp_path / "incremental.json"
    all_items = [
        {"item_id": "1", "section": "Tacos", "sections": ["Tacos"], "name": "Taco"},
        {"item_id": "2", "section": "Tacos", "sections": ["Tacos"], "name": "Burrito"},
        {"item_id": "3", "section": "Drinks", "sections": ["Drinks"], "name": "Cola"},
    ]
    selection = {
        "source": "live_discovery",
        "fulfillment_type": "Delivery",
        "sample_per_section": None,
        "sample_seed": None,
        "incremental_per_section": 5,
        "incremental_mean_per_section": None,
        "active_batch_seed": 4242,
        "active_batch_item_ids": ["1", "2"],
        "item_limit": None,
    }
    spike.write_harvest(
        path,
        "https://www.doordash.com/store/test-store-1/",
        "1",
        [{"item_id": "1", "item_page": {"itemHeader": {"id": "1"}}, "menu_position": 0,
          "item_page_capture": {"fulfillment_type": "Delivery"}}],
        selected_items=all_items,
        discovery={"status": "complete", "stop_reason": "bottom_stable"},
        selection=selection,
        finished=False,
    )

    previous, active_ids, seed, reason = spike.load_incremental_checkpoint(
        path,
        store_url="https://www.doordash.com/store/test-store-1/",
        store_id="1",
        all_items=all_items,
        incremental_per_section=5,
        incremental_mean_per_section=None,
    )
    assert reason is None
    assert active_ids == ["1", "2"]
    assert seed == 4242
    assert previous["1"]["name"] == "Taco"
    assert previous["1"]["item_page"]["itemHeader"]["id"] == "1"

    carried_forward, changed_active_ids, changed_seed, mismatch_reason = spike.load_incremental_checkpoint(
        path,
        store_url="https://www.doordash.com/store/test-store-1/",
        store_id="1",
        all_items=all_items,
        incremental_per_section=None,
        incremental_mean_per_section=1.2,
    )
    assert mismatch_reason == "checkpoint_incremental_selection_changed"
    assert set(carried_forward) == {"1"}
    assert changed_active_ids == []
    assert changed_seed is None

    # The orchestrator deliberately jitters its Poisson mean per job.  That
    # must not replace an already committed active batch; the new mean applies
    # once this batch is complete.
    poisson_selection = {
        **selection,
        "incremental_per_section": 0,
        "incremental_mean_per_section": 1.9,
    }
    spike.write_harvest(
        path,
        "https://www.doordash.com/store/test-store-1/",
        "1",
        [{"item_id": "1", "item_page": {"itemHeader": {"id": "1"}}, "menu_position": 0,
          "item_page_capture": {"fulfillment_type": "Delivery"}}],
        selected_items=all_items,
        discovery={"status": "complete", "stop_reason": "bottom_stable"},
        selection=poisson_selection,
        finished=False,
    )
    resumed, resumed_active_ids, resumed_seed, resumed_reason = spike.load_incremental_checkpoint(
        path,
        store_url="https://www.doordash.com/store/test-store-1/",
        store_id="1",
        all_items=all_items,
        incremental_per_section=None,
        incremental_mean_per_section=2.2,
    )
    assert resumed_reason is None
    assert resumed_active_ids == ["1", "2"]
    assert resumed_seed == 4242
    assert set(resumed) == {"1"}


def test_discovery_history_tracks_item_and_category_dayparts(tmp_path: Path) -> None:
    from menu_observation_history import inventory_for, summarize_history
    path = tmp_path / "harvest.discovery-history.json"
    store_url = "https://www.doordash.com/store/test-store-1/"
    first_items = [
        {"item_id": "1", "name": "Dinner Taco", "card_price": "$10", "section": "Dinner", "sections": ["Dinner"]},
    ]
    later_items = [
        {"item_id": "1", "name": "Dinner Taco", "card_price": "$10", "section": "Dinner", "sections": ["Dinner"]},
        {"item_id": "2", "name": "Lunch Taco", "card_price": "$8", "section": "Lunch", "sections": ["Lunch"]},
    ]
    first_at = "2026-09-14T16:00:00Z"
    later_at = "2026-09-14T16:30:00Z"

    spike.stamp_live_discovery_items(first_items, first_at)
    spike.update_discovery_history(
        path, store_url=store_url, store_id="1", items=first_items,
        discovery={"status": "complete", "stop_reason": "bottom_stable"}, observed_at=first_at,
    )
    spike.stamp_live_discovery_items(later_items, later_at)
    history = spike.update_discovery_history(
        path, store_url=store_url, store_id="1", items=later_items,
        discovery={"status": "complete", "stop_reason": "bottom_stable"}, observed_at=later_at,
    )

    assert len(history["snapshots"]) == 2
    assert inventory_for(history, history['snapshots'][0])['categories'] == {'Dinner': 'Dinner'}
    assert set(inventory_for(history, history['snapshots'][1])['items']) == {'1', '2'}
    summary = summarize_history(history)
    assert summary["items"]["1"]["first_seen_at"] == first_at
    assert summary["items"]["1"]["last_seen_at"] == later_at
    assert summary["items"]["2"]["first_seen_at"] == later_at
    assert summary["categories"]["Lunch"]["first_seen_at"] == later_at


def test_merge_checkpoint_item_preserves_first_and_updates_last_live_observation() -> None:
    merged = spike.merge_checkpoint_item(
        {
            "item_id": "1", "name": "Taco", "first_seen_at": "2026-09-14T16:00:00Z",
            "last_seen_at": "2026-09-14T16:00:00Z", "first_seen_sections": ["Lunch"],
            "last_seen_sections": ["Lunch"], "sections": ["Lunch"],
        },
        {
            "item_id": "1", "name": "Taco", "first_seen_at": "2026-09-14T16:30:00Z",
            "last_seen_at": "2026-09-14T16:30:00Z", "first_seen_sections": ["Dinner"],
            "last_seen_sections": ["Dinner"], "sections": ["Dinner"],
        },
    )
    assert merged["first_seen_at"] == "2026-09-14T16:00:00Z"
    assert merged["last_seen_at"] == "2026-09-14T16:30:00Z"
    assert merged["first_seen_sections"] == ["Lunch"]
    assert merged["last_seen_sections"] == ["Dinner"]
    assert merged["sections"] == ["Dinner"]


def test_resume_rejects_mismatched_or_precontract_checkpoints(tmp_path: Path) -> None:
    selection = {"source": "live_discovery", "sample_per_section": None, "sample_seed": None, "item_limit": None,
                 "fulfillment_type": "Delivery"}
    selected_items = [
        {"item_id": "1", "section": "Tacos", "sections": ["Tacos"]},
        {"item_id": "2", "section": "Tacos", "sections": ["Tacos", "Most Ordered"]},
    ]
    capture_path = tmp_path / "harvest.json"
    spike.write_harvest(
        capture_path,
        "https://www.doordash.com/store/test-store-1/",
        "1",
        [{"item_id": "1", "item_page": {"itemHeader": {}}, "menu_position": 0,
          "item_page_capture": {"fulfillment_type": "Delivery"}}],
        selected_items=selected_items,
        discovery={"status": "complete", "stop_reason": "bottom_stable"},
        selection=selection,
        finished=False,
    )

    previous, reason = spike.load_previous(
        capture_path,
        store_url="https://www.doordash.com/store/test-store-1/",
        store_id="1",
        selection=selection,
        selected_items=selected_items,
    )
    assert set(previous) == {"1"}
    assert reason is None

    written = json.loads(capture_path.read_text(encoding="utf-8"))
    assert written["complete"] is False
    assert written["harvest"]["state"] == "in_progress"

    _, reason = spike.load_previous(
        capture_path,
        store_url="https://www.doordash.com/store/test-store-1/",
        store_id="other-store",
        selection=selection,
        selected_items=selected_items,
    )
    assert reason == "checkpoint_store_id_mismatch"

    _, reason = spike.load_previous(
        capture_path,
        store_url="https://www.doordash.com/store/a-different-store-1/",
        store_id="1",
        selection=selection,
        selected_items=selected_items,
    )
    assert reason == "checkpoint_store_url_mismatch"

    _, reason = spike.load_previous(
        capture_path,
        store_url="https://www.doordash.com/store/test-store-1/",
        store_id="1",
        selection={**selection, "item_limit": 3},
        selected_items=selected_items,
    )
    assert reason == "checkpoint_selection_mismatch"

    legacy_path = tmp_path / "legacy.json"
    legacy_path.write_text(json.dumps({"source_url": "https://www.doordash.com/store/test-store-1/", "store_id": "1"}))
    _, reason = spike.load_previous(
        legacy_path,
        store_url="https://www.doordash.com/store/test-store-1/",
        store_id="1",
        selection=selection,
        selected_items=selected_items,
    )
    assert reason == "checkpoint_has_no_compatible_harvest_contract"


def test_in_progress_discovery_sidecar_is_not_reused(tmp_path: Path) -> None:
    sidecar = tmp_path / "harvest.discovery.json"
    spike.write_discovery_checkpoint(
        sidecar,
        store_url="https://www.doordash.com/store/test-store-1/",
        store_id="1",
        items=[{"item_id": "1"}],
        discovery=None,
        state="in_progress",
    )
    items, discovery, reason = spike.load_completed_discovery_checkpoint(
        sidecar,
        store_url="https://www.doordash.com/store/test-store-1/",
        store_id="1",
    )
    assert items is None
    assert discovery is None
    assert reason == "discovery_checkpoint_not_complete"


def test_successful_result_is_not_clobbered_by_later_failure() -> None:
    results_by_id = {}
    spike.upsert_capture_result(results_by_id, {"item_id": "1", "item_page": {"itemHeader": {"id": "1"}}})
    spike.upsert_capture_result(results_by_id, {"item_id": "1", "item_page": None, "error": "http_error"})
    assert list(results_by_id) == ["1"]
    assert results_by_id["1"]["item_page"] == {"itemHeader": {"id": "1"}}


@pytest.mark.parametrize("fulfillment_type", [None, "Pickup", "Delivery"])
def test_parser_cli_preserves_duplicate_category_memberships(tmp_path: Path, recorded_item_page: dict, fulfillment_type) -> None:
    source = tmp_path / "duplicate-category-harvest.json"
    output = tmp_path / "parsed.json"
    source.write_text(json.dumps({
        "source_url": "https://www.doordash.com/store/test-store-1/",
        "harvest": {"selection": {"fulfillment_type": fulfillment_type}},
        "items": [
            {
                "item_id": "source-a",
                "section": "Tacos",
                "sections": ["Tacos", "Most Ordered"],
                "item_page": recorded_item_page,
            },
            {
                "item_id": "source-b",
                "section": "Tacos",
                "sections": ["Tacos"],
                "item_page": recorded_item_page,
            },
        ],
    }), encoding="utf-8")

    subprocess.run(
        [sys.executable, str(SCRIPTS / "parse_doordash_itempage.py"), str(source), str(output)],
        check=True,
        capture_output=True,
        text=True,
    )
    parsed = json.loads(output.read_text(encoding="utf-8"))
    assert parsed["source"]["fulfillment_type"] == fulfillment_type
    sections = {entry["section"]: entry["items"] for entry in parsed["menu_sections"]}

    assert set(sections) == {"Tacos", "Most Ordered"}
    assert {item["source_item_id"] for item in sections["Tacos"]} == {"source-a", "source-b"}
    assert [item["source_item_id"] for item in sections["Most Ordered"]] == ["source-a"]
    assert sections["Most Ordered"][0]["section_memberships"] == ["Tacos", "Most Ordered"]


def test_mode_audit_separates_mode_risk_from_numeric_price_disagreement() -> None:
    doc = {"store_id": "42", "source_url": "https://www.doordash.com/store/test-42/?pickup=true",
           "items": [{"item_id": "1", "name": "Bowl", "card_price": "$14.55",
                      "item_page": {"itemHeader": {"unitAmount": 1743}}}]}
    result = mode_audit.analyze_capture(Path("test.json"), doc)
    assert result["status"] == "pickup_discovery_legacy_delivery_details"
    assert len(result["card_header_price_differences"]) == 1
    assert result["recorded_request_modes"] == {"unrecorded": 1}
    # Equal prices do not erase a mode provenance problem.
    doc["items"][0]["item_page"]["itemHeader"]["unitAmount"] = 1455
    result = mode_audit.analyze_capture(Path("test.json"), doc)
    assert result["status"] == "pickup_discovery_legacy_delivery_details"
    assert not result["card_header_price_differences"]
    # Explicit delivery evidence still must not imply verified pickup.
    doc["harvest"] = {"selection": {"fulfillment_type": "Delivery"}}
    doc["items"][0]["item_page_capture"] = {"fulfillment_type": "Delivery"}
    assert mode_audit.analyze_capture(Path("test.json"), doc)["status"] == "pickup_discovery_explicit_delivery_details"
    doc["harvest"]["selection"]["fulfillment_type"] = "Pickup"
    doc["items"][0]["item_page_capture"]["fulfillment_type"] = "Pickup"
    assert mode_audit.analyze_capture(Path("test.json"), doc)["status"] == "explicit_mode_recorded"


def test_size_normalizer_preserves_source_lineage_and_memberships() -> None:
    merged = normalizer.merge_group(
        [
            {"title": "Small Nachos", "source_item_id": "small", "section_memberships": ["Appetizers"], "price_min": 5.0, "options": []},
            {"title": "Large Nachos", "source_item_id": "large", "section_memberships": ["Appetizers", "Most Ordered"], "price_min": 8.0, "options": []},
        ],
        "Nachos",
        ["Small", "Large"],
    )
    assert merged["source_item_ids"] == ["small", "large"]
    assert merged["section_memberships"] == ["Appetizers", "Most Ordered"]


@pytest.mark.parametrize("change", [False, True])
def test_legacy_scroll_reload_rebinds_only_same_store_and_mode(monkeypatch, change):
    import menu_browser_interactions as ui
    monkeypatch.setattr(spike.time, "sleep", lambda s: None)
    url = "https://www.doordash.com/store/test-store-1/?pickup=true"

    class Stuck(ScriptedDiscoveryClient):
        route_verified = True
        refreshes = resets = 0

        def refresh(self, tab):
            self.refreshes += 1
            self.current_count = 3
            self.at_bottom = True

        def evaluate(self, tab, expression, timeout=60):
            if expression == ui._RELOAD_STATE_JS:
                return dict(url=url, y=0, blocked=False)
            if expression == spike.RESET_COLLECTION_JS:
                self.resets += 1
                return {"url": url.split('?')[0] if change and self.refreshes else url}
            return super().evaluate(tab, expression, timeout)

    client = Stuck(cards=5, at_bottom=False)
    items, discovery = spike.collect_items(client, 'tab', max_scrolls=18)
    assert client.refreshes == 1 and client.resets == 2
    if change:
        assert discovery['stop_reason'] == 'collection_state_url_mismatch'
        assert discovery['status'] == 'incomplete'
    else:
        assert discovery['status'] == 'complete' and len(items) == 3
        assert discovery['traversal']['scroll_reload']['observed_item_count'] == 5
