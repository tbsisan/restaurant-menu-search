#!/usr/bin/env python3
"""Toast Online Ordering daypart assessment, schedule parsing, canonical window planning, and lossless slice merging.

Empirical findings from saved Toast Online Ordering artifacts (``toast_spike/`` and
``artifacts/toast-investigation-20261109`` / ``off-hours-20261215``):
- Active menus are mounted simultaneously in DOM (``<div id="menu-<uuid>">``) and
  JSON-LD (``Restaurant.hasMenu.hasMenuSection``); top nav tabs (``menu-tab-*``)
  are scroll-jump links rather than hidden panels.
- However, Toast's SSR query ``paginatedMenuItems`` runs with
  ``respectAvailability: true`` against the currently selected fulfillment time
  (ASAP when open, next scheduled pickup slot when closed), omitting inactive
  daypart menus from BOTH DOM and JSON-LD (confirmed live across La Jali's
  ``Taco Tuesday Specials`` / ``Happy Hour`` / missing Breakfast & Brunch,
  Lava Lounge Too's ``Lunch Special``, Paradise Street Eats' ``Lunch Thali
  Specials`` & weekday/weekend ``All Day Menu`` vs ``All Day Menu.``, and Level
  Zero's ``$10 Tuesday``).
- Toast also supports time-specific item pricing on identical ``item_id``s
  (confirmed on Lava Lounge Too Hookah items jumping $6-$10 between 4:31 PM and
  6:09 PM EST).
- ``window.__OO_STATE__`` does NOT expose menu-level availability hours, so a
  single live Toast pass remains Tier-B (positive-only dayparting signal). It
  DOES expose store-wide ``upcomingSchedules`` daily open/close periods and up
  to 15 days of 15-minute ``futureSchedule`` pickup timestamps.

This module shares the exact ``<output>.dayparts.json`` ledger schema, TTL
reconciliation, price-variant safety, and ``DaypartAssessment`` contract from
``menu_daypart_merge.py`` and ``menu_daypart_policy.py`` without modifying those
shared files.
"""
from __future__ import annotations

import copy
from datetime import date, datetime, time as dt_time, timedelta, timezone
import json
import math
from pathlib import Path
import re
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo

from menu_capture_storage import atomic_json, capture_lock, read_artifact
from menu_daypart_merge import (
    COVERAGE_VERSION,
    LEDGER_VERSION,
    _build_coverage_summary,
    _is_same_cycle_variant,
    _merge_string_list,
    _parse_price_cents,
    _safe_slice_filename,
    _validate_scope,
    ledger_path,
    load_active_slice_documents,
    new_ledger,
    read_ledger,
    reconcile_slices,
)
from menu_daypart_policy import (
    CANONICAL_DOORDASH_WINDOWS,
    DEFAULT_POLICY,
    SHELF_NAMES,
    WEEKDAY_NAMES,
    CanonicalWindowSpec,
    DaypartAssessment,
    RecheckPolicy,
    collect_paired_daypart_assessments,
    format_utc,
    is_daypart_label,
    parse_time_to_minutes,
    parse_utc,
)
from menu_options_storage import compact_toast_document, expand_toast_document
from toast_harvest_state import (
    FEATURED_ITEMS,
    MODAL_CAPTURED,
    MODAL_CONFIRMED_OPTIONLESS,
    MODAL_OUTCOME_FIELDS,
    modal_outcome,
)
from toast_options_api import menu_page_identity, reusable_capture


# Read-only DOM + embedded ordering-state probe for schedule & fulfillment status.
# Never evaluates page JavaScript; ordering_state is decoded safely in Python.
TOAST_SCHEDULE_STATE_JS = r"""(() => {
  let ordering = null;
  for (const script of document.scripts) {
    const text = script.textContent || '';
    const match = text.match(/^\s*window\.__OO_STATE__\s*=\s*/m);
    if (match) {
      ordering = text.slice(match.index + match[0].length);
      break;
    }
  }
  const timeEl = document.querySelector('[data-testid="fulfillment-time-string"], [data-testid="fulfillment-time-summary"]');
  const panelEl = document.querySelector('[data-testid="fulfillment-panel"]');
  const tabs = [...document.querySelectorAll('[data-testid^="menu-tab-"]')].map(
    el => (el.textContent || '').trim()
  ).filter(Boolean);
  return {
    source_url: location.href,
    ordering_state: ordering,
    fulfillment_time_text: timeEl ? (timeEl.textContent || '').replace(/\s+/g, ' ').trim() : null,
    fulfillment_panel_text: panelEl ? (panelEl.textContent || '').replace(/\s+/g, ' ').trim() : null,
    menu_tabs: tabs,
  };
})()""".strip()


def _clean(value: Any) -> str:
    return " ".join(value.split()).casefold() if isinstance(value, str) else ""


def assessment_path(output_path: str | Path) -> Path:
    out = Path(output_path).resolve()
    return out.with_name(out.stem + ".daypart-assessment.json")


def slices_dir_path(output_path: str | Path) -> Path:
    out = Path(output_path).resolve()
    return out.parent / f"{out.stem}-raw" / "daypart-slices"


def toast_scope(source_url: str) -> dict[str, str]:
    """Build a deterministic daypart ledger scope matching Toast observation history."""
    identity = menu_page_identity(source_url)
    source_mode = parse_qs(urlsplit(source_url).query).get("diningOption", [None])[-1]
    mode = "pickup" if identity[0] == "toast.app" else {
        "takeout": "pickup", "delivery": "delivery"
    }.get(source_mode, source_mode or "unspecified")
    return {
        "provider": "toast",
        "restaurant_id": json.dumps(identity, separators=(",", ":")),
        "order_mode": mode,
    }


# ---------------------------------------------------------------------------
# 1. JSON-LD Top-Level Menu & Embedded __OO_STATE__ Schedule Extraction
# ---------------------------------------------------------------------------

def extract_jsonld_menus(source_url: str, jsonld: list[str] | None) -> list[dict[str, Any]]:
    """Extract Toast's top-level Menu hierarchy from source-bound JSON-LD.

    Toast JSON-LD models ``Restaurant.hasMenu.hasMenuSection`` as top-level Toast
    Menus (e.g., ``Lunch Thali Specials``, ``Taco Tuesday Specials``, ``$10 Tuesday``),
    and nested ``hasMenuSection`` arrays as leaf MenuGroups.
    """
    if not isinstance(jsonld, list) or not jsonld:
        return []
    try:
        identity = menu_page_identity(source_url)
    except ValueError:
        return []

    menus_out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    def _collect_group_items(node: dict[str, Any], group_ids: list[str], group_names: list[str], item_ids: list[str]) -> None:
        raw_id = str(node.get("@id") or "")
        gid = unquote(urlsplit(raw_id).fragment) if "#" in raw_id else ""
        gname = str(node.get("name") or "").strip()
        sub_sections = node.get("hasMenuSection")
        if isinstance(sub_sections, dict):
            sub_sections = [sub_sections]
        direct_items = node.get("hasMenuItem")
        if isinstance(direct_items, dict):
            direct_items = [direct_items]

        if isinstance(direct_items, list) and direct_items:
            if gid and gid not in group_ids:
                group_ids.append(gid)
            if gname and gname not in group_names:
                group_names.append(gname)
            for item in direct_items:
                if not isinstance(item, dict) or not item.get("url"):
                    continue
                try:
                    if menu_page_identity(item["url"]) != identity:
                        continue
                except ValueError:
                    continue
                iid = unquote(urlsplit(item["url"]).path.rsplit("_", 1)[-1])
                if iid and iid not in item_ids:
                    item_ids.append(iid)

        if isinstance(sub_sections, list):
            for child in sub_sections:
                if isinstance(child, dict):
                    _collect_group_items(child, group_ids, group_names, item_ids)

    def _walk_restaurant(node: Any) -> None:
        if isinstance(node, list):
            for child in node:
                _walk_restaurant(child)
            return
        if not isinstance(node, dict):
            return
        if node.get("@type") == "Restaurant" and "hasMenu" in node:
            try:
                if menu_page_identity(node.get("@id") or node.get("url", "")) != identity:
                    return
            except ValueError:
                return
            has_menu = node["hasMenu"]
            menu_roots = has_menu if isinstance(has_menu, list) else [has_menu]
            for mroot in menu_roots:
                if not isinstance(mroot, dict):
                    continue
                top_secs = mroot.get("hasMenuSection") or []
                if isinstance(top_secs, dict):
                    top_secs = [top_secs]
                for top in top_secs:
                    if not isinstance(top, dict):
                        continue
                    raw_id = str(top.get("@id") or "")
                    try:
                        if raw_id and menu_page_identity(raw_id) != identity:
                            continue
                    except ValueError:
                        continue
                    mid = unquote(urlsplit(raw_id).fragment) if "#" in raw_id else ""
                    mname = str(top.get("name") or "").strip()
                    key = mid or mname
                    if not key or key in seen_ids:
                        continue
                    seen_ids.add(key)
                    group_ids: list[str] = []
                    group_names: list[str] = []
                    item_ids: list[str] = []
                    _collect_group_items(top, group_ids, group_names, item_ids)
                    menus_out.append({
                        "menu_id": mid or None,
                        "name": mname,
                        "group_ids": group_ids,
                        "group_names": group_names,
                        "item_ids": item_ids,
                    })
        for child in node.get("@graph") or []:
            _walk_restaurant(child)

    for raw in jsonld:
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            continue
        _walk_restaurant(parsed)
    return menus_out


