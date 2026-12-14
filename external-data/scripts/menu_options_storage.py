#!/usr/bin/env python3
"""Content-addressed deduplicated option-group storage for menu harvests and parsed menus.

Solves the >50 MB per-restaurant disk bloat observed when identical modifier trees
(e.g. pizza toppings, salad/side add/extra/lite/no modifiers, drink/side upsells) are
inlined separately inside every menu item.

How it works:
  - Every unique option group (recursively bottom-up, including nested child groups) is
    stored ONCE in a top-level ``option_groups_table: {"og_<10-hex>": <group_dict>}`` map
    marked with ``option_groups_storage_version: 1``.
  - Items (and parent options with nested modifier groups) store compact ``"og_<10-hex>"``
    string references instead of repeating multi-kilobyte/megabyte modifier subtrees.
  - For raw DoorDash ``item_page.optionLists`` harvests, per-instance POS option UUIDs
    (``id``, ``externalId``, ``storeId``, ``optionListCollectionId``) and empty/default
    GraphQL boilerplate (``__typename``, ``""``, ``null``, ``[]``, default zeros) are
    omitted from interned templates while preserving 100% of menu-semantic data (names,
    prices, descriptions, selection min/max/required/free rules, dietary/option tags,
    cross-sell ``type``, and arbitrary ``nestedExtrasList`` depth). Measured reduction:
    Malek Al-Kabob 50.38 MB -> ~165 KB (indent=2) / ~101 KB (compact), with bit-for-bit
    identical parsed output from ``parse_doordash_itempage.py``.
  - For Toast, Grubhub, Uber Eats, and parsed DoorDash menus, groups are interned
    losslessly so ``expand_menu_options(compact_menu_options(doc))`` round-trips cleanly.

CLI usage (read-only inspection by default; never overwrites existing files unless asked):
  python3 external-data/scripts/menu_options_storage.py --inspect <path_or_dir>
  python3 external-data/scripts/menu_options_storage.py --compact <input.json> <output.json>
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from pathlib import Path
from typing import Any


STORAGE_VERSION = 1
TABLE_KEY = "option_groups_table"
VERSION_KEY = "option_groups_storage_version"
REF_PREFIX = "og_"


def _is_group_ref(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(REF_PREFIX) and len(value) >= 8


def _intern_group(group: dict[str, Any], table: dict[str, dict[str, Any]]) -> str:
    encoded = json.dumps(group, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    gid = REF_PREFIX + hashlib.sha256(encoded).hexdigest()[:10]
    if gid not in table:
        table[gid] = group
    return gid


# ---------------------------------------------------------------------------
# 1. DoorDash raw harvest (`spike_doordash_network_capture.py`: items[*].item_page.optionLists)
# ---------------------------------------------------------------------------

def _clean_doordash_option(opt: dict[str, Any], table: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Keep all menu-semantic fields of a DoorDash GraphQL option; intern nested groups."""
    out: dict[str, Any] = {"name": opt.get("name") or ""}
    if opt.get("unitAmount") not in (None, 0):
        out["unitAmount"] = opt["unitAmount"]
    if opt.get("displayString"):
        out["displayString"] = opt["displayString"]
    if opt.get("currency") not in (None, "", "USD"):
        out["currency"] = opt["currency"]
    if opt.get("decimalPlaces") not in (None, 2):
        out["decimalPlaces"] = opt["decimalPlaces"]
    if opt.get("description"):
        out["description"] = opt["description"]
    if opt.get("defaultQuantity") not in (None, 0):
        out["defaultQuantity"] = opt["defaultQuantity"]
    if opt.get("minOptionChoiceQuantity") not in (None, 0):
        out["minOptionChoiceQuantity"] = opt["minOptionChoiceQuantity"]
    if opt.get("maxOptionChoiceQuantity") not in (None, 0, 1):
        out["maxOptionChoiceQuantity"] = opt["maxOptionChoiceQuantity"]
    if opt.get("chargeAbove") not in (None, 0):
        out["chargeAbove"] = opt["chargeAbove"]
    if opt.get("chargeAboveDisplayString"):
        out["chargeAboveDisplayString"] = opt["chargeAboveDisplayString"]
    if opt.get("strikethroughPrice") is not None:
        out["strikethroughPrice"] = opt["strikethroughPrice"]
    if opt.get("caloricInfoDisplayString"):
        out["caloricInfoDisplayString"] = opt["caloricInfoDisplayString"]
    if opt.get("servingSizeDisplayString"):
        out["servingSizeDisplayString"] = opt["servingSizeDisplayString"]
    if opt.get("dietaryTagsList"):
        out["dietaryTagsList"] = list(opt["dietaryTagsList"])
    if opt.get("optionTagsList"):
        out["optionTagsList"] = list(opt["optionTagsList"])
    if opt.get("isRequiredForOptionPromo") is True:
        out["isRequiredForOptionPromo"] = True

    for nested_key in ("nestedExtrasList", "defaultOptionListsList", "optionLists"):
        raw_nested = opt.get(nested_key)
        if isinstance(raw_nested, list) and raw_nested:
            out[nested_key] = [
                _clean_and_intern_doordash_group(cg, table) if isinstance(cg, dict) else cg
                for cg in raw_nested
            ]
    return out


