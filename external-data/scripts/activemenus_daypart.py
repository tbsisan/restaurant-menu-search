#!/usr/bin/env python3
"""ActiveMenus (Five Star / DeliverLogic) daypart discovery, shift planning, assessment, and slice merging.

Empirical Five Star Lightning v1 API behavior (verified against saved Camino Real
and PizzaPapalis raw captures):
- Restaurant endpoint exposes authoritative weekly ``entityHours`` split into named
  shifts (typically ``Breakfast``, ``Lunch``, ``Dinner``) with 24-hour ``openTime`` /
  ``closeTime`` strings, plus a singular ``menu.menuId``.
- The storefront URL ``shift`` code (``B``/``L``/``D``) does NOT always match
  ``entityHours`` boundaries (e.g. PizzaPapalis sent ``shift=B`` for an 11:00 AM
  pickup even though declared Lunch was 10:30-16:00). Shift switching therefore
  runs through the humanized native scheduler UI rather than fabricated URLs.
- The ordinary catalog (``/menu/{menuId}/skip-options?restaurant={rid}``) takes no
  shift/day/time parameters and returns per-item ``availability`` and
  ``availabilityDays`` metadata; the contextual catalog
  (``/restaurant/{rid}/menu?include_estore=Y&shift=...&dow=...&dlid=...&time=...``)
  returns the served subset for that context plus ``hasOptions``.
- The item detail endpoint (``/menu/menu-item/{itemId}/{rid}``) is shift-independent,
  allowing verified detail receipts with matching item fingerprints to be reused
  across shifts without re-fetching shared items.
"""
from __future__ import annotations

import copy
from datetime import date, datetime, time as dt_time, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
from typing import Any
from zoneinfo import ZoneInfo

from menu_capture_storage import atomic_json, capture_lock
from menu_daypart_merge import (
    COVERAGE_VERSION,
    ledger_path,
    load_active_slice_documents,
    new_ledger,
    read_ledger,
    reconcile_slices,
)
from menu_daypart_policy import (
    DAY_ABBREV_TO_INDEX,
    DAY_NAME_TO_INDEX,
    DEFAULT_POLICY,
    WEEKDAY_NAMES,
    DaypartAssessment,
    RecheckPolicy,
    _history_non_shelf_drift,
    format_utc,
    is_daypart_label,
    parse_time_to_minutes,
    parse_utc,
)
from parse_activemenus_menu import (
    compact_activemenus_document,
    expand_activemenus_document,
)

SHIFT_CODE_TO_NAME = {
    "B": "Breakfast",
    "L": "Lunch",
    "D": "Dinner",
}

DEFAULT_NATIVE_HORIZON_DAYS = 2  # Observed .os-date-chip shows Today, Tomorrow, Day+2
DEFAULT_SHIFT_MIN_LEAD_MINUTES = 45
UNRESTRICTED_AVAILABILITY_VALUES = frozenset({"", "all"})
_UNSET = object()


def daypart_assessment_path(output_path: str | Path) -> Path:
    return Path(str(output_path) + ".daypart-assessment.json")


def daypart_slices_dir(output_path: str | Path) -> Path:
    return Path(str(output_path) + ".dayparts")


