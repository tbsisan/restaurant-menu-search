"""Offline unit & end-to-end tests for Toast dayparting, schedule parsing, and lossless slice merging."""
from __future__ import annotations

import argparse
import copy
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from menu_capture_storage import atomic_json, read_artifact
from menu_daypart_merge import ledger_path, read_ledger
from menu_daypart_policy import DaypartAssessment, RecheckPolicy, format_utc
from menu_matcher.adapters import load_menu
from menu_options_storage import expand_toast_document
import orchestrate_toast_harvests as orchestrator
import scrape_toast_menu as toast
import toast_daypart as tdp
import toast_discovery as discovery
import toast_harvest_state as harvest_state
import toast_options_api as api
from toast_test_support import inventory_snapshot

API_URL = "https://malekalkabob.com/order/malek-al-kabob-taylor-22371-goddard-rd?diningOption=takeout"
RESTAURANT_GUID = "d06ca961-92ba-4e3a-bfee-838d209f22ad"
HOT_BREAD_ID = "5a10be8b-653c-4e16-b66e-692f45e1261e"
HOT_BREAD_GROUP = "079ecee9-d478-4eaf-a3e1-d675a9981c20"
SHAWARMA_ID = "d69923d0-a796-4e22-bb85-e98f7e93408e"
SHAWARMA_GROUP = "84892032-433c-4c70-9497-751a133d3065"
BUTTER_CHICKEN_ID = "0c62d18c-75f5-47b2-b965-711a2e58a9f9"
BUTTER_CHICKEN_GROUP = "42a83f62-e8c5-4585-ae5e-33f31a078409"
MOD_GROUP_ID = "aaaa1111-2222-4333-8444-555566667777"
MOD_OPT_1 = "bbbb1111-2222-4333-8444-555566667771"
MOD_OPT_2 = "bbbb1111-2222-4333-8444-555566667772"


def _synthetic_graphql_response(item_id: str, group_id: str, name: str, price_num: float) -> dict:
    """Self-contained valid Toast MenuItemDetails + doMenuItem batch response."""
    return {
        "http_status": 200,
        "body": [
            {
                "data": {
                    "menuItemDetails": {
                        "guid": item_id,
                        "itemGroupGuid": group_id,
                        "name": name,
                        "description": f"{name} description",
                        "prices": [price_num],
                        "outOfStock": False,
                        "unitOfMeasure": "NONE",
                        "usesFractionalQuantity": False,
                        "stockAcrossLocations": None,
                        "timeBasedRules": None,
                        "modifierGroups": [
                            {
                                "guid": MOD_GROUP_ID,
                                "name": "Choice of Side",
                                "minSelections": 1,
                                "maxSelections": 1,
                                "pricingMode": "ADJUSTS_PRICE",
                                "portions": None,
                                "modifiers": [
                                    {
                                        "itemGuid": MOD_OPT_1,
                                        "itemGroupGuid": MOD_GROUP_ID,
                                        "name": "Rice",
                                        "price": 0,
                                        "isDefault": True,
                                        "selected": False,
                                        "allowsDuplicates": False,
                                        "outOfStock": False,
                                        "calories": None,
                                        "modifierGroups": [],
                                    },
                                    {
                                        "itemGuid": MOD_OPT_2,
                                        "itemGroupGuid": MOD_GROUP_ID,
                                        "name": "Salad",
                                        "price": 1.5,
                                        "isDefault": False,
                                        "selected": False,
                                        "allowsDuplicates": False,
                                        "outOfStock": False,
                                        "calories": None,
                                        "modifierGroups": [],
                                    },
                                ],
                            }
                        ],
                    }
                }
            },
            {
                "data": {
                    "doMenus_findMenuItem": {
                        "menuItem": {"__typename": "MenuItem", "allergens": [], "isAvailableNow": True},
                        "menuResponse": {
                            "modifierGroupReferences": [{"guid": MOD_GROUP_ID, "name": "Choice of Side"}],
                            "modifierOptionReferences": [
                                {"guid": MOD_OPT_1, "name": "Rice"},
                                {"guid": MOD_OPT_2, "name": "Salad"},
                            ],
                            "preModifierGroupReferences": [],
                        },
                    }
                }
            },
        ],
    }


def _fixture_response(name: str) -> dict:
    presets = {
        "hot-bread": (HOT_BREAD_ID, HOT_BREAD_GROUP, "Hot Bread", 5.95),
        "shawarma-plate": (SHAWARMA_ID, SHAWARMA_GROUP, "Shawarma Plate", 14.95),
        "butter-chicken": (BUTTER_CHICKEN_ID, BUTTER_CHICKEN_GROUP, "Butter Chicken", 15.95),
    }
    return _synthetic_graphql_response(*presets[name])


