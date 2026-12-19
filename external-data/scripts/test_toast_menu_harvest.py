"""Tests for Toast's resumable, incremental option-modal harvesting."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

import pytest
import camoufox_rest_client as transport


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "external-data/scripts/scrape_toast_menu.py"
spec = importlib.util.spec_from_file_location("toast_harvest", SCRIPT)
assert spec and spec.loader
toast = importlib.util.module_from_spec(spec)
sys.modules["toast_harvest"] = toast
spec.loader.exec_module(toast)


def test_canonical_entries_prefer_the_real_section_over_featured_duplicate() -> None:
    entries = [
        {"item_id": "a", "section": "Featured Items", "name": "A"},
        {"item_id": "b", "section": "Appetizers", "name": "B"},
        {"item_id": "a", "section": "Sandwiches", "name": "A"},
    ]
    canonical = toast.canonical_menu_entries(entries)
    assert [entry["item_id"] for entry in canonical] == ["a", "b"]
    assert canonical[0]["section"] == "Sandwiches"


def test_incremental_selection_excludes_previous_work_and_keeps_section_bounds() -> None:
    entries = [
        {"item_id": f"a-{index}", "section": "A"} for index in range(8)
    ] + [
        {"item_id": f"b-{index}", "section": "B"} for index in range(8)
    ]
    selected, section_count = toast.sample_incremental_items(
        entries, seed=41, per_section=2, mean_per_section=None, excluded_item_ids={"a-0", "b-0"},
    )
    selected_ids = {entry["item_id"] for entry in selected}
    assert section_count == 2
    assert not selected_ids & {"a-0", "b-0"}
    assert 2 <= len(selected_ids) <= 10


def test_incremental_checkpoint_keeps_previous_options_and_active_batch(tmp_path: Path) -> None:
    path = tmp_path / "toast.json"
    path.write_text(json.dumps({
        "source_url": "https://example.test/order",
        "options_captured": True,
        "result": [{"item_id": "one", "option_groups": [{"group": "Size"}]}],
        "harvest": {"selection": {
            "kind": "incremental_per_section", "per_section": None,
            "mean_per_section": 1.5, "active_batch_seed": 99,
            "active_batch_item_ids": ["one", "two"],
        }},
    }), encoding="utf-8")
    previous, active, seed, reason = toast.load_incremental_checkpoint(
        path, "https://example.test/order", per_section=None, mean_per_section=1.5,
    )
    assert reason is None
    assert previous == {"one": {
        "option_groups": [{"group": "Size"}], "modal_capture_status": "captured",
    }}
    assert active == ["one", "two"]
    assert seed == 99


def test_selection_change_reuses_finished_options_and_keeps_committed_batch(tmp_path: Path) -> None:
    path = tmp_path / "toast.json"
    path.write_text(json.dumps({
        "source_url": "https://example.test/order", "options_captured": True,
        "result": [{"item_id": "one", "option_groups": [{"group": "Size"}]}],
        "harvest": {"selection": {
            "kind": "incremental_per_section", "per_section": 2,
            "mean_per_section": None, "active_batch_seed": 99,
            "active_batch_item_ids": ["one", "two"],
        }},
    }), encoding="utf-8")
    previous, active, seed, reason = toast.load_incremental_checkpoint(
        path, "https://example.test/order", per_section=None, mean_per_section=1.5,
    )
    assert previous == {"one": {
        "option_groups": [{"group": "Size"}], "modal_capture_status": "captured",
    }}
    assert active == ['one', 'two']
    assert seed == 99
    assert reason is None


def test_confirmed_optionless_item_is_reused_but_old_unmarked_empty_is_not(tmp_path: Path) -> None:
    path = tmp_path / "toast.json"
    path.write_text(json.dumps({
        "source_url": "https://example.test/order", "options_captured": True,
        "result": [
            {"item_id": "confirmed", "option_groups": [],
             "modal_capture_status": "confirmed_optionless"},
            {"item_id": "legacy-empty", "option_groups": []},
        ],
    }), encoding="utf-8")

    previous, reason = toast.load_previous_options(path, "https://example.test/order")

    assert reason is None
    assert previous == {
        "confirmed": {
            "option_groups": [],
            "modal_capture_status": "confirmed_optionless",
        },
    }


def test_failed_modal_is_not_reused_and_has_one_retry_budget(tmp_path: Path) -> None:
    path = tmp_path / "toast.json"
    path.write_text(json.dumps({
        "source_url": "https://example.test/order", "options_captured": True,
        "result": [{
            "item_id": "broken", "option_groups": [],
            "modal_capture_status": "failed", "modal_error": "dialog did not open",
            "modal_attempts": 1,
        }],
    }), encoding="utf-8")

    previous, reason = toast.load_previous_options(path, "https://example.test/order")
    failures, failure_reason = toast.load_modal_failures(path, "https://example.test/order")
    retry_outcome = toast.failed_modal_outcome("dialog did not open", failures["broken"])

    assert reason is None
    assert previous == {}
    assert failure_reason is None
    assert failures["broken"]["modal_attempts"] == 1
    assert retry_outcome["modal_attempts"] == 2
    assert retry_outcome["modal_capture_status"] == "failed"


def test_success_replaces_a_previous_failure_on_all_duplicate_cards() -> None:
    cards = {
        "item": [
            {"item_id": "item", "modal_capture_status": "failed", "modal_error": "old", "modal_attempts": 2},
            {"item_id": "item", "modal_capture_status": "failed", "modal_error": "old", "modal_attempts": 2},
        ],
    }

    toast.apply_modal_outcome(cards, "item", toast.successful_modal_outcome({"option_groups": [{"group": "Size"}]}))

    for card in cards["item"]:
        assert card["option_groups"] == [{"group": "Size"}]
        assert card["modal_capture_status"] == "captured"
        assert "modal_error" not in card
        assert "modal_attempts" not in card


def test_incremental_resume_retries_failed_modal_once_and_only_completes_on_success(
    tmp_path: Path, monkeypatch
) -> None:
    output = tmp_path / "toast.json"

    class FakePacer:
        def __init__(self, *args, **kwargs) -> None:
            self.total_slept = 0.0

        def wait(self) -> float:
            return 0.0

    class FakeClient:
        proxy={'host':'proxy.test','port':8000,'username':'fixture','password':'fixture'}
        should_open = False

        def __init__(self, *args) -> None:
            self.dialog_open = False

        def health(self) -> bool:
            return True

        def open_tab(self, *args) -> str:
            return "tab"

        def wait(self, *args, **kwargs) -> None:
            pass

        def click(self, *args, **kwargs) -> None:
            self.dialog_open = self.should_open if args[1].startswith('a[') else False

        def _post(self, *args, **kwargs) -> dict:
            return {}

        def wait_for_expression(self, tab, expression, **kwargs) -> bool:
            if expression == "Boolean(document.querySelector('[role=dialog]'))":
                return self.should_open
            return True

        def close_tab(self, *args) -> None:
            pass

        def evaluate(self, tab_id: str, expression: str):
            if expression == toast.DISCOVERY_SNAPSHOT_JS:
                from toast_test_support import inventory_snapshot
                return inventory_snapshot([{'item_id': 'one', 'section': 'Main', 'name': 'One'}], 'https://example.test/order')
            if expression == toast.ANY_DIALOG_OPEN_JS:
                return self.dialog_open
            if 'toast-owned-dialog' in expression:
                return ({'present': True, 'title': 'One', 'has_content': True,
                         'can_close': True, 'other_dialogs': 0} if self.dialog_open else {'present': False})
            if expression == toast.EXTRACT_MENU_JS:
                return [{"item_id": "one", "section": "Main", "name": "One"}]
            if expression == "location.href":
                return "https://example.test/order"
            if expression == toast.PAGE_IDENTITY_JS:
                return {"url": "https://example.test/order"}
            if expression == toast.EXTRACT_MODAL_JS:
                return {"option_groups": [{"group": "Size"}]}
            if "getBoundingClientRect" in expression:
                return {"found": True, "visible": True, "selector": 'a[data-testid="add-to-cart-one"]', 'name': 'One'}
            if "add-to-cart-" in expression:
                return self.should_open
            return True

    args = argparse.Namespace(
        server="http://fake", user="fake", url="https://example.test/order", output=output,
        latitude=42.0, longitude=-83.0, timezone="America/Detroit", no_options=False,
        resume=True, incremental_per_section=1, incremental_mean_per_section=None,
        pacing="fast", no_long_breaks=True,
        options_method='dom',
    )
    monkeypatch.setattr(toast, "CamoufoxRestClient", FakeClient)
    monkeypatch.setattr(toast, "Pacer", FakePacer)
    monkeypatch.setattr(toast.time, "sleep", lambda _: None)

    toast.scrape(args)
    first = json.loads(output.read_text(encoding="utf-8"))
    assert first["complete"] is False
    assert first["harvest"]["selection"]["active_batch_item_ids"] == ["one"]
    assert first["result"][0]["modal_capture_status"] == "failed"
    assert first["result"][0]["modal_attempts"] == 1

    FakeClient.should_open = True
    toast.scrape(args)
    second = toast.read_toast_checkpoint(output)
    assert second["complete"] is True
    assert second["result"][0]["modal_capture_status"] == "captured"
    assert second["result"][0]["option_groups"] == [{"group": "Size"}]
    assert "modal_error" not in second["result"][0]


class ProxyOpenClient(toast.CamoufoxRestClient):
    """In-memory shared-client adapter for Toast's proxy-open contract."""

    def __init__(self, egress_values: list[str], direct_ip: str = "198.51.100.5") -> None:
        proxy = {'host':'192.0.2.51','port':8080,'username':'user','password':'secret'}
        super().__init__(
            "http://fake-camofox", "toast-proxy-test", proxy,
            direct_egress_resolver=lambda: direct_ip,
        )
        self.calls: list[tuple[str, dict, int]] = []
        self.egress_values = list(egress_values)
        self.closed_tabs: list[str] = []

    def health(self):
        return True

    def _post(self, path: str, body: dict, timeout: int = 90) -> dict:
        self.calls.append((path, body, timeout))
        if path == "/tabs":
            return {"tabId": "proxy-tab"}
        if path == "/tabs/proxy-tab/navigate":
            return {"url": body["url"]}
        raise AssertionError(f"unexpected POST {path}")

    def evaluate(self, tab_id: str, expression: str, timeout: int = 60):
        assert tab_id == "proxy-tab"
        assert expression == "document.body.innerText.trim()"
        return self.egress_values.pop(0) if self.egress_values else ""

    def close_tab(self, tab_id: str) -> None:
        self.closed_tabs.append(tab_id)


