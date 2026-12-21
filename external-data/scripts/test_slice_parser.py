"""Tests for parse_slice_menu.py (compacted/legacy captures, dedup, and menu_matcher)."""
from __future__ import annotations

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from menu_capture_storage import atomic_json
from menu_matcher.adapters import load_menu
from menu_matcher.engine import comparable, option_text
import parse_slice_menu as parser_mod
import scrape_slice_menu as worker_mod
import slice_capture_storage as storage_mod
from slice_contract import SliceContractError
from slice_data import parse_catalog, parse_options
from slice_test_support import IDS, SmallBrowser
from test_slice_worker import URL

FIX_V3 = Path(__file__).parent / "fixtures/slice-core-v3"
FIX_COV = Path(__file__).parent / "fixtures/slice-coverage-20261114"
FIX_WKR = Path(__file__).parent / "fixtures/slice-worker"


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _: None)


def _capture_small_menu(tmp_path):
    args = worker_mod.parser().parse_args([
        URL,
        str(tmp_path / "andys.json"),
        "--request-delay", "0", "0",
        "--retry-delay", "0", "0",
    ])
    captured = worker_mod.scrape(args, SmallBrowser(ids=tuple(IDS)))
    return worker_mod.pickup_path(args.output), captured


def test_parse_validated_compacted_capture_and_menu_matcher_load_menu(tmp_path):
    raw_path, _ = _capture_small_menu(tmp_path)
    out_path = tmp_path / "andys-parsed.json"
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("parse_slice_menu.py")), str(raw_path), str(out_path)],
        check=True, capture_output=True, text=True,
    )
    assert "3 items" in proc.stdout
    assert "unique option groups" in proc.stdout

    parsed = json.loads(out_path.read_text(encoding="utf-8"))
    assert parsed["provider"] == "slice"
    assert parsed["source"]["platform"] == "slice"
    assert parsed["source"]["order_mode"] == "pickup"
    assert parsed["source"]["order_mode_verified"] is True
    assert parsed["source"]["complete"] is True
    assert parsed["option_groups_storage_version"] == 1
    assert isinstance(parsed["option_groups_table"], dict)
    # 3 pizzas * (1 Size + 4 Crust + 4 Toppings) = 27 refs -> 6 unique semantic groups
    # (1 Size, 1 shared Crust across all 4 sizes, 4 size-priced Toppings groups).
    assert parsed["counts"]["option_group_refs"] == 27
    assert parsed["counts"]["option_groups_unique"] == 6
    assert len(parsed["option_groups_table"]) == 6
    assert all(k.startswith("og_") and len(k) == 13 for k in parsed["option_groups_table"])

    loaded = load_menu(out_path, "andys-southgate", "slice")
    assert len(loaded) == 3
    assert all(item.category == "Pizza" for item in loaded)
    assert all(item.price_cents == 800 for item in loaded)
    assert all(item.price_basis == "base" for item in loaded)
    assert all(item.fulfillment == "pickup" for item in loaded)
    assert all(item.provenance["id_scope"] == "source" for item in loaded)
    assert all(comparable(item, item) for item in loaded)

    cheese = next(item for item in loaded if item.id == IDS[0])
    assert len(cheese.options) == 1
    size_group = cheese.options[0]
    assert size_group["name"] == "Size" and size_group["required"] is True
    assert len(size_group["options"]) == 4
    small = size_group["options"][0]
    assert small["name"] == 'Small 10"' and small["price_cents"] == 800
    assert len(small["nested"]) == 2
    assert [g["name"] for g in small["nested"]] == ["Choose Crust Flavor", "Choose Toppings"]
    pepperoni = next(o for o in small["nested"][1]["options"] if o["name"] == "Pepperoni")
    assert pepperoni["price_cents"] == 125
    assert pepperoni["coverage_prices_cents"] == {"left": 125, "right": 125, "whole": 125}

    text = option_text(cheese.options)
    assert "Small 10" in text and "Original Crust Flavor" in text and "Pepperoni" in text and "Extra Cheese" in text


