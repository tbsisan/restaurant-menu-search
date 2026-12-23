import copy
import json
from pathlib import Path

import pytest

from priority_commerce_contract import PriorityCommerceError, storefront
from priority_commerce_data import parse_catalog, parse_detail, parse_timed_catalog_url, parse_venue


FIXTURES = Path(__file__).parent / "fixtures" / "priority-commerce"
TARGET = storefront("https://pitatogo.e-tab.com/pitatogo/venue/67780976c4187d82e3740730/menu")


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text())


def detail(name, mutate=None, *, route=None):
    source = fixture(f"{name}-detail")
    if mutate:
        mutate(source["body"])
    catalog = parse_catalog(fixture("browse-menu"))
    key = "/".join(source["route"].split("/")[-3::2])
    return parse_detail(source["body"], route or source["route"], TARGET, catalog["items"][key])


def test_probe_fixtures_keep_distinct_prices_and_scope():
    assert parse_venue(fixture("closed-venue"), TARGET)["is_open"] is False
    menu = parse_catalog(fixture("browse-menu"))
    assert len(menu["items"]) == 224
    assert sum(i["catalog_price_cents"] is None for i in menu["items"].values()) == 40
    plain = detail("hummus")
    assert (plain["catalog_price_cents"], plain["detail_base_cents"], plain["minimum_configured_cents"]) == (686, 0, 686)
    assert [choice["delta_cents"] for choice in plain["groups"][0]["choices"]] == [686, 1144]
    topped = detail("topped-hummus")
    assert topped["category_id"] != topped["internal_category_id"]
    assert topped["catalog_price_cents"] is None
    assert topped["detail_base_cents"] == 1248
    assert topped["unresolved_price_rules"] == ["modifier_price_absent"]
    assert topped["minimum_configured_cents"] is None


@pytest.mark.parametrize("mutate,reason", [
    (lambda d: d.pop("priceDefault"), "invalid_price"),
    (lambda d: d.pop("modifierGroups"), "missing_modifier_groups"),
    (lambda d: d.update(venue="wrong"), "detail_identity_mismatch"),
    (lambda d: d["modifierGroups"][0].update(min=3, max=3), "unsatisfied_selection"),
])
def test_bad_detail(mutate, reason):
    with pytest.raises(PriorityCommerceError, match=reason):
        detail("hummus", mutate)


def test_unsupported_rules_preserve_structure():
    parsed = detail("hummus", lambda d: d.update(variableModPrice=True))
    assert parsed["unresolved_price_rules"] == ["unverified_item_price_rules"]
    assert parsed["minimum_configured_cents"] is None and len(parsed["groups"]) == 1


def test_repeated_item_is_two_memberships():
    f = fixture("browse-menu")
    original = f["data"][0]["items"][0]
    f["data"][1]["items"].append(copy.deepcopy(original))
    menu = parse_catalog(f)
    assert sum(i["item_id"] == original["itemId"] for i in menu["items"].values()) == 2


def test_invalid_pickup_and_wrong_detail_route():
    route = TARGET.url.replace("https://pitatogo.e-tab.com/pitatogo/venue", "https://api.e-tab.com/api/v1/wo/venue")
    query = "?orderType=carryout&menuOption=All&campaignId=&categoryId=0&searchItemId=0&date=11/18/26&time="
    assert parse_timed_catalog_url(route + query + "12:50", TARGET)["time"] == "12:50"
    with pytest.raises(PriorityCommerceError, match="invalid_pickup_time"):
        parse_timed_catalog_url(route + query + "Invalid+date", TARGET)
    with pytest.raises(PriorityCommerceError, match="detail_route_mismatch"):
        detail("hummus", route=route)


def test_angelina_late_night_venue_detail_variants_and_optionless_shape():
    sample = fixture("angelina-pizza-samples")
    target = storefront(sample["url"])
    pizza, pepsi = sample["samples"]
    results = [parse_detail(a["source"], "https://api.e-tab.com" + a["route"], target, a["item"])
               for a in (pizza, pepsi)]
    first, second = results
    assert first["detail_base_cents"] == 0 and first["minimum_configured_cents"] is None
    assert [v["price_cents"] for v in first["variants"]] == [1935, 2710]
    assert first["variants"][0]["isDefault"] is True
    assert first["groups"][0]["variablePrices"][0]["price"] == 2.5
    assert second["internal_category_id"] is None
    assert second["groups"] == [] and second["minimum_configured_cents"] == 325
