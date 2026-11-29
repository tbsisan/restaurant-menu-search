#!/usr/bin/env python3
"""Propose same-dish menu families with local title embeddings.

This is a review aid only. It clusters title similarity and preserves every
source row; it does not rename, merge, or discard menu items.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Any

import numpy as np
from fastembed import TextEmbedding
from sklearn.cluster import AgglomerativeClustering
from sklearn.feature_extraction.text import TfidfVectorizer


DEFAULT_MODEL = "BAAI/bge-small-en-v1.5"


def normalized_title(title: str, mode: str) -> str:
    """Remove presentation-only pizza labels for a safer exact-family view."""
    if mode == "raw":
        return title

    # These are generic menu presentation labels, not dish ingredients.  Keep
    # the original title in the artifact: this transformed value is only a
    # comparison key, never a replacement title.
    value = unicodedata.normalize("NFKC", title).casefold()
    value = re.sub(r"\b(?:regular|large)\s+hand\s*tossed\b", "", value)
    value = re.sub(r"\b(?:4|8)\s+corner\b", "", value)
    value = re.sub(r"\bdetroit\s+style\b", "", value)
    value = re.sub(r"\s+", " ", value).strip(" -–—")
    return value


def item_evidence(item: dict[str, Any], comparison_title: str) -> str:
    """Produce a compact semantic record without price or opaque IDs.

    Modifier inventories deliberately participate here: two size/style variants
    with the same selectable toppings should remain close, whereas a condiment
    that merely shares a word with a pizza should not.
    """
    description = str(item.get("ingredients_or_description") or "").strip()
    groups = []
    for group in item.get("options") or []:
        group_name = str(group.get("group") or "").strip()
        names = [str(option.get("name") or "").strip() for option in group.get("options") or []]
        names = [name for name in names if name]
        if group_name or names:
            groups.append(f"{group_name}: {', '.join(names)}")
    parts = [f"item: {comparison_title}"]
    if description:
        parts.append(f"description: {description}")
    if groups:
        parts.append("modifiers: " + " | ".join(groups))
    return "\n".join(parts)


def item_identity(item: dict[str, Any], comparison_title: str) -> str:
    """Dish-defining text, deliberately excluding modifier inventory."""
    description = str(item.get("ingredients_or_description") or "").strip()
    return f"item: {comparison_title}\ndescription: {description}" if description else f"item: {comparison_title}"


def option_schema(item: dict[str, Any]) -> str:
    """Selectable configuration text, embedded separately from dish identity."""
    groups = []
    for group in item.get("options") or []:
        group_name = str(group.get("group") or "").strip()
        names = [str(option.get("name") or "").strip() for option in group.get("options") or []]
        names = [name for name in names if name]
        if group_name or names:
            groups.append(f"{group_name}: {', '.join(names)}")
    return " | ".join(groups)


def normalized_embedding(encoder: TextEmbedding, texts: list[str]) -> np.ndarray:
    """Embed text, giving absent fields a zero vector rather than a shared token."""
    nonempty = [index for index, text in enumerate(texts) if text]
    if not nonempty:
        return np.zeros((len(texts), 384), dtype=np.float32)
    embedded = np.asarray(list(encoder.embed([texts[index] for index in nonempty])), dtype=np.float32)
    embedded /= np.linalg.norm(embedded, axis=1, keepdims=True)
    vectors = np.zeros((len(texts), embedded.shape[1]), dtype=np.float32)
    vectors[nonempty] = embedded
    return vectors


def weighted_embeddings(
    encoder: TextEmbedding,
    title_texts: list[str],
    description_texts: list[str],
    option_texts: list[str],
    whole_item_texts: list[str],
    title_weight: float,
    description_weight: float,
    lexical_title_weight: float,
    option_weight: float,
    whole_item_weight: float,
) -> np.ndarray:
    """Blend signals, redistributing a missing field's weight per item."""
    title = normalized_embedding(encoder, title_texts)
    description = normalized_embedding(encoder, description_texts)
    options = normalized_embedding(encoder, option_texts)
    whole_item = normalized_embedding(encoder, whole_item_texts)
    # Character n-grams preserve exact identity and tolerate small spelling
    # variations, while avoiding semantic over-grouping of titles that merely
    # share a word (for example Meat Lovers / Veggie Lovers).
    lexical = TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 5), norm="l2").fit_transform(title_texts).toarray().astype(np.float32)
    weights = np.column_stack((
        np.full(len(title_texts), title_weight),
        np.where(np.asarray(description_texts, dtype=object) != "", description_weight, 0.0),
        np.where(np.asarray(option_texts, dtype=object) != "", option_weight, 0.0),
        np.full(len(title_texts), lexical_title_weight),
        np.full(len(title_texts), whole_item_weight),
    ))
    weights /= weights.sum(axis=1, keepdims=True)
    scales = np.sqrt(weights)
    combined = np.hstack((
        scales[:, [0]] * title,
        scales[:, [1]] * description,
        scales[:, [2]] * options,
        scales[:, [3]] * lexical,
        scales[:, [4]] * whole_item,
    ))
    return combined / np.linalg.norm(combined, axis=1, keepdims=True)


