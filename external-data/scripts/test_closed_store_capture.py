"""Offline regression tests for 24/7 closed-store scraping on Grubhub and Uber Eats."""
from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

import grubhub_options_api as gh_api
import grubhub_order_mode as gh_modes
import menu_daypart_policy as policy
import orchestrate_grubhub_harvests as gh_fleet
import scrape_ubereats_menu as ue_scraper
import ubereats_capture as ue_cap
import ubereats_capture_control as ue_ctrl
import ubereats_harvest_state as ue_state
import ubereats_menu_navigation as ue_nav

ROOT = Path(__file__).resolve().parents[2]
GH_SCRIPT = ROOT / ".agents/skills/grubhub-menu-scraper-v2/scripts/scrape_grubhub_menu.py"
_spec = importlib.util.spec_from_file_location("grubhub_menu_closed_test", GH_SCRIPT)
gh = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gh)

UE_URL = "https://www.ubereats.com/store/corner-brunch-house/LMP164J7Vs-6159xqWZyUA"
UE_STORE_ID = ue_cap.store_id_from_url(UE_URL)
GH_URL = "https://www.grubhub.com/restaurant/eves-sushi/9472552"


@pytest.fixture
def gh_clock(monkeypatch):
    value = [0.0]
    monkeypatch.setattr(gh_modes.time, "monotonic", lambda: value[0])
    monkeypatch.setattr(gh_modes.time, "sleep", lambda seconds: value.__setitem__(0, value[0] + seconds))
    return value


@pytest.fixture
def ue_no_wait(monkeypatch):
    monkeypatch.setattr(ue_cap.time, "sleep", lambda _: None)


# ---------------------------------------------------------------------------
# 1. Grubhub closed-store Preorder mode selection
# ---------------------------------------------------------------------------

def test_grubhub_closed_store_applies_pickup_preorder(gh_clock):
    class ClosedGrubhubClient:
        def __init__(self):
            self.clicks = []
            self.dismissals = 0
            self.applied = False
            self.eval_count = 0
            self._grubhub_api_templates = {"9472552": "stale"}

        def dismiss_modal(self, tab):
            self.dismissals += 1
            return False

        def evaluate(self, tab, js):
            if js == "performance.now()":
                return gh_clock[0] * 1000
            assert js == gh_modes.ORDER_MODE_STATE_JS
            self.eval_count += 1
            if not self.applied:
                return {
                    "selected": "PICKUP",
                    "offered": ["DELIVERY", "PICKUP"],
                    "actionable": [],
                    "blocked": True,
                    "dialog_visible": True,
                    "order_mode_closed": ["PICKUP"],
                    "menu_unavailable_banner": True,
                    "menu_cards": 0,
                    "category_tabs": 0,
                    "schedule_apply_visible": True,
                    "schedule_apply_text": "pickup",
                    "schedule_apply_rect": [400, 520, 220, 44],
                    "restaurant_requests": 1,
                    "request_matches_restaurant": True,
                    "last_request_mode": "DELIVERY",
                }
            return {
                "selected": "PICKUP",
                "offered": ["DELIVERY", "PICKUP"],
                "actionable": ["PICKUP"],
                "blocked": False,
                "dialog_visible": False,
                "order_mode_closed": [],
                "menu_unavailable_banner": False,
                "menu_cards": 12,
                "category_tabs": 6,
                "schedule_apply_visible": False,
                "restaurant_requests": 2,
                "request_matches_restaurant": True,
                "last_request_mode": "PICKUP",
            }

        def click(self, tab, selector):
            self.clicks.append(selector)
            if selector == gh_modes.SCHEDULE_APPLY_SELECTOR:
                self.applied = True

    client = ClosedGrubhubClient()
    result = gh_modes.select_order_mode(client, "tab", "pickup", allow_closed_preorder=True)
    assert result["ui_verified"] is True
    assert result["selected_mode"] == "pickup"
    assert result["mode_evidence"] == "closed_store_preorder"
    assert result["closed_store_preorder"] is True
    assert client.clicks == [gh_modes.SCHEDULE_APPLY_SELECTOR]
    assert client._grubhub_order_mode == "pickup"
    assert client._grubhub_api_templates == {}


def test_grubhub_closed_store_switches_wrong_mode_delivery_preorder_to_pickup(gh_clock):
    class WrongModeScheduleClient:
        def __init__(self):
            self.step = "delivery_schedule"
            self.clicks = []

        def dismiss_modal(self, tab):
            return False

        def evaluate(self, tab, js):
            if js == "performance.now()":
                return gh_clock[0] * 1000
            base = {
                "selected": "DELIVERY" if self.step != "done" else "PICKUP",
                "offered": ["DELIVERY", "PICKUP"],
                "actionable": [] if self.step != "done" else ["PICKUP"],
                "blocked": self.step != "done",
                "dialog_visible": self.step != "done",
                "order_mode_closed": ["PICKUP"] if self.step != "done" else [],
                "menu_unavailable_banner": self.step != "done",
                "menu_cards": 0 if self.step != "done" else 8,
                "category_tabs": 0 if self.step != "done" else 4,
                "restaurant_requests": 1 if self.step != "done" else 2,
                "request_matches_restaurant": True,
                "last_request_mode": "DELIVERY" if self.step != "done" else "PICKUP",
            }
            if self.step == "delivery_schedule":
                base.update(schedule_apply_visible=True, schedule_apply_text="delivery", schedule_apply_rect=[10, 10, 100, 40])
            elif self.step == "settings_delivery":
                base.update(settings_whenfor_visible=True, settings_toggles=["PICKUP", "DELIVERY"], settings_selected="DELIVERY")
            elif self.step == "settings_pickup":
                base.update(settings_whenfor_visible=True, settings_toggles=["PICKUP", "DELIVERY"], settings_selected="PICKUP")
            elif self.step == "pickup_schedule":
                base.update(schedule_apply_visible=True, schedule_apply_text="pickup", schedule_apply_rect=[10, 10, 100, 40])
            elif self.step == "settings_update":
                base.update(settings_update_visible=True)
            return base

        def click(self, tab, selector):
            self.clicks.append(selector)
            transitions = {
                gh_modes.CLOSE_MODAL_SELECTOR: "settings_delivery",
                gh_modes.SETTINGS_TOGGLE_SELECTORS["PICKUP"]: "settings_pickup",
                gh_modes.SETTINGS_WHENFOR_SELECTOR: "pickup_schedule",
                gh_modes.SCHEDULE_APPLY_SELECTOR: "settings_update",
                gh_modes.SETTINGS_UPDATE_SELECTOR: "done",
            }
            assert selector in transitions, f"Unexpected click: {selector}"
            self.step = transitions[selector]

    client = WrongModeScheduleClient()
    result = gh_modes.select_order_mode(client, "tab", "pickup", allow_closed_preorder=True)
    assert result["closed_store_preorder"] is True
    assert client.clicks == [
        gh_modes.CLOSE_MODAL_SELECTOR,
        gh_modes.SETTINGS_TOGGLE_SELECTORS["PICKUP"],
        gh_modes.SETTINGS_WHENFOR_SELECTOR,
        gh_modes.SCHEDULE_APPLY_SELECTOR,
        gh_modes.SETTINGS_UPDATE_SELECTOR,
    ]