def test_proxy_open_uses_nested_proxy_and_proves_non_direct_browser_egress(monkeypatch) -> None:
    monkeypatch.setattr(toast.time, "sleep", lambda *_: None)
    client = ProxyOpenClient(["203.0.113.9\n"])

    tab_id = client.open_tab("https://example.test/order", 42.0, -83.0, "America/Detroit")

    assert tab_id == "proxy-tab"
    assert client.calls[0][0] == "/tabs"
    assert client.calls[0][1]["url"] == transport.EGRESS_URLS[0]
    assert client.calls[0][1]["proxy"] == {
        "host": "192.0.2.51", "port": 8080, "username": "user", "password": "secret",
    }
    assert client.calls[0][1]["geoMode"] == "proxy-locked"
    assert "geolocation" not in client.calls[0][1]
    assert client.calls[1] == (
        "/tabs/proxy-tab/navigate", {"url": "https://example.test/order"}, 90,
    )


def test_proxy_open_refuses_a_browser_using_the_direct_egress(monkeypatch) -> None:
    monkeypatch.setattr(toast.time, "sleep", lambda *_: None)
    client = ProxyOpenClient(["198.51.100.5\n"])

    with pytest.raises(toast.ProxyVerificationError, match="matches this process's direct egress"):
        client.open_tab("https://example.test/order", 42.0, -83.0, "America/Detroit")

    assert client.closed_tabs == ["proxy-tab"]
    assert not any(path.endswith("/navigate") for path, _, _ in client.calls)


