"""Offline normalization of observed Five Star Food Express response schemas."""
from decimal import Decimal
import json
import re

from activemenus_contract import SourceError, VENDOR, identifier, match_merchant, task_key


def mapping(value):
    if not isinstance(value, dict):
        raise SourceError("expected_object")
    return value


def array(value):
    if not isinstance(value, list):
        raise SourceError("expected_array")
    return value


def label(value):
    if not isinstance(value, str) or not value.strip():
        raise SourceError("invalid_source_label")
    return value.strip()


def source_body(packet):
    status = packet.get("status")
    if status in (401, 403):
        raise SourceError("source_authorization", status=status)
    if status != 200:
        raise SourceError("source_http_failure", status=status)
    if not packet.get("content_type", "").startswith("application/json"):
        raise SourceError("unexpected_content_type")
    data = packet.get("body")
    try:
        data = mapping(json.loads(data) if isinstance(data, str) else data)
    except json.JSONDecodeError as error:
        raise SourceError("invalid_source_json") from error
    status = data.get("status")
    if status != 200:
        message = str(data.get("message", "")).lower()
        denied = status in (401, 403) or any(word in message for word in ("access token", "api key", "unauthorized", "token expired", "invalid token"))
        raise SourceError("source_authorization" if denied else "source_application_failure", status=status)
    return data


def money(value):
    if type(value) not in (int, str) or not re.fullmatch(r"\$?-?\d+(?:\.\d{1,2})?", str(value)):
        raise SourceError("invalid_price")
    return int(Decimal(str(value).removeprefix("$")) * 100)


def number(value):
    if type(value) not in (int, str) or not re.fullmatch(r"[0-9]+", str(value)):
        raise SourceError("unsupported_quantity_rule")
    return int(value)


def flag(value):
    if value is None:
        return None
    if isinstance(value, (bool, int, str)) and value in ("Y", "1", 1):
        return True
    if isinstance(value, (bool, int, str)) and value in ("N", "0", 0):
        return False
    raise SourceError("unsupported_source_flag")


def parse_restaurant(data, target):
    restaurant_id = identifier(data.get("entityId"))
    if identifier(data.get("sourceId")) != restaurant_id or restaurant_id != target.restaurant_id:
        raise SourceError("restaurant_identity_mismatch")
    address = mapping(data.get("entityAddress"))
    location = mapping(mapping(data.get("entityAdditionalInfo")).get("deliveryLocation"))
    if flag(data.get("takeout")) is not True:
        raise SourceError("pickup_unavailable")
    merchant = label(data.get("entityName"))
    address = {key: label(address.get(key)) for key in ("address", "city", "state", "zip")}
    if data.get("merchantName"):
        if data.get("merchantZip") and data["merchantZip"] != address["zip"]:
            raise SourceError("merchant_identity_mismatch")
        match_merchant({"name":merchant, "address":address}, label(data["merchantName"]),
                       data.get("merchantCity"), data.get("merchantAddress1"))
    declared_hours = {
        day: [{key: shift.get(key) for key in ("shiftName", "openTime", "closeTime")}
              for shift in array(shifts)]
        for day, shifts in mapping(data.get("entityHours")).items()
    }
    return {"restaurant_id": restaurant_id, "menu_id": identifier(mapping(data.get("menu")).get("menuId")),
            "name": merchant, "address": address,
            "delivery_location_id": identifier(location.get("deliveryLocationId")), "declared_hours": declared_hours}


