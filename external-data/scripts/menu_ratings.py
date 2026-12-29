"""Ratings observed during menu visits. Keep scores, denominators and provenance together."""
from __future__ import annotations

import re
from decimal import Decimal


def parse_count(value):
    """Return (numeric value, precision). A shortened label is never an exact count."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    text = str(value).strip().strip("()").strip()
    match = re.fullmatch(r"(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s*([kKmM]?)(\+?)", text)
    if not match:
        return None, "unknown"
    whole, fraction, suffix, plus = match.groups()
    number = Decimal(whole.replace(",", "") + (fraction or ""))
    number *= {"": 1, "k": 1000, "m": 1000000}[suffix.lower()]
    if number != int(number):
        return None, "unknown"
    return int(number), "lower_bound" if plus else "rounded" if suffix else "exact"


def restaurant_rating(score, count, source, observed_at, *, display=None):
    """Flat fields for a menu's restaurant object. Zero-vote placeholders are unrated."""
    try:
        value = float(score)
    except (TypeError, ValueError):
        return {}
    if isinstance(score, bool) or not 0 < value <= 5:
        return {}
    number, kind = parse_count(count)
    if number is None and display:
        number, kind = parse_count(display)
    if number == 0:
        return {}
    fields = dict(rating=value, rating_source=source, rating_observed_at=observed_at)
    if number is not None:
        fields.update(rating_count=number, rating_count_kind=kind,
                      rating_count_text=str(display or count).strip())
    return fields


def uber_restaurant_rating(store, observed_at):
    raw = store.get("rating")
    if not isinstance(raw, dict):
        return {}
    return restaurant_rating(raw.get("ratingValue"), raw.get("reviewCount"),
                             "ubereats.getStoreV1.rating", observed_at)


def grubhub_restaurant_rating(raw, observed_at):
    if not isinstance(raw, dict):
        return {}
    fields = restaurant_rating(raw.get("ratingValue"), raw.get("ratingCount"),
                               "grubhub.restaurant.aggregateRating", observed_at)
    # Grubhub counts written reviews separately from all star ratings.
    reviews, precision = parse_count(raw.get("reviewCount"))
    if fields and precision == "exact":
        fields["review_count"] = reviews
    return fields


FEEDBACK_FIELDS = (
    "like_percent", "like_review_count", "like_review_count_text", "like_review_count_kind",
    "featured_rank", "is_popular", "is_best_seller", "shelf_positions",
    "feedback_source", "feedback_observed_at",
)


def has_feedback(item):
    return item.get("like_percent") is not None or any(
        item.get(k) for k in ("featured_rank", "is_popular", "is_best_seller", "shelf_positions")
    )


def stamp_feedback(item, source, observed_at):
    """Stamp only real feedback, preserving zero approval and the provider's own labels."""
    if not has_feedback(item):
        return
    if item.get("like_review_count") is not None:
        label = str(item.get("like_review_count_text") or item["like_review_count"])
        item["like_review_count_text"] = label
        item["like_review_count_kind"] = parse_count(label)[1]
    item.update(feedback_source=source, feedback_observed_at=observed_at)


def card_feedback(items):
    """Index DoorDash cards before option sampling, without fabricating itemPage results."""
    by_id = {}
    for item in items:
        if not isinstance(item, dict) or not item.get("item_id") or not has_feedback(item):
            continue
        entry = by_id.setdefault(str(item["item_id"]), {})
        entry.update({k: item[k] for k in ("name", *FEEDBACK_FIELDS) if item.get(k) is not None})
    return by_id
