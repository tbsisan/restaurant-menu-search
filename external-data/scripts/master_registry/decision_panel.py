"""Cached 3-model OpenRouter System-One decision panel for Master Registry ambiguity resolution.

Panel design (empirically calibrated on all 155 labeled offline-pair-review pairs):
  - Primary consensus pair (both 155/155 = 100.0% accuracy with shared_phone_uniqueness):
      * ``liquid/d1.3-ultra``
      * ``perplexity/pplx-decider-v1.3:free``
  - Third guard voice (154/155 = 99.35%, 0 FP; clean gap 0.24 max-different vs 0.48 min-same):
      * ``typesafe/jev-1.14``

Consensus rules (applied offline from cached ledger; live calls require explicit opt-in):
  - ``merge``: both primary models return ``ok`` with ``p >= 0.90`` and ``choice == "same_branch"``,
    AND guard model returns ``ok`` with ``p >= 0.35`` (blocks merge if guard strongly disagrees).
  - ``reject``: both primary models return ``ok`` with ``p <= 0.15``,
    AND guard model returns ``ok`` with ``p <= 0.35``.
  - ``review``: any model error, disagreement, or intermediate score stays in the human queue.

Cache records are keyed by ``(pair_key, state_sha256, model)`` so repeated registry builds
cost $0 on unchanged pairs while automatically re-evaluating any pair whose fields change.
"""
from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import random
import time
from typing import Any

import requests

from branch_probability_data import metres
from compare_overture_osm import normalized
from restaurant_address_matching import compare_streets

from .models import SourceRecord


DECISIONS_URL = "https://openrouter.ai/api/alpha/decisions"
PANEL_SCHEMA_VERSION = "v1-phone-uniqueness-3model"

PRIMARY_MODELS: tuple[str, str] = (
    "liquid/d1.3-ultra",
    "perplexity/pplx-decider-v1.3:free",
)
GUARD_MODEL: str = "typesafe/jev-1.14"
DEFAULT_PANEL_MODELS: tuple[str, ...] = PRIMARY_MODELS + (GUARD_MODEL,)

DEFAULT_MERGE_MIN_PROB = 0.90
DEFAULT_GUARD_MIN_PROB = 0.35
DEFAULT_REJECT_MAX_PROB = 0.15
DEFAULT_GUARD_REJECT_MAX_PROB = 0.35


PANEL_QUESTIONS: dict[str, Any] = {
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
    },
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


def canonical_pair_key(key_a: str, key_b: str) -> tuple[str, str]:
    return (key_a, key_b) if key_a <= key_b else (key_b, key_a)


def _valid_prob(v: Any) -> bool:
    return type(v) in (int, float) and math.isfinite(v) and 0.0 <= float(v) <= 1.0


def state_fingerprint(state: dict[str, Any]) -> str:
    payload = {"schema": PANEL_SCHEMA_VERSION, "state": state}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def compute_phone_distinct_name_counts(records: list[SourceRecord]) -> dict[str, int]:
    """Return max count of distinct normalized venue names sharing each phone within any single source.

    Counting distinct normalized names per source distinguishes genuine switchboards
    (e.g. Greenfield Village 313-982-6001 shared across 6-7 venues, DTW airport across 10,
    strip mall across 2) from duplicate entries for the same restaurant in one catalog.
    """
    per_phone_src_names: dict[str, dict[str, set[str]]] = {}
    for rec in records:
        nk = rec.name_key or normalized(rec.name)
        if not nk:
            continue
        for ph in rec.phones:
            by_src = per_phone_src_names.setdefault(str(ph), {})
            by_src.setdefault(rec.source, set()).add(nk)
    return {
        ph: max((len(names) for names in by_src.values()), default=0)
        for ph, by_src in per_phone_src_names.items()
    }


def _format_record_for_panel(rec: SourceRecord) -> dict[str, Any]:
    out: dict[str, Any] = {
        "source": rec.source,
        "name": rec.name,
        "street": rec.street or None,
        "city": rec.city or None,
        "is_food_listing": rec.is_food,
        "categories": list(rec.categories[:6]),
        "cuisines": list(rec.cuisines[:8]),
        "phones": sorted(rec.phones),
        "websites": sorted(rec.pages),
        "brand": rec.brand or rec.chain or None,
        "closure_status": rec.closure_status or "unknown",
        "date_closed": rec.date_closed or None,
        "date_refreshed": rec.date_refreshed or None,
    }
    prim = rec.extra.get("primary_category")
    if prim:
        out["primary_category"] = prim
    if rec.closure_signals:
        out["closure_signals"] = list(rec.closure_signals)
    return {k: v for k, v in out.items() if v not in (None, [], "")}