def test_grubhub_closed_store_clicks_schedule_button_when_modal_not_auto_open(gh_clock):
    class ScheduleButtonClient:
        def __init__(self):
            self.phase = "closed_page"
            self.clicks = []

        def dismiss_modal(self, tab):
            return False

        def evaluate(self, tab, js):
            if js == "performance.now()":
                return gh_clock[0] * 1000
            if self.phase == "closed_page":
                return {
                    "selected": "PICKUP",
                    "offered": ["DELIVERY", "PICKUP"],
                    "actionable": [],
                    "blocked": False,
                    "order_mode_closed": ["PICKUP"],
                    "menu_unavailable_banner": True,
                    "menu_cards": 0,
                    "category_tabs": 0,
                    "schedule_button_visible": True,
                    "restaurant_requests": 1,
                    "request_matches_restaurant": True,
                    "last_request_mode": "PICKUP",
                }
            if self.phase == "schedule_modal":
                return {
                    "selected": "PICKUP",
                    "offered": ["DELIVERY", "PICKUP"],
                    "actionable": [],
                    "blocked": True,
                    "order_mode_closed": ["PICKUP"],
                    "menu_unavailable_banner": True,
                    "menu_cards": 0,
                    "category_tabs": 0,
                    "schedule_apply_visible": True,
                    "schedule_apply_text": "pickup",
                    "schedule_apply_rect": [20, 20, 120, 40],
                    "restaurant_requests": 1,
                    "request_matches_restaurant": True,
                    "last_request_mode": "PICKUP",
                }
            return {
                "selected": "PICKUP",
                "offered": ["DELIVERY", "PICKUP"],
                "actionable": ["PICKUP"],
                "blocked": False,
                "order_mode_closed": [],
                "menu_unavailable_banner": False,
                "menu_cards": 10,
                "category_tabs": 5,
                "restaurant_requests": 2,
                "request_matches_restaurant": True,
                "last_request_mode": "PICKUP",
            }

        def click(self, tab, selector):
            self.clicks.append(selector)
            if selector == gh_modes.SCHEDULE_BUTTON_SELECTOR:
                self.phase = "schedule_modal"
            elif selector == gh_modes.SCHEDULE_APPLY_SELECTOR:
                self.phase = "done"

    client = ScheduleButtonClient()
    result = gh_modes.select_order_mode(client, "tab", "pickup", allow_closed_preorder=True)
    assert result["mode_evidence"] == "closed_store_preorder"
    assert client.clicks == [gh_modes.SCHEDULE_BUTTON_SELECTOR, gh_modes.SCHEDULE_APPLY_SELECTOR]


def test_grubhub_closed_store_still_refuses_delivery_only(gh_clock):
    client = Mock()
    client.evaluate.return_value = {
        "offered": [],
        "delivery_only": True,
        "schedule_apply_visible": True,
        "schedule_apply_text": "delivery",
        "last_request_mode": "DELIVERY",
    }
    with pytest.raises(gh_modes.PickupUnavailable):
        gh_modes.select_order_mode(client, "tab", "pickup", allow_closed_preorder=True)
    client.click.assert_not_called()


def test_grubhub_open_store_still_dismisses_stale_scheduler_modal(gh_clock):
    class OpenStoreClient:
        def __init__(self):
            self.dismissed = False
            self.clicks = []

        def dismiss_modal(self, tab):
            if not self.dismissed:
                self.dismissed = True
                return True
            return False

        def evaluate(self, tab, js):
            if js == "performance.now()":
                return gh_clock[0] * 1000
            return {
                "selected": "PICKUP",
                "offered": ["DELIVERY", "PICKUP"],
                "actionable": ["DELIVERY", "PICKUP"],
                "blocked": not self.dismissed,
                "order_mode_closed": [],
                "menu_unavailable_banner": False,
                "menu_cards": 18,
                "category_tabs": 7,
                "schedule_apply_visible": not self.dismissed,
                "schedule_apply_text": "pickup",
                "restaurant_requests": 1,
                "request_matches_restaurant": True,
                "last_request_mode": "PICKUP",
            }

        def click(self, tab, selector):
            self.clicks.append(selector)

    client = OpenStoreClient()
    result = gh_modes.select_order_mode(client, "tab", "pickup", allow_closed_preorder=True)
    assert result["mode_evidence"] == "native_radio"
    assert not result.get("closed_store_preorder")
    assert client.dismissed is True
    assert client.clicks == []