def extract_ordering_state_schedule(
    ordering_state: str | dict[str, Any] | None,
    *,
    restaurant_guid: str | None = None,
    dining_option: str = "takeout",
) -> dict[str, Any]:
    """Decode Toast's embedded ``window.__OO_STATE__`` for store hours, future slots, and menus."""
    empty: dict[str, Any] = {
        "restaurant_guid": restaurant_guid,
        "timezone": None,
        "behavior": "DELIVERY" if str(dining_option).lower() == "delivery" else "TAKE_OUT",
        "asap_available": None,
        "daily_schedules": [],
        "future_schedule_dates": [],
        "menus": [],
        "respect_availability": None,
    }
    if ordering_state is None:
        return empty
    if isinstance(ordering_state, str):
        text = ordering_state.lstrip()
        if not text:
            return empty
        try:
            state, _ = json.JSONDecoder().raw_decode(text)
        except (ValueError, TypeError):
            return empty
    elif isinstance(ordering_state, dict):
        state = ordering_state
    else:
        return empty

    if not isinstance(state, dict):
        return empty
    root_query = state.get("ROOT_QUERY")
    if not isinstance(root_query, dict):
        return empty

    behavior = empty["behavior"]

    # 1. Locate Restaurant node (schedule + timezone + guid)
    rest_obj: dict[str, Any] | None = None
    for key, val in root_query.items():
        if not (key.startswith("restaurantV2(") or key.startswith("restaurantV2ByShortUrl(")):
            continue
        target = state.get(val["__ref"], {}) if isinstance(val, dict) and "__ref" in val else val
        if not isinstance(target, dict) or target.get("__typename") != "Restaurant":
            continue
        if restaurant_guid and target.get("guid") != restaurant_guid:
            continue
        rest_obj = target
        break

    resolved_guid = restaurant_guid or (rest_obj.get("guid") if isinstance(rest_obj, dict) else None)
    tz_name = rest_obj.get("timeZoneId") if isinstance(rest_obj, dict) else None

    daily_schedules: list[dict[str, Any]] = []
    asap_available: bool | None = None
    if isinstance(rest_obj, dict) and isinstance(rest_obj.get("schedule"), dict):
        sched = rest_obj["schedule"]
        if behavior == "TAKE_OUT" and isinstance(sched.get("asapAvailableForTakeout"), bool):
            asap_available = sched["asapAvailableForTakeout"]
        elif behavior == "DELIVERY" and isinstance(sched.get("asapAvailableForDelivery"), bool):
            asap_available = sched["asapAvailableForDelivery"]
        for upcoming in sched.get("upcomingSchedules") or []:
            if not isinstance(upcoming, dict) or upcoming.get("behavior") != behavior:
                continue
            for ds in upcoming.get("dailySchedules") or []:
                if not isinstance(ds, dict) or not ds.get("date"):
                    continue
                periods = []
                for sp in ds.get("servicePeriods") or []:
                    if isinstance(sp, dict) and sp.get("startTime") and sp.get("endTime"):
                        periods.append({
                            "start_time": str(sp["startTime"]),
                            "end_time": str(sp["endTime"]),
                        })
                daily_schedules.append({
                    "date": str(ds["date"]),
                    "override_description": ds.get("overrideDescription"),
                    "service_periods": periods,
                })

    # 2. Locate diningOptions for futureSchedule (typically 15-day 15-min slots)
    future_dates: list[dict[str, Any]] = []
    for key, val in root_query.items():
        if not key.startswith("diningOptions(") or not isinstance(val, list):
            continue
        if resolved_guid and resolved_guid not in key:
            continue
        for opt in val:
            if not isinstance(opt, dict) or opt.get("behavior") != behavior:
                continue
            asap = opt.get("asapSchedule")
            if isinstance(asap, dict) and isinstance(asap.get("availableNow"), bool):
                asap_available = asap["availableNow"]
            fsched = opt.get("futureSchedule")
            if isinstance(fsched, dict):
                for entry in fsched.get("dates") or []:
                    if not isinstance(entry, dict) or not entry.get("date"):
                        continue
                    times = [
                        str(t["time"])
                        for t in (entry.get("times") or [])
                        if isinstance(t, dict) and t.get("time")
                    ]
                    if times:
                        future_dates.append({"date": str(entry["date"]), "times": times})
        break

    # 3. Locate paginatedMenuItems query metadata & mounted Menu objects
    menus: list[dict[str, Any]] = []
    respect_availability: bool | None = None
    for key, page in root_query.items():
        if not key.startswith("paginatedMenuItems:") or not isinstance(page, dict):
            continue
        try:
            qargs = json.loads(key.split(":", 1)[1])
            qinput = qargs.get("input") or {}
        except (ValueError, TypeError, AttributeError):
            continue
        if resolved_guid and qinput.get("restaurantGuid") != resolved_guid:
            continue
        if isinstance(qinput.get("respectAvailability"), bool):
            respect_availability = qinput["respectAvailability"]
        for ref in page.get("menus") or []:
            menu_obj = state.get(ref.get("__ref"), {}) if isinstance(ref, dict) else {}
            if not isinstance(menu_obj, dict) or menu_obj.get("__typename") != "Menu":
                continue
            gids = []
            gnames = []
            for grp in menu_obj.get("groups") or []:
                if isinstance(grp, dict) and grp.get("__typename") == "MenuGroup":
                    if grp.get("guid"):
                        gids.append(str(grp["guid"]))
                    if grp.get("name"):
                        gnames.append(str(grp["name"]).strip())
            menus.append({
                "menu_id": menu_obj.get("id"),
                "name": str(menu_obj.get("name") or "").strip(),
                "description": str(menu_obj.get("description") or "").strip(),
                "group_ids": gids,
                "group_names": gnames,
            })
        break

    return {
        "restaurant_guid": resolved_guid,
        "timezone": tz_name,
        "behavior": behavior,
        "asap_available": asap_available,
        "daily_schedules": daily_schedules,
        "future_schedule_dates": future_dates,
        "menus": menus,
        "respect_availability": respect_availability,
    }


# ---------------------------------------------------------------------------
# 2. Toast Live Slice Bucketing (Day-Class + Time-of-Day)
# ---------------------------------------------------------------------------

def infer_toast_live_slice(
    observed_at: str | datetime,
    *,
    timezone_name: str = "America/Detroit",
    explicit_slice_id: str | None = None,
    explicit_kind: str | None = None,
    explicit_label: str | None = None,
    scheduled_for: dict[str, Any] | None = None,
) -> tuple[str, str, str]:
    """Derive a deterministic ``(slice_id, kind, label)`` preserving day-class & time-of-day.

    Buckets live passes by ``(weekday | tuesday | weekend) x (breakfast | lunch |
    afternoon | dinner | late_night)`` so Tuesday specials (e.g., Level Zero
    ``$10 Tuesday``, La Jali ``Taco Tuesday Specials``) and weekend menus (e.g.,
    Paradise ``All Day Menu.`` / ``Brunch Thali Specials``) are never overwritten
    by weekday passes in the same time-of-day bucket, while re-scraping the same
    slot still cleanly replaces discontinued items.
    """
    if explicit_slice_id and str(explicit_slice_id).strip():
        sid = str(explicit_slice_id).strip()
        kind = explicit_kind or ("window" if scheduled_for else "live")
        label = explicit_label or sid
        return sid, kind, label

    obs_utc = parse_utc(observed_at) or datetime.now(timezone.utc)
    try:
        local = obs_utc.astimezone(ZoneInfo(timezone_name))
    except Exception:
        local = obs_utc

    wd = local.weekday()
    if wd == 1:
        day_key, day_label = "tuesday", "Tuesday"
    elif wd in (5, 6):
        day_key, day_label = "weekend", "Weekend"
    else:
        day_key, day_label = "weekday", "Weekday"

    mins = local.hour * 60 + local.minute
    if mins < 11 * 60:
        period_key, period_label = "breakfast", "Breakfast / Morning"
    elif mins < 15 * 60:
        period_key, period_label = "lunch", "Lunch / Midday"
    elif mins < 17 * 60:
        period_key, period_label = "afternoon", "Afternoon / Happy Hour"
    elif mins < 21 * 60:
        period_key, period_label = "dinner", "Dinner / Evening"
    else:
        period_key, period_label = "late_night", "Late Night"

    kind = explicit_kind or ("window" if scheduled_for else "live")
    prefix = "window" if kind == "window" else "live"
    slice_id = f"{prefix}:{day_key}_{period_key}"
    label = explicit_label or f"{'Scheduled' if kind == 'window' else 'Live'} {day_label} {period_label}"
    return slice_id, kind, label


# ---------------------------------------------------------------------------
# 3. Toast Structured DaypartAssessment (Tier-B Positive Evidence Assessor)
# ---------------------------------------------------------------------------

