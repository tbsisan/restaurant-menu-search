#!/usr/bin/env python3
"""Summarize a local shallow-menu manifest, separating pickup and catalog-only inventories.

Counts use each provider's item IDs within a single branch. A menu row is one
adapter record. DoorDash folds multiple section and shelf placements into a row.
Only accepted inventories contribute to coverage. Timings are worker seconds.
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from datetime import datetime
import json
from pathlib import Path
import re
from statistics import median

from shallow_harvest import completed, failure_kind, load_targets, provider_listing
from shallow_partial import verified_subset


def _present(value):
    return value is not None and bool(str(value).strip())


def availability_note(item):
    if item.get("is_sold_out") is True:
        return "sold out"
    if item.get("is_displayed") is False:
        return "hidden"
    if (item.get("daypart_unavailable_now") or item.get("category_available") is False
            or item.get("is_available") is False or item.get("catalog_available", item.get("available")) is False):
        return "unavailable at observation"
    return ""


def dish_note(menu, item):
    parts = [availability_note(item)]
    if menu.get("pickup_closed_at_observation"):
        parts.insert(0, "pickup closed at observation")
    if menu["scope"] == "catalog_only":
        parts.insert(0, "pickup unverified" if menu.get("ordering_status") == "pickup_unverified"
                     else "online ordering unavailable on this provider")
    return "; ".join(filter(None, parts))


def zero_label(item):
    return bool(re.fullmatch(r"\s*\$?0+(?:\.0+)?\+?\s*", str(item.get("price_text", ""))))


def hours_evidence(menu):
    """Distinguish a single service window, an actual schedule and a status label."""
    hours = menu.get("hours")
    slots = menu.get("pickup_slots") or {}
    if isinstance(hours, dict) and hours.get("behavior") == "TAKE_OUT" and hours.get("daily_schedules"):
        days = []
        for day in hours["daily_schedules"]:
            windows = [f"{p['start_time']}–{p['end_time']}" for p in day["service_periods"]]
            days.append(day["date"] + " " + (", ".join(windows) or "no times listed"))
        return "dated pickup hours", " | ".join(days)
    if isinstance(hours, str) and hours.strip():
        return ("service window" if re.search(r"\d", hours) else "status only", hours)
    if isinstance(hours, list) and hours:
        if all(isinstance(h, dict) and "dayRange" in h and "sectionHours" in h for h in hours):
            def clock(minutes):
                hour, minute = divmod(minutes, 60)
                return f"{hour:02}:{minute:02}"

            days = []
            for day in hours:
                windows = []
                for period in day.get("sectionHours") or []:
                    if not all(isinstance(period.get(k), int) for k in ("startTime", "endTime")):
                        return "listed hours", json.dumps(hours, ensure_ascii=False)
                    windows.append(f"{clock(period['startTime'])}–{clock(period['endTime'])}")
                days.append(day["dayRange"] + " " + (", ".join(dict.fromkeys(windows)) or "no times listed"))
            return "weekly schedule", " | ".join(days)
        if all(isinstance(h, dict) and h.get("dayOfWeek") and h.get("opens") and h.get("closes") for h in hours):
            return "weekly schedule", " | ".join(f"{h['dayOfWeek']} {h['opens']}–{h['closes']}" for h in hours)
    if hours:
        return "listed hours", json.dumps(hours, ensure_ascii=False)
    if slots.get("choices"):
        return "dated pickup slots", slots["date"] + " " + ", ".join(c["text"] for c in slots["choices"])
    return "", ""


def _coverage(menu):
    items = menu["items"]
    restaurant = menu.get("restaurant") or {}
    popular_sections = {s["section_id"] for s in menu.get("sections", [])
                        if isinstance(s, dict) and s.get("is_popular") and s.get("section_id")}
    ids, rated, popular, shelved = set(), set(), set(), set()
    placements = unidentified = 0
    for item in items:
        shelves = item.get("shelf_positions") or {}
        sections = item.get("sections") or []
        # A shelf-only DoorDash item gets an artificial Uncategorized section.
        if shelves and sections == ["Uncategorized"] and not item.get("category_ids"):
            sections = []
        placements += max(1, len(sections) + len(shelves))
        if not _present(item.get("item_id")):
            unidentified += 1
            continue
        key = str(item["item_id"])
        ids.add(key)
        if item.get("like_percent") is not None:
            rated.add(key)
        if (item.get("is_popular") or item.get("is_best_seller") or item.get("featured_rank")
                or item.get("section_id") in popular_sections):
            popular.add(key)
        if shelves or item.get("is_featured") or item.get("in_featured_carousel"):
            shelved.add(key)
    kind, details = hours_evidence(menu)
    return {
        "placements": placements,
        "menu_rows": len(items),
        "distinct_item_ids": len(ids),
        "rows_missing_item_id": unidentified,
        "hidden_or_unavailable_rows": sum(bool(availability_note(i)) or menu.get("ordering_status") == "ordering_unavailable"
                                          for i in items),
        "zero_price_labels": sum(zero_label(i) for i in items),
        "priced_rows": sum(any(_present(i.get(k)) for k in ("price_text", "price", "price_minor_units"))
                           for i in items),
        "described_rows": sum(_present(i.get("description")) for i in items),
        "rated_ids": len(rated),
        "popular_ids": len(popular),
        "shelf_ids": len(shelved),
        "restaurant_rating": restaurant.get("rating") or "",
        "rating_count": restaurant.get("rating_count", restaurant.get("ratingCount")),
        "rating_source": restaurant.get("rating_source"),
        "rating_observed_at": restaurant.get("rating_observed_at"),
        "hours_observed": kind in ("service window", "weekly schedule", "listed hours", "dated pickup hours"),
        "hours_evidence": kind,
        "hours_detail": details,
        "pickup_schedule_observed": bool(kind == "dated pickup hours" or menu.get("pickup_slots") or
                                         (menu.get("pickup_schedule") or {}).get("kind") == "scheduled"),
    }


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _report_inventory(folder, target, *, attempt_id=None):
    flags = []
    attempts = []
    for path in sorted(folder.glob("attempts/*/result.json")):
        if attempt_id is not None and path.parent.name != attempt_id:
            continue
        attempt = _read(path)
        if attempt.get("target") == target:
            if attempt.get("failure_kind") in {
                    "CalledProcessError", "RuntimeError", "HTTPError", "ValueError", "toast_interaction_error"}:
                attempt["failure_kind"] = failure_kind(path.parent, attempt["failure_kind"])
            # BeyondMenu raises "pickup is not available" when the takeout
            # selector is absent. That alone is not an explicit store notice.
            if target["provider"] == "beyondmenu" and attempt.get("failure_kind") == "pickup_unavailable":
                attempt["failure_kind"] = "pickup_control_missing"
            attempts.append((attempt, path.parent))
            if attempt.get("metrics", {}).get("cleanup_failed"):
                flags.append("cleanup_failed")
        else:
            flags.append("other_target_attempt")
    attempts.sort(key=lambda pair: datetime.fromisoformat(pair[0]["finished_at"]))
    menu_file = folder / "menu.json"
    # Use the same scope, target, item and raw artifact hash checks as resume.
    menu = _read(menu_file) if completed(menu_file, target) else {}
    if menu and attempt_id is not None and Path(menu["raw_path"]).parts[:2] != ("attempts", attempt_id):
        menu = {}
    partial = None
    if not menu_file.exists() and attempts:
        latest, directory = attempts[-1]
        partial = verified_subset(target, directory, latest)
    return menu, partial, [row for row, _ in attempts], flags


def report_row(root, target):
    folder = root / target["provider"] / target["canonical_id"]
    menu, partial, attempts, flags = _report_inventory(folder, target)
    last = attempts[-1] if attempts else {}
    status = last.get("status", "pending")
    reason = last.get("failure_kind")
    notice = last.get("metrics", {}).get("ordering_availability") or {}
    if reason in ("ordering_unavailable", "pickup_unavailable", "delivery_only", "menu_unavailable", "inactive_listing",
                  "pickup_closed_now", "pickup_preorder_only", "grubhub_listing_unavailable"):
        status = "ordering_unavailable"
    elif reason in ("inventory_incomplete", "incomplete_inventory", "toast_partial_catalog"):
        status = "incomplete"
    metrics = dict.fromkeys(_coverage({"items": []}))
    if menu:
        status, reason = ("catalog_only" if menu["scope"] == "catalog_only" else "complete"), None
        metrics = _coverage(menu)
        flags.extend(menu.get("review_flags") or [])
        if metrics["rows_missing_item_id"]:
            flags.append("missing_item_ids")
        if not metrics["priced_rows"]:
            flags.append("no_prices")
        if menu.get("replayed_at"):
            flags.append("verified_by_offline_replay")
        elif last and last["status"] != status:
            flags.append("latest_attempt_" + last["status"])
    elif partial:
        flags.extend(partial["review_flags"])
    elif status in ("complete", "catalog_only") or (folder / "menu.json").is_file():
        flags.append("publication_not_validated")
        if status in ("complete", "catalog_only"):
            status, reason = "incomplete", "missing_or_incomplete_publication"
    return {
        **{key: target.get(key) for key in ("provider", "canonical_id", "name", "city", "street", "url")},
        **provider_listing(menu or partial or {}, target["provider"]),
        "status": status,
        "ordering_status": (partial["ordering_status"] if partial else
                            menu["ordering_status"] if status == "catalog_only" else
                            "pickup_verified" if status == "complete" else
                            reason if reason in ("delivery_only", "menu_unavailable", "inactive_listing",
                                                 "pickup_closed_now", "pickup_preorder_only", "grubhub_listing_unavailable") else
                            "pickup_disabled" if status == "ordering_unavailable" and notice.get("availability") == "pickup_disabled" else
                            "ordering_unavailable" if status == "ordering_unavailable" else ""),
        "ordering_notice": (notice.get("banner", "")
                            if status == "ordering_unavailable" else menu.get("ordering_notice", "")),
        "failure_kind": reason,
        "attempts": len(attempts),
        "last_attempt": last.get("finished_at"),
        "last_attempt_status": last.get("status"),
        "last_attempt_rows": last.get("metrics", {}).get("placements"),
        "last_attempt_seconds": last.get("duration_seconds"),
        "last_failure": next((a["failure_kind"] for a in reversed(attempts) if a.get("failure_kind")), None),
        "attempt_seconds": round(sum(a["duration_seconds"] for a in attempts), 2) if attempts else None,
        "capture_seconds": menu.get("duration_seconds"),
        "raw_path": (menu or partial or {}).get("raw_path"),
        "partial_pickup_rows": (len(partial["items"]) if partial and partial["scope"] == "pickup_inventory" else None),
        "partial_catalog_rows": (len(partial["items"]) if partial and partial["scope"] == "catalog_only" else None),
        "section_shortfalls": " | ".join(
            f"{g['menu']} / {g['section']} ({g['shown']} of {g['reported']})"
            for g in (partial or {}).get("count_review", {}).get("section_gaps", [])),
        "review_flags": "; ".join(dict.fromkeys(flags)),
        **metrics,
    }


def collect_rows(manifest: Path, root: Path):
    return [report_row(root, t.row) for t in load_targets(manifest)]


def write_dishes(path, manifest, root):
    """Keep the provider's price label and any negative availability signal together."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as stream:
        out = csv.writer(stream)
        out.writerow(["restaurant", "city", "street", "provider", "section", "dish", "description",
                      "displayed_price", "availability_note", "review_flags", "item_id", "canonical_id",
                      "menu_url", "observed_at", "menu_or_daypart", "promotion", "like_percent",
                      "like_review_count", "zero_price_label", "ordering_status", "ordering_notice"])
        for t in load_targets(manifest):
            r = t.row
            menu, partial, _, _ = _report_inventory(root / r["provider"] / r["canonical_id"], r)
            menu = menu or partial
            if not menu:
                continue
            for item in menu["items"]:
                section = " | ".join(item.get("sections") or []) or item.get("section")
                fields = [r["name"], r["city"], r.get("street"), r["provider"], section, item["name"],
                          item.get("description"), item.get("price_text"), dish_note(menu, item),
                          "; ".join(menu.get("review_flags", [])), item.get("item_id"), r["canonical_id"],
                          r["url"], menu.get("observed_at") or menu.get("captured_at") or menu["finished_at"],
                          item.get("menu_name") or " | ".join(item.get("dayparts") or []) or menu.get("menu_name"),
                          " | ".join(item.get("offer_labels") or []), item.get("like_percent"),
                          item.get("like_review_count"), zero_label(item),
                          menu.get("ordering_status", "pickup_verified"), menu.get("ordering_notice", "")]
                out.writerow("'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@"))
                             else v for v in fields)