# ---------------------------------------------------------------------------
# 2. Grubhub 0-DOM-card closed full-catalog fallback & price/template checks
# ---------------------------------------------------------------------------

def test_grubhub_normalize_full_catalog_respects_order_mode_prices():
    payload = {
        "restaurant": {
            "menu_category_list": [{
                "id": "cat1",
                "name": "Lunch Specials",
                "available": False,
                "menu_item_list": [{
                    "id": 1001,
                    "name": "Chicken Hibachi",
                    "description": "Served with rice",
                    "available": False,
                    "price": {"amount": 1399, "styled_text": {"text": "$13.99"}},
                    "pickup_price": {"amount": 1199, "styled_text": {"text": "$11.99"}},
                    "delivery_price": {"amount": 1499, "styled_text": {"text": "$14.99"}},
                }],
            }],
        },
    }
    pickup = gh_api.normalize_full_catalog_payload(payload, "9472552", expected_mode="pickup")
    delivery = gh_api.normalize_full_catalog_payload(payload, "9472552", expected_mode="delivery")
    assert pickup["items"][0]["price"] == "$11.99"
    assert delivery["items"][0]["price"] == "$14.99"


def test_grubhub_fetch_expression_include_unavailable_falls_back_to_pre_since_restaurant_request():
    expr = gh_api.fetch_expression("555", templates={}, expected_mode="pickup", since=5000, include_unavailable=True)
    runner = r"""
      const fs = require('fs'), vm = require('vm');
      const expr = fs.readFileSync(0, 'utf8');
      const fetched = [];
      const entries = [
        {name: 'https://api-gtm.grubhub.com/restaurants/9472552?version=4&locationMode=DELIVERY&isFutureOrder=true', startTime: 6000},
        {name: 'https://api-gtm.grubhub.com/restaurants/9472552?version=4&locationMode=PICKUP&orderType=standard&time=123', startTime: 1200},
      ];
      const ctx = {
        URL, RegExp, AbortController, setTimeout, clearTimeout,
        location: {hostname: 'www.grubhub.com', pathname: '/restaurant/eves-sushi/9472552'},
        performance: {getEntriesByType: () => entries},
        fetch: async (url) => {
          fetched.push(url);
          return {ok: true, status: 200, text: async () => '{"id":555}'};
        },
      };
      vm.runInNewContext(expr, ctx).then(r => process.stdout.write(JSON.stringify({result: r, fetched})));
    """
    out = json.loads(subprocess.check_output(["node", "-e", runner], input=expr, text=True, timeout=10))
    assert out["result"]["status"] == 200
    assert out["result"]["request_context"]["locationMode"] == "PICKUP"
    assert out["result"]["request_context"]["hideUnavailableMenuItems"] == "false"
    assert "locationMode=PICKUP" in out["fetched"][0]
    assert "menu_items/555" in out["fetched"][0]
    assert "isFutureOrder" not in out["fetched"][0]


def test_grubhub_closed_store_zero_dom_cards_recovers_via_full_catalog_and_passes_harvest_metrics(tmp_path, monkeypatch):
    class ClosedZeroCardClient:
        proxy = {"host": "proxy.test", "port": 8000, "username": "fixture", "password": "fixture"}

        def __init__(self, *args):
            self._grubhub_order_mode = "pickup"

        def health(self):
            return True

        def open_tab(self, *args):
            return "tab"

        def wait(self, *args, **kwargs):
            pass

        def dismiss_modal(self, *args):
            return False

        def screenshot(self, *args):
            return None

        def close_tab(self, *args):
            pass

        def close_session(self):
            pass

        def scroll(self, *args, **kwargs):
            pass

        def evaluate(self, tab, js):
            if js == gh.CATEGORY_TABS_JS:
                return []
            if js == gh.SCROLL_STATE_JS:
                return {"y": 0, "height": 900, "total": 900}
            if js == gh.EXTRACT_JS:
                return []
            if js == '!!document.querySelector(\'[data-testid="emi-container"]\')':
                return False
            raise AssertionError(f"Unexpected JS: {js[:80]}")

    monkeypatch.setattr(gh, "CamoufoxRestClient", ClosedZeroCardClient)
    monkeypatch.setattr(gh, "ROOT", tmp_path)
    monkeypatch.setattr(gh.time, "sleep", lambda _: None)
    def select_for_branch(client, tab, mode, allow_closed_preorder=False, expected_restaurant_id=None):
        assert allow_closed_preorder
        assert expected_restaurant_id == gh.restaurant_identity(GH_URL)
        return {
            "selected_mode": mode,
            "ui_verified": True,
            "last_restaurant_request_mode": mode.upper(),
            "mode_evidence": "native_radio",
        }

    monkeypatch.setattr(gh, "select_order_mode", select_for_branch)
    monkeypatch.setattr(
        gh,
        "fetch_full_catalog",
        lambda client, tab, rest_id, expected_mode=None: {
            "available": True,
            "restaurant_id": rest_id,
            "url": f"https://api-gtm.grubhub.com/restaurants/{rest_id}?version=4&locationMode=PICKUP&hideUnavailableMenuItems=false",
            "categories": [{"id": "lunch", "name": "Lunch Specials", "available": False, "item_count": 2}],
            "items": [
                {"id": "101", "name": "Chicken Hibachi", "description": "", "price": "$11.99", "category_id": "lunch", "category_name": "Lunch Specials", "button_text": "", "available": False, "category_available": False},
                {"id": "102", "name": "California Roll", "description": "", "price": "$6.99", "category_id": "lunch", "category_name": "Lunch Specials", "button_text": "", "available": False, "category_available": False},
            ],
        },
    )

    seen_flags = []

    def fake_capture_options(client, tab, item, raw_dir=None, expected_mode=None):
        seen_flags.append(bool(item.get("daypart_unavailable_now")))
        p = Path(raw_dir) / f"{item['id']}-api.json"
        body = json.dumps({"id": item["id"]})
        p.write_text(body)
        return {
            "status": "captured",
            "method": "menu_item_api",
            "scope": "all_returned_configurations",
            "option_tree_complete": True,
            "option_groups": [{"group": "Side", "options": []}],
            "request_context": {"locationMode": "PICKUP", "hideUnavailableMenuItems": "false"},
            "raw_artifact": {"path": str(p), "sha256": hashlib.sha256(body.encode()).hexdigest()},
        }

    monkeypatch.setattr(gh, "capture_options", fake_capture_options)

    out_base = tmp_path / "external-data/menu-scraping/eves_sushi"
    args = argparse.Namespace(
        url=GH_URL,
        sources_file=None,
        restaurant_slug="eves_sushi",
        restaurant_name="Eve's Sushi",
        latitude=42.2,
        longitude=-83.3,
        timezone="America/Detroit",
        address="",
        server="http://service",
        user="test",
        max_stalls=1,
        max_scrolls=5,
        no_options=False,
        max_option_items=0,
        no_resume=False,
        output_dir=out_base,
        order_mode="pickup",
        pacing="fast",
        run_id="closed-gh-test",
        incremental_target_fraction=1.0,
        include_unavailable_dayparts=True,
        allow_closed_preorder=True,
    )
    gh.scrape(args)

    assert seen_flags == [True, True]
    menu_file = out_base / "pickup/menus/grubhub-menu-eves_sushi.json"
    menu = json.loads(menu_file.read_text())
    assert menu["extraction_notes"]["complete"] is True
    assert menu["extraction_notes"]["full_catalog_closed_fallback"] is True
    assert menu["daypart_coverage"]["all_slices_complete"] is True
    assert menu["daypart_coverage"]["slices"][0]["slice_id"] == "full_catalog"

    target = gh_fleet.GrubhubTarget("Eve's Sushi", "Brownstown", "eves_sushi", GH_URL, 42.2, -83.3)
    metrics = gh_fleet.harvest_metrics(out_base / "pickup/menus/raw/grubhub-harvest-state.json", target, "pickup")
    assert metrics["artifact_complete"] is True
    assert metrics["successful"] == 2


