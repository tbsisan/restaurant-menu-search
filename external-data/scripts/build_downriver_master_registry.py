#!/usr/bin/env python3
"""Build the 15-source Downriver Master Restaurant Registry (v2, offline).

Combines all 4 base spatial catalogs (Google Maps sweep + provider-discovery fleet
receipts, Overture Places, OpenStreetMap POIs with raw lifecycle tags, and Foursquare
OS Places) with all 11 live marketplace discovery platforms (DoorDash, Uber Eats,
Grubhub, Toast, ActiveMenus/FiveStar, Slice, BeyondMenu, Menufy, ChowNow, EatStreet,
Go Halal Food) plus cross-source hybrid food-counter promotion from *-all-stores.jsonl.

Reuses the calibrated branch-probability model (`artifacts/restaurant-branch-probabilities/model.json`),
`restaurant_address_matching`, and Michigan chain screening without touching menu harvesters.
"""
from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import sys
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
ROOT = SCRIPTS_DIR.parents[1]
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from master_registry.loaders import DEFAULT_PATHS, load_all_sources  # noqa: E402
from master_registry.matcher import AUTO_MERGE_PROB, REVIEW_MIN_PROB, build_master_registry  # noqa: E402


DEFAULT_OUT_DIR = ROOT / "external-data/derived-untracked/master-registry"


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    tmp.replace(path)


def _write_csv(path: Path, rows: list[dict[str, Any]]) -> None:
    cols = [
        "canonical_id",
        "evidence_tier",
        "operating_status",
        "canonical_name",
        "street_address",
        "city",
        "postal_code",
        "latitude",
        "longitude",
        "is_chain",
        "chain_name",
        "best_harvest_channel",
        "has_direct_pos_channel",
        "ordering_channels",
        "sources_present",
        "co_located_group_id",
        "closure_disagreements",
        "phones",
        "websites",
    ]
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow(
                {
                    "canonical_id": r["canonical_id"],
                    "evidence_tier": r["evidence_tier"],
                    "operating_status": r["operating_status"],
                    "canonical_name": r["canonical_name"],
                    "street_address": r["street_address"],
                    "city": r["city"],
                    "postal_code": r["postal_code"],
                    "latitude": r["latitude"],
                    "longitude": r["longitude"],
                    "is_chain": r["is_chain"],
                    "chain_name": r["chain_name"] or "",
                    "best_harvest_channel": r["best_harvest_channel"] or "",
                    "has_direct_pos_channel": r["has_direct_pos_channel"],
                    "ordering_channels": "; ".join(r["harvest_priority_order"]),
                    "sources_present": "; ".join(r["sources_present"]),
                    "co_located_group_id": r["co_located_group_id"] or "",
                    "closure_disagreements": "; ".join(r["closure_disagreements"]),
                    "phones": "; ".join(r["phones"]),
                    "websites": "; ".join(r["websites"]),
                }
            )
    tmp.replace(path)