def test_recovery_reopens_only_when_no_current_tab_and_verifies_the_target(monkeypatch) -> None:
    monkeypatch.setattr(toast.time, "sleep", lambda *_: None)

    class RecoveryClient:
        def __init__(self) -> None:
            self.opened: list[tuple] = []

        def current_tab(self):
            return None

        def open_tab(self, *args):
            self.opened.append(args)
            return "replacement"

        def wait(self, *args, **kwargs):
            pass

        def evaluate(self, tab_id, expression, **kwargs):
            assert tab_id == "replacement"
            if expression == toast.EXTRACT_MENU_JS:
                return [{'item_id': 'one'}]
            assert expression == toast.PAGE_IDENTITY_JS
            return {"url": "https://example.test/order?diningOption=takeout"}

        def close_tab(self, tab_id):
            raise AssertionError("matching recovered tab should remain open")

    client = RecoveryClient()
    recovered = toast.recover_tab(
        client, "https://example.test/order?diningOption=takeout", 42.0, -83.0, "America/Detroit",
    )

    assert recovered == "replacement"
    assert client.opened == [
        ("https://example.test/order?diningOption=takeout", 42.0, -83.0, "America/Detroit"),
    ]


def test_recovery_leaves_a_wrong_existing_tab_untouched() -> None:
    class WrongTabClient:
        def current_tab(self):
            return "other"

        def evaluate(self, tab_id, expression, **kwargs):
            assert expression == toast.PAGE_IDENTITY_JS
            return {"url": "https://other.example.test/order"}

        def open_tab(self, *args):
            raise AssertionError("wrong existing tab must not be replaced automatically")

    assert toast.recover_tab(
        WrongTabClient(), "https://example.test/order", 42.0, -83.0, "America/Detroit",
    ) is None