def test_grubhub_full_catalog_supplement_dedups_mismatched_category_ids_and_prices(tmp_path, monkeypatch):
    """DOM 64-bit category IDs + '$7.95+' prices must not duplicate 32-bit API category IDs + '$7.95'."""
    monkeypatch.setattr(gh, "ROOT", tmp_path)
    monkeypatch.setattr(gh.time, "sleep", lambda _: None)
    monkeypatch.setattr(gh, "select_order_mode", lambda *a, **k: {"selected_mode": "pickup", "ui_verified": True})

    class FakeClient:
        proxy = {"host": "proxy.test", "port": 8080, "username": "u", "password": "p"}
        def __init__(self, *a, **k): pass
        def health(self): return True
        def screenshot(self, *a, **k): return None
        def open_tab(self, *a, **k): return "tab-1"
        def close_tab(self, *a, **k): pass
        def close_session(self): pass
        def wait(self, *a, **k): pass
        def dismiss_modal(self, *a, **k): return False
        def scroll(self, *a, **k): pass
        def evaluate(self, tab, js):
            if js == gh.CATEGORY_TABS_JS:
                return ["Appetizers"]
            if js == gh.SCROLL_STATE_JS:
                return {"y": 0, "height": 800, "total": 800, "max_y": 0, "body_overflow": "visible", "dialogs": 0}
            if js == gh.EXTRACT_JS:
                return [{"id": "101", "name": "Spring Roll", "description": "", "price": "$7.95+", "category_id": "19800763662", "category_name": "Appetizers", "button_text": "Spring Roll $7.95+"}]
            return None

    monkeypatch.setattr(gh, "CamoufoxRestClient", FakeClient)
    monkeypatch.setattr(
        gh,
        "fetch_full_catalog",
        lambda client, tab, rest_id, expected_mode=None: {
            "available": True,
            "restaurant_id": rest_id,
            "url": f"https://api-gtm.grubhub.com/restaurants/{rest_id}?version=4&locationMode=PICKUP&hideUnavailableMenuItems=false",
            "categories": [
                {"id": "-1674072820", "name": "Appetizers", "available": True, "item_count": 2},
                {"id": "-1674072819", "name": "Lunch Specials", "available": False, "item_count": 1},
            ],
            "items": [
                # Duplicate of DOM item 101 with 32-bit API category_id and non-'+' price:
                {"id": "101", "name": "Spring Roll", "description": "", "price": "$7.95", "category_id": "-1674072820", "category_name": "Appetizers", "button_text": "", "available": True, "category_available": True},
                # Missing item in existing DOM section (should align to DOM category_id):
                {"id": "102", "name": "Crab Rangoon", "description": "", "price": "$8.50", "category_id": "-1674072820", "category_name": "Appetizers", "button_text": "", "available": True, "category_available": True},
                # Hidden daypart section (should be added as new section):
                {"id": "103", "name": "Pad Thai Lunch", "description": "", "price": "$11.95", "category_id": "-1674072819", "category_name": "Lunch Specials", "button_text": "", "available": False, "category_available": False},
            ],
        },
    )
    def fake_capture_options(client, tab, item, raw_dir=None, expected_mode=None):
        p = Path(raw_dir) / f"{item['id']}-api.json"
        body = json.dumps({"id": item["id"]})
        p.write_text(body)
        return {
            "status": "confirmed_optionless",
            "method": "menu_item_api",
            "scope": "all_returned_configurations",
            "option_tree_complete": True,
            "option_groups": [],
            "request_context": {"locationMode": "PICKUP"},
            "raw_artifact": {"path": str(p), "sha256": hashlib.sha256(body.encode()).hexdigest()},
        }
    monkeypatch.setattr(gh, "capture_options", fake_capture_options)

    out_base = tmp_path / "external-data/menu-scraping/spicy_bangkok"
    args = argparse.Namespace(
        url=GH_URL, sources_file=None, restaurant_slug="spicy_bangkok", restaurant_name="Spicy Bangkok",
        latitude=42.2, longitude=-83.3, timezone="America/Detroit", address="",
        server="http://service", user="test", max_stalls=1, max_scrolls=5,
        no_options=False, max_option_items=0, no_resume=False, output_dir=out_base,
        order_mode="pickup", pacing="fast", run_id="dedup-test",
        incremental_target_fraction=1.0, include_unavailable_dayparts=True, allow_closed_preorder=True,
    )
    gh.scrape(args)
    menu = json.loads((out_base / "pickup/menus/grubhub-menu-spicy_bangkok.json").read_text())
    secs = menu["menu"]["sections"]
    assert [(s["name"], len(s["items"])) for s in secs] == [("Appetizers", 2), ("Lunch Specials", 1)]
    assert secs[0]["platform_section_id"] == "19800763662"
    assert [it["platform_item_id"] for it in secs[0]["items"]] == ["101", "102"]


