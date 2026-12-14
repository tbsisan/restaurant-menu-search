#!/usr/bin/env python3
"""Benchmark OpenRouter System-One decision models on ambiguous restaurant branch matches.

Evaluates the 7-model decision panel (from ~/Projects/clothing-sales/popup-decisions):
  - typesafe/jev-1.14
  - liquid/d1.2
  - liquid/d1.3-ultra
  - respan/span-02
  - perplexity/pplx-decider-v1.3:free
  - google/gemini-decision-1
  - openai/gpt-6-luna-decisions

Supports two datasets:
  1. ``offline-review`` (default): all 155 decided pairs in
     ``external-data/branch-matching/offline-pair-review.csv`` (69 same, 86 different),
     scored head-to-head against the classical calibrated branch-probability model's
     held-out predictions (``artifacts/restaurant-branch-probabilities/offline-review-predictions.csv``),
     plus a combined hybrid policy (classical model outside borderline + decision model inside).
  2. ``registry-ambiguous``: live borderline pairs from
     ``external-data/derived-untracked/master-registry/ambiguous-links-review.jsonl``
     (e.g. ``--band 90-99% --band chain_ambiguous``).

Dry-run is the default (assembles request manifest without network calls).
Pass ``--run`` with ``OPENROUTER_API_KEY`` in the environment to execute live requests.
"""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import csv
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import random
import statistics
import sys
import time
from typing import Any

import requests

SCRIPTS_DIR = Path(__file__).resolve().parent
ROOT = SCRIPTS_DIR.parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from branch_probability_data import SOURCE_FILES, listings, metres  # noqa: E402
from compare_overture_osm import normalized  # noqa: E402
from master_registry.closures import (  # noqa: E402
    classify_foursquare_closure,
    classify_google_closure,
    classify_osm_closure,
    classify_overture_closure,
)
from master_registry.loaders import DEFAULT_PATHS, _load_google_fleet_receipts, _load_jsonl  # noqa: E402
from restaurant_address_matching import compare_streets  # noqa: E402


DECISIONS_URL = "https://openrouter.ai/api/alpha/decisions"

DECISION_PANEL: tuple[str, ...] = (
    "typesafe/jev-1.14",
    "liquid/d1.2",
    "liquid/d1.3-ultra",
    "respan/span-02",
    "perplexity/pplx-decider-v1.3:free",
    "google/gemini-decision-1",
    "openai/gpt-6-luna-decisions",
)

OFFLINE_REVIEW_CSV = ROOT / "external-data/branch-matching/offline-pair-review.csv"
OFFLINE_PREDICTIONS_CSV = ROOT / "artifacts/restaurant-branch-probabilities/offline-review-predictions.csv"
REGISTRY_AMBIGUOUS_JSONL = ROOT / "external-data/derived-untracked/master-registry/ambiguous-links-review.jsonl"
REGISTRY_MAIN_JSONL = ROOT / "external-data/derived-untracked/master-registry/downriver-master-registry.jsonl"
DEFAULT_OUT_DIR = ROOT / "external-data/derived-untracked/master-registry/decision-benchmark"


QUESTIONS_SINGLE_NOUL: dict[str, Any] = {
    "same_branch": {
        "type": "noul",
        "instructions": (
            "Do `left` and `right` describe the same public-facing restaurant or food operation at the same physical branch? "
            "Count spelling variants, abbreviations, missing subtitles or city suffixes, punctuation differences, and minor pin "
            "or suite offsets at the same premises as the same branch. "
            "Do NOT count distinct businesses or host/tenant operations sharing an address or building (for example a cafe inside "
            "an office center, a food counter inside a gas station vs the gas station/store itself, or a virtual brand vs its host kitchen), "
            "a successor restaurant that replaced a closed earlier business at the same address, or two different branches of the same brand "
            "at different street addresses. "
            "Note: if `computed_signals.shared_phone_uniqueness` starts with `shared_across_`, the shared phone number is a campus, museum, "
            "airport, hotel, or multi-tenant switchboard shared by multiple differently named venues and is NOT evidence that two differently "
            "named venues are the same restaurant."
        ),
        "criteria": {
            "true": "Same public-facing food operation at the same physical branch.",
            "false": "Different businesses, distinct co-located host/tenant operations, a replacement/successor business, or different branches of the same brand.",
        },
    }
}

