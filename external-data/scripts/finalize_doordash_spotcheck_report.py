#!/usr/bin/env python3
"""Finalize settled paired checks, normalizing zero-base display-price records."""
import argparse
import collections
import datetime as dt
import json
from pathlib import Path

from spotcheck_doordash_fulfillment import save, comparison_price, classify, summarize, update_report


def modifier_prices(groups, parent=()):
    result = {}
    for group in groups or []:
        if group.get("type") == "item":
            continue
        group_path = parent + (str(group.get("id") or group.get("name")),)
        for option in group.get("options") or []:
            key = group_path + (str(option.get("id") or option.get("name")),)
            if isinstance(option.get("unitAmount"), int):
                result[key] = option["unitAmount"]
            result.update(modifier_prices(option.get("nestedExtrasList"), key))
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    args = p.parse_args()
    root = args.root
    manifest = json.loads((root / "manifest.json").read_text())
    if not all(t["status"] in {"complete", "checked_fewer_available"} for t in manifest["targets"]):
        raise SystemExit("Checks are still running; do not finalize yet")
    totals, links, failed_pairs, historical = (collections.Counter() for _ in range(4))
    rows, normalized = [], []
    for target in manifest["targets"]:
        directory = Path(target["output_directory"])
        modifier_changed_items, modifier_changed_paths, mode_dependent_bases = 0, 0, 0
        for path in directory.glob("item-*.json"):
            record = json.loads(path.read_text())
            if not record.get("pair_succeeded"):
                failed_pairs[f"pickup_ok={bool(record.get('pickup',{}).get('ok'))},delivery_ok={bool(record.get('delivery',{}).get('ok'))}"] += 1
                continue
            values, bases = {}, {}
            for mode in ("pickup", "delivery"):
                capture = record[mode]
                assert capture["diagnostic"]["fulfillment_type"] == mode.title()
                assert str(capture["item_page"]["itemHeader"]["id"]) == record["item_id"]
                record[f"live_{mode}_header_cents"] = capture["item_page"]["itemHeader"].get("unitAmount")
                values[mode], bases[mode] = comparison_price(capture["item_page"], target["source_kind"])
            previous = record["classification"]
            record.update(live_pickup_cents=values["pickup"], live_delivery_cents=values["delivery"],
                          comparison_price_basis=bases,
                          classification=classify(record["stored_cents"], values["pickup"], values["delivery"]))
            if previous != record["classification"]:
                record["header_only_classification"] = previous
            if "required_option_minimum_for_zero_header" in bases.values():
                normalized.append(dict(restaurant=target["restaurant"], item=record["name"],
                                       before=previous, after=record["classification"], basis=bases))
            for observation in record["historical_observations"]:
                observation["classification"] = classify(observation["price_cents"], values["pickup"], values["delivery"])
                historical[observation["classification"]] += 1
            pickup_options = modifier_prices(record["pickup"]["item_page"].get("optionLists"))
            delivery_options = modifier_prices(record["delivery"]["item_page"].get("optionLists"))
            changed = [dict(path=list(key), pickup_cents=pickup_options[key], delivery_cents=delivery_options[key])
                       for key in pickup_options.keys() & delivery_options.keys()
                       if pickup_options[key] != delivery_options[key]]
            record["live_modifier_comparison"] = dict(common_price_paths=len(pickup_options.keys() & delivery_options.keys()),
                changed_prices=changed, pickup_only_paths=len(pickup_options.keys() - delivery_options.keys()),
                delivery_only_paths=len(delivery_options.keys() - pickup_options.keys()))
            modifier_changed_items += bool(changed)
            modifier_changed_paths += len(changed)
            mode_dependent_bases += values["pickup"] != values["delivery"]
            links[record["link_method"]] += 1
            save(path, record)
        summary, records = summarize(directory, target)
        summary["live_modifier_price_difference_items"] = modifier_changed_items
        summary["live_modifier_price_difference_paths"] = modifier_changed_paths
        summary["live_mode_differences"] = mode_dependent_bases
        if target["source_kind"] == "page_prices":
            summary["historical_mode_evidence"] = "Labeled Pickup page-price dataset"
        else:
            primary = next(s for s in target["historical_sources"] if s["path"] == target["primary_source"])
            summary["historical_mode_evidence"] = primary["status"]
        summary["name_remapped_items"] = sum(r["link_method"] == "renumbered_id_unambiguous_exact_normalized_name" for r in records)
        save(directory / "summary.json", summary)
        target["summary"] = summary
        totals.update(summary["classification_counts"])
        rows.append(summary)
    report = dict(generated_at=dt.datetime.now(dt.timezone.utc).isoformat(),
        restaurants_checked=len(rows), successful_item_pairs=sum(r["sampled_successful_pairs"] for r in rows),
        classification_counts=dict(totals), link_methods=dict(links),
        historical_observation_counts=dict(historical), unsuccessful_saved_id_pairs=dict(failed_pairs),
        zero_header_display_price_normalizations=normalized, restaurants=rows,
        limitations=["About ten samples per restaurant; this does not certify complete menus or all dayparts.",
            "Matching both current modes does not identify the historical request mode.",
            "Neither matching can reflect menu/price changes, promotions, or other snapshot differences.",
            "Page-price comparisons use the cheapest required option when the item header is zero; historical detail headers remain header-to-header comparisons.",
            "Modifier checks compare live prices on shared option-ID paths, excluding cross-sells; historical modifier parity was not fully audited."])
    save(root / "final-summary.json", report)
    manifest["final_summary"] = {k: report[k] for k in ("restaurants_checked", "successful_item_pairs", "classification_counts")}
    manifest["price_comparison_finalized_at"] = report["generated_at"]
    update_report(root, manifest)
    readme = root / "README.md"
    text = readme.read_text()
    text += "\n## Final interpretation\n\n"
    text += f"Completed **{report['successful_item_pairs']} paired item checks across {len(rows)} restaurants**. "
    text += "La Terrazza has historical values matching current Delivery only; its source file is also delivery-labeled. "
    text += "Current mode-invariant matches are numerically consistent with pickup but cannot establish historical pickup provenance. "
    text += "Differences from both modes are inconclusive about the historical fulfillment mode.\n\n"
    text += "Cheezy has seven unambiguous surviving name links; all other restaurants have ten completed pairs. "
    text += "Mr. Miguel's current IDs were linked using ten unambiguous exact names, preserving the historical IDs in each record.\n\n"
    text += f"{len(normalized)} zero-header items use required sizes/quantities and were compared using their display/minimum prices. "
    text += "The raw response headers are preserved alongside the explicit comparison basis.\n\n"
    text += "For item-detail datasets, the audited primary sources have default/delivery URL context and legacy Delivery request attribution. "
    text += "Do not relabel these as verified pickup captures solely because the ten sampled prices match both modes.\n\n"
    text += "`final-summary.json` contains totals, source evidence, ID-linking methods, and live modifier-price comparisons. "
    text += "Each restaurant folder contains raw Pickup/Delivery response pairs, sampled items, historical references, plain text, screenshots, and HTML where reasonably sized.\n"
    readme.write_text(text)
    print(json.dumps(manifest["final_summary"]))


if __name__ == "__main__":
    main()