# ---------------------------------------------------------------------------
# 3. Uber Eats schedule helpers & closed-store safety gate
# ---------------------------------------------------------------------------

def test_ubereats_is_within_hours_and_next_open_window():
    hours = [
        {"dayRange": "Tuesday - Sunday", "sectionHours": [{"sectionTitle": "Menu", "startTime": 450, "endTime": 870}]},
    ]
    # Monday 8:30 PM EST (closed; store closed Mondays and after 2:30 PM)
    mon_night = datetime(2026, 12, 21, 20, 30, tzinfo=ZoneInfo("America/Detroit"))
    assert policy.is_ubereats_within_hours(hours, reference_now=mon_night, timezone_name="America/Detroit") is False
    slot = policy.ubereats_next_open_window(hours, reference_now=mon_night, timezone_name="America/Detroit")
    assert slot is not None
    assert slot["date"] == "2026-12-22"
    assert slot["weekday"] == "Tuesday"
    assert slot["start_min"] == 480
    assert slot["end_min"] == 510
    assert slot["menu_title"] == "Menu"

    # Tuesday 10:00 AM EST (open)
    tue_morning = datetime(2026, 12, 22, 10, 0, tzinfo=ZoneInfo("America/Detroit"))
    assert policy.is_ubereats_within_hours(hours, reference_now=tue_morning, timezone_name="America/Detroit") is True

    # Tuesday 6:00 AM EST (closed before opening -> picks Tuesday same-day slot!)
    tue_early = datetime(2026, 12, 22, 6, 0, tzinfo=ZoneInfo("America/Detroit"))
    assert policy.is_ubereats_within_hours(hours, reference_now=tue_early, timezone_name="America/Detroit") is False
    same_day = policy.ubereats_next_open_window(hours, reference_now=tue_early, timezone_name="America/Detroit")
    assert same_day["date"] == "2026-12-22"
    assert same_day["start_min"] == 480

    # Overnight hours (11:00 AM - 2:00 AM -> endTime = 1560)
    late_hours = [{"dayRange": "Daily", "sectionHours": [{"sectionTitle": "Full", "startTime": 660, "endTime": 1560}]}]
    after_midnight = datetime(2026, 12, 22, 1, 15, tzinfo=ZoneInfo("America/Detroit"))
    assert policy.is_ubereats_within_hours(late_hours, reference_now=after_midnight, timezone_name="America/Detroit") is True


def test_ubereats_is_closed_outside_hours_blocks_pickup_unavailable_and_temporarily_closed():
    mon_night = datetime(2026, 12, 21, 20, 30, tzinfo=ZoneInfo("America/Detroit"))
    tue_noon = datetime(2026, 12, 22, 12, 0, tzinfo=ZoneInfo("America/Detroit"))
    hours = [{"dayRange": "Tuesday - Sunday", "sectionHours": [{"sectionTitle": "Menu", "startTime": 450, "endTime": 870}]}]
    meta_json = json.dumps({"openingHoursSpecification": [
        {"dayOfWeek": ["Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"], "opens": "07:30", "closes": "14:30"}
    ]})

    # 1. Pickup unavailable -> MUST return False even when closed!
    ok, reason = ue_cap.is_closed_outside_hours(
        {"closedMessage": "Pickup unavailable", "isOpen": False, "hours": hours, "metaJson": meta_json},
        "pickup", mon_night,
    )
    assert (ok, reason) == (False, "pickup_unavailable")

    # 2. Paused ("Not accepting orders") DURING open hours -> temporarily_closed -> MUST return False!
    ok, reason = ue_cap.is_closed_outside_hours(
        {"closedMessage": "Not accepting orders", "isOpen": False, "hours": hours, "metaJson": meta_json},
        "pickup", tue_noon,
    )
    assert (ok, reason) == (False, "temporarily_closed")

    # 3. Within open hours with no notice -> MUST return False!
    ok, reason = ue_cap.is_closed_outside_hours(
        {"closedMessage": "", "isOpen": True, "hours": hours, "metaJson": meta_json},
        "pickup", tue_noon,
    )
    assert (ok, reason) == (False, "within_listed_hours")

    # 4. Closed outside hours ("Opens at 7:30 AM") -> True!
    ok, reason = ue_cap.is_closed_outside_hours(
        {"closedMessage": "Opens at 7:30 AM", "isOpen": False, "hours": hours, "metaJson": meta_json},
        "pickup", mon_night,
    )
    assert (ok, reason) == (True, "outside_store_hours")

    # 5. "Not accepting orders" OUTSIDE posted hours -> True!
    ok, reason = ue_cap.is_closed_outside_hours(
        {"closedMessage": "Not accepting orders", "isOpen": False, "hours": hours, "metaJson": meta_json},
        "pickup", mon_night,
    )
    assert (ok, reason) == (True, "outside_store_hours")