def build_pair_panel_state(
    rec_a: SourceRecord,
    rec_b: SourceRecord,
    phone_distinct_counts: dict[str, int] | None = None,
) -> tuple[tuple[str, str], dict[str, Any], str]:
    """Build deterministic order-invariant decision state & SHA-256 fingerprint for two SourceRecords."""
    left, right = (rec_a, rec_b) if rec_a.key <= rec_b.key else (rec_b, rec_a)
    left_bl = left.to_branch_listing()
    right_bl = right.to_branch_listing()

    dist_m = round(metres(left_bl, right_bl), 1)
    same_num: bool | None = None
    same_street: bool | None = None
    if left.addr.number and right.addr.number:
        same_num = (left.addr.number == right.addr.number) or compare_streets(left.street, right.street).letter_as_unit
    if left.addr.name and right.addr.name:
        same_street = left.addr.name == right.addr.name

    shared_phones = left.phones & right.phones
    shared_phone: bool | None = bool(shared_phones) if (left.phones and right.phones) else None
    shared_phone_uniqueness: str | None = None
    if shared_phones and phone_distinct_counts is not None:
        max_venues = max((phone_distinct_counts.get(ph, 1) for ph in shared_phones), default=1)
        shared_phone_uniqueness = "unique" if max_venues <= 1 else f"shared_across_{max_venues}_distinct_names"

    left_doms = {u.split("/")[0] for u in left.pages}
    right_doms = {u.split("/")[0] for u in right.pages}
    shared_web: bool | None = bool(left_doms & right_doms) if (left_doms and right_doms) else None

    signals: dict[str, Any] = {
        "pin_distance_meters": dist_m,
        "exact_normalized_name_match": bool(left.name_key == right.name_key and bool(left.name_key)),
        "same_house_number": same_num,
        "same_street_name": same_street,
        "shared_phone": shared_phone,
        "shared_website_domain": shared_web,
    }
    if shared_phone_uniqueness is not None:
        signals["shared_phone_uniqueness"] = shared_phone_uniqueness

    state = {
        "left": _format_record_for_panel(left),
        "right": _format_record_for_panel(right),
        "computed_signals": signals,
    }
    return (left.key, right.key), state, state_fingerprint(state)