def _render_report(result: dict[str, Any]) -> str:
    s = result["summary"]
    lines: list[str] = [
        "# Downriver 15-Source Master Restaurant Registry (v2)",
        "",
        "Offline entity resolution combining all 4 spatial catalogs (Google Maps + provider-discovery fleet receipts, Overture, OpenStreetMap, Foursquare) with all 11 live marketplace discovery platforms plus cross-source hybrid food-counter promotion.",
        "",
        "## Input Records (inside Downriver US/MI bbox)",
        "",
        "| Source group | Records |",
        "|---|---:|",
    ]
    for k, v in s["input_record_counts"].items():
        lines.append(f"| `{k}` | {v:,} |")

    lines += [
        "",
        f"## Canonical Venues ({s['canonical_venue_count']:,} total)",
        "",
        "| Evidence tier | Venues | Meaning |",
        "|---|---:|---|",
    ]
    tier_desc = {
        "tier1_online_ordering": "Active with ≥1 confirmed active online ordering channel (11 marketplaces or Maps fleet)",
        "tier1_dark_menu_google": "Open restaurant/eatery in Google Maps sweep with zero online ordering found yet (prime dark-menu targets)",
        "tier2_multi_catalog_probable": "No Google/marketplace match yet, corroborated by ≥2 independent non-closed spatial catalogs",
        "tier3_single_catalog_unverified": "Single spatial catalog only (mostly historical Foursquare, Overture-only, or OSM-only)",
        "tier4_closed_or_inactive": "Permanently/temporarily closed, disused OSM, strictly inactive marketplace (`NOT_ACCEPTING_ORDERS`), or failed resolution",
        "tier4_non_restaurant_retail": "Open in Google Maps sweep without online ordering, but pure retail/non-restaurant venue (e.g. Dollar Tree, Five Below, Walmart, Barnes & Noble)",
    }
    for tier, desc in tier_desc.items():
        lines.append(f"| `{tier}` | {s['evidence_tier_counts'].get(tier, 0):,} | {desc} |")

    lines += [
        "",
        "## Operating Status & Closure Disagreements",
        "",
        "| Status | Venues |",
        "|---|---:|",
    ]
    for st, cnt in sorted(s["operating_status_counts"].items(), key=lambda x: -x[1]):
        lines.append(f"| `{st}` | {cnt:,} |")

    lines += [
        "",
        f"- **Closure conflicts flagged:** `{s['closure_conflict_count']:,}` venues (e.g., live marketplace or Google Maps open while Foursquare/Overture/OSM marks closed).",
        f"- **Active co-located address groups (2+ active Tier 1–2 venues at same street address):** `{s.get('active_co_located_address_groups', s['co_located_address_groups']):,}` groups (virtual brands, host gas stations, strip malls, food courts).",
        f"- **Historical / turnover address groups (addresses also sharing Tier 3–4 closed/unverified records):** `{s.get('historical_turnover_address_groups', 0):,}` groups.",
        f"- **Cross-source hybrid food-counter promotions:** `{s['hybrid_promotions_count']:,}` excluded `*-all-stores.jsonl` listings rescued onto restaurant-confirmed venues.",
        f"- **Marketplace net-new vs Google Maps:** `{s['marketplace_net_new_vs_google_count']:,}` live online-ordering venues with no Google Maps match.",
        f"- **Tier 1 venues with a direct/zero-markup POS channel:** `{s['tier1_direct_pos_count']:,}` of `{s['evidence_tier_counts'].get('tier1_online_ordering', 0):,}`.",
        "",
        "## Best Harvest Channel (Tier 1 Online Ordering — Direct POS First)",
        "",
        "| Best channel | Venues |",
        "|---|---:|",
    ]
    for ch, cnt in list(s["tier1_best_harvest_channel_counts"].items())[:20]:
        lines.append(f"| `{ch}` | {cnt:,} |")

    lines += [
        "",
        "## Source Presence Across Canonical Venues",
        "",
        "| Source | Canonical venues linked |",
        "|---|---:|",
    ]
    for src, cnt in s["source_presence_counts"].items():
        lines.append(f"| `{src}` | {cnt:,} |")

    lines += [
        "",
        "## Ambiguous Borderline Review Queue (Calibrated Probability Bands)",
        "",
        f"Auto-merge threshold: `p >= {s['thresholds']['auto_merge_prob']}` (empirically `51/51 = 100.0%` in `report.md`) plus exact normalized name + confirming address or `<= 100 m` pin (`108/108 = 100.0%`).",
        "",
        "| Review band | Candidate pairs |",
        "|---|---:|",
    ]
    for band in ("90-99%", "chain_ambiguous", "50-90%", "conflict_veto", "10-50%"):
        lines.append(f"| `{band}` | {s['ambiguous_links_by_band'].get(band, 0):,} |")

    # Sample top hybrid promotions
    if result["hybrid_promotions"]:
        lines += ["", "## Sample Cross-Source Hybrid Promotions (first 15)", ""]
        for hp in result["hybrid_promotions"][:15]:
            lines.append(
                f"- **{hp['hybrid_name']}** (`{hp['hybrid_key']}`, `{hp['classification_reason']}`) → "
                f"**{hp['promoted_into_name']}** (`{hp['promoted_into_anchor_key']}`, confirmed by {', '.join(hp['confirming_sources'])}, {hp['distance_m']} m)"
            )

    # Sample top 90-99% ambiguous pairs for immediate review
    top_90 = [a for a in result["ambiguous_links"] if a["band"] == "90-99%"][:15]
    if top_90:
        lines += ["", "## Sample 90–99% Ambiguous Pairs for Review (first 15)", ""]
        for a in top_90:
            lines.append(
                f"- `p={a['probability']:.3f}` ({a['distance_m']} m): **{a['left_name']}** (`{a['left_source']}`, {a['left_address'] or 'no addr'}) "
                f"↔ **{a['right_name']}** (`{a['right_source']}`, {a['right_address'] or 'no addr'})"
            )

    return "\n".join(lines) + "\n"


def write_outputs(result: dict[str, Any], out_dir: Path) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = {
        "registry_jsonl": out_dir / "downriver-master-registry.jsonl",
        "registry_csv": out_dir / "downriver-master-registry.csv",
        "ambiguous_jsonl": out_dir / "ambiguous-links-review.jsonl",
        "dark_menu_jsonl": out_dir / "dark-menu-candidates.jsonl",
        "net_new_jsonl": out_dir / "marketplace-net-new-vs-google.jsonl",
        "hybrid_promotions_jsonl": out_dir / "hybrid-promotions.jsonl",
        "summary_json": out_dir / "summary.json",
        "report_md": out_dir / "report.md",
    }
    _write_jsonl(paths["registry_jsonl"], result["canonical_venues"])
    _write_csv(
        paths["registry_csv"],
        [
            r
            for r in result["canonical_venues"]
            if r["evidence_tier"] in ("tier1_online_ordering", "tier1_dark_menu_google", "tier2_multi_catalog_probable")
        ],
    )
    _write_jsonl(paths["ambiguous_jsonl"], result["ambiguous_links"])
    _write_jsonl(paths["dark_menu_jsonl"], result["dark_menu_candidates"])
    _write_jsonl(paths["net_new_jsonl"], result["marketplace_net_new_vs_google"])
    _write_jsonl(paths["hybrid_promotions_jsonl"], result["hybrid_promotions"])
    paths["summary_json"].write_text(json.dumps(result["summary"], indent=2) + "\n", encoding="utf-8")
    paths["report_md"].write_text(_render_report(result), encoding="utf-8")
    return paths


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    p.add_argument("--auto-merge-prob", type=float, default=AUTO_MERGE_PROB)
    p.add_argument("--review-min-prob", type=float, default=REVIEW_MIN_PROB)
    args = p.parse_args(argv)

    loaded = load_all_sources(DEFAULT_PATHS)
    result = build_master_registry(
        loaded,
        model_path=DEFAULT_PATHS["branch_model"],
        auto_merge_prob=args.auto_merge_prob,
        review_min_prob=args.review_min_prob,
    )
    out_paths = write_outputs(result, args.out_dir)
    print(f"Built 15-source Downriver Master Registry in {args.out_dir}")
    print(json.dumps(result["summary"], indent=2))
    print("\nWritten files:")
    for k, v in out_paths.items():
        print(f"  {k:24s}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