def _base_context_snapshot(items: list[dict]) -> dict:
    base = API_URL.split("?", 1)[0]
    ordering = {
        "ROOT_QUERY": {
            f'restaurantV2({{"guid":"{RESTAURANT_GUID}"}})': {
                "__typename": "Restaurant",
                "guid": RESTAURANT_GUID,
                "shortUrl": "malek-al-kabob-taylor-22371-goddard-rd",
            }
        }
    }
    return {
        "source_url": API_URL,
        "apollo_state": None,
        "ordering_state": json.dumps(ordering),
        "session_id": "fixture-session-id",
        "jsonld": [json.dumps({
            "@type": "Restaurant",
            "@id": base,
            "hasMenu": {
                "@type": "Menu",
                "@id": base,
                "hasMenuSection": [
                    {
                        "@type": "MenuSection",
                        "@id": f"{base}#{it['section_id']}",
                        "name": it["section"],
                        "hasMenuItem": [{"@type": "MenuItem", "url": f"{base}/item-x_{it['item_id']}"}],
                    }
                    for it in items
                ],
            },
        })],
    }


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(toast.time, "sleep", lambda _: None)


def _make_graphql_entry(
    response_fixture_name: str,
    raw_dir: Path,
    *,
    section: str,
    price: str,
    section_id: str | None = None,
    name: str | None = None,
) -> dict:
    resp = _fixture_response(response_fixture_name)
    details = resp["body"][0]["data"]["menuItemDetails"]
    item_id = details["guid"]
    group_id = details["itemGroupGuid"]
    target = {
        "restaurant_guid": "d06ca961-92ba-4e3a-bfee-838d209f22ad",
        "item_id": item_id,
        "group_id": group_id,
        "source_url": API_URL,
    }
    receipt_doc = {
        "schema_version": api.SCHEMA_VERSION,
        "method": api.METHOD,
        "endpoint": api.ENDPOINT,
        "request_context": target,
        "request_body": api.request_body(target),
        "response": resp,
    }
    receipt = atomic_json(raw_dir / "toast-options-api" / f"{item_id}-{section}-{price}.json", receipt_doc)
    normalized = api.normalize_options(resp, target)
    normalized["option_raw_artifact"] = receipt
    outcome = toast.successful_modal_outcome(normalized)
    return {
        "item_id": item_id,
        "section": section,
        "section_id": section_id or group_id,
        "name": name or details["name"],
        "description": details.get("description") or "",
        "price": price,
        **outcome,
    }


def _verified_slice_doc(
    tmp_path: Path,
    entries: list[dict],
    *,
    url: str = API_URL,
    top_menus: list[tuple[str, str, list[tuple[str, str, list[str]]]]] | None = None,
) -> dict:
    """Build a cryptographically verifiable single-slice Toast document with immutable discovery receipts."""
    cards = [
        {k: e.get(k) for k in ("item_id", "section", "section_id", "name", "description", "price")}
        for e in entries
    ]
    snap = inventory_snapshot(cards, url)
    if top_menus is not None:
        base = url.split("?", 1)[0]
        snap["jsonld"] = [json.dumps({
            "@type": "Restaurant",
            "@id": base,
            "hasMenu": {
                "@type": "Menu",
                "@id": base,
                "hasMenuSection": [
                    {
                        "@type": "MenuSection",
                        "@id": f"{base}#{menu_id}",
                        "name": menu_name,
                        "hasMenuSection": [
                            {
                                "@type": "MenuSection",
                                "@id": f"{base}#{gid}",
                                "name": gname,
                                "hasMenuItem": [
                                    {"@type": "MenuItem", "url": f"{base}/item-x_{iid}"}
                                    for iid in iids
                                ],
                            }
                            for gid, gname, iids in groups
                        ],
                    }
                    for menu_id, menu_name, groups in top_menus
                ],
            },
        })]
    checks = discovery.coverage(snap, url, url)
    assert checks["complete"], f"Fixture snapshot invalid: {checks}"
    accepted = {
        "schema_version": 1,
        "method": discovery.METHOD,
        "requested_source_url": url,
        "resolved_source_url": url,
        "snapshot": snap,
        "coverage": checks,
        "traversal": {"stop_reason": "inventory_stable", "ready": True, "frames": 3, "stable_frames": 2, "current_item_count": len(cards)},
        "policy": {"stable_frames": 2, "min_observations": 3},
        "complete": True,
    }
    art = atomic_json(tmp_path / f"disc-{abs(hash(json.dumps(cards, sort_keys=True)))}.json", accepted)
    return {
        "schema_version": 1,
        "source_url": url,
        "final_url": url,
        "complete": True,
        "options_captured": True,
        "result": copy.deepcopy(entries),
        "harvest": {
            "state": "complete",
            "discovery": {
                "schema_version": 1,
                "method": discovery.METHOD,
                "complete": True,
                "artifact": art,
                "final_artifact": art,
            },
        },
    }


# ---------------------------------------------------------------------------
# 1. JSON-LD Top-Level Menu Extraction & __OO_STATE__ Schedule Parsing
# ---------------------------------------------------------------------------