def evaluate_panel_consensus(
    per_model: dict[str, dict[str, Any]],
    *,
    primary_models: tuple[str, ...] = PRIMARY_MODELS,
    guard_model: str | None = GUARD_MODEL,
    merge_min_prob: float = DEFAULT_MERGE_MIN_PROB,
    guard_min_prob: float = DEFAULT_GUARD_MIN_PROB,
    reject_max_prob: float = DEFAULT_REJECT_MAX_PROB,
    guard_reject_max_prob: float = DEFAULT_GUARD_REJECT_MAX_PROB,
) -> dict[str, Any]:
    """Combine per-model OpenRouter decision responses into a single ``merge`` / ``reject`` / ``review`` verdict."""
    compact_models: dict[str, dict[str, Any]] = {}
    for m, rec in sorted(per_model.items()):
        compact_models[m] = {
            "status": rec.get("status"),
            "p": round(float(rec["p"]), 4) if _valid_prob(rec.get("p")) else None,
            "choice": rec.get("choice"),
        }

    # Verify all primary models returned valid ok responses
    prim_probs: list[float] = []
    prim_choices: list[str | None] = []
    for m in primary_models:
        rec = per_model.get(m)
        if not rec or rec.get("status") != "ok" or not _valid_prob(rec.get("p")):
            return {
                "decision": "review",
                "reason": f"missing_or_failed_primary:{m}",
                "min_primary_p": None,
                "max_primary_p": None,
                "guard_p": None,
                "models": compact_models,
            }
        prim_probs.append(float(rec["p"]))
        prim_choices.append(rec.get("choice"))

    guard_p: float | None = None
    guard_choice: str | None = None
    if guard_model:
        grec = per_model.get(guard_model)
        if not grec or grec.get("status") != "ok" or not _valid_prob(grec.get("p")):
            return {
                "decision": "review",
                "reason": f"missing_or_failed_guard:{guard_model}",
                "min_primary_p": round(min(prim_probs), 4),
                "max_primary_p": round(max(prim_probs), 4),
                "guard_p": None,
                "models": compact_models,
            }
        guard_p = float(grec["p"])
        guard_choice = grec.get("choice")

    min_p = min(prim_probs)
    max_p = max(prim_probs)

    # 1. High-confidence consensus merge check
    prim_all_merge = (min_p >= merge_min_prob) and all(c == "same_branch" for c in prim_choices)
    if prim_all_merge:
        if guard_p is not None and guard_p < guard_min_prob:
            return {
                "decision": "review",
                "reason": "guard_model_blocked_merge",
                "min_primary_p": round(min_p, 4),
                "max_primary_p": round(max_p, 4),
                "guard_p": round(guard_p, 4),
                "guard_choice": guard_choice,
                "models": compact_models,
            }
        return {
            "decision": "merge",
            "reason": "panel_consensus_merge",
            "min_primary_p": round(min_p, 4),
            "max_primary_p": round(max_p, 4),
            "guard_p": round(guard_p, 4) if guard_p is not None else None,
            "guard_choice": guard_choice,
            "models": compact_models,
        }

    # 2. High-confidence consensus reject (dismiss from human review queue)
    prim_all_reject = max_p <= reject_max_prob
    if prim_all_reject:
        if guard_p is not None and guard_p > guard_reject_max_prob:
            return {
                "decision": "review",
                "reason": "guard_model_blocked_reject",
                "min_primary_p": round(min_p, 4),
                "max_primary_p": round(max_p, 4),
                "guard_p": round(guard_p, 4),
                "guard_choice": guard_choice,
                "models": compact_models,
            }
        # Summarize dominant non-match relationship choice across panel
        choice_votes = Counter(c for c in [*prim_choices, guard_choice] if c)
        dom_choice = choice_votes.most_common(1)[0][0] if choice_votes else None
        return {
            "decision": "reject",
            "reason": "panel_consensus_reject",
            "dominant_choice": dom_choice,
            "min_primary_p": round(min_p, 4),
            "max_primary_p": round(max_p, 4),
            "guard_p": round(guard_p, 4) if guard_p is not None else None,
            "guard_choice": guard_choice,
            "models": compact_models,
        }

    # 3. Uncertain or primary disagreement -> keep for human review
    return {
        "decision": "review",
        "reason": "panel_uncertain_or_disagreement",
        "min_primary_p": round(min_p, 4),
        "max_primary_p": round(max_p, 4),
        "guard_p": round(guard_p, 4) if guard_p is not None else None,
        "guard_choice": guard_choice,
        "models": compact_models,
    }


