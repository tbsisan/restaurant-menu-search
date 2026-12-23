from copy import deepcopy
import json

import pytest
from paytronix_contract import PaytronixError
from paytronix_data import parse_catalog, parse_detail
from test_paytronix_contract import CONTEXT, FIXTURE, NATIVE

TIER = json.loads((FIXTURE / "tier.json").read_text())
DETAIL = json.loads((FIXTURE / "surf-turf-specials.json").read_text())


def test_full_tier_matches_probe_and_preserves_combo_identity():
    catalog = parse_catalog(TIER, CONTEXT)
    assert len(catalog["categories"]) == 17 and len(catalog["items"]) == 134
    assert sum(item["has_options"] for item in catalog["items"].values()) == 94
    first, second = (catalog["items"][key] for key in NATIVE["surf_item_ids"])
    assert first["name"] == second["name"] and first["category_ids"] != second["category_ids"]
    assert "option_groups" not in first


def test_surf_detail_preserves_bounds_prices_and_order_without_zero_assumption():
    item = parse_catalog(TIER, CONTEXT)["items"][DETAIL["body"]["id"]]
    result = parse_detail(DETAIL, CONTEXT, item)
    groups = result["option_groups"]
    assert result["price_variants"][0]["price_cents"] == 1999
    assert len(groups) == 6 and sum(len(g["choices"]) for g in groups) == 30
    sides, seasoning = groups[3:5]
    assert (sides["required"], sides["min_select"], sides["max_select"]) == (True, 1, 3)
    assert next(c for c in sides["choices"] if "Mac" in c["name"])["price_delta_cents"] == 249
    assert seasoning["raw_rules"]["max"] == 0 and seasoning["max_select"] is None
    assert result["unsupported"] == ["unverified_zero_maximum"]


def test_missing_detail_groups_are_not_confirmed_optionless():
    item = parse_catalog(TIER, CONTEXT)["items"][DETAIL["body"]["id"]]
    broken = deepcopy(DETAIL)
    del broken["body"]["option_groups"]
    with pytest.raises(PaytronixError, match="invalid_option_groups"):
        parse_detail(broken, CONTEXT, item)
    broken["body"].update(option_groups=[], has_options=False, available_combos=["unknown"])
    done = parse_detail(broken, CONTEXT, {**item, "available_combos": ["unknown"]})
    assert done["options_confirmed_empty"] and done["unsupported"] == ["unverified_combo_references"]


def test_conflicting_tier_identity_and_wrong_detail_route_fail():
    bad = deepcopy(TIER)
    raw = deepcopy(bad["body"]["menu"][0]["items"][0])
    raw["display_price"] = "0.00"
    bad["body"]["menu"][1]["items"].append(raw)
    with pytest.raises(PaytronixError, match="conflicting_item_identity"):
        parse_catalog(bad, CONTEXT)
    items = parse_catalog(TIER, CONTEXT)["items"]
    with pytest.raises(PaytronixError, match="response_identity_mismatch"):
        parse_detail(DETAIL, CONTEXT, items[NATIVE["surf_item_ids"][1]])


def test_native_fries_variants_and_explicit_empty_modifier_groups_across_locations():
    second = json.loads((FIXTURE / "step6-southgate-tier.json").read_bytes())
    location = second["body"]["id"]
    alternate = {**CONTEXT, "location_id": location,
                 "source_url": CONTEXT["source_url"].replace(CONTEXT["location_id"], location)}
    pairs = ((CONTEXT, TIER, "fries"), (alternate, second, "southgate-fries"))
    for context, tier, key in pairs:
        detail = json.loads((FIXTURE / f"step6-{key}-api.json").read_bytes())
        native = json.loads((FIXTURE / f"step6-{key}-native.json").read_bytes())
        item = parse_catalog(tier, context)["items"][detail["body"]["id"]]
        assert item["has_options"] is False
        assert "options_confirmed_empty" not in item
        result = parse_detail(detail, context, item)
        assert result["options_confirmed_empty"] and result["unsupported"] == []
        assert [v["price_cents"] for v in result["price_variants"]] == [299, 399, 549, 699]
        assert [v["name"] for v in result["price_variants"] if v["is_default"]] == native["checked"]


def test_native_surf_requires_base_choices_and_allows_more_than_zero_seasonings():
    comparison = json.loads((FIXTURE / "step6-surf-native.json").read_bytes())
    assert comparison["initial"]["footerDisabled"] is True and not comparison["initial"]["checked"]
    assert comparison["paid"]["footerDisabled"] is False
    assert "Mac & Cheese" in comparison["paid"]["checked"]
    after = set(comparison["seasoning"]["checked"])
    assert {"Spicy Cajun", "Lemon Pepper Seasoning", "NO Lemon Pepper Seasoning"} <= after
    assert comparison["seasoning"]["footerDisabled"] is False
