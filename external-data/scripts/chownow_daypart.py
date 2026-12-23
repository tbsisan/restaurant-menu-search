#!/usr/bin/env python3
"""Schedule-driven daypart assessment, minimal window planning, and lossless slice merging for ChowNow.

Real-fixture findings implemented here (verified against Benito's Pizza New Boston,
Malek Al Kabob Taylor, and Oh My Grill McCully Honolulu v3 payloads):

1. ChowNow's ``/api/restaurant/{location_id}`` exposes 7-day dated pickup service
   hours (``fulfillment.pickup.hours`` + ``display_hours``) and ``order_ahead``
   capability, but does NOT enumerate menus, menu IDs, or per-category daypart
   schedules. Even confirmed multi-daypart stores (e.g. Oh My Grill McCully,
   which serves 24 extra ``Breakfast | Only 9AM - 11AM`` items at 10:00 AM that
   vanish at 5:30 PM) return ``label: null`` on their open hour ranges.
2. ChowNow's v3 bulk menu endpoint (``/menu`` or ``/menu/{YYYYMMDDHHMM}`` with
   ``Accept: application/json version=3.0;``) returns ONLY categories active at
   the requested pickup time, along with ALL variants, modifier groups, and
   modifier choices in a single JSON payload (zero per-item detail calls).
   Multi-menu composite responses can concatenate underlying menu IDs with ``~``
   (e.g. ``CUBOH+A~CUBOH+B_202611181941`` vs ``CUBOH+B_202611182138``).
3. Therefore, a single ChowNow snapshot cannot prove ``no_dayparting`` on its
   own, so we:
   - Short-circuit multi-window probing when a fresh Tier-A paired provider
     proves ``no_dayparting`` with zero positive signals, or when a cached
     ChowNow probe is within its recheck TTL.
   - Skip scheduled sweeping cleanly when the store does not support
     ``order_ahead`` (while still retaining live daypart-bucketed slices in the
     ledger so cross-time revisits merge losslessly).
   - Otherwise prune canonical daypart windows strictly to the store's own
     7-day ``fulfillment.pickup.hours`` (skipping closed days/hours, skipping
     windows already covered by the initial capture, deduplicating identical
     target tokens, and adding any explicit split/labeled shift ranges).
   - Merge active slices losslessly into one unified ChowNow publication JSON
     with ``daypart_coverage``, conflict-safe modifier-group/choice dedup,
     same-cycle price-variant IDs (``<item_id>@<slice_id>``) compatible with
     ``parse_chownow_menu.py`` and ``menu_matcher.adapters.load_menu()``, and
     an honest ``coverage.restaurant_complete`` flag.
"""
from __future__ import annotations

import copy
from datetime import date, datetime, time as dt_time, timedelta, timezone
import json
from pathlib import Path
import re
from typing import Any
from zoneinfo import ZoneInfo

from chownow_contract import PROVIDER, ChowNowError, aware, local_time
from menu_capture_storage import atomic_json, capture_lock, read_artifact
from menu_daypart_merge import (
    COVERAGE_VERSION,
    _build_coverage_summary,
    _is_same_cycle_variant,
    _merge_string_list,
    _safe_slice_filename,
    infer_live_window_slice,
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
    format_utc,
    is_daypart_label,
    parse_utc,
)

DEFAULT_PRECISION_MINUTES = 15
DEFAULT_MIN_LEAD_MINUTES = 30
MIN_RANGE_MARGIN_MINUTES = 20
INITIAL_COVERAGE_TOLERANCE_MINUTES = 25

# Trailing revision timestamp suffix observed on ChowNow menu IDs (e.g. "_202611181941").
# Used strictly for comparing whether two menu IDs share the same underlying menu base;
# never interpreted as an acquisition timestamp or freshness guarantee.
_MENU_REV_SUFFIX_RE = re.compile(r"_\d{12}$")


# ---------------------------------------------------------------------------
# Schedule Parsing & Capability Inspection
# ---------------------------------------------------------------------------

def parse_hhmm(value: Any) -> int | None:
    """Parse 'HH:MM' (00:00..24:00) into minutes since midnight."""
    if not isinstance(value, str):
        return None
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*", value)
    if not m:
        return None
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour == 24 and minute == 0:
        return 24 * 60
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour * 60 + minute


def parse_range_minutes(entry: dict[str, Any]) -> tuple[int, int, str | None] | None:
    """Parse one ChowNow hours range ``{"from": "10:00", "to": "22:00", "label": ...}``."""
    if not isinstance(entry, dict):
        return None
    start = parse_hhmm(entry.get("from"))
    end = parse_hhmm(entry.get("to"))
    if start is None or end is None:
        return None
    if end == 0 and start > 0:
        end = 24 * 60
    elif end <= start:
        # Overnight wrap on a single entry: clamp the same-day portion to midnight.
        end = 24 * 60
    if end <= start:
        return None
    raw_label = entry.get("label")
    label = raw_label.strip() if isinstance(raw_label, str) and raw_label.strip() else None
    return (start, end, label)


def supports_order_ahead(
    restaurant_source: dict[str, Any] | None,
    pickup_capability: dict[str, Any] | None,
) -> tuple[bool, str]:
    """Determine whether ChowNow scheduled pickup-ahead is enabled for this location."""
    top_oa = restaurant_source.get("order_ahead") if isinstance(restaurant_source, dict) else None
    pick_oa = pickup_capability.get("order_ahead") if isinstance(pickup_capability, dict) else None

    if isinstance(top_oa, dict):
        flag = top_oa.get("is_pickup_ahead_available")
        if flag is False:
            return (False, "order_ahead_pickup_disabled")
        if flag is True:
            return (True, "order_ahead_enabled")
        days = top_oa.get("days")
        if isinstance(days, list) and days:
            return (True, "order_ahead_days_present")

    if isinstance(pick_oa, dict):
        return (True, "pickup_order_ahead_present")

    return (False, "order_ahead_unavailable")


def order_ahead_bounds(
    restaurant_source: dict[str, Any] | None,
    pickup_capability: dict[str, Any] | None,
) -> dict[str, Any]:
    """Extract lead-time, slot precision, and allowed scheduled dates."""
    top_oa = restaurant_source.get("order_ahead") if isinstance(restaurant_source, dict) else None
    pick_oa = pickup_capability.get("order_ahead") if isinstance(pickup_capability, dict) else None

    min_lead = DEFAULT_MIN_LEAD_MINUTES
    max_lead: int | None = None
    precision = DEFAULT_PRECISION_MINUTES

    for src in (top_oa, pick_oa):
        if not isinstance(src, dict):
            continue
        if isinstance(src.get("min_lead_time"), (int, float)) and not isinstance(src.get("min_lead_time"), bool):
            min_lead = max(0, int(src["min_lead_time"]))
        if isinstance(src.get("max_lead_time"), (int, float)) and not isinstance(src.get("max_lead_time"), bool):
            max_lead = max(0, int(src["max_lead_time"]))
        if isinstance(src.get("precision"), int) and not isinstance(src.get("precision"), bool) and src["precision"] > 0:
            precision = int(src["precision"])

    allowed_dates: set[str] | None = None
    if isinstance(top_oa, dict) and isinstance(top_oa.get("days"), list) and top_oa["days"]:
        dates: set[str] = set()
        for day in top_oa["days"]:
            if not isinstance(day, dict) or not isinstance(day.get("date"), str):
                continue
            ranges = day.get("pickup_index_ranges")
            if ranges is None or (isinstance(ranges, list) and len(ranges) > 0):
                dates.add(day["date"])
        allowed_dates = dates

    return {
        "min_lead_minutes": min_lead,
        "max_lead_minutes": max_lead,
        "precision_minutes": precision,
        "allowed_dates": allowed_dates,
    }