def test_extract_jsonld_menus_preserves_top_level_menus_and_rejects_foreign_origin():
    branded_url = "https://order.paradisestreeteats.com/order/west-dearborn?diningOption=takeout"
    base = "https://order.paradisestreeteats.com/order/west-dearborn"
    jsonld = [json.dumps({
        "@type": "Restaurant",
        "@id": base,
        "hasMenu": {
            "@type": "Menu",
            "hasMenuSection": [
                {
                    "@type": "MenuSection",
                    "@id": f"{base}#menu-allday",
                    "name": "All Day Menu",
                    "hasMenuSection": [{
                        "@type": "MenuSection",
                        "@id": f"{base}#grp-mains",
                        "name": "Mains",
                        "hasMenuItem": [{"@type": "MenuItem", "url": f"{base}/item-bc_id1"}],
                    }],
                },
                {
                    "@type": "MenuSection",
                    "@id": f"{base}#menu-lunch",
                    "name": "Lunch Thali Specials",
                    "hasMenuSection": [{
                        "@type": "MenuSection",
                        "@id": f"{base}#grp-lunch",
                        "name": "Lunch Menu",
                        "hasMenuItem": [{"@type": "MenuItem", "url": f"{base}/item-thali_id2"}],
                    }],
                },
            ],
        },
    })]
    menus = tdp.extract_jsonld_menus(branded_url, jsonld)
    assert [(m["menu_id"], m["name"], m["group_names"], m["item_ids"]) for m in menus] == [
        ("menu-allday", "All Day Menu", ["Mains"], ["id1"]),
        ("menu-lunch", "Lunch Thali Specials", ["Lunch Menu"], ["id2"]),
    ]
    # Foreign URL must not match
    assert tdp.extract_jsonld_menus("https://other.example/order/west-dearborn", jsonld) == []


def test_extract_ordering_state_schedule_reads_upcoming_schedules_and_15_day_future_slots():
    guid = "eec9c9bf-6e5e-417b-98cb-d06ea11f3e6f"
    oo_state = {
        "ROOT_QUERY": {
            f'restaurantV2({{"guid":"{guid}"}})': {
                "__typename": "Restaurant",
                "guid": guid,
                "timeZoneId": "America/New_York",
                "schedule": {
                    "asapAvailableForTakeout": True,
                    "asapAvailableForDelivery": False,
                    "upcomingSchedules": [
                        {
                            "behavior": "TAKE_OUT",
                            "dailySchedules": [
                                {"date": "2026-12-22", "servicePeriods": [{"startTime": "11:00", "endTime": "22:00"}]},
                                {"date": "2026-12-23", "servicePeriods": [{"startTime": "11:00", "endTime": "22:00"}]},
                                {"date": "2026-12-26", "servicePeriods": [{"startTime": "10:00", "endTime": "22:00"}]},
                            ],
                        },
                        {
                            "behavior": "DELIVERY",
                            "dailySchedules": [
                                {"date": "2026-12-22", "servicePeriods": [{"startTime": "12:00", "endTime": "21:00"}]},
                            ],
                        },
                    ],
                },
            },
            f'diningOptions({{"input":{{"includeBehaviors":[],"restaurantGuid":"{guid}"}}}})': [
                {
                    "__typename": "DiningOption",
                    "behavior": "TAKE_OUT",
                    "asapSchedule": {"availableNow": True},
                    "futureSchedule": {
                        "dates": [
                            {"date": "2026-12-22", "times": [{"time": "2026-12-22T17:45:00+0000"}]},
                            {"date": "2026-12-26", "times": [{"time": "2026-12-26T16:30:00+0000"}]},
                        ],
                    },
                },
            ],
            f'paginatedMenuItems:{{"input":{{"restaurantGuid":"{guid}","respectAvailability":true}}}}': {
                "__typename": "PaginatedMenus",
                "menus": [{"__ref": "Menu:m1"}],
            },
        },
        "Menu:m1": {
            "__typename": "Menu",
            "id": "m1",
            "name": "All Day Menu",
            "description": "",
            "groups": [{"__typename": "MenuGroup", "guid": "g1", "name": "Mains"}],
        },
    }
    raw_js = json.dumps(oo_state) + "; window.__OTHER__ = 123;"
    sched = tdp.extract_ordering_state_schedule(raw_js, dining_option="takeout")
    assert sched["restaurant_guid"] == guid
    assert sched["timezone"] == "America/New_York"
    assert sched["asap_available"] is True
    assert sched["respect_availability"] is True
    assert len(sched["daily_schedules"]) == 3
    assert len(sched["future_schedule_dates"]) == 2
    assert sched["menus"][0]["name"] == "All Day Menu"

    deliv = tdp.extract_ordering_state_schedule(raw_js, dining_option="delivery")
    assert deliv["behavior"] == "DELIVERY"
    assert deliv["asap_available"] is False
    assert len(deliv["daily_schedules"]) == 1


# ---------------------------------------------------------------------------
# 2. Day-Class + Time-of-Day Live Slice Bucketing
# ---------------------------------------------------------------------------

