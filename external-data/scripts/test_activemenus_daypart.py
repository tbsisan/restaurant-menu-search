"""Offline unit and end-to-end tests for ActiveMenus daypart discovery, cross-shift reuse, and slice merging."""
from __future__ import annotations

import copy
from datetime import datetime, time as dt_time, timedelta, timezone
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parents[1]
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from activemenus_browser import Browser, prove_context
from activemenus_contract import SCHEMA, SourceError, storefront
from activemenus_daypart import (
    assess_activemenus_dayparting,
    compare_activemenus_catalogs,
    daypart_assessment_path,
    daypart_slices_dir,
    identify_context_shift,
    inspect_catalog_daypart_signals,
    merge_activemenus_slices,
    parse_declared_shifts,
    plan_activemenus_shift_probes,
    publish_merged_activemenus_slice,
)
from activemenus_lifecycle import (
    batch_progress,
    detail_item_fingerprint,
    prove_detail,
    reusable_across_scopes,
    validate_publication,
)
from menu_capture_control import Pacing
from menu_capture_storage import atomic_json
from menu_daypart_merge import ledger_path, load_active_slice_documents, read_ledger
from menu_daypart_policy import DEFAULT_POLICY, RecheckPolicy
from menu_matcher.adapters import load_menu
from menu_matcher.engine import option_text
import orchestrate_activemenus_harvests as orch
import orchestrate_menu_harvests as fleet
from parse_activemenus_menu import (
    compact_activemenus_document,
    expand_activemenus_document,
    parse_catalog,
    parse_detail,
    parse_publication,
    parse_restaurant,
    source_body,
)
import scrape_activemenus_menu as scraper

TZ = ZoneInfo("America/Detroit")
RESTAURANT_ID = "83622"
TARGET_URL = f"https://www.fivestar.express/glue/express/{RESTAURANT_ID}?pickup=true"
TARGET = storefront(TARGET_URL)
ADDRESS_DISPLAY = "Pickup at 3851 Fort St, Wyandotte, MI 48192"


def _std_hours(*, breakfast=False, lunch=("11:00", "16:00"), dinner=("16:00", "21:00"), weekend_breakfast=False):
    days = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
    out = {}
    for d in days:
        b_open, b_close = ("07:00", "11:00") if (breakfast or (weekend_breakfast and d in ("Saturday", "Sunday"))) else ("", "")
        l_open, l_close = lunch if lunch else ("", "")
        d_open, d_close = dinner if dinner else ("", "")
        out[d] = [
            {"shiftName": "Breakfast", "openTime": b_open, "closeTime": b_close},
            {"shiftName": "Lunch", "openTime": l_open, "closeTime": l_close},
            {"shiftName": "Dinner", "openTime": d_open, "closeTime": d_close},
        ]
    return out


def _make_restaurant_body(menu_id="1972120", hours=None):
    return {
        "status": 200,
        "entityId": RESTAURANT_ID,
        "sourceId": RESTAURANT_ID,
        "entityName": "Camino Real Mexican Grill",
        "merchantName": "Camino Real Mexican Grill",
        "merchantAddress1": "3851 Fort St",
        "merchantCity": "Wyandotte",
        "merchantState": "MI",
        "merchantZip": "48192",
        "takeout": "1",
        "delivery": "1",
        "entityAddress": {
            "address": "3851 Fort St",
            "city": "Wyandotte",
            "state": "MI",
            "zip": "48192",
        },
        "entityAdditionalInfo": {
            "deliveryLocation": {"deliveryLocationId": "873"},
        },
        "menu": {"menuId": str(menu_id)},
        "entityHours": hours if hours is not None else _std_hours(),
    }


def _make_catalog_bodies(
    *,
    menu_id="1972120",
    sections_spec,
    visible_item_ids=None,
    popular_ids=(),
):
    """Build matched (contextual_body, ordinary_body) following Five Star's exact Lightning v1 schema."""
    ord_sections = []
    ctx_sections = []
    ord_count = 0
    ctx_count = 0
    item_lookup = {}

    for sec_id, sec_name, rows in sections_spec:
        ord_items = []
        ctx_items = []
        for row in rows:
            iid = str(row["id"])
            price_str = f"${row['price_cents'] / 100:.2f}"
            avail = row.get("availability", "ALL")
            adays = row.get("availabilityDays", "")
            hidden = row.get("isHidden", "N")
            active = row.get("isActive", "Y")
            has_opt = bool(row.get("has_options", True))
            ord_row = {
                "rid": None,
                "parentId": str(sec_id),
                "menuHeadingId": str(sec_id),
                "menuItemId": iid,
                "sourceId": iid,
                "isActive": active,
                "isHidden": hidden,
                "hiddenTill": "12/31/1969",
                "menuItemName": row["name"],
                "menuItemDescription": row.get("description", f"{row['name']} description"),
                "menuItemPrice": price_str,
                "menuItemQuantity": "9999",
                "menuItemMinimum": "0",
                "menuItemMaximum": "0",
                "menuItemIncrement": "0",
                "availability": avail,
                "availabilityDays": adays,
            }
            ord_items.append(ord_row)
            ord_count += 1
            if visible_item_ids is None or iid in visible_item_ids:
                ctx_row = {
                    "parentId": int(sec_id),
                    "menuItemId": int(iid),
                    "sourceId": int(iid),
                    "isActive": None,
                    "isHidden": hidden,
                    "menuItemName": row["name"],
                    "menuItemDescription": row.get("description", f"{row['name']} description"),
                    "menuItemPrice": price_str,
                    "menuItemMinimum": 0,
                    "menuItemMaximum": 0,
                    "menuItemIncrement": 0,
                    "availability": avail,
                    "availabilityDays": adays or None,
                    "hasOptions": has_opt,
                }
                ctx_items.append(ctx_row)
                ctx_count += 1
                item_lookup[iid] = ctx_row

        ord_sections.append({
            "parentId": str(menu_id),
            "menuHeadingId": str(sec_id),
            "sourceId": str(sec_id),
            "menuHeadingName": sec_name,
            "menuHeadingDescription": "",
            "menuItems": ord_items,
        })
        if ctx_items:
            ctx_sections.append({
                "parentId": str(menu_id),
                "menuHeadingId": int(sec_id),
                "sourceId": int(sec_id),
                "menuHeadingName": sec_name,
                "menuHeadingDescription": "",
                "menuItems": ctx_items,
            })

    if popular_ids:
        pop_items = []
        for pid in popular_ids:
            if str(pid) in item_lookup:
                copy_row = copy.deepcopy(item_lookup[str(pid)])
                copy_row["parentId"] = "POPULAR"
                pop_items.append(copy_row)
                ctx_count += 1
        if pop_items:
            ctx_sections.insert(0, {
                "parentId": str(menu_id),
                "menuHeadingId": "POPULAR",
                "sourceId": "POPULAR",
                "menuHeadingName": "Most Popular",
                "menuHeadingDescription": "",
                "menuItems": pop_items,
            })

    ord_body = {
        "status": 200,
        "vendor": "fvstar",
        "xl_menu": False,
        "menuId": str(menu_id),
        "sourceId": str(menu_id),
        "name": "Camino Real Menu",
        "items_count": ord_count,
        "sections": ord_sections,
    }
    ctx_body = {
        "status": 200,
        "vendor": "fvstar",
        "xl_menu": False,
        "menuId": str(menu_id),
        "sourceId": str(menu_id),
        "name": "Camino Real Mexican Grill",
        "item_count": ctx_count,
        "sections": ctx_sections,
    }
    return ctx_body, ord_body


