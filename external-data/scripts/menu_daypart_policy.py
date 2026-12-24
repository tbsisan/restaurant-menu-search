#!/usr/bin/env python3
"""Daypart discovery policy, DoorDash check times, cross-provider evidence, and recheck TTLs.

Policy overview (all numeric defaults are configurable and recorded in
``external-data/menu-scraping/scraper-policy-review.md`` as pending review):

1. DoorDash canonical probing:
   - DoorDash exposes multi-menu stores via ``menuBook.menuList`` (every ``menu_id``
     is always traversed), *and* hides timed categories inside single-menu stores
     without exposing category-level hours.
   - Default policy: every DoorDash store gets one check per time of day (6 weekday times plus
     weekend brunch) and at least one check on every weekday. Times come from the
     store's own dated pickup calendar, which reaches about 4 days ahead. The hours
     printed on the page describe a single day, so they never rule a time out.
   - Weekdays beyond the calendar are deferred to a later visit.
   - Short-circuit: Skip DoorDash canonical probing ONLY when DoorDash itself has
     a single menu, zero providers/histories report positive dayparting, and at
     least one fresh Tier-A paired provider (Uber Eats ``store.hours``, Grubhub
     ``hideUnavailableMenuItems=false``, Square category hours, or Slice
     ``daypart_rules_present``) demonstrates ``no_dayparting``.

2. Recheck policy:
   - Stores classified ``no_dayparting`` recheck every ``no_dayparting_recheck_days``
     (default 30d), or immediately if any paired provider / history shows drift.
   - Stores classified ``confirmed_dayparting`` re-probe canonical windows every
     ``dayparting_recheck_days`` (default 14d) to detect new specials or shifted
     cutoffs.
   - Individual daypart slices remain fresh for ``slice_freshness_days`` (7d),
     become stale/queued for refresh after ``slice_recheck_days`` (14d), and
     retire from the active merged menu after ``slice_expire_days`` (30d) unless
     re-confirmed (or earlier after ``authoritative_absence_retire_count`` = 2
     authoritative schedule checks omit that menu).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time as dt_time, timedelta, timezone
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl
from zoneinfo import ZoneInfo


DAYPART_NAME_RE = re.compile(
    r"\b("
    r"breakfast|brunch|lunch|dinner|happy\s*hour|late\s*night|early\s*bird|"
    r"taco\s*tuesday|monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"weekday|weekend|daily\s+special|lunch\s+special|dinner\s+special|"
    r"lunch\s+schedule|dinner\s+schedule|all\s+day\s+menu"
    r")\b",
    re.IGNORECASE,
)

SHELF_NAMES = frozenset({
    "most ordered",
    "picked for you",
    "best sellers",
    "popular items",
    "featured items",
    "featured",
})

WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
DAY_NAME_TO_INDEX = {name.lower(): idx for idx, name in enumerate(WEEKDAY_NAMES)}
DAY_ABBREV_TO_INDEX = {
    "mon": 0, "tue": 1, "tues": 1, "wed": 2, "thu": 3, "thur": 3, "thurs": 3,
    "fri": 4, "sat": 5, "sun": 6,
}

TIER_A_PROVIDERS = frozenset({"ubereats", "grubhub", "square", "slice", "owner"})
TIER_B_PROVIDERS = frozenset({"toast", "clover", "beyondmenu", "chownow", "skytab", "cashapp", "activemenus", "hungerrush"})


@dataclass(frozen=True)
class RecheckPolicy:
    """Configurable daypart discovery, slice freshness, and recheck bounds."""

    no_dayparting_recheck_days: int = 30
    dayparting_recheck_days: int = 14
    slice_freshness_days: int = 7
    slice_recheck_days: int = 14
    slice_expire_days: int = 30
    same_cycle_variant_hours: float = 48.0
    authoritative_absence_retire_count: int = 2
    doordash_horizon_days: int = 4
    ubereats_horizon_days: int = 7
    min_lead_minutes: int = 30

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "RecheckPolicy":
        if not isinstance(raw, dict):
            return cls()
        known = {k: v for k, v in raw.items() if k in cls.__dataclass_fields__}
        return cls(**known)


DEFAULT_POLICY = RecheckPolicy()


@dataclass(frozen=True)
class CanonicalWindowSpec:
    """One canonical local-time probe window for DoorDash daypart discovery."""

    window_id: str
    label: str
    weekdays: tuple[int, ...]  # 0=Mon .. 6=Sun
    start_minute: int          # local minutes since midnight (e.g. 510 = 08:30)
    duration_minutes: int = 20
    fallback_start_minute: int | None = None  # e.g., evening fallback for Tue special if closed at lunch
    optional_hours_gated: bool = True         # prune if clearly outside known store open hours


# 8 canonical windows: 6 daily time-of-day anchors + Tuesday special + Weekend brunch.
# Auto-pruned to store operating hours so typical 11am-9pm stores only run 4-5 cheap Flight checks.
CANONICAL_DOORDASH_WINDOWS: tuple[CanonicalWindowSpec, ...] = (
    CanonicalWindowSpec("weekday_early_breakfast", "Weekday Early Breakfast (08:30)", (0, 1, 2, 3, 4), 8 * 60 + 30),
    CanonicalWindowSpec("weekday_late_breakfast", "Weekday Late Breakfast (10:30)", (0, 1, 2, 3, 4), 10 * 60 + 30),
    CanonicalWindowSpec("weekday_lunch", "Weekday Lunch (12:45)", (0, 1, 2, 3, 4), 12 * 60 + 45),
    CanonicalWindowSpec("weekday_afternoon", "Weekday Afternoon / Happy Hour (15:45)", (0, 1, 2, 3, 4), 15 * 60 + 45),
    CanonicalWindowSpec("weekday_dinner", "Weekday Dinner (18:30)", (0, 1, 2, 3, 4), 18 * 60 + 30),
    CanonicalWindowSpec("weekday_late_night", "Weekday Late Night (21:30)", (0, 1, 2, 3, 4), 21 * 60 + 30),
    CanonicalWindowSpec(
        "tuesday_special",
        "Tuesday Special (12:45 / 17:30)",
        (1,),
        12 * 60 + 45,
        fallback_start_minute=17 * 60 + 30,
    ),
    CanonicalWindowSpec("weekend_brunch", "Weekend Brunch (Sat/Sun 11:30)", (5, 6), 11 * 60 + 30),
)

# DoorDash: each time of day once, then every weekday once, so a one-day special is seen too.
DOORDASH_CHECKS: tuple[CanonicalWindowSpec, ...] = (
    *(w for w in CANONICAL_DOORDASH_WINDOWS if w.window_id != "tuesday_special"),
    *(
        CanonicalWindowSpec(f"{day.lower()}_special", f"{day} (12:45 or nearest)", (i,), 12 * 60 + 45)
        for i, day in enumerate(WEEKDAY_NAMES)
    ),
)
# A time-of-day check may use a pickup slot starting this close to its target.
DOORDASH_SLOT_TOLERANCE_MINUTES = 20
# Pickup slots before this hour finish the previous evening, so they say nothing about their own date.
DOORDASH_DAY_STARTS_HOUR = 5


@dataclass
class DaypartAssessment:
    """Structured dayparting evidence from one provider for one restaurant."""

    provider: str
    verdict: str  # "confirmed_dayparting" | "no_dayparting" | "unknown"
    tier: str     # "A" (authoritative schedule/full-catalog proof) | "B" (supporting/positive-only)
    observed_at: str | None = None
    reasons: list[str] = field(default_factory=list)
    menu_names: list[str] = field(default_factory=list)
    daypart_categories: list[str] = field(default_factory=list)
    windows_hint: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_utc(value: str | datetime | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def format_doordash_utc(dt: datetime) -> str:
    """DoorDash's exact ISO-8601 millisecond UTC query format (e.g. 2026-12-21T23:00:00.000Z)."""
    utc = dt.astimezone(timezone.utc).replace(microsecond=0)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def is_daypart_label(label: str | None) -> bool:
    if not isinstance(label, str) or not label.strip():
        return False
    norm = " ".join(label.strip().lower().split())
    if norm in SHELF_NAMES:
        return False
    return bool(DAYPART_NAME_RE.search(norm))


