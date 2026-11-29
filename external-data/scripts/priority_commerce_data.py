"""Validate and normalize the public e|tab menu projections."""
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs, urlsplit

from priority_commerce_contract import API, PriorityCommerceError, identifier, local_slot

FIELDS = {
    "venue": "id name slug orgSlug addressStreet addressCity addressState addressZipcode offerCarryout offerDelivery venueOnline timeZone timeZoneId currency carryoutFutureOrder isCarryoutFutureOrderEnabled",
    "category": "name id isAvailable displayOrder timeAvailabilityId",
    "card": "itemId name isAvailable hideFromMenu isFavorite isCombo description price displayOrder",
    "detail": "_id id venue categoryId description name priceDefault isAvailable isCombo isAllowedZeroPrice hideFromMenu variableItemPrice variableModPrice subCategories",
    "group": "modifierGroupId name min max allowedPortion isHalf included isOverride displayOrder priceDefault variablePrices",
    "choice": "modifierId name description displayOrder hasOverride isPreSelected price variablePrices serviceMin",
}


def object_value(value, reason):
    if not isinstance(value, dict):
        raise PriorityCommerceError(reason)
    return value


def array(value, reason):
    if not isinstance(value, list):
        raise PriorityCommerceError(reason)
    return value


def name(value):
    if not isinstance(value, str) or not value.strip():
        raise PriorityCommerceError("missing_name")
    return value.strip()


def cents(value):
    if type(value) not in (int, float, str):
        raise PriorityCommerceError("invalid_price")
    try:
        number = Decimal(str(value)) * 100
    except InvalidOperation:
        raise PriorityCommerceError("invalid_price") from None
    if not number.is_finite() or number < 0 or number != number.to_integral_value():
        raise PriorityCommerceError("invalid_price")
    return int(number)


def pick(data, fields):
    return {key: data[key] for key in fields.split() if key in data}


def parse_venue(body, target):
    venue_info = object_value(object_value(body, "invalid_venue_response").get("data"), "invalid_venue")
    data = object_value(venue_info.get("venue"), "invalid_venue")
    if data.get("id") != target.venue_id or data.get("orgSlug") != target.organization:
        raise PriorityCommerceError("venue_identity_mismatch")
    if data.get("offerCarryout") is not True or type(venue_info.get("isOpen")) is not bool:
        raise PriorityCommerceError("unsupported_venue_fulfillment")
    if data.get("currency") not in (None, "USD") or (
        data.get("currency") is None and not name(data.get("addressState")) in {"MI", "FL"}
    ):
        raise PriorityCommerceError("unsupported_currency")
    return {"venue": pick(data, FIELDS["venue"]), "currency": "USD",
            "currency_basis": "declared" if data.get("currency") else "observed_us_storefront",
            "is_open": venue_info["isOpen"], "source_hours": venue_info.get("hours"),
            "source_availability": data.get("timeAvailability")}


def parse_catalog(body):
    body = object_value(body, "invalid_menu")
    if body.get("isMenuActive") is not True:
        raise PriorityCommerceError("inactive_menu")
    categories = {}
    items = {}
    for category in array(body.get("data"), "invalid_categories"):
        category = object_value(category, "invalid_category")
        cid = identifier(category.get("id"))
        label = name(category.get("name"))
        category_key = f"{cid}/{label.casefold()}"
        if category_key in categories or type(category.get("isAvailable")) is not bool:
            raise PriorityCommerceError("invalid_or_duplicate_category")
        categories[category_key] = {**pick(category, FIELDS["category"]), "name": label}
        section_items = set()
        for card in array(category.get("items"), "invalid_items"):
            card = object_value(card, "invalid_item")
            iid = identifier(card.get("itemId"))
            key = f"{cid}/{iid}"
            if (key in section_items or type(card.get("isAvailable")) is not bool
                    or card.get("hideFromMenu") is not None and type(card["hideFromMenu"]) is not bool):
                raise PriorityCommerceError("invalid_or_duplicate_item")
            section_items.add(key)
            if "price" not in card:
                raise PriorityCommerceError("missing_catalog_price")
            raw_price = card["price"]
            summary = None if raw_price is None else cents(raw_price)
            value = {**pick(card, FIELDS["card"]), "name": name(card.get("name")),
                     "category_id": cid, "item_id": iid, "catalog_price_cents": summary}
            eligible = category["isAvailable"] and card["isAvailable"] and card.get("hideFromMenu") is not True
            membership = {"available": card["isAvailable"], "hidden": card.get("hideFromMenu"),
                          "eligible": eligible}
            if key in items:
                if any(items[key][field] != value[field] for field in ("name", "catalog_price_cents")):
                    raise PriorityCommerceError("conflicting_item_membership")
                items[key]["category_keys"].append(category_key)
                items[key]["membership_states"][category_key] = membership
                items[key]["eligible"] |= eligible
            else:
                items[key] = {**value, "category_keys": [category_key],
                              "membership_states": {category_key: membership}, "eligible": eligible}
    if not items:
        raise PriorityCommerceError("empty_menu")
    return {"categories": categories, "items": items}


