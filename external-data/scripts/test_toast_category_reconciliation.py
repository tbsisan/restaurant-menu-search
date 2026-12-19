"""Offline Toast coverage regressions for omitted subheadings and OFFERS labels."""
import copy
import json
from unittest.mock import Mock

import pytest

from menu_capture_control import Pacing
from menu_capture_storage import read_artifact
import toast_discovery as discovery
import toast_observation_history as history


URL = 'https://order.toasttab.com/online/example?diningOption=takeout'
BASE = URL.split('?')[0]


def section(key, name, *items):
    return {'@type': 'MenuSection', '@id': BASE+'#'+key, 'name': name,
            'hasMenuItem': [{'@type': 'MenuItem', 'url': BASE+'/item-example_'+i} for i in items]}


def parent(child):
    return {**section('parent-'+child['name'], child['name'].upper()), 'hasMenuSection': [child]}


def snapshot():
    # La Jali starts with a hidden subheading after Featured. Primo's has
    # consecutive hidden headings and a promotion badge on a visible heading.
    groups = [parent(section('alerts', 'Allergens', 'nuts', 'eggs')),
              section('food', 'Food', 'pizza', 'roll'),
              parent(section('bread', 'Bread', 'bun', 'loaf')),
              parent(section('wings', 'Wings', 'wing')),
              section('pop', 'Pop', 'soda')]
    root = {'@type': 'Restaurant', '@id': BASE,
            'hasMenu': {'@type': 'Menu', 'hasMenuSection': groups}}
    headings = [{'name': 'Featured Items', 'section_id': None},
                {'name': 'Food', 'section_id': 'food'}, {'name': 'PopOFFERS', 'section_id': 'pop'}]
    cards = [{'item_id': item, 'name': item.title(), 'price': '$3',
              'section_id': heading['section_id'], 'section': heading['name']}
             for heading, items in zip(headings, [['pizza', 'nuts', 'eggs'],
                                                   ['pizza', 'roll', 'bun', 'loaf', 'wing'], ['soda']])
             for item in items]
    return {'source_url': URL, 'cards': cards, 'headings': headings, 'jsonld': [json.dumps(root)]}


def test_repaired_categories_reach_queue_history_and_verified_receipt(tmp_path):
    raw = snapshot()
    original = copy.deepcopy(raw)
    client = Mock()
    client.evaluate.return_value = raw
    output = tmp_path/'toast.json'
    history.prepare_history(output, URL)
    cards, proof = discovery.discover_menu(
        client, 'tab', 'snapshot', output, URL, URL, pacing=Pacing({'static_discovery': 0}),
        on_observation=history.observer(output, URL, 'America/Detroit', phase='inventory'))
    assert [c['section_id'] for c in cards] == [
        None, 'alerts', 'alerts', 'food', 'food', 'bread', 'bread', 'wings', 'pop']
    assert cards[-1]['section'] == 'Pop'
    accepted = json.loads(read_artifact(proof['artifact']))
    assert accepted['snapshot'] == original == raw
    checks = accepted['coverage']
    assert checks['complete'] and checks['expected_category_items'] == 8
    assert [r['section_id'] for r in checks['category_repairs']] == ['alerts', 'bread', 'wings', 'pop']
    doc = {'source_url': URL, 'harvest': {'discovery': proof}, 'result': cards}
    assert discovery.verified_discovery(doc)
    assert history.current_observation(doc, output=output)
    doc['result'][5]['section_id'] = 'food'
    assert not discovery.verified_discovery(doc)


@pytest.mark.parametrize('damage', [
    'missing-ordinary', 'multiple-groups', 'reordered', 'wrong-label', 'wrong-id', 'wrong-inheritance',
    'missing-visible-heading', 'wrong-parent', 'sibling', 'source', 'mode', 'featured-only', 'extra-root',
])
def test_misaligned_or_ambiguous_evidence_is_still_rejected(damage):
    raw = snapshot()
    rows = raw['cards']
    root = json.loads(raw['jsonld'][0])
    groups = root['hasMenu']['hasMenuSection']
    if damage == 'missing-ordinary':
        rows.pop(3)
    elif damage == 'multiple-groups':
        groups[2]['hasMenuSection'][0]['hasMenuItem'][0] = groups[1]['hasMenuItem'][1]
        rows[5] = rows[4].copy()
    elif damage == 'reordered':
        rows[5], rows[6] = rows[6], rows[5]
    elif damage == 'wrong-label':
        rows[-1]['section'] = raw['headings'][-1]['name'] = 'Popcorn'
    elif damage == 'wrong-id':
        rows[-1]['section_id'] = raw['headings'][-1]['section_id'] = 'other'
    elif damage == 'wrong-inheritance':
        rows[6].update(section_id='pop', section='PopOFFERS')
    elif damage == 'missing-visible-heading':
        raw['headings'].pop(1)
    elif damage == 'wrong-parent':
        groups[2]['name'] = 'Side dishes'
    elif damage == 'sibling':
        groups[2]['hasMenuSection'].append(section('side', 'Side'))
    elif damage == 'source':
        raw['source_url'] = URL.replace('example', 'foreign')
    elif damage == 'mode':
        raw['source_url'] = URL.replace('takeout', 'delivery')
    elif damage == 'featured-only':
        rows.pop(0)
    elif damage == 'extra-root':
        raw['jsonld'].append(raw['jsonld'][0])
    raw['jsonld'][0] = json.dumps(root)
    assert not discovery.coverage(raw, URL, URL)['complete']