def test_infer_toast_live_slice_separates_tuesday_weekend_and_weekday_dayparts():
    tue_lunch = tdp.infer_toast_live_slice("2026-12-15T18:18:00Z", timezone_name="America/Detroit")
    wed_lunch = tdp.infer_toast_live_slice("2026-12-16T18:18:00Z", timezone_name="America/Detroit")
    sat_dinner = tdp.infer_toast_live_slice("2026-12-19T22:24:00Z", timezone_name="America/Detroit")
    tue_late = tdp.infer_toast_live_slice("2026-12-16T04:54:00Z", timezone_name="America/Detroit")  # Tue 23:54 EST

    assert tue_lunch[0] == "live:tuesday_lunch"
    assert wed_lunch[0] == "live:weekday_lunch"
    assert sat_dinner[0] == "live:weekend_dinner"
    assert tue_late[0] == "live:tuesday_late_night"
    assert len({tue_lunch[0], wed_lunch[0], sat_dinner[0], tue_late[0]}) == 4

    explicit = tdp.infer_toast_live_slice(
        "2026-12-15T18:18:00Z", explicit_slice_id="window:custom", explicit_kind="window", explicit_label="Custom"
    )
    assert explicit == ("window:custom", "window", "Custom")


# ---------------------------------------------------------------------------
# 3. DaypartAssessment & Canonical Window Planner + Short-Circuit
# ---------------------------------------------------------------------------

def test_assess_toast_dayparting_detects_menus_history_drift_and_same_cycle_price_jumps(tmp_path: Path):
    # 1. Single pass with generic menu name -> honest Tier-B unknown (never false no_dayparting!)
    plain = tdp.assess_toast_dayparting(
        menu_doc={"result": [{"item_id": "1", "section": "Burgers", "name": "Burger", "price": "$10.00"}]},
        jsonld_menus=[{"menu_id": "m1", "name": "Main Menu"}],
        observed_at="2026-12-22T18:00:00Z",
    )
    assert plain.provider == "toast"
    assert plain.tier == "B"
    assert plain.verdict == "unknown"

    # 2. Top-level daypart Menu name catches "$10 Tuesday" even when leaf section is "$10 meal"
    tuesday = tdp.assess_toast_dayparting(
        menu_doc={"result": [{"item_id": "1", "section": "$10 meal", "name": "Double OG", "price": "$10.00"}]},
        jsonld_menus=[{"menu_id": "m1", "name": "Level Zero Menu"}, {"menu_id": "m2", "name": "$10 Tuesday"}],
        observed_at="2026-12-22T18:00:00Z",
    )
    assert tuesday.verdict == "confirmed_dayparting"
    assert any("toast_daypart_menu_names" in r and "$10 Tuesday" in r for r in tuesday.reasons)

    # 3. Same-cycle Hookah price jump ($15 -> $21 within 5 hours) detected from discovery-history
    history = {
        "inventories": {
            "inv1": {
                "categories": {"c1": "Hookah"},
                "items": {"h1": {"fields": {"name": "Mazaya", "price_text": "$15.00"}}},
            },
            "inv2": {
                "categories": {"c1": "Hookah"},
                "items": {"h1": {"fields": {"name": "Mazaya", "price_text": "$21.00"}}},
            },
        },
        "snapshots": [
            {"inventory_id": "inv1", "started_at": "2026-12-15T18:14:00Z", "complete": True},
            {"inventory_id": "inv2", "started_at": "2026-12-15T23:09:00Z", "complete": True},
        ],
    }
    price_jump = tdp.assess_toast_dayparting(history=history, observed_at="2026-12-15T23:10:00Z")
    assert price_jump.verdict == "confirmed_dayparting"
    assert "toast_same_cycle_price_drift:1" in price_jump.reasons


def test_plan_toast_daypart_probes_short_circuits_and_toast_positive_overrides_ue_no_dayparting():
    now = datetime(2026, 12, 21, 18, 0, tzinfo=timezone.utc)  # Mon 13:00 EST
    ue_fresh_no_dp = DaypartAssessment(
        provider="ubereats", verdict="no_dayparting", tier="A",
        observed_at="2026-12-20T18:00:00Z", reasons=["ubereats_single_menu_in_weekly_hours"],
    )
    toast_unknown = DaypartAssessment(
        provider="toast", verdict="unknown", tier="B",
        observed_at="2026-12-21T18:00:00Z", reasons=["toast_single_pass_respects_availability_no_positive_signal"],
    )
    # Short-circuit when zero positive signals + fresh Tier-A no_dayparting proof
    skipped = tdp.plan_toast_daypart_probes(
        reference_now=now, toast_assessment=toast_unknown, paired_assessments=[ue_fresh_no_dp],
    )
    assert skipped["action"] == "skip_proven_no_dayparting"
    assert skipped["proof_providers"] == ["ubereats"]

    # Level Zero case: Toast itself saw "$10 Tuesday", overriding UE's no_dayparting!
    toast_positive = DaypartAssessment(
        provider="toast", verdict="confirmed_dayparting", tier="B",
        observed_at="2026-12-21T18:00:00Z", reasons=["toast_daypart_menu_names:$10 Tuesday"],
    )
    # Build 15-day schedule open 11:00-22:00 daily
    daily = []
    future = []
    for off in range(15):
        d = (now.date() + timedelta(days=off)).isoformat()
        daily.append({"date": d, "service_periods": [{"start_time": "11:00", "end_time": "22:00"}]})
        slots = [
            f"{d}T{h:02d}:{m:02d}:00-05:00"
            for h in range(11, 22) for m in (0, 15, 30, 45)
        ]
        future.append({"date": d, "times": slots})

    planned = tdp.plan_toast_daypart_probes(
        reference_now=now,
        toast_assessment=toast_positive,
        paired_assessments=[ue_fresh_no_dp],
        ordering_schedule={"timezone": "America/Detroit", "daily_schedules": daily, "future_schedule_dates": future},
    )
    assert planned["action"] == "probe_canonical_windows"
    runnable_ids = [w["window_id"] for w in planned["canonical_windows"]["runnable"]]
    pruned_ids = [w["window_id"] for w in planned["canonical_windows"]["pruned_closed"]]
    assert "tuesday_special" in runnable_ids
    assert "weekend_brunch" in runnable_ids
    assert "weekday_early_breakfast" in pruned_ids
    assert "weekday_late_breakfast" in pruned_ids
    assert planned["canonical_windows"]["deferred_horizon"] == []  # 15-day horizon covers whole week!