def parse_time_to_minutes(text: str) -> int | None:
    """Parse '10:30 AM', '8:25 PM', '14:00', or '12:00 PM' into minutes since midnight."""
    m = re.match(r"^\s*(\d{1,2})(?::(\d{2}))?\s*(AM|PM)?\s*$", text or "", re.IGNORECASE)
    if not m:
        return None
    hour = int(m.group(1))
    minute = int(m.group(2) or 0)
    ampm = (m.group(3) or "").upper()
    if minute < 0 or minute >= 60:
        return None
    if ampm:
        if hour < 1 or hour > 12:
            return None
        if ampm == "AM":
            hour = 0 if hour == 12 else hour
        else:
            hour = 12 if hour == 12 else hour + 12
    elif hour < 0 or hour > 24:
        return None
    return hour * 60 + minute


def parse_open_hours_span(display_hours: str | None) -> tuple[int, int] | None:
    """Parse a DoorDash displayOpenHours string like '10:00 AM - 8:25 PM' into (start_min, end_min)."""
    if not isinstance(display_hours, str) or not display_hours.strip():
        return None
    m = re.search(
        r"(\d{1,2}(?::\d{2})?\s*(?:AM|PM))\s*[-–—]\s*(\d{1,2}(?::\d{2})?\s*(?:AM|PM))",
        display_hours,
        re.IGNORECASE,
    )
    if not m:
        return None
    start = parse_time_to_minutes(m.group(1))
    end = parse_time_to_minutes(m.group(2))
    if start is None or end is None:
        return None
    if end <= start:
        # Overnight closing (e.g., 11:00 AM - 2:00 AM)
        end += 24 * 60
    return (start, end)


def _minute_in_span(minute: int, span: tuple[int, int] | None) -> bool:
    if span is None:
        return True
    start, end = span
    if start <= minute <= end - 20:
        return True
    if end > 24 * 60 and start <= minute + 24 * 60 <= end - 20:
        return True
    return False


def build_doordash_scheduled_url(base_url: str, min_utc: datetime, max_utc: datetime) -> str:
    """Attach DoorDash's verified pickup + scheduled_min/max_time_utc query parameters."""
    parsed = urlsplit(base_url)
    params = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k not in ("scheduled_min_time_utc", "scheduled_max_time_utc", "pickup")
    ]
    params.append(("pickup", "true"))
    params.append(("scheduled_min_time_utc", format_doordash_utc(min_utc)))
    params.append(("scheduled_max_time_utc", format_doordash_utc(max_utc)))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(params), ""))


def build_ubereats_scheduled_url(base_url: str, local_date: str, start_min: int, end_min: int, *, mode: str = "pickup") -> str:
    """Attach Uber Eats' verified ?diningMode=PICKUP&d=YYYY-MM-DD&st=<min>&et=<min>&ps=1 params."""
    parsed = urlsplit(base_url)
    params = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k not in ("diningMode", "d", "st", "et", "ps")
    ]
    params.extend([
        ("diningMode", mode.upper()),
        ("d", local_date),
        ("st", str(int(start_min))),
        ("et", str(int(end_min))),
        ("ps", "1"),
    ])
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(params), ""))


def _parse_day_range(day_range: str) -> list[int]:
    """Expand 'Tuesday - Saturday', 'Monday', 'Sunday', 'Daily', 'Every day' into weekday indices."""
    text = (day_range or "").strip()
    if not text:
        return []
    low = text.lower()
    if low in ("daily", "every day", "everyday", "all week"):
        return list(range(7))
    parts = re.split(r"\s*[-–—]\s*", low)
    if len(parts) == 1:
        key = parts[0].strip()
        idx = DAY_NAME_TO_INDEX.get(key)
        if idx is None:
            idx = DAY_ABBREV_TO_INDEX.get(key[:3])
        return [idx] if idx is not None else []
    if len(parts) == 2:
        s_key, e_key = parts[0].strip(), parts[1].strip()
        start = DAY_NAME_TO_INDEX.get(s_key, DAY_ABBREV_TO_INDEX.get(s_key[:3]))
        end = DAY_NAME_TO_INDEX.get(e_key, DAY_ABBREV_TO_INDEX.get(e_key[:3]))
        if start is None or end is None:
            return []
        days = []
        cur = start
        for _ in range(7):
            days.append(cur)
            if cur == end:
                break
            cur = (cur + 1) % 7
        return days
    return []