# ---------------------------------------------------------------------------
# 4. Uber Eats end-to-end closed-store scheduled fallback + harvest_metrics
# ---------------------------------------------------------------------------

def _ue_store_payload(*, is_open=True, closed_msg="", with_items=True, hours=None, mode="PICKUP", req_time=None):
    hours = hours if hours is not None else [
        {"dayRange": "Tuesday - Sunday", "sectionHours": [{"sectionTitle": "Menu", "startTime": 450, "endTime": 870}]}
    ]
    req_time = req_time or {"asap": True}
    items = [
        {
            "uuid": "item-1",
            "title": "Saganaki",
            "price": 1200,
            "hasCustomizations": False,
            "sectionUuid": "menu-1",
            "subsectionUuid": "sub-1",
            "isAvailable": True,
            "isSoldOut": False,
        }
    ] if with_items else []
    sec_payload = {
        "catalogSectionUUID": "sub-1",
        "payload": {
            "type": "standardItemsPayload",
            "standardItemsPayload": {
                "title": {"text": "Appetizers"},
                "sectionUUID": "menu-1",
                "paginationEnabled": False,
                "catalogItems": items,
            },
        },
    }
    data = {
        "uuid": UE_STORE_ID,
        "title": "The Corner Brunch House",
        "currencyCode": "USD",
        "isOpen": is_open,
        "closedMessage": closed_msg,
        "hours": hours,
        "sections": [{"uuid": "menu-1", "title": "Menu", "subsectionUuids": ["sub-1"]}] if with_items else [],
        "catalogSectionsMap": {"menu-1": [sec_payload]} if with_items else {},
        "shouldRenderAllItems": True,
        "catalogSectionPagingInfo": {},
    }
    req_body = {"storeUuid": UE_STORE_ID, "diningMode": mode, "time": copy.deepcopy(req_time), "cbType": "EATER_ENDORSED"}
    query = {"queryKey": ["getStoreV1", req_body, {"diningMode": mode, "deliveryTime": copy.deepcopy(req_time)}], "data": data}
    return query, data


def _build_ue_args(tmp_path, *, allow_closed_scheduled=True):
    return argparse.Namespace(
        server="http://service",
        user="test",
        url=UE_URL,
        latitude=42.2,
        longitude=-83.3,
        timezone="America/Detroit",
        order_mode="pickup",
        max_scrolls=10,
        max_option_items=0,
        no_options=False,
        jsonld_output=tmp_path / "jsonld.json",
        ratings_output=tmp_path / "ratings.json",
        menu_output=tmp_path / "menu.json",
        evidence_dir=tmp_path / "evidence",
        allow_closed_scheduled=allow_closed_scheduled,
        capture_scheduled_dayparts=False,
        pacing="fast",
    )


def test_ubereats_closed_store_mode_failure_falls_back_to_scheduled_slot_and_passes_harvest_metrics(
    tmp_path, monkeypatch, ue_no_wait
):
    fixed_now = datetime(2026, 12, 21, 20, 30, tzinfo=ZoneInfo("America/Detroit"))

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return fixed_now.replace(tzinfo=None)
            return fixed_now.astimezone(tz)

    monkeypatch.setattr(ue_scraper, "datetime", FixedDatetime)

    closed_query, _ = _ue_store_payload(is_open=False, closed_msg="Opens at 7:30 AM", with_items=False, mode="DELIVERY")
    sched_time = {"scheduled": True, "date": "2026-12-22", "startTime": 480, "endTime": 510}
    open_query, open_data = _ue_store_payload(is_open=True, closed_msg="", with_items=True, mode="PICKUP", req_time=sched_time)

    nav_urls = []
    client = Mock()
    client.health.return_value = True
    client.proxy = {"host": "proxy.test", "port": 8000, "username": "fixture", "password": "fixture"}
    client.route_verified = True
    client.open_tab.return_value = "tab"
    client.screenshot.return_value = b"png"

    def post(path, body, timeout=90):
        if path.endswith("/navigate"):
            nav_urls.append(body["url"])
        return {}

    client._post.side_effect = post
    step = [0]
    client.scroll.side_effect = lambda *a: step.__setitem__(0, step[0] + 1)

    def evaluate(tab, js):
        if js == ue_scraper.COOKIE_NOTICE_STATE_JS:
            return {"present": False}
        if js == ue_scraper.MODAL_STATE_JS:
            return None
        if js == ue_cap.MODE_STATE_JS:
            if not nav_urls:
                return {"url": UE_URL, "selected": ["DELIVERY"], "offered": ["DELIVERY"], "ordering_banner": None}
            return {"url": nav_urls[-1], "selected": ["PICKUP"], "offered": ["DELIVERY", "PICKUP"], "ordering_banner": None}
        if js == ue_cap.BOOTSTRAP_JS:
            return [closed_query] if not nav_urls else [open_query]
        if js == ue_scraper.SCROLL_STATE_JS:
            return {"y": min(step[0] * 100, 300), "height": 100, "total": 400, "count": 1}
        if js == ue_scraper.EXTRACT_RATINGS_JS:
            return [{"item_id": "item-1", "section_name": "Appetizers", "name": "Saganaki"}]
        if js == ue_scraper.JSONLD_JS:
            return []
        if js == "document.body.innerText":
            return "Saganaki"
        return {"url": nav_urls[-1] if nav_urls else UE_URL, "title": "The Corner Brunch House"}

    client.evaluate.side_effect = evaluate
    monkeypatch.setattr(ue_scraper, "CamoufoxRestClient", lambda *a: client)
    monkeypatch.setattr(
        ue_cap,
        "verified_context",
        Mock(side_effect=ue_cap.ModeSelectionFailed("Uber Eats order mode did not settle to pickup")),
    )

    def fake_post_read(c, tab, endpoint, body):
        if endpoint == "getStoreV1":
            if body.get("time") == sched_time:
                return {"endpoint": "getStoreV1", "request_body": copy.deepcopy(body),
                        "response": {"http_status": 200, "body": {"status": "success", "data": copy.deepcopy(open_data)}}}
            return {"endpoint": "getStoreV1", "request_body": copy.deepcopy(body),
                    "response": {"http_status": 200, "body": {"status": "success", "data": copy.deepcopy(closed_query["data"])}}}
        assert endpoint == "getMenuItemV1"
        assert body["diningMode"] == "PICKUP"
        assert body["time"] == sched_time
        return {
            "endpoint": "getMenuItemV1",
            "request_body": copy.deepcopy(body),
            "response": {
                "http_status": 200,
                "body": {
                    "status": "success",
                    "data": {
                        "uuid": "item-1",
                        "sectionUuid": "menu-1",
                        "subsectionUuid": "sub-1",
                        "price": 1200,
                        "customizationsList": [],
                        "hasCustomizations": False,
                    },
                },
            },
        }

    monkeypatch.setattr(ue_cap, "post_read", fake_post_read)

    args = _build_ue_args(tmp_path, allow_closed_scheduled=True)
    ue_scraper.scrape(args)

    assert len(nav_urls) == 1
    assert "diningMode=PICKUP" in nav_urls[0]
    assert "d=2026-12-22" in nav_urls[0]
    assert "st=480" in nav_urls[0]
    assert "et=510" in nav_urls[0]

    published = json.loads((tmp_path / "pickup/menu.json").read_text())
    assert published["extraction_notes"]["complete"] is True
    assert published["extraction_notes"]["closed_store_scheduled_fallback"]["date"] == "2026-12-22"
    assert published["daypart_coverage"]["all_slices_complete"] is True
    assert published["daypart_coverage"]["slices"][0]["slice_id"] == "window:2026-12-22_480"

    metrics = ue_state.harvest_metrics(tmp_path / "pickup/ubereats-harvest-state.json", mode="pickup")
    assert metrics["artifact_complete"] is True
    assert metrics["successful"] == 1