def _catalog(data, restaurant, contextual):
    menu_id = restaurant["menu_id"]
    if data.get("vendor") != VENDOR or data.get("xl_menu") is not False:
        raise SourceError("unsupported_source_schema")
    if identifier(data.get("menuId")) != menu_id or identifier(data.get("sourceId")) != menu_id:
        raise SourceError("menu_identity_mismatch")
    items, categories, popularity = {}, {}, []
    occurrence_count = 0
    seen_sections = set()
    for section in map(mapping, array(data.get("sections"))):
        section_id = section.get("menuHeadingId")
        popular = contextual and section_id == "POPULAR" and section.get("menuHeadingName") == "Most Popular"
        section_id = "POPULAR" if popular else identifier(section_id)
        if str(section.get("sourceId")) != section_id or identifier(section.get("parentId")) != menu_id:
            raise SourceError("broken_category_reference")
        if section_id in seen_sections:
            raise SourceError("duplicate_category")
        seen_sections.add(section_id)
        section_items = []
        for row in map(mapping, array(section.get("menuItems"))):
            item_id = identifier(row.get("menuItemId"))
            if (identifier(row.get("sourceId")) != item_id or str(row.get("parentId")) != section_id
                    or row.get("menuHeadingId") is not None and str(row["menuHeadingId"]) != section_id
                    or row.get("rid") is not None and identifier(row["rid"]) != restaurant["restaurant_id"]):
                raise SourceError("broken_item_reference")
            key = task_key(restaurant["restaurant_id"], menu_id, item_id)
            occurrence_count += 1
            if key in section_items:
                raise SourceError("duplicate_section_item")
            section_items.append(key)
            if popular:
                continue
            row_data = {"id": item_id, "name": label(row.get("menuItemName")),
                        "description": row.get("menuItemDescription"), "price_cents": money(row.get("menuItemPrice")),
                        "active": flag(row.get("isActive")), "hidden": flag(row.get("isHidden")),
                        "source_stock": row.get("menuItemQuantity"), "hidden_until": row.get("hiddenTill"),
                        "availability": row.get("availability"), "availability_days": row.get("availabilityDays"),
                        "has_options": row.get("hasOptions"),
                        "source_item_quantity_rules": {k: row.get(k) for k in ("menuItemMinimum", "menuItemMaximum", "menuItemIncrement")}}
            if contextual and type(row_data["has_options"]) is not bool:
                raise SourceError("unverified_catalog_option_flag")
            if key in items and items[key] != row_data:
                raise SourceError("contradictory_catalog_item")
            items[key] = row_data
        if popular:
            popularity = section_items
        else:
            categories[section_id] = {"name": label(section.get("menuHeadingName")),
                                      "description": section.get("menuHeadingDescription"), "items": section_items}
    count_field = "item_count" if contextual else "items_count"
    if data.get(count_field) != occurrence_count or not items or not set(popularity) <= items.keys():
        raise SourceError("catalog_count_or_popularity_reference_mismatch")
    return items, categories, popularity


def parse_catalog(contextual, ordinary, restaurant):
    visible, categories, popularity = _catalog(contextual, restaurant, True)
    listed, ordinary_categories, _ = _catalog(ordinary, restaurant, False)
    if not visible.keys() <= listed.keys():
        raise SourceError("contextual_item_missing_ordinary")
    for section, category in categories.items():
        other = ordinary_categories.get(section)
        if not other or other["name"] != category["name"] or not set(category["items"]) <= set(other["items"]):
            raise SourceError("catalog_membership_mismatch")
    for key, item in listed.items():
        served = visible.get(key)
        if served and any(item[k] != served[k] for k in ("name", "description", "price_cents", "hidden")):
            raise SourceError("catalog_item_mismatch")
        item["has_options"] = served["has_options"] if served else None
        if item["price_cents"] == 0:
            item["price_basis"] = "option_dependent_zero_base" if item["has_options"] else "unverified_zero_base"
            item["source_base_price_cents"] = 0
            item["price_cents"] = None
        item["category_ids"] = sorted(section for section, cat in ordinary_categories.items() if key in cat["items"])
        item["contextual_category_ids"] = sorted(section for section, cat in categories.items() if key in cat["items"])
        item["eligible"] = bool(served and item["active"] is True and item["hidden"] is False)
    return {"items": listed, "categories": ordinary_categories, "contextual_categories": categories, "popularity": popularity}


