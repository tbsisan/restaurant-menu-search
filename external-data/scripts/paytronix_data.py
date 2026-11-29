"""Parse observed Paytronix tier catalogs and single-item detail."""
from copy import deepcopy
from decimal import Decimal, InvalidOperation
import re

from paytronix_contract import PaytronixError, endpoint, identifier, validate_context


def object_value(value, label):
    if not isinstance(value, dict):
        raise PaytronixError(f"invalid_{label}")
    return value


def array(value, label):
    if not isinstance(value, list):
        raise PaytronixError(f"invalid_{label}")
    return value


def name(value):
    if not isinstance(value, str) or not value.strip():
        raise PaytronixError("invalid_name")
    return value.strip()


def boolean(value):
    if type(value) is bool:
        return value
    raise PaytronixError("invalid_flag")


def natural(value):
    if type(value) is not int or value < 0:
        raise PaytronixError("invalid_integer")
    return value


def cents(value):
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        raise PaytronixError("invalid_price")
    try:
        amount = Decimal(str(value)) * 100
        if not amount.is_finite() or amount < 0 or amount != amount.to_integral_value():
            raise InvalidOperation
        return int(amount)
    except (ValueError, InvalidOperation):
        raise PaytronixError("invalid_price") from None


def source_id(raw, fallback):
    identity = raw.get("id")
    if identity is None:
        return fallback
    if not isinstance(identity, (str, int)) or isinstance(identity, bool) or str(identity) == "":
        raise PaytronixError("invalid_optional_id")
    return str(identity)


def response_body(packet, kind, wanted_id):
    packet = object_value(packet, "packet")
    endpoint(packet.get("path"), kind, wanted_id)
    if packet.get("status") != 200:
        raise PaytronixError("source_http_failure")
    body = object_value(packet.get("body"), "response_body")
    if body.get("id") != wanted_id or body.get("error") or body.get("errors"):
        raise PaytronixError("response_identity_or_application_error")
    return body


def price_variants(raw, item_id):
    variants = []
    for index, entry in enumerate(array(raw, "prices")):
        obj = object_value(entry, "price")
        variants.append({
            "id": source_id(obj, f"{item_id}:price:{index}"),
            "name": name(obj.get("name")),
            "price_cents": cents(obj.get("price")),
            "is_default": boolean(obj.get("is_default")),
            "display_order": natural(obj.get("o")),
        })
    if not variants or len({row["id"] for row in variants}) != len(variants):
        raise PaytronixError("invalid_price_variants")
    return variants


def summary(raw, context):
    raw = object_value(raw, "item")
    item_id = identifier(raw.get("id"))
    if raw.get("restaurant") != context["location_id"] or raw.get("tz") != context["timezone"]:
        raise PaytronixError("item_location_mismatch")
    active = natural(raw.get("active"))
    if active not in (0, 1):
        raise PaytronixError("unsupported_active_flag")
    variants = price_variants(raw.get("prices"), item_id)
    if len([v for v in variants if v["is_default"]]) > 1:
        raise PaytronixError("conflicting_price_defaults")
    display = raw.get("display_price")
    if not isinstance(display, str) or not re.fullmatch(r"\d+(?:\.\d{1,2})?(?:\s*-\s*\d+(?:\.\d{1,2})?)?", display):
        raise PaytronixError("invalid_display_price")
    return {
        "id": item_id,
        "name": name(raw.get("name")),
        "description": raw.get("description"),
        "source_category": name(raw.get("category")),
        "price_variants": variants,
        "display_price": display,
        "active": bool(active),
        "is_sold_out": boolean(raw.get("is_sold_out")),
        "can_order": boolean(raw["can_order"]) if "can_order" in raw else None,
        "has_options": boolean(raw.get("has_options")),
        "dates": deepcopy(array(raw.get("dates"), "dates")),
        "available_combos": deepcopy(array(raw.get("available_combos"), "combo_references")),
        "images": deepcopy(array(raw.get("images"), "images")),
    }