# ---------------------------------------------------------------------------
# 4. Lossless Multi-Slice Merging, Anti-Zombie, Price Variants & menu_matcher
# ---------------------------------------------------------------------------

def test_toast_lunch_and_weekend_dinner_merge_dedups_uuid_churn_and_preserves_lunch(tmp_path: Path):
    out = tmp_path / "paradise-takeout-incremental-harvest.json"
    raw_dir = tmp_path / "paradise-raw"

    shared_lunch = _make_graphql_entry("hot-bread", raw_dir, section="Naan & Roti", section_id="079ecee9-d478-4eaf-a3e1-d675a9981c20", price="$5.95")
    lunch_only = _make_graphql_entry("shawarma-plate", raw_dir, section="Lunch Menu", section_id="84892032-433c-4c70-9497-751a133d3065", price="$14.95", name="Royal Lunch Thali")
    # Weekend All Day Menu. uses a DIFFERENT section_id for the exact same "Naan & Roti" item!
    shared_weekend = _make_graphql_entry("hot-bread", raw_dir, section="Naan & Roti", section_id="11111111-1111-4111-8111-111111111111", price="$5.95")
    weekend_only = _make_graphql_entry("butter-chicken", raw_dir, section="SPECIALS", section_id="42a83f62-e8c5-4585-ae5e-33f31a078409", price="$15.95")

    lunch_doc = _verified_slice_doc(tmp_path, [shared_lunch, lunch_only])
    weekend_doc = _verified_slice_doc(tmp_path, [shared_weekend, weekend_only])

    tdp.publish_merged_toast_slice(
        out, source_url=API_URL, slice_id="live:tuesday_lunch", kind="live", label="Live Tuesday Lunch / Midday",
        document=lunch_doc, observed_at="2026-12-15T18:18:00Z", complete=True,
    )
    merged, _, _ = tdp.publish_merged_toast_slice(
        out, source_url=API_URL, slice_id="live:weekend_dinner", kind="live", label="Live Weekend Dinner / Evening",
        document=weekend_doc, observed_at="2026-12-19T22:24:00Z", complete=True,
    )

    assert merged["complete"] is True
    assert merged["daypart_coverage"]["merged"] is True
    assert merged["daypart_coverage"]["slice_count"] == 2
    assert "option_groups_table" in merged

    expanded = expand_toast_document(merged)
    ids = [e["item_id"] for e in expanded["result"]]
    # Shared hot-bread was deduplicated despite changed weekend section_id, and Lunch Menu survived!
    assert len(ids) == 3
    assert set(ids) == {shared_lunch["item_id"], lunch_only["item_id"], weekend_only["item_id"]}
    hb = next(e for e in expanded["result"] if e["item_id"] == shared_lunch["item_id"])
    assert set(hb["observed_slices"]) == {"live:tuesday_lunch", "live:weekend_dinner"}

    # Cryptographic discovery & scheduler completeness both pass!
    assert discovery.verified_discovery(expanded, require_final=True)
    prog = harvest_state.checkpoint_progress(expanded)
    assert prog["artifact_complete"] is True
    assert prog["successful"] == 3 and prog["pending"] == 0

    # Tampering with a merged item price immediately fails verified_discovery!
    tampered = copy.deepcopy(expanded)
    tampered["result"][0]["price"] = "$999.00"
    assert not discovery.verified_discovery(tampered, require_final=True)

    # Anti-zombie: re-scraping live:tuesday_lunch without Royal Lunch Thali removes it while keeping Weekend Dinner!
    lunch_v2_doc = _verified_slice_doc(tmp_path, [shared_lunch])
    merged_v2, _, _ = tdp.publish_merged_toast_slice(
        out, source_url=API_URL, slice_id="live:tuesday_lunch", kind="live", label="Live Tuesday Lunch / Midday",
        document=lunch_v2_doc, observed_at="2026-12-22T18:18:00Z", complete=True,
    )
    ids_v2 = {e["item_id"] for e in expand_toast_document(merged_v2)["result"]}
    assert ids_v2 == {shared_lunch["item_id"], weekend_only["item_id"]}


