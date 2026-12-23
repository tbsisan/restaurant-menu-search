"""Empty/malformed Uber Eats captures must never publish successful menu output."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

PARSER = Path(__file__).with_name('parse_ubereats_jsonld.py')
ROOT = PARSER.resolve().parents[2]


def capture(menu):
    return {'result': [json.dumps({'@type': 'Restaurant', 'hasMenu': menu})]}


@pytest.mark.parametrize('payload', [
    {'result': []}, {}, [], {'result': None}, {'result': ['not JSON']},
    {'result': [json.dumps({'@type': 'FAQPage'})]},
    capture(None), capture({}), capture({'hasMenuSection': []}),
    capture({'hasMenuSection': [{'name': 'Dinner', 'hasMenuItem': []}]}),
    capture({'hasMenuSection': [{'name': 'Dinner', 'hasMenuItem': [{'description': 'missing name'}, {'name': '   '}]}]}),
    capture({'hasMenuSection': [{'name': 'Featured items', 'hasMenuItem': [{'name': 'Taco'}]}]}),
])
@pytest.mark.parametrize('existing_output', [False, True])
def test_invalid_capture_cli_fails_without_writing_menu(tmp_path, payload, existing_output):
    source = tmp_path/'input.json'; source.write_text(json.dumps(payload))
    output = tmp_path/'menu.json'
    if existing_output: output.write_text('saved menu must survive')
    result = subprocess.run([sys.executable, str(PARSER), str(source), str(output)], capture_output=True, text=True)
    assert result.returncode == 2
    assert 'error:' in result.stderr
    assert 'Wrote' not in result.stdout
    if existing_output:
        assert output.read_text() == 'saved menu must survive'
    else:
        assert not output.exists()


@pytest.mark.parametrize('slug', ['camino-real-wyandotte', 'cameo-restaurant'])
def test_saved_nonempty_menus_still_parse_unchanged(tmp_path, slug):
    fixtures = ROOT/'external-data/menu-scraping/ubereats_spike'
    source = fixtures/f'{slug}-ubereats-jsonld-response.json'
    ratings = fixtures/f'{slug}-ubereats-all-item-ratings.json'
    output = tmp_path/'menu.json'
    result = subprocess.run([sys.executable, str(PARSER), str(source), str(output), '--ratings', str(ratings)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    expected = json.loads((fixtures/f'{slug}-ubereats-parsed.json').read_text())
    expected['source'].update(response_path=str(source), ratings_path=str(ratings))
    assert json.loads(output.read_text()) == expected


def menu_item(name='Flan', price='7.25', section='Desserts', **kwargs):
    return {'hasMenuSection': [{'name': section, 'hasMenuItem': [{'name': name, 'offers': {'price': price}, **kwargs}]}]}


def rating(item_id, price='7.25', section='Desserts', **kwargs):
    return {'item_id': item_id, 'name': 'Flan', 'price': price, 'section_name': section,
            'like_percent': 85, 'like_review_count': 14, **kwargs}


def parse_new(menu, entries):
    from parse_ubereats_jsonld import parse_menu
    return parse_menu(menu, {}, entries)[0]['items'][0]


def test_same_name_different_prices_get_separate_ids_and_ratings():
    entries = [rating('flan-a'), rating('flan-b', price='7.35', like_percent=95)]
    a = parse_new(menu_item(), entries)
    b = parse_new(menu_item(price='7.35'), entries)
    assert (a['platform_item_id'], a['like_percent']) == ('flan-a', 85)
    assert (b['platform_item_id'], b['like_percent']) == ('flan-b', 95)
    assert a['ratings_link_method'] == 'name_price_section_unique_id'


def test_category_disambiguates_same_name_and_price():
    entries = [rating('dessert'), rating('senior', section='Senior Meals', like_percent=90)]
    result = parse_new(menu_item(section='Senior Meals'), entries)
    assert result['platform_item_id'] == 'senior'
    assert result['like_percent'] == 90


def test_same_context_different_ids_remain_ambiguous():
    result = parse_new(menu_item(), [rating('one'), rating('two', like_percent=99)])
    assert result['ratings_link_status'] == 'ambiguous'
    assert result['ratings_candidate_item_ids'] == ['one', 'two']
    assert not {'platform_item_id', 'like_percent', 'special'} & result.keys()


@pytest.mark.parametrize('entries', [[rating('one', price='9.99')], [rating('one', section='Other')]])
def test_conflicting_price_or_category_does_not_get_a_guessed_id(entries):
    result = parse_new(menu_item(), entries)
    assert result['ratings_link_status'] == 'unmatched'
    assert 'platform_item_id' not in result
    assert 'like_percent' not in result


def test_carousel_and_category_copies_merge_only_within_same_id():
    entries = [rating('one', like_percent=None, is_popular=True),
               rating('one', section='Featured items', in_featured_carousel=True, featured_rank=2)]
    result = parse_new(menu_item(), entries)
    assert result['platform_item_id'] == 'one'
    assert result['special'] == 'featured item'
    assert result['featured_rank'] == 2
    assert result['popular'] is True
    assert result['like_percent'] == 85


def test_exact_source_id_is_authoritative_over_name_price_and_section():
    result = parse_new(menu_item(name='Renamed dish', identifier='one', price='100'), [rating('one')])
    assert result['platform_item_id'] == 'one'
    assert result['ratings_link_method'] == 'item_id'
    assert result['like_percent'] == 85


def test_unknown_source_id_does_not_fall_back_to_name():
    result = parse_new(menu_item(identifier='unknown'), [rating('one')])
    assert result['platform_item_id'] == 'unknown'
    assert result['ratings_link_status'] == 'unmatched'
    assert 'like_percent' not in result


def test_mixed_legacy_entry_cannot_override_identified_item():
    result = parse_new(menu_item(), [{'name': 'Flan', 'like_percent': 99}, rating('one')])
    assert result['platform_item_id'] == 'one'
    assert result['like_percent'] == 85


def test_equal_numeric_prices_match_without_rounding():
    result = parse_new(menu_item(price='7.250'), [rating('one')])
    assert result['platform_item_id'] == 'one'


def test_missing_section_still_requires_one_unique_id():
    result = parse_new(menu_item(), [rating('one', section=None), rating('two', section=None)])
    assert result['ratings_link_status'] == 'ambiguous'


def test_seo_reference_does_not_inherit_an_asserted_verified_order_mode(tmp_path):
    payload=capture({'hasMenuSection':[{'name':'Dinner','hasMenuItem':[{'name':'Taco','offers':{'price':'5.00'}}]}]})
    payload['capture']={'order_mode':'pickup','order_mode_verified':True,'capture_id':'test'}
    source=tmp_path/'input.json';source.write_text(json.dumps(payload));output=tmp_path/'output.json'
    result=subprocess.run([sys.executable,str(PARSER),str(source),str(output)],capture_output=True,text=True)
    assert result.returncode==0
    notes=json.loads(output.read_text())['extraction_notes']
    assert notes['requested_order_mode']=='pickup'
    assert notes['order_mode_verified'] is False
    assert notes['price_source']=='seo_reference_not_authoritative_prices'
