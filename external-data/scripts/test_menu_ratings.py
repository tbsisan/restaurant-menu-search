import pytest

from menu_ratings import (card_feedback, grubhub_restaurant_rating, parse_count,
                          restaurant_rating, stamp_feedback, uber_restaurant_rating)


@pytest.mark.parametrize("label, number, precision", [
    ("4,000+", 4000, "lower_bound"), ("(30k+)", 30000, "lower_bound"),
    ("1.2K", 1200, "rounded"), (1224, 1224, "exact"), ("1,558", 1558, "exact"),
    (None, None, "unknown"), ("1,2", None, "unknown"), (True, None, "unknown"),
])
def test_count_precision(label, number, precision):
    assert parse_count(label) == (number, precision)


@pytest.mark.parametrize("value,count", [(None, 4), (False, 4), (0, 1), (0.1, 0),
                                         ("NaN", 4), ("6", 1), ("4.2", "0")])
def test_absent_and_placeholder_stars(value, count):
    assert not restaurant_rating(value, count, "fixture", "2026-12-29T10:00:00Z")


def test_review_counts_are_provider_specific():
    data = {"ratingValue": "4.1", "reviewCount": "1,234+"}
    assert uber_restaurant_rating({"rating":data}, "now")["rating_count"] == 1234
    assert "rating_count" not in grubhub_restaurant_rating(data, "now")


def test_zero_approval_is_feedback_unrated_is_not():
    card = dict(item_id="7", like_percent=0, like_review_count=18, like_review_count_text="18+")
    missing = dict(item_id="8", like_percent=None)
    for entry in (card, missing):
        stamp_feedback(entry, "fixture", "2026-12-29T10:00:00Z")
    feedback = card_feedback([card, missing])
    assert set(feedback) == {"7"}
    assert feedback["7"]["like_percent"] == 0
    assert feedback["7"]["like_review_count_kind"] == "lower_bound"