def parse_catalog(packet, context):
    validate_context(context)
    location = context["location_id"]
    body = response_body(packet, "catalog", location)
    categories, items = {}, {}
    for raw in array(body.get("menu"), "menu"):
        cat = object_value(raw, "category")
        cat_id = identifier(cat.get("id"))
        if cat_id in categories:
            raise PaytronixError("duplicate_category")
        if cat.get("tz") != context["timezone"]:
            raise PaytronixError("category_timezone_mismatch")
        cat_name = name(cat.get("name"))
        members = []
        for item in array(cat.get("items"), "category_items"):
            row = summary(item, context)
            item_id = row["id"]
            if item_id in items:
                other = items[item_id]
                if any(other[k] != v for k, v in row.items() if k != "source_category"):
                    raise PaytronixError("conflicting_item_identity")
                if cat_id in other["category_ids"]:
                    raise PaytronixError("duplicate_category_item")
                other["category_ids"].append(cat_id)
            else:
                items[item_id] = {**row, "category_ids": [cat_id]}
            members.append(item_id)
        categories[cat_id] = {"id": cat_id, "name": cat_name, "display_order": natural(cat.get("o")),
                              "is_online": boolean(cat.get("o_m")), "item_ids": members}
    if not items:
        raise PaytronixError("empty_catalog")
    return {"location_id": location, "name": name(body.get("name")), "can_order": boolean(body.get("can_order")),
            "categories": list(categories.values()), "items": items}


def option_group(raw, item_id, index):
    obj = object_value(raw, "group")
    group_id = source_id(obj, f"{item_id}:group:{index}")
    minimum, maximum = natural(obj.get("min")), natural(obj.get("max"))
    if maximum and maximum < minimum:
        raise PaytronixError("conflicting_option_bounds")
    rules = {key: obj[key] for key in ("min", "max")}
    rules.update({key: boolean(obj.get(key)) for key in ("multiselect", "complex", "quantities")})
    rules["free_opts"] = natural(obj.get("free_opts"))
    rules["opt_credit"] = cents(obj.get("opt_credit"))
    choices = []
    nested = False
    for ordinal, row in enumerate(array(obj.get("options"), "group_choices")):
        choice = object_value(row, "choice")
        nested = nested or bool(choice.get("nested_unverified") or choice.get("option_groups") or choice.get("groups") or choice.get("options"))
        choices.append({
            "id": source_id(choice, f"{group_id}:choice:{ordinal}"),
            "name": name(choice.get("name")),
            "price_delta_cents": cents(choice.get("price")),
            "is_default": boolean(choice.get("is_default")),
            "is_disabled": boolean(choice.get("is_disabled")),
            "display_order": natural(choice.get("o")),
        })
    if not choices or len({choice["id"] for choice in choices}) != len(choices):
        raise PaytronixError("invalid_group_choices")
    unsupported = []
    if rules["complex"] or rules["quantities"] or rules["free_opts"] or rules["opt_credit"]:
        unsupported.append("unverified_advanced_group_rules")
    if nested:
        unsupported.append("unverified_nested_choices")
    if maximum == 0:
        unsupported.append("unverified_zero_maximum")
    return {
        "id": group_id, "name": name(obj.get("name")), "display_order": natural(obj.get("o")),
        "required": minimum > 0, "min_select": minimum, "max_select": maximum or None,
        "raw_rules": {**rules, "opt_credit": obj["opt_credit"]}, "choices": choices,
        "unsupported": unsupported,
    }


def parse_detail(packet, context, item):
    validate_context(context)
    body = response_body(packet, "detail", item["id"])
    all_fields = summary(body, context)
    for key in ("name", "price_variants", "display_price", "is_sold_out", "active", "available_combos"):
        if all_fields[key] != item[key]:
            raise PaytronixError("detail_catalog_mismatch")
    groups = [option_group(raw, item["id"], index)
              for index, raw in enumerate(array(body.get("option_groups"), "option_groups"))]
    if len({group["id"] for group in groups}) != len(groups):
        raise PaytronixError("duplicate_option_group")
    unsupported = {reason for group in groups for reason in group["unsupported"]}
    if all_fields["available_combos"]:
        unsupported.add("unverified_combo_references")
    if bool(groups) != all_fields["has_options"]:
        unsupported.add("detail_option_flag_mismatch")
    return {**all_fields, "option_groups": groups,
            "options_confirmed_empty": not groups and not all_fields["has_options"],
            "unsupported": sorted(unsupported)}
