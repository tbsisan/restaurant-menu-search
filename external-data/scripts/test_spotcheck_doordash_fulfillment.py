import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from spotcheck_doordash_fulfillment import classify, cents, name_key, page_candidates, remap_detail_candidates, comparison_price


def test_price_mode_classification_does_not_certify_equal_modes():
    assert classify(1000, 1000, 1200) == "pickup_only_match"
    assert classify(1200, 1000, 1200) == "delivery_only_match"
    assert classify(1000, 1000, 1000) == "matches_both_modes"
    assert classify(900, 1000, 1000) == "neither_mode_matches"
    assert classify(1100, 1000, 1200) == "neither_mode_matches"
    assert classify(1000, None, 1200) == "not_comparable"


def test_price_and_identity_normalization():
    assert cents("$14.55+") == 1455
    assert cents("unavailable") is None
    assert name_key("Fish &amp; Chips") == name_key("Fish & Chips")
    assert name_key("Chicken (Combo Plate)") != name_key("Chicken")


def test_page_linking_refuses_ambiguous_live_ids(tmp_path):
    import json
    path = tmp_path / "prices.json"
    path.write_text(json.dumps({"modes": {"pickup": {"items": [
        {"name": "Chicken", "price": "$10.00", "section": "Entrees"},
        {"name": "Soup", "price": "$5.00", "section": "Sides"}]}}, "delivery": {}}))
    rows, unresolved = page_candidates({"primary_source": str(path), "store_id": "123"}, [
        {"item_id": "1", "name": "Chicken"}, {"item_id": "2", "name": "Chicken"},
        {"item_id": "3", "name": "Soup"}])
    assert [r["item_id"] for r in rows] == ["3"]
    assert unresolved[0]["live_distinct_ids"] == 2


def test_renumbered_menu_preserves_old_id_and_refuses_ambiguous_names():
    old = [{"item_id": "old1", "name": "Soup", "stored_cents": 500},
           {"item_id": "old2", "name": "Chicken", "stored_cents": 1000}]
    current = [{"item_id": "new1", "name": "Soup"},
               {"item_id": "new2", "name": "Chicken"}, {"item_id": "new3", "name": "Chicken"}]
    result = remap_detail_candidates(old, current)
    assert len(result) == 1
    assert result[0]["item_id"] == "new1"
    assert result[0]["historical_item_id"] == "old1"


def test_page_price_zero_base_uses_required_size_minimum():
    page = {"itemHeader": {"unitAmount": 0}, "optionLists": [{"type": "extra_option",
        "name": "Size", "isOptional": False, "minNumOptions": 1, "maxNumOptions": 1,
        "options": [{"name": "Regular", "unitAmount": 839}, {"name": "Large", "unitAmount": 1559}]}]}
    assert comparison_price(page, "page_prices") == (839, "required_option_minimum_for_zero_header")
    assert comparison_price(page, "item_detail") == (0, "item_header_unit_amount")
