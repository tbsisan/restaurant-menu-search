"""Bounded shallow menu traversal and evidence for inventory review."""
from collections import Counter, defaultdict
import math
import re


def label(text):
    return " ".join((text or "").casefold().split())


# Size alone would flag diners such as Leo's. Require multiple retail aisles
# accounting for most placements, without classifying any single dish as retail.
RETAIL_AISLE = re.compile(
    r"^(?:beer|wine|wines|liquor|vodka|tequila|whiske?y|gin|rum|brandy|cognac|liqueur|"
    r"seltzers?|grocer(?:y|ies)|household supplies|tobacco)\b")


def retail_counts(rows):
    counts = Counter(label(i.get("category_name") or i.get("section")) for i in rows)
    aisles = {k: v for k, v in counts.items() if RETAIL_AISLE.match(k)}
    total = sum(counts.values())
    if total >= 400 and len(aisles) >= 2 and sum(aisles.values()) > total / 2:
        return dict(placements=total, retail_placements=sum(aisles.values()), aisles=sorted(aisles))


class ScrollBudget:
    """Estimate an extension once, when the ordinary action budget is spent."""
    def __init__(self, base, stable_frames, adaptive):
        self.limit = base
        self.stable_frames = stable_frames
        self.ceiling = max(base, 120) if adaptive else base
        self.extended = False

    def reached(self, frame):
        if frame["scrolls"] < self.limit:
            return False
        if self.extended or not frame["observed_item_count"]:
            return True
        height = frame["viewport_height"]
        remaining = max(0, frame["scroll_height"] - frame["scroll_y"] - height)
        # Allow half a screen per action including backtracking and leave
        # room for a gap recovery and the repeated bottom observations.
        extra = math.ceil(remaining / (.5 * height)) + 5 + self.stable_frames
        self.limit = min(self.ceiling, self.limit + extra)
        self.extended = True
        return frame["scrolls"] >= self.limit


def category_budget(catalog, observed, remaining, adaptive):
    """Reserve a separate allowance for missing cards in long restaurant sections."""
    if not adaptive or retail_counts(catalog["items"]):
        return max(0, remaining)
    counts = Counter(label(i.get("category_name")) for i in catalog["items"])
    present = {(label(i.get("category_name")), i["id"]) for i in observed}
    missing = {label(i.get("category_name")) for i in catalog["items"]
               if i.get("available") is True and i.get("category_available") is True
               and (label(i.get("category_name")), i.get("id")) not in present}
    largest = max((counts[name] for name in missing), default=0)
    if largest <= 50:
        return max(0, remaining)
    # A category page starts at its first card, even if the parent showed 50.
    return max(remaining, min(40, math.ceil(largest / 3) + 3))


def price_disputes(rows):
    """Compare only like-for-like placements, retaining every displayed variant."""
    prices = defaultdict(set)
    for item in rows:
        price = item.get("price_text")
        if item.get("item_id") and price:
            prices[label(item["section"]), item["item_id"]].add(price)
    return [dict(section=section, item_id=item_id, prices=sorted(values))
            for (section, item_id), values in prices.items() if len(values) > 1]
