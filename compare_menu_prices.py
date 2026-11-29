#!/usr/bin/env python3
"""Compare a restaurant's base menu prices between its POS and DoorDash.

Joins the two captures on item name and reports where DoorDash charges more,
less, or the same. Only base prices are compared — the price shown before any
modifier is chosen — because that is the number both sources agree on how to
express. Items whose price carries a "+" suffix have configurable modifiers, so
their configured total can still differ even when the base matches.

Usage:
    python3 compare_menu_prices.py \
        external-data/menu-scraping/toast_spike/habibs-cuisine-raw.json \
        external-data/menu-scraping/doordash_spike/habibs-cuisine-itempage-harvest.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

PRICE_RE = re.compile(r"\$?\s*([0-9]+(?:\.[0-9]{1,2})?)")
# Words that differ cosmetically between the two menus and should not block a match.
NOISE = {"the", "a", "an", "of", "with", "and", "&", "w", "small", "sm", "lg"}


@dataclass
class Item:
    name: str
    section: str
    price: float | None
    configurable: bool
    raw_price: str


def parse_price(text: str) -> tuple[float | None, bool]:
    """($10.00+ -> 10.00, True). None when the source shows no price."""
    if not text:
        return None, False
    m = PRICE_RE.search(text)
    if not m:
        return None, "+" in text
    return float(m.group(1)), "+" in text


def normalize(name: str) -> str:
    words = re.sub(r"[^a-z0-9 ]", " ", name.lower()).split()
    kept = [w for w in words if w not in NOISE]
    return " ".join(kept or words)


def load_toast(path: Path) -> list[Item]:
    data = json.loads(path.read_text())
    rows = data["result"] if isinstance(data, dict) else data
    items: dict[str, Item] = {}
    for r in rows:
        price, configurable = parse_price(r.get("price", ""))
        key = normalize(r.get("name", ""))
        # Toast repeats an item under "Featured Items" as well as its real
        # section; keep the first non-featured listing so the section is useful.
        if key in items and items[key].section != "Featured Items":
            continue
        items[key] = Item(r.get("name", ""), r.get("section", ""), price, configurable,
                          r.get("price", ""))
    return list(items.values())


def load_doordash(path: Path) -> list[Item]:
    data = json.loads(path.read_text())
    rows = data["items"] if isinstance(data, dict) else data
    items: dict[str, Item] = {}
    for r in rows:
        price, configurable = parse_price(r.get("card_price", ""))
        key = normalize(r.get("name", ""))
        if key in items:
            continue
        items[key] = Item(r.get("name", ""), r.get("section", ""), price, configurable,
                          r.get("card_price", ""))
    return list(items.values())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pos_file", type=Path, help="POS capture (Toast etc.)")
    ap.add_argument("doordash_file", type=Path, help="DoorDash item harvest")
    ap.add_argument("--pos-name", default="Toast")
    ap.add_argument("--out", type=Path, help="write a markdown report here")
    args = ap.parse_args()

    pos_items = {normalize(i.name): i for i in load_toast(args.pos_file)}
    dd_items = {normalize(i.name): i for i in load_doordash(args.doordash_file)}

    shared = sorted(set(pos_items) & set(dd_items))
    same, higher, lower, unpriced = [], [], [], []
    for key in shared:
        p, d = pos_items[key], dd_items[key]
        if p.price is None or d.price is None:
            unpriced.append((p, d))
        elif abs(d.price - p.price) < 0.005:
            same.append((p, d))
        elif d.price > p.price:
            higher.append((p, d))
        else:
            lower.append((p, d))

    pos_only = [pos_items[k] for k in sorted(set(pos_items) - set(dd_items))]
    dd_only = [dd_items[k] for k in sorted(set(dd_items) - set(pos_items))]

    print(f"{args.pos_name} items: {len(pos_items)}   DoorDash items: {len(dd_items)}")
    print(f"matched by name: {len(shared)}")
    print(f"  same base price      : {len(same)}")
    print(f"  DoorDash higher      : {len(higher)}")
    print(f"  DoorDash lower       : {len(lower)}")
    print(f"  one side unpriced    : {len(unpriced)}")
    print(f"unmatched — {args.pos_name} only: {len(pos_only)}, DoorDash only: {len(dd_only)}")

    if higher:
        deltas = [(d.price - p.price) / p.price for p, d in higher if p.price]
        print(f"\nDoorDash markup on the {len(higher)} dearer items: "
              f"median {100 * sorted(deltas)[len(deltas)//2]:.1f}%, "
              f"max {100 * max(deltas):.1f}%")
        print(f"{'item':38} {args.pos_name:>9} {'DoorDash':>10} {'delta':>8}")
        for p, d in sorted(higher, key=lambda pd: (pd[1].price - pd[0].price) / pd[0].price,
                           reverse=True)[:20]:
            pctd = 100 * (d.price - p.price) / p.price
            print(f"  {p.name[:36]:38} {p.price:9.2f} {d.price:10.2f} {pctd:7.1f}%")

    if args.out:
        lines = [f"# Base price comparison — {args.pos_name} vs DoorDash", "",
                 f"- {args.pos_name} items: {len(pos_items)}",
                 f"- DoorDash items: {len(dd_items)}",
                 f"- Matched by name: {len(shared)}",
                 f"- Same base price: {len(same)}",
                 f"- DoorDash higher: {len(higher)}",
                 f"- DoorDash lower: {len(lower)}",
                 f"- Unmatched ({args.pos_name} only / DoorDash only): {len(pos_only)} / {len(dd_only)}",
                 "",
                 "Base prices only: the price before modifiers. A `+` in the source marks an item",
                 "with configurable options, whose configured total may still differ.", ""]
        if higher or lower:
            lines += [f"| Item | {args.pos_name} | DoorDash | Delta |", "| --- | --- | --- | --- |"]
            for p, d in sorted(higher + lower,
                               key=lambda pd: (pd[1].price - pd[0].price) / pd[0].price, reverse=True):
                lines.append(f"| {p.name} | ${p.price:.2f} | ${d.price:.2f} | "
                             f"{100*(d.price-p.price)/p.price:+.1f}% |")
        args.out.write_text("\n".join(lines) + "\n")
        print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