def test_same_cycle_toast_price_variant_and_cross_cycle_drift_load_cleanly_in_menu_matcher(tmp_path: Path):
    out = tmp_path / "lava-lounge-takeout-incremental-harvest.json"
    raw_dir = tmp_path / "lava-raw"

    # Lava Lounge Hookah scenario: identical item_id priced $15.00 at 1:14 PM vs $21.00 at 6:09 PM (same day)
    lunch_hookah = _make_graphql_entry("hot-bread", raw_dir, section="Hookah", price="$15.00", name="Mazaya")
    dinner_hookah = _make_graphql_entry("hot-bread", raw_dir, section="Hookah", price="$21.00", name="Mazaya")
    item_uuid = lunch_hookah["item_id"]

    lunch_doc = _verified_slice_doc(tmp_path, [lunch_hookah])
    dinner_doc = _verified_slice_doc(tmp_path, [dinner_hookah])

    tdp.publish_merged_toast_slice(
        out, source_url=API_URL, slice_id="live:tuesday_lunch", kind="live", label="Live Tuesday Lunch",
        document=lunch_doc, observed_at="2026-12-15T18:14:00Z", complete=True,
    )
    merged, _, _ = tdp.publish_merged_toast_slice(
        out, source_url=API_URL, slice_id="live:tuesday_dinner", kind="live", label="Live Tuesday Dinner",
        document=dinner_doc, observed_at="2026-12-15T23:09:00Z", complete=True,
    )

    assert len(merged["daypart_coverage"]["price_variants"]) == 1
    expanded = expand_toast_document(merged)
    assert {e["item_id"] for e in expanded["result"]} == {item_uuid, f"{item_uuid}@live:tuesday_lunch"}
    variant_entry = next(e for e in expanded["result"] if e["item_id"] == f"{item_uuid}@live:tuesday_lunch")
    assert variant_entry["daypart_variant"] is True
    assert variant_entry["canonical_source_item_id"] == item_uuid
    # Variant entry STILL validates against its immutable GraphQL raw receipt!
    assert api.reusable_capture(variant_entry) is True
    assert discovery.verified_discovery(expanded, require_final=True) is True
    assert harvest_state.checkpoint_progress(expanded)["artifact_complete"] is True

    # menu_matcher.adapters.load_menu loads BOTH prices cleanly from RAW merged Toast checkpoint!
    loaded_raw = load_menu(out, "lava-lounge", "toast", "pickup")
    assert {it.id: it.price_cents for it in loaded_raw} == {
        item_uuid: 2100,
        f"{item_uuid}@live:tuesday_lunch": 1500,
    }
    var_loaded = next(it for it in loaded_raw if it.id == f"{item_uuid}@live:tuesday_lunch")
    assert var_loaded.attributes["daypart_variant"] is True
    assert var_loaded.attributes["canonical_source_item_id"] == item_uuid
    assert var_loaded.options  # Resolved cleanly through option_groups_table!

    # parse_toast_menu.py preserves variant IDs, daypart fields, and top-level daypart_coverage too!
    parsed_path = tmp_path / "lava-parsed.json"
    subprocess.run(
        [sys.executable, str(SCRIPTS / "parse_toast_menu.py"), str(out), str(parsed_path)],
        check=True, capture_output=True, text=True,
    )
    parsed = json.loads(parsed_path.read_text(encoding="utf-8"))
    assert parsed["daypart_coverage"]["slice_count"] == 2
    loaded_parsed = load_menu(parsed_path, "lava-lounge", "toast", "pickup")
    assert {it.id: it.price_cents for it in loaded_parsed} == {
        item_uuid: 2100,
        f"{item_uuid}@live:tuesday_lunch": 1500,
    }

    # Cross-cycle (>48h) price drift (Rocky's $14.00 -> $13.50 over 5 days): keeps fresher price, flags older slice!
    drift_out = tmp_path / "rockys-drift.json"
    old_doc = _verified_slice_doc(tmp_path, [_make_graphql_entry("hot-bread", raw_dir, section="Dinners", price="$14.00", name="Turkey Dinner")])
    new_doc = _verified_slice_doc(tmp_path, [_make_graphql_entry("hot-bread", raw_dir, section="Dinners", price="$13.50", name="Turkey Dinner")])
    tdp.publish_merged_toast_slice(
        drift_out, source_url=API_URL, slice_id="live:tuesday_lunch", kind="live", label="Tuesday Lunch",
        document=old_doc, observed_at="2026-12-15T16:00:00Z", complete=True,
    )
    drift_merged, _, _ = tdp.publish_merged_toast_slice(
        drift_out, source_url=API_URL, slice_id="live:weekend_lunch", kind="live", label="Weekend Lunch",
        document=new_doc, observed_at="2026-12-20T18:00:00Z", complete=True,
    )
    assert drift_merged["daypart_coverage"]["price_variants"] == []
    assert drift_merged["daypart_coverage"]["price_drift_slices"] == ["live:tuesday_lunch"]
    loaded_drift = load_menu(drift_out, "rockys", "toast", "pickup")
    assert [(it.id, it.price_cents) for it in loaded_drift] == [(item_uuid, 1350)]


