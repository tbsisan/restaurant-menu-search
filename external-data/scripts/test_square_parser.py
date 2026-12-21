"""Tests for parse_square_menu.py (v28 structured captures, dedup, and menu_matcher)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from menu_matcher.adapters import load_menu
from menu_matcher.engine import comparable, option_text
import parse_square_menu as parser_mod
import scrape_square_menu as worker_mod
from square_test_support import Client
from test_square_coverage import catalog


def _capture_motzs(tmp_path):
    client = Client()
    original = worker_mod.now
    worker_mod.now = client.now
    try:
        args = worker_mod.parser().parse_args([
            'https://motzs-burgers-southgate.square.site/',
            str(tmp_path / 'motzs.json'),
            '--proxy-kind', 'static',
            '--request-delay', '0', '0',
            '--retry-delay', '0', '0',
        ])
        worker_mod.scrape(args, client)
    finally:
        worker_mod.now = original
    return worker_mod.pickup_path(args.output)


def test_parse_v28_capture_validates_dedups_and_loads_in_menu_matcher(tmp_path):
    raw_path = _capture_motzs(tmp_path)
    out_path = tmp_path / 'motzs-parsed.json'
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).with_name('parse_square_menu.py')), str(raw_path), str(out_path)],
        check=True, capture_output=True, text=True,
    )
    assert '15 items' in proc.stdout
    parsed = json.loads(out_path.read_text(encoding='utf-8'))
    assert parsed['source']['platform'] == 'square'
    assert parsed['source']['order_mode'] == 'pickup'
    assert parsed['source']['order_mode_verified'] is True
    assert parsed['source']['complete'] is True
    assert len(parsed['items']) == 15
    assert len(parsed['menu_sections']) == 6
    # Multiple burger items share identical condiment modifier groups and deduplicate in option_groups_table.
    raw = json.loads(raw_path.read_text(encoding='utf-8'))
    raw_group_instances = sum(len(r['option_groups']) for r in raw['result'])
    assert 0 < len(parsed['option_groups_table']) <= raw_group_instances

    loaded = load_menu(out_path, 'motzs', 'square')
    assert len(loaded) == 15
    assert all(item.fulfillment == 'pickup' for item in loaded)
    assert all(item.category and item.category != 'Uncategorized' for item in loaded)
    assert all(item.price_cents and item.price_cents > 0 for item in loaded)
    assert all(item.provenance['id_scope'] == 'source' for item in loaded)
    burger = next(item for item in loaded if item.id == 'C75ZN4TNSJMCWO2SDVHRPTIJ')
    assert burger.price_cents == 310
    assert burger.options
    text = option_text(burger.options)
    assert 'Bacon' in text
    assert comparable(burger, burger)


def test_option_groups_table_keeps_product_specific_rules_separate():
    kgs = catalog('kgs')
    parsed = parser_mod.parse_v28_capture(kgs, validate=False)
    egusi = next(i for i in parsed['items'] if i['name'] == 'Egusi')
    jerk = next(i for i in parsed['items'] if i['name'] == 'Jerk Chicken')
    table = parsed['option_groups_table']
    egusi_extras = next(k for k in egusi['option_group_ids'] if table[k]['name'] == 'Extras')
    jerk_extras = next(k for k in jerk['option_group_ids'] if table[k]['name'] == 'Extras')
    assert table[egusi_extras]['platform_group_id'] == table[jerk_extras]['platform_group_id']
    assert egusi_extras != jerk_extras
    assert table[egusi_extras]['max_choices'] is None and table[jerk_extras]['max_choices'] == 1


def test_parse_legacy_dom_remains_supported(tmp_path):
    legacy = tmp_path / 'dom.json'
    out = tmp_path / 'dom-parsed.json'
    legacy.write_text(json.dumps({
        'result': [
            {'category': 'Burgers', 'name': 'Cheeseburger', 'description': 'Classic', 'price': '$3.10', 'badge': 'Popular'},
        ]
    }), encoding='utf-8')
    subprocess.run(
        [sys.executable, str(Path(__file__).with_name('parse_square_menu.py')), str(legacy), str(out)],
        check=True, capture_output=True, text=True,
    )
    parsed = json.loads(out.read_text(encoding='utf-8'))
    assert parsed['menu_sections'] == [{
        'section': 'Burgers',
        'items': [{'title': 'Cheeseburger', 'ingredients_or_description': 'Classic', 'price': '$3.10', 'special': 'Popular'}],
    }]