def test_inline_options_matches_deduped_in_menu_matcher(tmp_path):
    raw_path, _ = _capture_small_menu(tmp_path)
    dedup_path = tmp_path / "dedup.json"
    inline_path = tmp_path / "inline.json"
    for extra, dst in [([], dedup_path), (["--inline-options"], inline_path)]:
        subprocess.run(
            [sys.executable, str(Path(__file__).with_name("parse_slice_menu.py")), str(raw_path), str(dst), *extra],
            check=True, capture_output=True, text=True,
        )
    dedup_doc = json.loads(dedup_path.read_text(encoding="utf-8"))
    inline_doc = json.loads(inline_path.read_text(encoding="utf-8"))
    assert "option_groups_table" in dedup_doc
    assert "option_groups_table" not in inline_doc
    assert "option_groups_storage_version" not in inline_doc
    assert dedup_path.stat().st_size < inline_path.stat().st_size * 0.45

    loaded_dedup = load_menu(dedup_path, "andys-southgate", "slice")
    loaded_inline = load_menu(inline_path, "andys-southgate", "slice")
    assert len(loaded_dedup) == len(loaded_inline) == 3
    for a, b in zip(loaded_dedup, loaded_inline, strict=True):
        assert (a.id, a.name, a.category, a.price_cents, a.fulfillment, a.options) == (
            b.id, b.name, b.category, b.price_cents, b.fulfillment, b.options
        )


def test_parse_legacy_non_compacted_capture_and_rejects_tampered_capture(tmp_path):
    raw_path, expanded = _capture_small_menu(tmp_path)
    legacy_path = tmp_path / "legacy-expanded.json"
    atomic_json(legacy_path, expanded)
    parsed_compacted = parser_mod.parse_slice_capture(json.loads(raw_path.read_text(encoding="utf-8")))
    parsed_legacy = parser_mod.parse_slice_capture(json.loads(legacy_path.read_text(encoding="utf-8")))
    assert parsed_compacted == parsed_legacy

    tampered = copy.deepcopy(expanded)
    tampered["result"][0]["price_cents"] += 1
    with pytest.raises(SliceContractError):
        parser_mod.parse_slice_capture(tampered, validate=True)