def _history_drift_signals(
    history: dict[str, Any] | None,
    *,
    same_cycle_hours: float = 48.0,
) -> dict[str, Any]:
    """Detect category disappearance, menu drift, and same-cycle item price jumps in Toast history."""
    out = {
        "daypart_category_drift": [],
        "complete_category_drift": [],
        "same_cycle_price_drift_items": [],
        "all_category_names": [],
        "history_top_menu_names": [],
        "top_menu_drift": [],
    }
    if not isinstance(history, dict):
        return out
    invs = history.get("inventories")
    snaps = history.get("snapshots")
    if not isinstance(invs, dict) or not invs:
        return out

    all_cat_names: set[str] = set()
    cat_sets_all: list[set[str]] = []
    complete_inv_ids: set[str] = set()
    if isinstance(snaps, list):
        for s in snaps:
            if isinstance(s, dict) and s.get("complete") is True and s.get("inventory_id"):
                complete_inv_ids.add(str(s["inventory_id"]))

    cat_sets_complete: list[set[str]] = []
    for inv_id, inv in invs.items():
        if not isinstance(inv, dict):
            continue
        cats = inv.get("categories")
        if not isinstance(cats, dict):
            continue
        names = {
            str(v).strip()
            for v in cats.values()
            if isinstance(v, str) and v.strip() and _clean(v) not in SHELF_NAMES
        }
        if names:
            all_cat_names.update(names)
            cat_sets_all.append(names)
            if str(inv_id) in complete_inv_ids:
                cat_sets_complete.append(names)

    out["all_category_names"] = sorted(all_cat_names)
    if len(cat_sets_all) >= 2:
        diff_all = set().union(*cat_sets_all) - set.intersection(*cat_sets_all)
        out["daypart_category_drift"] = sorted(c for c in diff_all if is_daypart_label(c))
    if len(cat_sets_complete) >= 2:
        diff_comp = set().union(*cat_sets_complete) - set.intersection(*cat_sets_complete)
        out["complete_category_drift"] = sorted(diff_comp)

    # Check same-cycle price jumps on identical item_ids across snapshots (e.g. Lava Lounge Hookah $15->$21)
    if isinstance(snaps, list) and len(snaps) >= 2:
        price_events: dict[str, list[tuple[datetime, int, str]]] = {}
        for snap in snaps:
            if not isinstance(snap, dict):
                continue
            ts = parse_utc(snap.get("started_at") or snap.get("finished_at"))
            inv = invs.get(snap.get("inventory_id"))
            if ts is None or not isinstance(inv, dict):
                continue
            items_map = inv.get("items")
            if not isinstance(items_map, dict):
                continue
            for iid, rec in items_map.items():
                if not isinstance(rec, dict):
                    continue
                fields = rec.get("fields") or {}
                cents = _parse_price_cents(fields.get("price_text"))
                if cents is not None:
                    price_events.setdefault(str(iid), []).append((ts, cents, str(fields.get("name") or iid)))
        drifted_names: set[str] = set()
        for iid, events in price_events.items():
            if len(events) < 2:
                continue
            distinct_prices = {c for _, c, _ in events}
            if len(distinct_prices) < 2:
                continue
            events.sort(key=lambda row: row[0])
            for idx in range(len(events)):
                t1, c1, name1 = events[idx]
                for t2, c2, _ in events[idx + 1:]:
                    if (t2 - t1).total_seconds() > same_cycle_hours * 3600.0:
                        break
                    if c1 != c2:
                        drifted_names.add(name1)
                        break
                if name1 in drifted_names:
                    break
        out["same_cycle_price_drift_items"] = sorted(drifted_names)

    # Also recover top-level JSON-LD menu names across unique history source artifacts
    # (catches menus like "Taco Tuesday Specials", "Happy Hour", "$10 Tuesday" whose
    # leaf categories like "Tacos" or "$10 meal" do not themselves match daypart regex).
    if isinstance(snaps, list):
        seen_artifact_paths: set[str] = set()
        menu_sets_per_snap: list[set[str]] = []
        top_menus_all: set[str] = set()
        for snap in snaps:
            if not isinstance(snap, dict):
                continue
            src_art = (snap.get("diagnostics") or {}).get("source_artifact")
            if not isinstance(src_art, dict) or not isinstance(src_art.get("path"), str):
                continue
            apath = src_art["path"]
            if apath in seen_artifact_paths:
                continue
            seen_artifact_paths.add(apath)
            try:
                raw_doc = json.loads(read_artifact(src_art))
            except Exception:
                continue
            raw_snap = raw_doc.get("snapshot") if isinstance(raw_doc, dict) else None
            if not isinstance(raw_snap, dict):
                continue
            s_url = raw_snap.get("source_url") or raw_doc.get("resolved_source_url") or raw_doc.get("requested_source_url") or ""
            s_menus = extract_jsonld_menus(s_url, raw_snap.get("jsonld"))
            names = {m["name"] for m in s_menus if isinstance(m, dict) and m.get("name")}
            if names:
                top_menus_all.update(names)
                menu_sets_per_snap.append(names)
        out["history_top_menu_names"] = sorted(top_menus_all)
        if len(menu_sets_per_snap) >= 2:
            out["top_menu_drift"] = sorted(set().union(*menu_sets_per_snap) - set.intersection(*menu_sets_per_snap))
        else:
            out["top_menu_drift"] = []
    else:
        out["top_menu_drift"] = []

    return out


