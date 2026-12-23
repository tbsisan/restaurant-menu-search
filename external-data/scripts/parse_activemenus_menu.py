"""Offline normalization of observed Five Star Food Express response schemas.

Provides:
- Low-level Five Star Lightning API parsers (`source_body`, `parse_restaurant`,
  `parse_catalog`, `parse_detail`) used by the capture worker and replay
  lifecycle validator.
- Lossless content-addressed `option_groups_table` compaction and transparent
  expansion (`compact_activemenus_document`, `expand_activemenus_document`)
  following `menu_options_storage.py` (`option_groups_storage_version: 1`,
  `og_<10-hex>` references) for ActiveMenus raw checkpoints and publications.
- Canonical `menu_matcher`-ready publication parsing (`parse_publication` and
  CLI entry point) with deduplicated `option_groups_table` by default
  (`--inline-options` opt-out).
"""
import argparse
import copy
from decimal import Decimal
import hashlib
import json
from pathlib import Path
import re

from activemenus_contract import SourceError, VENDOR, identifier, match_merchant, task_key
from menu_capture_storage import atomic_json
from menu_options_storage import REF_PREFIX, STORAGE_VERSION, TABLE_KEY, VERSION_KEY, _is_group_ref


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


def _format_cents(value):
    if isinstance(value, int) and not isinstance(value, bool):
        return f"${value / 100:.2f}"
    return None