def _make_detail_body(item_id, sec_id, name, price_cents, *, has_options=True, group_id="9001", group_name="Choice of Meat"):
    groups = []
    if has_options:
        groups.append({
            "menuOptionId": str(group_id),
            "parentId": "",
            "menuOptionName": group_name,
            "menuOptionPrompt": f"Choose {group_name}",
            "required": True,
            "minSelect": "1",
            "maxSelect": "1",
            "minAggregate": "0",
            "maxAggregate": "0",
            "minSubOptionQuantity": "0",
            "maxSubOptionQuantity": "0",
            "step": "0",
            "allowRedundantSubOptions": "N",
            "menuSubOptions": [
                {
                    "menuSubOptionId": f"{group_id}1",
                    "parentId": str(group_id),
                    "menuSubOptionName": "Carne Asada",
                    "menuSubOptionPrice": "$0.00",
                    "menuSubOptionBasePrice": None,
                    "menuSubOptionSpecifyMarkup": "N",
                    "isDefault": "0",
                    "active": "Y",
                    "quantity": "1",
                    "menuOptions": "",
                },
                {
                    "menuSubOptionId": f"{group_id}2",
                    "parentId": str(group_id),
                    "menuSubOptionName": "Grilled Chicken",
                    "menuSubOptionPrice": "$1.50",
                    "menuSubOptionBasePrice": None,
                    "menuSubOptionSpecifyMarkup": "N",
                    "isDefault": "0",
                    "active": "Y",
                    "quantity": "1",
                    "menuOptions": "",
                },
            ],
        })
    return {
        "status": 200,
        "rid": RESTAURANT_ID,
        "parentId": str(sec_id),
        "menuHeadingId": str(sec_id),
        "menuItemId": str(item_id),
        "sourceId": str(item_id),
        "menuItemName": name,
        "menuItemPrice": f"${price_cents / 100:.2f}",
        "menuItemMinimum": "0",
        "menuItemMaximum": "0",
        "menuItemIncrement": "0",
        "menuOptions": groups,
    }


def _build_verified_slice(
    output: Path,
    *,
    slot: datetime,
    shift_code: str,
    observed_at: datetime,
    sections_spec,
    visible_item_ids=None,
    menu_id="1972120",
    hours=None,
    run_id="run1",
    captured_ids=None,
    reused_details=None,
    detail_group_by_id=None,
):
    """Build a 100% replay-verified single-shift ActiveMenus raw publication with saved evidence bodies."""
    ts = observed_at.isoformat()
    date_q = slot.strftime("%m/%d/%Y")
    time_q = slot.strftime("%H:%M")
    dow_q = slot.strftime("%A").upper()
    slot_iso = slot.isoformat()
    time_12 = slot.strftime("%I:%M %p").lstrip("0")

    rest_url = (
        f"https://www.fivestar.express/rest_api/lightning/v1/restaurant/{RESTAURANT_ID}/3183/{shift_code}/"
        f"3851%20Fort%20St%20Wyandotte%20MI/48192?language=undefined&date={date_q}&time={time_q}&type=TAKEOUT"
    )
    ctx_url = (
        f"https://www.fivestar.express/rest_api/lightning/v1/restaurant/{RESTAURANT_ID}/menu"
        f"?include_estore=Y&shift={shift_code}&dow={dow_q}&dlid=873&language=undefined&time={time_q}"
    )
    ord_url = f"https://www.fivestar.express/rest_api/lightning/v1/menu/{menu_id}/skip-options?restaurant={RESTAURANT_ID}"

    rest_body = _make_restaurant_body(menu_id=menu_id, hours=hours)
    ctx_body, ord_body = _make_catalog_bodies(
        menu_id=menu_id,
        sections_spec=sections_spec,
        visible_item_ids=visible_item_ids,
    )

    def _pkt(url, body):
        return {
            "url": url,
            "status": 200,
            "content_type": "application/json; charset=utf-8",
            "body": body,
            "malformed": False,
            "started_at": ts,
            "finished_at": ts,
        }

    native = {
        "url": TARGET_URL,
        "observed_at": ts,
        "merchant": "Camino Real Mexican Grill",
        "address": ADDRESS_DISPLAY,
        "scheduler": False,
        "fulfillment": f"Pickup > {time_12}, {slot.month}/{slot.day}",
    }
    restaurant = parse_restaurant(source_body(_pkt(rest_url, rest_body)), TARGET)
    context = prove_context(native, TARGET, rest_url, ctx_url, restaurant, "America/Detroit", slot_iso)
    catalog = parse_catalog(source_body(_pkt(ctx_url, ctx_body)), source_body(_pkt(ord_url, ord_body)), restaurant)
    bookend = {
        "restaurant": scraper.save_body(output, _pkt(rest_url, rest_body)),
        "contextual": scraper.save_body(output, _pkt(ctx_url, ctx_body)),
        "ordinary": scraper.save_body(output, _pkt(ord_url, ord_body)),
        "before": native,
        "after": native,
    }

    details = {}
    new_keys = []
    reused_details = reused_details or {}
    detail_group_by_id = detail_group_by_id or {}
    eligible_keys = {k for k, it in catalog["items"].items() if it["eligible"]}
    capture_set = eligible_keys if captured_ids is None else {f"{RESTAURANT_ID}/{menu_id}/{iid}" for iid in captured_ids}

    for key in sorted(eligible_keys):
        if key in reused_details:
            r = copy.deepcopy(reused_details[key])
            r["reused_from_context"] = True
            details[key] = r
            continue
        if key not in capture_set:
            continue
        item = catalog["items"][key]
        sec_id = item["category_ids"][0]
        gid, gname = detail_group_by_id.get(item["id"], ("9001", "Choice of Meat"))
        d_url = f"https://www.fivestar.express/rest_api/lightning/v1/menu/menu-item/{item['id']}/{RESTAURANT_ID}?language=undefined"
        d_body = _make_detail_body(
            item["id"],
            sec_id,
            item["name"],
            item["price_cents"],
            has_options=bool(item["has_options"]),
            group_id=gid,
            group_name=gname,
        )
        d_ref = scraper.save_body(output, _pkt(d_url, d_body))
        d_val = parse_detail(source_body(_pkt(d_url, d_body)), item, restaurant)
        details[key] = {
            "key": key,
            "context": context,
            "item": item,
            "source": d_ref,
            "bookend": bookend,
            "value": d_val,
            "before": native,
            "after": native,
            "egress": {"verified": True},
        }
        new_keys.append(key)

    selected_keys = sorted(details) if details else sorted(eligible_keys)
    batch = batch_progress({"selected_keys": selected_keys, "deferred_keys": []}, eligible_keys, details)
    pub = {
        "schema": SCHEMA,
        "provider": "activemenus",
        "run_id": run_id,
        "source_url": TARGET_URL,
        "requested_pickup_at": slot_iso,
        "context": context,
        "restaurant": restaurant,
        "catalog": catalog,
        "initial": bookend,
        "final": bookend,
        "details": details,
        "batch": batch,
        "failures": {},
        "new_successful_keys": new_keys,
        "batch_complete": batch["complete"],
        "menu_complete": bool(eligible_keys) and eligible_keys == set(details),
        "restaurant_complete": False,
        "runtime_verified": True,
        "egress": {"verified": True},
    }
    return pub, restaurant, context, catalog, bookend