def assess_toast_dayparting(
    *,
    menu_doc: dict[str, Any] | None = None,
    jsonld_menus: list[dict[str, Any]] | None = None,
    ordering_schedule: dict[str, Any] | None = None,
    history: dict[str, Any] | None = None,
    ledger: dict[str, Any] | None = None,
    observed_at: str | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> DaypartAssessment:
    """Emit a structured ``DaypartAssessment`` for Toast (Tier-B positive-only).

    Toast's SSR ``paginatedMenuItems`` query runs with ``respectAvailability: true``
    and does not publish menu-level hours, so absence of positive signals on a
    single pass yields ``verdict="unknown"`` rather than ``"no_dayparting"``.
    """
    reasons: list[str] = []
    menu_names_set: set[str] = set()
    daypart_cats: set[str] = set()
    windows_hint: list[dict[str, Any]] = []

    # 1. Top-level Toast Menu names from JSON-LD and __OO_STATE__
    for m in (jsonld_menus or []):
        if isinstance(m, dict) and isinstance(m.get("name"), str) and m["name"].strip():
            mname = m["name"].strip()
            menu_names_set.add(mname)
            if is_daypart_label(mname):
                daypart_cats.add(mname)
    if isinstance(ordering_schedule, dict):
        for m in ordering_schedule.get("menus") or []:
            if isinstance(m, dict) and isinstance(m.get("name"), str) and m["name"].strip():
                mname = m["name"].strip()
                menu_names_set.add(mname)
                if is_daypart_label(mname):
                    daypart_cats.add(mname)
        for ds in ordering_schedule.get("daily_schedules") or []:
            if not isinstance(ds, dict):
                continue
            dstr = ds.get("date")
            for sp in ds.get("service_periods") or []:
                if not isinstance(sp, dict):
                    continue
                st = parse_time_to_minutes(str(sp.get("start_time") or "")[:5])
                et = parse_time_to_minutes(str(sp.get("end_time") or "")[:5])
                if st is not None and et is not None:
                    windows_hint.append({
                        "date": dstr,
                        "start_min": st,
                        "end_min": et,
                    })

    daypart_menus = sorted(m for m in menu_names_set if is_daypart_label(m))
    if daypart_menus:
        reasons.append(f"toast_daypart_menu_names:{','.join(daypart_menus[:5])}")

    # 2. Leaf section names from menu_doc
    section_names: set[str] = set()
    if isinstance(menu_doc, dict):
        for entry in menu_doc.get("result") or []:
            if not isinstance(entry, dict):
                continue
            for sec in [entry.get("section"), *(entry.get("sections") or [])]:
                if isinstance(sec, str) and sec.strip() and _clean(sec) not in SHELF_NAMES:
                    section_names.add(sec.strip())
        for entry in (menu_doc.get("harvest") or {}).get("historical_entries") or []:
            if isinstance(entry, dict) and isinstance(entry.get("section"), str) and entry["section"].strip():
                sec = entry["section"].strip()
                if _clean(sec) not in SHELF_NAMES:
                    section_names.add(sec)

    # 3. Discovery-history drift (category disappearance, top-level menu drift & same-cycle price jumps)
    drift = _history_drift_signals(history, same_cycle_hours=policy.same_cycle_variant_hours)
    section_names.update(drift["all_category_names"])
    for hm in drift.get("history_top_menu_names") or []:
        menu_names_set.add(hm)
        if is_daypart_label(hm):
            daypart_cats.add(hm)

    # Re-evaluate daypart menu names including historical JSON-LD top-level menus
    all_daypart_menus = sorted(m for m in menu_names_set if is_daypart_label(m))
    if all_daypart_menus:
        reasons = [r for r in reasons if not r.startswith("toast_daypart_menu_names:")]
        reasons.insert(0, f"toast_daypart_menu_names:{','.join(all_daypart_menus[:5])}")

    if drift.get("top_menu_drift"):
        reasons.append(f"toast_history_menu_drift:{','.join(drift['top_menu_drift'][:5])}")

    daypart_sections = sorted(s for s in section_names if is_daypart_label(s))
    daypart_cats.update(daypart_sections)
    if daypart_sections:
        reasons.append(f"toast_daypart_section_names:{','.join(daypart_sections[:5])}")

    if drift["daypart_category_drift"]:
        daypart_cats.update(drift["daypart_category_drift"])
        reasons.append(f"toast_history_daypart_drift:{','.join(drift['daypart_category_drift'][:5])}")
    elif drift["complete_category_drift"]:
        reasons.append(f"toast_history_complete_category_drift:{','.join(drift['complete_category_drift'][:5])}")

    if drift["same_cycle_price_drift_items"]:
        reasons.append(f"toast_same_cycle_price_drift:{len(drift['same_cycle_price_drift_items'])}")

    # 4. Ledger multi-slice evidence
    coverage = (menu_doc or {}).get("daypart_coverage") if isinstance(menu_doc, dict) else None
    if isinstance(coverage, dict):
        if coverage.get("price_variants"):
            reasons.append(f"toast_daypart_price_variants:{len(coverage['price_variants'])}")
    if isinstance(ledger, dict):
        active_slices = [s for s in (ledger.get("slices") or {}).values() if isinstance(s, dict) and s.get("status") != "retired"]
        if len(active_slices) >= 2:
            sec_sets = [
                {str(x).strip() for x in (s.get("section_names") or []) if isinstance(x, str) and x.strip() and _clean(x) not in SHELF_NAMES}
                for s in active_slices
            ]
            sec_sets = [ss for ss in sec_sets if ss]
            if len(sec_sets) >= 2:
                slice_diff = sorted(set().union(*sec_sets) - set.intersection(*sec_sets))
                if slice_diff:
                    reasons.append(f"toast_slice_section_delta:{','.join(slice_diff[:5])}")
                    daypart_cats.update(c for c in slice_diff if is_daypart_label(c))

    if observed_at is None:
        observed_at = format_utc(datetime.now(timezone.utc))

    if reasons:
        return DaypartAssessment(
            provider="toast",
            verdict="confirmed_dayparting",
            tier="B",
            observed_at=observed_at,
            reasons=reasons,
            menu_names=sorted(menu_names_set),
            daypart_categories=sorted(daypart_cats),
            windows_hint=windows_hint,
        )

    return DaypartAssessment(
        provider="toast",
        verdict="unknown",
        tier="B",
        observed_at=observed_at,
        reasons=["toast_single_pass_respects_availability_no_positive_signal"],
        menu_names=sorted(menu_names_set),
        windows_hint=windows_hint,
    )


def write_toast_daypart_assessment(output_path: str | Path, assessment: DaypartAssessment) -> dict[str, str]:
    return atomic_json(assessment_path(output_path), assessment.to_dict())


# ---------------------------------------------------------------------------
# 4. Canonical Window Planning Using Toast upcomingSchedules & 15-Day futureSchedule
# ---------------------------------------------------------------------------

def _parse_iso_slot(value: str) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    # Handle "+0000" / "-0500" offset without colon as well as ISO-8601
    if re.search(r"[+-]\d{4}$", text):
        text = text[:-2] + ":" + text[-2:]
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _daily_schedule_spans_by_date(daily_schedules: list[dict[str, Any]] | None) -> dict[str, list[tuple[int, int]]]:
    spans: dict[str, list[tuple[int, int]]] = {}
    for entry in daily_schedules or []:
        if not isinstance(entry, dict) or not entry.get("date"):
            continue
        day_spans: list[tuple[int, int]] = []
        for sp in entry.get("service_periods") or []:
            if not isinstance(sp, dict):
                continue
            st = parse_time_to_minutes(str(sp.get("start_time") or "")[:5])
            et = parse_time_to_minutes(str(sp.get("end_time") or "")[:5])
            if st is None or et is None:
                continue
            if et <= st:
                et += 24 * 60
            day_spans.append((st, et))
        spans[str(entry["date"])] = day_spans
    return spans


def _minute_in_any_span(minute: int, day_spans: list[tuple[int, int]] | None) -> bool:
    if day_spans is None:
        return True
    if not day_spans:
        return False
    for st, et in day_spans:
        if st <= minute <= et - 20:
            return True
        if et > 24 * 60 and st <= minute + 24 * 60 <= et - 20:
            return True
    return False


def _nearest_future_slot(
    future_slots_local: list[tuple[datetime, str]],
    target_dt: datetime,
    *,
    max_delta_minutes: int = 30,
) -> tuple[datetime, str] | None:
    best: tuple[float, datetime, str] | None = None
    for slot_local, raw_iso in future_slots_local:
        diff_min = abs((slot_local - target_dt).total_seconds()) / 60.0
        if diff_min <= max_delta_minutes:
            if best is None or diff_min < best[0]:
                best = (diff_min, slot_local, raw_iso)
    return (best[1], best[2]) if best is not None else None


def resolve_toast_canonical_windows(
    *,
    reference_now: datetime,
    timezone_name: str = "America/Detroit",
    daily_schedules: list[dict[str, Any]] | None = None,
    future_schedule_dates: list[dict[str, Any]] | None = None,
    windows: tuple[CanonicalWindowSpec, ...] = CANONICAL_DOORDASH_WINDOWS,
    horizon_days: int = 14,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Resolve canonical daypart probe windows against Toast's daily schedules & 15-day futureSchedule."""
    tz = ZoneInfo(timezone_name)
    now_local = reference_now.astimezone(tz)
    earliest_local = now_local + timedelta(minutes=policy.min_lead_minutes)

    spans_by_date = _daily_schedule_spans_by_date(daily_schedules)
    # Build weekday fallback spans from daily_schedules in case horizon exceeds upcomingSchedules length
    spans_by_weekday: dict[int, list[tuple[int, int]]] = {}
    for dstr, day_spans in spans_by_date.items():
        try:
            wd = date.fromisoformat(dstr).weekday()
        except ValueError:
            continue
        if day_spans or wd not in spans_by_weekday:
            spans_by_weekday[wd] = day_spans

    # Index futureSchedule ISO slots by local date
    slots_by_date: dict[str, list[tuple[datetime, str]]] = {}
    for entry in future_schedule_dates or []:
        if not isinstance(entry, dict):
            continue
        for raw_iso in entry.get("times") or []:
            dt_obj = _parse_iso_slot(str(raw_iso))
            if dt_obj is None:
                continue
            loc = dt_obj.astimezone(tz)
            slots_by_date.setdefault(loc.date().isoformat(), []).append((loc, str(raw_iso)))

    effective_horizon = horizon_days
    if slots_by_date:
        max_future_date = max(date.fromisoformat(d) for d in slots_by_date)
        effective_horizon = max(0, (max_future_date - now_local.date()).days)

    runnable: list[dict[str, Any]] = []
    pruned_closed: list[dict[str, Any]] = []
    deferred_horizon: list[dict[str, Any]] = []

    for spec in windows:
        chosen_dt: datetime | None = None
        chosen_iso: str | None = None
        ever_matched_weekday_open = False
        saw_schedule_data = bool(spans_by_date or slots_by_date)

        for offset in range(0, effective_horizon + 1):
            cand_date = (now_local + timedelta(days=offset)).date()
            if cand_date.weekday() not in spec.weekdays:
                continue
            dstr = cand_date.isoformat()
            day_spans = spans_by_date.get(dstr, spans_by_weekday.get(cand_date.weekday()))
            day_slots = slots_by_date.get(dstr)

            candidate_minutes = [spec.start_minute]
            if spec.fallback_start_minute is not None:
                candidate_minutes.append(spec.fallback_start_minute)

            for mins in candidate_minutes:
                if spec.optional_hours_gated and day_spans is not None and not _minute_in_any_span(mins, day_spans):
                    continue
                target_dt = datetime.combine(cand_date, dt_time(mins // 60, mins % 60), tzinfo=tz)
                if slots_by_date:
                    matched = _nearest_future_slot(day_slots or [], target_dt, max_delta_minutes=30)
                    if matched is None:
                        continue
                    slot_local, raw_iso = matched
                    ever_matched_weekday_open = True
                    if slot_local < earliest_local:
                        continue
                    chosen_dt = slot_local
                    chosen_iso = raw_iso
                    break
                else:
                    ever_matched_weekday_open = True
                    if target_dt < earliest_local:
                        continue
                    chosen_dt = target_dt
                    chosen_iso = format_utc(target_dt)
                    break
            if chosen_dt is not None:
                break

        if chosen_dt is not None:
            runnable.append({
                "window_id": spec.window_id,
                "slice_id": f"window:{spec.window_id}",
                "label": spec.label,
                "local_date": chosen_dt.date().isoformat(),
                "weekday": WEEKDAY_NAMES[chosen_dt.weekday()],
                "local_start": chosen_dt.strftime("%H:%M"),
                "timezone": timezone_name,
                "fulfillment_time_iso": chosen_iso,
            })
        elif saw_schedule_data and spec.optional_hours_gated and not ever_matched_weekday_open:
            pruned_closed.append({
                "window_id": spec.window_id,
                "label": spec.label,
                "reason": "outside_toast_store_schedule",
            })
        else:
            deferred_horizon.append({
                "window_id": spec.window_id,
                "slice_id": f"window:{spec.window_id}",
                "label": spec.label,
                "reason": "beyond_toast_schedule_horizon",
            })

    return {
        "runnable": runnable,
        "pruned_closed": pruned_closed,
        "deferred_horizon": deferred_horizon,
    }


def plan_toast_daypart_probes(
    *,
    reference_now: datetime,
    toast_assessment: DaypartAssessment,
    paired_assessments: list[DaypartAssessment] | None = None,
    ordering_schedule: dict[str, Any] | None = None,
    cached_probe_state: dict[str, Any] | None = None,
    timezone_name: str = "America/Detroit",
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Decide whether to short-circuit, reuse cached probe TTL, or plan canonical Toast windows."""
    now_utc = parse_utc(reference_now) or datetime.now(timezone.utc)
    paired = [a for a in (paired_assessments or []) if a.provider != "toast"]
    all_assessments = [toast_assessment, *paired]

    positive = [a for a in all_assessments if a.verdict == "confirmed_dayparting"]

    fresh_tier_a_no_daypart: list[DaypartAssessment] = []
    stale_tier_a_no_daypart: list[DaypartAssessment] = []
    for a in paired:
        if a.tier == "A" and a.verdict == "no_dayparting":
            obs = parse_utc(a.observed_at)
            if obs is not None and (now_utc - obs) <= timedelta(days=policy.no_dayparting_recheck_days):
                fresh_tier_a_no_daypart.append(a)
            else:
                stale_tier_a_no_daypart.append(a)

    # Short-circuit ONLY when ZERO providers (including Toast itself!) report positive
    # dayparting AND >= 1 fresh Tier-A paired provider proves no_dayparting.
    if not positive and fresh_tier_a_no_daypart:
        newest_proof = max(
            (parse_utc(a.observed_at) for a in fresh_tier_a_no_daypart if parse_utc(a.observed_at)),
            default=now_utc,
        )
        next_recheck = newest_proof + timedelta(days=policy.no_dayparting_recheck_days)
        return {
            "action": "skip_proven_no_dayparting",
            "reason": "paired_tier_a_demonstrates_no_dayparting",
            "proof_providers": [a.provider for a in fresh_tier_a_no_daypart],
            "canonical_windows": {"runnable": [], "pruned_closed": [], "deferred_horizon": []},
            "next_recheck_at": format_utc(next_recheck),
            "policy": policy.to_dict(),
        }

    sched = ordering_schedule if isinstance(ordering_schedule, dict) else {}
    resolved = resolve_toast_canonical_windows(
        reference_now=now_utc,
        timezone_name=sched.get("timezone") or timezone_name,
        daily_schedules=sched.get("daily_schedules"),
        future_schedule_dates=sched.get("future_schedule_dates"),
        policy=policy,
    )

    if isinstance(cached_probe_state, dict):
        last_probed = parse_utc(cached_probe_state.get("last_probed_at"))
        cached_has_dp = bool(cached_probe_state.get("has_dayparting"))
        recheck_days = policy.dayparting_recheck_days if (cached_has_dp or positive) else policy.no_dayparting_recheck_days
        probed_ids = set(cached_probe_state.get("probed_window_ids") or [])
        newly_eligible = [w for w in resolved["runnable"] if w["window_id"] not in probed_ids]
        remaining_deferred = [d for d in resolved["deferred_horizon"] if d["window_id"] not in probed_ids]
        newer_positive = any(
            (parse_utc(a.observed_at) or now_utc) > last_probed
            for a in positive
            if last_probed is not None
        ) if not cached_has_dp else False

        if last_probed is not None and not newer_positive and (now_utc - last_probed) < timedelta(days=recheck_days):
            if not newly_eligible:
                return {
                    "action": "fresh_probe_cached",
                    "reason": "canonical_windows_within_recheck_ttl",
                    "canonical_windows": {
                        "runnable": [],
                        "pruned_closed": resolved["pruned_closed"],
                        "deferred_horizon": remaining_deferred,
                    },
                    "next_recheck_at": format_utc(last_probed + timedelta(days=recheck_days)),
                    "policy": policy.to_dict(),
                }
            return {
                "action": "probe_deferred_horizon_windows",
                "reason": "previously_deferred_windows_now_within_horizon",
                "canonical_windows": {
                    "runnable": newly_eligible,
                    "pruned_closed": resolved["pruned_closed"],
                    "deferred_horizon": remaining_deferred,
                },
                "next_recheck_at": format_utc(last_probed + timedelta(days=recheck_days)),
                "policy": policy.to_dict(),
            }

    recheck_days = policy.dayparting_recheck_days if positive else policy.no_dayparting_recheck_days
    reason_bits = []
    if positive:
        reason_bits.append("positive_daypart_signal:" + ",".join(sorted({a.provider for a in positive})))
    elif stale_tier_a_no_daypart:
        reason_bits.append("paired_no_dayparting_proof_expired")
    else:
        reason_bits.append("default_canonical_probe_no_tier_a_exemption")

    return {
        "action": "probe_canonical_windows",
        "reason": ";".join(reason_bits),
        "canonical_windows": resolved,
        "next_recheck_at": format_utc(now_utc + timedelta(days=recheck_days)),
        "policy": policy.to_dict(),
    }


# ---------------------------------------------------------------------------
# 5. Lossless Multi-Slice Toast Ledger & Merger
# ---------------------------------------------------------------------------

def _toast_item_price_cents(entry: dict[str, Any]) -> int | None:
    # Prefer the slice's rendered card price (authoritative for that daypart window
    # and what parse_toast_menu.py / menu_matcher.adapters.load_menu consume);
    # fall back to GraphQL api_item_metadata.prices[0] only when card price is absent.
    card_cents = _parse_price_cents(entry.get("price"))
    if card_cents is not None:
        return card_cents
    meta = entry.get("api_item_metadata")
    if isinstance(meta, dict) and isinstance(meta.get("prices"), list) and meta["prices"]:
        first = meta["prices"][0]
        if isinstance(first, (int, float)) and not isinstance(first, bool) and math.isfinite(first):
            return int(round(first * 100))
    return None


def _count_toast_items_and_sections(doc: dict[str, Any]) -> tuple[int, list[str]]:
    result = doc.get("result") or []
    ids: set[str] = set()
    secs: list[str] = []
    for entry in result:
        if not isinstance(entry, dict):
            continue
        iid = entry.get("canonical_source_item_id") or entry.get("item_id")
        if iid is not None and str(iid):
            ids.add(str(iid))
        for s in [entry.get("section"), *(entry.get("sections") or [])]:
            if isinstance(s, str) and s.strip() and _clean(s) not in SHELF_NAMES and s.strip() not in secs:
                secs.append(s.strip())
    return len(ids), secs


def _entry_has_valid_options(entry: dict[str, Any]) -> bool:
    return (
        modal_outcome(entry) in (MODAL_CAPTURED, MODAL_CONFIRMED_OPTIONLESS)
        and reusable_capture(entry)
    )


def upsert_toast_slice(
    output_path: str | Path,
    *,
    scope: dict[str, Any],
    slice_id: str,
    kind: str,
    label: str,
    document: dict[str, Any],
    observed_at: str | datetime,
    complete: bool,
    slices_dir: str | Path | None = None,
    scheduled_for: dict[str, Any] | None = None,
    menu_ids: list[str] | None = None,
    authoritative_menu_ids: set[str] | list[str] | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Atomically write an immutable compacted Toast slice receipt and update ``<output>.dayparts.json``."""
    if kind not in ("menu", "window", "full_catalog", "live"):
        raise ValueError(f"Unsupported daypart slice kind: {kind!r}")
    if not isinstance(slice_id, str) or not slice_id.strip():
        raise ValueError("slice_id must be nonempty")
    clean_scope = _validate_scope(scope)
    if clean_scope["provider"] != "toast":
        raise ValueError(f"Expected toast scope, got {clean_scope['provider']!r}")
    obs_utc = parse_utc(observed_at)
    if obs_utc is None:
        raise ValueError("observed_at must be a valid timestamp")

    lpath = ledger_path(output_path).resolve()
    sdir = Path(slices_dir).resolve() if slices_dir is not None else slices_dir_path(output_path)
    compact_doc = compact_toast_document(document)
    item_count, section_names = _count_toast_items_and_sections(document)

    with capture_lock(Path(str(lpath) + ".lock")):
        ledger = read_ledger(lpath, scope=clean_scope) or new_ledger(clean_scope, policy=policy)
        ledger["policy"] = policy.to_dict()

        receipt = atomic_json(sdir / _safe_slice_filename(slice_id), compact_doc)
        record = {
            "slice_id": slice_id,
            "kind": kind,
            "label": label or slice_id,
            "observed_at": format_utc(obs_utc),
            "scheduled_for": copy.deepcopy(scheduled_for) if scheduled_for else None,
            "menu_ids": sorted({str(m) for m in (menu_ids or []) if m}),
            "complete": bool(complete),
            "item_count": item_count,
            "section_names": section_names,
            "receipt": receipt,
            "status": "active",
            "needs_recheck": False,
            "missing_from_schedule_count": 0,
        }
        ledger["slices"][slice_id] = record

        if kind == "full_catalog" and complete:
            for other_id in list(ledger["slices"]):
                if other_id == slice_id:
                    continue
                other = ledger["slices"][other_id]
                if other.get("kind") in ("window", "live"):
                    removed = ledger["slices"].pop(other_id)
                    removed["status"] = "retired"
                    removed["retired_at"] = format_utc(obs_utc)
                    removed["retired_reason"] = "superseded_by_full_catalog"
                    ledger["retired_slices"] = (ledger.get("retired_slices", []) + [removed])[-200:]

        reconcile_slices(
            ledger,
            now=obs_utc,
            authoritative_menu_ids=authoritative_menu_ids,
            policy=policy,
        )
        atomic_json(lpath, ledger)
        return ledger


def _split_shared_ids(entries: list[dict[str, Any]], slice_id: str) -> list[dict[str, Any]]:
    """Give a dish ID used at two prices or names one ID per version, and return the versions added.

    Toast reuses an ID when a dish sits on two menus, such as a weekday and a weekend menu.
    The first card keeps the plain ID.
    """
    versions: dict[str, dict[tuple[str, int | None], str]] = {}
    added = []
    for entry in entries:
        iid = str(entry.get("item_id") or "") if isinstance(entry, dict) else ""
        if not iid or _clean(entry.get("section")) == _clean(FEATURED_ITEMS):
            continue
        version = (str(entry.get("name") or "").strip(), _toast_item_price_cents(entry))
        known = versions.setdefault(iid, {})
        if version not in known:
            known[version] = f"{iid.split('@')[0]}@{slice_id}:{len(known) + 1}" if known else iid
            if len(known) > 1:
                primary = next(iter(known))
                added.append({"source_item_id": iid.split("@")[0], "name": version[0], "primary_slice": slice_id,
                              "primary_price_cents": primary[1], "variant_id": known[version],
                              "variant_slice": slice_id, "variant_price_cents": version[1]})
        if known[version] != iid:
            entry.setdefault("canonical_source_item_id", iid.split("@")[0])
            entry["item_id"] = entry["source_item_id"] = known[version]
            entry["daypart_variant"] = True
    return added


def merge_toast_slices(
    slices: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    primary_slice_id: str | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Merge 1+ Toast slices losslessly, returning a compacted Toast document.

    Invariants:
    - Single-slice fast path keeps ``result`` cards byte-for-byte identical on all
      ``CARD_FIELDS`` to the live discovery snapshot while adding ``observed_slices``,
      ``dayparts``, and ``daypart_coverage``.
    - Multi-slice merge preserves every daypart-exclusive item/section, deduplicates
      shared items across weekday/weekend category-UUID churn (e.g., Paradise's
      ``All Day Menu`` vs ``All Day Menu.``), promotes valid GraphQL option receipts
      across slices, and emits deterministic ``<item_id>@<slice_id>`` variant IDs
      with ``daypart_variant=True`` for same-cycle price differences (e.g., Lava
      Lounge Too Hookah $15 vs $21) so ``menu_matcher.adapters.load_menu`` loads
      both prices cleanly without ``Conflicting duplicate ID``.
    """
    if not slices:
        raise ValueError("Cannot merge empty Toast slice list")

    ordered = sorted(
        slices,
        key=lambda pair: (
            1 if (primary_slice_id and pair[0]["slice_id"] == primary_slice_id) else 0,
            pair[0].get("observed_at") or "",
            pair[0]["slice_id"],
        ),
        reverse=True,
    )
    primary_rec, primary_raw = ordered[0]
    primary_expanded = expand_toast_document(primary_raw)

    if len(ordered) == 1:
        single = copy.deepcopy(primary_expanded)
        entries = single.get("result") or []
        unique_ids: set[str] = set()
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            iid = entry.get("item_id")
            if iid is not None and str(iid):
                unique_ids.add(str(iid))
                entry.setdefault("source_item_id", str(iid))
            entry.setdefault("observed_slices", [primary_rec["slice_id"]])
            entry.setdefault("dayparts", [primary_rec["label"]])
        single["daypart_coverage"] = _build_coverage_summary(
            [primary_rec],
            unique_item_count=len(unique_ids),
            price_variants=_split_shared_ids(entries, primary_rec["slice_id"]),
            price_drift_slices=[],
            policy=policy,
        )
        return compact_toast_document(single)

    merged_entries: list[dict[str, Any]] = []
    # Track canonical item identity/price per native source_id (ordinary cards preferred)
    canonical_meta: dict[str, tuple[dict[str, Any], str, int | None]] = {}
    # Index ordinary cards by (effective_id, normalized_section) for deduplication
    ordinary_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    # Index all ordinary cards by effective_id to propagate slices/options cleanly
    ordinary_cards_by_id: dict[str, list[dict[str, Any]]] = {}
    price_variants: list[dict[str, Any]] = []
    price_drift_slices: list[str] = []
    variant_ids: dict[tuple[str, str, int | None], str] = {}

    def _promote_options(target: dict[str, Any], donor: dict[str, Any]) -> None:
        if _entry_has_valid_options(target) or not _entry_has_valid_options(donor):
            return
        for key in MODAL_OUTCOME_FIELDS:
            target.pop(key, None)
            if key in donor:
                target[key] = copy.deepcopy(donor[key])

    for slice_index, (rec, raw_doc) in enumerate(ordered):
        doc = expand_toast_document(raw_doc)
        sid = rec["slice_id"]
        label = rec["label"]
        is_primary = slice_index == 0

        # Pre-pass: gather best valid option outcome per native item_id inside this slice
        slice_valid_by_id: dict[str, dict[str, Any]] = {}
        for raw_entry in doc.get("result") or []:
            if not isinstance(raw_entry, dict):
                continue
            src_id = str(raw_entry.get("canonical_source_item_id") or raw_entry.get("source_item_id") or raw_entry.get("item_id") or "")
            if src_id and src_id not in slice_valid_by_id and _entry_has_valid_options(raw_entry):
                slice_valid_by_id[src_id] = raw_entry

        for raw_entry in doc.get("result") or []:
            if not isinstance(raw_entry, dict):
                continue
            section = raw_entry.get("section")
            # An all-menus read already knows when each menu or price is offered; keep that over its own label.
            own_times = raw_entry.get("dayparts") if (doc.get("harvest") or {}).get("full_catalog") else None
            labels = list(own_times or [label])
            is_featured = _clean(section) == _clean(FEATURED_ITEMS)
            if is_featured:
                if is_primary:
                    feat = copy.deepcopy(raw_entry)
                    fid = str(feat.get("item_id") or "")
                    if fid:
                        feat.setdefault("source_item_id", fid)
                    feat["observed_slices"] = [sid]
                    feat["dayparts"] = labels
                    merged_entries.append(feat)
                continue

            source_id = str(
                raw_entry.get("canonical_source_item_id")
                or raw_entry.get("source_item_id")
                or raw_entry.get("item_id")
                or ""
            )
            if not source_id:
                continue

            entry = copy.deepcopy(raw_entry)
            if source_id in slice_valid_by_id:
                _promote_options(entry, slice_valid_by_id[source_id])
            name = str(entry.get("name") or "").strip()
            price = _toast_item_price_cents(entry)
            norm_sec = _clean(section) or "uncategorized"

            effective_id = source_id
            if source_id not in canonical_meta:
                canonical_meta[source_id] = (rec, name, price)
            else:
                ex_rec, ex_name, ex_price = canonical_meta[source_id]
                if ex_name != name or ex_price != price:
                    if _is_same_cycle_variant(ex_rec, rec, policy):
                        # Another slice may already have added this same price; share its card.
                        effective_id = variant_ids.setdefault((source_id, name, price), f"{source_id}@{sid}")
                        entry["item_id"] = effective_id
                        entry["source_item_id"] = effective_id
                        entry["canonical_source_item_id"] = source_id
                        entry["daypart_variant"] = True
                        if not any(v["variant_id"] == effective_id for v in price_variants):
                            price_variants.append({
                                "source_item_id": source_id,
                                "name": name,
                                "primary_slice": ex_rec["slice_id"],
                                "primary_price_cents": ex_price,
                                "variant_id": effective_id,
                                "variant_slice": sid,
                                "variant_price_cents": price,
                            })
                    else:
                        # Cross-cycle price drift (>48h): keep fresher primary price & flag older slice
                        price_drift_slices.append(sid)
                        for existing_card in ordinary_cards_by_id.get(source_id, []):
                            existing_card["observed_slices"] = _merge_string_list(
                                existing_card.get("observed_slices") or [], [sid]
                            )
                            existing_card["dayparts"] = _merge_string_list(
                                existing_card.get("dayparts") or [], labels
                            )
                            if isinstance(section, str) and section.strip():
                                existing_card["sections"] = _merge_string_list(
                                    existing_card.get("sections") or ([existing_card["section"]] if existing_card.get("section") else []),
                                    [section.strip()],
                                )
                            _promote_options(existing_card, entry)
                        continue

            card_key = (effective_id, norm_sec)
            # Two sections of one page can share a name; the main slice keeps both of their cards.
            if card_key in ordinary_by_key and not (
                    is_primary and entry.get("section_id") != ordinary_by_key[card_key].get("section_id")):
                for existing in ordinary_cards_by_id[effective_id]:
                    if (_clean(existing.get("section")) or "uncategorized") != norm_sec:
                        continue
                    existing["observed_slices"] = _merge_string_list(existing.get("observed_slices") or [], [sid])
                    existing["dayparts"] = _merge_string_list(existing.get("dayparts") or [], labels)
                    if entry.get("menu"):
                        existing.setdefault("menu", entry["menu"])
                    _promote_options(existing, entry)
            elif not entry.get("daypart_variant") and effective_id in ordinary_cards_by_id and not is_primary:
                # Same item in a renamed/secondary section in a non-primary slice:
                # merge slice/section membership without creating duplicate cards.
                for existing in ordinary_cards_by_id[effective_id]:
                    existing["observed_slices"] = _merge_string_list(existing.get("observed_slices") or [], [sid])
                    existing["dayparts"] = _merge_string_list(existing.get("dayparts") or [], labels)
                    if isinstance(section, str) and section.strip():
                        existing["sections"] = _merge_string_list(
                            existing.get("sections") or ([existing["section"]] if existing.get("section") else []),
                            [section.strip()],
                        )
                    _promote_options(existing, entry)
            else:
                if not entry.get("daypart_variant"):
                    entry["item_id"] = source_id
                    entry["source_item_id"] = source_id
                entry["observed_slices"] = [sid]
                entry["dayparts"] = labels
                if isinstance(section, str) and section.strip():
                    entry["sections"] = _merge_string_list(entry.get("sections") or [], [section.strip()])
                merged_entries.append(entry)
                ordinary_by_key[card_key] = entry
                ordinary_cards_by_id.setdefault(effective_id, []).append(entry)

    price_variants += _split_shared_ids(merged_entries, primary_rec["slice_id"])

    # Propagate best promoted options back onto primary Featured Items copies too
    for entry in merged_entries:
        if _clean(entry.get("section")) == _clean(FEATURED_ITEMS):
            fid = str(entry.get("item_id") or "")
            donors = ordinary_cards_by_id.get(fid) or []
            if donors:
                _promote_options(entry, donors[0])

    unique_ids = {
        str(e["item_id"])
        for e in merged_entries
        if isinstance(e, dict) and e.get("item_id") and _clean(e.get("section")) != _clean(FEATURED_ITEMS)
    }
    coverage = _build_coverage_summary(
        [rec for rec, _ in ordered],
        unique_item_count=len(unique_ids),
        price_variants=price_variants,
        price_drift_slices=price_drift_slices,
        policy=policy,
    )

    merged_doc = copy.deepcopy(primary_expanded)
    merged_doc["result"] = merged_entries
    merged_doc["daypart_coverage"] = coverage

    options_captured = bool(merged_doc.get("options_captured", True))
    captured_entries = [
        e for e in merged_entries
        if modal_outcome(e) in (MODAL_CAPTURED, MODAL_CONFIRMED_OPTIONLESS)
    ]
    merged_doc["option_capture_methods"] = sorted({
        e.get("option_capture_method") or "legacy_dom" for e in captured_entries
    })
    identified = [e for e in merged_entries if e.get("item_id")]
    merged_doc["option_trees_complete"] = bool(identified) and all(
        e.get("option_tree_complete") is True for e in identified
    )
    all_items_have_options = bool(unique_ids) and all(
        any(modal_outcome(c) in (MODAL_CAPTURED, MODAL_CONFIRMED_OPTIONLESS) for c in ordinary_cards_by_id.get(uid, []))
        for uid in unique_ids
    )
    merged_doc["complete"] = bool(
        coverage["all_slices_complete"]
        and (not options_captured or all_items_have_options)
    )
    if isinstance(merged_doc.get("harvest"), dict):
        harvest = copy.deepcopy(merged_doc["harvest"])
        harvest["state"] = "complete" if merged_doc["complete"] else "in_progress"
        # Items preserved in merged slices no longer belong in historical_entries
        merged_canonical_ids = {
            str(e.get("canonical_source_item_id") or e.get("item_id"))
            for e in merged_entries
            if e.get("item_id")
        }
        if isinstance(harvest.get("historical_entries"), list):
            remaining_hist = [
                h for h in harvest["historical_entries"]
                if isinstance(h, dict) and str(h.get("item_id") or "") not in merged_canonical_ids
            ]
            if remaining_hist:
                harvest["historical_entries"] = remaining_hist
            else:
                harvest.pop("historical_entries", None)
        merged_doc["harvest"] = harvest

    return compact_toast_document(merged_doc)


def load_ledger_valid_outcomes(
    output_path: str | Path,
    *,
    source_url: str,
    exclude_item_ids: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Load reusable GraphQL/DOM option receipts from active slices in ``<output>.dayparts.json``.

    Skips any ``exclude_item_ids`` (for example, items already present in the
    current checkpoint with an explicitly damaged receipt that must be re-fetched).
    """
    excluded = set(exclude_item_ids or ())
    lpath = ledger_path(output_path)
    try:
        ledger = read_ledger(lpath, scope=toast_scope(source_url))
    except Exception:
        return {}
    if ledger is None:
        return {}

    outcomes: dict[str, dict[str, Any]] = {}
    try:
        active_slices = load_active_slice_documents(ledger)
    except Exception:
        return {}

    for _rec, raw_doc in active_slices:
        doc = expand_toast_document(raw_doc)
        if doc.get("options_captured", True) is False:
            continue
        for entry in doc.get("result") or []:
            if not isinstance(entry, dict):
                continue
            key = str(entry.get("canonical_source_item_id") or entry.get("item_id") or "")
            if not key or key in excluded or key in outcomes:
                continue
            status = modal_outcome(entry)
            if status in (MODAL_CAPTURED, MODAL_CONFIRMED_OPTIONLESS) and reusable_capture(entry):
                compact = {k: copy.deepcopy(entry[k]) for k in MODAL_OUTCOME_FIELDS if k in entry}
                compact.setdefault("modal_capture_status", status)
                outcomes[key] = compact
    return outcomes


def publish_merged_toast_slice(
    output_path: str | Path,
    *,
    source_url: str,
    slice_id: str,
    kind: str,
    label: str,
    document: dict[str, Any],
    observed_at: str | datetime,
    complete: bool,
    slices_dir: str | Path | None = None,
    scheduled_for: dict[str, Any] | None = None,
    menu_ids: list[str] | None = None,
    authoritative_menu_ids: set[str] | list[str] | None = None,
    daypart_assessment: dict[str, Any] | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
    writer: Callable[[Path, dict[str, Any]], dict[str, str]] | None = None,
    primary_slice_id: str | None = None,
) -> tuple[dict[str, Any], dict[str, str], dict[str, Any]]:
    """Upsert one Toast slice into ``<output>.dayparts.json``, merge all active slices, and publish."""
    scope = toast_scope(source_url)
    ledger = upsert_toast_slice(
        output_path,
        scope=scope,
        slice_id=slice_id,
        kind=kind,
        label=label,
        document=document,
        observed_at=observed_at,
        complete=complete,
        slices_dir=slices_dir,
        scheduled_for=scheduled_for,
        menu_ids=menu_ids,
        authoritative_menu_ids=authoritative_menu_ids,
        policy=policy,
    )
    active_slices = load_active_slice_documents(ledger)
    merged = merge_toast_slices(active_slices, primary_slice_id=primary_slice_id or slice_id, policy=policy)
    if daypart_assessment is not None:
        merged["daypart_assessment"] = copy.deepcopy(daypart_assessment)
    write_fn = writer if writer is not None else atomic_json
    receipt = write_fn(Path(output_path), merged)
    return merged, receipt, ledger


# ---------------------------------------------------------------------------
# 6. Toast Daypart Sweep Runner (Cross-Provider Short-Circuit + Delta Capture)
# ---------------------------------------------------------------------------

def infer_slug_from_toast_output(output_path: Path, explicit_slug: str | None = None) -> str | None:
    if explicit_slug and explicit_slug.strip():
        return explicit_slug.strip()
    stem = output_path.stem
    for suffix in (
        "-takeout-incremental-harvest",
        "-delivery-incremental-harvest",
        "-pickup-incremental-harvest",
        "-incremental-harvest",
        "-harvest",
    ):
        if stem.endswith(suffix):
            return stem[: -len(suffix)]
    return stem or None


def sweep_toast_dayparts(
    *,
    client: Any,
    tab_id: str,
    output_path: Path,
    source_url: str,
    resolved_url: str,
    entries: list[dict[str, Any]],
    successful_modal_by_item_id: dict[str, dict[str, Any]],
    discovery_fn: Callable[[str], tuple[list[dict[str, Any]], dict[str, Any]]],
    capture_options_fn: Callable[[dict[str, Any]], dict[str, Any]],
    pacer: Any,
    timezone_name: str = "America/Detroit",
    jsonld_menus: list[dict[str, Any]] | None = None,
    ordering_schedule: dict[str, Any] | None = None,
    history: dict[str, Any] | None = None,
    restaurant_slug: str | None = None,
    menu_scraping_root: Path | None = None,
    window_switcher: Callable[[Any, str, dict[str, Any]], bool] | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
    writer: Callable[[Path, dict[str, Any]], dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Evaluate Toast's daypart probe plan and traverse runnable scheduled windows when a switcher is verified.

    - Always persists structured ``DaypartAssessment`` to ``<output-stem>.daypart-assessment.json``.
    - Short-circuits when zero providers report dayparting and a fresh Tier-A paired
      provider proves ``no_dayparting``.
    - When ``window_switcher`` is supplied and windows are runnable, switches fulfillment
      time, discovers the window's menu, reuses existing GraphQL receipts for 100% of
      unchanged items, captures options ONLY for new or price-changed items, and merges
      each window via ``publish_merged_toast_slice``.
    - When ``window_switcher`` is ``None`` (default until live Toast scheduler dialog
      selectors are empirically verified), persists the planned windows and schedule
      metadata into ``probe_state`` without clicking any unverified DOM selector.
    """
    scope = toast_scope(source_url)
    lpath = ledger_path(output_path)
    existing_ledger = read_ledger(lpath, scope=scope)
    cached_probe = (existing_ledger or {}).get("probe_state") or None

    now_utc = datetime.now(timezone.utc)
    now_iso = format_utc(now_utc)

    base_doc = {"result": entries}
    toast_assessment = assess_toast_dayparting(
        menu_doc=base_doc,
        jsonld_menus=jsonld_menus,
        ordering_schedule=ordering_schedule,
        history=history,
        ledger=existing_ledger,
        observed_at=now_iso,
        policy=policy,
    )
    write_toast_daypart_assessment(output_path, toast_assessment)

    root = Path(menu_scraping_root) if menu_scraping_root else Path(__file__).resolve().parents[1] / "menu-scraping"
    slug = infer_slug_from_toast_output(output_path, restaurant_slug)
    order_mode = scope["order_mode"] if scope["order_mode"] in ("pickup", "delivery") else "pickup"
    paired = (
        collect_paired_daypart_assessments(slug, menu_scraping_root=root, order_mode=order_mode)
        if slug and root.exists() else []
    )

    plan = plan_toast_daypart_probes(
        reference_now=now_utc,
        toast_assessment=toast_assessment,
        paired_assessments=paired,
        ordering_schedule=ordering_schedule,
        cached_probe_state=cached_probe,
        timezone_name=timezone_name,
        policy=policy,
    )

    # Index already-captured (item_id, name, price_cents) so unchanged items are never re-fetched
    seen_signatures: set[tuple[str, str, int | None]] = set()
    for entry in entries:
        if not isinstance(entry, dict) or _clean(entry.get("section")) == _clean(FEATURED_ITEMS):
            continue
        iid = str(entry.get("canonical_source_item_id") or entry.get("item_id") or "")
        if iid and iid in successful_modal_by_item_id:
            seen_signatures.add((iid, str(entry.get("name") or "").strip(), _toast_item_price_cents(entry)))

    windows_probed: list[str] = (
        list((cached_probe or {}).get("probed_window_ids") or [])
        if plan["action"] == "probe_deferred_horizon_windows" else []
    )
    windows_with_delta: list[str] = (
        list((cached_probe or {}).get("windows_with_delta") or [])
        if plan["action"] == "probe_deferred_horizon_windows" else []
    )
    errors: list[dict[str, Any]] = []
    scheduler_status = "not_needed"

    if plan["action"] in ("probe_canonical_windows", "probe_deferred_horizon_windows"):
        if window_switcher is None:
            scheduler_status = "awaiting_live_scheduler_dom_verification"
        else:
            scheduler_status = "probed"
            for win in plan["canonical_windows"]["runnable"]:
                wid = win["window_id"]
                sid = win["slice_id"]
                try:
                    switched = window_switcher(client, tab_id, win)
                    if not switched:
                        errors.append({"window_id": wid, "reason": "window_switch_declined"})
                        continue
                    w_entries, w_proof = discovery_fn(f"daypart_{wid}")
                    if not w_entries:
                        errors.append({"window_id": wid, "reason": "empty_window_inventory"})
                        continue
                    if wid not in windows_probed:
                        windows_probed.append(wid)

                    # Detect delta items (new item_id or changed name/price)
                    delta_entries: list[dict[str, Any]] = []
                    w_by_id: dict[str, list[dict[str, Any]]] = {}
                    for card in w_entries:
                        if not isinstance(card, dict) or not card.get("item_id"):
                            continue
                        cid = str(card["item_id"])
                        w_by_id.setdefault(cid, []).append(card)
                    seen_delta_ids: set[str] = set()
                    for card in w_entries:
                        if not isinstance(card, dict) or not card.get("item_id"):
                            continue
                        if _clean(card.get("section")) == _clean(FEATURED_ITEMS):
                            continue
                        cid = str(card["item_id"])
                        sig = (cid, str(card.get("name") or "").strip(), _toast_item_price_cents(card))
                        if sig not in seen_signatures and cid not in seen_delta_ids:
                            seen_delta_ids.add(cid)
                            delta_entries.append(card)

                    if not delta_entries:
                        continue

                    # Apply reused receipts for unchanged items; fetch ONLY delta items!
                    for cid, dupes in w_by_id.items():
                        if cid in successful_modal_by_item_id and cid not in seen_delta_ids:
                            for d in dupes:
                                d.update(copy.deepcopy(successful_modal_by_item_id[cid]))

                    all_ok = True
                    for d_entry in delta_entries:
                        cid = str(d_entry["item_id"])
                        if cid in successful_modal_by_item_id:
                            # Same item_id with a different daypart price: reuse verified GraphQL tree
                            # (base price comes from the rendered card; option tree is shared).
                            outcome = copy.deepcopy(successful_modal_by_item_id[cid])
                        else:
                            if pacer is not None:
                                pacer.wait()
                            outcome = capture_options_fn(d_entry)
                        if modal_outcome(outcome) in (MODAL_CAPTURED, MODAL_CONFIRMED_OPTIONLESS):
                            successful_modal_by_item_id[cid] = outcome
                            for d in w_by_id.get(cid, []):
                                d.update(copy.deepcopy(outcome))
                            seen_signatures.add((cid, str(d_entry.get("name") or "").strip(), _toast_item_price_cents(d_entry)))
                        else:
                            all_ok = False
                            for d in w_by_id.get(cid, []):
                                d.update(copy.deepcopy(outcome))

                    if all_ok:
                        w_end_entries, w_end_proof = discovery_fn(f"daypart_{wid}_end")
                        w_proof_full = {**w_proof, "final_artifact": w_end_proof["artifact"]}
                        if "observation" in w_end_proof:
                            w_proof_full["final_observation"] = w_end_proof["observation"]
                        w_jsonld_menus: list[dict[str, Any]] = []
                        try:
                            snap = json.loads(read_artifact(w_proof["artifact"]))["snapshot"]
                            w_jsonld_menus = extract_jsonld_menus(
                                snap.get("source_url") or resolved_url or source_url,
                                snap.get("jsonld"),
                            )
                        except Exception:
                            pass
                        slice_doc = {
                            "schema_version": 1,
                            "source_url": source_url,
                            "final_url": resolved_url,
                            "complete": True,
                            "options_captured": True,
                            "result": w_entries,
                            "harvest": {
                                "discovery": w_proof_full,
                                "state": "complete",
                            },
                        }
                        # Re-assess including the newly discovered window menus
                        combined_menus = [*(jsonld_menus or []), *w_jsonld_menus]
                        updated_assessment = assess_toast_dayparting(
                            menu_doc=slice_doc,
                            jsonld_menus=combined_menus,
                            ordering_schedule=ordering_schedule,
                            history=history,
                            ledger=read_ledger(lpath, scope=scope),
                            observed_at=format_utc(datetime.now(timezone.utc)),
                            policy=policy,
                        )
                        write_toast_daypart_assessment(output_path, updated_assessment)
                        publish_merged_toast_slice(
                            output_path,
                            source_url=source_url,
                            slice_id=sid,
                            kind="window",
                            label=win["label"],
                            document=slice_doc,
                            observed_at=format_utc(datetime.now(timezone.utc)),
                            complete=True,
                            scheduled_for={
                                "local_date": win["local_date"],
                                "local_start": win["local_start"],
                                "timezone": win["timezone"],
                                "fulfillment_time_iso": win.get("fulfillment_time_iso"),
                            },
                            menu_ids=[m["menu_id"] for m in w_jsonld_menus if m.get("menu_id")],
                            daypart_assessment=updated_assessment.to_dict(),
                            policy=policy,
                            writer=writer,
                        )
                        if wid not in windows_with_delta:
                            windows_with_delta.append(wid)
                    else:
                        errors.append({"window_id": wid, "reason": "incomplete_delta_options"})
                except Exception as exc:
                    errors.append({"window_id": wid, "reason": f"{type(exc).__name__}: {exc}"})

    has_dayparting = bool(
        windows_with_delta
        or toast_assessment.verdict == "confirmed_dayparting"
        or any(a.verdict == "confirmed_dayparting" for a in paired)
    )
    recheck_days = policy.dayparting_recheck_days if has_dayparting else policy.no_dayparting_recheck_days
    probed_now = scheduler_status == "probed" and bool(windows_probed)
    probe_state = {
        "last_probed_at": now_iso if probed_now else (cached_probe or {}).get("last_probed_at"),
        "last_evaluated_at": now_iso,
        "action": plan["action"],
        "reason": plan["reason"],
        "scheduler_probe_status": scheduler_status,
        "has_dayparting": has_dayparting,
        "probed_window_ids": sorted(set(windows_probed)),
        "windows_with_delta": sorted(set(windows_with_delta)),
        "planned_windows": plan["canonical_windows"]["runnable"],
        "pruned_closed": plan["canonical_windows"]["pruned_closed"],
        "deferred_horizon": plan["canonical_windows"]["deferred_horizon"],
        "next_recheck_at": format_utc(now_utc + timedelta(days=recheck_days)),
        "paired_summary": [
            {"provider": a.provider, "tier": a.tier, "verdict": a.verdict, "observed_at": a.observed_at}
            for a in paired
        ],
        "errors": errors,
    }
    with capture_lock(Path(str(lpath) + ".lock")):
        ledger = read_ledger(lpath, scope=scope)
        if ledger is not None:
            ledger["probe_state"] = probe_state
            atomic_json(lpath, ledger)
    return probe_state