def summarize(label, rows):
    counts = Counter(r["status"] for r in rows)
    durations = [r["capture_seconds"] for r in rows if r["capture_seconds"] is not None]
    typical = f"{median(durations):.1f}s" if durations else "n/a"

    def total(key):
        return sum(r.get(key) or 0 for r in rows)

    progress = (f"{label}  {counts['complete']}/{len(rows)} complete, {total('attempts')} attempts, "
                f"{counts['incomplete']} incomplete, {counts['failed']} failed, "
                f"{counts['pending']} pending, {counts['catalog_only']} catalog only, "
                f"{counts['ordering_unavailable']} unavailable without menu, "
                f"{sum(bool(r['review_flags']) for r in rows)} flagged")
    if counts["complete"] or counts["catalog_only"]:
        progress += (f", median {typical}, {total('distinct_item_ids')} item IDs, "
                     f"{total('placements')} placements, {total('priced_rows')}/{total('menu_rows')} priced rows, "
                     f"{sum(bool(r['restaurant_rating']) for r in rows)} store ratings, "
                     f"{total('rated_ids')} dish ratings, {total('popular_ids')} popular, "
                     f"{total('shelf_ids')} on shelves, {total('hours_observed')} with hours")
    if total("partial_pickup_rows"):
        progress += f", {total('partial_pickup_rows')} additional pickup rows from incomplete menus"
    if total("partial_catalog_rows"):
        progress += f", {total('partial_catalog_rows')} additional catalog rows with pickup unverified"
    print(progress)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--csv", type=Path, required=True)
    parser.add_argument("--dishes", type=Path, help="optional CSV of menu rows with displayed prices")
    args = parser.parse_args(argv)
    rows = collect_rows(args.manifest, args.output_dir)
    if args.dishes:
        write_dishes(args.dishes, args.manifest, args.output_dir)
    args.csv.parent.mkdir(parents=True, exist_ok=True)
    with args.csv.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0].keys())
        writer.writeheader()
        writer.writerows(rows)
    for provider in sorted({r["provider"] for r in rows}):
        summarize(provider, [r for r in rows if r["provider"] == provider])
    summarize("Total", rows)
    failures = Counter(r["failure_kind"] or r["status"] for r in rows if r["status"] in ("incomplete", "failed"))
    for reason, count in failures.most_common():
        print(f"  {count} × {reason}")


if __name__ == "__main__":
    main()
