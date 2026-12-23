from pathlib import Path
import json

import pytest

from kwickpos_data import KwickError, parse_catalog, strict_json

FIXTURES = Path(__file__).parent / 'fixtures' / 'kwickpos'


def fixture(name):
    return json.loads((FIXTURES / f'{name}.json').read_text())


@pytest.mark.parametrize('layout', ['inline', 'split'])
def test_observed_prices_and_variant(layout):
    args = [fixture('inline')] if layout == 'inline' else [fixture('split-catalog'), fixture('split-pools')]
    data = parse_catalog(*args)
    items = {row['id']: row for row in data['items']}
    native = fixture('native')
    assert data['layout'] == layout
    assert items['168']['price_cents'] == 0
    variant = items['168']['variants'][0]
    assert variant['id'] == '168-105'
    assert variant['price_cents'] == variant['source_increment_cents'] == 829
    for key, value in native['prices'].items():
        assert items[key]['price_cents'] == value
    mushrooms = items['436']
    assert [row['name'] for row in mushrooms['option_groups']] == ['First or With Meal', 'Mod']
    group = mushrooms['option_groups'][1]
    assert group['source_max'] == 0 and group['max'] == 999
    ranch = next(x for x in group['choices'] if x['id'] == '182')
    assert mushrooms['price_cents'] + ranch['price_delta_cents'] == native['configured_pickup']['total_cents']
    assert mushrooms['sold_out'] is (False if layout == 'inline' else None)


def test_rejects_incomplete_and_mixed_pools():
    with pytest.raises(KwickError, match='missing_modifier_pools'):
        parse_catalog(fixture('split-catalog'))
    with pytest.raises(KwickError, match='mixed_inline_and_split_pools'):
        parse_catalog(fixture('inline'), fixture('split-pools'))
    catalog = fixture('split-catalog')
    catalog['Iids']['436']['cos']['29'] = 99999
    with pytest.raises(KwickError, match='missing_pool_index'):
        parse_catalog(catalog, fixture('split-pools'))


def test_rejects_conflicting_identifiers_and_prices():
    catalog = fixture('inline')
    catalog['Iids']['168-105']['price'] = '9.99'
    with pytest.raises(KwickError, match='variant_price_conflict'):
        parse_catalog(catalog)
    catalog = fixture('inline')
    catalog['Cos']['182']['coption_id'] = '183'
    with pytest.raises(KwickError, match='conflicting_choice_reference'):
        parse_catalog(catalog)
    with pytest.raises(KwickError, match='duplicate_source_key'):
        strict_json('{"a": 1, "a": 2}')


def test_rejects_category_and_conditional_cycles():
    catalog = fixture('inline')
    catalog['Cats']['30']['parent'] = '30'
    with pytest.raises(KwickError, match='cyclic_category_reference'):
        parse_catalog(catalog)
    catalog = fixture('inline')
    catalog['Cos']['182']['cgrp'] = '29'
    with pytest.raises(KwickError, match='cyclic_conditional_reference'):
        parse_catalog(catalog)


def test_inventory_metadata_preserves_source_flags():
    output = parse_catalog(fixture('split-catalog'), fixture('split-pools'),
                           inventory={'436': 0, 'co182': 2})
    mushrooms = next(item for item in output['items'] if item['id'] == '436')
    assert mushrooms['observed_inventory_count'] == 0 and mushrooms['sold_out'] is None
    ranch = next(choice for choice in mushrooms['option_groups'][1]['choices'] if choice['id'] == '182')
    assert ranch['observed_inventory_count'] == 2


def test_nonzero_base_and_required_variant_compare_to_native_dialog():
    product = parse_catalog(fixture('mac-cheese-context'), inventory={'685': 0})['items']
    mac, pie = product
    assert mac['price_cents'] == 1449
    assert [v['price_cents'] for v in mac['variants']] == [2898, 3048]
    plain = mac['variants'][0]
    assert plain['source_increment_cents'] == 1449
    veggies = next(g for g in plain['option_groups'] if g['name'] == 'VEGGIES (Select up to 4)')
    assert veggies['max'] == veggies['source_max'] == 4
    assert pie['observed_inventory_count'] == 0 and pie['sold_out'] is None