def _clean_and_intern_doordash_group(group: dict[str, Any], table: dict[str, dict[str, Any]]) -> str:
    """Keep all menu-semantic fields of a DoorDash GraphQL optionList and intern bottom-up."""
    out: dict[str, Any] = {"name": group.get("name") or ""}
    gtype = group.get("type")
    if gtype and gtype != "extra_option":
        out["type"] = gtype
    if group.get("subtitle"):
        out["subtitle"] = group["subtitle"]
    if group.get("selectionNode"):
        out["selectionNode"] = group["selectionNode"]
    if group.get("isOptional") is False:
        out["isOptional"] = False
    elif group.get("isOptional") is True:
        out["isOptional"] = True

    for int_key in ("minNumOptions", "maxNumOptions"):
        val = group.get(int_key)
        if val is not None:
            out[int_key] = val

    for int_key in (
        "minAggregateOptionsQuantity",
        "maxAggregateOptionsQuantity",
        "minOptionChoiceQuantity",
        "maxOptionChoiceQuantity",
        "numFreeOptions",
    ):
        val = group.get(int_key)
        if val not in (None, 0, "0"):
            out[int_key] = val

    raw_opts = group.get("options")
    if isinstance(raw_opts, list):
        out["options"] = [
            _clean_doordash_option(o, table) if isinstance(o, dict) else o
            for o in raw_opts
        ]
    else:
        out["options"] = []
    return _intern_group(out, table)


def _expand_doordash_group(ref_or_group: Any, table: dict[str, dict[str, Any]]) -> Any:
    if _is_group_ref(ref_or_group) and ref_or_group in table:
        group = copy.deepcopy(table[ref_or_group])
    elif isinstance(ref_or_group, dict):
        group = copy.deepcopy(ref_or_group)
    else:
        return copy.deepcopy(ref_or_group)

    group.setdefault("type", "extra_option")
    group.setdefault("isOptional", True)
    group.setdefault("numFreeOptions", 0)
    opts = group.get("options")
    if isinstance(opts, list):
        expanded_opts = []
        for o in opts:
            if not isinstance(o, dict):
                expanded_opts.append(o)
                continue
            oc = dict(o)
            oc.setdefault("unitAmount", 0)
            oc.setdefault("description", "")
            for nested_key in ("nestedExtrasList", "defaultOptionListsList", "optionLists"):
                if isinstance(oc.get(nested_key), list):
                    oc[nested_key] = [_expand_doordash_group(cg, table) for cg in oc[nested_key]]
            expanded_opts.append(oc)
        group["options"] = expanded_opts
    return group


def compact_doordash_harvest(doc: dict[str, Any]) -> dict[str, Any]:
    """Compact DoorDash harvest document by deduplicating ``item_page.optionLists`` recursively."""
    if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
        return copy.deepcopy(doc)
    # If already compacted, expand first so repeated compaction is idempotent
    working = expand_doordash_harvest(doc) if TABLE_KEY in doc else doc

    table: dict[str, dict[str, Any]] = {}
    new_items: list[Any] = []
    saw_option_lists = False

    for item in working["items"]:
        if not isinstance(item, dict):
            new_items.append(copy.deepcopy(item))
            continue
        ic = copy.deepcopy(item)
        ip = ic.get("item_page")
        if isinstance(ip, dict) and isinstance(ip.get("optionLists"), list):
            saw_option_lists = True
            ip["optionLists"] = [
                _clean_and_intern_doordash_group(g, table) if isinstance(g, dict) else g
                for g in ip["optionLists"]
            ]
        new_items.append(ic)

    out = {k: copy.deepcopy(v) for k, v in working.items() if k not in ("items", TABLE_KEY, VERSION_KEY)}
    if saw_option_lists and table:
        out[VERSION_KEY] = STORAGE_VERSION
        out[TABLE_KEY] = table
    out["items"] = new_items
    return out


