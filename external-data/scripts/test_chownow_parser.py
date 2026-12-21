from pathlib import Path
import json
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from chownow_menu_data import parse_menu, selected_output
from menu_matcher.adapters import load_menu
from menu_matcher.engine import option_text
from parse_chownow_menu import parse_publication
from test_chownow_menu_data import source


def test_parse_publication_roundtrips_through_menu_matcher_load_menu(tmp_path):
    body = source()
    for group in body['modifier_categories']:
        if group['max_qty'] is None:
            group['max_qty'] = len(group['modifiers'])
    graph = parse_menu(body)
    published = {
        'provider': 'chownow',
        'order_mode': 'pickup',
        'schema_version': 1,
        'run_id': 'testrun123',
        'source_schema': 'chownow-web-bulk-v3',
        'limit_items': 0,
        **selected_output(graph, 0),
    }

    parsed = parse_publication(published, verify_stage_metadata=False)
    assert parsed['provider'] == 'chownow'
    assert parsed['order_mode'] == 'pickup'
    assert len(parsed['items']) == len(published['items'])
    assert parsed['option_groups_storage_version'] == 1

    out_path = tmp_path / 'benitos-parsed.json'
    out_path.write_text(json.dumps(parsed), encoding='utf-8')

    loaded = load_menu(out_path, 'benitos-new-boston', 'chownow')
    regular = [item for item in loaded if item.category.casefold() != 'most ordered']
    popular = [item for item in loaded if item.category.casefold() == 'most ordered']

    assert len(regular) == len(published['items'])
    assert len(popular) == len(published['popular_item_ids'])
    assert all(item.category for item in regular)
    assert all(item.fulfillment == 'pickup' for item in loaded)
    assert all(item.price_cents is not None for item in regular)

    # Concrete item with options resolves modifier groups & choice names cleanly.
    with_options = [item for item in regular if item.options]
    assert len(with_options) > 50
    assert any('Pepperoni' in option_text(item.options) for item in with_options)

    # Meta item with serving-size variants exposes both sizes and nested variant options.
    meta_ids = {item['item_id'] for item in published['items'] if 'variants' in item}
    assert meta_ids
    loaded_meta = [item for item in regular if item.id in meta_ids]
    assert all(item.options and item.options[0]['name'] == 'Size' for item in loaded_meta)
    assert any(
        any(opt['name'] == 'Small' for opt in item.options[0]['options'])
        for item in loaded_meta
    )