# ---------------------------------------------------------------------------
# 5. End-to-End scrape_toast_menu Multi-Pass + --sweep-dayparts Integration
# ---------------------------------------------------------------------------

def test_scrape_toast_menu_multi_pass_preserves_lunch_and_reuses_graphql_options(tmp_path: Path, monkeypatch):
    responses = [_fixture_response("hot-bread"), _fixture_response("shawarma-plate"), _fixture_response("butter-chicken")]
    all_items = [
        {
            "item_id": r["body"][0]["data"]["menuItemDetails"]["guid"],
            "name": r["body"][0]["data"]["menuItemDetails"]["name"],
            "section": sec,
            "section_id": r["body"][0]["data"]["menuItemDetails"]["itemGroupGuid"],
            "price": price,
        }
        for r, sec, price in zip(responses, ["Appetizers", "Lunch Menu", "Dinner Specials"], ["$5.95", "$14.95", "$15.95"])
    ]

    # Pass 1 = Lunch (items 0 & 1); Pass 2 = Dinner (items 0 & 2)
    active_items_box = [[all_items[0], all_items[1]]]
    clients = []

    def factory(*a):
        c = Mock()
        c.proxy = {"host": "fixture", "port": 8000, "username": "fixture", "password": "fixture"}
        c.health.return_value = True
        c.open_tab.return_value = "tab"
        c._toast_options_context = None
        c.api_items = []

        def evaluate(tab, js, **kw):
            curr = active_items_box[0]
            if js == "location.href":
                return API_URL
            if js == toast.PAGE_IDENTITY_JS:
                return {"url": API_URL, "title": "Fixture"}
            if js == toast.EXTRACT_MENU_JS:
                return copy.deepcopy(curr)
            if js == toast.DISCOVERY_SNAPSHOT_JS:
                return inventory_snapshot(curr, API_URL)
            if js == api.CONTEXT_JS:
                return _base_context_snapshot(curr)
            for idx, it in enumerate(all_items):
                if it["item_id"] in js:
                    c.api_items.append(it["item_id"])
                    return copy.deepcopy(responses[idx])
            raise AssertionError(f"Unexpected JS: {js[:80]}")

        c.evaluate.side_effect = evaluate
        clients.append(c)
        return c

    monkeypatch.setattr(toast, "CamoufoxRestClient", factory)

    out = tmp_path / "test-place-takeout-incremental-harvest.json"
    args_lunch = argparse.Namespace(
        url=API_URL, output=out, server="http://fixture", user="test",
        latitude=42.0, longitude=-83.0, timezone="America/Detroit",
        no_options=False, resume=True, incremental_per_section=None,
        incremental_mean_per_section=None, pacing="fast", no_long_breaks=True,
        options_method="graphql", daypart_slice_id="live:tuesday_lunch",
        daypart_slice_kind="live", daypart_slice_label="Live Tuesday Lunch",
    )
    toast.scrape(args_lunch)
    assert set(clients[0].api_items) == {all_items[0]["item_id"], all_items[1]["item_id"]}
    assert tdp.assessment_path(out).exists()
    ass1 = json.loads(tdp.assessment_path(out).read_text(encoding="utf-8"))
    assert ass1["provider"] == "toast" and ass1["verdict"] == "confirmed_dayparting"

    # Now switch live menu to Dinner (item 0 + item 2; Lunch item 1 disappeared!)
    active_items_box[0] = [all_items[0], all_items[2]]
    args_dinner = argparse.Namespace(
        **{**args_lunch.__dict__, "daypart_slice_id": "live:tuesday_dinner", "daypart_slice_label": "Live Tuesday Dinner"}
    )
    toast.scrape(args_dinner)

    # Shared item 0 was NEVER re-fetched via GraphQL; ONLY new Dinner item 2 was fetched!
    assert clients[1].api_items == [all_items[2]["item_id"]]

    merged_doc = toast.read_toast_checkpoint(out, source_url=API_URL)
    assert merged_doc["complete"] is True
    assert merged_doc["daypart_coverage"]["merged"] is True
    assert merged_doc["daypart_coverage"]["slice_count"] == 2
    assert {e["item_id"] for e in merged_doc["result"]} == {it["item_id"] for it in all_items}

    # Orchestrator & discovery provenance validate the merged artifact as complete
    metrics = orchestrator.harvest_metrics(out, source_url=API_URL)
    assert metrics["artifact_complete"] is True
    assert metrics["successful"] == 3
    assert orchestrator.compatible_artifacts(
        tmp_path, orchestrator.ToastTarget("Test Place", "Detroit", API_URL)
    ) == [out]

    # Loads cleanly in menu_matcher!
    loaded = load_menu(out, "test-place", "toast", "pickup")
    assert {it.id for it in loaded} == {it["item_id"] for it in all_items}