def test_ubereats_closed_store_empty_asap_inventory_falls_back_to_scheduled_slot(tmp_path, monkeypatch, ue_no_wait):
    fixed_now = datetime(2026, 12, 21, 20, 30, tzinfo=ZoneInfo("America/Detroit"))

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now.replace(tzinfo=None) if tz is None else fixed_now.astimezone(tz)

    monkeypatch.setattr(ue_scraper, "datetime", FixedDatetime)

    closed_query, closed_data = _ue_store_payload(is_open=False, closed_msg="Opens at 7:30 AM", with_items=False, mode="PICKUP")
    asap_ctx = ue_cap.bootstrap_context([closed_query], UE_STORE_ID, "pickup")
    asap_raw = {"endpoint": "getStoreV1", "request_body": copy.deepcopy(asap_ctx["request_body"]),
                "response": {"http_status": 200, "body": {"status": "success", "data": closed_data}}}

    sched_time = {"scheduled": True, "date": "2026-12-22", "startTime": 480, "endTime": 510}
    open_query, open_data = _ue_store_payload(is_open=True, closed_msg="", with_items=True, mode="PICKUP", req_time=sched_time)
    sched_ctx = {
        "order_mode": "pickup",
        "store_uuid": UE_STORE_ID,
        "request_body": copy.deepcopy(open_query["queryKey"][1]),
        "query_key": copy.deepcopy(open_query["queryKey"]),
        "verification_basis": "closed_store_scheduled_fallback",
        "scheduled_fallback": {"date": "2026-12-22", "start_min": 480, "end_min": 510, "menu_title": "Menu"},
        "scheduled_url": UE_URL + "?diningMode=PICKUP&d=2026-12-22&st=480&et=510&ps=1",
    }
    sched_raw = {"endpoint": "getStoreV1", "request_body": copy.deepcopy(sched_ctx["request_body"]),
                 "response": {"http_status": 200, "body": {"status": "success", "data": open_data}}}

    client = Mock()
    client.health.return_value = True
    client.proxy = {"host": "proxy.test", "port": 8000, "username": "fixture", "password": "fixture"}
    client.route_verified = True
    client.open_tab.return_value = "tab"
    client.screenshot.return_value = b"png"
    step = [0]
    client.scroll.side_effect = lambda *a: step.__setitem__(0, step[0] + 1)

    def evaluate(tab, js):
        if js == ue_scraper.COOKIE_NOTICE_STATE_JS:
            return {"present": False}
        if js == ue_scraper.MODAL_STATE_JS:
            return None
        if js == ue_scraper.SCROLL_STATE_JS:
            return {"y": min(step[0] * 100, 300), "height": 100, "total": 400, "count": 1}
        if js == ue_scraper.EXTRACT_RATINGS_JS:
            return [{"item_id": "item-1", "section_name": "Appetizers", "name": "Saganaki"}]
        if js == ue_scraper.JSONLD_JS:
            return []
        if js == "document.body.innerText":
            return "Saganaki"
        return {"url": UE_URL, "title": "The Corner Brunch House"}

    client.evaluate.side_effect = evaluate
    monkeypatch.setattr(ue_scraper, "CamoufoxRestClient", lambda *a: client)
    monkeypatch.setattr(ue_cap, "verified_context", lambda *a: (asap_ctx, copy.deepcopy(asap_raw)))
    monkeypatch.setattr(ue_cap, "scheduled_closed_fallback", lambda *a, **kw: (sched_ctx, copy.deepcopy(sched_raw)))
    monkeypatch.setattr(ue_cap, "read_store", lambda *a: copy.deepcopy(sched_raw))
    monkeypatch.setattr(
        ue_cap,
        "capture_options",
        lambda c, tab, ctx, item, allowed: (
            {
                "endpoint": "getMenuItemV1",
                "request_body": {
                    "storeUuid": ctx["store_uuid"],
                    "sectionUuid": item["section_uuid"],
                    "subsectionUuid": item["subsection_uuid"],
                    "menuItemUuid": item["platform_item_id"],
                    "diningMode": "PICKUP",
                    "time": ctx["request_body"]["time"],
                },
                "response": {
                    "http_status": 200,
                    "body": {
                        "status": "success",
                        "data": {
                            "uuid": item["platform_item_id"],
                            "sectionUuid": item["section_uuid"],
                            "subsectionUuid": item["subsection_uuid"],
                            "price": 1200,
                            "customizationsList": [],
                            "hasCustomizations": False,
                        },
                    },
                },
            },
            [],
        ),
    )

    ue_scraper.scrape(_build_ue_args(tmp_path, allow_closed_scheduled=True))
    published = json.loads((tmp_path / "pickup/menu.json").read_text())
    assert published["extraction_notes"]["complete"] is True
    assert published["extraction_notes"]["closed_store_scheduled_fallback"]["date"] == "2026-12-22"