def _safe_slice_filename(slice_id: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", slice_id).strip("_") or "slice"
    short_hash = hashlib.sha256(slice_id.encode("utf-8")).hexdigest()[:10]
    return f"{slug[:48]}-{short_hash}.json"


def _slugify_shift(name: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", str(name or "").strip().lower()).strip("_")
    return slug or "shift"


def _merge_string_list(base: list[str], additions: list[str]) -> list[str]:
    out = list(base)
    for val in additions:
        if isinstance(val, str) and val.strip() and val.strip() not in out:
            out.append(val.strip())
    return out


def _parse_weekday_index(day_name: str | None) -> int | None:
    if not isinstance(day_name, str) or not day_name.strip():
        return None
    low = day_name.strip().lower()
    if low in DAY_NAME_TO_INDEX:
        return DAY_NAME_TO_INDEX[low]
    return DAY_ABBREV_TO_INDEX.get(low[:3])


def _parse_availability_days(value: Any) -> list[int]:
    """Parse ActiveMenus item availabilityDays strings (e.g. 'TUESDAY', 'Mon,Wed,Fri') into weekday indices."""
    if value is None:
        return []
    if isinstance(value, list):
        tokens = [str(v) for v in value]
    elif isinstance(value, str):
        text = value.strip()
        if not text or text.lower() in ("all", "daily", "everyday", "every day"):
            return []
        tokens = re.split(r"[,;/|\s]+", text)
    else:
        return []
    days: list[int] = []
    for tok in tokens:
        idx = _parse_weekday_index(tok)
        if idx is not None and idx not in days:
            days.append(idx)
    return sorted(days)


def _format_minutes_hhmm(minute: int) -> str:
    norm = minute % (24 * 60)
    return f"{norm // 60:02d}:{norm % 60:02d}"


def parse_declared_shifts(declared_hours: dict[str, Any] | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse ActiveMenus ``declared_hours`` (``entityHours``) into open shift definitions and ``windows_hint``.

    Returns ``(open_shifts, windows_hint)`` where each open shift has:
    ``shift_name``, ``slug``, ``weekdays`` (sorted list of 0..6), ``windows_by_weekday``
    mapping ``weekday_idx -> (open_min, close_min)``, and ``typical_span``.
    """
    if not isinstance(declared_hours, dict):
        return [], []

    by_slug: dict[str, dict[str, Any]] = {}
    windows_hint: list[dict[str, Any]] = []

    for day_name, entries in declared_hours.items():
        wd = _parse_weekday_index(day_name)
        if wd is None or not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            shift_name = str(entry.get("shiftName") or "").strip()
            open_raw = str(entry.get("openTime") or "").strip()
            close_raw = str(entry.get("closeTime") or "").strip()
            if not shift_name or not open_raw or not close_raw:
                continue
            if open_raw.lower() == "closed" or close_raw.lower() == "closed":
                continue
            open_min = parse_time_to_minutes(open_raw)
            close_min = parse_time_to_minutes(close_raw)
            if open_min is None or close_min is None or open_min == close_min:
                continue
            if close_min < open_min:
                close_min += 24 * 60
            slug = _slugify_shift(shift_name)
            bucket = by_slug.setdefault(
                slug,
                {
                    "shift_name": shift_name,
                    "slug": slug,
                    "windows_by_weekday": {},
                },
            )
            bucket["windows_by_weekday"][wd] = (open_min, close_min)
            windows_hint.append({
                "day_range": WEEKDAY_NAMES[wd],
                "shift_name": shift_name,
                "open_time": _format_minutes_hhmm(open_min),
                "close_time": _format_minutes_hhmm(close_min),
                "start_min": open_min,
                "end_min": close_min,
            })

    # Order shifts canonically: Breakfast, Lunch, Dinner, then any custom shift by earliest open_min
    canonical_order = {"breakfast": 0, "lunch": 1, "dinner": 2}
    open_shifts: list[dict[str, Any]] = []
    for bucket in by_slug.values():
        wmap = bucket["windows_by_weekday"]
        weekdays = sorted(wmap)
        spans = [wmap[wd] for wd in weekdays]
        # Representative span: most common span, breaking ties by earliest open
        typical_span = min(spans, key=lambda sp: (-spans.count(sp), sp[0], sp[1]))
        open_shifts.append({
            "shift_name": bucket["shift_name"],
            "slug": bucket["slug"],
            "weekdays": weekdays,
            "windows_by_weekday": wmap,
            "typical_span": typical_span,
        })

    open_shifts.sort(key=lambda s: (canonical_order.get(s["slug"], 99), s["typical_span"][0], s["slug"]))
    windows_hint.sort(key=lambda w: (
        DAY_NAME_TO_INDEX.get(w["day_range"].lower(), 99),
        w["start_min"],
        w["shift_name"],
    ))
    return open_shifts, windows_hint


def _preferred_minute_in_window(open_min: int, close_min: int) -> int:
    """Choose a safe pickup minute comfortably inside [open_min, close_min), snapped to 30m when possible.

    Prefers the center of the shift window (e.g. 13:00 for Lunch 10:30-16:00, 18:30 for
    Dinner 16:00-21:00, 09:00 for Breakfast 07:00-11:00) so it avoids platform shift
    boundary quirks such as 11:00 AM mapping to shift=B.
    """
    effective_close = min(close_min, 24 * 60)
    if effective_close <= open_min:
        effective_close = close_min
    span = effective_close - open_min
    if span <= 30:
        return open_min
    low = open_min + min(30, span // 4)
    high = effective_close - min(45, span // 3)
    if high < low:
        low, high = open_min, effective_close - 15
    mid = (open_min + effective_close) // 2
    snapped = round(mid / 30) * 30
    if low <= snapped <= high:
        return int(snapped)
    snapped15 = round(mid / 15) * 15
    if low <= snapped15 <= high:
        return int(snapped15)
    return int(max(low, min(high, mid)))


def identify_context_shift(
    context: dict[str, Any] | None,
    declared_hours: dict[str, Any] | None,
    *,
    observed_at: str | datetime | None = None,
) -> dict[str, Any]:
    """Identify the declared shift corresponding to a verified ActiveMenus pickup context.

    Prefers matching the context's local service time against ``declared_hours`` on
    ``service_date`` (because observed Five Star storefronts can send ``shift=B`` for
    an 11:00 AM pickup inside declared Lunch hours), falling back to the URL ``shift``
    letter (``B``/``L``/``D``).
    """
    context = context or {}
    shift_code = str(context.get("shift") or "").strip().upper()
    tz_name = str(context.get("timezone") or "America/Detroit")
    open_shifts, _ = parse_declared_shifts(declared_hours)

    local_wd: int | None = None
    local_min: int | None = None

    pickup_at = context.get("pickup_at")
    if isinstance(pickup_at, str) and pickup_at.strip():
        try:
            dt = datetime.fromisoformat(pickup_at).astimezone(ZoneInfo(tz_name))
            local_wd = dt.weekday()
            local_min = dt.hour * 60 + dt.minute
        except ValueError:
            pass

    if local_min is None and isinstance(context.get("inventory_time"), str):
        inv_min = parse_time_to_minutes(context["inventory_time"])
        if inv_min is not None:
            local_min = inv_min
    if local_wd is None and isinstance(context.get("service_date"), str):
        try:
            local_wd = date.fromisoformat(context["service_date"]).weekday()
        except ValueError:
            pass

    if (local_min is None or local_wd is None) and observed_at is not None:
        obs = parse_utc(observed_at)
        if obs is not None:
            dt = obs.astimezone(ZoneInfo(tz_name))
            local_wd = dt.weekday() if local_wd is None else local_wd
            local_min = (dt.hour * 60 + dt.minute) if local_min is None else local_min

    # 1. Match local_min against declared open shift windows on local_wd
    if local_wd is not None and local_min is not None and open_shifts:
        matches: list[dict[str, Any]] = []
        for s in open_shifts:
            span = s["windows_by_weekday"].get(local_wd)
            if span is None:
                continue
            st, et = span
            if st <= local_min < et or (et > 1440 and st <= local_min + 1440 < et):
                matches.append(s)
        if len(matches) == 1:
            chosen = matches[0]
            return {
                "shift_name": chosen["shift_name"],
                "slug": chosen["slug"],
                "shift_code": shift_code,
                "matched_by": "declared_hours_time",
            }
        if len(matches) > 1:
            # Disambiguate overlapping declared shifts by URL shift code if possible
            code_name = SHIFT_CODE_TO_NAME.get(shift_code)
            for s in matches:
                if code_name and s["slug"] == _slugify_shift(code_name):
                    return {
                        "shift_name": s["shift_name"],
                        "slug": s["slug"],
                        "shift_code": shift_code,
                        "matched_by": "declared_hours_time_and_code",
                    }
            chosen = matches[0]
            return {
                "shift_name": chosen["shift_name"],
                "slug": chosen["slug"],
                "shift_code": shift_code,
                "matched_by": "declared_hours_time",
            }

    # 2. Fallback to URL shift code
    if shift_code in SHIFT_CODE_TO_NAME:
        name = SHIFT_CODE_TO_NAME[shift_code]
        return {
            "shift_name": name,
            "slug": _slugify_shift(name),
            "shift_code": shift_code,
            "matched_by": "shift_code",
        }
    if shift_code:
        return {
            "shift_name": f"Shift {shift_code}",
            "slug": _slugify_shift(shift_code),
            "shift_code": shift_code,
            "matched_by": "shift_code_raw",
        }
    return {
        "shift_name": "Live",
        "slug": "live",
        "shift_code": "",
        "matched_by": "fallback",
    }


def inspect_catalog_daypart_signals(catalog: dict[str, Any] | None) -> dict[str, Any]:
    """Inspect an ActiveMenus parsed catalog for out-of-shift items, availability rules, and daypart sections."""
    if not isinstance(catalog, dict):
        return {
            "out_of_shift_ordinary_keys": [],
            "restricted_availability_items": [],
            "restricted_day_items": [],
            "restricted_weekdays": [],
            "daypart_section_names": [],
        }

    items = catalog.get("items") or {}
    out_of_shift: list[str] = []
    restricted_avail: list[dict[str, Any]] = []
    restricted_days: list[dict[str, Any]] = []
    restricted_weekdays: set[int] = set()

    for key, item in items.items():
        if not isinstance(item, dict):
            continue
        if item.get("active") is True and item.get("hidden") is False and not item.get("eligible"):
            out_of_shift.append(key)
        avail = item.get("availability")
        if isinstance(avail, str) and avail.strip().lower() not in UNRESTRICTED_AVAILABILITY_VALUES:
            restricted_avail.append({
                "key": key,
                "id": item.get("id"),
                "name": item.get("name"),
                "availability": avail.strip(),
            })
        adays_raw = item.get("availability_days")
        parsed_days = _parse_availability_days(adays_raw)
        if parsed_days:
            restricted_weekdays.update(parsed_days)
            restricted_days.append({
                "key": key,
                "id": item.get("id"),
                "name": item.get("name"),
                "availability_days": adays_raw,
                "weekdays": parsed_days,
            })
        elif isinstance(adays_raw, str) and adays_raw.strip() and adays_raw.strip().lower() not in ("all", "daily", "everyday", "every day"):
            restricted_days.append({
                "key": key,
                "id": item.get("id"),
                "name": item.get("name"),
                "availability_days": adays_raw.strip(),
                "weekdays": [],
            })

    daypart_sections: list[str] = []
    for cat_map in (catalog.get("categories") or {}, catalog.get("contextual_categories") or {}):
        if not isinstance(cat_map, dict):
            continue
        for cat in cat_map.values():
            if not isinstance(cat, dict):
                continue
            name = str(cat.get("name") or "").strip()
            if is_daypart_label(name) and name not in daypart_sections:
                daypart_sections.append(name)

    return {
        "out_of_shift_ordinary_keys": sorted(out_of_shift),
        "restricted_availability_items": restricted_avail,
        "restricted_day_items": restricted_days,
        "restricted_weekdays": sorted(restricted_weekdays),
        "daypart_section_names": sorted(daypart_sections),
    }


def _resolve_next_slot_for_shift(
    shift: dict[str, Any],
    *,
    reference_now: datetime,
    timezone_name: str,
    horizon_days: int,
    min_lead_minutes: int,
    allowed_weekdays: set[int] | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Find the earliest runnable pickup slot inside ``shift`` within ``horizon_days``."""
    tz = ZoneInfo(timezone_name)
    now_local = reference_now.astimezone(tz)
    earliest_local = now_local + timedelta(minutes=min_lead_minutes)
    wmap: dict[int, tuple[int, int]] = shift["windows_by_weekday"]

    for offset in range(0, horizon_days + 1):
        cand_date = (now_local + timedelta(days=offset)).date()
        wd = cand_date.weekday()
        if allowed_weekdays is not None and wd not in allowed_weekdays:
            continue
        span = wmap.get(wd)
        if span is None:
            continue
        open_min, close_min = span
        # Keep slot on cand_date (clamp overnight close to 23:45 for native chip date)
        day_close = min(close_min, 24 * 60)
        if day_close <= open_min:
            continue
        pref_min = _preferred_minute_in_window(open_min, day_close)
        cand_dt = datetime.combine(cand_date, dt_time(pref_min // 60, pref_min % 60), tzinfo=tz)
        if cand_dt < earliest_local and offset == 0:
            # Shift is still open later today; try moving preferred_min forward to >= earliest_local
            lead_min = earliest_local.hour * 60 + earliest_local.minute
            ceiled = ((lead_min + 14) // 15) * 15
            if earliest_local.date() == cand_date and open_min <= ceiled <= day_close - 30:
                pref_min = ceiled
                cand_dt = datetime.combine(cand_date, dt_time(pref_min // 60, pref_min % 60), tzinfo=tz)
        if cand_dt < earliest_local:
            continue
        return (
            {
                "shift_name": shift["shift_name"],
                "slug": shift["slug"],
                "slice_id": f"shift:{shift['slug']}",
                "service_date": cand_date.isoformat(),
                "weekday": WEEKDAY_NAMES[wd],
                "window_start_min": open_min,
                "window_end_min": day_close,
                "preferred_min": pref_min,
                "preferred_slot_iso": cand_dt.isoformat(),
                "timezone": timezone_name,
            },
            None,
        )

    # Otherwise determine next date outside native chip horizon
    next_date = None
    for offset in range(horizon_days + 1, 14):
        cand_date = (now_local + timedelta(days=offset)).date()
        wd = cand_date.weekday()
        if allowed_weekdays is not None and wd not in allowed_weekdays:
            continue
        if wd in wmap:
            next_date = cand_date
            break
    eligible_date = (next_date - timedelta(days=horizon_days)) if next_date else None
    return (
        None,
        {
            "shift_name": shift["shift_name"],
            "slug": shift["slug"],
            "slice_id": f"shift:{shift['slug']}",
            "reason": "beyond_native_chip_horizon",
            "target_date": next_date.isoformat() if next_date else None,
            "next_eligible_date": eligible_date.isoformat() if eligible_date else None,
        },
    )


def plan_activemenus_shift_probes(
    *,
    declared_hours: dict[str, Any] | None,
    primary_context: dict[str, Any],
    primary_catalog: dict[str, Any],
    reference_now: datetime,
    cached_probe_state: dict[str, Any] | None = None,
    daypart_mode: str = "auto",
    explicit_pickup_at: str | None = None,
    explicit_item_keys: list[str] | tuple[str, ...] = (),
    horizon_days: int = DEFAULT_NATIVE_HORIZON_DAYS,
    min_lead_minutes: int = DEFAULT_SHIFT_MIN_LEAD_MINUTES,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Decide which additional ActiveMenus shifts/weekdays to probe in the same browser session."""
    if daypart_mode not in ("auto", "all-shifts", "single"):
        raise ValueError(f"Unsupported ActiveMenus daypart_mode: {daypart_mode!r}")

    now_utc = parse_utc(reference_now) or datetime.now(timezone.utc)
    tz_name = str(primary_context.get("timezone") or "America/Detroit")
    open_shifts, windows_hint = parse_declared_shifts(declared_hours)
    primary_shift = identify_context_shift(primary_context, declared_hours, observed_at=now_utc)
    signals = inspect_catalog_daypart_signals(primary_catalog)
    declared_names = [s["shift_name"] for s in open_shifts]

    base_plan: dict[str, Any] = {
        "daypart_mode": daypart_mode,
        "primary_shift": primary_shift,
        "declared_open_shifts": declared_names,
        "windows_hint": windows_hint,
        "catalog_signals": signals,
        "targets": [],
        "deferred_horizon": [],
    }

    if daypart_mode == "single":
        return {**base_plan, "action": "skip_single_mode", "reason": "daypart_mode_single"}

    if daypart_mode == "auto" and (explicit_pickup_at is not None or bool(explicit_item_keys)):
        return {
            **base_plan,
            "action": "skip_explicit_request",
            "reason": "explicit_pickup_at_or_item_key_pinned",
        }

    # Build candidate shift targets (all open declared shifts other than primary_shift)
    other_shifts = [s for s in open_shifts if s["slug"] != primary_shift["slug"]]
    targets: list[dict[str, Any]] = []
    deferred: list[dict[str, Any]] = []
    seen_target_ids: set[str] = set()

    for shift in other_shifts:
        target, def_entry = _resolve_next_slot_for_shift(
            shift,
            reference_now=now_utc,
            timezone_name=tz_name,
            horizon_days=horizon_days,
            min_lead_minutes=min_lead_minutes,
        )
        if target is not None:
            target["reason"] = "declared_open_shift"
            targets.append(target)
            seen_target_ids.add(target["slice_id"])
        elif def_entry is not None:
            deferred.append(def_entry)

    # Also check if any item has explicit availabilityDays restricting it to a weekday not covered by primary
    primary_wd = None
    if isinstance(primary_context.get("service_date"), str):
        try:
            primary_wd = date.fromisoformat(primary_context["service_date"]).weekday()
        except ValueError:
            primary_wd = None
    covered_weekdays = {primary_wd} if primary_wd is not None else set()
    for t in targets:
        try:
            covered_weekdays.add(date.fromisoformat(t["service_date"]).weekday())
        except ValueError:
            pass
    for req_wd in signals["restricted_weekdays"]:
        if req_wd in covered_weekdays:
            continue
        # Find an open shift on req_wd (prefer primary shift, else first open shift on req_wd)
        host_shift = next(
            (s for s in open_shifts if s["slug"] == primary_shift["slug"] and req_wd in s["windows_by_weekday"]),
            next((s for s in open_shifts if req_wd in s["windows_by_weekday"]), None),
        )
        if host_shift is None:
            continue
        target, def_entry = _resolve_next_slot_for_shift(
            host_shift,
            reference_now=now_utc,
            timezone_name=tz_name,
            horizon_days=horizon_days,
            min_lead_minutes=min_lead_minutes,
            allowed_weekdays={req_wd},
        )
        day_slug = WEEKDAY_NAMES[req_wd].lower()
        if target is not None:
            target["slice_id"] = f"shift:{host_shift['slug']}:{day_slug}"
            target["reason"] = f"item_availability_days:{WEEKDAY_NAMES[req_wd]}"
            if target["slice_id"] not in seen_target_ids:
                targets.append(target)
                seen_target_ids.add(target["slice_id"])
        elif def_entry is not None:
            def_entry["slice_id"] = f"shift:{host_shift['slug']}:{day_slug}"
            def_entry["reason"] = f"item_availability_days_beyond_horizon:{WEEKDAY_NAMES[req_wd]}"
            deferred.append(def_entry)

    if not targets and not deferred:
        return {
            **base_plan,
            "action": "skip_single_declared_shift",
            "reason": "no_additional_declared_shifts_to_probe",
        }

    # Check cached probe state in auto mode (never skip in all-shifts mode)
    has_live_signals = bool(
        signals["out_of_shift_ordinary_keys"]
        or signals["restricted_availability_items"]
        or signals["restricted_day_items"]
    )
    if daypart_mode == "auto" and isinstance(cached_probe_state, dict) and not has_live_signals:
        last_probed = parse_utc(cached_probe_state.get("last_probed_at"))
        cached_diverged = bool(cached_probe_state.get("shifts_diverged"))
        cached_has_dp = bool(cached_probe_state.get("has_dayparting"))
        probe_complete = bool(cached_probe_state.get("probe_complete", True))
        probed_slugs = set(cached_probe_state.get("probed_shift_slugs") or [])
        recheck_days = policy.dayparting_recheck_days if cached_has_dp else policy.no_dayparting_recheck_days
        if (
            last_probed is not None
            and probe_complete
            and not cached_diverged
            and (now_utc - last_probed) < timedelta(days=recheck_days)
        ):
            newly_eligible = [t for t in targets if t["slug"] not in probed_slugs]
            if not newly_eligible:
                return {
                    **base_plan,
                    "action": "fresh_probe_cached",
                    "reason": "declared_shifts_uniform_within_recheck_ttl",
                    "deferred_horizon": deferred,
                    "next_recheck_at": format_utc(last_probed + timedelta(days=recheck_days)),
                }
            return {
                **base_plan,
                "action": "probe_shifts",
                "reason": "previously_unprobed_shifts_now_within_horizon",
                "targets": newly_eligible,
                "deferred_horizon": deferred,
            }

    reason_bits = []
    if daypart_mode == "all-shifts":
        reason_bits.append("explicit_all_shifts_mode")
    if has_live_signals:
        reason_bits.append("catalog_daypart_signals_present")
    if isinstance(cached_probe_state, dict) and cached_probe_state.get("shifts_diverged"):
        reason_bits.append("known_divergent_shifts")
    if not reason_bits:
        reason_bits.append("declared_multi_shift_schedule")

    if not targets:
        return {
            **base_plan,
            "action": "deferred_only",
            "reason": ";".join(reason_bits) + ";all_remaining_shifts_beyond_horizon",
            "deferred_horizon": deferred,
        }

    return {
        **base_plan,
        "action": "probe_shifts",
        "reason": ";".join(reason_bits),
        "targets": targets,
        "deferred_horizon": deferred,
    }


def compare_activemenus_catalogs(
    primary_restaurant: dict[str, Any],
    primary_catalog: dict[str, Any],
    candidate_restaurant: dict[str, Any],
    candidate_catalog: dict[str, Any],
) -> dict[str, Any]:
    """Compare a probed shift's restaurant/catalog against the primary shift's catalog."""
    menu_id_changed = str(candidate_restaurant.get("menu_id")) != str(primary_restaurant.get("menu_id"))
    prim_items = primary_catalog.get("items") or {}
    cand_items = candidate_catalog.get("items") or {}

    prim_eligible = {k: v for k, v in prim_items.items() if v.get("eligible")}
    cand_eligible = {k: v for k, v in cand_items.items() if v.get("eligible")}

    # Index by native item["id"] too so different menu_ids sharing items can still detect price/name diffs
    prim_by_id = {str(v["id"]): (k, v) for k, v in prim_eligible.items() if v.get("id") is not None}
    cand_by_id = {str(v["id"]): (k, v) for k, v in cand_eligible.items() if v.get("id") is not None}

    new_eligible_keys = sorted(
        k for k, v in cand_eligible.items()
        if k not in prim_eligible and str(v.get("id")) not in prim_by_id
    )
    missing_eligible_keys = sorted(
        k for k, v in prim_eligible.items()
        if k not in cand_eligible and str(v.get("id")) not in cand_by_id
    )
    price_or_name_diff_keys: list[str] = []
    for k, cand_item in cand_eligible.items():
        if k in prim_eligible:
            prim_item = prim_eligible[k]
        elif str(cand_item.get("id")) in prim_by_id:
            prim_item = prim_by_id[str(cand_item["id"])][1]
        else:
            continue
        if (
            cand_item.get("name") != prim_item.get("name")
            or cand_item.get("price_cents") != prim_item.get("price_cents")
            or cand_item.get("source_base_price_cents") != prim_item.get("source_base_price_cents")
        ):
            price_or_name_diff_keys.append(k)

    price_or_name_diff_keys.sort()
    diverged = bool(
        menu_id_changed
        or new_eligible_keys
        or missing_eligible_keys
        or price_or_name_diff_keys
    )
    return {
        "diverged": diverged,
        "menu_id_changed": menu_id_changed,
        "primary_menu_id": str(primary_restaurant.get("menu_id") or ""),
        "candidate_menu_id": str(candidate_restaurant.get("menu_id") or ""),
        "primary_eligible_count": len(prim_eligible),
        "candidate_eligible_count": len(cand_eligible),
        "new_eligible_keys": new_eligible_keys,
        "missing_eligible_keys": missing_eligible_keys,
        "price_or_name_diff_keys": price_or_name_diff_keys,
    }


def assess_activemenus_dayparting(
    *,
    restaurant: dict[str, Any] | None = None,
    catalog: dict[str, Any] | None = None,
    probed_shifts: list[dict[str, Any]] | None = None,
    history: dict[str, Any] | None = None,
    observed_at: str | None = None,
) -> DaypartAssessment:
    """Produce a Tier-B DaypartAssessment from ActiveMenus declared hours, catalog signals, and shift probes.

    ActiveMenus stays Tier B because DeliverLogic/Five Star storefronts can carry
    stale or manually flattened menus (e.g. a 'LUNCH MENU' section with
    ``availability='ALL'`` served at 18:00), so positive signals trigger paired
    DoorDash probing while uniform ActiveMenus catalogs never falsely exempt DoorDash.
    """
    declared_hours = (restaurant or {}).get("declared_hours")
    open_shifts, windows_hint = parse_declared_shifts(declared_hours)
    signals = inspect_catalog_daypart_signals(catalog)
    probed = list(probed_shifts or [])

    reasons: list[str] = []
    daypart_cats = list(signals["daypart_section_names"])
    menu_names = [s["shift_name"] for s in open_shifts]

    divergent_shifts = [p for p in probed if p.get("diverged")]
    if divergent_shifts:
        labels = [str(p.get("shift_name") or p.get("slug") or "shift") for p in divergent_shifts]
        reasons.append(f"activemenus_shift_catalog_divergence:{','.join(labels[:5])}")

    if signals["out_of_shift_ordinary_keys"]:
        reasons.append(f"activemenus_out_of_shift_ordinary_items:{len(signals['out_of_shift_ordinary_keys'])}")

    if signals["restricted_availability_items"] or signals["restricted_day_items"]:
        count = len(signals["restricted_availability_items"]) + len(signals["restricted_day_items"])
        reasons.append(f"activemenus_item_availability_rules:{count}")

    if daypart_cats:
        reasons.append(f"activemenus_daypart_section_names:{','.join(daypart_cats[:5])}")

    drift = [c for c in _history_non_shelf_drift(history) if is_daypart_label(c)]
    if drift:
        reasons.append(f"activemenus_history_daypart_drift:{','.join(drift[:5])}")

    if reasons:
        return DaypartAssessment(
            provider="activemenus",
            verdict="confirmed_dayparting",
            tier="B",
            observed_at=observed_at,
            reasons=reasons,
            menu_names=menu_names,
            daypart_categories=sorted(set(daypart_cats + drift)),
            windows_hint=windows_hint,
        )

    probed_ok_slugs = {
        str(p.get("slug"))
        for p in probed
        if p.get("slug") and p.get("status") in ("primary", "uniform_with_primary", "captured")
    }
    declared_slugs = {s["slug"] for s in open_shifts}

    if declared_slugs and declared_slugs <= probed_ok_slugs:
        reason = (
            "activemenus_single_declared_shift_uniform_catalog"
            if len(declared_slugs) == 1
            else "activemenus_all_declared_shifts_uniform_catalog"
        )
        return DaypartAssessment(
            provider="activemenus",
            verdict="no_dayparting",
            tier="B",
            observed_at=observed_at,
            reasons=[reason],
            menu_names=menu_names,
            windows_hint=windows_hint,
        )

    unprobed = sorted(s["shift_name"] for s in open_shifts if s["slug"] not in probed_ok_slugs)
    unknown_reason = (
        f"activemenus_unprobed_declared_shifts:{','.join(unprobed)}"
        if unprobed
        else "activemenus_declared_hours_unavailable"
    )
    return DaypartAssessment(
        provider="activemenus",
        verdict="unknown",
        tier="B",
        observed_at=observed_at,
        reasons=[unknown_reason],
        menu_names=menu_names,
        windows_hint=windows_hint,
    )


# ---------------------------------------------------------------------------
# Slice Ledger & Lossless Multi-Shift Publication Merger
# ---------------------------------------------------------------------------

def _count_activemenus_doc(doc: dict[str, Any]) -> tuple[int, list[str]]:
    catalog = doc.get("catalog") or {}
    items = catalog.get("items") or {}
    eligible_ids = {
        str(it.get("id"))
        for it in items.values()
        if isinstance(it, dict) and it.get("eligible") and it.get("id") is not None
    }
    sec_names: list[str] = []
    for cat_map in (catalog.get("contextual_categories") or {}, catalog.get("categories") or {}):
        if not isinstance(cat_map, dict):
            continue
        for cat in cat_map.values():
            if not isinstance(cat, dict):
                continue
            name = str(cat.get("name") or "").strip()
            if name and name not in sec_names:
                sec_names.append(name)
    return len(eligible_ids) or len(items), sec_names


def _is_same_cycle_variant(rec_a: dict[str, Any], rec_b: dict[str, Any], policy: RecheckPolicy) -> bool:
    if rec_a.get("kind") == "menu" and rec_b.get("kind") == "menu" and rec_a.get("slice_id") != rec_b.get("slice_id"):
        return True
    ta = parse_utc(rec_a.get("observed_at"))
    tb = parse_utc(rec_b.get("observed_at"))
    if ta is None or tb is None:
        return True
    return abs((ta - tb).total_seconds()) <= policy.same_cycle_variant_hours * 3600.0


def _build_coverage_summary(
    slice_records: list[dict[str, Any]],
    *,
    unique_item_count: int,
    price_variants: list[dict[str, Any]],
    price_drift_slices: list[str],
    policy: RecheckPolicy,
) -> dict[str, Any]:
    ordered = sorted(slice_records, key=lambda r: (r.get("observed_at") or "", r.get("slice_id") or ""))
    complete_count = sum(1 for r in ordered if r.get("complete"))
    return {
        "schema_version": COVERAGE_VERSION,
        "merged": len(ordered) > 1,
        "slice_count": len(ordered),
        "complete_slice_count": complete_count,
        "all_slices_complete": bool(ordered) and complete_count == len(ordered),
        "unique_item_count": unique_item_count,
        "slices": [
            {
                "slice_id": r["slice_id"],
                "kind": r["kind"],
                "label": r["label"],
                "observed_at": r["observed_at"],
                "scheduled_for": r.get("scheduled_for"),
                "menu_ids": r.get("menu_ids") or [],
                "complete": bool(r.get("complete")),
                "status": r.get("status", "active"),
                "needs_recheck": bool(r.get("needs_recheck")),
                "item_count": r.get("item_count", 0),
                "receipt": r.get("receipt"),
            }
            for r in ordered
        ],
        "price_variants": price_variants,
        "price_drift_slices": sorted(set(price_drift_slices)),
        "policy": policy.to_dict(),
    }


def upsert_activemenus_slice(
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
    probe_state: dict[str, Any] | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Atomically store one compacted ActiveMenus slice receipt and update ``<output>.dayparts.json``."""
    if kind not in ("menu", "window", "full_catalog", "live"):
        raise ValueError(f"Unsupported daypart slice kind: {kind!r}")
    if not isinstance(slice_id, str) or not slice_id.strip():
        raise ValueError("slice_id must be nonempty")
    obs_utc = parse_utc(observed_at)
    if obs_utc is None:
        raise ValueError("observed_at must be a valid timestamp")

    lpath = ledger_path(output_path).resolve()
    sdir = Path(slices_dir or daypart_slices_dir(output_path)).resolve()
    compact_doc = compact_activemenus_document(document)
    item_count, section_names = _count_activemenus_doc(document)

    with capture_lock(Path(str(lpath) + ".lock")):
        ledger = read_ledger(lpath, scope=scope) or new_ledger(scope, policy=policy)
        ledger["policy"] = policy.to_dict()
        if probe_state is not None:
            ledger["probe_state"] = copy.deepcopy(probe_state)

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

        reconcile_slices(ledger, now=obs_utc, policy=policy)
        atomic_json(lpath, ledger)
        return ledger


def update_activemenus_probe_state(
    output_path: str | Path,
    *,
    scope: dict[str, Any],
    probe_state: dict[str, Any],
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Atomically persist ActiveMenus shift-probe state in ``<output>.dayparts.json``."""
    lpath = ledger_path(output_path).resolve()
    with capture_lock(Path(str(lpath) + ".lock")):
        ledger = read_ledger(lpath, scope=scope) or new_ledger(scope, policy=policy)
        ledger["policy"] = policy.to_dict()
        ledger["probe_state"] = copy.deepcopy(probe_state)
        atomic_json(lpath, ledger)
        return ledger


def _item_effective_price(item: dict[str, Any]) -> int | None:
    if item.get("price_cents") is not None:
        return item["price_cents"]
    return item.get("source_base_price_cents")


def merge_activemenus_slices(
    slices: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    primary_slice_id: str | None = None,
    run_id: str | None = None,
    requested_pickup_at: Any = _UNSET,
    daypart_assessment: dict[str, Any] | None = None,
    daypart_probe: dict[str, Any] | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Merge 1+ ActiveMenus raw publication slices losslessly into a compacted publication.

    - Single-slice case keeps ``catalog`` byte-identical to the slice's verified
      ``final`` bookend so single-context ``validate_publication`` stays exact, while
      attaching top-level ``daypart_coverage``, ``daypart_assessment``, and ``daypart_probe``.
    - Multi-slice case merges ``catalog`` (items, categories, contextual_categories,
      popularity), ``details``, and ``failures`` across shifts, deduplicates shared
      items, emits deterministic ``<id>@<slice_id>`` price variants for same-cycle
      price differences (preventing ``menu_matcher`` duplicate-ID conflicts), and
      compacts all option groups through ``compact_activemenus_document``.
    """
    if not slices:
        raise ValueError("Cannot merge empty ActiveMenus slice list")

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
    primary_expanded = expand_activemenus_document(primary_raw)

    if len(ordered) == 1:
        single = copy.deepcopy(primary_expanded)
        items = (single.get("catalog") or {}).get("items") or {}
        eligible_count = sum(1 for it in items.values() if isinstance(it, dict) and it.get("eligible"))
        single["daypart_coverage"] = _build_coverage_summary(
            [primary_rec],
            unique_item_count=eligible_count or len(items),
            price_variants=[],
            price_drift_slices=[],
            policy=policy,
        )
        if daypart_assessment is not None:
            single["daypart_assessment"] = copy.deepcopy(daypart_assessment)
        if daypart_probe is not None:
            single["daypart_probe"] = copy.deepcopy(daypart_probe)
        return compact_activemenus_document(single)

    merged_items: dict[str, dict[str, Any]] = {}
    merged_details: dict[str, dict[str, Any]] = {}
    merged_failures: dict[str, dict[str, Any]] = {}
    merged_categories: dict[str, dict[str, Any]] = {}
    merged_contextual_categories: dict[str, dict[str, Any]] = {}
    merged_popularity: list[str] = []

    # Track canonical item identity by native item["id"] (for menu_matcher uniqueness)
    # and by task_key -> effective_key per slice.
    canonical_by_item_id: dict[str, tuple[str, dict[str, Any], str, int | None]] = {}
    price_variants: list[dict[str, Any]] = []
    price_drift_slices: list[str] = []
    new_successes: list[str] = []
    revisited_keys: list[str] = []
    target_run_id = run_id or primary_expanded.get("run_id")

    for rec, raw_doc in ordered:
        doc = expand_activemenus_document(raw_doc)
        sid = rec["slice_id"]
        label = rec["label"]
        catalog = doc.get("catalog") or {}
        doc_items = catalog.get("items") or {}
        doc_details = doc.get("details") or {}
        doc_failures = doc.get("failures") or {}
        doc_ord_cats = catalog.get("categories") or {}
        doc_ctx_cats = catalog.get("contextual_categories") or {}

        # Map original section_id -> merged section_id (avoiding name collision across distinct menu_ids)
        cat_id_map: dict[str, str] = {}
        for cid, cat in doc_ord_cats.items():
            if not isinstance(cat, dict):
                continue
            target_cid = cid
            if cid in merged_categories and merged_categories[cid]["name"] != cat["name"]:
                target_cid = f"{cid}@{sid}"
            cat_id_map[cid] = target_cid
            if target_cid not in merged_categories:
                merged_categories[target_cid] = {
                    "name": cat["name"],
                    "description": cat.get("description"),
                    "items": [],
                    "observed_slices": [sid],
                    "dayparts": [label],
                }
            else:
                merged_categories[target_cid]["observed_slices"] = _merge_string_list(
                    merged_categories[target_cid]["observed_slices"], [sid]
                )
                merged_categories[target_cid]["dayparts"] = _merge_string_list(
                    merged_categories[target_cid]["dayparts"], [label]
                )

        for cid, cat in doc_ctx_cats.items():
            if not isinstance(cat, dict):
                continue
            target_cid = cat_id_map.get(cid, cid)
            if target_cid in merged_contextual_categories and merged_contextual_categories[target_cid]["name"] != cat["name"]:
                target_cid = f"{cid}@{sid}"
            cat_id_map[cid] = target_cid
            if target_cid not in merged_contextual_categories:
                merged_contextual_categories[target_cid] = {
                    "name": cat["name"],
                    "description": cat.get("description"),
                    "items": [],
                    "observed_slices": [sid],
                    "dayparts": [label],
                }
            else:
                merged_contextual_categories[target_cid]["observed_slices"] = _merge_string_list(
                    merged_contextual_categories[target_cid]["observed_slices"], [sid]
                )
                merged_contextual_categories[target_cid]["dayparts"] = _merge_string_list(
                    merged_contextual_categories[target_cid]["dayparts"], [label]
                )

        key_map: dict[str, str] = {}
        for orig_key, raw_item in doc_items.items():
            if not isinstance(raw_item, dict):
                continue
            item = copy.deepcopy(raw_item)
            source_item_id = str(item.get("canonical_source_item_id") or item.get("id") or "")
            if not source_item_id:
                continue
            name = str(item.get("name") or "").strip()
            price = _item_effective_price(item)
            mapped_cat_ids = [cat_id_map.get(c, c) for c in (item.get("category_ids") or [])]
            mapped_ctx_ids = [cat_id_map.get(c, c) for c in (item.get("contextual_category_ids") or [])]
            item["category_ids"] = sorted(set(mapped_cat_ids))
            item["contextual_category_ids"] = sorted(set(mapped_ctx_ids))

            if source_item_id not in canonical_by_item_id:
                eff_key = orig_key
                item["id"] = source_item_id
                item["observed_slices"] = [sid] if item.get("eligible") else []
                item["dayparts"] = [label] if item.get("eligible") else []
                item["_ordinary_slices"] = [sid]
                item["_ordinary_dayparts"] = [label]
                merged_items[eff_key] = item
                canonical_by_item_id[source_item_id] = (eff_key, rec, name, price)
                key_map[orig_key] = eff_key
            else:
                canon_key, existing_rec, existing_name, existing_price = canonical_by_item_id[source_item_id]
                existing = merged_items[canon_key]

                if existing_name == name and existing_price == price:
                    # Identical item across shifts: merge memberships, upgrade eligibility/has_options
                    eff_key = canon_key
                    existing["category_ids"] = sorted(set(existing.get("category_ids") or []) | set(item["category_ids"]))
                    existing["contextual_category_ids"] = sorted(
                        set(existing.get("contextual_category_ids") or []) | set(item["contextual_category_ids"])
                    )
                    existing["_ordinary_slices"] = _merge_string_list(existing.get("_ordinary_slices") or [], [sid])
                    existing["_ordinary_dayparts"] = _merge_string_list(existing.get("_ordinary_dayparts") or [], [label])
                    if item.get("eligible"):
                        if not existing.get("eligible"):
                            existing["eligible"] = True
                            if existing.get("has_options") is None and item.get("has_options") is not None:
                                existing["has_options"] = item["has_options"]
                            if existing.get("price_basis") == "unverified_zero_base" and item.get("price_basis") == "option_dependent_zero_base":
                                existing["price_basis"] = item["price_basis"]
                        existing["observed_slices"] = _merge_string_list(existing.get("observed_slices") or [], [sid])
                        existing["dayparts"] = _merge_string_list(existing.get("dayparts") or [], [label])
                    key_map[orig_key] = eff_key
                elif _is_same_cycle_variant(existing_rec, rec, policy):
                    # Same-cycle daypart price/name variant -> deterministic variant key & item ID
                    variant_key = f"{orig_key}@{sid}"
                    variant_item_id = f"{source_item_id}@{sid}"
                    if variant_key not in merged_items:
                        item["id"] = variant_item_id
                        item["canonical_source_item_id"] = source_item_id
                        item["canonical_task_key"] = orig_key
                        item["daypart_variant"] = True
                        item["observed_slices"] = [sid] if item.get("eligible") else []
                        item["dayparts"] = [label] if item.get("eligible") else []
                        item["_ordinary_slices"] = [sid]
                        item["_ordinary_dayparts"] = [label]
                        merged_items[variant_key] = item
                        price_variants.append({
                            "source_item_id": source_item_id,
                            "name": name,
                            "primary_slice": existing_rec["slice_id"],
                            "primary_price_cents": existing_price,
                            "variant_id": variant_item_id,
                            "variant_slice": sid,
                            "variant_price_cents": price,
                        })
                    key_map[orig_key] = variant_key
                else:
                    # Cross-cycle (>48h) price drift -> keep fresher primary price, flag older slice
                    eff_key = canon_key
                    price_drift_slices.append(sid)
                    existing["category_ids"] = sorted(set(existing.get("category_ids") or []) | set(item["category_ids"]))
                    existing["contextual_category_ids"] = sorted(
                        set(existing.get("contextual_category_ids") or []) | set(item["contextual_category_ids"])
                    )
                    existing["_ordinary_slices"] = _merge_string_list(existing.get("_ordinary_slices") or [], [sid])
                    existing["_ordinary_dayparts"] = _merge_string_list(existing.get("_ordinary_dayparts") or [], [label])
                    if item.get("eligible"):
                        existing["eligible"] = True
                        if existing.get("has_options") is None and item.get("has_options") is not None:
                            existing["has_options"] = item["has_options"]
                        existing["observed_slices"] = _merge_string_list(existing.get("observed_slices") or [], [sid])
                        existing["dayparts"] = _merge_string_list(existing.get("dayparts") or [], [label])
                    key_map[orig_key] = eff_key

            eff_key = key_map[orig_key]
            # Carry detail receipt (fresher slice takes precedence unless missing)
            if orig_key in doc_details and eff_key not in merged_details:
                receipt = copy.deepcopy(doc_details[orig_key])
                receipt["slice_id"] = sid
                if eff_key != orig_key:
                    receipt["source_key"] = orig_key
                    receipt["key"] = eff_key
                merged_details[eff_key] = receipt
            if orig_key in doc_failures and eff_key not in merged_details and eff_key not in merged_failures:
                merged_failures[eff_key] = copy.deepcopy(doc_failures[orig_key])

        # Populate section item memberships in slice order
        for cid, cat in doc_ord_cats.items():
            target_cid = cat_id_map.get(cid, cid)
            sec = merged_categories.get(target_cid)
            if sec is None:
                continue
            for orig_key in cat.get("items") or ():
                eff_key = key_map.get(orig_key)
                if eff_key and eff_key not in sec["items"]:
                    sec["items"].append(eff_key)

        for cid, cat in doc_ctx_cats.items():
            target_cid = cat_id_map.get(cid, cid)
            sec = merged_contextual_categories.get(target_cid)
            if sec is None:
                continue
            for orig_key in cat.get("items") or ():
                eff_key = key_map.get(orig_key)
                if eff_key and eff_key not in sec["items"]:
                    sec["items"].append(eff_key)

        for orig_key in catalog.get("popularity") or ():
            eff_key = key_map.get(orig_key)
            if eff_key and eff_key not in merged_popularity:
                merged_popularity.append(eff_key)

        if doc.get("run_id") == target_run_id:
            for orig_key in doc.get("new_successful_keys") or ():
                eff_key = key_map.get(orig_key, orig_key)
                if eff_key not in new_successes:
                    new_successes.append(eff_key)
            for orig_key in doc.get("revisited_keys") or ():
                eff_key = key_map.get(orig_key, orig_key)
                if eff_key not in revisited_keys:
                    revisited_keys.append(eff_key)

    # Finalize observed_slices/dayparts for items ineligible across every slice & strip helper keys
    for it in merged_items.values():
        ord_slices = it.pop("_ordinary_slices", [])
        ord_dayparts = it.pop("_ordinary_dayparts", [])
        if not it.get("observed_slices"):
            it["observed_slices"] = ord_slices
        if not it.get("dayparts"):
            it["dayparts"] = ord_dayparts

    # Drop any failure whose key now has a valid detail receipt
    for key in list(merged_failures):
        if key in merged_details:
            del merged_failures[key]

    eligible_keys = {k for k, it in merged_items.items() if it.get("eligible")}
    coverage = _build_coverage_summary(
        [rec for rec, _ in ordered],
        unique_item_count=len(eligible_keys) or len(merged_items),
        price_variants=price_variants,
        price_drift_slices=price_drift_slices,
        policy=policy,
    )

    merged_doc = copy.deepcopy(primary_expanded)
    merged_doc["run_id"] = target_run_id
    if requested_pickup_at is not _UNSET:
        merged_doc["requested_pickup_at"] = requested_pickup_at
    merged_doc["catalog"] = {
        "items": merged_items,
        "categories": merged_categories,
        "contextual_categories": merged_contextual_categories,
        "popularity": merged_popularity,
    }
    merged_doc["details"] = merged_details
    merged_doc["failures"] = merged_failures
    merged_doc["new_successful_keys"] = [k for k in new_successes if k in merged_details]
    if revisited_keys:
        merged_doc["revisited_keys"] = revisited_keys
    elif "revisited_keys" in merged_doc:
        del merged_doc["revisited_keys"]

    from menu_detail_queue import capture_progress
    selected_keys = sorted(eligible_keys)
    merged_batch = {
        "selected_keys": selected_keys,
        "deferred_keys": [],
        "active_batch_items": len(selected_keys),
        "resumed": False,
        **capture_progress(eligible_keys, merged_details, merged_failures),
    }
    merged_doc["batch"] = merged_batch
    merged_doc["batch_complete"] = all(bool(expand_activemenus_document(d).get("batch_complete")) for _, d in ordered)
    merged_doc["menu_complete"] = bool(
        eligible_keys
        and eligible_keys <= set(merged_details)
        and coverage["all_slices_complete"]
    )
    merged_doc["restaurant_complete"] = False
    merged_doc["daypart_coverage"] = coverage
    if daypart_assessment is not None:
        merged_doc["daypart_assessment"] = copy.deepcopy(daypart_assessment)
    if daypart_probe is not None:
        merged_doc["daypart_probe"] = copy.deepcopy(daypart_probe)

    return compact_activemenus_document(merged_doc)


def publish_merged_activemenus_slice(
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
    probe_state: dict[str, Any] | None = None,
    run_id: str | None = None,
    requested_pickup_at: Any = _UNSET,
    daypart_assessment: dict[str, Any] | None = None,
    daypart_probe: dict[str, Any] | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Upsert one ActiveMenus slice, merge all active slices, and atomically publish ``output_path``."""
    ledger = upsert_activemenus_slice(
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
        probe_state=probe_state,
        policy=policy,
    )
    active_slices = load_active_slice_documents(ledger)
    merged = merge_activemenus_slices(
        active_slices,
        primary_slice_id=slice_id,
        run_id=run_id,
        requested_pickup_at=requested_pickup_at,
        daypart_assessment=daypart_assessment,
        daypart_probe=daypart_probe,
        policy=policy,
    )
    receipt = atomic_json(output_path, merged)
    return merged, receipt, ledger
