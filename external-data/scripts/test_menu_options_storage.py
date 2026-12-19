"""Unit tests for content-addressed deduplicated menu option-group storage."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import sys

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parents[1]
for p in (str(SCRIPTS), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import grubhub_options  # noqa: E402
from menu_matcher.adapters import load_menu  # noqa: E402
from menu_matcher.engine import option_text  # noqa: E402
import menu_options_storage as mos  # noqa: E402
import parse_doordash_itempage as pdd  # noqa: E402
import scrape_toast_menu  # noqa: E402
import spike_doordash_network_capture as dd_spike  # noqa: E402
import toast_capture_storage  # noqa: E402


def _make_dd_option(opt_id: str, ext_id: str, name: str, cents: int = 0, nested=None):
    return {
        "id": opt_id,
        "externalId": ext_id,
        "name": name,
        "description": "",
        "unitAmount": cents,
        "currency": "USD",
        "displayString": f"+${cents/100:.2f}" if cents else "",
        "decimalPlaces": 2,
        "nextCursor": None,
        "caloricInfoDisplayString": "",
        "chargeAbove": 0,
        "chargeAboveDisplayString": "",
        "defaultQuantity": 0,
        "isRequiredForOptionPromo": False,
        "strikethroughPrice": None,
        "dietaryTagsList": [],
        "optionTagsList": [],
        "minOptionChoiceQuantity": 0,
        "maxOptionChoiceQuantity": 1,
        "imgUrl": "",
        "imageDisplayType": "UNSPECIFIED",
        "sortOrder": 1,
        "defaultOptionListsList": [],
        "selectedQuantity": 0,
        "ratingDisplayString": "",
        "valueUpsellString": "",
        "servingSizeDisplayString": "",
        "__typename": "ItemPageOption",
        "nestedExtrasList": nested or [],
    }


def _make_dd_group(gid: str, name: str, options, *, gtype="extra_option", is_optional=True, min_n=0, max_n=5):
    return {
        "type": gtype,
        "id": gid,
        "name": name,
        "subtitle": f"Select up to {max_n}" if max_n else "",
        "selectionNode": "single_select" if max_n == 1 else "multi_select",
        "minNumOptions": min_n,
        "maxNumOptions": max_n,
        "minAggregateOptionsQuantity": 0,
        "maxAggregateOptionsQuantity": 0,
        "minOptionChoiceQuantity": 0,
        "maxOptionChoiceQuantity": 0,
        "numFreeOptions": 0,
        "isOptional": is_optional,
        "storeId": "238406",
        "titleLayout": "DEFAULT",
        "options": options,
        "validationType": "NONE",
        "collapseDisplayCount": 0,
        "selectionModeDisplayType": "UNSPECIFIED",
        "layoutType": "LIST",
        "optionListCollectionId": None,
        "flattenedDefaultNodes": [],
        "__typename": "ItemPageOptionList",
    }


def _sample_doordash_harvest() -> dict:
    # 20 items sharing identical nested Add/Extra/No groups, each stamped with distinct POS UUIDs!
    items = []
    for idx in range(20):
        nested_extra = _make_dd_group(
            f"g-extra-{idx}",
            "Extra",
            [
                _make_dd_option(f"o-beets-{idx}", f"uuid-beets-{idx}", "Extra Beets", 0),
                _make_dd_option(f"o-feta-{idx}", f"uuid-feta-{idx}", "Extra Feta Cheese", 150),
            ],
            is_optional=True,
            min_n=0,
            max_n=2,
        )
        side_group = _make_dd_group(
            f"g-side-{idx}",
            "Choose Side",
            [
                _make_dd_option(f"o-salad-{idx}", f"uuid-salad-{idx}", "House Salad", 0, nested=[nested_extra]),
                _make_dd_option(f"o-fries-{idx}", f"uuid-fries-{idx}", "Fries", 100),
            ],
            is_optional=False,
            min_n=1,
            max_n=1,
        )
        upsell_group = _make_dd_group(
            f"g-upsell-{idx}",
            "Recommended Beverages",
            [_make_dd_option(f"o-coke-{idx}", f"uuid-coke-{idx}", "Coke", 250)],
            gtype="item",
            is_optional=True,
            min_n=0,
            max_n=5,
        )
        items.append(
            {
                "item_id": f"item-{idx}",
                "name": f"Entree {idx}",
                "section": "Entrees",
                "sections": ["Entrees", "Most Ordered"] if idx < 3 else ["Entrees"],
                "menu_position": idx,
                "item_page_capture": {"fulfillment_type": "Pickup"},
                "item_page": {
                    "itemHeader": {
                        "id": f"item-{idx}",
                        "name": f"Entree {idx}",
                        "description": "Grilled entree",
                        "unitAmount": 1299 + idx * 50,
                        "currency": "USD",
                    },
                    "optionLists": [side_group, upsell_group],
                },
            }
        )
    return {
        "source_url": "https://www.doordash.com/store/test-238406/?pickup=true",
        "store_id": "238406",
        "complete": True,
        "harvest": {"schema_version": 2, "state": "complete", "selection": {"fulfillment_type": "Pickup"}},
        "items": items,
    }


def test_doordash_harvest_compaction_roundtrip_and_size_reduction(tmp_path: Path):
    raw_doc = _sample_doordash_harvest()
    raw_size = len(json.dumps(raw_doc, indent=2).encode("utf-8"))

    compacted = mos.compact_doordash_harvest(raw_doc)
    comp_size = len(json.dumps(compacted, indent=2).encode("utf-8"))

    # 20 items x 3 groups (60 group instances) collapse into ONLY 3 unique templates!
    assert compacted[mos.VERSION_KEY] == mos.STORAGE_VERSION
    assert len(compacted[mos.TABLE_KEY]) == 3
    assert comp_size < raw_size / 5
    # Idempotency check
    assert mos.compact_doordash_harvest(compacted) == compacted

    # Bit-for-bit identical parsed output via parse_doordash_itempage.parse_item()!
    expanded = mos.expand_doordash_harvest(compacted)
    for orig_item, exp_item in zip(raw_doc["items"], expanded["items"]):
        assert pdd.parse_item(orig_item) == pdd.parse_item(exp_item)

    # Verify write_harvest + read_harvest_checkpoint round-trip transparently!
    cp_path = tmp_path / "harvest.json"
    dd_spike.write_harvest(
        cp_path,
        raw_doc["source_url"],
        raw_doc["store_id"],
        raw_doc["items"],
        selected_items=[{"item_id": it["item_id"], "section": "Entrees", "sections": it["sections"]} for it in raw_doc["items"]],
        discovery={"status": "complete", "stop_reason": "bottom_stable"},
        selection={"source": "live_discovery", "fulfillment_type": "Pickup"},
        finished=True,
    )
    on_disk = json.loads(cp_path.read_text(encoding="utf-8"))
    assert mos.TABLE_KEY in on_disk
    assert len(on_disk[mos.TABLE_KEY]) == 3
    loaded_back = dd_spike.read_harvest_checkpoint(cp_path)
    assert loaded_back is not None
    assert mos.TABLE_KEY not in loaded_back
    assert pdd.parse_item(loaded_back["items"][0]) == pdd.parse_item(raw_doc["items"][0])

    # Verify parse_doordash_itempage CLI reads compacted harvest & writes compacted parsed JSON!
    parsed_path = tmp_path / "parsed.json"
    subprocess.run(
        [sys.executable, str(SCRIPTS / "parse_doordash_itempage.py"), str(cp_path), str(parsed_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    parsed_disk = json.loads(parsed_path.read_text(encoding="utf-8"))
    assert mos.TABLE_KEY in parsed_disk
    assert len(parsed_disk[mos.TABLE_KEY]) == 2  # cross-sell group excluded from modifier table!
    assert "option_group_ids" in parsed_disk["menu_sections"][0]["items"][0]
    assert "option_index" not in parsed_disk["menu_sections"][0]["items"][0]

    # Verify expand_parsed_menu rebuilds exact inline options + option_index!
    re_expanded = mos.expand_parsed_menu(parsed_disk, rebuild_option_index=True)
    re_item0 = re_expanded["menu_sections"][0]["items"][0]
    assert re_item0 == pdd.parse_item(raw_doc["items"][0])

    # Verify menu_matcher.adapters.load_menu() reads BOTH legacy inline & compacted raw/parsed identically!
    raw_file = tmp_path / "raw_inline.json"
    raw_file.write_text(json.dumps(raw_doc), encoding="utf-8")
    mm_raw = load_menu(raw_file, "r1", "doordash", mode="pickup")
    mm_comp = load_menu(cp_path, "r1", "doordash", mode="pickup")
    mm_parsed = load_menu(parsed_path, "r1", "doordash", mode="pickup")
    # Shelf observations refer to three of the same twenty entrées.
    expected = [(f"item-{i}", "Entrees") for i in range(20)]
    expected += [(f"item-{i}", "Most Ordered") for i in range(3)]
    for menu in (mm_raw, mm_comp):
        assert [(item.id, item.category) for item in menu] == expected
    assert option_text(mm_raw[0].options) == option_text(mm_comp[0].options)
    assert "Extra Feta Cheese" in option_text(mm_comp[0].options)
    assert "Coke" not in option_text(mm_comp[0].options)  # cross-sell filtered!
    assert "Extra Feta Cheese" in option_text(mm_parsed[0].options)


def test_toast_grubhub_and_ubereats_exact_lossless_compaction(tmp_path: Path):
    # 1. Toast checkpoint compaction + read_toast_checkpoint transparent expansion
    shared_toast_group = {
        "group_id": "g-toast-1",
        "group": "Choose Toppings",
        "required": False,
        "min_select": 0,
        "max_select": 5,
        "toast_reference": {"guid": "g-toast-1"},
        "options": [
            {
                "item_id": "o-t1",
                "name": "Pepperoni",
                "price_cents": 150,
                "option_groups": [
                    {
                        "group_id": "g-toast-half",
                        "group": "Placement",
                        "options": [{"item_id": "o-whole", "name": "Whole", "price_cents": 0}],
                    }
                ],
            }
        ],
    }
    toast_entries = [
        {
            "item_id": f"ti-{i}",
            "name": f"Pizza {i}",
            "price": "$14.00",
            "section": "Pizzas",
            "modal_capture_status": "captured",
            "option_tree_complete": True,
            "option_groups": [copy.deepcopy(shared_toast_group)],
        }
        for i in range(10)
    ]
    toast_path = tmp_path / "toast.json"
    scrape_toast_menu.write_checkpoint(
        toast_path,
        source_url="https://order.toasttab.com/online/test",
        final_url="https://order.toasttab.com/online/test",
        entries=toast_entries,
        complete=True,
    )
    toast_disk = json.loads(toast_path.read_text(encoding="utf-8"))
    assert mos.TABLE_KEY in toast_disk
    assert len(toast_disk[mos.TABLE_KEY]) == 2  # parent + nested Placement!
    assert isinstance(toast_disk["result"][0]["option_groups"][0], str)
    toast_loaded = toast_capture_storage.read_toast_checkpoint(toast_path, source_url="https://order.toasttab.com/online/test")
    assert toast_loaded is not None
    assert toast_loaded["result"][0]["option_groups"] == [shared_toast_group]
    assert toast_loaded["result"][9]["option_groups"] == [shared_toast_group]

    # Verify menu_matcher reads compacted Toast file transparently!
    mm_toast = load_menu(toast_path, "r1", "toast", mode="pickup")
    assert len(mm_toast) == 10
    assert "Pepperoni" in option_text(mm_toast[0].options)
    assert "Whole" in option_text(mm_toast[0].options)

    # 2. Grubhub checkpoint compaction + read_checkpoint transparent expansion
    gh_group = {
        "platform_group_id": "gh-g1",
        "group": "Sauce",
        "options": [{"name": "Ranch", "control": "checkbox", "price_cents": 75}],
    }
    gh_entries = {
        f"k{i}": {"status": "captured", "option_groups": [copy.deepcopy(gh_group)]}
        for i in range(8)
    }
    gh_path = tmp_path / "grubhub.json"
    grubhub_options.write_checkpoint(gh_path, "https://www.grubhub.com/restaurant/test/1", gh_entries)
    gh_disk = json.loads(gh_path.read_text(encoding="utf-8"))
    assert len(gh_disk[mos.TABLE_KEY]) == 1
    gh_loaded = grubhub_options.read_checkpoint(gh_path, "https://www.grubhub.com/restaurant/test/1")
    assert gh_loaded == gh_entries

    # 3. Uber Eats menu compaction + expand_ubereats_menu + menu_matcher transparent loading
    ue_group = {
        "uuid": "ue-g1",
        "group_key": "0:ue-g1",
        "group": "Choice of Side",
        "required": True,
        "min_select": 1,
        "max_select": 1,
        "options": [{"id": "ue-o1", "name": "Rice", "price_cents": 0, "child_group_keys": []}],
    }
    ue_menu = {
        "source": "ubereats",
        "order_mode": "pickup",
        "restaurant": {"name": "Test Spot", "platform_restaurant_id": "store-uuid"},
        "menu": {
            "sections": [
                {
                    "name": "Entrees",
                    "items": [
                        {
                            "platform_item_id": f"ue-i{i}",
                            "name": f"Dish {i}",
                            "price_minor_units": 1199,
                            "currency": "USD",
                            "options": [copy.deepcopy(ue_group)],
                        }
                        for i in range(6)
                    ],
                }
            ]
        },
    }
    ue_comp = mos.compact_ubereats_menu(ue_menu)
    assert len(ue_comp[mos.TABLE_KEY]) == 1
    assert mos.expand_ubereats_menu(ue_comp) == ue_menu

    ue_path = tmp_path / "ubereats-menu.json"
    ue_path.write_text(json.dumps(ue_comp), encoding="utf-8")
    mm_ue = load_menu(ue_path, "r1", "ubereats", mode="pickup")
    assert len(mm_ue) == 6
    assert mm_ue[0].price_cents == 1199
    assert "Rice" in option_text(mm_ue[0].options)


def test_normalize_menu_sizes_and_storage_cli_with_compacted_files(tmp_path: Path):
    # Build a compacted parsed menu with two size-split items sharing identical modifiers.
    shared_group = {
        "group": "Toppings",
        "required": False,
        "free_count": 0,
        "min_select": 0,
        "max_select": 5,
        "selection": "multi_select",
        "options": [
            {"name": "Pepperoni", "price": 1.5, "description": ""},
            {"name": "Mushrooms", "price": 1.25, "description": ""},
        ],
    }
    parsed_doc = {
        "source": {"url": "https://www.doordash.com/store/pizza-1/", "store_id": "1"},
        "menu_sections": [
            {
                "section": "Pizzas",
                "items": [
                    {
                        "title": "Small Cheese Pizza",
                        "price": 10.0,
                        "ingredients_or_description": "Classic cheese",
                        "source_item_id": "i-sm",
                        "options": [copy.deepcopy(shared_group)],
                    },
                    {
                        "title": "Large Cheese Pizza",
                        "price": 15.0,
                        "ingredients_or_description": "Classic cheese",
                        "source_item_id": "i-lg",
                        "options": [copy.deepcopy(shared_group)],
                    },
                ],
            }
        ],
    }
    in_path = tmp_path / "parsed_compacted.json"
    out_path = tmp_path / "normalized_compacted.json"
    in_path.write_text(json.dumps(mos.compact_parsed_menu(parsed_doc), indent=2), encoding="utf-8")

    subprocess.run(
        [sys.executable, str(SCRIPTS / "normalize_menu_sizes.py"), str(in_path), str(out_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    norm_disk = json.loads(out_path.read_text(encoding="utf-8"))
    assert mos.TABLE_KEY in norm_disk
    assert len(norm_disk["menu_sections"][0]["items"]) == 1
    merged_item = mos.expand_parsed_menu(norm_disk)["menu_sections"][0]["items"][0]
    assert merged_item["title"] == "Cheese Pizza"
    assert [g["group"] for g in merged_item["options"]] == ["Size", "Toppings"]

    # Verify CLI --inspect leaves file untouched and --compact --output writes a compacted copy.
    raw_path = tmp_path / "raw_dd.json"
    raw_doc = _sample_doordash_harvest()
    raw_text = json.dumps(raw_doc, indent=2)
    raw_path.write_text(raw_text, encoding="utf-8")

    inspect_proc = subprocess.run(
        [sys.executable, str(SCRIPTS / "menu_options_storage.py"), "--inspect", str(raw_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    assert "doordash_harvest" in inspect_proc.stdout
    assert raw_path.read_text(encoding="utf-8") == raw_text

    compact_copy = tmp_path / "raw_dd.compact.json"
    subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "menu_options_storage.py"),
            "--compact",
            str(raw_path),
            str(compact_copy),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    assert raw_path.read_text(encoding="utf-8") == raw_text
    comp_disk = json.loads(compact_copy.read_text(encoding="utf-8"))
    assert mos.TABLE_KEY in comp_disk
    assert len(comp_disk[mos.TABLE_KEY]) == 3