def test_scrape_toast_menu_sweep_dayparts_probed_and_deferred_modes(tmp_path: Path, monkeypatch):
    responses = [_fixture_response("hot-bread"), _fixture_response("shawarma-plate")]
    all_items = [
        {
            "item_id": r["body"][0]["data"]["menuItemDetails"]["guid"],
            "name": r["body"][0]["data"]["menuItemDetails"]["name"],
            "section": sec,
            "section_id": r["body"][0]["data"]["menuItemDetails"]["itemGroupGuid"],
            "price": price,
        }
        for r, sec, price in zip(responses, ["Appetizers", "Lunch Menu"], ["$5.95", "$14.95"])
    ]
    current_items_box = [[all_items[0]]]
    switched_windows: list[str] = []

    oo_state = {
        "ROOT_QUERY": {
            f'restaurantV2({{"guid":"{RESTAURANT_GUID}"}})': {
                "__typename": "Restaurant",
                "guid": RESTAURANT_GUID,
                "timeZoneId": "America/Detroit",
                "schedule": {
                    "asapAvailableForTakeout": True,
                    "upcomingSchedules": [
                        {
                            "behavior": "TAKE_OUT",
                            "dailySchedules": [
                                {"date": (datetime.now(timezone.utc).date() + timedelta(days=off)).isoformat(),
                                 "servicePeriods": [{"startTime": "11:00", "endTime": "21:00"}]}
                                for off in range(7)
                            ],
                        }
                    ],
                },
            },
        }
    }

    clients = []

    def factory(*a):
        c = Mock()
        c.proxy = {"host": "fixture", "port": 8000, "username": "fixture", "password": "fixture"}
        c.health.return_value = True
        c.open_tab.return_value = "tab"
        c._toast_options_context = None
        c.api_items = []

        def evaluate(tab, js, **kw):
            curr = current_items_box[0]
            if js == "location.href":
                return API_URL
            if js == toast.PAGE_IDENTITY_JS:
                return {"url": API_URL, "title": "Fixture"}
            if js == toast.EXTRACT_MENU_JS:
                return copy.deepcopy(curr)
            if js == toast.DISCOVERY_SNAPSHOT_JS:
                return inventory_snapshot(curr, API_URL)
            if js == tdp.TOAST_SCHEDULE_STATE_JS:
                return {"source_url": API_URL, "ordering_state": json.dumps(oo_state), "fulfillment_time_text": "ASAP", "menu_tabs": []}
            if js == api.CONTEXT_JS:
                return _base_context_snapshot(curr)
            for idx, it in enumerate(all_items):
                if it["item_id"] in js:
                    c.api_items.append(it["item_id"])
                    return copy.deepcopy(responses[idx])
            raise AssertionError(f"Unexpected JS: {js[:80]}")

        c.evaluate.side_effect = evaluate
        clients.append(c)
        return c

    monkeypatch.setattr(toast, "CamoufoxRestClient", factory)

    def fake_switcher(client, tab_id, win):
        switched_windows.append(win["window_id"])
        client._toast_options_context = None
        if win["window_id"] == "weekday_lunch":
            current_items_box[0] = [all_items[0], all_items[1]]
        else:
            current_items_box[0] = [all_items[0]]
        return True

    # 1. With switcher: fetches ONLY delta Lunch item 1 (item 0 reused!) and merges cleanly
    out = tmp_path / "sweep-probed.json"
    args = argparse.Namespace(
        url=API_URL, output=out, server="http://fixture", user="test",
        latitude=42.0, longitude=-83.0, timezone="America/Detroit",
        no_options=False, resume=True, incremental_per_section=None,
        incremental_mean_per_section=None, pacing="fast", no_long_breaks=True,
        options_method="graphql", sweep_dayparts=True,
        _daypart_window_switcher=fake_switcher,
        menu_scraping_root=tmp_path / "empty-ms-root",
    )
    toast.scrape(args)
    assert "weekday_lunch" in switched_windows
    # Item 0 fetched once during live pass; item 1 fetched once during weekday_lunch delta; NEVER re-fetched!
    assert clients[0].api_items == [all_items[0]["item_id"], all_items[1]["item_id"]]
    doc = toast.read_toast_checkpoint(out, source_url=API_URL)
    assert {e["item_id"] for e in doc["result"]} == {all_items[0]["item_id"], all_items[1]["item_id"]}
    ledger = read_ledger(ledger_path(out), scope=tdp.toast_scope(API_URL))
    assert ledger["probe_state"]["scheduler_probe_status"] == "probed"
    assert "weekday_lunch" in ledger["probe_state"]["windows_with_delta"]

    # 2. Without switcher (default live mode before scheduler DOM probe): records plan safely without clicking
    current_items_box[0] = [all_items[0]]
    out2 = tmp_path / "sweep-plan-only.json"
    args2 = argparse.Namespace(**{**args.__dict__, "output": out2, "_daypart_window_switcher": None})
    toast.scrape(args2)
    ledger2 = read_ledger(ledger_path(out2), scope=tdp.toast_scope(API_URL))
    assert ledger2["probe_state"]["scheduler_probe_status"] == "awaiting_live_scheduler_dom_verification"
    assert len(ledger2["probe_state"]["planned_windows"]) >= 4