def expand_doordash_harvest(doc: dict[str, Any]) -> dict[str, Any]:
    """Expand a compacted DoorDash harvest back to inline ``item_page.optionLists`` dicts."""
    if not isinstance(doc, dict) or TABLE_KEY not in doc or not isinstance(doc.get("items"), list):
        return copy.deepcopy(doc)
    table = doc.get(TABLE_KEY)
    if not isinstance(table, dict):
        return copy.deepcopy(doc)

    out = {k: copy.deepcopy(v) for k, v in doc.items() if k not in ("items", TABLE_KEY, VERSION_KEY)}
    expanded_items: list[Any] = []
    for item in doc["items"]:
        if not isinstance(item, dict):
            expanded_items.append(copy.deepcopy(item))
            continue
        ic = copy.deepcopy(item)
        ip = ic.get("item_page")
        if isinstance(ip, dict) and isinstance(ip.get("optionLists"), list):
            ip["optionLists"] = [_expand_doordash_group(g, table) for g in ip["optionLists"]]
        expanded_items.append(ic)
    out["items"] = expanded_items
    return out


# ---------------------------------------------------------------------------
# 2. Parsed DoorDash menu (`parse_doordash_itempage.py`: menu_sections[*].items[*].options)
# ---------------------------------------------------------------------------

def _intern_parsed_group(group: dict[str, Any], table: dict[str, dict[str, Any]]) -> str:
    gc: dict[str, Any] = {
        "group": group.get("group") or "Options",
        "required": bool(group.get("required", False)),
    }
    if group.get("min_select") is not None:
        gc["min_select"] = group["min_select"]
    if group.get("max_select") is not None:
        gc["max_select"] = group["max_select"]
    if group.get("free_count"):
        gc["free_count"] = group["free_count"]
    if group.get("selection") is not None:
        gc["selection"] = group["selection"]

    new_opts: list[dict[str, Any]] = []
    for opt in group.get("options") or []:
        if not isinstance(opt, dict):
            continue
        oc: dict[str, Any] = {
            "name": opt.get("name") or "",
            "price": opt.get("price", 0.0),
        }
        if opt.get("description"):
            oc["description"] = opt["description"]
        if opt.get("default_quantity"):
            oc["default_quantity"] = opt["default_quantity"]
        nested = opt.get("nested")
        if isinstance(nested, list) and nested:
            oc["nested_group_ids"] = [
                _intern_parsed_group(ng, table) if isinstance(ng, dict) else ng
                for ng in nested
            ]
        elif isinstance(opt.get("nested_group_ids"), list) and opt["nested_group_ids"]:
            oc["nested_group_ids"] = list(opt["nested_group_ids"])
        new_opts.append(oc)
    gc["options"] = new_opts
    return _intern_group(gc, table)


def _expand_parsed_group(ref_or_group: Any, table: dict[str, dict[str, Any]]) -> Any:
    if _is_group_ref(ref_or_group) and ref_or_group in table:
        group = copy.deepcopy(table[ref_or_group])
    elif isinstance(ref_or_group, dict):
        group = copy.deepcopy(ref_or_group)
    else:
        return copy.deepcopy(ref_or_group)

    group.setdefault("free_count", 0)
    group.setdefault("min_select", None)
    group.setdefault("max_select", None)
    group.setdefault("selection", None)
    opts = group.get("options")
    if isinstance(opts, list):
        expanded_opts = []
        for o in opts:
            if not isinstance(o, dict):
                expanded_opts.append(o)
                continue
            oc = dict(o)
            oc.setdefault("description", "")
            if isinstance(oc.get("nested_group_ids"), list):
                oc["nested"] = [_expand_parsed_group(ng, table) for ng in oc.pop("nested_group_ids")]
            elif isinstance(oc.get("nested"), list):
                oc["nested"] = [_expand_parsed_group(ng, table) for ng in oc["nested"]]
            expanded_opts.append(oc)
        group["options"] = expanded_opts
    return group