def test_verification_accepts_a_same_slug_branded_toast_redirect() -> None:
    class RedirectedToastClient:
        def __init__(self) -> None:
            self.expressions: list[str] = []

        def evaluate(self, tab_id, expression, **kwargs):
            self.expressions.append(expression)
            if expression == toast.PAGE_IDENTITY_JS:
                return {"url": "https://malekalkabob.com/order/malek-al-kabob-taylor-22371-goddard-rd?diningOption=takeout"}
            assert expression == toast.TOAST_ORDER_PAGE_SIGNATURE_JS
            return {
                "hasFulfillmentPanel": True,
                "hasItemCard": True,
                "hasToastAsset": True,
            }

    client = RedirectedToastClient()
    identity = toast.verify_tab_target(
        client,
        "malek-tab",
        "https://order.toasttab.com/online/malek-al-kabob-taylor-22371-goddard-rd?diningOption=takeout",
    )

    assert identity == {
        "status": "match",
        "url": "https://malekalkabob.com/order/malek-al-kabob-taylor-22371-goddard-rd?diningOption=takeout",
        "redirect": "verified_toast_branded_domain",
    }


def test_verification_rejects_a_same_slug_redirect_without_toast_structure() -> None:
    class LookalikeClient:
        def evaluate(self, tab_id, expression, **kwargs):
            if expression == toast.PAGE_IDENTITY_JS:
                return {"url": "https://example.test/order/malek-al-kabob-taylor-22371-goddard-rd"}
            assert expression == toast.TOAST_ORDER_PAGE_SIGNATURE_JS
            return {
                "hasFulfillmentPanel": True,
                "hasItemCard": False,
                "hasToastAsset": False,
            }

    identity = toast.verify_tab_target(
        LookalikeClient(),
        "lookalike-tab",
        "https://order.toasttab.com/online/malek-al-kabob-taylor-22371-goddard-rd",
    )

    assert identity["status"] == "mismatch"
    assert identity["reason"] == "same_slug_redirect_lacks_toast_order_page_signature"


def test_verification_rejects_a_branded_redirect_to_a_different_slug_without_dom_probe() -> None:
    class WrongRestaurantClient:
        def evaluate(self, tab_id, expression, **kwargs):
            assert expression == toast.PAGE_IDENTITY_JS
            return {"url": "https://malekalkabob.com/order/a-different-restaurant"}

    identity = toast.verify_tab_target(
        WrongRestaurantClient(),
        "wrong-tab",
        "https://order.toasttab.com/online/malek-al-kabob-taylor-22371-goddard-rd",
    )

    assert identity["status"] == "mismatch"
    assert identity["observed"].endswith("/a-different-restaurant")


def test_item_preparation_leaves_a_visible_card_in_place(monkeypatch) -> None:
    from test_toast_shared_interactions import DialogClient
    pauses: list[float] = []
    client = DialogClient()
    monkeypatch.setattr(toast.time, "sleep", pauses.append)
    assert toast.prepare_item_for_click(client, "tab", "item-a", "section-a") is True
    assert pauses == [] and client.events == []


def test_item_preparation_briefly_pauses_after_an_offscreen_scroll(monkeypatch) -> None:
    from test_toast_shared_interactions import DialogClient
    pauses: list[float] = []
    client = DialogClient()
    client.visible = False
    monkeypatch.setattr(toast.time, "sleep", pauses.append)
    assert toast.prepare_item_for_click(client, "tab", "item-a", "section-a") is True
    assert pauses == [0.3] and client.events == [('scroll', 800, 'down')]


def test_item_preparation_rejects_a_missing_card() -> None:
    from test_toast_shared_interactions import DialogClient
    client = DialogClient()
    client.mounted = False
    assert toast.prepare_item_for_click(client, "tab", "missing", "section-a") is False


def test_close_tab_uses_shared_official_service_cleanup_contract(monkeypatch) -> None:
    calls: list[tuple[str, dict, int]] = []

    class Response:
        def raise_for_status(self) -> None:
            pass

    def fake_delete(url: str, *, params: dict, timeout: int):
        calls.append((url, params, timeout))
        return Response()

    monkeypatch.setattr(toast.requests, "delete", fake_delete)
    toast.CamoufoxRestClient("http://fake-camofox", "toast-profile").close_tab("tab-1")

    assert calls == [("http://fake-camofox/tabs/tab-1", {"userId": "toast-profile"}, 30)]
