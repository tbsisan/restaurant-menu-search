from pathlib import Path
import json
import pytest
from ezordernow_contract import native_accepted
from ezordernow_data import parse_catalog, completion
from ezordernow_browser import EzOrderNowBrowser

F = Path(__file__).with_name('fixtures') / 'ezordernow'


@pytest.mark.parametrize('name,count', [('sushi', 264), ('happy', 144)])
def test_additional_closed_source_graphs_match_native_inventory_but_not_pickup(name, count):
    raw = json.loads((F / (name + '-catalog.json')).read_text())
    proof = json.loads((F / (name + '-native.json')).read_text())
    c = parse_catalog(raw, proof['context']['source_url'])
    assert len(c['items']) == count and completion(c)['successful'] == count
    assert EzOrderNowBrowser.cards_match(proof['native'], c)
    assert raw['is_open'] == 1 and proof['native']['open_label'] == 'Close'
    assert not native_accepted(proof['native'], proof['context'])


def test_modifier_metadata_is_independent_of_input_type_and_zero_price_is_literal():
    raw = json.loads((F / 'sushi-catalog.json').read_text())
    proof = json.loads((F / 'sushi-native.json').read_text())
    cat = parse_catalog(raw, proof['context']['source_url'])
    groups = [g for i in cat['items'] for g in i['option_groups']]
    radio = next(g for g in groups if g['input_type'] == 2 and g['raw_rules']['modifier_type'] == 1)
    assert radio['max_select'] == 1 and radio['required']
    assert not radio['unsupported_reasons']
    zeros = [i for i in cat['items'] if i['price_cents'] == 0]
    assert len(zeros) == 2
    assert all(any(n['name'] == i['name'] and n['price'] == '' for n in proof['native']['cards']) for i in zeros)
    proof['native']['cards'][0]['price'] = ''
    assert not EzOrderNowBrowser.cards_match(proof['native'], cat)


def test_json_weekday_lunch_and_dinner_intervals_remain_separate():
    raw = json.loads((F / 'sushi-catalog.json').read_text())
    proof = json.loads((F / 'sushi-native.json').read_text())
    c = parse_catalog(raw, proof['context']['source_url'])
    lunch = c['categories'][0]['declared_schedule']['tuesday']
    assert lunch['intervals'] == [['11:00:00', '15:00:00']]
    assert lunch['legacy'] == {'from': '11:30:00', 'to': '15:00:00'}
    assert c['restaurant']['declared_schedule']['tuesday']['intervals'] == [['11:00:00', '15:00:00'], ['16:30:00', '21:30:00']]


def test_native_category_availability_is_separate_from_source_manual_open_flag():
    proof = json.loads((F / 'sushi-native.json').read_text())
    headers = json.loads((F / 'sushi-category-headings.json').read_text())
    old = EzOrderNowBrowser.availability(proof['native'])
    assert old['categories']['45164'] == 'unknown'  # Accordion classes do not prove availability.
    observed = EzOrderNowBrowser.availability({**proof['native'], 'categories': headers['categories'], 'observed_at': headers['observed_at']})
    assert not observed['restaurant_open']
    assert observed['categories']['45164'] == 'unavailable'
    assert proof['native']['restaurant']['is_open'] == 1