def parse_pickup_hours(
    pickup_capability: dict[str, Any] | None,
    *,
    restaurant_source: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Parse ChowNow's dated ``hours`` and weekly ``display_hours`` into structured spans."""
    pickup = pickup_capability if isinstance(pickup_capability, dict) else {}
    bounds = order_ahead_bounds(restaurant_source, pickup)
    allowed_dates: set[str] | None = bounds["allowed_dates"]

    dated: list[dict[str, Any]] = []
    labels: list[str] = []
    split_daytime_detected = False
    open_weekdays: set[int] = set()

    for entry in pickup.get("hours") or []:
        if not isinstance(entry, dict):
            continue
        date_str = entry.get("date")
        if not isinstance(date_str, str):
            continue
        try:
            d = date.fromisoformat(date_str)
        except ValueError:
            continue
        parsed_ranges: list[tuple[int, int, str | None]] = []
        for rng in entry.get("ranges") or []:
            parsed = parse_range_minutes(rng)
            if parsed is not None:
                parsed_ranges.append(parsed)
                if parsed[2] and parsed[2] not in labels:
                    labels.append(parsed[2])
        parsed_ranges.sort(key=lambda r: (r[0], r[1]))
        if parsed_ranges:
            open_weekdays.add(d.weekday())
        # Detect genuine daytime split shifts (e.g. 11:00-14:30 & 17:00-22:00),
        # deliberately ignoring midnight-wrap continuations like 00:00-00:30 + 09:30-23:59.
        daytime = [r for r in parsed_ranges if r[0] >= 5 * 60]
        if len(daytime) >= 2:
            for prev, nxt in zip(daytime, daytime[1:]):
                if nxt[0] - prev[1] >= 30:
                    split_daytime_detected = True
                    break
        schedulable = (allowed_dates is None or date_str in allowed_dates) and bool(parsed_ranges)
        dated.append({
            "date": date_str,
            "date_obj": d,
            "weekday": d.weekday(),
            "ranges": parsed_ranges,
            "schedulable": schedulable,
        })

    dated.sort(key=lambda row: row["date"])

    # Also inspect weekly display_hours for labels and general weekday open spans
    # (used to distinguish a one-off holiday closure from a permanently closed weekday).
    weekly_by_weekday: dict[int, list[tuple[int, int, str | None]]] = {}
    dow_map = {name.lower(): idx for idx, name in enumerate(WEEKDAY_NAMES)}
    for entry in pickup.get("display_hours") or []:
        if not isinstance(entry, dict):
            continue
        dow = str(entry.get("dow") or "").strip().lower()
        wd = dow_map.get(dow)
        if wd is None:
            continue
        parsed_ranges = []
        for rng in entry.get("ranges") or []:
            parsed = parse_range_minutes(rng)
            if parsed is not None:
                parsed_ranges.append(parsed)
                if parsed[2] and parsed[2] not in labels:
                    labels.append(parsed[2])
        parsed_ranges.sort(key=lambda r: (r[0], r[1]))
        weekly_by_weekday[wd] = parsed_ranges
        daytime = [r for r in parsed_ranges if r[0] >= 5 * 60]
        if len(daytime) >= 2:
            for prev, nxt in zip(daytime, daytime[1:]):
                if nxt[0] - prev[1] >= 30:
                    split_daytime_detected = True
                    break

    return {
        "dated": dated,
        "weekly_by_weekday": weekly_by_weekday,
        "range_labels": labels,
        "split_daytime": split_daytime_detected,
        "open_weekdays": open_weekdays,
        "bounds": bounds,
    }


def _round_to_precision(minute: int, precision: int, *, ceil: bool = False) -> int:
    step = max(1, int(precision))
    if ceil:
        return ((minute + step - 1) // step) * step
    return (minute // step) * step


def _minute_in_ranges(
    minute: int,
    ranges: list[tuple[int, int, str | None]],
    *,
    margin: int = MIN_RANGE_MARGIN_MINUTES,
) -> tuple[int, int, str | None] | None:
    for start, end, label in ranges:
        if start <= minute <= end - margin:
            return (start, end, label)
    return None


def _valid_local_instant(d: date, minute: int, timezone_name: str) -> tuple[str, datetime] | None:
    if not (0 <= minute < 24 * 60):
        return None
    token = f"{d.strftime('%Y%m%d')}{minute // 60:02d}{minute % 60:02d}"
    try:
        instant = local_time(token, timezone_name)
    except ChowNowError:
        return None
    return (token, instant)


def covered_canonical_windows(
    instant_local: datetime | None,
    *,
    windows: tuple[CanonicalWindowSpec, ...] = CANONICAL_DOORDASH_WINDOWS,
    tolerance_minutes: int = INITIAL_COVERAGE_TOLERANCE_MINUTES,
    target_minutes_by_window: dict[str, int] | None = None,
) -> list[str]:
    """Return canonical window IDs tightly covered by ``instant_local`` (±25m of target).

    Using a tight tolerance around each window's target minute avoids falsely skipping
    a daypart probe when an initial live capture happens just past a cutoff (e.g., an
    11:15 AM capture must NOT skip a 10:00/10:30 AM Breakfast probe).
    """
    if instant_local is None:
        return []
    wd = instant_local.weekday()
    mins = instant_local.hour * 60 + instant_local.minute
    covered: list[str] = []
    overrides = target_minutes_by_window or {}
    for spec in windows:
        if wd not in spec.weekdays:
            continue
        target = overrides.get(spec.window_id, spec.start_minute)
        if abs(mins - target) <= tolerance_minutes:
            covered.append(spec.window_id)
        elif spec.fallback_start_minute is not None and spec.window_id not in overrides:
            if abs(mins - spec.fallback_start_minute) <= tolerance_minutes:
                covered.append(spec.window_id)
    return covered


def _slug_label(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    return slug or "shift"


def resolve_chownow_windows(
    *,
    pickup_capability: dict[str, Any] | None,
    reference_now: datetime,
    timezone_name: str = "America/Detroit",
    restaurant_source: dict[str, Any] | None = None,
    initial_accepted_local: datetime | None = None,
    windows: tuple[CanonicalWindowSpec, ...] = CANONICAL_DOORDASH_WINDOWS,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Resolve minimal open scheduled ChowNow pickup slots from ``fulfillment.pickup.hours``.

    Returns a dict with:
    - ``runnable``: deduplicated list of runnable slot dicts (each carrying ``token``,
      ``window_id``, ``covers_window_ids``, ``slice_id``, ``label``, ``local_date``,
      ``local_start``, ``weekday``, ``accepted_at``, ``range_start_min``, ``range_end_min``)
    - ``pruned_closed``: canonical windows outside open pickup hours
    - ``deferred_horizon``: canonical windows open in weekly hours but outside the
      currently schedulable date/lead-time horizon
    - ``covered_by_initial``: canonical window IDs already covered by the initial capture
    """
    schedule = parse_pickup_hours(pickup_capability, restaurant_source=restaurant_source)
    dated = schedule["dated"]
    weekly = schedule["weekly_by_weekday"]
    bounds = schedule["bounds"]
    precision = bounds["precision_minutes"]
    min_lead = max(bounds["min_lead_minutes"], policy.min_lead_minutes)
    max_lead = bounds["max_lead_minutes"]

    tz = ZoneInfo(timezone_name)
    now_local = reference_now.astimezone(tz)
    earliest_local = now_local + timedelta(minutes=min_lead)
    latest_local = (now_local + timedelta(minutes=max_lead)) if max_lead is not None else None

    initial_covered: set[str] = set()
    # Track exact tokens so overlapping specs (e.g. weekday_lunch & tuesday_special
    # landing on the same Tuesday 12:45 slot) collapse into ONE single browser probe.
    by_token: dict[str, dict[str, Any]] = {}
    runnable: list[dict[str, Any]] = []
    pruned_closed: list[dict[str, Any]] = []
    deferred_horizon: list[dict[str, Any]] = []

    def _ranges_for_weekday(wd: int) -> list[tuple[int, int, str | None]]:
        for row in dated:
            if row["weekday"] == wd and row["ranges"]:
                return row["ranges"]
        return weekly.get(wd) or []

    def _candidate_minutes_for_spec(spec: CanonicalWindowSpec, ranges: list[tuple[int, int, str | None]]) -> list[int]:
        out: list[int] = []
        # For late_breakfast on stores opening between 08:31 and 09:45 (where 08:30 is
        # closed), anchor at 10:00 (or open+30 rounded to precision) so both 9-10:30 and
        # 9-11 breakfast windows (like Oh My Grill's 9AM-11AM Breakfast) are reliably hit.
        if spec.window_id == "weekday_late_breakfast":
            daytime = [r for r in ranges if r[0] >= 5 * 60]
            if daytime:
                first_open = daytime[0][0]
                if 8 * 60 + 30 < first_open <= 9 * 60 + 45:
                    preferred = _round_to_precision(max(first_open + 30, 10 * 60), precision, ceil=True)
                    if _minute_in_ranges(preferred, ranges) is not None:
                        out.append(preferred)
        primary = _round_to_precision(spec.start_minute, precision)
        if _minute_in_ranges(primary, ranges) is not None and primary not in out:
            out.append(primary)
        if spec.fallback_start_minute is not None:
            fallback = _round_to_precision(spec.fallback_start_minute, precision)
            if _minute_in_ranges(fallback, ranges) is not None and fallback not in out:
                out.append(fallback)
        return out

    for spec in windows:
        # Check whether ANY matching weekday is open during this canonical window
        # across the dated/weekly pickup schedule.
        matching_dated = [row for row in dated if row["weekday"] in spec.weekdays]
        ever_open = False
        representative_min: int | None = None
        for wd in spec.weekdays:
            cands = _candidate_minutes_for_spec(spec, _ranges_for_weekday(wd))
            if cands:
                ever_open = True
                if representative_min is None:
                    representative_min = cands[0]

        if not ever_open:
            pruned_closed.append({
                "window_id": spec.window_id,
                "label": spec.label,
                "reason": "outside_pickup_hours",
            })
            continue

        if initial_accepted_local is not None and representative_min is not None:
            if spec.window_id in covered_canonical_windows(
                initial_accepted_local,
                windows=(spec,),
                target_minutes_by_window={spec.window_id: representative_min},
            ):
                initial_covered.add(spec.window_id)
                continue

        chosen: dict[str, Any] | None = None
        for row in matching_dated:
            if not row["schedulable"]:
                continue
            for target_min in _candidate_minutes_for_spec(spec, row["ranges"]):
                matched_range = _minute_in_ranges(target_min, row["ranges"])
                if matched_range is None:
                    continue
                resolved = _valid_local_instant(row["date_obj"], target_min, timezone_name)
                if resolved is None:
                    continue
                token, instant = resolved
                if instant < earliest_local:
                    continue
                if latest_local is not None and instant > latest_local:
                    continue
                chosen = {
                    "window_id": spec.window_id,
                    "covers_window_ids": [spec.window_id],
                    "slice_id": f"window:{spec.window_id}",
                    "label": spec.label,
                    "token": token,
                    "local_date": row["date"],
                    "weekday": WEEKDAY_NAMES[row["weekday"]],
                    "local_start": f"{target_min // 60:02d}:{target_min % 60:02d}",
                    "accepted_at": instant.isoformat(),
                    "timezone": timezone_name,
                    "range_start_min": matched_range[0],
                    "range_end_min": matched_range[1],
                    "range_label": matched_range[2],
                }
                break
            if chosen is not None:
                break

        if chosen is not None:
            tok = chosen["token"]
            if tok in by_token:
                existing = by_token[tok]
                if spec.window_id not in existing["covers_window_ids"]:
                    existing["covers_window_ids"].append(spec.window_id)
            else:
                by_token[tok] = chosen
                runnable.append(chosen)
        else:
            next_date = None
            for offset in range(0, 14):
                cand = (now_local + timedelta(days=offset)).date()
                if cand.weekday() in spec.weekdays:
                    cands = _candidate_minutes_for_spec(spec, _ranges_for_weekday(cand.weekday()))
                    if cands:
                        pair = _valid_local_instant(cand, cands[0], timezone_name)
                        if pair is not None and pair[1] >= earliest_local:
                            next_date = cand
                            break
            deferred_horizon.append({
                "window_id": spec.window_id,
                "slice_id": f"window:{spec.window_id}",
                "label": spec.label,
                "reason": "beyond_chownow_order_ahead_horizon",
                "target_date": next_date.isoformat() if next_date else None,
            })

    # Ensure every distinct daytime split or explicitly labeled service range in
    # pickup.hours has at least one scheduled (or initial) probe inside it.
    if schedule["split_daytime"] or schedule["range_labels"]:
        seen_signatures: set[tuple[int, int, str | None]] = set()
        for row in dated:
            if not row["schedulable"]:
                continue
            for start, end, rlabel in row["ranges"]:
                if start < 5 * 60 and not rlabel:
                    continue
                sig = (start, end, rlabel)
                if sig in seen_signatures:
                    continue
                seen_signatures.add(sig)
                # Already covered by initial capture?
                if initial_accepted_local is not None:
                    init_min = initial_accepted_local.hour * 60 + initial_accepted_local.minute
                    if start <= init_min <= end - MIN_RANGE_MARGIN_MINUTES:
                        continue
                # Already covered by a planned runnable slot?
                already = any(
                    start <= (int(w["local_start"][:2]) * 60 + int(w["local_start"][3:])) <= end - MIN_RANGE_MARGIN_MINUTES
                    for w in runnable
                )
                if already:
                    continue
                mid = _round_to_precision((start + end) // 2, precision)
                mid = max(start, min(mid, end - MIN_RANGE_MARGIN_MINUTES))
                resolved = _valid_local_instant(row["date_obj"], mid, timezone_name)
                if resolved is None:
                    continue
                token, instant = resolved
                if instant < earliest_local or (latest_local is not None and instant > latest_local):
                    continue
                if token in by_token:
                    continue
                tag = _slug_label(rlabel) if rlabel else f"{start // 60:02d}{start % 60:02d}_{end // 60:02d}{end % 60:02d}"
                wid = f"range_{tag}"
                slot = {
                    "window_id": wid,
                    "covers_window_ids": [wid],
                    "slice_id": f"window:{wid}",
                    "label": f"{rlabel} ({mid // 60:02d}:{mid % 60:02d})" if rlabel else f"Service Range ({start // 60:02d}:{start % 60:02d}-{end // 60:02d}:{end % 60:02d})",
                    "token": token,
                    "local_date": row["date"],
                    "weekday": WEEKDAY_NAMES[row["weekday"]],
                    "local_start": f"{mid // 60:02d}:{mid % 60:02d}",
                    "accepted_at": instant.isoformat(),
                    "timezone": timezone_name,
                    "range_start_min": start,
                    "range_end_min": end,
                    "range_label": rlabel,
                }
                by_token[token] = slot
                runnable.append(slot)

    return {
        "runnable": runnable,
        "pruned_closed": pruned_closed,
        "deferred_horizon": deferred_horizon,
        "covered_by_initial": sorted(initial_covered),
        "schedule_summary": {
            "dated_days": len(dated),
            "schedulable_days": sum(1 for r in dated if r["schedulable"]),
            "split_daytime": schedule["split_daytime"],
            "range_labels": schedule["range_labels"],
            "precision_minutes": precision,
            "min_lead_minutes": min_lead,
            "max_lead_minutes": max_lead,
        },
    }


def snap_picker_time(
    target_hhmm: str,
    available_hhmm: list[str],
    *,
    range_start_min: int | None = None,
    range_end_min: int | None = None,
    tolerance_minutes: int = 30,
) -> str | None:
    """Choose the exact or nearest available HHMM picker option within tolerance and open range."""
    if not available_hhmm:
        return None
    if target_hhmm in available_hhmm:
        return target_hhmm
    if len(target_hhmm) != 4 or not target_hhmm.isdigit():
        return None
    target_min = int(target_hhmm[:2]) * 60 + int(target_hhmm[2:])
    best: tuple[int, str] | None = None
    for opt in available_hhmm:
        if not isinstance(opt, str) or len(opt) != 4 or not opt.isdigit():
            continue
        opt_min = int(opt[:2]) * 60 + int(opt[2:])
        diff = abs(opt_min - target_min)
        if diff > tolerance_minutes:
            continue
        if range_start_min is not None and opt_min < range_start_min:
            continue
        if range_end_min is not None and opt_min > range_end_min:
            continue
        if best is None or diff < best[0] or (diff == best[0] and opt < best[1]):
            best = (diff, opt)
    return best[1] if best is not None else None


# ---------------------------------------------------------------------------
# Menu ID / Inventory Signature Helpers & Daypart Assessment
# ---------------------------------------------------------------------------

def normalize_menu_id_base(menu_id: str | None) -> str:
    """Strip trailing 12-digit revision suffix for base menu-ID comparison."""
    if not isinstance(menu_id, str):
        return ""
    return _MENU_REV_SUFFIX_RE.sub("", menu_id.strip())


def is_composite_menu_id(menu_id: str | None) -> bool:
    """True when ChowNow's response ID joins multiple underlying menu IDs with '~'."""
    base = normalize_menu_id_base(menu_id)
    parts = [p for p in base.split("~") if p]
    return len(parts) > 1


def graph_inventory_signature(graph_or_doc: dict[str, Any]) -> dict[str, Any]:
    """Compute a deterministic semantic inventory signature for delta comparison across windows."""
    cats = sorted(
        (str(c.get("category_id") or ""), str(c.get("name") or "").strip())
        for c in (graph_or_doc.get("categories") or [])
        if isinstance(c, dict)
    )
    items: dict[str, Any] = {}
    for row in graph_or_doc.get("items") or []:
        if not isinstance(row, dict):
            continue
        iid = str(row.get("canonical_source_item_id") or row.get("item_id") or "")
        if not iid:
            continue
        variants = tuple(
            (str(v.get("item_id") or ""), str(v.get("size") or ""), v.get("price_cents"))
            for v in (row.get("variants") or [])
            if isinstance(v, dict)
        )
        items[iid] = (
            str(row.get("name") or "").strip(),
            row.get("price_cents"),
            tuple(sorted(str(cid) for cid in (row.get("category_ids") or []))),
            variants,
        )
    return {
        "menu_id_base": normalize_menu_id_base(graph_or_doc.get("menu_id")),
        "categories": cats,
        "items": items,
    }


def graphs_differ(sig_a: dict[str, Any], sig_b: dict[str, Any]) -> dict[str, Any]:
    """Return structured diff counts between two ChowNow inventory signatures."""
    items_a: dict[str, Any] = sig_a["items"]
    items_b: dict[str, Any] = sig_b["items"]
    added_ids = sorted(set(items_b) - set(items_a))
    removed_ids = sorted(set(items_a) - set(items_b))
    changed_ids = sorted(k for k in (set(items_a) & set(items_b)) if items_a[k] != items_b[k])
    cats_a = set(sig_a["categories"])
    cats_b = set(sig_b["categories"])
    added_cats = sorted(name for _, name in (cats_b - cats_a))
    removed_cats = sorted(name for _, name in (cats_a - cats_b))
    menu_base_changed = bool(
        sig_a["menu_id_base"] and sig_b["menu_id_base"] and sig_a["menu_id_base"] != sig_b["menu_id_base"]
    )
    has_delta = bool(added_ids or removed_ids or changed_ids or added_cats or removed_cats)
    return {
        "has_delta": has_delta,
        "menu_base_changed": menu_base_changed,
        "added_item_count": len(added_ids),
        "removed_item_count": len(removed_ids),
        "changed_item_count": len(changed_ids),
        "added_categories": added_cats,
        "removed_categories": removed_cats,
    }


def _history_category_drift(history: dict[str, Any] | None) -> tuple[list[str], list[str]]:
    """Return ``(all_non_shelf_drift, daypart_labeled_drift)`` from ChowNow observations.json."""
    if not isinstance(history, dict):
        return [], []
    invs = history.get("inventories")
    if not isinstance(invs, dict) or len(invs) < 2:
        return [], []
    cat_sets: list[set[str]] = []
    for inv in invs.values():
        if not isinstance(inv, dict):
            continue
        cats = inv.get("categories")
        if not isinstance(cats, dict):
            continue
        names = {
            str(v).strip()
            for v in cats.values()
            if isinstance(v, str) and v.strip() and " ".join(v.lower().split()) not in SHELF_NAMES
        }
        if names:
            cat_sets.append(names)
    if len(cat_sets) < 2:
        return [], []
    drift = sorted(set().union(*cat_sets) - set.intersection(*cat_sets))
    dp_drift = [c for c in drift if is_daypart_label(c)]
    return drift, dp_drift


def assess_chownow_dayparting(
    *,
    graph: dict[str, Any] | None = None,
    pickup_capability: dict[str, Any] | None = None,
    restaurant_source: dict[str, Any] | None = None,
    history: dict[str, Any] | None = None,
    observed_menu_ids: list[str] | None = None,
    windows_with_delta: list[str] | None = None,
    probed_window_ids: list[str] | None = None,
    all_open_windows_probed: bool = False,
    observed_at: str | None = None,
) -> DaypartAssessment:
    """Build a structured Tier-B ``DaypartAssessment`` for one ChowNow location."""
    reasons: list[str] = []
    daypart_cats: list[str] = []
    windows_hint: list[dict[str, Any]] = []

    raw_menu_ids: list[str] = []
    if isinstance(graph, dict) and isinstance(graph.get("menu_id"), str) and graph["menu_id"].strip():
        raw_menu_ids.append(graph["menu_id"].strip())
    for mid in observed_menu_ids or []:
        if isinstance(mid, str) and mid.strip() and mid.strip() not in raw_menu_ids:
            raw_menu_ids.append(mid.strip())

    # 1. Composite '~' menu IDs or multiple distinct menu base IDs
    composite = [mid for mid in raw_menu_ids if is_composite_menu_id(mid)]
    if composite:
        reasons.append(f"chownow_composite_menu_id:{composite[0]}")
    distinct_bases = sorted({normalize_menu_id_base(mid) for mid in raw_menu_ids if normalize_menu_id_base(mid)})
    if len(distinct_bases) > 1:
        reasons.append(f"chownow_multiple_menu_bases:{len(distinct_bases)}")

    # 2. Direct multi-window inventory delta
    delta_list = sorted({w for w in (windows_with_delta or []) if isinstance(w, str) and w.strip()})
    if delta_list:
        reasons.append(f"chownow_window_inventory_delta:{','.join(delta_list[:5])}")

    # 3. Category names
    for cat in (graph or {}).get("categories") or []:
        if not isinstance(cat, dict):
            continue
        name = str(cat.get("name") or "").strip()
        if is_daypart_label(name) and name not in daypart_cats:
            daypart_cats.append(name)
    if daypart_cats:
        reasons.append(f"chownow_daypart_category_names:{','.join(daypart_cats[:5])}")

    # 4. Schedule hints from fulfillment.pickup.hours / display_hours
    schedule = parse_pickup_hours(pickup_capability, restaurant_source=restaurant_source)
    if schedule["range_labels"]:
        if len(schedule["range_labels"]) > 1 or any(is_daypart_label(lb) for lb in schedule["range_labels"]):
            reasons.append(f"chownow_labeled_service_ranges:{','.join(schedule['range_labels'][:5])}")
    if schedule["split_daytime"]:
        reasons.append("chownow_split_service_hours")
    for row in schedule["dated"]:
        for st, et, lb in row["ranges"]:
            windows_hint.append({
                "date": row["date"],
                "weekday": WEEKDAY_NAMES[row["weekday"]],
                "start_min": st,
                "end_min": et,
                "label": lb,
            })

    # 5. Historical category drift from observations.json
    all_drift, dp_drift = _history_category_drift(history)
    if dp_drift:
        reasons.append(f"chownow_history_daypart_drift:{','.join(dp_drift[:5])}")
    elif all_drift:
        reasons.append(f"chownow_history_category_drift:{','.join(all_drift[:5])}")

    if reasons:
        return DaypartAssessment(
            provider=PROVIDER,
            verdict="confirmed_dayparting",
            tier="B",
            observed_at=observed_at,
            reasons=reasons,
            menu_names=distinct_bases or raw_menu_ids,
            daypart_categories=sorted(set(daypart_cats + dp_drift)),
            windows_hint=windows_hint,
        )

    if all_open_windows_probed and probed_window_ids is not None:
        return DaypartAssessment(
            provider=PROVIDER,
            verdict="no_dayparting",
            tier="B",
            observed_at=observed_at,
            reasons=["chownow_all_open_windows_identical"],
            menu_names=distinct_bases or raw_menu_ids,
            windows_hint=windows_hint,
        )

    return DaypartAssessment(
        provider=PROVIDER,
        verdict="unknown",
        tier="B",
        observed_at=observed_at,
        reasons=["chownow_single_snapshot_no_schedule_proof"],
        menu_names=distinct_bases or raw_menu_ids,
        windows_hint=windows_hint,
    )


def plan_chownow_daypart_probes(
    *,
    chownow_assessment: DaypartAssessment,
    pickup_capability: dict[str, Any] | None,
    reference_now: datetime,
    timezone_name: str = "America/Detroit",
    restaurant_source: dict[str, Any] | None = None,
    paired_assessments: list[DaypartAssessment] | None = None,
    initial_accepted_local: datetime | None = None,
    cached_probe_state: dict[str, Any] | None = None,
    existing_slices: dict[str, Any] | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Decide minimal ChowNow scheduled pickup windows to probe, or short-circuit."""
    now_utc = parse_utc(reference_now) or datetime.now(timezone.utc)
    paired = list(paired_assessments or [])
    all_assessments = [chownow_assessment, *paired]
    positive = [a for a in all_assessments if a.verdict == "confirmed_dayparting"]

    # 1. Fresh Tier-A paired proof of NO dayparting short-circuits redundant probes
    #    ONLY when zero positive signals exist across ChowNow and all paired providers.
    fresh_tier_a_no_dp: list[DaypartAssessment] = []
    stale_tier_a_no_dp: list[DaypartAssessment] = []
    for a in paired:
        if a.tier == "A" and a.verdict == "no_dayparting":
            obs = parse_utc(a.observed_at)
            if obs is not None and (now_utc - obs) <= timedelta(days=policy.no_dayparting_recheck_days):
                fresh_tier_a_no_dp.append(a)
            else:
                stale_tier_a_no_dp.append(a)

    if not positive and fresh_tier_a_no_dp:
        newest = max(
            (parse_utc(a.observed_at) for a in fresh_tier_a_no_dp if parse_utc(a.observed_at)),
            default=now_utc,
        )
        return {
            "action": "skip_proven_no_dayparting",
            "reason": "paired_tier_a_demonstrates_no_dayparting",
            "proof_providers": [a.provider for a in fresh_tier_a_no_dp],
            "order_ahead_available": supports_order_ahead(restaurant_source, pickup_capability)[0],
            "windows": {"runnable": [], "pruned_closed": [], "deferred_horizon": [], "covered_by_initial": []},
            "restaurant_complete_eligible": True,
            "next_recheck_at": format_utc(newest + timedelta(days=policy.no_dayparting_recheck_days)),
            "policy": policy.to_dict(),
        }

    # 2. Check order-ahead capability before planning native scheduled sweeps
    oa_ok, oa_reason = supports_order_ahead(restaurant_source, pickup_capability)
    if not oa_ok:
        recheck_days = policy.dayparting_recheck_days if positive else policy.no_dayparting_recheck_days
        return {
            "action": "skip_order_ahead_unavailable",
            "reason": oa_reason,
            "proof_providers": [],
            "order_ahead_available": False,
            "windows": {"runnable": [], "pruned_closed": [], "deferred_horizon": [], "covered_by_initial": []},
            "restaurant_complete_eligible": False,
            "next_recheck_at": format_utc(now_utc + timedelta(days=recheck_days)),
            "policy": policy.to_dict(),
        }

    resolved = resolve_chownow_windows(
        pickup_capability=pickup_capability,
        reference_now=now_utc,
        timezone_name=timezone_name,
        restaurant_source=restaurant_source,
        initial_accepted_local=initial_accepted_local,
        policy=policy,
    )

    # 3. Check fresh cached probe state (invalidated if newer positive paired evidence arrived)
    if isinstance(cached_probe_state, dict):
        last_probed = parse_utc(cached_probe_state.get("last_probed_at"))
        cached_has_dp = bool(cached_probe_state.get("has_dayparting"))
        recheck_days = policy.dayparting_recheck_days if (cached_has_dp or positive) else policy.no_dayparting_recheck_days
        probed_ids = set(cached_probe_state.get("probed_window_ids") or [])
        newly_eligible = [
            w for w in resolved["runnable"]
            if not set(w.get("covers_window_ids") or [w["window_id"]]).issubset(probed_ids)
        ]
        remaining_deferred = [d for d in resolved["deferred_horizon"] if d["window_id"] not in probed_ids]
        newer_positive = (
            any((parse_utc(a.observed_at) or now_utc) > last_probed for a in positive if last_probed is not None)
            if not cached_has_dp
            else False
        )
        if last_probed is not None and not newer_positive and (now_utc - last_probed) < timedelta(days=recheck_days):
            if not newly_eligible:
                return {
                    "action": "fresh_probe_cached",
                    "reason": "scheduled_windows_within_recheck_ttl",
                    "proof_providers": [],
                    "order_ahead_available": True,
                    "windows": {
                        "runnable": [],
                        "pruned_closed": resolved["pruned_closed"],
                        "deferred_horizon": remaining_deferred,
                        "covered_by_initial": resolved["covered_by_initial"],
                    },
                    "restaurant_complete_eligible": not remaining_deferred,
                    "next_recheck_at": format_utc(last_probed + timedelta(days=recheck_days)),
                    "policy": policy.to_dict(),
                }
            return {
                "action": "probe_deferred_horizon_windows",
                "reason": "previously_deferred_windows_now_within_horizon",
                "proof_providers": [],
                "order_ahead_available": True,
                "windows": {
                    "runnable": newly_eligible,
                    "pruned_closed": resolved["pruned_closed"],
                    "deferred_horizon": remaining_deferred,
                    "covered_by_initial": resolved["covered_by_initial"],
                },
                "restaurant_complete_eligible": not remaining_deferred,
                "next_recheck_at": format_utc(last_probed + timedelta(days=recheck_days)),
                "policy": policy.to_dict(),
            }

    # 4. Skip slices already captured fresh within slice_freshness_days
    fresh_skipped: list[str] = []
    slices_map = existing_slices if isinstance(existing_slices, dict) else {}
    runnable_filtered: list[dict[str, Any]] = []
    for win in resolved["runnable"]:
        prev = slices_map.get(win["slice_id"])
        prev_obs = parse_utc(prev.get("observed_at")) if isinstance(prev, dict) else None
        if (
            isinstance(prev, dict)
            and prev.get("complete")
            and prev.get("status") == "active"
            and not prev.get("needs_recheck")
            and prev_obs is not None
            and (now_utc - prev_obs) <= timedelta(days=policy.slice_freshness_days)
        ):
            fresh_skipped.append(win["slice_id"])
            continue
        runnable_filtered.append(win)

    recheck_days = policy.dayparting_recheck_days if positive else policy.no_dayparting_recheck_days
    if not runnable_filtered:
        return {
            "action": "initial_covers_all_open_windows",
            "reason": "all_open_windows_already_covered_or_fresh",
            "proof_providers": [],
            "order_ahead_available": True,
            "fresh_skipped_slices": fresh_skipped,
            "windows": {**resolved, "runnable": []},
            "restaurant_complete_eligible": not resolved["deferred_horizon"],
            "next_recheck_at": format_utc(now_utc + timedelta(days=recheck_days)),
            "policy": policy.to_dict(),
        }

    reason_bits: list[str] = []
    if positive:
        reason_bits.append("positive_daypart_signal:" + ",".join(sorted({a.provider for a in positive})))
    elif stale_tier_a_no_dp:
        reason_bits.append("paired_no_dayparting_proof_expired")
    else:
        reason_bits.append("schedule_driven_open_window_probe")

    return {
        "action": "probe_scheduled_windows",
        "reason": ";".join(reason_bits),
        "proof_providers": [],
        "order_ahead_available": True,
        "fresh_skipped_slices": fresh_skipped,
        "windows": {**resolved, "runnable": runnable_filtered},
        "restaurant_complete_eligible": not resolved["deferred_horizon"],
        "next_recheck_at": format_utc(now_utc + timedelta(days=recheck_days)),
        "policy": policy.to_dict(),
    }


# ---------------------------------------------------------------------------
# Slice Identity, Ledger Persistence, and Lossless ChowNow Slice Merging
# ---------------------------------------------------------------------------

def chownow_slice_identity(
    receipt: dict[str, Any],
    *,
    explicit_slice_id: str | None = None,
    explicit_kind: str | None = None,
    explicit_label: str | None = None,
) -> tuple[str, str, str, dict[str, Any] | None, datetime | None]:
    """Derive deterministic ``(slice_id, kind, label, scheduled_for, accepted_local)`` for one ChowNow receipt."""
    context = receipt.get("context") or {}
    identity = receipt.get("identity") or {}
    tz_name = str(identity.get("timezone") or "America/Detroit")
    kind_ctx = context.get("kind")

    if kind_ctx == "scheduled" and context.get("token"):
        token = str(context["token"])
        accepted = local_time(token, tz_name)
        covered = covered_canonical_windows(accepted)
        default_sid = f"window:{covered[0]}" if covered else f"window:{token}"
        default_label = (
            next((w.label for w in CANONICAL_DOORDASH_WINDOWS if w.window_id == covered[0]), None)
            if covered
            else f"Scheduled ({accepted.strftime('%a %H:%M')})"
        )
        sid = explicit_slice_id or default_sid
        skind = explicit_kind or "window"
        slabel = explicit_label or default_label
        scheduled_for = {
            "token": token,
            "accepted_at": accepted.isoformat(),
            "local_date": accepted.date().isoformat(),
            "local_start": accepted.strftime("%H:%M"),
            "weekday": WEEKDAY_NAMES[accepted.weekday()],
            "timezone": tz_name,
        }
        return (sid, skind, slabel, scheduled_for, accepted)

    obs = aware(receipt["finished_at"])
    accepted_local = obs.astimezone(ZoneInfo(tz_name))
    live_sid, live_kind, live_label = infer_live_window_slice(obs, timezone_name=tz_name)
    return (
        explicit_slice_id or live_sid,
        explicit_kind or live_kind,
        explicit_label or live_label,
        None,
        accepted_local,
    )


def _item_variant_signature(item: dict[str, Any]) -> tuple[tuple[str, str | None, int | None], ...]:
    variants = item.get("variants")
    if not isinstance(variants, list):
        return ()
    return tuple(
        (str(v.get("item_id") or ""), v.get("size"), v.get("price_cents"))
        for v in variants
        if isinstance(v, dict)
    )


def _remap_item_groups(item: dict[str, Any], group_remap: dict[str, str]) -> None:
    if not group_remap:
        return
    if isinstance(item.get("group_ids"), list):
        item["group_ids"] = [group_remap.get(gid, gid) for gid in item["group_ids"]]
    if isinstance(item.get("variants"), list):
        for variant in item["variants"]:
            if isinstance(variant, dict) and isinstance(variant.get("group_ids"), list):
                variant["group_ids"] = [group_remap.get(gid, gid) for gid in variant["group_ids"]]


def merge_chownow_slices(
    slices: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    primary_slice_id: str | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
    restaurant_complete: bool = False,
) -> dict[str, Any]:
    """Merge 1+ validated ChowNow pickup publication slices losslessly into one document.

    Invariants:
    - Modifier choices & modifier groups are deduplicated by ID when identical and
      losslessly namespaced (``<id>@<slice_id>``) if two slices ever define conflicting
      payloads for the same ID.
    - Identical items across slices collapse to one canonical record with unioned
      ``category_ids``, ``observed_slices``, and ``dayparts``.
    - Same-cycle price/name/variant differences across distinct dayparts emit a
      deterministic secondary variant ``<item_id>@<slice_id>`` with
      ``daypart_variant=True`` and ``canonical_source_item_id`` so
      ``parse_chownow_menu.py`` and ``menu_matcher.adapters.load_menu()`` load both
      daypart prices without duplicate-ID conflicts.
    - Cross-cycle (> ``same_cycle_variant_hours``) price changes prefer the fresher
      slice and record the older slice in ``daypart_coverage.price_drift_slices``.
    """
    if not slices:
        raise ValueError("Cannot merge empty ChowNow slice list")

    ordered = sorted(
        slices,
        key=lambda pair: (
            1 if (primary_slice_id and pair[0]["slice_id"] == primary_slice_id) else 0,
            pair[0].get("observed_at") or "",
            pair[0]["slice_id"],
        ),
        reverse=True,
    )
    primary_rec, primary_doc = ordered[0]
    distinct_menu_ids: list[str] = []
    for _, doc in ordered:
        mid = doc.get("menu_id")
        if isinstance(mid, str) and mid.strip() and mid.strip() not in distinct_menu_ids:
            distinct_menu_ids.append(mid.strip())

    if len(ordered) == 1:
        single = copy.deepcopy(primary_doc)
        sid = primary_rec["slice_id"]
        label = primary_rec["label"]
        for cat in single.get("categories") or []:
            if isinstance(cat, dict):
                cat["observed_slices"] = _merge_string_list(cat.get("observed_slices") or [], [sid])
                cat["dayparts"] = _merge_string_list(cat.get("dayparts") or [], [label])
        for it in single.get("items") or []:
            if isinstance(it, dict):
                it.setdefault("source_item_id", it.get("item_id"))
                it["observed_slices"] = _merge_string_list(it.get("observed_slices") or [], [sid])
                it["dayparts"] = _merge_string_list(it.get("dayparts") or [], [label])
        coverage_block = copy.deepcopy(single.get("coverage") or {})
        served_complete = bool(coverage_block.get("served_menu_complete"))
        coverage_block["restaurant_complete"] = bool(restaurant_complete and served_complete)
        single["coverage"] = coverage_block
        single["menu_ids"] = distinct_menu_ids
        single["daypart_primary_slice_id"] = sid
        single["daypart_coverage"] = _build_coverage_summary(
            [primary_rec],
            unique_item_count=len(single.get("items") or []),
            price_variants=[],
            price_drift_slices=[],
            policy=policy,
        )
        return single

    merged_choices: dict[str, dict[str, Any]] = {}
    merged_groups: dict[str, dict[str, Any]] = {}
    merged_categories: dict[str, dict[str, Any]] = {}
    merged_items: dict[str, dict[str, Any]] = {}
    canonical_meta: dict[str, tuple[dict[str, Any], str, int | None, tuple[Any, ...]]] = {}
    variant_index: dict[tuple[str, str, int | None, tuple[Any, ...]], str] = {}
    popular_ids: list[str] = []
    pending_ids: set[str] = set()
    price_variants: list[dict[str, Any]] = []
    price_drift_slices: list[str] = []

    for rec, raw_doc in ordered:
        doc = copy.deepcopy(raw_doc)
        sid = rec["slice_id"]
        label = rec["label"]

        # 1. Merge modifier choices (dedup identical, namespace conflicts)
        choice_remap: dict[str, str] = {}
        for cid, cdef in (doc.get("modifier_choices") or {}).items():
            if not isinstance(cdef, dict):
                continue
            existing = merged_choices.get(cid)
            if existing is None:
                merged_choices[cid] = cdef
            elif existing == cdef:
                continue
            else:
                new_cid = f"{cid}@{sid}"
                remapped = copy.deepcopy(cdef)
                remapped["choice_id"] = new_cid
                merged_choices[new_cid] = remapped
                choice_remap[cid] = new_cid

        # 2. Merge modifier groups (remap choices first, dedup identical, namespace conflicts)
        group_remap: dict[str, str] = {}
        for gid, gdef in (doc.get("modifier_groups") or {}).items():
            if not isinstance(gdef, dict):
                continue
            candidate = copy.deepcopy(gdef)
            if choice_remap:
                candidate["choice_ids"] = [choice_remap.get(c, c) for c in (candidate.get("choice_ids") or [])]
                candidate["default_choice_ids"] = [
                    choice_remap.get(c, c) for c in (candidate.get("default_choice_ids") or [])
                ]
            existing = merged_groups.get(gid)
            if existing is None:
                merged_groups[gid] = candidate
            elif existing == candidate:
                continue
            else:
                new_gid = f"{gid}@{sid}"
                candidate["group_id"] = new_gid
                merged_groups[new_gid] = candidate
                group_remap[gid] = new_gid

        # 3. Merge categories (preserve primary order, append new daypart categories)
        for cat in doc.get("categories") or []:
            if not isinstance(cat, dict):
                continue
            cat_id = str(cat.get("category_id") or "")
            if not cat_id:
                continue
            if cat_id not in merged_categories:
                merged_categories[cat_id] = {
                    "category_id": cat_id,
                    "name": cat.get("name") or "",
                    "item_ids": [],
                    "observed_slices": [sid],
                    "dayparts": [label],
                }
            else:
                merged_categories[cat_id]["observed_slices"] = _merge_string_list(
                    merged_categories[cat_id]["observed_slices"], [sid]
                )
                merged_categories[cat_id]["dayparts"] = _merge_string_list(
                    merged_categories[cat_id]["dayparts"], [label]
                )

        # 4. Merge items with same-cycle price-variant safety
        slice_id_map: dict[str, str] = {}
        for raw_item in doc.get("items") or []:
            if not isinstance(raw_item, dict):
                continue
            source_id = str(
                raw_item.get("canonical_source_item_id")
                or raw_item.get("source_item_id")
                or raw_item.get("item_id")
                or ""
            )
            if not source_id:
                continue
            item = copy.deepcopy(raw_item)
            _remap_item_groups(item, group_remap)
            name = str(item.get("name") or "").strip()
            price = item.get("price_cents")
            var_sig = _item_variant_signature(item)
            cat_ids = [str(c) for c in (item.get("category_ids") or []) if c]

            if source_id not in merged_items:
                item["item_id"] = source_id
                item["source_item_id"] = source_id
                item["category_ids"] = list(dict.fromkeys(cat_ids))
                item["observed_slices"] = [sid]
                item["dayparts"] = [label]
                merged_items[source_id] = item
                canonical_meta[source_id] = (rec, name, price, var_sig)
                slice_id_map[source_id] = source_id
            else:
                existing = merged_items[source_id]
                ex_rec, ex_name, ex_price, ex_var_sig = canonical_meta[source_id]
                if ex_name == name and ex_price == price and ex_var_sig == var_sig:
                    existing["category_ids"] = _merge_string_list(existing.get("category_ids") or [], cat_ids)
                    existing["observed_slices"] = _merge_string_list(existing.get("observed_slices") or [], [sid])
                    existing["dayparts"] = _merge_string_list(existing.get("dayparts") or [], [label])
                    if not existing.get("options_complete") and item.get("options_complete"):
                        existing["group_ids"] = item.get("group_ids", [])
                        if "variants" in item:
                            existing["variants"] = item["variants"]
                        existing["optionless"] = item.get("optionless", False)
                        existing["options_complete"] = True
                    slice_id_map[source_id] = source_id
                elif _is_same_cycle_variant(ex_rec, rec, policy):
                    vkey = (source_id, name, price, var_sig)
                    matched_vid = variant_index.get(vkey)
                    if matched_vid is not None:
                        existing_var = merged_items[matched_vid]
                        existing_var["category_ids"] = _merge_string_list(
                            existing_var.get("category_ids") or [], cat_ids
                        )
                        existing_var["observed_slices"] = _merge_string_list(
                            existing_var.get("observed_slices") or [], [sid]
                        )
                        existing_var["dayparts"] = _merge_string_list(
                            existing_var.get("dayparts") or [], [label]
                        )
                        slice_id_map[source_id] = matched_vid
                    else:
                        variant_id = f"{source_id}@{sid}"
                        if variant_id not in merged_items:
                            item["item_id"] = variant_id
                            item["source_item_id"] = variant_id
                            item["canonical_source_item_id"] = source_id
                            item["daypart_variant"] = True
                            item["category_ids"] = list(dict.fromkeys(cat_ids))
                            item["observed_slices"] = [sid]
                            item["dayparts"] = [label]
                            merged_items[variant_id] = item
                            variant_index[vkey] = variant_id
                            price_variants.append({
                                "source_item_id": source_id,
                                "name": name,
                                "primary_slice": ex_rec["slice_id"],
                                "primary_price_cents": ex_price,
                                "variant_id": variant_id,
                                "variant_slice": sid,
                                "variant_price_cents": price,
                            })
                        slice_id_map[source_id] = variant_id
                else:
                    price_drift_slices.append(sid)
                    existing["category_ids"] = _merge_string_list(existing.get("category_ids") or [], cat_ids)
                    existing["observed_slices"] = _merge_string_list(existing.get("observed_slices") or [], [sid])
                    existing["dayparts"] = _merge_string_list(existing.get("dayparts") or [], [label])
                    slice_id_map[source_id] = source_id

        # Populate category item_ids using resolved effective IDs (including price variants)
        for cat in doc.get("categories") or []:
            if not isinstance(cat, dict):
                continue
            cat_id = str(cat.get("category_id") or "")
            if cat_id not in merged_categories:
                continue
            target_list = merged_categories[cat_id]["item_ids"]
            for raw_iid in cat.get("item_ids") or []:
                eff = slice_id_map.get(str(raw_iid), str(raw_iid))
                if eff in merged_items and eff not in target_list:
                    target_list.append(eff)

        for pop_id in doc.get("popular_item_ids") or []:
            eff = slice_id_map.get(str(pop_id), str(pop_id))
            if eff in merged_items and eff not in popular_ids:
                popular_ids.append(eff)

        for pend_id in (doc.get("coverage") or {}).get("pending_item_ids") or []:
            if isinstance(pend_id, str) and pend_id:
                pending_ids.add(pend_id)

    # Remove pending IDs that were validated in another slice
    remaining_pending = sorted(pid for pid in pending_ids if pid not in merged_items)
    final_items = list(merged_items.values())
    final_categories = list(merged_categories.values())

    # Validate referential integrity before publishing
    for item in final_items:
        for entry in [item, *(item.get("variants") or [])]:
            for gid in entry.get("group_ids") or []:
                if gid not in merged_groups:
                    raise ChowNowError("unsupported_menu_schema", f"merged missing modifier group {gid}")
    for group in merged_groups.values():
        for cid in group.get("choice_ids") or []:
            if cid not in merged_choices:
                raise ChowNowError("unsupported_menu_schema", f"merged missing modifier choice {cid}")

    coverage_summary = _build_coverage_summary(
        [rec for rec, _ in ordered],
        unique_item_count=len(final_items),
        price_variants=price_variants,
        price_drift_slices=price_drift_slices,
        policy=policy,
    )
    served_complete = bool(final_items) and coverage_summary["all_slices_complete"] and not remaining_pending

    merged_doc = copy.deepcopy(primary_doc)
    merged_doc["menu_id"] = primary_doc.get("menu_id")
    merged_doc["menu_ids"] = distinct_menu_ids
    merged_doc["daypart_primary_slice_id"] = primary_rec["slice_id"]
    merged_doc["items"] = final_items
    merged_doc["categories"] = final_categories
    merged_doc["popular_item_ids"] = popular_ids
    merged_doc["modifier_groups"] = merged_groups
    merged_doc["modifier_choices"] = merged_choices
    merged_doc["coverage"] = {
        "eligible_count": len(final_items) + len(remaining_pending),
        "validated_count": len(final_items),
        "pending_item_ids": remaining_pending,
        "served_menu_complete": served_complete,
        "restaurant_complete": bool(restaurant_complete and served_complete),
    }
    merged_doc["daypart_coverage"] = coverage_summary
    return merged_doc


def _chownow_counts(doc: dict[str, Any]) -> tuple[int, list[str]]:
    items = doc.get("items") or []
    cats = [
        str(c.get("name") or "").strip()
        for c in (doc.get("categories") or [])
        if isinstance(c, dict) and str(c.get("name") or "").strip()
    ]
    return len(items), cats


def upsert_chownow_slice(
    output_path: str | Path,
    *,
    scope: dict[str, Any],
    slice_id: str,
    kind: str,
    label: str,
    document: dict[str, Any],
    observed_at: str | datetime,
    complete: bool,
    slices_dir: str | Path,
    scheduled_for: dict[str, Any] | None = None,
    menu_ids: list[str] | None = None,
    stage_ref: dict[str, Any] | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Atomically write an immutable ChowNow slice receipt and update ``<output>.dayparts.json``."""
    if kind not in ("menu", "window", "full_catalog", "live"):
        raise ValueError(f"Unsupported daypart slice kind: {kind!r}")
    if not isinstance(slice_id, str) or not slice_id.strip():
        raise ValueError("slice_id must be nonempty")
    obs_utc = parse_utc(observed_at)
    if obs_utc is None:
        raise ValueError("observed_at must be a valid timestamp")

    clean_scope = {
        "provider": PROVIDER,
        "restaurant_id": str(scope["restaurant_id"]).strip(),
        "order_mode": str(scope.get("order_mode") or "pickup").strip(),
    }
    lpath = ledger_path(output_path).resolve()
    sdir = Path(slices_dir).resolve()
    item_count, section_names = _chownow_counts(document)
    mids = sorted({str(m) for m in (menu_ids or ([document.get("menu_id")] if document.get("menu_id") else [])) if m})

    with capture_lock(Path(str(lpath) + ".lock")):
        ledger = read_ledger(lpath, scope=clean_scope) or new_ledger(clean_scope, policy=policy)
        ledger["policy"] = policy.to_dict()

        receipt = atomic_json(sdir / _safe_slice_filename(slice_id), document)
        record: dict[str, Any] = {
            "slice_id": slice_id,
            "kind": kind,
            "label": label or slice_id,
            "observed_at": format_utc(obs_utc),
            "scheduled_for": copy.deepcopy(scheduled_for) if scheduled_for else None,
            "menu_ids": mids,
            "complete": bool(complete),
            "item_count": item_count,
            "section_names": section_names,
            "receipt": receipt,
            "status": "active",
            "needs_recheck": False,
            "missing_from_schedule_count": 0,
        }
        if stage_ref is not None:
            record["stage"] = copy.deepcopy(stage_ref)
        ledger["slices"][slice_id] = record
        reconcile_slices(ledger, now=obs_utc, policy=policy)
        atomic_json(lpath, ledger)
        return ledger


def publish_merged_chownow_slice(
    output_path: str | Path,
    *,
    scope: dict[str, Any],
    slice_id: str,
    kind: str,
    label: str,
    document: dict[str, Any],
    observed_at: str | datetime,
    complete: bool,
    slices_dir: str | Path,
    scheduled_for: dict[str, Any] | None = None,
    menu_ids: list[str] | None = None,
    stage_ref: dict[str, Any] | None = None,
    restaurant_complete: bool = False,
    assessment: DaypartAssessment | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Upsert one ChowNow slice, merge all active slices losslessly, and atomically publish."""
    ledger = upsert_chownow_slice(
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
        stage_ref=stage_ref,
        policy=policy,
    )
    active_slices = load_active_slice_documents(ledger)
    merged = merge_chownow_slices(
        active_slices,
        primary_slice_id=slice_id,
        policy=policy,
        restaurant_complete=restaurant_complete,
    )
    if assessment is not None:
        merged["daypart_assessment"] = assessment.to_dict()
    receipt = atomic_json(output_path, merged)
    return merged, receipt, ledger


def update_probe_state_and_republish(
    output_path: str | Path,
    *,
    scope: dict[str, Any],
    primary_slice_id: str,
    probe_state: dict[str, Any],
    restaurant_complete: bool,
    assessment: DaypartAssessment,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Persist ``probe_state`` in the daypart ledger and republish the final unified menu."""
    clean_scope = {
        "provider": PROVIDER,
        "restaurant_id": str(scope["restaurant_id"]).strip(),
        "order_mode": str(scope.get("order_mode") or "pickup").strip(),
    }
    lpath = ledger_path(output_path).resolve()
    with capture_lock(Path(str(lpath) + ".lock")):
        ledger = read_ledger(lpath, scope=clean_scope)
        if ledger is None:
            raise ChowNowError("invalid_publication", "missing daypart ledger for republish")
        ledger["probe_state"] = copy.deepcopy(probe_state)
        atomic_json(lpath, ledger)
    active_slices = load_active_slice_documents(ledger)
    merged = merge_chownow_slices(
        active_slices,
        primary_slice_id=primary_slice_id,
        policy=policy,
        restaurant_complete=restaurant_complete,
    )
    merged["daypart_assessment"] = assessment.to_dict()
    receipt = atomic_json(output_path, merged)
    return merged, receipt, ledger


def verify_merged_publication(
    output_path: str | Path,
    published: dict[str, Any],
    *,
    scope: dict[str, Any],
) -> dict[str, Any]:
    """Re-verify a daypart-merged ChowNow publication against its immutable slice ledger."""
    clean_scope = {
        "provider": PROVIDER,
        "restaurant_id": str(scope["restaurant_id"]).strip(),
        "order_mode": str(scope.get("order_mode") or "pickup").strip(),
    }
    lpath = ledger_path(output_path)
    ledger = read_ledger(lpath, scope=clean_scope)
    if ledger is None:
        raise ChowNowError("invalid_publication", "missing daypart ledger")
    active_slices = load_active_slice_documents(ledger)
    if not active_slices:
        raise ChowNowError("invalid_publication", "empty active daypart slices")
    policy = RecheckPolicy.from_dict(ledger.get("policy"))
    primary_sid = published.get("daypart_primary_slice_id")
    if not isinstance(primary_sid, str) or not primary_sid:
        pub_run_id = published.get("run_id")
        for rec, doc in active_slices:
            if doc.get("run_id") == pub_run_id and doc.get("menu_id") == published.get("menu_id"):
                primary_sid = rec["slice_id"]
                break
    if not primary_sid:
        primary_sid = active_slices[0][0]["slice_id"]
    probe_state = ledger.get("probe_state") if isinstance(ledger.get("probe_state"), dict) else {}
    expected_restaurant_complete = bool(probe_state.get("restaurant_complete", False))
    rebuilt = merge_chownow_slices(
        active_slices,
        primary_slice_id=primary_sid,
        policy=policy,
        restaurant_complete=expected_restaurant_complete,
    )
    for key in ("items", "categories", "popular_item_ids", "modifier_groups", "modifier_choices", "coverage"):
        if published.get(key) != rebuilt.get(key):
            raise ChowNowError("invalid_publication", f"merged {key} mismatch")
    if published.get("daypart_coverage") != rebuilt.get("daypart_coverage"):
        raise ChowNowError("invalid_publication", "merged daypart_coverage mismatch")
    return ledger