def compact_parsed_menu(doc: dict[str, Any], *, drop_option_index: bool = True) -> dict[str, Any]:
    """Compact parsed DoorDash menu JSON (`menu_sections[*].items[*]`) into top-level `option_groups_table`."""
    if not isinstance(doc, dict) or not isinstance(doc.get("menu_sections"), list):
        return copy.deepcopy(doc)
    working = expand_parsed_menu(doc) if TABLE_KEY in doc else doc

    table: dict[str, dict[str, Any]] = {}
    new_sections: list[dict[str, Any]] = []
    for sec in working["menu_sections"]:
        if not isinstance(sec, dict):
            new_sections.append(copy.deepcopy(sec))
            continue
        sc = copy.deepcopy(sec)
        new_items: list[dict[str, Any]] = []
        for item in sc.get("items") or []:
            if not isinstance(item, dict):
                new_items.append(item)
                continue
            ic = dict(item)
            opts = ic.pop("options", None)
            if isinstance(opts, list) and opts:
                ic["option_group_ids"] = [
                    _intern_parsed_group(g, table) if isinstance(g, dict) else g
                    for g in opts
                ]
            else:
                ic["option_group_ids"] = []
            if drop_option_index:
                ic.pop("option_index", None)
            new_items.append(ic)
        sc["items"] = new_items
        new_sections.append(sc)

    out = {k: copy.deepcopy(v) for k, v in working.items() if k not in ("menu_sections", TABLE_KEY, VERSION_KEY)}
    out[VERSION_KEY] = STORAGE_VERSION
    out[TABLE_KEY] = table
    out["menu_sections"] = new_sections
    return out


def expand_parsed_menu(doc: dict[str, Any], *, rebuild_option_index: bool = False) -> dict[str, Any]:
    """Expand compacted parsed DoorDash menu JSON back to inline ``options`` trees."""
    if not isinstance(doc, dict) or TABLE_KEY not in doc or not isinstance(doc.get("menu_sections"), list):
        return copy.deepcopy(doc)
    table = doc.get(TABLE_KEY)
    if not isinstance(table, dict):
        return copy.deepcopy(doc)

    build_idx_fn = None
    if rebuild_option_index:
        from parse_doordash_itempage import build_option_index as build_idx_fn  # type: ignore

    out = {k: copy.deepcopy(v) for k, v in doc.items() if k not in ("menu_sections", TABLE_KEY, VERSION_KEY)}
    new_sections: list[dict[str, Any]] = []
    for sec in doc["menu_sections"]:
        if not isinstance(sec, dict):
            new_sections.append(copy.deepcopy(sec))
            continue
        sc = copy.deepcopy(sec)
        new_items: list[dict[str, Any]] = []
        for item in sc.get("items") or []:
            if not isinstance(item, dict):
                new_items.append(item)
                continue
            ic = dict(item)
            if "option_group_ids" in ic:
                ids = ic.pop("option_group_ids") or []
                ic["options"] = [_expand_parsed_group(g, table) for g in ids]
            elif isinstance(ic.get("options"), list):
                ic["options"] = [_expand_parsed_group(g, table) for g in ic["options"]]
            if rebuild_option_index and "option_index" not in ic and build_idx_fn is not None:
                ic["option_index"] = build_idx_fn(ic.get("options") or [])
            new_items.append(ic)
        sc["items"] = new_items
        new_sections.append(sc)
    out["menu_sections"] = new_sections
    return out


# ---------------------------------------------------------------------------
# 3. Exact lossless recursive group-list compaction for Toast, Grubhub, Uber Eats
#    (preserves every provider GUID, raw field, and selection bound bit-for-bit!)
# ---------------------------------------------------------------------------

_RECURSIVE_CHILD_GROUP_KEYS: tuple[str, ...] = (
    "option_groups",
    "nested",
    "nestedExtrasList",
    "child_option_groups",
    "modifier_groups",
)