def load_decision_cache(cache_path: Path) -> dict[tuple[str, str, str, str], dict[str, Any]]:
    """Load cached per-model verdicts keyed by ``(left_key, right_key, state_sha256, model)``."""
    cache: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    if not cache_path.exists():
        return cache
    with cache_path.open(encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            lk = str(rec.get("left_key") or "")
            rk = str(rec.get("right_key") or "")
            sha = str(rec.get("state_sha256") or "")
            model = str(rec.get("model") or "")
            if lk and rk and sha and model:
                k = (lk, rk, sha, model)
                # Prefer an "ok" cached entry over an earlier transient error
                prev = cache.get(k)
                if prev is None or (prev.get("status") != "ok" and rec.get("status") == "ok"):
                    cache[k] = rec
    return cache


def append_decision_cache(cache_path: Path, records: list[dict[str, Any]]) -> None:
    """Append newly fetched decision records to the JSONL cache file."""
    if not records:
        return
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    with cache_path.open("a", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def _assess_api_response(raw: dict[str, Any]) -> tuple[float | None, str | None, dict[str, float] | None, str]:
    ans = raw.get("answers")
    if not isinstance(ans, dict):
        return None, None, None, "invalid_answers_dict"
    noul_obj = ans.get("same_branch")
    if not isinstance(noul_obj, dict) or noul_obj.get("type") != "noul" or not _valid_prob(noul_obj.get("noul")):
        return None, None, None, "invalid_noul"
    prob = float(noul_obj["noul"])
    ch_obj = ans.get("relationship")
    if not isinstance(ch_obj, dict) or ch_obj.get("type") != "choice" or not isinstance(ch_obj.get("choice"), str):
        return prob, None, None, "invalid_choice"
    probs = ch_obj.get("probabilities")
    if isinstance(probs, dict):
        probs = {str(k): float(v) for k, v in probs.items() if _valid_prob(v)}
    else:
        probs = None
    return prob, ch_obj["choice"], probs, "ok"


def _call_openrouter_decision(
    *,
    api_key: str,
    model: str,
    state: dict[str, Any],
    timeout_s: float = 45.0,
    max_retries: int = 3,
) -> dict[str, Any]:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": "https://github.com/tbsisan/restaurant-menu-search",
        "X-Title": "Downriver Master Registry Panel",
    }
    body = {"model": model, "state": state, "questions": PANEL_QUESTIONS}
    t0 = time.perf_counter()
    last_err = "unknown_error"
    for attempt in range(max_retries):
        try:
            resp = requests.post(DECISIONS_URL, headers=headers, json=body, timeout=timeout_s)
            elapsed = time.perf_counter() - t0
            if resp.status_code == 200:
                raw = resp.json()
                prob, choice, choice_probs, status = _assess_api_response(raw)
                usage = raw.get("usage") or {}
                return {
                    "status": status,
                    "p": prob,
                    "choice": choice,
                    "choice_probs": choice_probs,
                    "seconds": round(elapsed, 3),
                    "cost_usd": float(usage["cost"]) if isinstance(usage.get("cost"), (int, float)) else 0.0,
                }
            if resp.status_code in (429, 500, 502, 503, 504) and attempt + 1 < max_retries:
                time.sleep((2**attempt) + random.uniform(0.1, 0.5))
                continue
            last_err = f"http_{resp.status_code}"
            return {
                "status": last_err,
                "p": None,
                "choice": None,
                "choice_probs": None,
                "seconds": round(elapsed, 3),
                "cost_usd": 0.0,
                "error_text": resp.text[:250],
            }
        except Exception as exc:
            last_err = f"exc:{type(exc).__name__}"
            if attempt + 1 < max_retries:
                time.sleep((2**attempt) + random.uniform(0.1, 0.5))
                continue
            return {
                "status": last_err,
                "p": None,
                "choice": None,
                "choice_probs": None,
                "seconds": round(time.perf_counter() - t0, 3),
                "cost_usd": 0.0,
                "error_text": str(exc)[:250],
            }
    return {"status": last_err, "p": None, "choice": None, "choice_probs": None, "seconds": 0.0, "cost_usd": 0.0}


def build_verdicts_from_cache(
    ambiguous_links: list[dict[str, Any]],
    records_by_key: dict[str, SourceRecord],
    phone_distinct_counts: dict[str, int],
    cache: dict[tuple[str, str, str, str], dict[str, Any]],
    *,
    primary_models: tuple[str, ...] = PRIMARY_MODELS,
    guard_model: str | None = GUARD_MODEL,
    merge_min_prob: float = DEFAULT_MERGE_MIN_PROB,
    guard_min_prob: float = DEFAULT_GUARD_MIN_PROB,
    reject_max_prob: float = DEFAULT_REJECT_MAX_PROB,
    guard_reject_max_prob: float = DEFAULT_GUARD_REJECT_MAX_PROB,
) -> tuple[dict[tuple[str, str], dict[str, Any]], list[tuple[tuple[str, str], dict[str, Any], str, str]]]:
    """Match current ambiguous pairs against cached per-model verdicts and return missing work items.

    Returns ``(verdicts_by_pair_key, missing_calls)`` where each missing call is
    ``(pair_key, state, state_sha256, model)``.
    """
    panel_models = tuple(primary_models) + ((guard_model,) if guard_model else ())
    verdicts: dict[tuple[str, str], dict[str, Any]] = {}
    missing: list[tuple[tuple[str, str], dict[str, Any], str, str]] = []
    seen_pairs: set[tuple[str, str]] = set()

    for link in ambiguous_links:
        lk_raw = str(link["left_key"])
        rk_raw = str(link["right_key"])
        ra = records_by_key.get(lk_raw)
        rb = records_by_key.get(rk_raw)
        if ra is None or rb is None:
            continue
        pkey, state, sha = build_pair_panel_state(ra, rb, phone_distinct_counts=phone_distinct_counts)
        if pkey in seen_pairs:
            continue
        seen_pairs.add(pkey)

        per_model: dict[str, dict[str, Any]] = {}
        for m in panel_models:
            cached = cache.get((pkey[0], pkey[1], sha, m))
            if cached is not None and cached.get("status") == "ok":
                per_model[m] = cached
            else:
                missing.append((pkey, state, sha, m))

        if len(per_model) == len(panel_models):
            verdict = evaluate_panel_consensus(
                per_model,
                primary_models=primary_models,
                guard_model=guard_model,
                merge_min_prob=merge_min_prob,
                guard_min_prob=guard_min_prob,
                reject_max_prob=reject_max_prob,
                guard_reject_max_prob=guard_reject_max_prob,
            )
            verdict["state_sha256"] = sha
            verdicts[pkey] = verdict

    return verdicts, missing


def adjudicate_pairs_with_panel(
    ambiguous_links: list[dict[str, Any]],
    records_by_key: dict[str, SourceRecord],
    phone_distinct_counts: dict[str, int],
    cache_path: Path,
    *,
    primary_models: tuple[str, ...] = PRIMARY_MODELS,
    guard_model: str | None = GUARD_MODEL,
    merge_min_prob: float = DEFAULT_MERGE_MIN_PROB,
    guard_min_prob: float = DEFAULT_GUARD_MIN_PROB,
    reject_max_prob: float = DEFAULT_REJECT_MAX_PROB,
    guard_reject_max_prob: float = DEFAULT_GUARD_REJECT_MAX_PROB,
    workers: int = 8,
    dry_run: bool = False,
) -> tuple[dict[tuple[str, str], dict[str, Any]], dict[str, Any]]:
    """Populate cache misses via OpenRouter Decisions API and return consensus verdicts for all pairs."""
    os.umask(0o077)
    cache = load_decision_cache(cache_path)
    verdicts, missing = build_verdicts_from_cache(
        ambiguous_links,
        records_by_key,
        phone_distinct_counts,
        cache,
        primary_models=primary_models,
        guard_model=guard_model,
        merge_min_prob=merge_min_prob,
        guard_min_prob=guard_min_prob,
        reject_max_prob=reject_max_prob,
        guard_reject_max_prob=guard_reject_max_prob,
    )

    stats: dict[str, Any] = {
        "schema_version": PANEL_SCHEMA_VERSION,
        "primary_models": list(primary_models),
        "guard_model": guard_model,
        "total_ambiguous_pairs_input": len(ambiguous_links),
        "cache_hits_pairs": len(verdicts),
        "missing_model_calls": len(missing),
        "executed_calls": 0,
        "status_counts": {},
        "new_cost_usd": 0.0,
        "dry_run": dry_run,
    }

    if not missing or dry_run:
        return verdicts, stats

    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("OPENROUTER_API_KEY is not set in environment; cannot run live panel adjudication.")

    ts_now = dt.datetime.now(dt.timezone.utc).isoformat()
    new_records: list[dict[str, Any]] = []
    status_counts: Counter[str] = Counter()
    total_cost = 0.0

    def _run_one(item: tuple[tuple[str, str], dict[str, Any], str, str]) -> dict[str, Any]:
        pkey, state, sha, model = item
        res = _call_openrouter_decision(api_key=api_key, model=model, state=state)
        return {
            "left_key": pkey[0],
            "right_key": pkey[1],
            "state_sha256": sha,
            "schema_version": PANEL_SCHEMA_VERSION,
            "model": model,
            "status": res["status"],
            "p": res["p"],
            "choice": res["choice"],
            "choice_probs": res["choice_probs"],
            "seconds": res["seconds"],
            "cost_usd": res["cost_usd"],
            "error_text": res.get("error_text"),
            "fetched_at": ts_now,
        }

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for rec in pool.map(_run_one, missing):
            status_counts[rec["status"]] += 1
            total_cost += float(rec.get("cost_usd") or 0.0)
            new_records.append(rec)
            k = (rec["left_key"], rec["right_key"], rec["state_sha256"], rec["model"])
            prev = cache.get(k)
            if prev is None or (prev.get("status") != "ok" and rec.get("status") == "ok"):
                cache[k] = rec

    append_decision_cache(cache_path, new_records)

    # Recompute full verdicts now that cache is updated
    verdicts, still_missing = build_verdicts_from_cache(
        ambiguous_links,
        records_by_key,
        phone_distinct_counts,
        cache,
        primary_models=primary_models,
        guard_model=guard_model,
        merge_min_prob=merge_min_prob,
        guard_min_prob=guard_min_prob,
        reject_max_prob=reject_max_prob,
        guard_reject_max_prob=guard_reject_max_prob,
    )
    stats["executed_calls"] = len(new_records)
    stats["status_counts"] = dict(status_counts)
    stats["new_cost_usd"] = round(total_cost, 6)
    stats["remaining_missing_calls"] = len(still_missing)
    return verdicts, stats