@pytest.mark.parametrize(
    "notice",
    [
        {"availability": "pickup_unavailable", "banner": "Pickup unavailable", "order_mode": "pickup"},
        {
            "availability": "not_accepting_orders",
            "banner": "Not accepting orders",
            "order_mode": "pickup",
            "operating_status": "temporarily_closed",
            "hours_observation": {"status": "within_listed_hours", "conflict": True},
        },
    ],
)
def test_ubereats_closed_fallback_never_overrides_pickup_unavailable_or_temporarily_closed(
    tmp_path, monkeypatch, notice, ue_no_wait
):
    client = Mock()
    client.health.return_value = True
    client.proxy = {"host": "proxy.test", "port": 8000, "username": "fixture", "password": "fixture"}
    client.route_verified = True
    client.open_tab.return_value = "tab"
    client.screenshot.return_value = b"png"
    client.evaluate.return_value = {"url": UE_URL, "title": "Test"}
    monkeypatch.setattr(ue_scraper, "CamoufoxRestClient", lambda *a: client)
    monkeypatch.setattr(ue_cap, "verified_context", Mock(side_effect=ue_cap.ModeSelectionFailed("stuck")))
    monkeypatch.setattr(ue_cap, "failed_mode_notice", lambda *a: notice)
    fallback_spy = Mock()
    monkeypatch.setattr(ue_cap, "scheduled_closed_fallback", fallback_spy)

    with pytest.raises(ue_cap.InteractionError, match=notice["banner"]):
        ue_scraper.scrape(_build_ue_args(tmp_path, allow_closed_scheduled=True))
    fallback_spy.assert_not_called()
    notes = json.loads((tmp_path / "evidence/pickup/notes.json").read_text())
    assert notes["status"] == "ordering_unavailable"


def test_ubereats_validate_menu_link_accepts_matching_scheduled_params_and_rejects_tampered():
    menu_id = "11111111-1111-1111-1111-111111111111"
    sched_page = f"{UE_URL}?diningMode=PICKUP&d=2026-12-22&st=480&et=510&ps=1"
    good_link = f"{UE_URL}/{menu_id}?diningMode=PICKUP&d=2026-12-22&st=480&et=510&ps=1"
    ue_nav.validate_menu_link(sched_page, good_link, UE_STORE_ID, menu_id)

    bad_time_link = f"{UE_URL}/{menu_id}?diningMode=PICKUP&d=2026-12-23&st=480&et=510&ps=1"
    with pytest.raises(ValueError, match="Unexpected Uber Eats menu link"):
        ue_nav.validate_menu_link(sched_page, bad_time_link, UE_STORE_ID, menu_id)

    bad_extra_param = f"{UE_URL}/{menu_id}?diningMode=PICKUP&foo=bar"
    with pytest.raises(ValueError, match="Unexpected Uber Eats menu link"):
        ue_nav.validate_menu_link(sched_page, bad_extra_param, UE_STORE_ID, menu_id)


def test_ubereats_recover_detail_context_restores_scheduled_fallback_url(monkeypatch):
    sched_time = {"scheduled": True, "date": "2026-12-22", "startTime": 480, "endTime": 510}
    open_query, open_data = _ue_store_payload(is_open=True, closed_msg="", with_items=True, mode="PICKUP", req_time=sched_time)
    sched_url = f"{UE_URL}?diningMode=PICKUP&d=2026-12-22&st=480&et=510&ps=1"
    ctx = {
        "order_mode": "pickup",
        "store_uuid": UE_STORE_ID,
        "request_body": copy.deepcopy(open_query["queryKey"][1]),
        "query_key": copy.deepcopy(open_query["queryKey"]),
        "verification_basis": "closed_store_scheduled_fallback",
        "scheduled_url": sched_url,
    }
    sections, _ = ue_cap.inventory(open_data, "pickup")
    raw = {"endpoint": "getStoreV1", "request_body": copy.deepcopy(ctx["request_body"]),
           "response": {"http_status": 200, "body": {"status": "success", "data": open_data}}}

    client = Mock()
    client.proxy = {"host": "proxy.test"}
    client.route_verified = True
    client.current_tab.return_value = None
    client.open_tab.return_value = "new-tab"
    client.evaluate.return_value = sched_url

    select_spy = Mock(return_value={"selected": ["PICKUP"]})
    read_spy = Mock(return_value=raw)
    monkeypatch.setattr(ue_cap, "select_mode", select_spy)
    monkeypatch.setattr(ue_cap, "read_store", read_spy)

    restored_tab, restored_store = ue_ctrl.recover_detail_context(
        client, "old-tab", UE_URL, "pickup", 42.2, -83.3, "America/Detroit", ctx, sections, Mock()
    )
    assert restored_tab == "new-tab"
    client.open_tab.assert_called_once_with(sched_url, 42.2, -83.3, "America/Detroit")
    select_spy.assert_called_once()
    read_spy.assert_called_once_with(client, "new-tab", ctx)