def _intern_exact_group(group: dict[str, Any], table: dict[str, dict[str, Any]]) -> str:
    gc = copy.deepcopy(group)
    for opt_list_key in ("options", "choices", "modifiers"):
        opts = gc.get(opt_list_key)
        if isinstance(opts, list):
            new_opts = []
            for o in opts:
                if isinstance(o, dict):
                    oc = dict(o)
                    for ck in _RECURSIVE_CHILD_GROUP_KEYS:
                        if isinstance(oc.get(ck), list) and oc[ck]:
                            oc[ck] = [
                                _intern_exact_group(cg, table) if isinstance(cg, dict) else cg
                                for cg in oc[ck]
                            ]
                    new_opts.append(oc)
                else:
                    new_opts.append(o)
            gc[opt_list_key] = new_opts
    return _intern_group(gc, table)


def _expand_exact_group(ref_or_group: Any, table: dict[str, dict[str, Any]]) -> Any:
    if _is_group_ref(ref_or_group) and ref_or_group in table:
        group = copy.deepcopy(table[ref_or_group])
    elif isinstance(ref_or_group, dict):
        group = copy.deepcopy(ref_or_group)
    else:
        return copy.deepcopy(ref_or_group)

    for opt_list_key in ("options", "choices", "modifiers"):
        opts = group.get(opt_list_key)
        if isinstance(opts, list):
            new_opts = []
            for o in opts:
                if isinstance(o, dict):
                    oc = dict(o)
                    for ck in _RECURSIVE_CHILD_GROUP_KEYS:
                        if isinstance(oc.get(ck), list):
                            oc[ck] = [_expand_exact_group(cg, table) for cg in oc[ck]]
                    new_opts.append(oc)
                else:
                    new_opts.append(o)
            group[opt_list_key] = new_opts
    return group


def compact_toast_document(doc: dict[str, Any]) -> dict[str, Any]:
    """Losslessly deduplicate Toast ``option_groups`` across ``result`` and ``harvest.historical_entries``."""
    if not isinstance(doc, dict) or not isinstance(doc.get("result"), list):
        return copy.deepcopy(doc)
    working = expand_toast_document(doc) if TABLE_KEY in doc else doc
    table: dict[str, dict[str, Any]] = {}
    out = copy.deepcopy(working)

    def _compact_entries(entries: list[Any]) -> None:
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("option_groups"), list) and entry["option_groups"]:
                entry["option_groups"] = [
                    _intern_exact_group(g, table) if isinstance(g, dict) else g
                    for g in entry["option_groups"]
                ]

    _compact_entries(out["result"])
    if isinstance(out.get("harvest"), dict) and isinstance(out["harvest"].get("historical_entries"), list):
        _compact_entries(out["harvest"]["historical_entries"])

    if table:
        out[VERSION_KEY] = STORAGE_VERSION
        out[TABLE_KEY] = table
    return out


def expand_toast_document(doc: dict[str, Any]) -> dict[str, Any]:
    """Expand Toast ``option_groups_table`` refs back to inline ``option_groups`` dicts."""
    if not isinstance(doc, dict) or TABLE_KEY not in doc:
        return copy.deepcopy(doc)
    table = doc.get(TABLE_KEY)
    if not isinstance(table, dict):
        return copy.deepcopy(doc)
    out = {k: copy.deepcopy(v) for k, v in doc.items() if k not in (TABLE_KEY, VERSION_KEY)}

    def _expand_entries(entries: list[Any]) -> None:
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("option_groups"), list):
                entry["option_groups"] = [_expand_exact_group(g, table) for g in entry["option_groups"]]

    if isinstance(out.get("result"), list):
        _expand_entries(out["result"])
    if isinstance(out.get("harvest"), dict) and isinstance(out["harvest"].get("historical_entries"), list):
        _expand_entries(out["harvest"]["historical_entries"])
    return out


def compact_grubhub_checkpoint(doc: dict[str, Any]) -> dict[str, Any]:
    """Losslessly deduplicate Grubhub checkpoint ``entries[*].option_groups`` into ``option_groups_table``."""
    if not isinstance(doc, dict) or not isinstance(doc.get("entries"), dict):
        return copy.deepcopy(doc)
    working = expand_grubhub_checkpoint(doc) if TABLE_KEY in doc else doc
    table: dict[str, dict[str, Any]] = {}
    out = copy.deepcopy(working)
    for entry in out["entries"].values():
        if isinstance(entry, dict) and isinstance(entry.get("option_groups"), list) and entry["option_groups"]:
            entry["option_groups"] = [
                _intern_exact_group(g, table) if isinstance(g, dict) else g
                for g in entry["option_groups"]
            ]
    if table:
        out[VERSION_KEY] = STORAGE_VERSION
        out[TABLE_KEY] = table
    return out