def test_real_shop_fixtures_dedup_single_variant_optionless_and_asymmetric_toppings(tmp_path):
    # 1. Bubbies Cheese Pizza (5 sizes): 5 Pizza Preparation -> 1 unique, 5 Toppings -> 3 unique.
    bubbies = parse_catalog(
        (FIX_COV / "bubbies-catalog.html").read_text(encoding="utf-8"),
        "https://slicelife.com/restaurants/mi/romulus/48174/bubbies-pizza/menu",
    )
    cheese_idx = next(i for i, p in enumerate(bubbies["result"]) if p["item_id"] == "1000588028")
    bubbies["result"][cheese_idx] = parse_options(
        (FIX_COV / "bubbies-cheese-options.json").read_text(encoding="utf-8"),
        bubbies["result"][cheese_idx],
        bubbies["restaurant"]["shop_id"],
    )
    parsed_bubbies = parser_mod.parse_slice_capture(bubbies, validate=False)
    assert parsed_bubbies["source"]["order_mode"] == "unknown"
    assert parsed_bubbies["source"]["order_mode_verified"] is False
    table = parsed_bubbies["option_groups_table"]
    prep_groups = [g for g in table.values() if g["name"] == "Pizza Preparation"]
    topping_groups = [g for g in table.values() if g["name"] == "Choose Toppings"]
    assert len(prep_groups) == 1
    assert len(topping_groups) == 3

    # 2. Iggy's: optionless single-variant Ranch + multi-size Sports Pack (12 groups -> 4 unique).
    iggys = parse_catalog(
        (FIX_COV / "iggys-catalog.html").read_text(encoding="utf-8"),
        "https://slicelife.com/restaurants/mi/woodhaven/48183/iggy-s-pizza-woodhaven/menu",
    )
    for pid, fname in [
        ("1000835863", "iggys-ranch-options.json"),
        ("1000835827", "iggys-sports-options.json"),
    ]:
        idx = next(i for i, p in enumerate(iggys["result"]) if p["item_id"] == pid)
        iggys["result"][idx] = parse_options(
            (FIX_COV / fname).read_text(encoding="utf-8"),
            iggys["result"][idx],
            iggys["restaurant"]["shop_id"],
        )
    parsed_iggys = parser_mod.parse_slice_capture(iggys, validate=False)
    ranch = next(i for i in parsed_iggys["items"] if i["item_id"] == "1000835863")
    assert ranch["option_group_ids"] == [] and ranch["option_capture_status"] == "confirmed_optionless"
    sports = next(i for i in parsed_iggys["items"] if i["item_id"] == "1000835827")
    sports_size = parsed_iggys["option_groups_table"][sports["option_group_ids"][0]]
    assert len(sports_size["options"]) == 3
    # All 3 sizes of Sports Pack share the exact same 4 modifier group refs!
    assert (
        sports_size["options"][0]["nested_group_ids"]
        == sports_size["options"][1]["nested_group_ids"]
        == sports_size["options"][2]["nested_group_ids"]
    )

    # 3. Single-variant item with options (Joe & Reno's) attaches modifier groups directly.
    joe_product = json.loads((FIX_WKR / "joe-product.json").read_text(encoding="utf-8"))
    joe_detailed = parse_options(
        (FIX_WKR / "joe-options.json").read_bytes(), joe_product, "24773",
    )
    joe_doc = {
        "schema_version": 1,
        "platform": "slice",
        "source_schema": "slice-core-v3-legacy",
        "source_url": "https://slicelife.com/restaurants/mi/dearborn/48124/joe-reno-s-pizzeria-dearborn/menu",
        "order_mode": "pickup",
        "order_mode_verified": True,
        "sections": [{"section_id": joe_product["section_ids"][0], "section": "Specialty", "item_ids": [joe_product["item_id"]]}],
        "result": [{**joe_detailed, "section": "Specialty", "order_mode": "pickup", "order_mode_verified": True}],
    }
    parsed_joe = parser_mod.parse_slice_capture(joe_doc, validate=False)
    joe_path = tmp_path / "joe-parsed.json"
    atomic_json(joe_path, parsed_joe)
    loaded_joe = load_menu(joe_path, "joe-renos", "slice")
    assert len(loaded_joe) == 1
    assert loaded_joe[0].fulfillment == "pickup"
    assert loaded_joe[0].options and loaded_joe[0].options[0]["group_kind"] == "modifier"

    # 4. Asymmetric topping coverage prices and negative additive modifier prices survive cleanly.
    andys = parse_catalog(
        (FIX_V3 / "catalog-document.html").read_text(encoding="utf-8"),
        URL,
    )
    cheese_payload = json.loads((FIX_V3 / "cheese-options.json").read_text(encoding="utf-8"))
    pep = next(s for s in cheese_payload["relationships"]["selections"] if s["id"] == 9443925)
    pep["prices"][0]["price"] = 55
    pep["prices"][1]["price"] = 90
    wings_payload = json.loads((FIX_V3 / "wings-options.json").read_text(encoding="utf-8"))
    wings_payload["relationships"]["selections"][0]["prices"][0]["price"] = -25
    for pid, payload in [("1000310047", cheese_payload), ("1000310806", wings_payload)]:
        idx = next(i for i, p in enumerate(andys["result"]) if p["item_id"] == pid)
        andys["result"][idx] = parse_options(payload, andys["result"][idx], "42848")
    parsed_andys = parser_mod.parse_slice_capture(andys, validate=False)
    andys_path = tmp_path / "andys-asym.json"
    atomic_json(andys_path, parsed_andys)
    loaded_andys = load_menu(andys_path, "andys", "slice")
    loaded_cheese = next(i for i in loaded_andys if i.id == "1000310047")
    small_pep = next(o for o in loaded_cheese.options[0]["options"][0]["nested"][1]["options"] if o["name"] == "Pepperoni")
    assert small_pep["coverage_prices_cents"] == {"left": 55, "right": 90, "whole": 125}
    loaded_wings = next(i for i in loaded_andys if i.id == "1000310806")
    plain = loaded_wings.options[0]["options"][0]["nested"][0]["options"][0]
    assert plain["price_cents"] == -25 and plain["price"] == "-$0.25"