QUESTIONS_WITH_CHOICE: dict[str, Any] = {
    **QUESTIONS_SINGLE_NOUL,
    "relationship": {
        "type": "choice",
        "instructions": "Which relationship best describes `left` and `right` based on the provided catalog fields and computed signals?",
        "criteria": {
            "same_branch": "Same public-facing operation at the same physical branch (allowing minor name/spelling/subtitle differences or small pin offsets).",
            "colocated_distinct": "Distinct businesses or host/tenant operations sharing an address or building (e.g. cafe vs office building, counter vs gas station, virtual brand vs host).",
            "successor_or_rebrand": "Different restaurant operating at the same address at a different time (e.g. an older closed business replaced by a newer tenant).",
            "different_branch_same_brand": "Same restaurant brand or a moved restaurant at two different physical street addresses/locations.",
            "unrelated": "Unrelated businesses at nearby or different locations.",
        },
    },
}


def _fingerprint(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _valid_prob(v: Any) -> bool:
    return type(v) in (int, float) and math.isfinite(v) and 0.0 <= float(v) <= 1.0


def _load_enriched_base_catalogs() -> dict[str, dict[str, Any]]:
    """Load all 4 base spatial catalogs with rich category, food-flag, and closure metadata."""
    by_key: dict[str, dict[str, Any]] = {}

    # 1. Start from branch_probability_data.listings so keys & parsed street match offline-pair-review.csv 100%
    base_listings = {}
    for src, path in SOURCE_FILES.items():
        for rec in listings(src, path):
            base_listings[rec.key] = rec
            by_key[rec.key] = {
                "key": rec.key,
                "source": rec.source,
                "name": rec.name,
                "street": rec.street,
                "city": rec.city,
                "lat": round(rec.lat, 6),
                "lon": round(rec.lon, 6),
                "phones": sorted(rec.phones),
                "websites": sorted(rec.pages),
                "brand": rec.brand or None,
                "is_food": rec.food,
                "categories": [],
                "cuisines": [],
                "closure_status": "unknown",
                "closure_signals": [],
                "date_closed": None,
                "date_refreshed": None,
            }

    # 2. Enrich Google Maps with categories + provider-fleet closure status
    fleet = _load_google_fleet_receipts(DEFAULT_PATHS["google_fleet_results"])
    for row in _load_jsonl(DEFAULT_PATHS["google"]):
        key = f"google:{row.get('listing_id')}"
        if key not in by_key:
            continue
        fr = (fleet.get(str(row.get("listing_id"))) or {}).get("result")
        cst, csig = classify_google_closure(fleet_result=fr)
        by_key[key]["categories"] = [str(c) for c in (row.get("categories") or []) if c][:6]
        by_key[key]["primary_category"] = row.get("primary_category")
        by_key[key]["closure_status"] = cst
        by_key[key]["closure_signals"] = csig

    # 3. Enrich Overture with taxonomy + operating_status
    for row in _load_jsonl(DEFAULT_PATHS["overture_food"]):
        key = f"overture:{row.get('id')}"
        if key not in by_key:
            continue
        props = row.get("properties") or {}
        cst, csig = classify_overture_closure(props)
        tax = props.get("taxonomy") or {}
        cats = [str(x) for x in ([tax.get("primary")] + list(tax.get("hierarchy") or [])) if x]
        by_key[key]["categories"] = list(dict.fromkeys(cats))[:6]
        by_key[key]["closure_status"] = cst
        by_key[key]["closure_signals"] = csig

    # 4. Enrich OSM with raw tags & lifecycle/closure signals
    for row in _load_jsonl(DEFAULT_PATHS["osm_restaurants"]):
        key = f"osm:{row.get('type')}/{row.get('id')}"
        if key not in by_key:
            continue
        tags = row.get("tags") or {}
        cst, csig = classify_osm_closure(tags)
        by_key[key]["closure_status"] = cst
        by_key[key]["closure_signals"] = csig
        cats = [f"{k}={tags[k]}" for k in ("amenity", "shop", "cuisine", "building") if tags.get(k)]
        by_key[key]["categories"] = cats

    # 5. Enrich Foursquare with categories, date_closed, and date_refreshed
    fsq_path = DEFAULT_PATHS["foursquare"]
    if fsq_path.exists():
        with fsq_path.open(encoding="utf-8", errors="replace") as f:
            for row in csv.DictReader(f):
                key = f"foursquare:{row.get('fsq_place_id')}"
                if key not in by_key:
                    continue
                cst, csig = classify_foursquare_closure(row)
                cat_raw = str(row.get("fsq_category_labels") or "").strip("[]'\" ")
                by_key[key]["categories"] = [c.strip(" '\"") for c in cat_raw.split(",") if c.strip(" '\"")] [:4] if cat_raw else []
                by_key[key]["closure_status"] = cst
                by_key[key]["closure_signals"] = csig
                by_key[key]["date_closed"] = (row.get("date_closed") or "").strip() or None
                by_key[key]["date_refreshed"] = (row.get("date_refreshed") or "").strip() or None

    return by_key, base_listings


def _format_side(rec: dict[str, Any]) -> dict[str, Any]:
    out = {
        "source": rec.get("source"),
        "name": rec.get("name"),
        "street": rec.get("street") or None,
        "city": rec.get("city") or None,
        "is_food_listing": rec.get("is_food", True),
        "categories": rec.get("categories") or [],
        "cuisines": rec.get("cuisines") or [],
        "phones": rec.get("phones") or [],
        "websites": rec.get("websites") or [],
        "brand": rec.get("brand") or None,
        "closure_status": rec.get("closure_status") or "unknown",
        "date_closed": rec.get("date_closed") or None,
        "date_refreshed": rec.get("date_refreshed") or None,
    }
    if rec.get("primary_category"):
        out["primary_category"] = rec["primary_category"]
    if rec.get("closure_signals"):
        out["closure_signals"] = rec["closure_signals"]
    return {k: v for k, v in out.items() if v not in (None, [], "")}


def _compute_phone_distinct_name_counts(by_key: dict[str, dict[str, Any]]) -> dict[str, int]:
    """Return max count of distinct normalized venue names sharing each phone within any single catalog.

    Counting distinct normalized names per source avoids mistaking a duplicate entry for the *same*
    restaurant (e.g. two Foursquare rows both named 'Gus & Us Grill') for a campus/airport/museum
    or multi-tenant switchboard (e.g. Greenfield Village 313-982-6001 shared by 6-7 distinct venues,
    DTW airport 734-229-0616 shared by 10 distinct venues, or strip-mall 313-908-2100 shared by 2).
    """
    per_phone_src_names: dict[str, dict[str, set[str]]] = {}
    for rec in by_key.values():
        src = str(rec.get("source") or "")
        nk = normalized(str(rec.get("name") or ""))
        if not nk:
            continue
        for ph in rec.get("phones") or ():
            by_src = per_phone_src_names.setdefault(str(ph), {})
            by_src.setdefault(src, set()).add(nk)
    return {
        ph: max((len(names) for names in by_src.values()), default=0)
        for ph, by_src in per_phone_src_names.items()
    }


def _build_pair_state(
    left: dict[str, Any],
    right: dict[str, Any],
    left_bl: Any,
    right_bl: Any,
    phone_distinct_counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    dist_m = round(metres(left_bl, right_bl), 1)
    same_num = None
    same_street = None
    if left_bl.addr.number and right_bl.addr.number:
        same_num = (left_bl.addr.number == right_bl.addr.number) or compare_streets(left_bl.street, right_bl.street).letter_as_unit
    if left_bl.addr.name and right_bl.addr.name:
        same_street = left_bl.addr.name == right_bl.addr.name
    left_phones = set(left_bl.phones) | set(left.get("phones") or ())
    right_phones = set(right_bl.phones) | set(right.get("phones") or ())
    shared_phones = left_phones & right_phones
    shared_phone = bool(shared_phones) if (left_phones and right_phones) else None
    shared_phone_uniqueness: str | None = None
    if shared_phones and phone_distinct_counts is not None:
        max_venues = max((phone_distinct_counts.get(ph, 1) for ph in shared_phones), default=1)
        shared_phone_uniqueness = "unique" if max_venues <= 1 else f"shared_across_{max_venues}_distinct_names"

    left_doms = {u.split("/")[0] for u in left_bl.pages}
    right_doms = {u.split("/")[0] for u in right_bl.pages}
    shared_web = bool(left_doms & right_doms) if (left_doms and right_doms) else None

    signals: dict[str, Any] = {
        "pin_distance_meters": dist_m,
        "exact_normalized_name_match": bool(normalized(left["name"]) == normalized(right["name"])),
        "same_house_number": same_num,
        "same_street_name": same_street,
        "shared_phone": shared_phone,
        "shared_website_domain": shared_web,
    }
    if shared_phone_uniqueness is not None:
        signals["shared_phone_uniqueness"] = shared_phone_uniqueness

    return {
        "left": _format_side(left),
        "right": _format_side(right),
        "computed_signals": signals,
    }


def _load_offline_review_items() -> list[dict[str, Any]]:
    by_key, base_listings = _load_enriched_base_catalogs()
    phone_distinct_counts = _compute_phone_distinct_name_counts(by_key)
    preds_by_id: dict[str, dict[str, Any]] = {}
    with OFFLINE_PREDICTIONS_CSV.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            preds_by_id[row["sample_id"]] = row

    items: list[dict[str, Any]] = []
    with OFFLINE_REVIEW_CSV.open(encoding="utf-8") as f:
        for row in csv.DictReader(f):
            if row["judgment"] not in ("same", "different"):
                continue
            sid = row["sample_id"]
            l_id, r_id = row["left_id"], row["right_id"]
            if l_id not in by_key or r_id not in by_key:
                continue
            pred = preds_by_id.get(sid) or {}
            held_p = float(pred["held_out_probability"]) if pred.get("held_out_probability") else None
            weight = float(pred["sampling_weight"]) if pred.get("sampling_weight") else 1.0
            items.append(
                {
                    "id": sid,
                    "stratum": row["stratum"],
                    "left_id": l_id,
                    "right_id": r_id,
                    "left_name": row["left_name"],
                    "right_name": row["right_name"],
                    "label": 1 if row["judgment"] == "same" else 0,
                    "judgment": row["judgment"],
                    "review_basis": row["review_basis"],
                    "classical_prob": held_p,
                    "weight": weight,
                    "state": _build_pair_state(
                        by_key[l_id],
                        by_key[r_id],
                        base_listings[l_id],
                        base_listings[r_id],
                        phone_distinct_counts=phone_distinct_counts,
                    ),
                }
            )
    return items


def _load_registry_ambiguous_items(bands: list[str], limit: int | None = None) -> list[dict[str, Any]]:
    """Build decision-model states for live ambiguous pairs from Master Registry."""
    # Load all source records from downriver-master-registry.jsonl + enriched base catalogs
    by_key, base_listings = _load_enriched_base_catalogs()
    for venue in _load_jsonl(REGISTRY_MAIN_JSONL):
        for sr in venue.get("source_records") or []:
            k = sr["key"]
            if k not in by_key:
                by_key[k] = {
                    "key": k,
                    "source": sr["source"],
                    "name": sr["name"],
                    "street": sr.get("street") or "",
                    "city": sr.get("city") or "",
                    "lat": sr.get("lat"),
                    "lon": sr.get("lon"),
                    "phones": venue.get("phones") or [],
                    "websites": [],
                    "brand": sr.get("chain_canonical"),
                    "is_food": True,
                    "categories": venue.get("categories") or [],
                    "cuisines": venue.get("cuisines") or [],
                    "closure_status": sr.get("closure_status") or "unknown",
                    "closure_signals": sr.get("closure_signals") or [],
                    "date_closed": sr.get("date_closed"),
                    "date_refreshed": sr.get("date_refreshed"),
                }
                from branch_probability_data import Listing
                base_listings[k] = Listing(
                    key=k,
                    source=sr["source"],
                    name=sr["name"],
                    street=sr.get("street") or "",
                    city=sr.get("city") or "",
                    lat=float(sr.get("lat") or 0.0),
                    lon=float(sr.get("lon") or 0.0),
                    phones=frozenset(venue.get("phones") or ()),
                    pages=frozenset(),
                )

    phone_distinct_counts = _compute_phone_distinct_name_counts(by_key)
    band_set = set(bands)
    items: list[dict[str, Any]] = []
    for idx, row in enumerate(_load_jsonl(REGISTRY_AMBIGUOUS_JSONL)):
        if band_set and row.get("band") not in band_set:
            continue
        l_id, r_id = row["left_key"], row["right_key"]
        if l_id not in by_key or r_id not in by_key:
            continue
        items.append(
            {
                "id": f"reg-{idx:04d}",
                "stratum": row["band"],
                "left_id": l_id,
                "right_id": r_id,
                "left_name": row["left_name"],
                "right_name": row["right_name"],
                "label": None,
                "judgment": None,
                "review_basis": row.get("reason"),
                "classical_prob": row.get("probability"),
                "weight": 1.0,
                "state": _build_pair_state(
                    by_key[l_id],
                    by_key[r_id],
                    base_listings[l_id],
                    base_listings[r_id],
                    phone_distinct_counts=phone_distinct_counts,
                ),
            }
        )
        if limit is not None and len(items) >= limit:
            break
    return items


def _assess_response(raw: dict[str, Any], *, expect_choice: bool) -> tuple[float | None, str | None, dict[str, float] | None, str]:
    """Strictly validate OpenRouter Decisions API response without silent repair."""
    ans = raw.get("answers")
    if not isinstance(ans, dict):
        return None, None, None, "invalid_answers_dict"
    noul_obj = ans.get("same_branch")
    if not isinstance(noul_obj, dict) or noul_obj.get("type") != "noul" or not _valid_prob(noul_obj.get("noul")):
        return None, None, None, "invalid_noul"
    prob = float(noul_obj["noul"])
    if not expect_choice:
        return prob, None, None, "ok"
    ch_obj = ans.get("relationship")
    if not isinstance(ch_obj, dict) or ch_obj.get("type") != "choice" or not isinstance(ch_obj.get("choice"), str):
        return prob, None, None, "invalid_choice"
    probs = ch_obj.get("probabilities")
    if isinstance(probs, dict):
        probs = {str(k): float(v) for k, v in probs.items() if _valid_prob(v)}
    else:
        probs = None
    return prob, ch_obj["choice"], probs, "ok"


def _compute_auc(rows: list[tuple[float, int]]) -> float | None:
    pos = [p for p, y in rows if y == 1]
    neg = [p for p, y in rows if y == 0]
    if not pos or not neg:
        return None
    wins = 0.0
    for pp in pos:
        for pn in neg:
            if pp > pn:
                wins += 1.0
            elif pp == pn:
                wins += 0.5
    return wins / (len(pos) * len(neg))


def _evaluate_predictions(
    items: list[dict[str, Any]],
    preds_by_id: dict[str, dict[str, Any]],
    *,
    threshold: float = 0.5,
) -> dict[str, Any]:
    labeled = [x for x in items if x["label"] is not None]
    ok_rows = []
    status_counts = Counter()
    latencies = []
    total_cost = 0.0
    for x in items:
        rec = preds_by_id.get(x["id"])
        if not rec:
            status_counts["missing"] += 1
            continue
        status_counts[rec["status"]] += 1
        cost = (rec.get("raw") or {}).get("usage", {}).get("cost")
        if isinstance(cost, (int, float)):
            total_cost += float(cost)
        if rec["status"] == "ok" and _valid_prob(rec.get("probability")):
            latencies.append(float(rec.get("seconds") or 0.0))
            if x["label"] is not None:
                ok_rows.append((x, float(rec["probability"]), rec.get("choice")))

    tp = fp = tn = fn = 0
    brier_num = 0.0
    wbrier_num = 0.0
    wbrier_den = 0.0
    hi_90_same = hi_90_diff = 0
    hi_95_same = hi_95_diff = 0
    for x, p, _ in ok_rows:
        y = x["label"]
        w = x["weight"]
        pred = 1 if p >= threshold else 0
        if pred == 1 and y == 1:
            tp += 1
        elif pred == 1 and y == 0:
            fp += 1
        elif pred == 0 and y == 0:
            tn += 1
        else:
            fn += 1
        brier_num += (p - y) ** 2
        wbrier_num += w * ((p - y) ** 2)
        wbrier_den += w
        if p >= 0.90:
            if y == 1:
                hi_90_same += 1
            else:
                hi_90_diff += 1
        if p >= 0.95:
            if y == 1:
                hi_95_same += 1
            else:
                hi_95_diff += 1

    n = len(ok_rows)
    acc = (tp + tn) / n if n else None
    prec = tp / (tp + fp) if (tp + fp) else None
    rec_s = tp / (tp + fn) if (tp + fn) else None
    f1 = (2 * prec * rec_s / (prec + rec_s)) if (prec and rec_s) else None
    auc = _compute_auc([(p, x["label"]) for x, p, _ in ok_rows]) if n else None
    return {
        "attempted": len(items),
        "returned_ok": status_counts["ok"],
        "labeled_ok": n,
        "status_counts": dict(status_counts),
        "accuracy": round(acc, 4) if acc is not None else None,
        "precision": round(prec, 4) if prec is not None else None,
        "recall": round(rec_s, 4) if rec_s is not None else None,
        "f1": round(f1, 4) if f1 is not None else None,
        "auc": round(auc, 4) if auc is not None else None,
        "brier": round(brier_num / n, 5) if n else None,
        "weighted_brier": round(wbrier_num / wbrier_den, 5) if wbrier_den else None,
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "p_ge_090_same_diff": f"{hi_90_same}/{hi_90_same + hi_90_diff}",
        "p_ge_095_same_diff": f"{hi_95_same}/{hi_95_same + hi_95_diff}",
        "median_ms": round(statistics.median(latencies) * 1000, 1) if latencies else None,
        "total_usd": round(total_cost, 6),
    }


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", choices=("offline-review", "registry-ambiguous"), default="offline-review")
    ap.add_argument("--band", action="append", default=None, help="Filter registry-ambiguous bands (repeatable)")
    ap.add_argument("--model", action="append", default=None, help="Model ID (repeatable; defaults to all 7 decision models)")
    ap.add_argument("--with-choice", action="store_true", help="Also ask a parallel Choice question for semantic relationship type")
    ap.add_argument("--smoke", action="store_true", help="Run only 2 representative pairs (1 same, 1 hard different)")
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--retry", action="store_true", help="Retry cached transient failures once")
    ap.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    ap.add_argument("--run", action="store_true", help="Execute live OpenRouter API calls (dry-run by default)")
    args = ap.parse_args(argv)

    models = args.model or list(DECISION_PANEL)
    questions = QUESTIONS_WITH_CHOICE if args.with_choice else QUESTIONS_SINGLE_NOUL

    if args.dataset == "offline-review":
        items = _load_offline_review_items()
        if args.smoke:
            # Pick Dearborn Atrium Cafe vs Office Center (hard false-positive in classical model!) + a real same pair
            atrium = [x for x in items if "Atrium" in x["left_name"] or "Atrium" in x["right_name"]]
            sames = [x for x in items if x["label"] == 1 and x["classical_prob"] is not None and 0.3 <= x["classical_prob"] <= 0.95]
            items = (atrium[:1] + sames[:1]) or items[:2]
        elif args.limit is not None:
            items = items[: args.limit]
    else:
        bands = args.band or ["90-99%", "chain_ambiguous"]
        items = _load_registry_ambiguous_items(bands, limit=2 if args.smoke else args.limit)

    run_tag = f"{args.dataset}{'-choice' if args.with_choice else '-noul'}{'-smoke' if args.smoke else ''}"
    out_dir = args.out_dir / run_tag
    out_dir.mkdir(parents=True, exist_ok=True)

    manifest = {
        "endpoint": DECISIONS_URL,
        "dataset": args.dataset,
        "run_tag": run_tag,
        "models": models,
        "item_count": len(items),
        "total_requests": len(items) * len(models),
        "with_choice": args.with_choice,
        "questions": questions,
        "sample_state": items[0]["state"] if items else None,
    }
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    if not args.run:
        print(f"DRY RUN: wrote manifest to {manifest_path}")
        print(f"  dataset={args.dataset}, items={len(items)}, models={len(models)}, planned_requests={len(items) * len(models)}")
        print("  Pass --run with OPENROUTER_API_KEY in env to execute live calls.")
        return 0

    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY is not set in environment.")

    def _call_one(job: tuple[str, dict[str, Any]]) -> str:
        model_id, item = job
        mdir = out_dir / "raw" / model_id.replace("/", "__").replace(":", "_")
        mdir.mkdir(parents=True, exist_ok=True)
        out_file = mdir / f"{item['id']}.json"
        req_hash = _fingerprint([DECISIONS_URL, model_id, questions, item["state"]])
        if out_file.exists():
            old = json.loads(out_file.read_text(encoding="utf-8"))
            if old.get("hash") == req_hash:
                if not args.retry or old.get("status") not in ("ReadTimeout", "ConnectTimeout", "http429", "http502", "http503"):
                    return "cached"
                arch = mdir / "attempts"
                arch.mkdir(exist_ok=True)
                out_file.rename(arch / out_file.name)

        payload = {"model": model_id, "state": item["state"], "questions": questions}
        rec: dict[str, Any] = {
            "model": model_id,
            "id": item["id"],
            "hash": req_hash,
            "time": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        t0 = time.monotonic()
        try:
            resp = requests.post(
                DECISIONS_URL,
                json=payload,
                headers={"Authorization": f"Bearer {api_key}"},
                timeout=(20, 45),
                allow_redirects=False,
            )
            rec["http"] = resp.status_code
            try:
                raw = resp.json()
            except ValueError:
                raw = {"non_json_body": resp.text[:500]}
            rec["raw"] = raw
            if resp.status_code == 200 and isinstance(raw, dict):
                prob, ch, ch_probs, st = _assess_response(raw, expect_choice=args.with_choice)
                rec["probability"] = prob
                rec["choice"] = ch
                rec["choice_probabilities"] = ch_probs
                rec["status"] = st
            else:
                rec["status"] = f"http{resp.status_code}"
        except requests.RequestException as exc:
            rec["status"] = type(exc).__name__
        rec["seconds"] = round(time.monotonic() - t0, 4)
        text = json.dumps(rec, ensure_ascii=False)
        assert api_key not in text
        tmp = out_file.with_suffix(".tmp")
        tmp.write_text(text + "\n", encoding="utf-8")
        tmp.replace(out_file)
        if args.smoke:
            cost = (rec.get("raw") or {}).get("usage", {}).get("cost")
            print(
                f"  [smoke] {model_id:34s} {item['id']:8s} label={item['judgment']} "
                f"status={rec['status']:8s} p={rec.get('probability')} choice={rec.get('choice')} "
                f"{rec['seconds']*1000:.0f}ms cost={cost}",
                flush=True,
            )
        return rec["status"]

    jobs = [(m, x) for x in items for m in models]
    random.Random(511).shuffle(jobs)
    print(f"Running {len(jobs)} OpenRouter decision calls ({len(items)} pairs x {len(models)} models) ...", flush=True)
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        statuses = Counter(ex.map(_call_one, jobs))
    print("Call status counts:", dict(statuses), flush=True)

    # Load all saved results and score every model + classical baseline + hybrid combo
    summary_rows: list[dict[str, Any]] = []

    if args.dataset == "offline-review":
        # Classical held-out baseline on the exact same 155 items
        classical_preds = {
            x["id"]: {"status": "ok", "probability": x["classical_prob"], "seconds": 0.0, "raw": {}}
            for x in items
            if x["classical_prob"] is not None
        }
        c_metrics = _evaluate_predictions(items, classical_preds, threshold=0.5)
        summary_rows.append({"model": "CLASSICAL (branch_probability_model held-out)", **c_metrics})

    per_model_preds: dict[str, dict[str, dict[str, Any]]] = {}
    for m in models:
        mdir = out_dir / "raw" / m.replace("/", "__").replace(":", "_")
        preds = {}
        for x in items:
            p = mdir / f"{x['id']}.json"
            if p.exists():
                preds[x["id"]] = json.loads(p.read_text(encoding="utf-8"))
        per_model_preds[m] = preds
        metrics = _evaluate_predictions(items, preds, threshold=0.5)
        summary_rows.append({"model": m, **metrics})

        # Also score hybrid policy: classical when p < 0.10 or p >= 0.99, decision model inside [0.10, 0.99)
        if args.dataset == "offline-review":
            hyb_preds = {}
            for x in items:
                cp = x["classical_prob"]
                mp = preds.get(x["id"])
                if cp is not None and (cp < 0.10 or cp >= 0.99):
                    hyb_preds[x["id"]] = {"status": "ok", "probability": cp, "seconds": 0.0, "raw": {}}
                elif mp and mp.get("status") == "ok":
                    hyb_preds[x["id"]] = mp
                elif cp is not None:
                    hyb_preds[x["id"]] = {"status": "ok", "probability": cp, "seconds": 0.0, "raw": {}}
            h_metrics = _evaluate_predictions(items, hyb_preds, threshold=0.5)
            summary_rows.append({"model": f"HYBRID(classical + {m} on 0.10-0.99)", **h_metrics})

    # Save summary JSON + CSV + per-pair comparison JSONL
    (out_dir / "summary.json").write_text(json.dumps(summary_rows, indent=2) + "\n", encoding="utf-8")
    csv_cols = [
        "model", "attempted", "returned_ok", "accuracy", "precision", "recall", "f1", "auc",
        "brier", "weighted_brier", "tp", "fp", "tn", "fn", "p_ge_090_same_diff", "p_ge_095_same_diff",
        "median_ms", "total_usd",
    ]
    with (out_dir / "summary.csv").open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=csv_cols, extrasaction="ignore")
        w.writeheader()
        for r in summary_rows:
            w.writerow(r)

    # Save side-by-side per-pair predictions
    pair_rows = []
    for x in items:
        row = {
            "id": x["id"],
            "stratum": x["stratum"],
            "left_id": x["left_id"],
            "right_id": x["right_id"],
            "left_name": x["left_name"],
            "right_name": x["right_name"],
            "judgment": x["judgment"],
            "classical_prob": x["classical_prob"],
            "pin_m": x["state"]["computed_signals"]["pin_distance_meters"],
            "models": {
                m: {
                    "status": (per_model_preds[m].get(x["id"]) or {}).get("status"),
                    "p": (per_model_preds[m].get(x["id"]) or {}).get("probability"),
                    "choice": (per_model_preds[m].get(x["id"]) or {}).get("choice"),
                }
                for m in models
            },
        }
        pair_rows.append(row)
    with (out_dir / "pair-predictions.jsonl").open("w", encoding="utf-8") as f:
        for r in pair_rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    print("\n=== BENCHMARK SUMMARY ===")
    for r in summary_rows:
        if not r["model"].startswith("HYBRID"):
            print(
                f"  {r['model']:46s} | ok={r['returned_ok']:3d}/{r['attempted']:3d} | "
                f"acc={r['accuracy']} | prec={r['precision']} rec={r['recall']} | auc={r['auc']} | "
                f"brier={r['brier']} (w={r['weighted_brier']}) | p>=.90:{r['p_ge_090_same_diff']} | "
                f"{r['median_ms']}ms | ${r['total_usd']:.5f}"
            )
    if args.dataset == "offline-review":
        print("\n=== HYBRID (Classical outside [0.10,0.99) + Decision model inside [0.10,0.99)) ===")
        for r in summary_rows:
            if r["model"].startswith("HYBRID"):
                print(
                    f"  {r['model']:62s} | acc={r['accuracy']} | prec={r['precision']} rec={r['recall']} | "
                    f"brier={r['brier']} (w={r['weighted_brier']}) | fp={r['fp']} fn={r['fn']}"
                )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