def expand_grubhub_checkpoint(doc: dict[str, Any]) -> dict[str, Any]:
    """Expand Grubhub checkpoint ``option_groups_table`` refs back to inline ``option_groups`` dicts."""
    if not isinstance(doc, dict) or TABLE_KEY not in doc or not isinstance(doc.get("entries"), dict):
        return copy.deepcopy(doc)
    table = doc.get(TABLE_KEY)
    if not isinstance(table, dict):
        return copy.deepcopy(doc)
    out = {k: copy.deepcopy(v) for k, v in doc.items() if k not in (TABLE_KEY, VERSION_KEY)}
    for entry in out["entries"].values():
        if isinstance(entry, dict) and isinstance(entry.get("option_groups"), list):
            entry["option_groups"] = [_expand_exact_group(g, table) for g in entry["option_groups"]]
    return out


def compact_ubereats_menu(doc: dict[str, Any]) -> dict[str, Any]:
    """Losslessly deduplicate Uber Eats ``menu.sections[*].items[*].options`` into ``option_groups_table``."""
    if not isinstance(doc, dict) or not isinstance((doc.get("menu") or {}).get("sections"), list):
        return copy.deepcopy(doc)
    working = expand_ubereats_menu(doc) if TABLE_KEY in doc else doc
    table: dict[str, dict[str, Any]] = {}
    out = copy.deepcopy(working)
    for section in out["menu"]["sections"]:
        if not isinstance(section, dict) or not isinstance(section.get("items"), list):
            continue
        for item in section["items"]:
            if isinstance(item, dict) and isinstance(item.get("options"), list) and item["options"]:
                item["options"] = [
                    _intern_exact_group(g, table) if isinstance(g, dict) else g
                    for g in item["options"]
                ]
    if table:
        out[VERSION_KEY] = STORAGE_VERSION
        out[TABLE_KEY] = table
    return out


def expand_ubereats_menu(doc: dict[str, Any]) -> dict[str, Any]:
    """Expand Uber Eats ``option_groups_table`` refs back to inline ``item.options`` dicts."""
    if not isinstance(doc, dict) or TABLE_KEY not in doc or not isinstance((doc.get("menu") or {}).get("sections"), list):
        return copy.deepcopy(doc)
    table = doc.get(TABLE_KEY)
    if not isinstance(table, dict):
        return copy.deepcopy(doc)
    out = {k: copy.deepcopy(v) for k, v in doc.items() if k not in (TABLE_KEY, VERSION_KEY)}
    for section in out["menu"]["sections"]:
        if not isinstance(section, dict) or not isinstance(section.get("items"), list):
            continue
        for item in section["items"]:
            if isinstance(item, dict) and isinstance(item.get("options"), list):
                item["options"] = [_expand_exact_group(g, table) for g in item["options"]]
    return out


# ---------------------------------------------------------------------------
# 4. Universal format auto-detection & transparent expansion for readers
# ---------------------------------------------------------------------------

def detect_menu_format(doc: Any) -> str:
    if not isinstance(doc, dict):
        return "unknown"
    if isinstance(doc.get("items"), list) and any(isinstance(i, dict) and "item_page" in i for i in doc["items"]):
        return "doordash_harvest"
    if isinstance(doc.get("menu_sections"), list):
        return "doordash_parsed"
    if isinstance(doc.get("result"), list) and any(
        isinstance(e, dict) and ("option_groups" in e or "modal_capture_status" in e)
        for e in doc["result"]
    ):
        return "toast_checkpoint"
    if isinstance(doc.get("entries"), dict) and doc.get("schema_version") == 1 and "source_url" in doc:
        return "grubhub_checkpoint"
    if isinstance((doc.get("menu") or {}).get("sections"), list) and doc.get("source") == "ubereats":
        return "ubereats_menu"
    if isinstance(doc.get("items"), list):
        return "generic_items"
    return "unknown"


