"""Searchable items from incomplete visits, separate from orderability and completion."""
from __future__ import annotations

from collections import Counter, defaultdict
import json

from shallow_harvest import evidence, prepare_publication


def _placement(item):
    # A shelf and an ordinary section can legitimately repeat a native ID.
    section = item.get("section_id") or " ".join((item.get("section") or "").casefold().split())
    return item.get("menu_uuid") or item.get("menu_id"), section, item.get("item_id")


def select_rows(doc, observed=None):
    """Keep corroborated placements. A conflict removes both versions from that section."""
    if doc.get("inventory_complete") is not False:
        return None
    rows = doc["items"]
    labels = defaultdict(set)
    for i in rows:
        labels[_placement(i)].add((i.get("name"), i.get("price_text")))
    kept, seen, skipped = [], set(), Counter()
    for i in rows:
        key = _placement(i)
        if not all(isinstance(i.get(k), str) and i[k].strip() for k in ("name", "item_id", "price_text")):
            skipped["missing_fields"] += 1
        elif len(labels[key]) != 1:
            skipped["conflicting_labels"] += 1
        elif observed is not None and not observed(i):
            skipped["not_observed"] += 1
        elif key in seen:
            skipped["repeat"] += 1
        else:
            seen.add(key)
            kept.append(i)
    if not kept:
        return None
    if skipped:
        doc["excluded_rows"] = dict(skipped)
    doc["items"] = kept
    return doc


def toast_subset(target, attempt, receipt, saved=None):
    """Also support reviewed legacy visits that only wrote the discovery artifact."""
    from shallow_toast import _stable_listing

    raw = attempt / "toast.json.discovery.json"
    doc = _stable_listing(target, raw)
    if not doc or not doc.get("count_review", {}).get("section_gaps"):
        return None
    # Keep the original verified-pickup projection stable for archived pilot imports.
    pickup = dict(doc, ordering_status="pickup_verified", scope="pickup_inventory")
    if prepare_publication(attempt, target, doc, receipt["duration_seconds"], receipt["finished_at"]):
        return None
    if saved is not None:
        if any(saved.get(key) != doc[key] for key in (
                "scope", "order_mode", "ordering_status", "order_mode_verified", "items", "count_review",
                "raw_path", "raw_sha256")) or saved.get("ordering_notice"):
            return None
        if doc["order_mode_verified"]:
            pickup.update(finished_at=saved["finished_at"], raw_path=doc["raw_path"], review_flags=doc["review_flags"])
            return select_rows(pickup)
    elif receipt["failure_kind"] != "toast_partial_catalog" or doc["scope"] != "catalog_only":
        return None
    return select_rows(doc)


def verified_subset(target, attempt, receipt):
    """Recheck only the most recent incomplete attempt. Never salvage a failed browser job."""
    try:
        if receipt["status"] != "incomplete" or receipt["target"] != target:
            return None
        proof = receipt.get("metrics", {}).get("partial_sha256")
        if proof is not None and proof != evidence(attempt, "partial.json"):
            return None
        saved = json.loads((attempt / "partial.json").read_bytes())
        raw = attempt.parent.parent / saved["raw_path"]
        if (saved["target"] != target or saved["inventory_complete"] is not False or not saved["finished_at"]
                or not raw.resolve().is_relative_to(attempt.resolve())
                or saved["raw_sha256"] != evidence(attempt, raw.resolve())):
            return None
        if target["provider"] == "toast" and receipt["failure_kind"] == "toast_partial_catalog":
            return toast_subset(target, attempt, receipt, saved)
        if (saved["scope"] != "pickup_inventory" or saved["order_mode"] != "pickup"
                or saved["order_mode_verified"] is not True or saved["ordering_status"] != "pickup_verified"
                or saved.get("ordering_notice") or saved.get("source_url") != target["url"]):
            return None
        if target["provider"] == "grubhub":
            from shallow_grubhub import rendered_subset
            return rendered_subset(target, attempt, saved, raw)
        # New adapters can attest to the rows independently of full coverage.
        # Never infer this from a generic "incomplete" status or unsealed file.
        if (proof and saved.get("partial_items_verified") is True
                and receipt.get("metrics", {}).get("placements") == len(saved["items"])
                and receipt["failure_kind"] in ("incomplete_inventory", "menu_scroll_stalled")):
            saved.setdefault("review_flags", []).append("partial_inventory")
            return select_rows(saved)
    except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError):
        return None
    return None
