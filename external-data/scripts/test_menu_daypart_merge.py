"""Offline tests for shared daypart slice merging, DoorDash canonical probes, and recheck policies."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys
from zoneinfo import ZoneInfo

import pytest

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from menu_daypart_merge import (
    infer_live_window_slice,
    ledger_path,
    load_active_slice_documents,
    merge_doordash_slices,
    merge_sectioned_slices,
    publish_merged_slice,
    read_ledger,
    reconcile_slices,
    upsert_slice,
)
from menu_daypart_policy import (
    DOORDASH_CHECKS,
    DEFAULT_POLICY,
    DaypartAssessment,
    RecheckPolicy,
    assess_doordash_dayparting,
    assess_generic_pos_dayparting,
    assess_grubhub_dayparting,
    assess_slice_dayparting,
    assess_square_dayparting,
    assess_ubereats_dayparting,
    build_doordash_scheduled_url,
    build_ubereats_scheduled_url,
    parse_open_hours_span,
    plan_doordash_daypart_probes,
    resolve_canonical_doordash_windows,
    ubereats_missing_menu_windows,
)
from menu_options_storage import expand_doordash_harvest, expand_ubereats_menu
from menu_matcher.adapters import load_menu


def _dd_item(item_id: str, name: str, cents: int, section: str, *, group_name: str = "Choice of Side") -> dict:
    return {
        "item_id": item_id,
        "name": name,
        "section": section,
        "sections": [section],
        "card_price": f"${cents / 100:.2f}",
        "menu_position": 1,
        "item_page": {
            "itemHeader": {
                "id": item_id,
                "name": name,
                "description": f"{name} desc",
                "unitAmount": cents,
                "currency": "USD",
            },
            "optionLists": [
                {
                    "name": group_name,
                    "type": "extra_option",
                    "isOptional": False,
                    "minNumOptions": 1,
                    "maxNumOptions": 1,
                    "options": [
                        {"name": "Rice", "unitAmount": 0, "displayString": ""},
                        {"name": "Salad", "unitAmount": 150, "displayString": "+$1.50"},
                    ],
                }
            ],
        },
    }


def _dd_doc(store_id: str, items: list[dict], *, url: str | None = None) -> dict:
    return {
        "source_url": url or f"https://www.doordash.com/store/test-{store_id}/?pickup=true",
        "store_id": store_id,
        "complete": True,
        "harvest": {
            "schema_version": 2,
            "state": "complete",
            "reasons": [],
            "selection": {"source": "live_discovery", "fulfillment_type": "Pickup"},
            "counts": {
                "selected_items": len(items),
                "successful_item_pages": len(items),
                "failed_item_pages": 0,
                "pending_item_pages": 0,
            },
        },
        "items": items,
    }


def _ue_doc(store_uuid: str, sections: list[dict], *, captured_at: str) -> dict:
    return {
        "source": "ubereats",
        "capture_id": "cap-1",
        "captured_at": captured_at,
        "restaurant": {
            "name": "Test Kitchen",
            "platform_restaurant_id": store_uuid,
            "url": f"https://www.ubereats.com/store/test/{store_uuid}",
            "currency": "USD",
        },
        "order_mode": "pickup",
        "order_mode_verified": True,
        "request_context": {"store_uuid": store_uuid, "order_mode": "pickup", "request_body": {"storeUuid": store_uuid, "diningMode": "PICKUP", "time": {"asap": True}}, "query_key": ["getStoreV1", {}, {"diningMode": "PICKUP"}]},
        "menu": {"sections": sections},
        "extraction_notes": {"complete": True, "options_complete": True},
        "raw_artifacts": [],
    }


def _gh_doc(rest_id: str, sections: list[dict], *, captured_at: str) -> dict:
    return {
        "source": "grubhub",
        "captured_at": captured_at,
        "restaurant": {
            "name": "Test Wok",
            "slug": "test_wok",
            "url": f"https://www.grubhub.com/restaurant/test-wok/{rest_id}",
        },
        "menu": {"sections": sections},
        "raw_artifacts": [],
        "extraction_notes": {"complete": True, "menu_complete": True, "options_complete": True},
    }


# ---------------------------------------------------------------------------
# 1. Non-destructive cross-slice merging & anti-zombie replacement
# ---------------------------------------------------------------------------

def test_doordash_lunch_and_dinner_merge_preserves_both_and_dedups_shared(tmp_path: Path):
    out = tmp_path / "eves-sushi-pickup.json"
    slices_dir = tmp_path / "slices"
    scope = {"provider": "doordash", "restaurant_id": "25157501", "order_mode": "pickup"}

    lunch_doc = _dd_doc("25157501", [
        _dd_item("100", "Edamame", 650, "Appetizers"),
        _dd_item("200", "Chicken Hibachi (Lunch)", 1695, "Hibachi (Lunch)"),
    ])
    dinner_doc = _dd_doc("25157501", [
        _dd_item("100", "Edamame", 650, "Appetizers"),
        _dd_item("300", "Steak Hibachi", 2795, "Hibachi"),
    ])
    lunch_doc['restaurant'] = dict(rating=4.1, rating_count=34215, rating_count_kind='exact',
                                   rating_observed_at='2026-12-21T17:30:00Z')
    lunch_doc['item_feedback'] = {'100': {'like_percent': 89, 'like_review_count': 81}}
    lunch_doc['items'][0].update(lunch_doc['item_feedback']['100'])
    dinner_doc['item_feedback'] = {'300': {'like_percent': 91, 'like_review_count': 10}}

    publish_merged_slice(
        out, scope=scope, slice_id="menu:109680146", kind="menu", label="Lunch Schedule",
        document=lunch_doc, observed_at="2026-12-21T17:30:00Z", complete=True,
        slices_dir=slices_dir, menu_ids=["109680146"],
    )
    merged, _, ledger = publish_merged_slice(
        out, scope=scope, slice_id="menu:109549231", kind="menu", label="Dinner Schedule",
        document=dinner_doc, observed_at="2026-12-21T22:00:00Z", complete=True,
        slices_dir=slices_dir, menu_ids=["109549231"],
    )

    assert merged["complete"] is True
    assert merged["daypart_coverage"]["merged"] is True
    assert merged["daypart_coverage"]["slice_count"] == 2
    assert "option_groups_table" in merged
    assert len(merged["option_groups_table"]) == 1  # Identical modifier group deduped across slices!

    expanded = expand_doordash_harvest(merged)
    by_id = {it["item_id"]: it for it in expanded["items"]}
    assert set(by_id) == {"100", "200", "300"}
    assert set(by_id["100"]["observed_slices"]) == {"menu:109680146", "menu:109549231"}
    assert set(by_id["100"]["dayparts"]) == {"Lunch Schedule", "Dinner Schedule"}
    assert by_id["200"]["dayparts"] == ["Lunch Schedule"]
    assert by_id["300"]["dayparts"] == ["Dinner Schedule"]

    # Works cleanly through parse_doordash_itempage.py AND menu_matcher.adapters.load_menu!
    parsed_path = tmp_path / "eves-sushi-pickup.parsed.json"
    subprocess.run(
        [sys.executable, str(SCRIPTS / "parse_doordash_itempage.py"), str(out), str(parsed_path)],
        check=True, capture_output=True, text=True,
    )
    parsed = json.loads(parsed_path.read_text())
    assert parsed['restaurant'] == lunch_doc['restaurant']
    assert set(parsed['item_feedback']) == {'100', '300'}
    assert by_id['100']['like_percent'] == 89
    assert parsed["daypart_coverage"]["slice_count"] == 2
    loaded = load_menu(parsed_path, "eves", "doordash", "pickup")
    assert {it.id for it in loaded} == {"100", "200", "300"}
    assert any("Lunch Schedule" in (it.attributes.get("dayparts") or []) for it in loaded if it.id == "200")


def test_rescrape_same_slice_removes_discontinued_zombie_items(tmp_path: Path):
    out = tmp_path / "la-jali-pickup.json"
    slices_dir = tmp_path / "slices"
    scope = {"provider": "doordash", "restaurant_id": "34456753", "order_mode": "pickup"}

    breakfast_v1 = _dd_doc("34456753", [
        _dd_item("1", "Chilaquiles", 1300, "Breakfast"),
        _dd_item("2", "Discontinued Omelet", 1200, "Breakfast"),
        _dd_item("10", "Corn Taco", 300, "Tacos"),
    ])
    dinner_v1 = _dd_doc("34456753", [
        _dd_item("10", "Corn Taco", 300, "Tacos"),
        _dd_item("20", "Fajitas Dinner", 1800, "Fajitas"),
    ])
    breakfast_v2 = _dd_doc("34456753", [
        _dd_item("1", "Chilaquiles", 1300, "Breakfast"),
        _dd_item("10", "Corn Taco", 300, "Tacos"),
    ])

    publish_merged_slice(
        out, scope=scope, slice_id="window:weekday_late_breakfast", kind="window", label="Breakfast",
        document=breakfast_v1, observed_at="2026-12-21T15:30:00Z", complete=True, slices_dir=slices_dir,
    )
    publish_merged_slice(
        out, scope=scope, slice_id="window:weekday_dinner", kind="window", label="Dinner",
        document=dinner_v1, observed_at="2026-12-21T23:30:00Z", complete=True, slices_dir=slices_dir,
    )
    merged, _, _ = publish_merged_slice(
        out, scope=scope, slice_id="window:weekday_late_breakfast", kind="window", label="Breakfast",
        document=breakfast_v2, observed_at="2026-12-22T15:30:00Z", complete=True, slices_dir=slices_dir,
    )

    ids = {it["item_id"] for it in merged["items"]}
    assert ids == {"1", "10", "20"}  # Discontinued Omelet (2) is GONE; Dinner Fajitas (20) SURVIVED!


def test_same_item_different_daypart_prices_emit_safe_menu_matcher_variants(tmp_path: Path):
    out = tmp_path / "variants-dd.json"
    slices_dir = tmp_path / "slices"
    scope = {"provider": "doordash", "restaurant_id": "999", "order_mode": "pickup"}

    lunch = _dd_doc("999", [_dd_item("50", "Pad Thai", 1299, "Lunch Noodles")])
    dinner = _dd_doc("999", [_dd_item("50", "Pad Thai", 1599, "Dinner Noodles")])

    publish_merged_slice(
        out, scope=scope, slice_id="menu:lunch", kind="menu", label="Lunch",
        document=lunch, observed_at="2026-12-21T17:00:00Z", complete=True, slices_dir=slices_dir,
    )
    merged, _, _ = publish_merged_slice(
        out, scope=scope, slice_id="menu:dinner", kind="menu", label="Dinner",
        document=dinner, observed_at="2026-12-21T22:00:00Z", complete=True, slices_dir=slices_dir,
    )

    assert len(merged["daypart_coverage"]["price_variants"]) == 1
    assert {it["item_id"] for it in merged["items"]} == {"50", "50@menu:lunch"}
    # Crucially: menu_matcher loads BOTH prices without raising Conflicting duplicate ID!
    loaded = load_menu(out, "thai-place", "doordash", "pickup")
    prices = {it.id: it.price_cents for it in loaded}
    assert prices == {"50": 1599, "50@menu:lunch": 1299}
    variant = next(it for it in loaded if it.id == "50@menu:lunch")
    assert variant.attributes["daypart_variant"] is True
    assert variant.attributes["canonical_source_item_id"] == "50"


def test_cross_cycle_price_drift_prefers_fresher_price_and_flags_older_slice(tmp_path: Path):
    out = tmp_path / "drift-dd.json"
    slices_dir = tmp_path / "slices"
    scope = {"provider": "doordash", "restaurant_id": "888", "order_mode": "pickup"}

    old_lunch = _dd_doc("888", [_dd_item("50", "Burger", 1000, "Burgers")])
    new_dinner = _dd_doc("888", [_dd_item("50", "Burger", 1150, "Burgers")])

    publish_merged_slice(
        out, scope=scope, slice_id="window:weekday_lunch", kind="window", label="Lunch",
        document=old_lunch, observed_at="2026-12-01T17:00:00Z", complete=True, slices_dir=slices_dir,
    )
    merged, _, _ = publish_merged_slice(
        out, scope=scope, slice_id="window:weekday_dinner", kind="window", label="Dinner",
        document=new_dinner, observed_at="2026-12-10T23:00:00Z", complete=True, slices_dir=slices_dir,
    )
    assert merged["daypart_coverage"]["price_variants"] == []
    assert merged["daypart_coverage"]["price_drift_slices"] == ["window:weekday_lunch"]
    loaded = load_menu(out, "burger", "doordash", "pickup")
    assert [(it.id, it.price_cents) for it in loaded] == [("50", 1150)]


def test_ubereats_and_grubhub_sectioned_merge_and_full_catalog_supersedes_live(tmp_path: Path):
    # Uber Eats: Monday Menu+Breakfast + Tuesday Taco Tuesday Specials + Sunday Brunch
    ue_out = tmp_path / "ubereats-menu.json"
    ue_slices = tmp_path / "ue-slices"
    ue_scope = {"provider": "ubereats", "restaurant_id": "1e7a6209-a410-5fc1-8cbc-63e633e272f6", "order_mode": "pickup"}

    shared_opts = [{"title": "Salsa", "min_permitted": 0, "max_permitted": 1, "options": [{"title": "Mild", "price_minor_units": 0}]}]
    mon_doc = _ue_doc(
        ue_scope["restaurant_id"],
        [
            {"menu_uuid": "m-all", "platform_section_id": "s-tacos", "name": "Tacos", "items": [
                {"platform_item_id": "t1", "name": "Corn Taco", "price_minor_units": 300, "option_tree_complete": True, "options": shared_opts},
            ]},
            {"menu_uuid": "m-bk", "platform_section_id": "s-bk", "name": "Breakfast", "items": [
                {"platform_item_id": "b1", "name": "Huevos", "price_minor_units": 1200, "option_tree_complete": True, "options": shared_opts},
            ]},
        ],
        captured_at="2026-12-21T17:00:00Z",
    )
    tue_doc = _ue_doc(
        ue_scope["restaurant_id"],
        [
            {"menu_uuid": "m-all", "platform_section_id": "s-tacos", "name": "Tacos", "items": [
                {"platform_item_id": "t1", "name": "Corn Taco", "price_minor_units": 300, "option_tree_complete": True, "options": shared_opts},
            ]},
            {"menu_uuid": "m-tue", "platform_section_id": "s-tue", "name": "Taco Tuesday Specials", "items": [
                {"platform_item_id": "tt1", "name": "$2 Street Taco", "price_minor_units": 200, "option_tree_complete": True, "options": shared_opts},
            ]},
        ],
        captured_at="2026-12-21T17:05:00Z",
    )

    publish_merged_slice(
        ue_out, scope=ue_scope, slice_id="live:lunch", kind="live", label="Monday Midday",
        document=mon_doc, observed_at="2026-12-21T17:00:00Z", complete=True, slices_dir=ue_slices,
    )
    ue_merged, _, _ = publish_merged_slice(
        ue_out, scope=ue_scope, slice_id="window:2026-12-22_750", kind="window", label="Taco Tuesday",
        document=tue_doc, observed_at="2026-12-21T17:05:00Z", complete=True, slices_dir=ue_slices,
    )
    assert ue_merged["daypart_coverage"]["slice_count"] == 2
    assert "option_groups_table" in ue_merged
    ue_loaded = load_menu(ue_out, "la-jali", "ubereats", "pickup")
    assert {it.id for it in ue_loaded} == {"t1", "b1", "tt1"}

    # Grubhub: partial live Lunch + Dinner, then full_catalog (hideUnavailableMenuItems=false) supersedes live slices!
    gh_out = tmp_path / "grubhub-menu.json"
    gh_slices = tmp_path / "gh-slices"
    gh_scope = {"provider": "grubhub", "restaurant_id": "10216288", "order_mode": "pickup"}
    gh_lunch = _gh_doc("10216288", [{"platform_section_id": "c-lunch", "name": "Lunch Specials", "items": [
        {"platform_item_id": "l1", "name": "Lunch General Tso", "price_text": "$10.50", "options_capture_status": "captured", "options": [{"group": "Rice", "options": [{"name": "Fried Rice"}]}]},
    ]}], captured_at="2026-12-21T18:00:00Z")
    gh_dinner = _gh_doc("10216288", [{"platform_section_id": "c-din", "name": "Family Dinner", "items": [
        {"platform_item_id": "d1", "name": "Dinner Combo", "price_text": "$15.50", "options_capture_status": "captured", "options": [{"group": "Rice", "options": [{"name": "Fried Rice"}]}]},
    ]}], captured_at="2026-12-21T23:00:00Z")
    gh_full = _gh_doc("10216288", [
        gh_lunch["menu"]["sections"][0],
        gh_dinner["menu"]["sections"][0],
    ], captured_at="2026-12-22T01:00:00Z")

    publish_merged_slice(gh_out, scope=gh_scope, slice_id="live:lunch", kind="live", label="Lunch", document=gh_lunch, observed_at="2026-12-21T18:00:00Z", complete=True, slices_dir=gh_slices)
    merged_2, _, _ = publish_merged_slice(gh_out, scope=gh_scope, slice_id="live:dinner", kind="live", label="Dinner", document=gh_dinner, observed_at="2026-12-21T23:00:00Z", complete=True, slices_dir=gh_slices)
    assert merged_2["daypart_coverage"]["slice_count"] == 2
    assert {it.id for it in load_menu(gh_out, "lucky-wok", "grubhub", "pickup")} == {"l1", "d1"}

    merged_full, _, gh_ledger = publish_merged_slice(
        gh_out, scope=gh_scope, slice_id="full_catalog", kind="full_catalog", label="Full Catalog",
        document=gh_full, observed_at="2026-12-22T01:00:00Z", complete=True, slices_dir=gh_slices,
    )
    assert merged_full["daypart_coverage"]["slice_count"] == 1
    assert len(gh_ledger["retired_slices"]) == 2
    assert all(r["retired_reason"] == "superseded_by_full_catalog" for r in gh_ledger["retired_slices"])


# ---------------------------------------------------------------------------
# 2. Slice TTL expiration & authoritative schedule removal
# ---------------------------------------------------------------------------

def test_slice_recheck_stale_and_expiration_and_authoritative_removal(tmp_path: Path):
    out = tmp_path / "ttl-dd.json"
    slices_dir = tmp_path / "slices"
    scope = {"provider": "doordash", "restaurant_id": "111", "order_mode": "pickup"}
    pol = RecheckPolicy(slice_recheck_days=14, slice_expire_days=30, authoritative_absence_retire_count=2)

    t0 = datetime(2026, 11, 1, 17, 0, tzinfo=timezone.utc)
    upsert_slice(
        out, scope=scope, slice_id="menu:lunch", kind="menu", label="Lunch",
        document=_dd_doc("111", [_dd_item("1", "Soup", 500, "Lunch")]),
        observed_at=t0, complete=True, slices_dir=slices_dir, menu_ids=["lunch"], policy=pol,
    )
    ledger = read_ledger(ledger_path(out), scope=scope)
    assert ledger["slices"]["menu:lunch"]["status"] == "active"

    # Day 20 -> stale (still retained for union, flagged needs_recheck)
    reconcile_slices(ledger, now=t0 + timedelta(days=20), policy=pol)
    assert ledger["slices"]["menu:lunch"]["status"] == "stale"
    assert ledger["slices"]["menu:lunch"]["needs_recheck"] is True

    # Authoritative schedule check #1 missing "lunch" -> tolerated once
    reconcile_slices(ledger, now=t0 + timedelta(days=21), authoritative_menu_ids={"dinner"}, policy=pol)
    assert "menu:lunch" in ledger["slices"]
    assert ledger["slices"]["menu:lunch"]["missing_from_schedule_count"] == 1

    # Authoritative schedule check #2 missing "lunch" -> retired early!
    reconcile_slices(ledger, now=t0 + timedelta(days=22), authoritative_menu_ids={"dinner"}, policy=pol)
    assert "menu:lunch" not in ledger["slices"]
    assert ledger["retired_slices"][-1]["retired_reason"] == "removed_from_authoritative_schedule"

    # Separate slice expires past 30d hard TTL
    upsert_slice(
        out, scope=scope, slice_id="window:old", kind="window", label="Old",
        document=_dd_doc("111", [_dd_item("2", "Taco", 400, "Tacos")]),
        observed_at=t0, complete=True, slices_dir=slices_dir, policy=pol,
    )
    ledger2 = read_ledger(ledger_path(out), scope=scope)
    reconcile_slices(ledger2, now=t0 + timedelta(days=31), policy=pol)
    assert "window:old" not in ledger2["slices"]
    assert ledger2["retired_slices"][-1]["retired_reason"] == "expired_ttl"


# ---------------------------------------------------------------------------
# 3. DoorDash canonical window grid, horizon handling, short-circuit & recheck policy
# ---------------------------------------------------------------------------

def _calendar(hours):
    """{"2026-12-23": ("15:00", "21:00")} -> 20-minute Detroit pickup slots by date."""
    tz = ZoneInfo("America/Detroit")
    out = {}
    for day, (first, last) in hours.items():
        at, end = (datetime.fromisoformat(f"{day}T{t}").replace(tzinfo=tz) for t in (first, last))
        slots = []
        while at < end:
            slots.append((at, at + timedelta(minutes=20)))
            at += timedelta(minutes=20)
        out[date.fromisoformat(day)] = slots
    return out


def _resolve(calendar, now=datetime(2026, 12, 22, 15, 0, tzinfo=timezone.utc), **kw):  # Tue 10:00 AM EST
    return resolve_canonical_doordash_windows(
        base_url="https://www.doordash.com/store/test-123/456/?pickup=true",
        reference_now=now, pickup_calendar=calendar, **kw,
    )


def test_doordash_late_tuesday_opening_does_not_hide_lunch_on_other_days():
    # El Asador opens at 4 PM on Tuesday and 11 AM Wednesday to Saturday.
    late, normal = ("16:00", "20:40"), ("11:00", "21:00")
    res = _resolve(_calendar({"2026-12-22": late, "2026-12-23": normal, "2026-12-24": normal, "2026-12-26": normal}))
    by_id = {w["window_id"]: w for w in res["runnable"]}
    assert by_id["weekday_lunch"]["local_date"] == "2026-12-23"
    assert by_id["weekday_lunch"]["label"] == "Wednesday 12:40"
    # The request uses the exact slot the store offers.
    assert "scheduled_min_time_utc=2026-12-23T17%3A40%3A00.000Z" in by_id["weekday_lunch"]["url"]
    assert "scheduled_max_time_utc=2026-12-23T18%3A00%3A00.000Z" in by_id["weekday_lunch"]["url"]
    assert by_id["weekend_brunch"]["label"] == "Saturday 11:20"
    # Every offered weekday is visited; closed Friday and the days past the calendar are recorded.
    assert {w["weekday"] for w in res["runnable"]} == {"Tuesday", "Wednesday", "Thursday", "Saturday"}
    closed = {w["window_id"]: w["dates_seen"] for w in res["pruned_closed"]}
    assert closed["friday_special"] == ["2026-12-25"]
    assert "weekday_early_breakfast" in closed and "weekday_late_night" in closed
    assert {w["window_id"]: w["next_eligible_date"] for w in res["deferred_horizon"]} == {
        "monday_special": "2026-12-24", "sunday_special": "2026-12-23"}


def test_doordash_day_checks_use_the_nearest_slot_and_skip_earlier_work():
    dinner = _calendar({"2026-12-22": ("17:00", "20:00"), "2026-12-23": ("17:00", "20:00")})
    res = _resolve(dinner)
    assert [(w["window_id"], w["label"], w["also_covers"]) for w in res["runnable"]] == [
        ("weekday_dinner", "Tuesday 18:20", ["tuesday_special"]),
        ("wednesday_special", "Wednesday 17:00", []),
    ]
    later = _resolve(dinner, already_checked={"weekday_dinner", "tuesday_special"})
    assert [w["window_id"] for w in later["runnable"]] == ["wednesday_special"]


def test_doordash_after_midnight_slots_do_not_count_as_the_next_day():
    # Level Zero stays open until 1:30 AM, so its calendar ends with a few Sunday-night slots dated Monday.
    now = datetime(2026, 12, 24, 2, 50, tzinfo=timezone.utc)  # Wed 9:50 PM EST
    res = _resolve(_calendar({"2026-12-27": ("11:00", "23:40"), "2026-12-28": ("00:00", "01:40")}), now=now)
    assert {w["weekday"] for w in res["runnable"]} == {"Sunday"}
    monday = next(w for w in res["deferred_horizon"] if w["window_id"] == "monday_special")
    assert (monday["target_date"], monday["next_eligible_date"]) == ("2026-12-28", "2026-12-24")


def test_doordash_todays_past_slots_are_deferred_and_a_missing_calendar_rules_nothing_out():
    night = datetime(2026, 12, 23, 3, 0, tzinfo=timezone.utc)  # Tue 10:00 PM EST
    res = _resolve(_calendar({"2026-12-22": ("11:00", "21:00"), "2026-12-23": ("11:00", "21:00")}), now=night)
    assert {w["weekday"] for w in res["runnable"]} == {"Wednesday"}
    tuesday = next(w for w in res["deferred_horizon"] if w["window_id"] == "tuesday_special")
    assert tuesday["target_date"] == "2026-12-29"
    blind = _resolve(None, now=night)
    assert blind["pruned_closed"] == []
    assert {"weekday_early_breakfast", "weekday_lunch", "weekend_brunch"} <= {w["window_id"] for w in blind["runnable"]}


def test_doordash_policy_checks_every_store_and_caches_finished_checks():
    now = datetime(2026, 12, 21, 19, 30, tzinfo=timezone.utc)  # Mon 2:30 PM EST
    dd_unknown = assess_doordash_dayparting(
        menu_list=[{"id": "1", "name": "Full Menu"}], section_names=["Appetizers", "Burgers"],
    )
    base_url = "https://www.doordash.com/store/test-1/1/?pickup=true"

    # Case 1: No paired providers -> MUST run canonical windows
    plan_default = plan_doordash_daypart_probes(
        base_url=base_url, reference_now=now, doordash_assessment=dd_unknown,
        paired_assessments=[], menu_list=[{"id": "1", "name": "Full Menu"}],
    )
    assert plan_default["action"] == "probe_canonical_windows"
    assert len(plan_default["canonical_windows"]["runnable"]) >= 5

    # Case 2: Tier-B only (Clover/Toast) with no positive signal -> STILL probes canonical windows!
    clover_unknown = assess_generic_pos_dayparting("clover", section_names=["Appetizers", "Burgers"], observed_at="2026-12-21T18:00:00Z")
    plan_tier_b = plan_doordash_daypart_probes(
        base_url=base_url, reference_now=now, doordash_assessment=dd_unknown,
        paired_assessments=[clover_unknown], menu_list=[{"id": "1", "name": "Full Menu"}],
    )
    assert plan_tier_b["action"] == "probe_canonical_windows"

    # Case 3: Fresh Tier-A (Uber Eats single-menu weekly hours) proves no_dayparting -> SHORT-CIRCUITS!
    ue_no_dp = assess_ubereats_dayparting(
        store_data={"hours": [{"dayRange": "Monday - Sunday", "sectionHours": [{"startTime": 660, "endTime": 1260, "sectionTitle": "Menu"}]}]},
        observed_at="2026-12-20T18:00:00Z",
    )
    assert ue_no_dp.verdict == "no_dayparting" and ue_no_dp.tier == "A"
    plan_skip = plan_doordash_daypart_probes(
        base_url=base_url, reference_now=now, doordash_assessment=dd_unknown,
        paired_assessments=[ue_no_dp], menu_list=[{"id": "1", "name": "Full Menu"}],
    )
    assert plan_skip["action"] == "skip_proven_no_dayparting"
    assert plan_skip["proof_providers"] == ["ubereats"]

    # Case 4: Same Tier-A proof is EXPIRED (>30d old) -> MUST recheck canonical windows!
    ue_stale = assess_ubereats_dayparting(
        store_data={"hours": [{"dayRange": "Monday - Sunday", "sectionHours": [{"startTime": 660, "endTime": 1260, "sectionTitle": "Menu"}]}]},
        observed_at="2026-11-01T18:00:00Z",
    )
    plan_expired = plan_doordash_daypart_probes(
        base_url=base_url, reference_now=now, doordash_assessment=dd_unknown,
        paired_assessments=[ue_stale], menu_list=[{"id": "1", "name": "Full Menu"}],
    )
    assert plan_expired["action"] == "probe_canonical_windows"
    assert "expired" in plan_expired["reason"]

    # Case 5: Tier-A says no_dayparting BUT Tier-B POS (BeyondMenu) has "Lunch Specials" -> positive signal WINS!
    bm_pos = assess_generic_pos_dayparting("beyondmenu", section_names=["Appetizers", "Lunch Specials"], observed_at="2026-12-21T18:00:00Z")
    plan_conflict = plan_doordash_daypart_probes(
        base_url=base_url, reference_now=now, doordash_assessment=dd_unknown,
        paired_assessments=[ue_no_dp, bm_pos], menu_list=[{"id": "1", "name": "Full Menu"}],
    )
    assert plan_conflict["action"] == "probe_canonical_windows"
    assert "beyondmenu" in plan_conflict["reason"]

    # Case 5b: Toast offers a menu only on Tuesdays (Level Zero's "$10 Tuesday") -> positive signal WINS too
    toast_pos = assess_generic_pos_dayparting("toast", section_names=["$10 meal"], timed_menus=["$10 Tuesday"])
    plan_toast = plan_doordash_daypart_probes(
        base_url=base_url, reference_now=now, doordash_assessment=dd_unknown,
        paired_assessments=[ue_no_dp, toast_pos], menu_list=[{"id": "1", "name": "Full Menu"}],
    )
    assert plan_toast["action"] == "probe_canonical_windows" and "toast" in plan_toast["reason"]

    # Case 6: Cached DD canonical probe within recheck TTL -> skips unless deferred window entered horizon!
    cached = {
        "last_probed_at": "2026-12-19T18:00:00Z",
        "has_dayparting": False,
        "probed_window_ids": [w.window_id for w in DOORDASH_CHECKS],
    }
    plan_cached = plan_doordash_daypart_probes(
        base_url=base_url, reference_now=now, doordash_assessment=dd_unknown,
        paired_assessments=[], menu_list=[{"id": "1", "name": "Full Menu"}],
        cached_probe_state=cached,
    )
    assert plan_cached["action"] == "fresh_probe_cached"

    # Case 7: Cached probe missed `tuesday_special` (previously deferred), and now on Mon Dec 21 Tue IS in horizon!
    cached_partial = {
        "last_probed_at": "2026-12-18T18:00:00Z",
        "has_dayparting": False,
        "probed_window_ids": [w.window_id for w in DOORDASH_CHECKS if w.window_id != "tuesday_special"],
    }
    plan_deferred = plan_doordash_daypart_probes(
        base_url=base_url, reference_now=now, doordash_assessment=dd_unknown,
        paired_assessments=[], menu_list=[{"id": "1", "name": "Full Menu"}],
        cached_probe_state=cached_partial,
    )
    assert plan_deferred["action"] == "probe_deferred_horizon_windows"
    assert [w["window_id"] for w in plan_deferred["canonical_windows"]["runnable"]] == ["tuesday_special"]

    # Case 8: Already-probed windows (like tuesday_special on Tuesday afternoon) must NOT reappear in deferred_horizon
    tue_afternoon = datetime(2026, 12, 22, 18, 0, tzinfo=timezone.utc)  # Tue 1:00 PM EST
    cached_missing_weekend = {
        "last_probed_at": "2026-12-22T04:30:00Z",
        "has_dayparting": False,
        "probed_window_ids": [w.window_id for w in DOORDASH_CHECKS if w.window_id != "weekend_brunch"],
    }
    plan_weekend = plan_doordash_daypart_probes(
        base_url=base_url, reference_now=tue_afternoon, doordash_assessment=dd_unknown,
        paired_assessments=[], menu_list=[{"id": "1", "name": "Full Menu"}],
        cached_probe_state=cached_missing_weekend,
    )
    assert plan_weekend["action"] == "probe_deferred_horizon_windows"
    assert [w["window_id"] for w in plan_weekend["canonical_windows"]["runnable"]] == ["weekend_brunch"]
    assert plan_weekend["canonical_windows"]["deferred_horizon"] == []


def test_ubereats_missing_menu_windows_computes_taco_tuesday_and_brunch():
    hours = [
        {"dayRange": "Monday", "sectionHours": [{"startTime": 600, "endTime": 900, "sectionTitle": "Breakfast"}, {"startTime": 600, "endTime": 1245, "sectionTitle": "Menu"}]},
        {"dayRange": "Tuesday", "sectionHours": [{"startTime": 660, "endTime": 1080, "sectionTitle": "Taco Tuesday Specials"}, {"startTime": 600, "endTime": 1245, "sectionTitle": "Menu"}]},
        {"dayRange": "Sunday", "sectionHours": [{"startTime": 660, "endTime": 900, "sectionTitle": "Brunch"}, {"startTime": 600, "endTime": 1245, "sectionTitle": "Menu"}]},
    ]
    now = datetime(2026, 12, 21, 19, 30, tzinfo=timezone.utc)  # Mon 2:30 PM EST
    missing = ubereats_missing_menu_windows(hours, active_menu_titles={"Menu", "Breakfast"}, reference_now=now)
    by_title = {m["menu_title"]: m for m in missing}
    assert set(by_title) == {"Taco Tuesday Specials", "Brunch"}
    assert by_title["Taco Tuesday Specials"]["date"] == "2026-12-22"
    assert by_title["Brunch"]["date"] == "2026-12-27"
    url = build_ubereats_scheduled_url(
        "https://www.ubereats.com/store/la-jalisciense-taylor/HnpiCaQQX8GMvGPmM-Jy9g",
        by_title["Taco Tuesday Specials"]["date"],
        by_title["Taco Tuesday Specials"]["start_min"],
        by_title["Taco Tuesday Specials"]["end_min"],
    )
    assert "diningMode=PICKUP" in url and "d=2026-12-22" in url and "ps=1" in url


# ---------------------------------------------------------------------------
# 4. Real Sprint-32 offline artifact replay check (when artifacts exist locally)
# ---------------------------------------------------------------------------

def test_real_sprint32_daypart_assessment_replay():
    ue_lw_files = sorted((ROOT / "external-data/menu-scraping/lucky_wok_garden_city/menus/pickup/raw").glob("*/store-start.json"))
    dd_lj_hist = ROOT / "external-data/menu-scraping/doordash_spike/la-jali-taylor-pickup-poisson-incremental-harvest.discovery-history.json"
    if not ue_lw_files or not dd_lj_hist.exists():
        pytest.skip("Local Sprint-32 artifacts not present")

    raw = json.loads(ue_lw_files[0].read_text())
    resp = raw.get("response") or {}
    body = json.loads(resp["body"]) if isinstance(resp.get("body"), str) else resp.get("body")
    lw_assessment = assess_ubereats_dayparting(store_data=(body or {}).get("data"))
    assert lw_assessment.verdict == "confirmed_dayparting"
    assert "Lunch Menu" in lw_assessment.menu_names

    dd_lj = assess_doordash_dayparting(history=json.loads(dd_lj_hist.read_text()))
    assert dd_lj.verdict == "confirmed_dayparting"
    assert "Breakfast" in dd_lj.daypart_categories


def test_ubereats_harvest_metrics_accepts_verified_merged_menu_and_rejects_tampered_slice(tmp_path: Path):
    import ubereats_harvest_state as ue_state
    from menu_capture_storage import atomic_json

    store_uuid = "1e7a6209-a410-5fc1-8cbc-63e633e272f6"
    url = f"https://www.ubereats.com/store/test/{store_uuid}"
    req_body = {"storeUuid": store_uuid, "diningMode": "PICKUP", "time": {"asap": True}}
    context = {
        "order_mode": "pickup",
        "store_uuid": store_uuid,
        "request_body": req_body,
        "query_key": ["getStoreV1", req_body, {"diningMode": "PICKUP", "deliveryTime": {"asap": True}}],
    }

    def _raw_store(menu_uuid: str, title: str, sec_uuid: str, sec_title: str, item_id: str, item_title: str, price: int) -> dict:
        return {
            "request_body": req_body,
            "response": {
                "body": {
                    "status": "success",
                    "data": {
                        "uuid": store_uuid,
                        "title": "Test Kitchen",
                        "currencyCode": "USD",
                        "shouldRenderAllItems": True,
                        "catalogSectionPagingInfo": {},
                        "sections": [{"uuid": menu_uuid, "title": title, "subtitle": "", "subsectionUuids": [sec_uuid]}],
                        "catalogSectionsMap": {
                            menu_uuid: [{
                                "catalogSectionUUID": sec_uuid,
                                "payload": {
                                    "type": "standardItemsPayload",
                                    "standardItemsPayload": {
                                        "title": {"text": sec_title},
                                        "sectionUUID": menu_uuid,
                                        "paginationEnabled": False,
                                        "catalogItems": [{
                                            "uuid": item_id, "title": item_title, "price": price,
                                            "sectionUuid": menu_uuid, "subsectionUuid": sec_uuid,
                                            "hasCustomizations": False, "isAvailable": True, "isSoldOut": False,
                                        }],
                                    },
                                },
                            }]
                        },
                    },
                }
            },
        }

    # Build raw dinner store & option artifact for active dinner pass
    import ubereats_capture as ue_cap
    dinner_raw = _raw_store("m-din", "Dinner", "s-din", "Dinner Mains", "item-din", "Steak", 2200)
    dinner_sections, _ = ue_cap.inventory(dinner_raw["response"]["body"]["data"], "pickup")
    dinner_item = dinner_sections[0]["items"][0]

    item_raw_artifact = atomic_json(
        tmp_path / "item-din.json",
        {
            "endpoint": "getMenuItemV1",
            "request_body": {
                "storeUuid": store_uuid, "diningMode": "PICKUP", "time": {"asap": True},
                "sectionUuid": "m-din", "subsectionUuid": "s-din", "menuItemUuid": "item-din",
            },
            "response": {
                "http_status": 200,
                "body": {"status": "success", "data": {"uuid": "item-din", "title": "Steak", "price": 2200, "sectionUuid": "m-din", "subsectionUuid": "s-din", "hasCustomizations": False, "customizationsList": []}},
            },
        },
    )
    dinner_item.update(option_tree_complete=True, options_capture_status="captured", options=[], options_raw_artifact=item_raw_artifact)

    # Publish lunch slice first, then dinner slice via publish_merged_slice
    menu_path = tmp_path / "ubereats-menu.json"
    slices_dir = tmp_path / "daypart-slices"
    lunch_raw = _raw_store("m-lun", "Lunch", "s-lun", "Lunch Specials", "item-lun", "Lunch Bowl", 1100)
    lunch_sections, _ = ue_cap.inventory(lunch_raw["response"]["body"]["data"], "pickup")
    lunch_sections[0]["items"][0].update(option_tree_complete=True, options_capture_status="captured", options=[], options_raw_artifact=item_raw_artifact)

    lunch_doc = {
        "source": "ubereats", "order_mode": "pickup", "order_mode_verified": True,
        "restaurant": {"name": "Test Kitchen", "platform_restaurant_id": store_uuid, "url": url},
        "request_context": context, "menu": {"sections": lunch_sections},
        "extraction_notes": {"complete": True},
    }
    dinner_doc = {
        "source": "ubereats", "order_mode": "pickup", "order_mode_verified": True,
        "restaurant": {"name": "Test Kitchen", "platform_restaurant_id": store_uuid, "url": url},
        "request_context": context, "menu": {"sections": dinner_sections},
        "extraction_notes": {"complete": True},
    }
    scope = {"provider": "ubereats", "restaurant_id": store_uuid, "order_mode": "pickup"}
    publish_merged_slice(menu_path, scope=scope, slice_id="live:lunch", kind="live", label="Lunch", document=lunch_doc, observed_at="2026-12-21T17:00:00Z", complete=True, slices_dir=slices_dir)
    _, merged_receipt, _ = publish_merged_slice(menu_path, scope=scope, slice_id="live:dinner", kind="live", label="Dinner", document=dinner_doc, observed_at="2026-12-21T22:00:00Z", complete=True, slices_dir=slices_dir)

    store_start = atomic_json(tmp_path / "store-start.json", dinner_raw)
    store_end = atomic_json(tmp_path / "store-end.json", dinner_raw)
    accepted_disc = atomic_json(tmp_path / "accepted-discovery.json", {
        "complete": True, "context": context, "sections": dinner_sections,
        "store_start": store_start, "store_end": store_end,
    })
    dkey = ue_state.item_key(context, dinner_item)
    state_path = tmp_path / "ubereats-harvest-state.json"
    atomic_json(state_path, {
        "schema_version": 1, "scope": {"store_uuid": store_uuid, "order_mode": "pickup"},
        "source_url": url, "complete": True, "active_batch": None, "history": [],
        "entries": {dkey: {"key": dkey, "status": "captured", "raw_artifact": item_raw_artifact}},
        "accepted_discovery": accepted_disc, "latest_discovery": accepted_disc,
        "accepted_menu": merged_receipt,
    })

    metrics = ue_state.harvest_metrics(state_path, mode="pickup")
    assert metrics["artifact_complete"] is True

    # Tampering with a slice receipt breaks hash verification -> artifact_complete becomes False!
    lunch_slice_file = Path(json.loads(menu_path.read_text())["daypart_coverage"]["slices"][0]["receipt"]["path"])
    lunch_slice_file.write_text('{"tampered": true}\n')
    metrics_bad = ue_state.harvest_metrics(state_path, mode="pickup")
    assert metrics_bad["artifact_complete"] is False


# ---------------------------------------------------------------------------
# 5. End-to-end active daypart capture wiring (Grubhub, Uber Eats, DoorDash)
# ---------------------------------------------------------------------------

def test_grubhub_full_catalog_supplement_captures_hidden_dayparts_and_publishes_full_catalog(tmp_path: Path, monkeypatch):
    import argparse
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "gh_v2_daypart",
        ROOT / ".agents/skills/grubhub-menu-scraper-v2/scripts/scrape_grubhub_menu.py",
    )
    gh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gh)

    rest_id = "10216288"
    url = f"https://www.grubhub.com/restaurant/lucky-wok/{rest_id}"
    full_catalog_payload = {
        "restaurant": {
            "menu_category_list": [
                {
                    "id": "cat-din", "name": "Family Dinner", "available": True,
                    "menu_item_list": [{"id": "101", "name": "Dinner Combo", "description": "Dinner", "price": {"amount": 1595, "styled_text": {"text": "$15.95"}}, "available": True}],
                },
                {
                    "id": "cat-lun", "name": "Lunch Specials", "available": False,
                    "menu_item_list": [{"id": "202", "name": "Lunch General Tso", "description": "Lunch", "price": {"amount": 1095, "styled_text": {"text": "$10.95"}}, "available": False}],
                },
            ]
        }
    }

    class FakeClient:
        proxy = {"host": "proxy.test", "port": 8000, "username": "u", "password": "p"}
        route_verified = True
        def __init__(self, *a, **kw):
            self.step = 0
            self.fc_called = False
        def health(self): return True
        def open_tab(self, *a, **kw): return "tab-1"
        def wait(self, *a, **kw): pass
        def dismiss_modal(self, *a, **kw): pass
        def screenshot(self, *a, **kw): return b""
        def scroll(self, *a, **kw): self.step += 1
        def close_tab(self, *a, **kw): pass
        def close_session(self, *a, **kw): pass
        def evaluate(self, tab, js):
            if js == gh.CATEGORY_TABS_JS:
                return ["Family Dinner"]
            if js == gh.SCROLL_STATE_JS:
                return {"y": 1000, "height": 1000, "total": 2000, "max_y": 1000}
            if js == gh.EXTRACT_JS:
                return [{"id": "101", "name": "Dinner Combo", "category_id": "cat-din", "category_name": "Family Dinner", "price": "$15.95"}]
            if "hideUnavailableMenuItems" in js and "/restaurants/" in js:
                self.fc_called = True
                return {"available": True, "status": 200, "url": f"https://api-gtm.grubhub.com/restaurants/{rest_id}?hideUnavailableMenuItems=false", "body": json.dumps(full_catalog_payload)}
            raise AssertionError(f"Unexpected JS: {js[:120]}")

    captured_ids = []
    def fake_capture_options(client, tab, item, raw_dir=None, expected_mode=None):
        captured_ids.append((item["id"], bool(item.get("daypart_unavailable_now"))))
        return {
            "status": "captured", "method": "menu_item_api", "scope": "all_returned_configurations",
            "option_tree_complete": True,
            "option_groups": [{"group": "Rice", "options": [{"name": "Fried Rice"}]}],
            "request_context": {"locationMode": "PICKUP", "hideUnavailableMenuItems": "false" if item.get("daypart_unavailable_now") else "true"},
        }

    monkeypatch.setattr(gh, "CamoufoxRestClient", FakeClient)
    monkeypatch.setattr(gh, "capture_options", fake_capture_options)
    monkeypatch.setattr(gh, "select_order_mode", lambda *a, **kw: {"mode": "pickup"})
    monkeypatch.setattr(gh, "ROOT", tmp_path)
    monkeypatch.setattr(gh.time, "sleep", lambda _: None)

    args = argparse.Namespace(
        url=url, sources_file=None, restaurant_slug="lucky_wok", restaurant_name="Lucky Wok",
        latitude=42.2, longitude=-83.3, timezone="America/Detroit", address="",
        server="http://service", user="u", max_stalls=1, max_scrolls=5,
        no_options=False, max_option_items=0, no_resume=False, order_mode="pickup",
        include_unavailable_dayparts=True, pacing="fast",
    )
    gh.scrape(args)

    # Both visible dinner item (101) AND hidden lunch item (202, flagged daypart_unavailable_now=True) were captured!
    assert ("101", False) in captured_ids
    assert ("202", True) in captured_ids
    out = tmp_path / "external-data/menu-scraping/lucky_wok/pickup/menus/grubhub-menu-lucky_wok.json"
    doc = json.loads(out.read_text())
    assert doc["daypart_coverage"]["slices"][0]["kind"] == "full_catalog"
    fc_file = tmp_path / "external-data/menu-scraping/lucky_wok/pickup/menus/raw/grubhub-full-catalog.json"
    assert fc_file.exists()
    fc_meta = json.loads(fc_file.read_text())
    assert len(fc_meta["categories"]) == 2
    loaded = load_menu(out, "lucky-wok", "grubhub", "pickup")
    assert {it.id for it in loaded} == {"101", "202"}


def test_ubereats_scheduled_daypart_sweep_unlocks_and_merges_hidden_menus(tmp_path: Path, monkeypatch):
    import scrape_ubereats_menu as ue_scraper
    import ubereats_capture as ue_cap
    from menu_capture_control import Pacing

    store_uuid = "1e7a6209-a410-5fc1-8cbc-63e633e272f6"
    url = f"https://www.ubereats.com/store/la-jali/{store_uuid}"
    req_body = {"storeUuid": store_uuid, "diningMode": "PICKUP", "time": {"asap": True}, "cbType": "EATER_ENDORSED"}
    context = {"order_mode": "pickup", "store_uuid": store_uuid, "request_body": req_body, "query_key": ["getStoreV1", req_body, {"diningMode": "PICKUP"}]}

    primary_store = {
        "uuid": store_uuid, "title": "La Jali", "currencyCode": "USD",
        "shouldRenderAllItems": True, "catalogSectionPagingInfo": {},
        "sections": [{"uuid": "m-all", "title": "Menu", "subtitle": "10:00 AM - 8:45 PM", "subsectionUuids": ["s-tacos"]}],
        "hours": [
            {"dayRange": "Monday", "sectionHours": [{"startTime": 600, "endTime": 1245, "sectionTitle": "Menu"}]},
            {"dayRange": "Tuesday", "sectionHours": [
                {"startTime": 600, "endTime": 1245, "sectionTitle": "Menu"},
                {"startTime": 660, "endTime": 1080, "sectionTitle": "Taco Tuesday Specials"},
            ]},
        ],
        "catalogSectionsMap": {
            "m-all": [{"catalogSectionUUID": "s-tacos", "payload": {"type": "standardItemsPayload", "standardItemsPayload": {
                "title": {"text": "Tacos"}, "sectionUUID": "m-all", "paginationEnabled": False,
                "catalogItems": [{"uuid": "it-1", "title": "Corn Taco", "price": 300, "sectionUuid": "m-all", "subsectionUuid": "s-tacos", "hasCustomizations": False, "isAvailable": True, "isSoldOut": False}],
            }}}]
        },
    }
    tue_store = {
        **primary_store,
        "sections": [
            *primary_store["sections"],
            {"uuid": "m-tue", "title": "Taco Tuesday Specials", "subtitle": "11:00 AM - 6:00 PM", "subsectionUuids": ["s-tue"]},
        ],
        "catalogSectionsMap": {
            **primary_store["catalogSectionsMap"],
            "m-tue": [{"catalogSectionUUID": "s-tue", "payload": {"type": "standardItemsPayload", "standardItemsPayload": {
                "title": {"text": "Taco Tuesday"}, "sectionUUID": "m-tue", "paginationEnabled": False,
                "catalogItems": [{"uuid": "it-tt", "title": "$2 Street Taco", "price": 200, "sectionUuid": "m-tue", "subsectionUuid": "s-tue", "hasCustomizations": False, "isAvailable": True, "isSoldOut": False}],
            }}}],
        },
    }

    posted_bodies = []
    def fake_post_read(client, tab, endpoint, body):
        posted_bodies.append((endpoint, body))
        if endpoint == "getStoreV1":
            assert body["time"].get("scheduled") is True and "asap" not in body["time"]
            return {"endpoint": "getStoreV1", "request_body": body, "response": {"http_status": 200, "body": {"status": "success", "data": tue_store}}}
        if endpoint == "getMenuItemV1":
            return {"endpoint": "getMenuItemV1", "request_body": body, "response": {"http_status": 200, "body": {"status": "success", "data": {
                "uuid": body["menuItemUuid"], "title": "$2 Street Taco", "price": 200,
                "sectionUuid": body["sectionUuid"], "subsectionUuid": body["subsectionUuid"],
                "hasCustomizations": False, "customizationsList": [],
            }}}}
        raise AssertionError(endpoint)

    monkeypatch.setattr(ue_cap, "post_read", fake_post_read)

    menu_path = tmp_path / "ubereats-menu.json"
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    primary_sections, _ = ue_cap.inventory(primary_store, "pickup")
    primary_sections[0]["items"][0].update(option_tree_complete=True, options_capture_status="captured", options=[])
    primary_doc = {
        "source": "ubereats", "order_mode": "pickup", "order_mode_verified": True,
        "restaurant": {"name": "La Jali", "platform_restaurant_id": store_uuid, "url": url},
        "request_context": context, "menu": {"sections": primary_sections},
        "extraction_notes": {"complete": True},
    }
    publish_merged_slice(
        menu_path, scope={"provider": "ubereats", "restaurant_id": store_uuid, "order_mode": "pickup"},
        slice_id="live:afternoon", kind="live", label="Live Afternoon", document=primary_doc,
        observed_at="2026-12-21T21:00:00Z", complete=True, slices_dir=tmp_path / "daypart-slices",
    )

    state = {"entries": {}}
    notes = {"capture_id": "cap-1", "captured_at": "2026-12-21T21:00:00Z"}
    summary = ue_scraper.sweep_scheduled_dayparts(
        object(), "tab-1", primary_store, context, "pickup", menu_path, state, raw_dir,
        Pacing({"item": 0, "retry": 0}), "America/Detroit", notes, url,
    )

    assert summary["missing_menus_planned"] == 1
    assert len(summary["captured_slices"]) == 1
    assert summary["captured_slices"][0]["new_items_captured"] == 1
    # Never re-fetched the already-captured all-day Corn Taco (it-1); only fetched Taco Tuesday item (it-tt)!
    item_calls = [b["menuItemUuid"] for ep, b in posted_bodies if ep == "getMenuItemV1"]
    assert item_calls == ["it-tt"]
    loaded = load_menu(menu_path, "la-jali", "ubereats", "pickup")
    assert {it.id for it in loaded} == {"it-1", "it-tt"}


def test_doordash_sweep_checks_offered_days_remembers_them_and_runs_multimenu(tmp_path: Path, monkeypatch):
    import spike_doordash_network_capture as dd
    from menu_capture_control import Pacing

    # 1. Setup a fake menu-scraping root where Uber Eats has no timed menus
    scraping_root = tmp_path / "menu-scraping"
    ue_dir = scraping_root / "plain_burger_taylor/menus/pickup"
    ue_dir.mkdir(parents=True)
    (ue_dir / "ubereats-daypart-assessment.json").write_text(json.dumps({
        "provider": "ubereats", "verdict": "no_dayparting", "tier": "A",
        "observed_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "reasons": ["ubereats_single_menu_in_weekly_hours"],
    }))

    out_skip = tmp_path / "plain-burger-taylor-pickup-poisson-incremental-harvest.json"
    base_item = _dd_item("1", "Burger", 1000, "Burgers")
    publish_merged_slice(
        out_skip, scope={"provider": "doordash", "restaurant_id": "555", "order_mode": "pickup"},
        slice_id="live:lunch", kind="live", label="Live Lunch",
        document=_dd_doc("555", [base_item]), observed_at="2026-12-21T17:00:00Z", complete=True,
        slices_dir=tmp_path / "skip-slices",
    )

    def slot(day, start, end):
        at = [datetime.fromisoformat(f"{day}T{t}").replace(tzinfo=ZoneInfo("America/Detroit")) for t in (start, end)]
        return {"display_string": "-".join(f"{t:%I:%M %p}".lstrip("0") for t in at),
                "range_min": at[0].isoformat(), "range_max": at[1].isoformat()}

    tomorrow, next_day = ((datetime.now(ZoneInfo("America/Detroit")) + timedelta(days=i)).date() for i in (1, 2))
    days = [{"day_timestamp": {"year": d.year, "month": d.month, "day": d.day},
             "time_windows": [slot(d, "12:40", "13:00"), slot(d, "18:20", "18:40")]} for d in (tomorrow, next_day)]

    class Page:
        route_verified = True
        calendar = {"available_days": days}

        def evaluate(self, tab_id, expression):
            if expression == "location.href":
                return "https://www.doordash.com/store/plain-burger-555/99/?pickup=true"
            assert "store_id=555" in expression and "fulfillment_type=PICKUP" in expression
            return self.calendar

    nav_urls = []
    def same_menu(client, tab_id, target_url, store_id):
        nav_urls.append(target_url)
        return [{"item_id": "1", "name": "Burger", "card_price": "$10.00", "section": "Burgers", "sections": ["Burgers"]}], {}
    monkeypatch.setattr(dd, "_navigate_and_read_doordash_feed", same_menu)
    monkeypatch.setattr(dd, "fetch_item_page", lambda *a, **kw: pytest.fail("Nothing new to fetch"))

    def sweep(client):
        nav_urls.clear()
        return dd.sweep_doordash_dayparts(
            client=client, tab_id="t1",
            output_path=out_skip, store_url="https://www.doordash.com/store/plain-burger-555/99/?pickup=true",
            live_url="https://www.doordash.com/store/plain-burger-555/99/?pickup=true",
            store_id="555", fulfillment_type="Pickup",
            discovery={"observed_sections": {"Burgers": 1}, "structured": {"menu_id": "99", "menu_list": [{"id": "99", "name": "Full Menu"}], "display_open_hours": "4:00 PM - 9:00 PM"}},
            results_by_id={"1": base_item}, query="q", pacer=Pacing({}),
            restaurant_slug="plain-burger-taylor", menu_scraping_root=scraping_root,
        )

    # Uber Eats alone exempts the store...
    skipped = sweep(Page())
    assert skipped["action"] == "skip_proven_no_dayparting" and nav_urls == []

    # ...until Toast is seen offering a menu only on some days.
    toast = scraping_root / "toast_spike"
    toast.mkdir()
    (toast / "plain-burger-taylor-harvest.json").write_text(json.dumps({"result": [{"name": "Burger", "category": "Burgers"}]}))
    (toast / "plain-burger-taylor-harvest.json.dayparts.json").write_text(json.dumps({
        "probe_state": {"timed_menus": {"$10 Tuesday": ["Tuesday 12:45"]}}}))

    # A failed calendar read is reported, and its unconfirmed times do not count as checked.
    broken = Page()
    broken.calendar = {"error": "calendar_unavailable", "status": 503}
    blind = sweep(broken)
    assert nav_urls and blind["probed_window_ids"] == [] and blind["pickup_calendar"] is None
    assert blind["errors"][0]["reason"].startswith("pickup_calendar_unavailable")

    # Both offered days are visited.
    checked = sweep(Page())
    assert checked["errors"] == [] and set(checked["pickup_calendar"]) == {str(tomorrow), str(next_day)}
    seen_days = {f"{d:%A}".lower() + "_special" for d in (tomorrow, next_day)}
    assert seen_days <= set(checked["probed_window_ids"])
    assert {t["local_date"] for t in checked["times_checked"]} >= {str(tomorrow), str(next_day)}

    # A second visit repeats nothing and remembers what the first one did.
    again = sweep(Page())
    assert nav_urls == [] and again["action"] == "fresh_probe_cached"
    assert again["probed_window_ids"] == checked["probed_window_ids"]
    assert again["times_checked"] == checked["times_checked"]

    # 2. Multi-menu + canonical probe test (Eve's Sushi / La Jali style): no Tier-A exemption -> traverses extra menu AND canonical windows, fetching itemPage ONLY for delta items!
    out_multi = tmp_path / "eves-sushi-pickup-poisson-incremental-harvest.json"
    lunch_item = _dd_item("10", "Edamame", 650, "Appetizers")
    publish_merged_slice(
        out_multi, scope={"provider": "doordash", "restaurant_id": "25157501", "order_mode": "pickup"},
        slice_id="menu:109680146", kind="menu", label="Lunch Schedule",
        document=_dd_doc("25157501", [lunch_item]), observed_at="2026-12-21T17:00:00Z", complete=True,
        slices_dir=tmp_path / "multi-slices", menu_ids=["109680146"],
    )

    probed_urls = []
    def fake_nav(client, tab_id, target_url, store_id):
        probed_urls.append(target_url)
        if "/109549231/" in target_url:
            return [
                {"item_id": "10", "name": "Edamame", "card_price": "$6.50", "section": "Appetizers", "sections": ["Appetizers"]},
                {"item_id": "20", "name": "Steak Hibachi Dinner", "card_price": "$27.95", "section": "Hibachi", "sections": ["Hibachi"]},
            ], {"menu_id": "109549231"}
        # Canonical window returns only already-seen items (0 delta -> 0 itemPage calls!)
        return [
            {"item_id": "10", "name": "Edamame", "card_price": "$6.50", "section": "Appetizers", "sections": ["Appetizers"]},
        ], {"menu_id": "109680146"}

    fetched_item_pages = []
    def fake_fetch_item(client, tab_id, store_id, item_id, query, fulfillment_type="Pickup"):
        fetched_item_pages.append(item_id)
        return {
            "ok": True,
            "item_page": _dd_item(item_id, "Steak Hibachi Dinner", 2795, "Hibachi")["item_page"],
            "diagnostic": {"outcome": "success", "retryable": False},
        }

    monkeypatch.setattr(dd, "_navigate_and_read_doordash_feed", fake_nav)
    monkeypatch.setattr(dd, "fetch_item_page", fake_fetch_item)

    probe_multi = dd.sweep_doordash_dayparts(
        client=broken, tab_id="t1",
        output_path=out_multi, store_url="https://www.doordash.com/store/eves-sushi-25157501/109680146/?pickup=true",
        live_url="https://www.doordash.com/store/eves-sushi-25157501/109680146/?pickup=true",
        store_id="25157501", fulfillment_type="Pickup",
        discovery={
            "observed_sections": {"Appetizers": 1},
            "structured": {
                "menu_id": "109680146",
                "menu_name": "Lunch Schedule",
                "display_open_hours": "12:00 PM - 8:30 PM",
                "menu_list": [
                    {"id": "109680146", "name": "Lunch Schedule"},
                    {"id": "109549231", "name": "Dinner Schedule"},
                ],
            },
        },
        results_by_id={"10": lunch_item}, query="q", pacer=dd.Pacer("fast"),
        restaurant_slug="eves-sushi-woodhaven", menu_scraping_root=scraping_root,
    )

    assert "menu:109549231" in probe_multi["menus_captured"]
    assert any("/109549231/" in u for u in probed_urls)
    assert any("scheduled_min_time_utc=" in u for u in probed_urls)
    # Reused Edamame ("10") from results_by_id -> ONLY fetched itemPage for new Dinner item ("20")!
    assert fetched_item_pages == ["20"]
    assert probe_multi["has_dayparting"] is True
    loaded_dd = load_menu(out_multi, "eves", "doordash", "pickup")
    assert {it.id for it in loaded_dd} == {"10", "20"}


def test_collect_paired_daypart_assessments_reads_real_sprint32_directory():
    from menu_daypart_policy import collect_paired_daypart_assessments
    scraping_root = ROOT / "external-data/menu-scraping"
    if not (scraping_root / "lucky_wok_garden_city").exists():
        pytest.skip("Local Sprint-32 artifacts not present")
    assessments = collect_paired_daypart_assessments("lucky_wok_garden_city", menu_scraping_root=scraping_root, order_mode="pickup")
    by_prov = {a.provider: a for a in assessments}
    assert "ubereats" in by_prov
    assert by_prov["ubereats"].verdict == "confirmed_dayparting"
    assert by_prov["ubereats"].tier == "A"
    assert "Lunch Menu" in by_prov["ubereats"].menu_names


def test_navigate_and_read_doordash_feed_resets_collection_before_reading(monkeypatch):
    import spike_doordash_network_capture as dd

    calls = []
    class FakeClient:
        route_verified = True
        def _post(self, path, payload):
            calls.append(("post", path, payload))
            return {}
        def evaluate(self, tab_id, expr):
            calls.append(("eval", expr == dd.RESET_COLLECTION_JS))
            return {"reset": True}

    url = "https://www.doordash.com/store/test-123/456/?pickup=true"
    monkeypatch.setattr(dd, "wait_for_initial_menu_render", lambda c, t, **kw: ({"url": url}, {"outcome": "menu_cards_rendered"}))
    def fake_read(c, t, live, initial):
        calls.append(("read_feed", live))
        return ([{"item_id": "1", "name": "Taco"}], {"menu_id": "456"})
    monkeypatch.setattr(dd, "read_store_feed", fake_read)

    items, ev = dd._navigate_and_read_doordash_feed(FakeClient(), "tab-1", url, "123")
    assert items == [{"item_id": "1", "name": "Taco"}]
    assert calls == [
        ("post", "/tabs/tab-1/navigate", {"url": url}),
        ("eval", True),
        ("read_feed", url),
    ]