def ubereats_missing_menu_windows(
    hours: list[dict[str, Any]] | None,
    active_menu_titles: set[str] | list[str],
    *,
    reference_now: datetime,
    timezone_name: str = "America/Detroit",
    horizon_days: int = 7,
) -> list[dict[str, Any]]:
    """Compute minimal upcoming (date, st, et) slots needed to unlock UE menus missing from active sections."""
    if not isinstance(hours, list):
        return []
    active_norm = {" ".join(str(t).lower().split()) for t in active_menu_titles if t}
    # Map normalized menu title -> list of (weekday_idx, start_min, end_min, raw_title)
    by_menu: dict[str, list[tuple[int, int, int, str]]] = {}
    for entry in hours:
        if not isinstance(entry, dict):
            continue
        days = _parse_day_range(str(entry.get("dayRange") or ""))
        for sh in entry.get("sectionHours") or []:
            if not isinstance(sh, dict):
                continue
            title = str(sh.get("sectionTitle") or "").strip()
            st = sh.get("startTime")
            et = sh.get("endTime")
            if not title or not isinstance(st, int) or not isinstance(et, int) or et <= st:
                continue
            norm = " ".join(title.lower().split())
            if norm in active_norm:
                continue
            for wd in days:
                by_menu.setdefault(norm, []).append((wd, st, et, title))

    if not by_menu:
        return []

    tz = ZoneInfo(timezone_name)
    now_local = reference_now.astimezone(tz)
    min_start_dt = now_local + timedelta(minutes=45)
    plan: list[dict[str, Any]] = []
    for norm, slots in sorted(by_menu.items()):
        chosen = None
        for offset in range(0, horizon_days + 1):
            candidate_date: date = (now_local + timedelta(days=offset)).date()
            wd = candidate_date.weekday()
            matching = [s for s in slots if s[0] == wd]
            if not matching:
                continue
            _, st, et, raw_title = matching[0]
            # Pick a 30-min slot comfortably inside [st, et] (e.g. midpoint or st+30)
            target_st = min(st + 30, max(st, (st + et) // 2 - 15))
            # Round to 15-min boundary matching UE's picker
            target_st = (target_st // 15) * 15
            if target_st < st:
                target_st = st
            target_et = min(et, target_st + 30)
            if target_et <= target_st:
                target_et = target_st + 30
            slot_dt = datetime.combine(candidate_date, dt_time(target_st // 60, target_st % 60), tzinfo=tz)
            if slot_dt < min_start_dt:
                continue
            chosen = {
                "menu_title": raw_title,
                "date": candidate_date.isoformat(),
                "weekday": WEEKDAY_NAMES[wd],
                "start_min": target_st,
                "end_min": target_et,
                "window_start_min": st,
                "window_end_min": et,
                "timezone": timezone_name,
            }
            break
        if chosen is not None:
            plan.append(chosen)
    return plan


def is_ubereats_within_hours(
    hours: list[dict[str, Any]] | None,
    *,
    reference_now: datetime,
    timezone_name: str = "America/Detroit",
) -> bool | None:
    """Return True if reference_now falls inside any span in UE store.hours, False if outside, None if unparseable."""
    if not isinstance(hours, list) or not hours:
        return None
    tz = ZoneInfo(timezone_name)
    now_local = reference_now.astimezone(tz)
    today_wd = now_local.weekday()
    yesterday_wd = (today_wd - 1) % 7
    minute = now_local.hour * 60 + now_local.minute
    saw_valid_span = False
    for entry in hours:
        if not isinstance(entry, dict):
            continue
        days = _parse_day_range(str(entry.get("dayRange") or ""))
        if not days:
            continue
        for sh in entry.get("sectionHours") or []:
            if not isinstance(sh, dict):
                continue
            st = sh.get("startTime")
            et = sh.get("endTime")
            if not isinstance(st, int) or not isinstance(et, int) or et <= st:
                continue
            saw_valid_span = True
            if today_wd in days and st <= minute < et:
                return True
            if yesterday_wd in days and et > 1440 and minute < (et - 1440):
                return True
    return False if saw_valid_span else None


def ubereats_next_open_window(
    hours: list[dict[str, Any]] | None,
    *,
    reference_now: datetime,
    timezone_name: str = "America/Detroit",
    horizon_days: int = 7,
    min_lead_minutes: int = 45,
) -> dict[str, Any] | None:
    """Return the earliest upcoming 30-min scheduled slot across all menus in UE store.hours."""
    if not isinstance(hours, list) or not hours:
        return None
    by_weekday: dict[int, list[tuple[int, int, str]]] = {}
    for entry in hours:
        if not isinstance(entry, dict):
            continue
        days = _parse_day_range(str(entry.get("dayRange") or ""))
        for sh in entry.get("sectionHours") or []:
            if not isinstance(sh, dict):
                continue
            title = str(sh.get("sectionTitle") or "").strip() or "Menu"
            st = sh.get("startTime")
            et = sh.get("endTime")
            if not isinstance(st, int) or not isinstance(et, int) or et <= st:
                continue
            for wd in days:
                by_weekday.setdefault(wd, []).append((st, et, title))
    if not by_weekday:
        return None

    tz = ZoneInfo(timezone_name)
    now_local = reference_now.astimezone(tz)
    min_start_dt = now_local + timedelta(minutes=min_lead_minutes)
    for offset in range(0, horizon_days + 1):
        cand_date: date = (now_local + timedelta(days=offset)).date()
        wd = cand_date.weekday()
        spans = sorted(by_weekday.get(wd) or (), key=lambda row: (row[0], row[1], row[2]))
        for st, et, title in spans:
            clamped_et = min(et, 24 * 60)
            if clamped_et <= st:
                continue
            target_st = min(st + 30, max(st, (st + clamped_et) // 2 - 15))
            target_st = (target_st // 15) * 15
            if target_st < st:
                target_st = st
            slot_dt = datetime.combine(cand_date, dt_time(target_st // 60, target_st % 60), tzinfo=tz)
            if slot_dt < min_start_dt and offset == 0:
                lead_min = min_start_dt.hour * 60 + min_start_dt.minute
                ceiled = ((lead_min + 14) // 15) * 15
                if min_start_dt.date() == cand_date and st <= ceiled and ceiled + 30 <= clamped_et:
                    target_st = ceiled
                    slot_dt = datetime.combine(cand_date, dt_time(target_st // 60, target_st % 60), tzinfo=tz)
            if slot_dt < min_start_dt:
                continue
            target_et = min(clamped_et, target_st + 30)
            if target_et <= target_st:
                target_et = min(24 * 60, target_st + 30)
            if target_et <= target_st:
                continue
            return {
                "menu_title": title,
                "date": cand_date.isoformat(),
                "weekday": WEEKDAY_NAMES[wd],
                "start_min": target_st,
                "end_min": target_et,
                "window_start_min": st,
                "window_end_min": et,
                "timezone": timezone_name,
            }
    return None


# ---------------------------------------------------------------------------
# Cross-provider Daypart Evidence Assessors
# ---------------------------------------------------------------------------

def _history_non_shelf_drift(history: dict[str, Any] | None) -> list[str]:
    """Return sorted non-shelf category names that appeared in some snapshots and vanished in others."""
    if not isinstance(history, dict):
        return []
    invs = history.get("inventories")
    if not isinstance(invs, dict) or len(invs) < 2:
        return []
    cat_sets: list[set[str]] = []
    for inv in invs.values():
        if not isinstance(inv, dict):
            continue
        cats = inv.get("categories")
        if isinstance(cats, dict):
            names = {
                str(v).strip()
                for v in cats.values()
                if isinstance(v, str) and v.strip() and " ".join(v.lower().split()) not in SHELF_NAMES
            }
        else:
            names = set()
        if names:
            cat_sets.append(names)
    if len(cat_sets) < 2:
        return []
    union = set().union(*cat_sets)
    inter = set.intersection(*cat_sets)
    return sorted(union - inter)


def assess_ubereats_dayparting(
    *,
    store_data: dict[str, Any] | None = None,
    menu_doc: dict[str, Any] | None = None,
    history: dict[str, Any] | None = None,
    observed_at: str | None = None,
) -> DaypartAssessment:
    """Tier-A assessor using Uber Eats' authoritative weekly ``store.hours`` schedule."""
    reasons: list[str] = []
    menu_names: list[str] = []
    daypart_cats: list[str] = []
    windows_hint: list[dict[str, Any]] = []

    hours = (store_data or {}).get("hours")
    if isinstance(hours, list) and hours:
        seen_titles: set[str] = set()
        per_day_spans: dict[str, list[tuple[int, int]]] = {}
        for day_entry in hours:
            if not isinstance(day_entry, dict):
                continue
            day_range = str(day_entry.get("dayRange") or "")
            for sh in day_entry.get("sectionHours") or []:
                if not isinstance(sh, dict):
                    continue
                title = str(sh.get("sectionTitle") or "").strip()
                st, et = sh.get("startTime"), sh.get("endTime")
                if title:
                    seen_titles.add(title)
                    if isinstance(st, int) and isinstance(et, int):
                        per_day_spans.setdefault(title, []).append((st, et))
                        windows_hint.append({
                            "day_range": day_range,
                            "menu_title": title,
                            "start_min": st,
                            "end_min": et,
                        })
        menu_names = sorted(seen_titles)
        if len(menu_names) > 1:
            reasons.append(f"ubereats_multiple_scheduled_menus:{len(menu_names)}")

    sections = []
    if isinstance(menu_doc, dict):
        sections = (menu_doc.get("menu") or {}).get("sections") or []
        observed_at = observed_at or menu_doc.get("captured_at")
    elif isinstance(store_data, dict):
        sections = store_data.get("sections") or []

    for sec in sections:
        if not isinstance(sec, dict):
            continue
        name = str(sec.get("name") or sec.get("title") or "").strip()
        if is_daypart_label(name) and name not in daypart_cats:
            daypart_cats.append(name)

    drift = _history_non_shelf_drift(history)
    daypart_drift = [c for c in drift if is_daypart_label(c)]
    if daypart_drift:
        reasons.append(f"ubereats_history_daypart_drift:{','.join(daypart_drift[:5])}")

    if daypart_cats:
        reasons.append(f"ubereats_daypart_section_names:{','.join(daypart_cats[:5])}")

    if reasons:
        return DaypartAssessment(
            provider="ubereats",
            verdict="confirmed_dayparting",
            tier="A",
            observed_at=observed_at,
            reasons=reasons,
            menu_names=menu_names,
            daypart_categories=sorted(set(daypart_cats + daypart_drift)),
            windows_hint=windows_hint,
        )

    if isinstance(hours, list) and hours and len(menu_names) == 1:
        return DaypartAssessment(
            provider="ubereats",
            verdict="no_dayparting",
            tier="A",
            observed_at=observed_at,
            reasons=["ubereats_single_menu_in_weekly_hours"],
            menu_names=menu_names,
            windows_hint=windows_hint,
        )

    return DaypartAssessment(
        provider="ubereats",
        verdict="unknown",
        tier="A",
        observed_at=observed_at,
        reasons=["ubereats_weekly_hours_unavailable"],
        menu_names=menu_names,
    )


def assess_grubhub_dayparting(
    *,
    full_catalog_categories: list[dict[str, Any]] | None = None,
    menu_doc: dict[str, Any] | None = None,
    history: dict[str, Any] | None = None,
    observed_at: str | None = None,
    store_open_during_check: bool = True,
) -> DaypartAssessment:
    """Tier-A when ``hideUnavailableMenuItems=false`` categories were inspected; Tier-B otherwise."""
    reasons: list[str] = []
    daypart_cats: list[str] = []
    tier = "A" if full_catalog_categories is not None else "B"

    if isinstance(menu_doc, dict):
        observed_at = observed_at or menu_doc.get("captured_at")

    if full_catalog_categories is not None:
        unavail = [
            str(c.get("name") or "").strip()
            for c in full_catalog_categories
            if isinstance(c, dict) and c.get("available") is False
        ]
        if unavail and store_open_during_check:
            reasons.append(f"grubhub_unavailable_categories_when_open:{len(unavail)}")
        for c in full_catalog_categories:
            if not isinstance(c, dict):
                continue
            name = str(c.get("name") or "").strip()
            if is_daypart_label(name) and name not in daypart_cats:
                daypart_cats.append(name)

    if isinstance(menu_doc, dict):
        for sec in (menu_doc.get("menu") or {}).get("sections") or []:
            if not isinstance(sec, dict):
                continue
            name = str(sec.get("name") or "").strip()
            if is_daypart_label(name) and name not in daypart_cats:
                daypart_cats.append(name)

    drift = _history_non_shelf_drift(history)
    daypart_drift = [c for c in drift if is_daypart_label(c)]
    if daypart_drift:
        reasons.append(f"grubhub_history_daypart_drift:{','.join(daypart_drift[:5])}")
    if daypart_cats:
        reasons.append(f"grubhub_daypart_category_names:{','.join(daypart_cats[:5])}")

    if reasons:
        return DaypartAssessment(
            provider="grubhub",
            verdict="confirmed_dayparting",
            tier=tier,
            observed_at=observed_at,
            reasons=reasons,
            daypart_categories=sorted(set(daypart_cats + daypart_drift)),
        )

    if full_catalog_categories is not None and store_open_during_check and len(full_catalog_categories) > 0:
        return DaypartAssessment(
            provider="grubhub",
            verdict="no_dayparting",
            tier="A",
            observed_at=observed_at,
            reasons=["grubhub_hide_unavailable_false_all_available_no_daypart_names"],
        )

    return DaypartAssessment(
        provider="grubhub",
        verdict="unknown",
        tier=tier,
        observed_at=observed_at,
        reasons=["grubhub_full_catalog_not_checked"],
    )


def assess_square_dayparting(menu_doc: dict[str, Any] | None, *, observed_at: str | None = None) -> DaypartAssessment:
    """Tier-A assessor using Square category-level weekly pickup availability rules."""
    if not isinstance(menu_doc, dict):
        return DaypartAssessment("square", "unknown", "A", observed_at=observed_at, reasons=["missing_square_doc"])
    observed_at = observed_at or menu_doc.get("captured_at") or (menu_doc.get("capture") or {}).get("captured_at")
    sections = menu_doc.get("sections") or menu_doc.get("categories") or []
    if not isinstance(sections, list) or not sections:
        return DaypartAssessment("square", "unknown", "A", observed_at=observed_at, reasons=["no_square_sections"])

    hour_signatures: set[str] = set()
    daypart_cats: list[str] = []
    saw_hours = False
    for sec in sections:
        if not isinstance(sec, dict):
            continue
        name = str(sec.get("name") or sec.get("section") or "").strip()
        if is_daypart_label(name):
            daypart_cats.append(name)
        avail = sec.get("availability") or sec.get("hours")
        if avail is not None:
            saw_hours = True
            hour_signatures.add(json.dumps(avail, sort_keys=True, separators=(",", ":")))

    reasons: list[str] = []
    if len(hour_signatures) > 1:
        reasons.append(f"square_distinct_category_schedules:{len(hour_signatures)}")
    if daypart_cats:
        reasons.append(f"square_daypart_category_names:{','.join(daypart_cats[:5])}")
    if reasons:
        return DaypartAssessment("square", "confirmed_dayparting", "A", observed_at=observed_at, reasons=reasons, daypart_categories=sorted(set(daypart_cats)))
    if saw_hours:
        return DaypartAssessment("square", "no_dayparting", "A", observed_at=observed_at, reasons=["square_uniform_category_availability"])
    return DaypartAssessment("square", "unknown", "A", observed_at=observed_at, reasons=["square_category_hours_absent"])


def assess_slice_dayparting(menu_doc: dict[str, Any] | None, *, observed_at: str | None = None) -> DaypartAssessment:
    """Tier-A assessor using Slice's explicit ``inventory.daypart_rules_present`` flag."""
    if not isinstance(menu_doc, dict):
        return DaypartAssessment("slice", "unknown", "A", observed_at=observed_at, reasons=["missing_slice_doc"])
    observed_at = observed_at or menu_doc.get("captured_at")
    inv = menu_doc.get("inventory") or {}
    sections = menu_doc.get("sections") or []
    daypart_cats = [
        str(s.get("section") or s.get("name") or "").strip()
        for s in sections
        if isinstance(s, dict) and is_daypart_label(s.get("section") or s.get("name"))
    ]
    reasons: list[str] = []
    if inv.get("daypart_rules_present") is True:
        reasons.append("slice_daypart_rules_present")
    if daypart_cats:
        reasons.append(f"slice_daypart_section_names:{','.join(daypart_cats[:5])}")
    if reasons:
        return DaypartAssessment("slice", "confirmed_dayparting", "A", observed_at=observed_at, reasons=reasons, daypart_categories=sorted(set(daypart_cats)))
    if inv.get("daypart_rules_present") is False:
        return DaypartAssessment("slice", "no_dayparting", "A", observed_at=observed_at, reasons=["slice_no_daypart_rules"])
    return DaypartAssessment("slice", "unknown", "A", observed_at=observed_at, reasons=["slice_daypart_flag_absent"])


# A clock limit in a section's own text: "until 3 p.m.", "11am-3pm", "after 3 p.m.".
SECTION_TIME_NOTE_RE = re.compile(
    r"\b(?:until|till?|before|after|from)\s+\d{1,2}(?::\d\d)?\s*[ap]\.?m\b"
    r"|\b\d{1,2}(?::\d\d)?\s*(?:[ap]\.?m\.?)?\s*(?:-|\u2013|to|until|till?)\s*\d{1,2}(?::\d\d)?\s*[ap]\.?m\b",
    re.IGNORECASE)


def assess_owner_dayparting(
    menu_doc: dict[str, Any] | None, *, history: dict[str, Any] | None = None, observed_at: str | None = None,
) -> DaypartAssessment:
    """Tier-A assessor using Owner's weekly category hours.

    Owner serves the full menu, including sections closed at the moment, in one document.
    A category with ``open: true`` and no hours follows the menu's own hours. Some stores
    leave the menu's hours blank and repeat them on every category instead, so a day without
    menu hours is compared with the schedule most categories share.
    """
    if not isinstance(menu_doc, dict):
        return DaypartAssessment("owner", "unknown", "A", observed_at=observed_at, reasons=["missing_owner_doc"])
    observed_at = observed_at or (menu_doc.get("receipt") or {}).get("acquired_at")
    menu_hours = menu_doc.get("declared_hours") or {}
    categories = [c for c in (menu_doc.get("categories") or []) if isinstance(c, dict)]
    restricted: list[str] = []
    windows: list[dict[str, Any]] = []
    usual: dict[str, Any] = {}
    for day, whole in menu_hours.items():
        usual[day] = (whole or {}).get("hours") or []
        if not usual[day]:
            spans = [(c.get("declared_hours") or {}).get(day) for c in categories]
            spans = [json.dumps(s["hours"]) for s in spans if isinstance(s, dict) and s.get("open") and s.get("hours")]
            if spans:
                usual[day] = json.loads(max(spans, key=spans.count))
    for category in categories:
        name = str(category.get("name") or "").strip()
        limited = False
        for day, rule in (category.get("declared_hours") or {}).items():
            whole = menu_hours.get(day) or {}
            if not whole.get("open") or not isinstance(rule, dict):
                continue
            spans = rule.get("hours") or []
            if not rule.get("open") or (spans and spans != usual[day]):
                limited = True
                windows.append({"category": name, "day": day, "open": bool(rule.get("open")), "hours": spans})
        if limited:
            restricted.append(name)
    # Declared hours outrank names: an all-day "Dinner" section is just dinner plates.
    named = [str(c.get("name")).strip() for c in categories
             if is_daypart_label(c.get("name")) and not (menu_hours and c.get("declared_hours"))]
    # Stores can state the limit only in the section's note, while the site leaves it orderable all
    # day: Angelina's "Lunches Served Tuesday thru Friday until 3 p.m. Add $1.00 after 3 p.m."
    noted = []
    for category in categories:
        note = " ".join(str(category.get("description") or "").split())
        if SECTION_TIME_NOTE_RE.search(note):
            noted.append(str(category.get("name") or "").strip())
            windows.append({"category": noted[-1], "note": note})
    drift = _history_non_shelf_drift(history)
    # Items in the page data but on no visible section, e.g. Angelina's "Burritos After Lunch".
    timed = [i["name"] for i in menu_doc.get("unlisted_items") or [] if is_daypart_label(i.get("name"))]
    reasons: list[str] = []
    if restricted:
        reasons.append(f"owner_restricted_category_hours:{len(restricted)}")
    if noted:
        reasons.append(f"owner_section_time_note:{','.join(noted[:5])}")
    if named:
        reasons.append(f"owner_daypart_category_names:{','.join(named[:5])}")
    if drift:
        reasons.append(f"owner_history_category_drift:{','.join(drift[:5])}")
    if reasons:
        return DaypartAssessment("owner", "confirmed_dayparting", "A", observed_at=observed_at, reasons=reasons,
                                 daypart_categories=sorted(set(restricted + noted + named + drift)), windows_hint=windows)
    if timed:
        return DaypartAssessment("owner", "unknown", "A", observed_at=observed_at,
                                 reasons=[f"owner_unlisted_daypart_items:{len(timed)}"])
    if categories and menu_hours and all(c.get("declared_hours") for c in categories):
        return DaypartAssessment("owner", "no_dayparting", "A", observed_at=observed_at,
                                 reasons=["owner_categories_follow_menu_hours"])
    return DaypartAssessment("owner", "unknown", "A", observed_at=observed_at, reasons=["owner_category_hours_absent"])


def assess_generic_pos_dayparting(
    provider: str,
    *,
    section_names: list[str] | None = None,
    history: dict[str, Any] | None = None,
    observed_at: str | None = None,
    timed_menus: list[str] | None = None,
) -> DaypartAssessment:
    """Tier-B supporting assessor (Toast/Clover/BeyondMenu): signals positive dayparting only.

    ``timed_menus`` names menus a provider was seen offering only at some times.
    """
    daypart_cats = sorted({
        str(n).strip() for n in (section_names or []) if isinstance(n, str) and is_daypart_label(n)
    })
    drift = [c for c in _history_non_shelf_drift(history) if is_daypart_label(c)]
    reasons: list[str] = []
    if daypart_cats:
        reasons.append(f"{provider}_daypart_section_names:{','.join(daypart_cats[:5])}")
    if drift:
        reasons.append(f"{provider}_history_daypart_drift:{','.join(drift[:5])}")
    if timed_menus:
        reasons.append(f"{provider}_timed_menus:{','.join(timed_menus[:5])}")
    if reasons:
        return DaypartAssessment(
            provider=provider,
            verdict="confirmed_dayparting",
            tier="B",
            observed_at=observed_at,
            reasons=reasons,
            daypart_categories=sorted(set(daypart_cats + drift)),
        )
    return DaypartAssessment(
        provider=provider,
        verdict="unknown",
        tier="B",
        observed_at=observed_at,
        reasons=[f"{provider}_no_positive_daypart_signal"],
    )


def assess_doordash_dayparting(
    *,
    menu_list: list[dict[str, Any]] | None = None,
    section_names: list[str] | None = None,
    history: dict[str, Any] | None = None,
    observed_at: str | None = None,
) -> DaypartAssessment:
    """Assess DoorDash's own menuList, section names, and discovery-history drift."""
    reasons: list[str] = []
    menu_names = [
        str(m.get("name") or m.get("id") or "").strip()
        for m in (menu_list or [])
        if isinstance(m, dict) and (m.get("name") or m.get("id"))
    ]
    if isinstance(menu_list, list) and len(menu_list) > 1:
        reasons.append(f"doordash_multiple_menus_in_menuList:{len(menu_list)}")
    daypart_cats = sorted({
        str(n).strip() for n in (section_names or []) if isinstance(n, str) and is_daypart_label(n)
    })
    if daypart_cats:
        reasons.append(f"doordash_daypart_section_names:{','.join(daypart_cats[:5])}")
    drift = [c for c in _history_non_shelf_drift(history) if is_daypart_label(c)]
    if drift:
        reasons.append(f"doordash_history_daypart_drift:{','.join(drift[:5])}")

    if reasons:
        return DaypartAssessment(
            provider="doordash",
            verdict="confirmed_dayparting",
            tier="B",
            observed_at=observed_at,
            reasons=reasons,
            menu_names=menu_names,
            daypart_categories=sorted(set(daypart_cats + drift)),
        )
    return DaypartAssessment(
        provider="doordash",
        verdict="unknown",
        tier="B",
        observed_at=observed_at,
        reasons=["doordash_single_menu_no_known_category_hours"],
        menu_names=menu_names,
    )


# ---------------------------------------------------------------------------
# DoorDash Check Planner + Recheck
# ---------------------------------------------------------------------------

def resolve_canonical_doordash_windows(
    *,
    base_url: str,
    reference_now: datetime,
    timezone_name: str = "America/Detroit",
    pickup_calendar: dict[date, list[tuple[datetime, datetime]]] | None = None,
    already_checked: set[str] | frozenset[str] = frozenset(),
    windows: tuple[CanonicalWindowSpec, ...] = DOORDASH_CHECKS,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Choose DoorDash check times from the store's dated pickup calendar.

    ``pickup_calendar`` maps each local date to the pickup slots offered that day.
    Without it every time is still tried, because opening hours are then unknown.
    """
    tz = ZoneInfo(timezone_name)
    now_local = reference_now.astimezone(tz)
    earliest = now_local + timedelta(minutes=policy.min_lead_minutes)
    today = now_local.date()
    days = [today + timedelta(days=i) for i in range(policy.doordash_horizon_days + 1)]
    if pickup_calendar is not None:
        by_day = {
            day: [x for x in slots if x[0].astimezone(tz).hour >= DOORDASH_DAY_STARTS_HOUR]
            for day, slots in pickup_calendar.items()
        }
        pickup_calendar = {day: slots for day, slots in by_day.items() if slots}
        days += [d for d in sorted(pickup_calendar) if d > days[-1]]

    def find_slot(day: date, minute: int, tolerance: int | None) -> tuple[datetime, datetime] | None:
        target = datetime.combine(day, dt_time(minute // 60, minute % 60), tzinfo=tz)
        if pickup_calendar is None:
            return (target, target + timedelta(minutes=20)) if target >= earliest else None
        open_slots = [x for x in pickup_calendar.get(day, []) if x[0] >= earliest]
        inside = [x for x in open_slots if x[0] <= target < x[1]]
        if inside:
            return inside[0]
        best = min(open_slots, key=lambda x: abs(x[0] - target), default=None)
        if best and (tolerance is None or abs(best[0] - target) <= timedelta(minutes=tolerance)):
            return best
        return None

    runnable: list[dict[str, Any]] = []
    pruned_closed: list[dict[str, Any]] = []
    deferred_horizon: list[dict[str, Any]] = []
    checks_on: dict[date, list[dict[str, Any]]] = {}

    for spec in windows:
        if spec.window_id in already_checked:
            continue
        one_day = len(spec.weekdays) == 1
        matching = [d for d in days if d.weekday() in spec.weekdays]
        if one_day and any(d in checks_on for d in matching):
            # A time-of-day check already visits this weekday.
            checks_on[next(d for d in matching if d in checks_on)][0]["also_covers"].append(spec.window_id)
            continue
        found = [
            (day, slot) for day in matching
            if (slot := find_slot(day, spec.start_minute, None if one_day else DOORDASH_SLOT_TOLERANCE_MINUTES))
        ]
        if found:
            # Spread the times of day over different dates to see more weekdays per visit.
            day, (start, end) = min(found, key=lambda x: (len(checks_on.get(x[0], ())), x[0]))
            local_start = start.astimezone(tz)
            window = {
                "window_id": spec.window_id,
                "slice_id": f"window:{spec.window_id}",
                "label": f"{WEEKDAY_NAMES[day.weekday()]} {local_start:%H:%M}",
                "local_date": day.isoformat(),
                "weekday": WEEKDAY_NAMES[day.weekday()],
                "local_start": local_start.strftime("%H:%M"),
                "timezone": timezone_name,
                "also_covers": [],
                "scheduled_min_time_utc": format_doordash_utc(start.astimezone(timezone.utc)),
                "scheduled_max_time_utc": format_doordash_utc(end.astimezone(timezone.utc)),
                "url": build_doordash_scheduled_url(
                    base_url, start.astimezone(timezone.utc), end.astimezone(timezone.utc)
                ),
            }
            runnable.append(window)
            checks_on.setdefault(day, []).append(window)
            continue
        # Today no longer counts as seen once its slots have passed.
        seen = [d for d in matching if d != today]
        entry = {"window_id": spec.window_id, "slice_id": f"window:{spec.window_id}", "label": spec.label}
        if seen and pickup_calendar is not None:
            pruned_closed.append({
                **entry, "reason": "not_on_pickup_calendar", "dates_seen": [d.isoformat() for d in seen],
            })
        else:
            target = next(
                d for d in (days[-1] + timedelta(days=i) for i in range(1, 8)) if d.weekday() in spec.weekdays
            )
            deferred_horizon.append({
                **entry,
                "reason": "beyond_doordash_schedule_horizon",
                "target_date": target.isoformat(),
                "next_eligible_date": (target - timedelta(days=policy.doordash_horizon_days)).isoformat(),
            })

    return {
        "runnable": runnable,
        "pruned_closed": pruned_closed,
        "deferred_horizon": deferred_horizon,
    }


def plan_doordash_daypart_probes(
    *,
    base_url: str,
    reference_now: datetime,
    doordash_assessment: DaypartAssessment,
    paired_assessments: list[DaypartAssessment] | None = None,
    menu_list: list[dict[str, Any]] | None = None,
    pickup_calendar: dict[date, list[tuple[datetime, datetime]]] | None = None,
    cached_probe_state: dict[str, Any] | None = None,
    timezone_name: str = "America/Detroit",
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Decide exact DoorDash menu_id traversals + canonical scheduled probes + next recheck time."""
    now_utc = parse_utc(reference_now) or datetime.now(timezone.utc)
    paired = list(paired_assessments or [])
    all_assessments = [doordash_assessment, *paired]

    # 1. Always traverse every advertised menu_id in menuBook.menuList
    menu_targets: list[dict[str, Any]] = []
    for entry in menu_list or []:
        if isinstance(entry, dict) and entry.get("id"):
            menu_targets.append({
                "menu_id": str(entry["id"]),
                "slice_id": f"menu:{entry['id']}",
                "name": str(entry.get("name") or entry["id"]),
                "display_open_hours": entry.get("displayOpenHours"),
            })

    # 2. Check positive daypart signals across ALL providers (Tier A or B)
    positive = [a for a in all_assessments if a.verdict == "confirmed_dayparting"]

    # 3. Check fresh Tier-A paired proofs of NO dayparting
    fresh_tier_a_no_daypart: list[DaypartAssessment] = []
    stale_tier_a_no_daypart: list[DaypartAssessment] = []
    for a in paired:
        if a.tier == "A" and a.verdict == "no_dayparting":
            obs = parse_utc(a.observed_at)
            if obs is not None and (now_utc - obs) <= timedelta(days=policy.no_dayparting_recheck_days):
                fresh_tier_a_no_daypart.append(a)
            else:
                stale_tier_a_no_daypart.append(a)

    # Short-circuit ONLY when single-menu DD + zero positive signals + >=1 fresh Tier-A no_dayparting proof
    if len(menu_targets) <= 1 and not positive and fresh_tier_a_no_daypart:
        newest_proof = max(
            (parse_utc(a.observed_at) for a in fresh_tier_a_no_daypart if parse_utc(a.observed_at)),
            default=now_utc,
        )
        next_recheck = newest_proof + timedelta(days=policy.no_dayparting_recheck_days)
        return {
            "action": "skip_proven_no_dayparting",
            "reason": "paired_tier_a_demonstrates_no_dayparting",
            "proof_providers": [a.provider for a in fresh_tier_a_no_daypart],
            "menu_targets": menu_targets,
            "canonical_windows": {"runnable": [], "pruned_closed": [], "deferred_horizon": []},
            "next_recheck_at": format_utc(next_recheck),
            "policy": policy.to_dict(),
        }

    def resolve(already_checked: set[str]) -> dict[str, Any]:
        return resolve_canonical_doordash_windows(
            base_url=base_url, reference_now=now_utc, timezone_name=timezone_name,
            pickup_calendar=pickup_calendar, already_checked=already_checked, policy=policy,
        )

    # 4. Within the recheck period, only run checks that earlier visits could not do.

    if isinstance(cached_probe_state, dict):
        last_probed = parse_utc(cached_probe_state.get("last_probed_at"))
        cached_has_dp = bool(cached_probe_state.get("has_dayparting"))
        recheck_days = policy.dayparting_recheck_days if (cached_has_dp or positive) else policy.no_dayparting_recheck_days
        resolved = resolve(set(cached_probe_state.get("probed_window_ids") or []))
        # Invalidate cache if a paired provider discovered dayparting AFTER last_probed
        newer_positive = any(
            (parse_utc(a.observed_at) or now_utc) > last_probed
            for a in positive
            if last_probed is not None
        ) if not cached_has_dp else False

        if last_probed is not None and not newer_positive and (now_utc - last_probed) < timedelta(days=recheck_days):
            if not resolved["runnable"]:
                return {
                    "action": "fresh_probe_cached",
                    "reason": "canonical_windows_within_recheck_ttl",
                    "menu_targets": menu_targets,
                    "canonical_windows": resolved,
                    "next_recheck_at": format_utc(last_probed + timedelta(days=recheck_days)),
                    "policy": policy.to_dict(),
                }
            return {
                "action": "probe_deferred_horizon_windows",
                "reason": "previously_deferred_windows_now_within_horizon",
                "menu_targets": menu_targets,
                "canonical_windows": resolved,
                "next_recheck_at": format_utc(last_probed + timedelta(days=recheck_days)),
                "policy": policy.to_dict(),
            }

    recheck_days = policy.dayparting_recheck_days if positive else policy.no_dayparting_recheck_days
    if positive:
        reason = "positive_daypart_signal:" + ",".join(sorted({a.provider for a in positive}))
    elif stale_tier_a_no_daypart:
        reason = "paired_no_dayparting_proof_expired"
    else:
        reason = "default_canonical_probe_no_tier_a_exemption"

    return {
        "action": "probe_canonical_windows",
        "reason": reason,
        "menu_targets": menu_targets,
        "canonical_windows": resolve(set()),
        "next_recheck_at": format_utc(now_utc + timedelta(days=recheck_days)),
        "policy": policy.to_dict(),
    }


# ---------------------------------------------------------------------------
# On-disk cross-provider daypart evidence collector
# ---------------------------------------------------------------------------

def _load_json_safe(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def collect_paired_daypart_assessments(
    restaurant_slug: str,
    *,
    menu_scraping_root: str | Path,
    order_mode: str = "pickup",
) -> list[DaypartAssessment]:
    """Scan saved paired-provider artifacts for one restaurant and return structured assessments.

    Reads only existing local artifacts (zero network):
    - Uber Eats: ``<slug>/menus/<mode>/ubereats-daypart-assessment.json``, latest
      ``store-start.json`` (authoritative ``hours``), ``ubereats-menu.json``, and
      ``ubereats-discovery-history.json``.
    - Grubhub: ``<slug>/<mode>/menus/raw/grubhub-full-catalog.json`` (Tier-A
      ``hideUnavailableMenuItems=false``), ``grubhub-menu-<slug>.json``, and
      ``grubhub-discovery-history.json``.
    - Direct POS: Square, Slice, Owner (Tier-A), and Toast / Clover / BeyondMenu (Tier-B)
      artifacts matching ``restaurant_slug`` (hyphen or underscore variants).
    """
    root = Path(menu_scraping_root)
    slug_us = restaurant_slug.replace("-", "_")
    slug_hy = restaurant_slug.replace("_", "-")
    assessments: list[DaypartAssessment] = []

    # 1. Uber Eats (Tier A)
    ue_dir = root / slug_us / "menus" / order_mode
    if not ue_dir.exists() and (root / slug_hy / "menus" / order_mode).exists():
        ue_dir = root / slug_hy / "menus" / order_mode
    if ue_dir.exists():
        cached_ue = _load_json_safe(ue_dir / "ubereats-daypart-assessment.json")
        if isinstance(cached_ue, dict) and cached_ue.get("provider") == "ubereats" and cached_ue.get("verdict"):
            assessments.append(DaypartAssessment(
                provider="ubereats",
                verdict=str(cached_ue["verdict"]),
                tier=str(cached_ue.get("tier") or "A"),
                observed_at=cached_ue.get("observed_at"),
                reasons=list(cached_ue.get("reasons") or []),
                menu_names=list(cached_ue.get("menu_names") or []),
                daypart_categories=list(cached_ue.get("daypart_categories") or []),
                windows_hint=list(cached_ue.get("windows_hint") or []),
            ))
        else:
            store_files = sorted((ue_dir / "raw").glob("*/store-start.json"))
            store_data = None
            obs_at = None
            if store_files:
                raw_store = _load_json_safe(store_files[-1])
                if isinstance(raw_store, dict):
                    resp = raw_store.get("response") or {}
                    body = resp.get("body")
                    if isinstance(body, str):
                        try:
                            body = json.loads(body)
                        except ValueError:
                            body = None
                    if isinstance(body, dict):
                        store_data = body.get("data")
                try:
                    ts_name = store_files[-1].parent.name
                    obs_at = datetime.strptime(ts_name, "%Y%m%dT%H%M%S%fZ").replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")
                except ValueError:
                    pass
            ue_menu = _load_json_safe(ue_dir / "ubereats-menu.json")
            ue_hist = _load_json_safe(ue_dir / "ubereats-discovery-history.json")
            if store_data is not None or ue_menu is not None or ue_hist is not None:
                assessments.append(assess_ubereats_dayparting(
                    store_data=store_data, menu_doc=ue_menu, history=ue_hist, observed_at=obs_at,
                ))

    # 2. Grubhub (Tier A if full-catalog checked, else Tier B)
    gh_base = root / slug_us / (order_mode if order_mode == "pickup" else "") / "menus"
    if not gh_base.exists():
        gh_base = root / slug_hy / (order_mode if order_mode == "pickup" else "") / "menus"
    if gh_base.exists():
        fc_doc = _load_json_safe(gh_base / "raw" / "grubhub-full-catalog.json")
        gh_menu = _load_json_safe(gh_base / f"grubhub-menu-{slug_us}.json") or _load_json_safe(gh_base / f"grubhub-menu-{slug_hy}.json")
        gh_hist = _load_json_safe(gh_base / "raw" / "grubhub-discovery-history.json")
        if fc_doc is not None or gh_menu is not None or gh_hist is not None:
            assessments.append(assess_grubhub_dayparting(
                full_catalog_categories=(fc_doc.get("categories") if isinstance(fc_doc, dict) else None),
                menu_doc=gh_menu,
                history=gh_hist,
                observed_at=(fc_doc.get("observed_at") if isinstance(fc_doc, dict) else None),
            ))

    # 3. Direct POS Tier-A (Square, Slice, Owner) & Tier-B (Toast, Clover, BeyondMenu)
    for prov, glob_pattern in (
        ("square", f"square_spike/{order_mode}/{slug_hy}*.json"),
        ("slice", f"slice_spike/{order_mode}/{slug_hy}*.json"),
        ("owner", f"owner_spike/{order_mode}/{slug_hy}*.json"),
        ("toast", f"toast_spike/{slug_hy}*.json"),
        ("clover", f"clover_spike/{order_mode}/{slug_hy}*.json"),
        ("beyondmenu", f"beyondmenu_spike/{order_mode}/{slug_hy}*.json"),
    ):
        matches = [
            p for p in sorted(root.glob(glob_pattern))
            if not p.name.endswith((".parsed.json", ".attempt.json", ".observations.json", ".attempts.json", ".checkpoint.json", ".discovery.json", ".discovery-history.json", ".fulfillment.json", ".options.json", ".catalog.json", ".option-requests.json", ".dayparts.json"))
        ]
        if not matches:
            continue
        doc = _load_json_safe(matches[-1])
        if not isinstance(doc, dict):
            continue
        if prov == "square":
            assessments.append(assess_square_dayparting(doc))
        elif prov == "slice":
            assessments.append(assess_slice_dayparting(doc))
        elif prov == "owner":
            assessments.append(assess_owner_dayparting(
                doc, history=_load_json_safe(matches[-1].with_name(matches[-1].name + ".observations.json"))))
        else:
            secs = []
            for s in (doc.get("sections") or (doc.get("menu") or {}).get("sections") or []):
                if isinstance(s, dict):
                    n = s.get("name") or s.get("section") or s.get("title")
                    if isinstance(n, str) and n.strip():
                        secs.append(n.strip())
            if isinstance(doc.get("result"), list):
                for it in doc["result"]:
                    if isinstance(it, dict) and isinstance(it.get("category"), str):
                        secs.append(it["category"])
            hist_path = matches[-1].with_name(matches[-1].stem + ".discovery-history.json")
            hist = _load_json_safe(hist_path) if hist_path.exists() else None
            # Toast's all-menus read records which menus it offers only at some times.
            ledger = _load_json_safe(matches[-1].with_name(matches[-1].name + ".dayparts.json"))
            timed = ((ledger or {}).get("probe_state") or {}).get("timed_menus") or {}
            assessments.append(assess_generic_pos_dayparting(
                prov, section_names=secs, history=hist, observed_at=doc.get("captured_at"), timed_menus=sorted(timed),
            ))

    return assessments