class ShiftDiscoveryAndPlanningTests(unittest.TestCase):
    def test_parse_declared_shifts_and_pizzapapalis_shift_b_quirk(self):
        # PizzaPapalis has Breakfast closed, Lunch 10:30-16:00, Dinner 16:00-21:00
        pizza_hours = _std_hours(lunch=("10:30", "16:00"), dinner=("16:00", "21:00"))
        open_shifts, hints = parse_declared_shifts(pizza_hours)
        self.assertEqual([s["shift_name"] for s in open_shifts], ["Lunch", "Dinner"])
        self.assertEqual(len(hints), 14)

        # Even though Five Star sent shift="B" at 11:00 AM, identify_context_shift maps 11:00 -> Lunch!
        ctx_11am = {
            "order_mode": "pickup",
            "kind": "scheduled",
            "pickup_at": "2026-11-19T11:00:00-05:00",
            "timezone": "America/Detroit",
            "service_date": "2026-11-19",
            "shift": "B",
            "inventory_time": "11:00",
        }
        identified = identify_context_shift(ctx_11am, pizza_hours)
        self.assertEqual(identified["shift_name"], "Lunch")
        self.assertEqual(identified["slug"], "lunch")
        self.assertEqual(identified["matched_by"], "declared_hours_time")

        # Planning from 11:00 AM Lunch probes ONLY Dinner (not Lunch again!), centered at 18:30
        plan = plan_activemenus_shift_probes(
            declared_hours=pizza_hours,
            primary_context=ctx_11am,
            primary_catalog={"items": {}, "categories": {}, "contextual_categories": {}},
            reference_now=datetime(2026, 11, 19, 10, 0, tzinfo=TZ),
            daypart_mode="auto",
        )
        self.assertEqual(plan["action"], "probe_shifts")
        self.assertEqual([t["shift_name"] for t in plan["targets"]], ["Dinner"])
        self.assertEqual(plan["targets"][0]["preferred_min"], 18 * 60 + 30)
        self.assertEqual(plan["targets"][0]["service_date"], "2026-11-19")

    def test_plan_modes_caching_horizon_deferral_and_availability_days(self):
        hours = _std_hours(lunch=("11:00", "16:00"), dinner=("16:00", "21:00"), weekend_breakfast=True)
        # Tuesday morning: Lunch + Dinner open today, Weekend Breakfast only on Sat/Sun (> 2-day native chip horizon!)
        tue_now = datetime(2026, 11, 17, 10, 0, tzinfo=TZ)
        ctx_lunch = {
            "order_mode": "pickup",
            "kind": "scheduled",
            "pickup_at": "2026-11-17T12:30:00-05:00",
            "timezone": "America/Detroit",
            "service_date": "2026-11-17",
            "shift": "L",
            "inventory_time": "12:30",
        }
        plain_catalog = {"items": {}, "categories": {}, "contextual_categories": {}}

        # single mode skips probing
        self.assertEqual(
            plan_activemenus_shift_probes(
                declared_hours=hours, primary_context=ctx_lunch, primary_catalog=plain_catalog,
                reference_now=tue_now, daypart_mode="single",
            )["action"],
            "skip_single_mode",
        )
        # auto mode skips when explicit --pickup-at is pinned
        self.assertEqual(
            plan_activemenus_shift_probes(
                declared_hours=hours, primary_context=ctx_lunch, primary_catalog=plain_catalog,
                reference_now=tue_now, daypart_mode="auto", explicit_pickup_at="2026-11-17T12:30:00-05:00",
            )["action"],
            "skip_explicit_request",
        )
        # all-shifts mode overrides explicit --pickup-at
        all_plan = plan_activemenus_shift_probes(
            declared_hours=hours, primary_context=ctx_lunch, primary_catalog=plain_catalog,
            reference_now=tue_now, daypart_mode="all-shifts", explicit_pickup_at="2026-11-17T12:30:00-05:00",
        )
        self.assertEqual(all_plan["action"], "probe_shifts")
        self.assertEqual([t["slug"] for t in all_plan["targets"]], ["dinner"])
        self.assertEqual([d["slug"] for d in all_plan["deferred_horizon"]], ["breakfast"])
        self.assertEqual(all_plan["deferred_horizon"][0]["target_date"], "2026-11-21")

        # Cached fresh uniform probe skips re-probing in auto mode
        cached = {
            "last_probed_at": (tue_now - timedelta(hours=3)).astimezone(timezone.utc).isoformat(),
            "shifts_diverged": False,
            "has_dayparting": False,
            "probe_complete": True,
            "probed_shift_slugs": ["lunch", "dinner"],
        }
        cached_plan = plan_activemenus_shift_probes(
            declared_hours=hours, primary_context=ctx_lunch, primary_catalog=plain_catalog,
            reference_now=tue_now, cached_probe_state=cached, daypart_mode="auto",
        )
        self.assertEqual(cached_plan["action"], "fresh_probe_cached")

        # On Thursday, Saturday Breakfast enters the 2-day native chip horizon -> probes ONLY breakfast!
        thu_now = datetime(2026, 11, 19, 10, 0, tzinfo=TZ)
        thu_plan = plan_activemenus_shift_probes(
            declared_hours=hours, primary_context=ctx_lunch, primary_catalog=plain_catalog,
            reference_now=thu_now, cached_probe_state=cached, daypart_mode="auto",
        )
        self.assertEqual(thu_plan["action"], "probe_shifts")
        self.assertEqual([t["slug"] for t in thu_plan["targets"]], ["breakfast"])
        self.assertEqual(thu_plan["targets"][0]["service_date"], "2026-11-21")

        # Item with availability_days="THURSDAY" adds Thursday target when today is Tuesday (within 2-day horizon)
        avail_catalog = {
            "items": {
                "83622/1/10": {
                    "id": "10", "name": "Thursday Special", "active": True, "hidden": False,
                    "eligible": False, "availability": "ALL", "availability_days": "THURSDAY",
                }
            },
            "categories": {},
            "contextual_categories": {},
        }
        avail_plan = plan_activemenus_shift_probes(
            declared_hours=_std_hours(lunch=("11:00", "16:00"), dinner=("16:00", "21:00")),
            primary_context=ctx_lunch,
            primary_catalog=avail_catalog,
            reference_now=tue_now,
            cached_probe_state=cached,  # live signals bypass fresh uniform cache!
            daypart_mode="auto",
        )
        self.assertEqual(avail_plan["action"], "probe_shifts")
        self.assertTrue(any(t["service_date"] == "2026-11-19" and "Thursday" in t["reason"] for t in avail_plan["targets"]))


class DaypartAssessmentTests(unittest.TestCase):
    def test_assessment_verdicts_across_signals_and_real_pizzapapalis_artifacts(self):
        hours = _std_hours()
        restaurant = {"menu_id": "1972120", "declared_hours": hours}
        plain_cat = {
            "items": {
                "83622/1972120/1": {"id": "1", "name": "Taco", "active": True, "hidden": False, "eligible": True, "availability": "ALL", "availability_days": ""},
            },
            "categories": {"10": {"name": "Tacos", "items": ["83622/1972120/1"]}},
            "contextual_categories": {"10": {"name": "Tacos", "items": ["83622/1972120/1"]}},
        }
        # Only Lunch probed -> unknown (Dinner unprobed)
        a_unk = assess_activemenus_dayparting(
            restaurant=restaurant, catalog=plain_cat,
            probed_shifts=[{"shift_name": "Lunch", "slug": "lunch", "status": "primary", "diverged": False}],
            observed_at="2026-11-19T16:00:00Z",
        )
        self.assertEqual((a_unk.provider, a_unk.verdict, a_unk.tier), ("activemenus", "unknown", "B"))
        self.assertIn("activemenus_unprobed_declared_shifts:Dinner", a_unk.reasons)

        # Both Lunch and Dinner probed uniform -> no_dayparting (still Tier B!)
        a_no = assess_activemenus_dayparting(
            restaurant=restaurant, catalog=plain_cat,
            probed_shifts=[
                {"shift_name": "Lunch", "slug": "lunch", "status": "primary", "diverged": False},
                {"shift_name": "Dinner", "slug": "dinner", "status": "uniform_with_primary", "diverged": False},
            ],
            observed_at="2026-11-19T16:00:00Z",
        )
        self.assertEqual((a_no.verdict, a_no.tier), ("no_dayparting", "B"))
        self.assertIn("activemenus_all_declared_shifts_uniform_catalog", a_no.reasons)

        # Out-of-shift active non-hidden item -> confirmed_dayparting
        oos_cat = copy.deepcopy(plain_cat)
        oos_cat["items"]["83622/1972120/2"] = {
            "id": "2", "name": "Lunch Enchilada", "active": True, "hidden": False,
            "eligible": False, "availability": "L", "availability_days": "",
        }
        a_oos = assess_activemenus_dayparting(restaurant=restaurant, catalog=oos_cat, observed_at="2026-11-19T16:00:00Z")
        self.assertEqual(a_oos.verdict, "confirmed_dayparting")
        self.assertTrue(any("out_of_shift_ordinary_items:1" in r for r in a_oos.reasons))
        self.assertTrue(any("item_availability_rules:1" in r for r in a_oos.reasons))

        # Check real saved PizzaPapalis step6 artifacts if available on disk
        pizza_dir = Path("/home/tbsisan/Projects/restaurant-menu-search/artifacts/provider-buildouts-20261117/activemenus/step6-coverage/pizza-options")
        if (pizza_dir / "1-restaurant.json").exists():
            ptarget = storefront("https://www.fivestar.express/glue/express/83635")
            r1 = parse_restaurant(source_body(json.loads((pizza_dir / "1-restaurant.json").read_text())), ptarget)
            r2 = parse_restaurant(source_body(json.loads((pizza_dir / "2-restaurant.json").read_text())), ptarget)
            c1 = parse_catalog(
                source_body(json.loads((pizza_dir / "1-contextual.json").read_text())),
                source_body(json.loads((pizza_dir / "1-ordinary.json").read_text())),
                r1,
            )
            c2 = parse_catalog(
                source_body(json.loads((pizza_dir / "2-contextual.json").read_text())),
                source_body(json.loads((pizza_dir / "2-ordinary.json").read_text())),
                r2,
            )
            diff = compare_activemenus_catalogs(r1, c1, r2, c2)
            self.assertFalse(diff["diverged"])
            self.assertEqual(diff["primary_eligible_count"], 153)
            self.assertEqual(diff["candidate_eligible_count"], 153)
            # PizzaPapalis has section 'LUNCH MENU', so cross-provider assessment reports confirmed_dayparting (Tier B)
            p_assess = assess_activemenus_dayparting(
                restaurant=r1,
                catalog=c1,
                probed_shifts=[
                    {"shift_name": "Lunch", "slug": "lunch", "status": "primary", "diverged": False},
                    {"shift_name": "Dinner", "slug": "dinner", "status": "uniform_with_primary", "diverged": False},
                ],
                observed_at="2026-11-19T16:00:00Z",
            )
            self.assertEqual(p_assess.verdict, "confirmed_dayparting")
            self.assertEqual(p_assess.tier, "B")
            self.assertIn("LUNCH MENU", p_assess.daypart_categories)


class CrossShiftReuseAndMergeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.output = self.root / "camino.json"
        self.now_utc = datetime.now(timezone.utc)
        tomorrow = (self.now_utc.astimezone(TZ) + timedelta(days=1)).date()
        self.lunch_slot = datetime.combine(tomorrow, dt_time(12, 30), tzinfo=TZ)
        self.dinner_slot = datetime.combine(tomorrow, dt_time(18, 30), tzinfo=TZ)

    def test_cross_shift_reuse_skips_shared_items_and_rejects_price_change(self):
        sections_lunch = [
            ("100", "Tacos", [
                {"id": "1001", "name": "Soft Taco", "price_cents": 1200, "has_options": True},
                {"id": "1002", "name": "Burrito Special", "price_cents": 1099, "has_options": True},
            ]),
        ]
        sections_dinner = [
            ("100", "Tacos", [
                {"id": "1001", "name": "Soft Taco", "price_cents": 1200, "has_options": True},
                {"id": "1002", "name": "Burrito Special", "price_cents": 1499, "has_options": True},  # price changed!
                {"id": "1003", "name": "Steak Fajita Dinner", "price_cents": 1899, "has_options": True},
            ]),
        ]
        lunch_pub, _, lunch_ctx, _, lunch_bookend = _build_verified_slice(
            self.output,
            slot=self.lunch_slot,
            shift_code="L",
            observed_at=self.now_utc - timedelta(minutes=2),
            sections_spec=sections_lunch,
            run_id="r_lunch",
        )
        dinner_pub, _, dinner_ctx, dinner_cat, _ = _build_verified_slice(
            self.output,
            slot=self.dinner_slot,
            shift_code="D",
            observed_at=self.now_utc - timedelta(minutes=1),
            sections_spec=sections_dinner,
            captured_ids=set(),
            run_id="r_dinner",
        )

        work = {
            "schema_version": 1,
            "source_url": TARGET_URL,
            "scopes": {
                "lunch_scope": {
                    "context": lunch_ctx,
                    "last_bookend": lunch_bookend,
                    "entries": lunch_pub["details"],
                    "batches": {},
                },
            },
        }
        reused, _ = reusable_across_scopes(
            work, TARGET, dinner_ctx, dinner_cat, self.dinner_slot.isoformat(), 24
        )
        # 1001 (identical price) MUST be reused; 1002 (price changed 1099 -> 1499) MUST NOT be reused!
        self.assertEqual(set(reused), {f"{RESTAURANT_ID}/1972120/1001"})
        self.assertTrue(reused[f"{RESTAURANT_ID}/1972120/1001"]["reused_from_context"])

        # Strict prove_detail without allow_cross_context rejects cross-context receipt
        with self.assertRaisesRegex(SourceError, "detail_runtime_or_context_mismatch"):
            prove_detail(
                lunch_pub["details"][f"{RESTAURANT_ID}/1972120/1001"],
                TARGET, dinner_ctx, dinner_cat, self.dinner_slot.isoformat(), 24,
            )

        # A Dinner publication reusing 1001 from Lunch (marked reused_from_context=True) validates cleanly!
        dinner_with_reuse, _, _, _, _ = _build_verified_slice(
            self.output,
            slot=self.dinner_slot,
            shift_code="D",
            observed_at=self.now_utc - timedelta(seconds=30),
            sections_spec=sections_dinner,
            captured_ids={"1002", "1003"},
            reused_details={f"{RESTAURANT_ID}/1972120/1001": reused[f"{RESTAURANT_ID}/1972120/1001"]},
            run_id="r_dinner",
        )
        validated = validate_publication(dinner_with_reuse, TARGET, requested=self.dinner_slot.isoformat())
        self.assertEqual(len(validated), 3)

        # Removing reused_from_context flag on a cross-context receipt must be strictly rejected
        forged = copy.deepcopy(dinner_with_reuse)
        forged["details"][f"{RESTAURANT_ID}/1972120/1001"].pop("reused_from_context")
        with self.assertRaisesRegex(SourceError, "detail_runtime_or_context_mismatch"):
            validate_publication(forged, TARGET, requested=self.dinner_slot.isoformat())

    def test_multishift_merge_variants_compaction_validation_and_menu_matcher(self):
        # Same menu_id:
        # - 1001 Shared Taco ($12.00) in both Lunch and Dinner
        # - 1002 Burrito ($10.99 Lunch, $14.99 Dinner) -> same-cycle price variant!
        # - 1003 Lunch Combo ($9.50) -> visible in Lunch contextual, absent from Dinner contextual
        # - 1004 Fajita Dinner ($19.99) -> visible in Dinner contextual, absent from Lunch contextual
        lunch_spec = [
            ("100", "Tacos & Burritos", [
                {"id": "1001", "name": "Soft Taco", "price_cents": 1200, "has_options": True},
                {"id": "1002", "name": "Burrito", "price_cents": 1099, "has_options": True},
            ]),
            ("101", "Lunch Specials", [
                {"id": "1003", "name": "Lunch Combo", "price_cents": 950, "has_options": True, "availability": "L"},
            ]),
            ("102", "Dinner Entrees", [
                {"id": "1004", "name": "Fajita Dinner", "price_cents": 1999, "has_options": True, "availability": "D"},
            ]),
        ]
        dinner_spec = [
            ("100", "Tacos & Burritos", [
                {"id": "1001", "name": "Soft Taco", "price_cents": 1200, "has_options": True},
                {"id": "1002", "name": "Burrito", "price_cents": 1499, "has_options": True},
            ]),
            ("101", "Lunch Specials", [
                {"id": "1003", "name": "Lunch Combo", "price_cents": 950, "has_options": True, "availability": "L"},
            ]),
            ("102", "Dinner Entrees", [
                {"id": "1004", "name": "Fajita Dinner", "price_cents": 1999, "has_options": True, "availability": "D"},
            ]),
        ]
        lunch_pub, _, _, _, _ = _build_verified_slice(
            self.output,
            slot=self.lunch_slot,
            shift_code="L",
            observed_at=self.now_utc - timedelta(minutes=2),
            sections_spec=lunch_spec,
            visible_item_ids={"1001", "1002", "1003"},
            run_id="run_ms",
        )
        dinner_pub, _, _, _, _ = _build_verified_slice(
            self.output,
            slot=self.dinner_slot,
            shift_code="D",
            observed_at=self.now_utc - timedelta(minutes=1),
            sections_spec=dinner_spec,
            visible_item_ids={"1001", "1002", "1004"},
            reused_details={f"{RESTAURANT_ID}/1972120/1001": lunch_pub["details"][f"{RESTAURANT_ID}/1972120/1001"]},
            run_id="run_ms",
        )

        scope = {"provider": "activemenus", "restaurant_id": RESTAURANT_ID, "order_mode": "pickup"}
        publish_merged_activemenus_slice(
            self.output,
            scope=scope,
            slice_id="shift:lunch",
            kind="window",
            label="Lunch (shift L)",
            document=lunch_pub,
            observed_at=self.now_utc - timedelta(minutes=2),
            complete=True,
            run_id="run_ms",
            requested_pickup_at=None,
        )
        merged, _, ledger = publish_merged_activemenus_slice(
            self.output,
            scope=scope,
            slice_id="shift:dinner",
            kind="window",
            label="Dinner (shift D)",
            document=dinner_pub,
            observed_at=self.now_utc - timedelta(minutes=1),
            complete=True,
            run_id="run_ms",
            requested_pickup_at=None,
        )

        # Verify merged coverage, deduplicated option_groups_table, and exact dayparts
        self.assertTrue(merged["daypart_coverage"]["merged"])
        self.assertEqual(merged["daypart_coverage"]["slice_count"], 2)
        self.assertTrue(merged["daypart_coverage"]["all_slices_complete"])
        self.assertTrue(merged["menu_complete"])
        self.assertEqual(merged["option_groups_storage_version"], 1)
        # All 5 item entries share the same option group -> collapses to 1 entry in option_groups_table!
        self.assertEqual(len(merged["option_groups_table"]), 1)
        self.assertEqual(len(merged["daypart_coverage"]["price_variants"]), 1)
        pv = merged["daypart_coverage"]["price_variants"][0]
        self.assertEqual((pv["source_item_id"], pv["primary_price_cents"], pv["variant_price_cents"]), ("1002", 1499, 1099))
        self.assertEqual(pv["variant_id"], "1002@shift:lunch")

        items = merged["catalog"]["items"]
        # 5 items total: 1001 (shared), 1002 (Dinner $14.99), 1002@shift:lunch ($10.99), 1003 (Lunch-only), 1004 (Dinner-only)
        self.assertEqual(len(items), 5)
        self.assertEqual(items[f"{RESTAURANT_ID}/1972120/1003"]["dayparts"], ["Lunch (shift L)"])
        self.assertTrue(items[f"{RESTAURANT_ID}/1972120/1003"]["eligible"])
        self.assertEqual(items[f"{RESTAURANT_ID}/1972120/1004"]["dayparts"], ["Dinner (shift D)"])
        self.assertTrue(items[f"{RESTAURANT_ID}/1972120/1004"]["eligible"])
        self.assertEqual(set(items[f"{RESTAURANT_ID}/1972120/1001"]["dayparts"]), {"Lunch (shift L)", "Dinner (shift D)"})

        # Replay-validate the merged publication
        validated = validate_publication(merged, TARGET, requested=None)
        self.assertEqual(len(validated), 5)

        # Tampering with a stored slice artifact breaks SHA-256 verification inside validate_publication
        slice_path = Path(merged["daypart_coverage"]["slices"][0]["receipt"]["path"])
        orig_bytes = slice_path.read_bytes()
        slice_path.write_text('{"tampered": true}')
        try:
            with self.assertRaises(Exception):
                validate_publication(merged, TARGET, requested=None)
        finally:
            slice_path.write_bytes(orig_bytes)

        # Parse to canonical JSON and load via menu_matcher.adapters.load_menu (ZERO duplicate-ID errors!)
        parsed = parse_publication(merged, dedup_options=True)
        self.assertEqual(parsed["counts"]["items"], 5)
        self.assertEqual(parsed["counts"]["option_groups_unique"], 1)
        self.assertEqual(parsed["daypart_coverage"]["slice_count"], 2)
        parsed_path = self.root / "parsed-merged.json"
        atomic_json(parsed_path, parsed)

        loaded = load_menu(parsed_path, "camino-real", "activemenus")
        self.assertEqual(len(loaded), 5)
        by_id = {it.id: it for it in loaded}
        self.assertEqual(by_id["1002"].price_cents, 1499)
        self.assertEqual(by_id["1002@shift:lunch"].price_cents, 1099)
        self.assertTrue(by_id["1002@shift:lunch"].attributes["daypart_variant"])
        self.assertEqual(by_id["1002@shift:lunch"].attributes["canonical_source_item_id"], "1002")
        self.assertEqual(by_id["1003"].attributes["dayparts"], ["Lunch (shift L)"])
        self.assertEqual(by_id["1004"].attributes["dayparts"], ["Dinner (shift D)"])
        self.assertIn("Carne Asada", option_text(by_id["1002@shift:lunch"].options))

    def test_cross_cycle_price_drift_prefers_fresher_and_flags_older_slice(self):
        old_obs = self.now_utc - timedelta(hours=72)  # > 48h same_cycle_variant_hours
        new_obs = self.now_utc - timedelta(minutes=2)
        spec_old = [("100", "Tacos", [{"id": "1001", "name": "Soft Taco", "price_cents": 1100, "has_options": True}])]
        spec_new = [("100", "Tacos", [{"id": "1001", "name": "Soft Taco", "price_cents": 1250, "has_options": True}])]
        old_pub, _, _, _, _ = _build_verified_slice(
            self.output, slot=self.lunch_slot, shift_code="L", observed_at=old_obs, sections_spec=spec_old, run_id="r1",
        )
        new_pub, _, _, _, _ = _build_verified_slice(
            self.output, slot=self.dinner_slot, shift_code="D", observed_at=new_obs, sections_spec=spec_new, run_id="r2",
        )
        merged = merge_activemenus_slices([
            ({"slice_id": "shift:lunch", "kind": "window", "label": "Lunch", "observed_at": old_obs.isoformat(), "complete": True}, old_pub),
            ({"slice_id": "shift:dinner", "kind": "window", "label": "Dinner", "observed_at": new_obs.isoformat(), "complete": True}, new_pub),
        ])
        self.assertEqual(merged["daypart_coverage"]["price_variants"], [])
        self.assertEqual(merged["daypart_coverage"]["price_drift_slices"], ["shift:lunch"])
        self.assertEqual(len(merged["catalog"]["items"]), 1)
        self.assertEqual(merged["catalog"]["items"][f"{RESTAURANT_ID}/1972120/1001"]["price_cents"], 1250)

    def test_distinct_menu_ids_with_colliding_section_and_item_ids_merge_cleanly(self):
        b_spec = [("500", "Breakfast Plates", [{"id": "777", "name": "Huevos Rancheros", "price_cents": 1150, "has_options": True}])]
        d_spec = [("500", "Dinner Plates", [{"id": "777", "name": "Carne Asada Plate", "price_cents": 1850, "has_options": True}])]
        b_slot = self.lunch_slot.replace(hour=9, minute=0)
        b_pub, _, _, _, _ = _build_verified_slice(
            self.output, slot=b_slot, shift_code="B", observed_at=self.now_utc - timedelta(minutes=2),
            sections_spec=b_spec, menu_id="20001", run_id="r1",
        )
        d_pub, _, _, _, _ = _build_verified_slice(
            self.output, slot=self.dinner_slot, shift_code="D", observed_at=self.now_utc - timedelta(minutes=1),
            sections_spec=d_spec, menu_id="20002", run_id="r1",
        )
        merged = merge_activemenus_slices([
            ({"slice_id": "shift:breakfast", "kind": "menu", "label": "Breakfast (shift B)", "observed_at": (self.now_utc - timedelta(minutes=2)).isoformat(), "complete": True, "menu_ids": ["20001"]}, b_pub),
            ({"slice_id": "shift:dinner", "kind": "menu", "label": "Dinner (shift D)", "observed_at": (self.now_utc - timedelta(minutes=1)).isoformat(), "complete": True, "menu_ids": ["20002"]}, d_pub),
        ])
        parsed = parse_publication(merged, dedup_options=True)
        self.assertEqual(len(parsed["menu_sections"]), 2)
        self.assertEqual({s["section"] for s in parsed["menu_sections"]}, {"Breakfast Plates", "Dinner Plates"})
        parsed_path = self.root / "distinct-menus.json"
        atomic_json(parsed_path, parsed)
        loaded = load_menu(parsed_path, "camino-real", "activemenus")
        self.assertEqual(len(loaded), 2)
        self.assertEqual({it.name for it in loaded}, {"Huevos Rancheros", "Carne Asada Plate"})


