"""Ratings observed during menu visits. Keep scores, denominators and provenance together."""
from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from uuid import UUID

DISCOVERY_DIR = Path(__file__).resolve().parents[1] / "derived-untracked" / "marketplace-discovery"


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
    except (TypeError, ValueError, OverflowError):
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


def slice_restaurant_rating(state, identifiers, observed_at):
    """The Redux score is more precise than the rounded JSON-LD aggregate."""
    bucket = state.get("shopRatings")
    if not isinstance(bucket, dict) or bucket.get("status") not in (None, "success"):
        return {}
    shops = bucket.get("ratingsByShop")
    slug = identifiers.get("slug")
    if not isinstance(shops, dict) or not isinstance(slug, str) or not slug:
        return {}
    row = shops.get(slug)
    if not isinstance(row, dict):
        return {}
    if "shopId" in row and str(row["shopId"]) != str(identifiers["shopId"]):
        return {}
    if identifiers.get("uuid") and row.get("id") and row["id"] != identifiers["uuid"]:
        return {}
    visible = row.get("shouldDisplayRating")
    source = "slice.shopRatings.ratingsByShop"
    if visible is False:
        # The raw source remains in the capture. Do not expose a withheld score.
        return dict(rating_should_display=False, rating_source=source, rating_observed_at=observed_at)
    if visible is not True:
        return {}
    fields = restaurant_rating(row.get("rating"), row.get("ratingsCount"), source, observed_at)
    if fields:
        fields["rating_should_display"] = True
    return fields


def menufy_approval(state):
    """Menufy's own 0–100 scale is separate from the Google stars in discovery."""
    raw = state["jsonld"].get("aggregateRating")
    if not isinstance(raw, dict) or raw.get("@type") != "AggregateRating":
        return {}
    try:
        if float(raw["bestRating"]) != 100 or float(raw.get("worstRating", 0)) != 0:
            return {}
        percent = float(raw["ratingValue"])
    except (TypeError, ValueError, KeyError, OverflowError):
        return {}
    count, kind = parse_count(raw.get("ratingCount"))
    if (isinstance(raw["ratingValue"], bool) or not 0 <= percent <= 100
            or not count or kind != "exact"):
        return {}
    return dict(approval_percent=percent, approval_count=count,
                approval_source="menufy.restaurant.aggregateRating",
                approval_observed_at=state.get("observed_at"))


def beyondmenu_restaurant_rating(soup, observed_at):
    """Only the restaurant header owns this score, even if the page lists other stores."""
    headers = soup.select(".sh-rating")
    if len(headers) != 1:
        return {}
    scores = headers[0].select(".rating-value")
    counts = headers[0].select(".rating-count")
    if len(scores) != 1 or len(counts) != 1:
        return {}
    match = re.fullmatch(r"\(?\s*([\d,]+)\s+ratings?\s*\)?", counts[0].get_text(strip=True), re.I)
    if not match or parse_count(match[1])[1] != "exact":
        return {}
    return restaurant_rating(scores[0].get_text(strip=True), match[1],
                             "beyondmenu.sh-rating", observed_at)


def toast_restaurant(guid):
    """Join by exact Toast restaurant GUID, never a chain name, address or URL guess."""
    try:
        guid = str(UUID(str(guid)))
    except ValueError:
        return {}
    restaurant = {"restaurant_guid": guid}
    latest, fields = None, {}
    for path in sorted(DISCOVERY_DIR.glob("toast-*-restaurants.jsonl")):
        try:
            with path.open(encoding="utf-8") as catalog:
                for line in catalog:
                    if guid not in line.lower():
                        continue
                    try:
                        row = json.loads(line)
                        if (not isinstance(row, dict) or row.get("platform") != "toast"
                                or str(row.get("store_id")).lower() != guid):
                            continue
                        extra = row.get("raw_extra")
                        stamp = extra.get("rating_observed_at") if isinstance(extra, dict) else None
                        stamp = stamp or row["last_seen_at"]
                        when = datetime.fromisoformat(stamp)
                    except (KeyError, ValueError, TypeError):
                        continue
                    if when.tzinfo is None or latest is not None and when < latest:
                        continue
                    rating = restaurant_rating(row.get("rating"), row.get("rating_count"),
                                               "toast.local.discovery", stamp)
                    # A newer unrated observation supersedes an older score.
                    fields = {} if when == latest and rating != fields else rating
                    latest = when
        except (OSError, UnicodeError):
            continue
    return {**restaurant, **fields}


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