def compact_menu_options(doc: Any) -> Any:
    """Auto-detect document format and return a compacted copy with ``option_groups_table``."""
    fmt = detect_menu_format(doc)
    if fmt == "doordash_harvest":
        return compact_doordash_harvest(doc)
    if fmt == "doordash_parsed":
        return compact_parsed_menu(doc)
    if fmt == "toast_checkpoint":
        return compact_toast_document(doc)
    if fmt == "grubhub_checkpoint":
        return compact_grubhub_checkpoint(doc)
    if fmt == "ubereats_menu":
        return compact_ubereats_menu(doc)
    return copy.deepcopy(doc)


def expand_menu_options(doc: Any, *, rebuild_option_index: bool = False) -> Any:
    """Auto-detect document format and transparently expand any ``option_groups_table`` references."""
    if not isinstance(doc, dict) or TABLE_KEY not in doc:
        return doc
    fmt = detect_menu_format(doc)
    if fmt == "doordash_harvest":
        return expand_doordash_harvest(doc)
    if fmt == "doordash_parsed":
        return expand_parsed_menu(doc, rebuild_option_index=rebuild_option_index)
    if fmt == "toast_checkpoint":
        return expand_toast_document(doc)
    if fmt == "grubhub_checkpoint":
        return expand_grubhub_checkpoint(doc)
    if fmt == "ubereats_menu":
        return expand_ubereats_menu(doc)
    # Generic fallback for `items[*].option_group_ids` / `items[*].options`
    table = doc.get(TABLE_KEY)
    if isinstance(table, dict) and isinstance(doc.get("items"), list):
        out = {k: copy.deepcopy(v) for k, v in doc.items() if k not in (TABLE_KEY, VERSION_KEY)}
        expanded = []
        for item in doc["items"]:
            if not isinstance(item, dict):
                expanded.append(copy.deepcopy(item))
                continue
            ic = copy.deepcopy(item)
            if isinstance(ic.get("option_group_ids"), list):
                ic["options"] = [_expand_exact_group(g, table) for g in ic.pop("option_group_ids")]
            elif isinstance(ic.get("options"), list):
                ic["options"] = [_expand_exact_group(g, table) for g in ic["options"]]
            elif isinstance(ic.get("option_groups"), list):
                ic["option_groups"] = [_expand_exact_group(g, table) for g in ic["option_groups"]]
            expanded.append(ic)
        out["items"] = expanded
        return out
    return copy.deepcopy(doc)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--inspect", type=Path, help="Read-only inspection of one JSON file or directory")
    p.add_argument("--compact", nargs=2, metavar=("INPUT", "OUTPUT"), help="Compact INPUT JSON into OUTPUT JSON (never overwrites INPUT unless same path)")
    p.add_argument("--compact-json", action="store_true", help="Write minified JSON instead of indent=2")
    args = p.parse_args(argv)

    if args.inspect:
        paths = [args.inspect] if args.inspect.is_file() else sorted(args.inspect.rglob("*.json"))
        for fp in paths:
            try:
                raw = fp.read_bytes()
                doc = json.loads(raw)
            except Exception:
                continue
            fmt = detect_menu_format(doc)
            if fmt == "unknown":
                continue
            comp = compact_menu_options(doc)
            new_bytes = json.dumps(comp, indent=None if args.compact_json else 2, separators=(",", ":") if args.compact_json else None, ensure_ascii=False).encode("utf-8")
            n_groups = len(comp.get(TABLE_KEY) or {}) if isinstance(comp, dict) else 0
            ratio = len(raw) / max(1, len(new_bytes))
            print(f"{fp}: fmt={fmt} | {len(raw)/1024:.1f} KB -> {len(new_bytes)/1024:.1f} KB ({ratio:.1f}x) | unique_groups={n_groups}")
        return 0

    if args.compact:
        src, dst = Path(args.compact[0]), Path(args.compact[1])
        raw = src.read_bytes()
        doc = json.loads(raw)
        comp = compact_menu_options(doc)
        text = (
            json.dumps(comp, separators=(",", ":"), ensure_ascii=False)
            if args.compact_json
            else json.dumps(comp, indent=2, ensure_ascii=False)
        ) + "\n"
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding="utf-8")
        print(f"Compacted {src} ({len(raw)/1024:.1f} KB) -> {dst} ({len(text.encode())/1024:.1f} KB, {len(raw)/max(1,len(text.encode())):.1f}x)")
        return 0

    p.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
