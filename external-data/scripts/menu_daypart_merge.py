#!/usr/bin/env python3
"""Provider-neutral daypart slice ledger and lossless multi-slice menu merging.

Prevents multi-pass scrapes that span daypart transitions (e.g., Lunch -> Dinner
or Weekday -> Taco Tuesday / Weekend Brunch) from overwriting earlier daypart
items when the final pass finishes in a different time window, while ensuring
discontinued items are still removed when the *same* slice is re-scraped or
expires past the recheck TTL.

Design invariants:
- Slice-scoped replacement: Re-scraping ``slice_id`` atomically replaces ONLY
  that slice's immutable snapshot receipt in ``<output>.dayparts.json``.
- Cross-slice union: The published menu merges all active/stale (non-expired)
  slices deterministically, deduplicating identical items across slices and
  recording ``dayparts`` / ``observed_slices`` + top-level ``daypart_coverage``.
- Price-variant safety: If the same native ``item_id`` carries different base
  prices in two different slices captured within ``same_cycle_variant_hours``
  (default 48h) or across distinct explicit menus, the secondary slice emits a
  deterministic variant ID (``<item_id>@<slice_id>`` with ``source_item_id``
  preserved and ``daypart_variant=True``) so ``menu_matcher.adapters.load_menu``
  loads both daypart prices without raising ``Conflicting duplicate ID``.
  Cross-cycle (>48h) price changes prefer the fresher slice and flag the older
  slice in ``price_drift_slices`` for recheck.
- Option-group deduplication: Merged outputs are re-compacted through
  ``menu_options_storage`` so ``option_groups_table`` stays compact and lossless.
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from menu_capture_storage import (
    CheckpointError,
    atomic_json,
    capture_lock,
    load_checkpoint,
    read_artifact,
    validate_object,
)
from menu_daypart_policy import DEFAULT_POLICY, RecheckPolicy, format_utc, parse_utc
from menu_ratings import FEEDBACK_FIELDS
from menu_options_storage import (
    compact_doordash_harvest,
    compact_ubereats_menu,
    expand_doordash_harvest,
    expand_ubereats_menu,
)

LEDGER_VERSION = 1
COVERAGE_VERSION = 1


def ledger_path(output_path: str | Path) -> Path:
    return Path(str(output_path) + ".dayparts.json")


def _safe_slice_filename(slice_id: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", slice_id).strip("_") or "slice"
    short_hash = hashlib.sha256(slice_id.encode("utf-8")).hexdigest()[:10]
    return f"{slug[:48]}-{short_hash}.json"


def _validate_scope(scope: dict[str, Any]) -> dict[str, str]:
    validate_object(scope, fields={"provider": str, "restaurant_id": str, "order_mode": str})
    out = {k: scope[k].strip() for k in ("provider", "restaurant_id", "order_mode")}
    if any(not v for v in out.values()):
        raise ValueError("Daypart scope fields must be nonempty")
    return out


def new_ledger(scope: dict[str, Any], *, policy: RecheckPolicy = DEFAULT_POLICY) -> dict[str, Any]:
    return {
        "schema_version": LEDGER_VERSION,
        "scope": _validate_scope(scope),
        "policy": policy.to_dict(),
        "slices": {},
        "retired_slices": [],
        "probe_state": {},
    }


def read_ledger(path: str | Path, *, scope: dict[str, Any] | None = None) -> dict[str, Any] | None:
    path = Path(path)
    doc = load_checkpoint(
        path,
        schema_version=LEDGER_VERSION,
        fields={"scope": dict, "slices": dict, "retired_slices": list},
    )
    if doc is None:
        return None
    try:
        actual = _validate_scope(doc["scope"])
        if scope is not None and actual != _validate_scope(scope):
            raise ValueError("daypart ledger scope mismatch")
    except ValueError as exc:
        raise CheckpointError(path, "daypart_ledger_invalid", str(exc)) from exc
    doc.setdefault("policy", DEFAULT_POLICY.to_dict())
    doc.setdefault("probe_state", {})
    return doc


def _count_doc_items_and_sections(provider: str, doc: dict[str, Any]) -> tuple[int, list[str]]:
    if provider == "doordash":
        items = doc.get("items") or []
        ids = {str(it.get("item_id")) for it in items if isinstance(it, dict) and it.get("item_id") is not None}
        secs: list[str] = []
        for it in items:
            if not isinstance(it, dict):
                continue
            members = it.get("sections") if isinstance(it.get("sections"), list) else []
            for s in [*members, it.get("section")]:
                if isinstance(s, str) and s.strip() and s.strip() not in secs:
                    secs.append(s.strip())
        return len(ids) or len(items), secs

    sections = (doc.get("menu") or {}).get("sections")
    if not isinstance(sections, list):
        sections = doc.get("sections") or []
    ids = set()
    sec_names: list[str] = []
    for sec in sections:
        if not isinstance(sec, dict):
            continue
        name = str(sec.get("name") or sec.get("section") or sec.get("title") or "").strip()
        if name and name not in sec_names:
            sec_names.append(name)
        for it in sec.get("items") or []:
            if not isinstance(it, dict):
                continue
            iid = it.get("platform_item_id") or it.get("item_id") or it.get("id")
            if iid is not None:
                ids.add(str(iid))
    return len(ids), sec_names


def _compact_for_provider(provider: str, doc: dict[str, Any]) -> dict[str, Any]:
    if provider == "doordash":
        return compact_doordash_harvest(doc)
    if provider in ("ubereats", "grubhub"):
        return compact_ubereats_menu(doc)
    return copy.deepcopy(doc)


def _expand_for_provider(provider: str, doc: dict[str, Any]) -> dict[str, Any]:
    if provider == "doordash":
        return expand_doordash_harvest(doc)
    if provider in ("ubereats", "grubhub"):
        return expand_ubereats_menu(doc)
    return copy.deepcopy(doc)


def reconcile_slices(
    ledger: dict[str, Any],
    *,
    now: datetime | None = None,
    authoritative_menu_ids: set[str] | list[str] | None = None,
    policy: RecheckPolicy | None = None,
) -> dict[str, Any]:
    """Update slice freshness/stale status and retire expired or removed slices in place."""
    now_utc = parse_utc(now) or datetime.now(timezone.utc)
    pol = policy or RecheckPolicy.from_dict(ledger.get("policy"))
    auth_ids = {str(x) for x in authoritative_menu_ids} if authoritative_menu_ids is not None else None

    to_retire: list[tuple[str, str]] = []
    for sid, rec in list(ledger["slices"].items()):
        obs = parse_utc(rec.get("observed_at"))
        age = (now_utc - obs) if obs is not None else timedelta(days=0)

        if age > timedelta(days=pol.slice_expire_days):
            to_retire.append((sid, "expired_ttl"))
            continue

        if auth_ids is not None and rec.get("kind") == "menu":
            rec_mids = {str(m) for m in (rec.get("menu_ids") or []) if m}
            if rec_mids and rec_mids.isdisjoint(auth_ids):
                misses = int(rec.get("missing_from_schedule_count") or 0) + 1
                rec["missing_from_schedule_count"] = misses
                if misses >= pol.authoritative_absence_retire_count:
                    to_retire.append((sid, "removed_from_authoritative_schedule"))
                    continue
            else:
                rec["missing_from_schedule_count"] = 0

        if age > timedelta(days=pol.slice_recheck_days):
            rec["status"] = "stale"
            rec["needs_recheck"] = True
        else:
            rec["status"] = "active"
            rec["needs_recheck"] = False

    for sid, reason in to_retire:
        removed = ledger["slices"].pop(sid)
        removed["status"] = "retired"
        removed["retired_at"] = format_utc(now_utc)
        removed["retired_reason"] = reason
        ledger["retired_slices"] = (ledger.get("retired_slices", []) + [removed])[-200:]

    return ledger


def upsert_slice(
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
    authoritative_menu_ids: set[str] | list[str] | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Atomically write an immutable slice receipt and update the daypart ledger."""
    if kind not in ("menu", "window", "full_catalog", "live"):
        raise ValueError(f"Unsupported daypart slice kind: {kind!r}")
    if not isinstance(slice_id, str) or not slice_id.strip():
        raise ValueError("slice_id must be nonempty")
    clean_scope = _validate_scope(scope)
    obs_utc = parse_utc(observed_at)
    if obs_utc is None:
        raise ValueError("observed_at must be a valid timestamp")

    lpath = ledger_path(output_path).resolve()
    sdir = Path(slices_dir).resolve()
    compact_doc = _compact_for_provider(clean_scope["provider"], document)
    item_count, section_names = _count_doc_items_and_sections(clean_scope["provider"], document)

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

        # A complete full-catalog capture (e.g. GH hideUnavailableMenuItems=false)
        # supersedes older partial window/live slices.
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


