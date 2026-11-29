#!/usr/bin/env python3
"""Write a readable cutoff sweep for local menu-item embedding clusters."""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
from collections import defaultdict
from pathlib import Path

import numpy as np
from fastembed import TextEmbedding
from sklearn.cluster import AgglomerativeClustering


def load_helpers() -> object:
    source = Path(__file__).with_name("cluster_menu_titles.py")
    spec = importlib.util.spec_from_file_location("cluster_menu_titles", source)
    if not spec or not spec.loader:
        raise RuntimeError(f"Could not load {source}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--thresholds", type=float, nargs="+", default=[0.10, 0.15, 0.20, 0.25, 0.30])
    parser.add_argument(
        "--section-regex",
        help="Only include sections whose name matches this case-insensitive regular expression.",
    )
    parser.add_argument(
        "--item-regex",
        help="Only include item titles matching this case-insensitive regular expression.",
    )
    parser.add_argument(
        "--title-weight", type=float, default=0.25,
        help="Weight for normalized title; description and modifier schema receive the remainder.",
    )
    parser.add_argument(
        "--description-weight", type=float, default=0.40,
        help="Weight for description; modifier schema receives the remainder.",
    )
    parser.add_argument(
        "--lexical-title-weight", type=float, default=0.20,
        help="Weight for literal normalized-title character n-grams.",
    )
    parser.add_argument("--option-weight", type=float, default=0.05)
    parser.add_argument("--whole-item-weight", type=float, default=0.10)
    args = parser.parse_args()

    helpers = load_helpers()
    source = json.loads(args.input.read_text(encoding="utf-8"))
    rows = []
    for section in source.get("menu_sections") or []:
        section_name = str(section.get("section") or "")
        if args.section_regex and not re.search(args.section_regex, section_name, flags=re.IGNORECASE):
            continue
        for item in section.get("items") or []:
            title = str(item.get("title") or "").strip()
            if args.item_regex and not re.search(args.item_regex, title, flags=re.IGNORECASE):
                continue
            if title:
                normalized = helpers.normalized_title(title, "pizza-variants")
                rows.append({
                    "section": section_name,
                    "title": title,
                    "comparison_title": normalized,
                    "description_text": str(item.get("ingredients_or_description") or "").strip(),
                    "option_text": helpers.option_schema(item),
                    "whole_item_text": helpers.item_evidence(item, normalized),
                })
    supplied_weights = (args.title_weight, args.description_weight, args.lexical_title_weight, args.option_weight, args.whole_item_weight)
    if min(supplied_weights) < 0 or sum(supplied_weights) <= 0:
        parser.error("Signal weights must be nonnegative and have a positive total")
    embeddings = helpers.weighted_embeddings(
        TextEmbedding(model_name=helpers.DEFAULT_MODEL),
        [row["comparison_title"] for row in rows],
        [row["description_text"] for row in rows],
        [row["option_text"] for row in rows],
        [row["whole_item_text"] for row in rows],
        args.title_weight,
        args.description_weight,
        args.lexical_title_weight,
        args.option_weight,
        args.whole_item_weight,
    )

    lines = [
        "# Tru Pizza Co. item-evidence clustering cutoff sweep",
        "",
        "This is a review artifact, not a merge instruction. Each item has separate normalized-title, description, and option-schema embeddings.",
        "",
        f"- Items: {len(rows)}",
        f"- Model: `{helpers.DEFAULT_MODEL}`",
        f"- Semantic-title weight: `{args.title_weight:.2f}`; description weight: `{args.description_weight:.2f}`; literal-title weight: `{args.lexical_title_weight:.2f}`; option-schema weight: `{args.option_weight:.2f}`; whole-item weight: `{args.whole_item_weight:.2f}`",
        "- If an item lacks a description or options, that signal contributes no vector and its weight is redistributed across the remaining signals for that item.",
        "- Method: agglomerative clustering, complete linkage, cosine distance",
        "- A distance cutoff of `d` is a minimum cosine-similarity requirement of `1 − d` for every pair within a group.",
        "",
    ]
    if args.section_regex:
        lines.insert(5, f"- Included sections: names matching `{args.section_regex}`")
    if args.item_regex:
        lines.insert(6, f"- Included item titles: matching `{args.item_regex}`")
    for threshold in args.thresholds:
        labels = AgglomerativeClustering(
            n_clusters=None, metric="cosine", linkage="complete", distance_threshold=threshold
        ).fit_predict(embeddings)
        grouped: dict[int, list[int]] = defaultdict(list)
        for index, label in enumerate(labels):
            grouped[int(label)].append(index)
        groups = [indices for indices in grouped.values() if len(indices) > 1]
        groups.sort(key=lambda indices: (-len(indices), min(indices)))
        lines.extend([
            f"## Distance ≤ {threshold:.2f} (cosine similarity ≥ {1 - threshold:.2f})",
            "",
            f"{len(groups)} multi-item groups; {sum(map(len, groups))} items appear in a group.",
            "",
        ])
        for number, indices in enumerate(groups, start=1):
            scores = [float(embeddings[left] @ embeddings[right]) for offset, left in enumerate(indices) for right in indices[offset + 1:]]
            lines.append(f"{number}. **{len(indices)} items** — minimum pairwise cosine: `{min(scores):.4f}`")
            for index in indices:
                lines.append(f"   - {rows[index]['title']} _({rows[index]['section']})_")
            lines.append("")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"Wrote cutoff report to {args.output}")


if __name__ == "__main__":
    main()