def pairwise_similarity(embeddings: np.ndarray, indices: list[int]) -> dict[str, float] | None:
    if len(indices) < 2:
        return None
    values = [
        float(embeddings[left] @ embeddings[right])
        for position, left in enumerate(indices)
        for right in indices[position + 1 :]
    ]
    return {"minimum": round(min(values), 4), "average": round(sum(values) / len(values), 4), "maximum": round(max(values), 4)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="Parsed menu JSON with menu_sections[].items[]")
    parser.add_argument("output", type=Path)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--distance-threshold", type=float, default=0.30)
    parser.add_argument(
        "--title-normalization",
        choices=("raw", "pizza-variants"),
        default="raw",
        help="Comparison-only title normalization; pizza-variants removes common crust/size labels.",
    )
    parser.add_argument(
        "--title-weight", type=float, default=0.25,
        help="For item-evidence: normalized title vector weight (0–1).",
    )
    parser.add_argument(
        "--description-weight", type=float, default=0.40,
        help="For item-evidence: description vector weight; options receive the remainder.",
    )
    parser.add_argument(
        "--lexical-title-weight", type=float, default=0.20,
        help="For item-evidence: literal normalized-title character n-gram weight.",
    )
    parser.add_argument("--option-weight", type=float, default=0.05, help="For item-evidence: modifier-schema vector weight.")
    parser.add_argument("--whole-item-weight", type=float, default=0.10, help="For item-evidence: whole-item vector weight.")
    parser.add_argument(
        "--representation",
        choices=("title", "item-evidence"),
        default="title",
        help="Text embedded for similarity. item-evidence includes description and modifier names.",
    )
    args = parser.parse_args()
    if not 0 < args.distance_threshold < 1:
        parser.error("--distance-threshold must be between 0 and 1")
    supplied_weights = (args.title_weight, args.description_weight, args.lexical_title_weight, args.option_weight, args.whole_item_weight)
    if min(supplied_weights) < 0 or sum(supplied_weights) <= 0:
        parser.error("Signal weights must be nonnegative and have a positive total")

    source = json.loads(args.input.read_text(encoding="utf-8"))
    rows: list[dict[str, Any]] = []
    for section in source.get("menu_sections") or []:
        for item in section.get("items") or []:
            title = str(item.get("title") or "").strip()
            if title:
                rows.append({
                    "section": section.get("section") or "",
                    "title": title,
                    "comparison_title": normalized_title(title, args.title_normalization),
                    "price": item.get("price"),
                    "embedding_text": item_evidence(item, normalized_title(title, args.title_normalization))
                    if args.representation == "item-evidence" else normalized_title(title, args.title_normalization),
                    "identity_text": item_identity(item, normalized_title(title, args.title_normalization)),
                    "description_text": str(item.get("ingredients_or_description") or "").strip(),
                    "option_text": option_schema(item),
                })
    if not rows:
        raise SystemExit("No titled menu items found")

    encoder = TextEmbedding(model_name=args.model)
    if args.representation == "item-evidence":
        embeddings = weighted_embeddings(
            encoder,
            [row["comparison_title"] for row in rows],
            [row["description_text"] for row in rows],
            [row["option_text"] for row in rows],
            [row["embedding_text"] for row in rows],
            args.title_weight,
            args.description_weight,
            args.lexical_title_weight,
            args.option_weight,
            args.whole_item_weight,
        )
    else:
        embeddings = np.asarray(list(encoder.embed([row["embedding_text"] for row in rows])), dtype=np.float32)
        embeddings /= np.linalg.norm(embeddings, axis=1, keepdims=True)
    labels = np.array([0]) if len(rows) == 1 else AgglomerativeClustering(
        n_clusters=None, metric="cosine", linkage="complete", distance_threshold=args.distance_threshold
    ).fit_predict(embeddings)

    grouped: dict[int, list[int]] = defaultdict(list)
    for index, label in enumerate(labels):
        grouped[int(label)].append(index)
    clusters = []
    for number, indices in enumerate(sorted(grouped.values(), key=lambda values: (-len(values), min(values))), start=1):
        if len(indices) < 2:
            continue
        clusters.append({
            "cluster_id": f"cluster_{number:03d}",
            "member_count": len(indices),
            "pairwise_cosine_similarity": pairwise_similarity(embeddings, indices),
            "members": [rows[index] for index in indices],
        })
    exact_groups = []
    for comparison_title, indices in sorted(
        ((title, values) for title, values in (
            (title, [index for index, row in enumerate(rows) if row["comparison_title"] == title])
            for title in sorted({row["comparison_title"] for row in rows})
        ) if len(values) > 1),
        key=lambda item: (-len(item[1]), item[0]),
    ):
        exact_groups.append({
            "comparison_title": comparison_title,
            "member_count": len(indices),
            "members": [rows[index] for index in indices],
        })
    output = {
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "input": str(args.input),
        "method": {
            "embedding_model": args.model,
            "title_normalization": args.title_normalization,
            "representation": args.representation,
            "title_weight": args.title_weight if args.representation == "item-evidence" else None,
            "description_weight": args.description_weight if args.representation == "item-evidence" else None,
            "lexical_title_weight": args.lexical_title_weight if args.representation == "item-evidence" else None,
            "option_weight": args.option_weight if args.representation == "item-evidence" else None,
            "whole_item_weight": args.whole_item_weight if args.representation == "item-evidence" else None,
            "clustering": "agglomerative complete linkage over cosine distance",
            "distance_threshold": args.distance_threshold,
            "review_note": "Title-only similarity proposals. Verify category, option-tree, price, and recipe evidence before any merge.",
        },
        "item_count": len(rows),
        "exact_normalized_title_groups": exact_groups,
        "multi_member_clusters": clusters,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(clusters)} multi-item clusters from {len(rows)} titles to {args.output}")


if __name__ == "__main__":
    main()