def _intern_option_group(group, table):
    encoded = json.dumps(group, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    digest_hex = hashlib.sha256(encoded).hexdigest()
    gid = REF_PREFIX + digest_hex[:10]
    if gid in table and table[gid] != group:
        gid = REF_PREFIX + digest_hex[:16]
    if gid not in table:
        table[gid] = copy.deepcopy(group)
    return gid


def _validate_option_table(doc):
    if VERSION_KEY in doc:
        version = doc[VERSION_KEY]
        if type(version) is not int or version != STORAGE_VERSION:
            raise SourceError("unsupported_option_groups_storage_version")
    if TABLE_KEY not in doc:
        if VERSION_KEY in doc:
            raise SourceError("invalid_option_groups_table")
        return None
    table = doc[TABLE_KEY]
    if not isinstance(table, dict):
        raise SourceError("invalid_option_groups_table")
    return table


def _resolve_table_group(ref_or_group, table):
    if _is_group_ref(ref_or_group):
        group = table.get(ref_or_group)
        if not isinstance(group, dict):
            raise SourceError("missing_option_group_reference")
        resolved = copy.deepcopy(group)
    elif isinstance(ref_or_group, dict):
        resolved = copy.deepcopy(ref_or_group)
    else:
        raise SourceError("invalid_option_group_entry")
    for list_key in ("options", "choices"):
        children = resolved.get(list_key)
        if isinstance(children, list):
            for child in children:
                if not isinstance(child, dict):
                    continue
                if isinstance(child.get("nested_group_ids"), list):
                    child["nested"] = [_resolve_table_group(ng, table) for ng in child.pop("nested_group_ids")]
                elif isinstance(child.get("nested"), list):
                    child["nested"] = [_resolve_table_group(ng, table) for ng in child["nested"]]
    return resolved


def _compact_entry_map(entries, table):
    if not isinstance(entries, dict):
        return
    for entry in entries.values():
        if not isinstance(entry, dict):
            continue
        value = entry.get("value")
        if not isinstance(value, dict):
            continue
        groups = value.get("option_groups")
        if isinstance(groups, list) and groups:
            value["option_groups"] = [
                _intern_option_group(group, table) if isinstance(group, dict) else group
                for group in groups
            ]


def _expand_entry_map(entries, table):
    if not isinstance(entries, dict):
        return
    for entry in entries.values():
        if not isinstance(entry, dict):
            continue
        value = entry.get("value")
        if not isinstance(value, dict):
            continue
        groups = value.get("option_groups")
        if isinstance(groups, list):
            value["option_groups"] = [_resolve_table_group(group, table) for group in groups]


def compact_activemenus_document(doc):
    """Losslessly deduplicate ActiveMenus option_groups into option_groups_table.

    Supports ActiveMenus raw checkpoints (`scopes[*].entries[*].value.option_groups`
    and legacy `entries[*].value.option_groups`) and raw publications
    (`details[*].value.option_groups`, `failures[*].value.option_groups`).
    """
    if not isinstance(doc, dict):
        return copy.deepcopy(doc)
    working = expand_activemenus_document(doc) if TABLE_KEY in doc or VERSION_KEY in doc else copy.deepcopy(doc)
    table = {}
    scopes = working.get("scopes")
    if isinstance(scopes, dict):
        for scope in scopes.values():
            if isinstance(scope, dict):
                _compact_entry_map(scope.get("entries"), table)
    _compact_entry_map(working.get("entries"), table)
    _compact_entry_map(working.get("details"), table)
    _compact_entry_map(working.get("failures"), table)
    out = {k: v for k, v in working.items() if k not in (TABLE_KEY, VERSION_KEY)}
    if table:
        out[VERSION_KEY] = STORAGE_VERSION
        out[TABLE_KEY] = table
    return out


def expand_activemenus_document(doc):
    """Transparently expand option_groups_table references in ActiveMenus documents.

    Preserves non-deduped legacy checkpoints/publications unchanged (as a copy).
    Raises SourceError if option_groups_storage_version is unsupported or a
    referenced option group is missing from option_groups_table.
    """
    if not isinstance(doc, dict):
        return copy.deepcopy(doc)
    table = _validate_option_table(doc)
    if table is None:
        return copy.deepcopy(doc)
    out = {k: copy.deepcopy(v) for k, v in doc.items() if k not in (TABLE_KEY, VERSION_KEY)}
    scopes = out.get("scopes")
    if isinstance(scopes, dict):
        for scope in scopes.values():
            if isinstance(scope, dict):
                _expand_entry_map(scope.get("entries"), table)
    _expand_entry_map(out.get("entries"), table)
    _expand_entry_map(out.get("details"), table)
    _expand_entry_map(out.get("failures"), table)
    items = out.get("items")
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            if isinstance(item.get("option_group_ids"), list):
                item["options"] = [_resolve_table_group(g, table) for g in item.pop("option_group_ids")]
            elif isinstance(item.get("options"), list):
                item["options"] = [_resolve_table_group(g, table) for g in item["options"]]
            elif isinstance(item.get("option_groups"), list):
                item["option_groups"] = [_resolve_table_group(g, table) for g in item["option_groups"]]
    return out


def _convert_parsed_group(group, table, stats):
    stats["group_refs"] += 1
    sel = group.get("selection") or {}
    options = []
    for choice in group.get("choices") or []:
        stats["choices"] += 1
        delta = choice.get("price_delta_cents")
        options.append({
            "name": choice.get("name") or "",
            "price_cents": delta,
            "price": _format_cents(delta),
            "active": choice.get("active"),
            "source_default": choice.get("source_default"),
        })
    normalized = {
        "name": group.get("name") or "",
        "prompt": group.get("prompt") or "",
        "required": bool(group.get("required")),
        "min_selections": sel.get("minSelect", 0),
        "max_selections": sel.get("maxSelect", 0),
        "quantity": copy.deepcopy(group.get("quantity")),
        "options": options,
    }
    if table is not None:
        return _intern_option_group(normalized, table)
    return normalized


def parse_publication(document, *, response_path=None, dedup_options=True, validate=False):
    """Parse an ActiveMenus publication JSON into menu_matcher-ready canonical JSON.

    Transparently accepts both deduplicated (`option_groups_table`) and legacy
    inline ActiveMenus raw publications. By default emits content-addressed
    `option_groups_table` (`option_groups_storage_version: 1`, `og_<10-hex>`)
    resolved directly by `menu_matcher.adapters.load_menu`; pass
    `dedup_options=False` (`--inline-options`) to emit expanded inline options.
    """
    doc = expand_activemenus_document(document)
    if (not isinstance(doc, dict) or doc.get("provider") != "activemenus"
            or not isinstance(doc.get("catalog"), dict)
            or not isinstance(doc["catalog"].get("items"), dict)):
        raise SourceError("invalid_publication")
    if validate:
        from activemenus_contract import storefront
        from activemenus_lifecycle import validate_publication
        validate_publication(doc, storefront(doc["source_url"]), requested=doc.get("requested_pickup_at"))

    catalog = doc["catalog"]
    context = doc.get("context") or {}
    restaurant = doc.get("restaurant") or {}
    details = doc.get("details") or {}
    daypart_coverage = doc.get("daypart_coverage") if isinstance(doc.get("daypart_coverage"), dict) else None
    daypart_assessment = doc.get("daypart_assessment") if isinstance(doc.get("daypart_assessment"), dict) else None
    single_slice_meta = (
        daypart_coverage["slices"][0]
        if daypart_coverage and isinstance(daypart_coverage.get("slices"), list) and len(daypart_coverage["slices"]) == 1
        else None
    )
    fulfillment = context.get("order_mode") or "pickup"
    ordinary_cats = catalog.get("categories") or {}
    contextual_cats = catalog.get("contextual_categories") or {}
    popularity_keys = list(catalog.get("popularity") or [])
    popularity_set = set(popularity_keys)

    ordered_keys = []
    seen_keys = set()
    for cat in (*contextual_cats.values(), *ordinary_cats.values()):
        for key in cat.get("items") or ():
            if key in catalog["items"] and key not in seen_keys:
                seen_keys.add(key)
                ordered_keys.append(key)
    for key in catalog["items"]:
        if key not in seen_keys:
            seen_keys.add(key)
            ordered_keys.append(key)

    table = {} if dedup_options else None
    stats = {"group_refs": 0, "choices": 0}
    canonical_items = []
    for key in ordered_keys:
        raw = catalog["items"][key]
        cat_ids = list(raw.get("contextual_category_ids") or raw.get("category_ids") or [])
        section_names = []
        for cid in cat_ids:
            cname = (contextual_cats.get(cid) or ordinary_cats.get(cid) or {}).get("name")
            if cname and cname not in section_names:
                section_names.append(cname)
        primary_category = section_names[0] if section_names else "Uncategorized"
        sections = [*section_names, "Most Ordered"] if key in popularity_set else list(section_names)

        detail_receipt = details.get(key)
        detail_val = detail_receipt.get("value") if isinstance(detail_receipt, dict) else None
        raw_groups = (detail_val.get("option_groups") if isinstance(detail_val, dict) else None) or []
        converted_groups = [_convert_parsed_group(group, table, stats) for group in raw_groups]

        price_cents = raw.get("price_cents")
        price_basis = raw.get("price_basis") or "base"
        entry = {
            "id": raw["id"],
            "item_id": raw["id"],
            "task_key": key,
            "name": raw["name"],
            "title": raw["name"],
            "description": raw.get("description") or "",
            "ingredients_or_description": raw.get("description") or "",
            "category": primary_category,
            "sections": sections,
            "category_ids": list(raw.get("category_ids") or []),
            "contextual_category_ids": list(raw.get("contextual_category_ids") or []),
            "price_cents": price_cents,
            "price": _format_cents(price_cents),
            "currency": "USD",
            "price_basis": price_basis,
            "fulfillment": fulfillment,
            "eligible": bool(raw.get("eligible")),
            "active": raw.get("active"),
            "hidden": raw.get("hidden"),
            "has_options": raw.get("has_options"),
            "options_captured": detail_val is not None,
        }
        if raw.get("source_base_price_cents") is not None:
            entry["source_base_price_cents"] = raw["source_base_price_cents"]
        if raw.get("availability") is not None:
            entry["availability"] = raw["availability"]
        if raw.get("availability_days") is not None:
            entry["availability_days"] = raw["availability_days"]
        if raw.get("observed_slices") is not None:
            entry["observed_slices"] = list(raw["observed_slices"])
        elif single_slice_meta is not None and single_slice_meta.get("slice_id"):
            entry["observed_slices"] = [single_slice_meta["slice_id"]]
        if raw.get("dayparts") is not None:
            entry["dayparts"] = list(raw["dayparts"])
        elif single_slice_meta is not None and single_slice_meta.get("label"):
            entry["dayparts"] = [single_slice_meta["label"]]
        if raw.get("daypart_variant"):
            entry["daypart_variant"] = True
        if raw.get("canonical_source_item_id") is not None:
            entry["canonical_source_item_id"] = raw["canonical_source_item_id"]
        if raw.get("canonical_task_key") is not None:
            entry["canonical_task_key"] = raw["canonical_task_key"]
        if detail_val is not None:
            entry["source_option_group_ids"] = [
                g["id"] for g in raw_groups if isinstance(g, dict) and g.get("id")
            ]
        if table is not None:
            entry["option_group_ids"] = converted_groups
        else:
            entry["options"] = converted_groups
        canonical_items.append(entry)

    menu_sections = []
    for cid, cat in ordinary_cats.items():
        ctx_cat = contextual_cats.get(cid)
        sec_entry = {
            "section_id": cid,
            "section": cat["name"],
            "description": cat.get("description"),
            "item_ids": [catalog["items"][k]["id"] for k in cat.get("items") or () if k in catalog["items"]],
            "contextual": cid in contextual_cats,
        }
        sec_slices = (ctx_cat or cat).get("observed_slices")
        sec_dayparts = (ctx_cat or cat).get("dayparts")
        if sec_slices is not None:
            sec_entry["observed_slices"] = list(sec_slices)
        if sec_dayparts is not None:
            sec_entry["dayparts"] = list(sec_dayparts)
        menu_sections.append(sec_entry)
    popular_item_ids = [catalog["items"][k]["id"] for k in popularity_keys if k in catalog["items"]]

    source_meta = {
        "platform": "activemenus",
        "schema": doc.get("schema"),
        "source_url": doc.get("source_url"),
        "run_id": doc.get("run_id"),
        "order_mode": fulfillment,
        "requested_pickup_at": doc.get("requested_pickup_at"),
        "restaurant": restaurant,
        "context": context,
        "menu_complete": bool(doc.get("menu_complete")),
        "batch_complete": bool(doc.get("batch_complete")),
        "runtime_verified": bool(doc.get("runtime_verified")),
    }
    if isinstance(doc.get("daypart_probe"), dict):
        source_meta["daypart_probe"] = copy.deepcopy(doc["daypart_probe"])
    if response_path is not None:
        source_meta["response_path"] = response_path

    output = {
        "schema_version": 1,
        "provider": "activemenus",
        "order_mode": fulfillment,
        "source": source_meta,
        "counts": {
            "categories": len(menu_sections),
            "items": len(canonical_items),
            "eligible_items": sum(1 for item in canonical_items if item["eligible"]),
            "details_captured": sum(1 for item in canonical_items if item["options_captured"]),
            "option_group_refs": stats["group_refs"],
            "option_groups_unique": len(table) if table is not None else stats["group_refs"],
            "option_choices": stats["choices"],
        },
        "popular_item_ids": popular_item_ids,
        "menu_sections": menu_sections,
        "items": canonical_items,
    }
    if daypart_coverage is not None:
        output["daypart_coverage"] = copy.deepcopy(daypart_coverage)
    if daypart_assessment is not None:
        output["daypart_assessment"] = copy.deepcopy(daypart_assessment)
    if table is not None:
        output[VERSION_KEY] = STORAGE_VERSION
        output[TABLE_KEY] = table
    return output


def main(argv=None):
    cli = argparse.ArgumentParser(
        description="Parse an ActiveMenus raw publication JSON into menu_matcher-ready canonical JSON."
    )
    cli.add_argument("input", type=Path, help="ActiveMenus raw publication JSON path")
    cli.add_argument("output", type=Path, help="Canonical parsed menu JSON output path")
    cli.add_argument(
        "--inline-options",
        action="store_true",
        help="Write expanded inline options per item instead of deduplicated option_groups_table.",
    )
    cli.add_argument(
        "--validate",
        action="store_true",
        help="Replay-verify raw publication evidence before parsing.",
    )
    args = cli.parse_args(argv)
    if args.input.resolve() == args.output.resolve():
        cli.error("use a separate output path to preserve the raw publication")
    document = json.loads(args.input.read_text(encoding="utf-8"))
    parsed = parse_publication(
        document,
        response_path=str(args.input),
        dedup_options=not args.inline_options,
        validate=args.validate,
    )
    atomic_json(args.output, parsed)
    extra = f", {len(parsed[TABLE_KEY])} deduplicated option groups" if TABLE_KEY in parsed else ""
    print(f"Wrote {args.output} ({parsed['counts']['categories']} sections, {parsed['counts']['items']} items{extra})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