def parse_timed_catalog_url(url, target):
    p = urlsplit(url)
    if f"{p.scheme}://{p.netloc}{p.path}" != f"{API}/{target.venue_id}/menu":
        raise PriorityCommerceError("catalog_identity_mismatch")
    query = parse_qs(p.query, keep_blank_values=True)
    if query.get("orderType") != ["carryout"] or query.get("menuOption") != ["All"] or any(
        query.get(key) != [expected] for key, expected in (("categoryId", "0"), ("searchItemId", "0"), ("campaignId", ""))
    ):
        raise PriorityCommerceError("catalog_scope_mismatch")
    if len(query.get("date", [])) != 1 or len(query.get("time", [])) != 1:
        raise PriorityCommerceError("catalog_untimed")
    date, time = query["date"][0], query["time"][0]
    local_slot(date, time)
    return {"mode": "pickup", "kind": "asap", "date": date, "time": time}


def parse_detail(body, route, target, card):
    expected = target.detail_url(card["category_id"], card["item_id"])
    parsed = urlsplit(route)
    if f"{parsed.scheme}://{parsed.netloc}{parsed.path}" != expected:
        raise PriorityCommerceError("detail_route_mismatch")
    body = object_value(body, "invalid_detail")
    if (body.get("id") or body.get("_id")) != card["item_id"] or body.get("venue") != target.venue_id:
        raise PriorityCommerceError("detail_identity_mismatch")
    if body.get("_id", card["item_id"]) != card["item_id"] or name(body.get("name")).casefold() != card["name"].casefold():
        raise PriorityCommerceError("detail_identity_mismatch")
    if body.get("isAvailable") is False or body.get("hideFromMenu") is True:
        raise PriorityCommerceError("detail_availability_mismatch")
    internal = identifier(body["categoryId"]) if body.get("categoryId") is not None else None
    base = cents(body.get("priceDefault"))
    variants = [
        {**pick(object_value(variant, "invalid_variant"), "id name isDefault isAvailable"),
         "price_cents": cents(variant.get("price"))}
        for variant in array(body.get("variableItemPrice") or [], "invalid_variants")
    ]
    groups = []
    reasons = set()
    minimum = base
    if any(body.get(field) for field in ("isCombo", "variableItemPrice", "variableModPrice", "subCategories")):
        reasons.add("unverified_item_price_rules")
    for group in array(body.get("modifierGroups"), "missing_modifier_groups"):
        group = object_value(group, "invalid_modifier_group")
        lo, hi = group.get("min"), group.get("max")
        if type(lo) is not int or type(hi) is not int or lo < 0 or hi < lo:
            raise PriorityCommerceError("invalid_selection_bounds")
        choices = []
        for choice in array(group.get("modifiers"), "missing_modifiers"):
            choice = object_value(choice, "invalid_modifier")
            raw_price = choice.get("price")
            delta = cents(raw_price) if raw_price is not None else None
            if delta is None:
                reasons.add("modifier_price_absent")
            if choice.get("variablePrices") or choice.get("serviceMin") or choice.get("isPreSelected"):
                reasons.add("unverified_choice_price_rules")
            choices.append({**pick(choice, FIELDS["choice"]), "name": name(choice.get("name")), "delta_cents": delta})
        if lo > len(choices):
            raise PriorityCommerceError("unsatisfied_selection")
        if (group.get("allowedPortion") not in (None, 1) or group.get("isHalf") or group.get("included")
                or group.get("variablePrices") or group.get("priceDefault") or (hi == 0 and choices)):
            reasons.add("unverified_group_price_rules")
        prices = [choice["delta_cents"] for choice in choices]
        if all(price is not None for price in prices):
            minimum += sum(sorted(prices)[:lo])
        groups.append({**pick(group, FIELDS["group"]), "name": name(group.get("name")), "choices": choices})
    return {"category_id": card["category_id"], "internal_category_id": internal,
            "item_id": card["item_id"], "catalog_price_cents": card["catalog_price_cents"],
            "detail_base_cents": base, "minimum_configured_cents": None if reasons else minimum,
            "unresolved_price_rules": sorted(reasons), "groups": groups,
            **({"variants": variants} if variants else {})}