def load_active_slice_documents(ledger: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Load and hash-verify every non-retired slice document from the ledger."""
    loaded: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for sid, rec in sorted(
        ledger.get("slices", {}).items(),
        key=lambda kv: (kv[1].get("observed_at") or "", kv[0]),
        reverse=True,
    ):
        if rec.get("status") == "retired":
            continue
        raw_bytes = read_artifact(rec["receipt"])
        doc = json.loads(raw_bytes.decode("utf-8"))
        loaded.append((rec, doc))
    return loaded


# ---------------------------------------------------------------------------
# Price / Identity Helpers
# ---------------------------------------------------------------------------

def _parse_price_cents(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if text.startswith("$$"):
        text = text[1:]
    m = re.fullmatch(r"\$?\s*(\d+(?:\.\d{1,2})?)\s*\+?", text)
    if not m:
        return None
    return int(Decimal(m.group(1)) * 100)


def _doordash_item_price_cents(item: dict[str, Any]) -> int | None:
    ip = item.get("item_page")
    if isinstance(ip, dict):
        header = ip.get("itemHeader") or {}
        if isinstance(header.get("unitAmount"), int):
            return header["unitAmount"]
        if isinstance(header.get("price"), dict) and isinstance(header["price"].get("unitAmount"), int):
            return header["price"]["unitAmount"]
    return _parse_price_cents(item.get("card_price") or item.get("price"))


def _doordash_item_name(item: dict[str, Any]) -> str:
    ip = item.get("item_page")
    if isinstance(ip, dict):
        name = (ip.get("itemHeader") or {}).get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return str(item.get("name") or "").strip()


def _sectioned_item_price_cents(item: dict[str, Any]) -> int | None:
    for key in ("price_minor_units", "price_cents"):
        val = item.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return val
    return _parse_price_cents(item.get("price_text") or item.get("price"))


def _is_same_cycle_variant(rec_a: dict[str, Any], rec_b: dict[str, Any], policy: RecheckPolicy) -> bool:
    """True if two slices represent distinct dayparts in the same crawl cycle."""
    if rec_a.get("kind") == "menu" and rec_b.get("kind") == "menu" and rec_a.get("slice_id") != rec_b.get("slice_id"):
        return True
    ta = parse_utc(rec_a.get("observed_at"))
    tb = parse_utc(rec_b.get("observed_at"))
    if ta is None or tb is None:
        return True
    return abs((ta - tb).total_seconds()) <= policy.same_cycle_variant_hours * 3600.0


def _merge_string_list(base: list[str], additions: list[str]) -> list[str]:
    out = list(base)
    for val in additions:
        if isinstance(val, str) and val.strip() and val.strip() not in out:
            out.append(val.strip())
    return out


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


# ---------------------------------------------------------------------------
# DoorDash Merger
# ---------------------------------------------------------------------------

def _retain_store_rating(document, ordered):
    """An extra daypart can lack the live header. Keep one intact score/count observation."""
    if (document.get("restaurant") or {}).get("rating") is not None:
        return
    for _, other in ordered:
        store = other.get("restaurant") or {}
        if store.get("rating") is not None:
            target = document.setdefault("restaurant", {})
            for key in ("rating", "rating_count", "rating_count_kind", "rating_count_text",
                        "review_count", "rating_source", "rating_observed_at"):
                if key in store:
                    target[key] = store[key]
            return


def _retain_item_feedback(target, other):
    """Use the other card's dated observation if this placement has no feedback."""
    if not target.get("feedback_source") and target.get("like_percent") is None:
        for key in FEEDBACK_FIELDS:
            if other.get(key) is not None:
                target[key] = other[key]


def merge_doordash_slices(
    slices: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    primary_slice_id: str | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Merge 1+ DoorDash harvest slices losslessly, returning a compacted harvest doc."""
    if not slices:
        raise ValueError("Cannot merge empty DoorDash slice list")

    # Sort newest first, with primary_slice_id prioritized first when provided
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
    primary_expanded = expand_doordash_harvest(primary_raw)

    if len(ordered) == 1:
        single = copy.deepcopy(primary_expanded)
        items = single.get("items") or []
        for it in items:
            if isinstance(it, dict):
                it.setdefault("observed_slices", [primary_rec["slice_id"]])
                it.setdefault("dayparts", [primary_rec["label"]])
        single["daypart_coverage"] = _build_coverage_summary(
            [primary_rec],
            unique_item_count=len(items),
            price_variants=[],
            price_drift_slices=[],
            policy=policy,
        )
        return compact_doordash_harvest(single)

    merged_items: dict[str, dict[str, Any]] = {}
    canonical_meta: dict[str, tuple[dict[str, Any], str, int | None]] = {}
    price_variants: list[dict[str, Any]] = []
    price_drift_slices: list[str] = []

    for rec, raw_doc in ordered:
        doc = expand_doordash_harvest(raw_doc)
        sid = rec["slice_id"]
        label = rec["label"]
        for raw_item in doc.get("items") or []:
            if not isinstance(raw_item, dict):
                continue
            source_id = str(raw_item.get("source_item_id") or raw_item.get("item_id") or "")
            if not source_id:
                continue
            item = copy.deepcopy(raw_item)
            name = _doordash_item_name(item)
            price = _doordash_item_price_cents(item)
            item_sections = _merge_string_list(
                [],
                [*(item.get("sections") or []), *([item["section"]] if item.get("section") else [])],
            )

            if source_id not in merged_items:
                item["item_id"] = source_id
                item["source_item_id"] = source_id
                if item_sections:
                    item["sections"] = item_sections
                    item.setdefault("section", item_sections[0])
                item["observed_slices"] = [sid]
                item["dayparts"] = [label]
                merged_items[source_id] = item
                canonical_meta[source_id] = (rec, name, price)
                continue

            existing = merged_items[source_id]
            existing_rec, existing_name, existing_price = canonical_meta[source_id]

            if existing_name == name and existing_price == price:
                _retain_item_feedback(existing, item)
                # Identical item across multiple dayparts -> merge memberships & keep best options
                existing["sections"] = _merge_string_list(existing.get("sections") or [], item_sections)
                if not existing.get("section") and existing["sections"]:
                    existing["section"] = existing["sections"][0]
                existing["observed_slices"] = _merge_string_list(existing.get("observed_slices") or [], [sid])
                existing["dayparts"] = _merge_string_list(existing.get("dayparts") or [], [label])
                if not isinstance(existing.get("item_page"), dict) and isinstance(item.get("item_page"), dict):
                    existing["item_page"] = item["item_page"]
                    if "item_page_capture" in item:
                        existing["item_page_capture"] = item["item_page_capture"]
                    existing.pop("error", None)
                continue

            # Price or name differs across slices!
            if _is_same_cycle_variant(existing_rec, rec, policy):
                variant_id = f"{source_id}@{sid}"
                if variant_id not in merged_items:
                    item["item_id"] = variant_id
                    item["source_item_id"] = variant_id
                    item["canonical_source_item_id"] = source_id
                    item["daypart_variant"] = True
                    if item_sections:
                        item["sections"] = item_sections
                        item.setdefault("section", item_sections[0])
                    item["observed_slices"] = [sid]
                    item["dayparts"] = [label]
                    merged_items[variant_id] = item
                    price_variants.append({
                        "source_item_id": source_id,
                        "name": name,
                        "primary_slice": existing_rec["slice_id"],
                        "primary_price_cents": existing_price,
                        "variant_id": variant_id,
                        "variant_slice": sid,
                        "variant_price_cents": price,
                    })
            else:
                # Cross-cycle price drift: keep fresher primary price, flag older slice for recheck
                price_drift_slices.append(sid)
                existing["sections"] = _merge_string_list(existing.get("sections") or [], item_sections)
                existing["observed_slices"] = _merge_string_list(existing.get("observed_slices") or [], [sid])
                existing["dayparts"] = _merge_string_list(existing.get("dayparts") or [], [label])

    final_items = list(merged_items.values())
    for pos, it in enumerate(final_items, start=1):
        it["menu_position"] = pos

    coverage = _build_coverage_summary(
        [rec for rec, _ in ordered],
        unique_item_count=len(final_items),
        price_variants=price_variants,
        price_drift_slices=price_drift_slices,
        policy=policy,
    )

    merged_doc = copy.deepcopy(primary_expanded)
    merged_doc["items"] = final_items
    _retain_store_rating(merged_doc, ordered)
    # Retain cards without a detail page, respecting synthetic IDs for price variants.
    variants = {(v["variant_slice"], v["source_item_id"]): v["variant_id"] for v in price_variants}
    for record, doc in ordered:
        for item_id, feedback in (doc.get("item_feedback") or {}).items():
            key = variants.get((record["slice_id"], item_id), item_id)
            merged_doc.setdefault("item_feedback", {}).setdefault(key, copy.deepcopy(feedback))
    merged_doc["daypart_coverage"] = coverage
    all_have_options = bool(final_items) and all(isinstance(it.get("item_page"), dict) for it in final_items)
    merged_doc["complete"] = bool(coverage["all_slices_complete"] and all_have_options)
    if isinstance(merged_doc.get("harvest"), dict):
        harvest = copy.deepcopy(merged_doc["harvest"])
        harvest["counts"] = {
            "selected_items": len(final_items),
            "successful_item_pages": sum(1 for it in final_items if isinstance(it.get("item_page"), dict)),
            "failed_item_pages": sum(1 for it in final_items if not isinstance(it.get("item_page"), dict)),
            "pending_item_pages": 0,
        }
        harvest["state"] = "complete" if merged_doc["complete"] else "incomplete"
        merged_doc["harvest"] = harvest

    return compact_doordash_harvest(merged_doc)


# ---------------------------------------------------------------------------
# Sectioned-Menu Merger (Uber Eats & Grubhub)
# ---------------------------------------------------------------------------

def _section_key(provider: str, section: dict[str, Any]) -> tuple[str, str]:
    if provider == "ubereats":
        return (
            str(section.get("menu_uuid") or ""),
            str(section.get("platform_section_id") or section.get("name") or ""),
        )
    return (
        "",
        str(section.get("platform_section_id") or section.get("name") or ""),
    )


def _item_has_complete_options(provider: str, item: dict[str, Any]) -> bool:
    if provider == "ubereats":
        return bool(item.get("option_tree_complete"))
    if provider == "grubhub":
        return item.get("options_capture_status") in ("captured", "confirmed_optionless")
    return bool(item.get("options_tree_complete") or item.get("option_tree_complete"))


def merge_sectioned_slices(
    slices: list[tuple[dict[str, Any], dict[str, Any]]],
    *,
    provider: str,
    primary_slice_id: str | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
) -> dict[str, Any]:
    """Merge 1+ Uber Eats or Grubhub menu slices losslessly across dayparts."""
    if not slices:
        raise ValueError(f"Cannot merge empty {provider} slice list")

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
    primary_expanded = _expand_for_provider(provider, primary_raw)

    if len(ordered) == 1:
        single = copy.deepcopy(primary_expanded)
        sections = (single.get("menu") or {}).get("sections") or []
        ids = set()
        for sec in sections:
            if not isinstance(sec, dict):
                continue
            sec.setdefault("observed_slices", [primary_rec["slice_id"]])
            sec.setdefault("dayparts", [primary_rec["label"]])
            for it in sec.get("items") or []:
                if not isinstance(it, dict):
                    continue
                it.setdefault("observed_slices", [primary_rec["slice_id"]])
                it.setdefault("dayparts", [primary_rec["label"]])
                iid = it.get("platform_item_id") or it.get("item_id") or it.get("id")
                if iid is not None:
                    ids.add(str(iid))
        single["daypart_coverage"] = _build_coverage_summary(
            [primary_rec],
            unique_item_count=len(ids),
            price_variants=[],
            price_drift_slices=[],
            policy=policy,
        )
        return _compact_for_provider(provider, single)

    # Track merged sections preserving discovery order (primary slice first, then additional dayparts)
    merged_sections: dict[tuple[str, str], dict[str, Any]] = {}
    section_items: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    # Global item identity tracker across ALL sections to detect cross-slice price conflicts
    canonical_item_meta: dict[str, tuple[dict[str, Any], str, int | None]] = {}
    price_variants: list[dict[str, Any]] = []
    price_drift_slices: list[str] = []

    for rec, raw_doc in ordered:
        doc = _expand_for_provider(provider, raw_doc)
        sid = rec["slice_id"]
        label = rec["label"]
        for raw_sec in (doc.get("menu") or {}).get("sections") or []:
            if not isinstance(raw_sec, dict):
                continue
            skey = _section_key(provider, raw_sec)
            if skey not in merged_sections:
                sec_copy = {k: copy.deepcopy(v) for k, v in raw_sec.items() if k != "items"}
                sec_copy["observed_slices"] = [sid]
                sec_copy["dayparts"] = [label]
                sec_copy["items"] = []
                merged_sections[skey] = sec_copy
                section_items[skey] = {}
            else:
                merged_sections[skey]["observed_slices"] = _merge_string_list(
                    merged_sections[skey].get("observed_slices") or [], [sid]
                )
                merged_sections[skey]["dayparts"] = _merge_string_list(
                    merged_sections[skey].get("dayparts") or [], [label]
                )

            for raw_item in raw_sec.get("items") or []:
                if not isinstance(raw_item, dict):
                    continue
                source_id = str(
                    raw_item.get("source_item_id")
                    or raw_item.get("platform_item_id")
                    or raw_item.get("item_id")
                    or raw_item.get("id")
                    or ""
                )
                if not source_id:
                    continue
                item = copy.deepcopy(raw_item)
                name = str(item.get("name") or item.get("title") or "").strip()
                price = _sectioned_item_price_cents(item)

                # Resolve effective ID (canonical vs daypart_variant if price differs in same cycle)
                effective_id = source_id
                if source_id not in canonical_item_meta:
                    canonical_item_meta[source_id] = (rec, name, price)
                else:
                    ex_rec, ex_name, ex_price = canonical_item_meta[source_id]
                    if ex_name != name or ex_price != price:
                        if _is_same_cycle_variant(ex_rec, rec, policy):
                            effective_id = f"{source_id}@{sid}"
                            item["platform_item_id"] = effective_id
                            item["source_item_id"] = effective_id
                            item["canonical_source_item_id"] = source_id
                            item["daypart_variant"] = True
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
                            # Cross-cycle price drift: keep fresher price/name, flag older slice
                            price_drift_slices.append(sid)
                            if ex_price is not None and "price_minor_units" in item:
                                item["price_minor_units"] = ex_price
                            if ex_name:
                                item["name"] = ex_name

                bucket = section_items[skey]
                if effective_id not in bucket:
                    if not item.get("daypart_variant"):
                        item.setdefault("source_item_id", source_id)
                    item["observed_slices"] = [sid]
                    item["dayparts"] = [label]
                    bucket[effective_id] = item
                else:
                    existing = bucket[effective_id]
                    _retain_item_feedback(existing, item)
                    existing["observed_slices"] = _merge_string_list(existing.get("observed_slices") or [], [sid])
                    existing["dayparts"] = _merge_string_list(existing.get("dayparts") or [], [label])
                    if not _item_has_complete_options(provider, existing) and _item_has_complete_options(provider, item):
                        for opt_key in (
                            "options", "options_capture_status", "option_tree_complete", "options_tree_complete",
                            "options_scope", "options_capture_method", "options_raw_artifact",
                            "options_request_context", "options_item_pricing",
                            "options_resolved_subsection_uuid", "options_base_price_minor_units",
                        ):
                            if opt_key in item:
                                existing[opt_key] = item[opt_key]

    final_sections: list[dict[str, Any]] = []
    unique_ids: set[str] = set()
    for skey, sec in merged_sections.items():
        items_list = list(section_items[skey].values())
        sec["items"] = items_list
        final_sections.append(sec)
        for it in items_list:
            unique_ids.add(str(it.get("platform_item_id") or it.get("item_id") or it.get("id")))

    coverage = _build_coverage_summary(
        [rec for rec, _ in ordered],
        unique_item_count=len(unique_ids),
        price_variants=price_variants,
        price_drift_slices=price_drift_slices,
        policy=policy,
    )

    merged_doc = copy.deepcopy(primary_expanded)
    merged_doc.setdefault("menu", {})["sections"] = final_sections
    _retain_store_rating(merged_doc, ordered)
    merged_doc["daypart_coverage"] = coverage
    if isinstance(merged_doc.get("extraction_notes"), dict):
        notes = copy.deepcopy(merged_doc["extraction_notes"])
        notes["daypart_merged"] = True
        notes["daypart_slice_count"] = coverage["slice_count"]
        notes["complete"] = bool(coverage["all_slices_complete"])
        merged_doc["extraction_notes"] = notes

    return _compact_for_provider(provider, merged_doc)


def publish_merged_slice(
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
    authoritative_menu_ids: set[str] | list[str] | None = None,
    policy: RecheckPolicy = DEFAULT_POLICY,
    writer: Any = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Upsert one slice into the daypart ledger, merge all active slices, and atomically publish.

    Returns ``(merged_document, write_receipt, updated_ledger)``.
    """
    clean_scope = _validate_scope(scope)
    provider = clean_scope["provider"]
    ledger = upsert_slice(
        output_path,
        scope=clean_scope,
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
    if provider == "doordash":
        merged = merge_doordash_slices(active_slices, primary_slice_id=slice_id, policy=policy)
    else:
        merged = merge_sectioned_slices(active_slices, provider=provider, primary_slice_id=slice_id, policy=policy)
    write_fn = writer if writer is not None else atomic_json
    receipt = write_fn(output_path, merged)
    return merged, receipt, ledger


def infer_live_window_slice(
    observed_at: str | datetime,
    *,
    timezone_name: str = "America/Detroit",
    menu_id: str | None = None,
) -> tuple[str, str, str]:
    """Derive a deterministic slice_id, kind, and human label for an unscheduled live pass.

    When a store has an explicit menu_id (DoorDash multi-menu), pass ``menu_id``
    only when multiple menus exist; otherwise bucket by daypart period so a
    Lunch pass and a Dinner pass occupy distinct slices and merge cleanly!
    """
    obs_utc = parse_utc(observed_at) or datetime.now(timezone.utc)
    try:
        from zoneinfo import ZoneInfo
        local = obs_utc.astimezone(ZoneInfo(timezone_name))
    except Exception:
        local = obs_utc
    mins = local.hour * 60 + local.minute
    if mins < 11 * 60:
        bucket, bucket_label = "breakfast", "Breakfast / Morning"
    elif mins < 15 * 60:
        bucket, bucket_label = "lunch", "Lunch / Midday"
    elif mins < 17 * 60:
        bucket, bucket_label = "afternoon", "Afternoon / Happy Hour"
    elif mins < 21 * 60:
        bucket, bucket_label = "dinner", "Dinner / Evening"
    else:
        bucket, bucket_label = "late_night", "Late Night"

    if menu_id:
        return (f"menu:{menu_id}:{bucket}", "window", f"Menu {menu_id} ({bucket_label})")
    return (f"live:{bucket}", "live", f"Live {bucket_label}")