def _group(data, seen, unresolved):
    group_id = identifier(data.get("menuOptionId"))
    if group_id in seen or data.get("parentId") not in ("", None):
        raise SourceError("broken_option_group_reference")
    seen.add(group_id)
    rules = {key: number(data.get(key)) for key in ("minSelect", "maxSelect", "minAggregate", "maxAggregate",
                                                  "minSubOptionQuantity", "maxSubOptionQuantity", "step")}
    redundant = flag(data.get("allowRedundantSubOptions"))
    required = data.get("required")
    if (required is not None and type(required) is not bool or (rules["minSelect"] > 0) != (required is True)
            or rules["maxSelect"] < rules["minSelect"] or rules["maxSelect"] == 0 or redundant is None
            or redundant and (not rules["step"] or not rules["maxSubOptionQuantity"] or not rules["maxAggregate"])):
        unresolved.add("unverified_selection_or_quantity_rules")
    for minimum, maximum in (("minAggregate", "maxAggregate"), ("minSubOptionQuantity", "maxSubOptionQuantity")):
        if rules[minimum] > rules[maximum] or not redundant and (rules[minimum] or rules[maximum]):
            unresolved.add("unverified_selection_or_quantity_rules")
    choices, seen_choices = [], set()
    for row in map(mapping, array(data.get("menuSubOptions"))):
        key = identifier(row.get("menuSubOptionId"))
        if identifier(row.get("parentId")) != group_id or key in seen_choices:
            raise SourceError("broken_option_choice_reference")
        seen_choices.add(key)
        nested = row.get("menuOptions")
        if "menuOptions" not in row or nested not in ("", [], None):
            unresolved.add("unverified_nested_options")
        if row.get("menuSubOptionBasePrice") is not None or flag(row.get("menuSubOptionSpecifyMarkup")) is not False:
            unresolved.add("unverified_option_price_basis")
        default = flag(row.get("isDefault"))
        active = flag(row.get("active"))
        if default is not False or active is None:
            unresolved.add("unverified_choice_state")
        quantity = row.get("quantity")
        if quantity not in (1, "1"):
            unresolved.add("unverified_choice_quantity")
        delta = money(row.get("menuSubOptionPrice"))
        if delta < 0:
            unresolved.add("unverified_modifier_credit")
        choices.append({"id": key, "name": label(row.get("menuSubOptionName")),
                        "price_delta_cents": delta, "active": active, "source_default": default,
                        "source_quantity": row.get("quantity"), "source_nested_options": nested})
    if not choices or (required and sum(choice["active"] is True for choice in choices) < rules["minSelect"]):
        unresolved.add("unverified_selection_or_quantity_rules")
    return {"id": group_id, "name": label(data.get("menuOptionName")), "prompt": data.get("menuOptionPrompt"),
            "required": required, "selection": {k: rules[k] for k in ("minSelect", "maxSelect")},
            "quantity": {k: rules[k] for k in ("minAggregate", "maxAggregate", "minSubOptionQuantity", "maxSubOptionQuantity", "step")}
            | {"allow_redundant": redundant}, "choices": choices}


def parse_detail(data, item, restaurant):
    item_id = identifier(data.get("menuItemId"))
    if (item_id != item["id"] or identifier(data.get("sourceId")) != item_id
            or identifier(data.get("rid")) != restaurant["restaurant_id"]
            or identifier(data.get("parentId")) != identifier(data.get("menuHeadingId"))
            or str(data["parentId"]) not in item["category_ids"]
            or label(data.get("menuItemName")) != item["name"]
            or money(data.get("menuItemPrice")) != item.get("source_base_price_cents", item["price_cents"])):
        raise SourceError("detail_identity_or_price_mismatch")
    groups = array(data.get("menuOptions"))
    if bool(groups) != item["has_options"]:
        raise SourceError("detail_option_presence_mismatch")
    unresolved = set()
    for field in ("menuItemMinimum", "menuItemMaximum", "menuItemIncrement"):
        if field not in data or data[field] is not None and number(data[field]) != 0:
            unresolved.add("unverified_item_quantity_rules")
    if item.get("price_basis") == "option_dependent_zero_base":
        unresolved.add("unverified_option_dependent_base_price")
    if item.get("price_basis") == "unverified_zero_base":
        unresolved.add("unverified_zero_base_price")
    seen = set()
    parsed = [_group(mapping(group), seen, unresolved) for group in groups]
    return {"id": item_id, "price_cents": item["price_cents"], "option_groups": parsed, "unresolved_rules": sorted(unresolved)}