class EndToEndMultiShiftCaptureTests(unittest.TestCase):
    def _make_multishift_harness(
        self,
        *,
        lunch_spec,
        dinner_spec,
        lunch_visible=None,
        dinner_visible=None,
        lunch_menu_id="1972120",
        dinner_menu_id="1972120",
        hours=None,
        offered_dinner_choices=("5:30 PM", "6:00 PM", "6:30 PM", "7:00 PM"),
    ):
        now_utc = datetime.now(timezone.utc)
        tomorrow = (now_utc.astimezone(TZ) + timedelta(days=1)).date()
        lunch_slot_1 = datetime.combine(tomorrow, dt_time(12, 30), tzinfo=TZ)
        lunch_slot_2 = datetime.combine(tomorrow, dt_time(13, 30), tzinfo=TZ)
        dinner_slot = datetime.combine(tomorrow, dt_time(18, 30), tzinfo=TZ)
        hours = hours or _std_hours(lunch=("11:00", "16:00"), dinner=("16:00", "21:00"))

        def _urls_and_bodies(slot, shift_code, spec, visible, menu_id):
            date_q = slot.strftime("%m/%d/%Y")
            time_q = slot.strftime("%H:%M")
            dow_q = slot.strftime("%A").upper()
            r_url = (
                f"https://www.fivestar.express/rest_api/lightning/v1/restaurant/{RESTAURANT_ID}/3183/{shift_code}/"
                f"3851%20Fort%20St%20Wyandotte%20MI/48192?language=undefined&date={date_q}&time={time_q}&type=TAKEOUT"
            )
            c_url = (
                f"https://www.fivestar.express/rest_api/lightning/v1/restaurant/{RESTAURANT_ID}/menu"
                f"?include_estore=Y&shift={shift_code}&dow={dow_q}&dlid=873&language=undefined&time={time_q}"
            )
            o_url = f"https://www.fivestar.express/rest_api/lightning/v1/menu/{menu_id}/skip-options?restaurant={RESTAURANT_ID}"
            r_body = _make_restaurant_body(menu_id=menu_id, hours=hours)
            c_body, o_body = _make_catalog_bodies(menu_id=menu_id, sections_spec=spec, visible_item_ids=visible)
            details = {}
            for sec_id, _, rows in spec:
                for row in rows:
                    details[str(row["id"])] = _make_detail_body(
                        row["id"], sec_id, row["name"], row["price_cents"], has_options=bool(row.get("has_options", True)),
                    )
            return {
                "slot": slot,
                "shift_code": shift_code,
                "r_url": r_url, "c_url": c_url, "o_url": o_url,
                "r_body": r_body, "c_body": c_body, "o_body": o_body,
                "details": details,
            }

        lunch_ctx_1 = _urls_and_bodies(lunch_slot_1, "L", lunch_spec, lunch_visible, lunch_menu_id)
        lunch_ctx_2 = _urls_and_bodies(lunch_slot_2, "L", lunch_spec, lunch_visible, lunch_menu_id)
        dinner_ctx = _urls_and_bodies(dinner_slot, "D", dinner_spec, dinner_visible, dinner_menu_id)

        active = [lunch_ctx_1]
        fetch_log = []
        detail_fetches = []
        prepare_window_calls = []
        base_clock = [now_utc - timedelta(seconds=20)]

        class FakeClient:
            def __init__(self, server, user_id, proxy=None, *, geo_mode=None):
                self.proxy = {"host": "proxy.test", "port": 8000, "username": "u", "password": "p"}
                self.route_verified = False
                self.egress_evidence = None
                self.health_info = {"backend": "official-camoufox", "headless": True}
                self._open = False
                self._tick = 0
                self._res_seq = 10

            def current_tab(self):
                return "tab-1" if self._open else None

            def open_tab(self, url, lat, lon, timezone_id):
                self._open = True
                self.route_verified = True
                self.egress_evidence = {"verified": True, "location": {"point": [lat, lon], "timezone": timezone_id}}
                return "tab-1"

            def close_session(self, *, strict=False):
                self._open = False

            def evaluate(self, tab, expr, timeout=90):
                self._tick += 1
                ts = (base_clock[0] + timedelta(milliseconds=self._tick * 10)).isoformat()
                cur = active[0]
                if "performance.getEntriesByType" in expr:
                    time_12 = cur["slot"].strftime("%I:%M %p").lstrip("0")
                    return {
                        "url": TARGET_URL,
                        "observed_at": ts,
                        "merchant": "Camino Real Mexican Grill",
                        "address": ADDRESS_DISPLAY,
                        "fulfillment": f"Pickup > {time_12}, {cur['slot'].month}/{cur['slot'].day}",
                        "scheduler": False,
                        "time_open": False,
                        "modes": ["Pickup"],
                        "time_label": "Select your pickup time",
                        "current_time": time_12,
                        "active_day": f"{cur['slot'].month}/{cur['slot'].day}",
                        "day_chips": [f"{tomorrow.month}/{tomorrow.day}"],
                        "choices": list(offered_dinner_choices),
                        "cookie": None,
                        "native_cards": 10,
                        "resources": [
                            {"url": cur["r_url"], "start": self._res_seq, "finish": self._res_seq + 1},
                            {"url": cur["c_url"], "start": self._res_seq + 2, "finish": self._res_seq + 3},
                        ],
                    }
                payload_json = expr.rsplit(")(", 1)[1][:-1]
                req_url = json.loads(payload_json)["url"]
                fetch_log.append(req_url)
                if req_url == cur["r_url"]:
                    body = copy.deepcopy(cur["r_body"])
                elif req_url == cur["c_url"]:
                    body = copy.deepcopy(cur["c_body"])
                elif req_url == cur["o_url"]:
                    body = copy.deepcopy(cur["o_body"])
                elif "/menu-item/" in req_url:
                    iid = req_url.split("/menu-item/")[1].split("/")[0]
                    detail_fetches.append((cur["shift_code"], iid))
                    body = copy.deepcopy(cur["details"][iid])
                else:
                    raise AssertionError(f"Unexpected URL: {req_url}")
                return {
                    "url": req_url,
                    "status": 200,
                    "content_type": "application/json; charset=utf-8",
                    "body": body,
                    "malformed": False,
                    "started_at": ts,
                    "finished_at": ts,
                }

        def fake_prepare(self_browser, requested, tz_name):
            return self_browser.state()

        def fake_prepare_window(self_browser, *, service_date, window_start_min, window_end_min, preferred_min, timezone):
            prepare_window_calls.append((service_date, window_start_min, window_end_min, preferred_min))
            active[0] = dinner_ctx
            self_browser.client._res_seq += 10
            return self_browser.state(), dinner_slot.isoformat(), None

        return {
            "FakeClient": FakeClient,
            "fake_prepare": fake_prepare,
            "fake_prepare_window": fake_prepare_window,
            "active": active,
            "lunch_ctx_1": lunch_ctx_1,
            "lunch_ctx_2": lunch_ctx_2,
            "dinner_ctx": dinner_ctx,
            "fetch_log": fetch_log,
            "detail_fetches": detail_fetches,
            "prepare_window_calls": prepare_window_calls,
            "base_clock": base_clock,
        }

    def test_uniform_multishift_probes_once_caches_and_reuses_across_rolled_slot(self):
        spec = [
            ("100", "Tacos", [
                {"id": "1001", "name": "Soft Taco", "price_cents": 1200, "has_options": True},
                {"id": "1002", "name": "Hard Taco", "price_cents": 1150, "has_options": True},
                {"id": "1003", "name": "Fish Taco", "price_cents": 1350, "has_options": True},
            ]),
        ]
        h = self._make_multishift_harness(lunch_spec=spec, dinner_spec=spec)
        saved_target = orch.Target("Camino Real Mexican Grill", "Wyandotte", "3851 Fort Street", TARGET_URL)

        with TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"CAMOUFOX_PROXY_KIND": "static"}), \
             patch.object(scraper.Browser, "prepare", h["fake_prepare"]), \
             patch.object(scraper.Browser, "prepare_window", h["fake_prepare_window"]):
            output = Path(tmp) / "camino.json"

            # Pass 1: --detail-limit 1 captures 1 item at Lunch, probes Dinner -> uniform (0 Dinner details!)
            cli1 = scraper.parser().parse_args([
                TARGET_URL, "--output", str(output), "--user", "p1", "--run-id", "u_pass1",
                "--detail-limit", "1", "--request-delay", "0", "--retry-delay", "0",
            ])
            self.assertEqual(scraper.capture(cli1, client_class=h["FakeClient"]), 0)
            self.assertEqual(len(h["prepare_window_calls"]), 1)
            self.assertEqual(len(h["detail_fetches"]), 1)
            self.assertEqual(h["detail_fetches"][0][0], "L")

            assess = json.loads(daypart_assessment_path(output).read_text())
            self.assertEqual(assess["verdict"], "no_dayparting")
            self.assertEqual(assess["tier"], "B")
            pub1 = json.loads(output.read_text())
            self.assertFalse(pub1["menu_complete"])
            self.assertFalse(pub1["daypart_probe"]["shifts_diverged"])

            # Pass 2: Lunch pickup slot rolls forward 1 hour (12:30 -> 13:30)!
            # Must SKIP Dinner probe (fresh_probe_cached) AND REUSE Pass 1's item (only 2 new detail fetches!)
            h["active"][0] = h["lunch_ctx_2"]
            h["base_clock"][0] = datetime.now(timezone.utc) - timedelta(seconds=10)
            cli2 = scraper.parser().parse_args([
                TARGET_URL, "--output", str(output), "--user", "p1", "--run-id", "u_pass2",
                "--target-fraction", "1.0", "--request-delay", "0", "--retry-delay", "0",
            ])
            self.assertEqual(scraper.capture(cli2, client_class=h["FakeClient"]), 0)
            self.assertEqual(len(h["prepare_window_calls"]), 1)  # Did NOT re-probe Dinner!
            # Total detail fetches across BOTH passes == 3 (1 in Pass 1 + 2 in Pass 2; 0 re-fetches!)
            self.assertEqual(len(h["detail_fetches"]), 3)
            self.assertEqual(len({iid for _, iid in h["detail_fetches"]}), 3)

            pub2 = json.loads(output.read_text())
            self.assertTrue(pub2["menu_complete"])
            self.assertEqual(pub2["daypart_coverage"]["slice_count"], 1)
            self.assertEqual(pub2["daypart_coverage"]["slices"][0]["kind"], "full_catalog")
            m = orch.metrics(output, saved_target, requested=None)
            self.assertTrue(m["accepted"])
            self.assertTrue(m["menu_complete"])
            self.assertEqual(m["successful"], 3)

    def test_divergent_multishift_captures_both_shifts_without_refetching_shared_items(self):
        lunch_spec = [
            ("100", "Tacos", [
                {"id": "1001", "name": "Soft Taco", "price_cents": 1200, "has_options": True},
                {"id": "1002", "name": "Burrito", "price_cents": 1099, "has_options": True},
            ]),
            ("101", "Lunch Specials", [
                {"id": "1003", "name": "Lunch Combo", "price_cents": 950, "has_options": True, "availability": "L"},
            ]),
            ("102", "Dinner Entrees", [
                {"id": "1004", "name": "Fajita Dinner", "price_cents": 1999, "has_options": True, "availability": "D"},
            ]),
        ]
        dinner_spec = [
            ("100", "Tacos", [
                {"id": "1001", "name": "Soft Taco", "price_cents": 1200, "has_options": True},
                {"id": "1002", "name": "Burrito", "price_cents": 1499, "has_options": True},  # Dinner price!
            ]),
            ("101", "Lunch Specials", [
                {"id": "1003", "name": "Lunch Combo", "price_cents": 950, "has_options": True, "availability": "L"},
            ]),
            ("102", "Dinner Entrees", [
                {"id": "1004", "name": "Fajita Dinner", "price_cents": 1999, "has_options": True, "availability": "D"},
            ]),
        ]
        h = self._make_multishift_harness(
            lunch_spec=lunch_spec,
            dinner_spec=dinner_spec,
            lunch_visible={"1001", "1002", "1003"},
            dinner_visible={"1001", "1002", "1004"},
        )
        saved_target = orch.Target("Camino Real Mexican Grill", "Wyandotte", "3851 Fort Street", TARGET_URL)

        with TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"CAMOUFOX_PROXY_KIND": "static"}), \
             patch.object(scraper.Browser, "prepare", h["fake_prepare"]), \
             patch.object(scraper.Browser, "prepare_window", h["fake_prepare_window"]):
            output = Path(tmp) / "camino-div.json"
            cli = scraper.parser().parse_args([
                TARGET_URL, "--output", str(output), "--user", "p1", "--run-id", "div_pass1",
                "--target-fraction", "0.5", "--request-delay", "0", "--retry-delay", "0",
            ])
            self.assertEqual(scraper.capture(cli, client_class=h["FakeClient"]), 0)

            # Shared item 1001 was fetched ONCE in Lunch and NEVER re-fetched in Dinner!
            # Dinner fetched ONLY 1002 (different price!) and 1004 (Dinner-only)!
            self.assertEqual(h["detail_fetches"].count(("L", "1001")), 1)
            self.assertEqual(h["detail_fetches"].count(("D", "1001")), 0)
            self.assertEqual(set(h["detail_fetches"]), {("L", "1001"), ("L", "1002"), ("L", "1003"), ("D", "1002"), ("D", "1004")})

            pub = json.loads(output.read_text())
            self.assertTrue(pub["menu_complete"])
            self.assertTrue(pub["daypart_coverage"]["merged"])
            self.assertEqual(pub["daypart_coverage"]["slice_count"], 2)
            self.assertEqual(len(pub["daypart_coverage"]["price_variants"]), 1)
            self.assertEqual(pub["option_groups_storage_version"], 1)
            self.assertEqual(len(pub["option_groups_table"]), 1)

            assess = json.loads(daypart_assessment_path(output).read_text())
            self.assertEqual(assess["verdict"], "confirmed_dayparting")
            self.assertEqual(assess["tier"], "B")

            m = orch.metrics(output, saved_target, requested=None)
            self.assertTrue(m["accepted"])
            self.assertTrue(m["menu_complete"])
            self.assertEqual(m["successful"], 5)

            parsed = parse_publication(pub, dedup_options=True)
            parsed_path = Path(tmp) / "parsed.json"
            atomic_json(parsed_path, parsed)
            loaded = load_menu(parsed_path, "camino-real", "activemenus")
            self.assertEqual(len(loaded), 5)
            by_id = {it.id: it for it in loaded}
            self.assertEqual(by_id["1002"].price_cents, 1099)
            self.assertEqual(by_id["1002@shift:dinner"].price_cents, 1499)

    def test_divergent_multipass_and_zombie_removal_and_graceful_budget_exhaustion(self):
        # 1) Multi-pass divergent capture with --detail-limit 2 per pass:
        #    Lunch has 1001, 1002, 1003 (3 items); Dinner has 1001, 1002, 1004 (3 items) -> 4 unique total
        lunch_spec = [
            ("100", "Tacos", [
                {"id": "1001", "name": "Soft Taco", "price_cents": 1200, "has_options": True},
                {"id": "1002", "name": "Hard Taco", "price_cents": 1150, "has_options": True},
            ]),
            ("101", "Lunch Specials", [
                {"id": "1003", "name": "Lunch Combo", "price_cents": 950, "has_options": True, "availability": "L"},
            ]),
            ("102", "Dinner Entrees", [
                {"id": "1004", "name": "Fajita Dinner", "price_cents": 1999, "has_options": True, "availability": "D"},
            ]),
        ]
        h = self._make_multishift_harness(
            lunch_spec=lunch_spec,
            dinner_spec=lunch_spec,
            lunch_visible={"1001", "1002", "1003"},
            dinner_visible={"1001", "1002", "1004"},
        )
        saved_target = orch.Target("Camino Real Mexican Grill", "Wyandotte", "3851 Fort Street", TARGET_URL)
        with TemporaryDirectory() as tmp, \
             patch.dict(os.environ, {"CAMOUFOX_PROXY_KIND": "static"}), \
             patch.object(scraper.Browser, "prepare", h["fake_prepare"]), \
             patch.object(scraper.Browser, "prepare_window", h["fake_prepare_window"]):
            output = Path(tmp) / "multipass-div.json"

            # Pass 1 (--detail-limit 2, --target-fraction 1.0): fetches 2 items in Lunch, probes Dinner (0 remaining detail_limit -> 0 Dinner fetches yet)
            cli1 = scraper.parser().parse_args([
                TARGET_URL, "--output", str(output), "--user", "p1", "--run-id", "mp1",
                "--target-fraction", "1.0", "--detail-limit", "2", "--request-delay", "0", "--retry-delay", "0",
            ])
            self.assertEqual(scraper.capture(cli1, client_class=h["FakeClient"]), 0)
            pub1 = json.loads(output.read_text())
            self.assertFalse(pub1["menu_complete"])
            self.assertEqual(len(pub1["new_successful_keys"]), 2)
            self.assertTrue(pub1["daypart_probe"]["shifts_diverged"])

            # Pass 2 (rolled Lunch slot + unlimited detail_limit): finishes remaining 1 Lunch item + 1 Dinner-only item (ZERO re-fetches of 1001/1002!)
            h["active"][0] = h["lunch_ctx_2"]
            h["base_clock"][0] = datetime.now(timezone.utc) - timedelta(seconds=10)
            cli2 = scraper.parser().parse_args([
                TARGET_URL, "--output", str(output), "--user", "p1", "--run-id", "mp2",
                "--target-fraction", "1.0", "--request-delay", "0", "--retry-delay", "0",
            ])
            self.assertEqual(scraper.capture(cli2, client_class=h["FakeClient"]), 0)
            pub2 = json.loads(output.read_text())
            self.assertTrue(pub2["menu_complete"])
            # Total detail fetches across BOTH passes == 4 unique items (zero duplicates!)
            self.assertEqual(len(h["detail_fetches"]), 4)
            self.assertEqual(len({iid for _, iid in h["detail_fetches"]}), 4)
            # Pass 2's new_successful_keys counts ONLY the 2 items newly fetched in Pass 2!
            self.assertEqual(len(pub2["new_successful_keys"]), 2)
            m = orch.metrics(output, saved_target, requested=None)
            self.assertTrue(m["accepted"])
            self.assertTrue(m["menu_complete"])
            self.assertEqual(m["successful"], 4)
            self.assertEqual(m["new_successful"], 2)

            # 2) Graceful budget exhaustion when --max-source-requests is tight: primary succeeds, shift probe stops cleanly!
            output_tight = Path(tmp) / "tight.json"
            h["active"][0] = h["lunch_ctx_1"]
            h["base_clock"][0] = datetime.now(timezone.utc) - timedelta(seconds=5)
            cli_tight = scraper.parser().parse_args([
                TARGET_URL, "--output", str(output_tight), "--user", "p1", "--run-id", "tight1",
                "--detail-limit", "1", "--max-source-requests", "7", "--request-delay", "0", "--retry-delay", "0",
            ])
            self.assertEqual(scraper.capture(cli_tight, client_class=h["FakeClient"]), 0)
            pub_tight = json.loads(output_tight.read_text())
            self.assertFalse(pub_tight["daypart_probe"]["probe_complete"])
            self.assertTrue(any(p.get("status") == "request_budget_exhausted" for p in pub_tight["daypart_probe"]["probed_shifts"]))
            # Still validates & is accepted!
            self.assertEqual(len(validate_publication(pub_tight, TARGET, requested=None)), 1)

        # 3) Same-slice re-scrape removes discontinued zombie item from Dinner without touching Lunch-only items
        with TemporaryDirectory() as tmp2:
            out_z = Path(tmp2) / "zombie.json"
            now_utc = datetime.now(timezone.utc)
            tomorrow = (now_utc.astimezone(TZ) + timedelta(days=1)).date()
            l_slot = datetime.combine(tomorrow, dt_time(12, 30), tzinfo=TZ)
            d_slot = datetime.combine(tomorrow, dt_time(18, 30), tzinfo=TZ)
            scope = {"provider": "activemenus", "restaurant_id": RESTAURANT_ID, "order_mode": "pickup"}

            l_pub, _, _, _, _ = _build_verified_slice(
                out_z, slot=l_slot, shift_code="L", observed_at=now_utc - timedelta(minutes=3),
                sections_spec=lunch_spec, visible_item_ids={"1001", "1003"}, run_id="z1",
            )
            d_pub_v1, _, _, _, _ = _build_verified_slice(
                out_z, slot=d_slot, shift_code="D", observed_at=now_utc - timedelta(minutes=2),
                sections_spec=lunch_spec, visible_item_ids={"1001", "1004"}, run_id="z1",
            )
            publish_merged_activemenus_slice(
                out_z, scope=scope, slice_id="shift:lunch", kind="window", label="Lunch (shift L)",
                document=l_pub, observed_at=now_utc - timedelta(minutes=3), complete=True,
                run_id="z1", requested_pickup_at=None,
            )
            m1, _, _ = publish_merged_activemenus_slice(
                out_z, scope=scope, slice_id="shift:dinner", kind="window", label="Dinner (shift D)",
                document=d_pub_v1, observed_at=now_utc - timedelta(minutes=2), complete=True,
                run_id="z1", requested_pickup_at=None,
            )
            self.assertIn(f"{RESTAURANT_ID}/1972120/1004", m1["details"])

            # Dinner re-scraped without discontinued item 1004 (only 1001 remains in Dinner!)
            dinner_spec_v2 = [
                ("100", "Tacos", [{"id": "1001", "name": "Soft Taco", "price_cents": 1200, "has_options": True}]),
            ]
            d_pub_v2, _, _, _, _ = _build_verified_slice(
                out_z, slot=d_slot, shift_code="D", observed_at=now_utc - timedelta(minutes=1),
                sections_spec=dinner_spec_v2, visible_item_ids={"1001"}, run_id="z2",
            )
            m2, _, _ = publish_merged_activemenus_slice(
                out_z, scope=scope, slice_id="shift:dinner", kind="window", label="Dinner (shift D)",
                document=d_pub_v2, observed_at=now_utc - timedelta(minutes=1), complete=True,
                run_id="z2", requested_pickup_at=None,
            )
            # Discontinued Dinner item 1004 is gone from details (and ineligible), while Lunch-only 1003 survives!
            self.assertNotIn(f"{RESTAURANT_ID}/1972120/1004", m2["details"])
            self.assertIn(f"{RESTAURANT_ID}/1972120/1003", m2["details"])
            self.assertTrue(m2["catalog"]["items"][f"{RESTAURANT_ID}/1972120/1003"]["eligible"])
            self.assertFalse(m2["catalog"]["items"][f"{RESTAURANT_ID}/1972120/1004"]["eligible"])
            self.assertTrue(m2["menu_complete"])

    def test_prepare_window_closes_modal_cleanly_on_unavailable_date_or_time(self):
        client = Mock()
        browser = Browser(client, "tab", TARGET, Pacing({}), 10)
        base_state = {
            "url": TARGET_URL,
            "observed_at": "2026-11-19T15:00:00Z",
            "merchant": "Camino Real Mexican Grill",
            "address": ADDRESS_DISPLAY,
            "fulfillment": "Pickup > 11:30 AM, 11/19",
            "scheduler": False,
            "time_open": False,
            "modes": ["Pickup"],
            "time_label": "Select your pickup time",
            "current_time": "11:30 AM",
            "active_day": "Today\nNov 19",
            "day_chips": ["Today\nNov 19", "Tomorrow\nNov 20"],
            "choices": ["11:30 AM", "12:00 PM"],
            "cookie": None,
            "native_cards": 10,
            "resources": [{"url": "https://www.fivestar.express/rest_api/lightning/v1/menu/1/skip-options?restaurant=83622", "start": 1, "finish": 2}],
        }
        open_state = {**base_state, "scheduler": True}
        closed_after_esc = {**base_state, "scheduler": False}
        # Sequence: blocker check, initial state, click NAV -> opened, date miss -> close_scheduler (open, press Escape -> closed)
        states = [base_state, base_state, open_state, open_state, open_state, closed_after_esc]
        client.evaluate.side_effect = lambda tab, expr, timeout=90: states.pop(0) if states else closed_after_esc

        st, chosen, reason = browser.prepare_window(
            service_date="2026-11-25",
            window_start_min=16 * 60,
            window_end_min=21 * 60,
            preferred_min=18 * 60 + 30,
            timezone="America/Detroit",
        )
        self.assertIsNone(st)
        self.assertIsNone(chosen)
        self.assertEqual(reason, "date_outside_native_chips")
        client.press.assert_called_once_with("tab", "Escape")

    def test_orchestrator_forwards_activemenus_daypart_mode_flag(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = root / "targets.json"
            manifest.write_text(json.dumps({
                "provider": "activemenus",
                "targets": [{
                    "name": "Camino Real Mexican Grill",
                    "city": "Wyandotte",
                    "street": "3851 Fort Street",
                    "ordering_url": TARGET_URL,
                }],
            }))
            args = fleet.parser().parse_args([
                "--providers", "activemenus",
                "--activemenus-targets", str(manifest),
                "--activemenus-output-dir", str(root / "out"),
                "--activemenus-daypart-mode", "all-shifts",
                "--log-dir", str(root / "logs"),
                "--average-concurrency", "1",
            ])
            args.output_dir = args.activemenus_output_dir
            provider = orch.provider_adapter(args)
            targets = provider.load_targets()
            state = {"jobs": {}}
            with patch.object(orch.subprocess, "Popen") as popen:
                popen.return_value.pid = 7777
                orch.launch_worker("profile-a", targets[0], "pickup", 1.5, state, args)
                cmd = popen.call_args.args[0]
            self.assertEqual(cmd[cmd.index("--daypart-mode") + 1], "all-shifts")


if __name__ == "__main__":
    unittest.main()
