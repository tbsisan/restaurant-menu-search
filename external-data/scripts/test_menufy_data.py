"""Offline source/oracle and adversarial extraction tests; no network access."""
import copy
import json
from pathlib import Path
import re

from bs4 import BeautifulSoup
import pytest

import menufy_contract as contract
import menufy_data as data

FIXTURES = Path(__file__).parent / 'fixtures/menufy-v1'


def load(name):
    return json.loads((FIXTURES / name).read_text())


def catalog(payload=None, **kwargs):
    return data.parse_catalog(load('catalog.json') if payload is None else payload,
                              load('expected.json')['identity'], **kwargs)


def option_case(index=1):
    expected = load('expected.json')['option_cases'][index]
    parsed = catalog()
    _, _, item_id, section_id = expected['item_route'].split('/')
    item = next(r for r in parsed['result'] if (r['item_id'], r['section_id']) == (item_id, section_id))
    section = next(s for s in parsed['sections'] if s['section_id'] == section_id)
    return (FIXTURES / expected['fixture']).read_text(), item, section


def options(html=None, *, index=1):
    original, item, section = option_case(index)
    return data.parse_options(original if html is None else html, item, section, location_id='52986')


def test_catalog_matches_frozen_item_section_and_schedule_oracles_without_mutation():
    source = load('catalog.json')
    saved = copy.deepcopy(source)
    parsed = catalog(source)
    expected = load('expected.json')
    assert source == saved
    assert parsed['restaurant'] == expected['identity']
    assert parsed['inventory'] == {'scope': 'served_catalog', 'categories': 18,
                                   'item_category_pairs': 145, 'unique_items': 145,
                                   'eligible_pairs': 145, 'inventory_validated': False}
    assert len(parsed['sections']) == 18 and not parsed['hidden_sections']
    for row in expected['items']:
        actual = next(i for i in parsed['result'] if i['item_id'] == row['item_id'])
        assert {k: actual[k] for k in row} == row
        assert actual['option_capture_status'] == 'pending'
        assert actual['option_groups'] is actual['upsell_groups'] is None
        assert actual['rendered_visibility'] == 'unknown'
    for section in expected['sections']:
        actual = next(s for s in parsed['sections'] if s['section_id'] == section['section_id'])
        assert {k: actual[k] for k in section} == section
    assert parsed['order_mode'] is parsed['context'] is None
    assert parsed['order_mode_verified'] is parsed['complete'] is False
    assert not any(parsed['completion'].values())


def test_catalog_json_and_decoded_object_produce_identical_results():
    assert catalog() == catalog((FIXTURES / 'catalog.json').read_text())
    assert catalog() == catalog((FIXTURES / 'catalog.json').read_bytes())


def test_all_saved_native_cards_validate_without_promoting_pickup_or_completion():
    parsed = catalog()
    original = copy.deepcopy(parsed)
    check = data.validate_rendered(parsed, load('rendered-catalog.json'))
    assert check == {'scope': 'served_catalog', 'inventory_validated': True,
                     'compared_categories': 17, 'compared_pairs': 145, 'restaurant_complete': False}
    assert parsed == original
    assert parsed['complete'] is parsed['order_mode_verified'] is False


def test_closed_unavailable_and_pickup_disabled_are_preserved_not_dropped():
    source = load('catalog.json')
    source['categories'][0]['isUnavailable'] = True
    source['categories'][0]['isCarryoutAvailable'] = False
    parsed = catalog(source)
    section = parsed['sections'][0]
    assert section['source_availability']['isUnavailable'] is True
    assert section['source_availability']['isCarryoutAvailable'] is False
    assert parsed['inventory']['eligible_pairs'] == 145
    assert {r['source_availability']['isItemCategoryOpen'] for r in parsed['result']} == {False}
    assert {r['detail_eligible'] for r in parsed['result']} == {True}
    assert next(s for s in parsed['sections'] if s['section_id'] == '1157494')['item_ids'] == []


def test_inactive_deleted_rows_remain_in_evidence_but_leave_detail_denominator():
    source = load('catalog.json')
    source['categories'][0]['isActive'] = False
    source['categories'][1]['items'][0]['isDeleted'] = True
    parsed = catalog(source)
    assert len(parsed['result']) == 145
    assert parsed['inventory']['eligible_pairs'] == 119
    assert len(parsed['hidden_sections']) == 1
    assert parsed['hidden_sections'][0]['section_id'] == '1142495'
    assert parsed['hidden_sections'][0]['rendered_visibility'] == 'unknown'
    snapshot = load('rendered-catalog.json')
    snapshot['sections'] = [s for s in snapshot['sections'] if s['section_id'] != '1142495']
    removed = str(source['categories'][1]['items'][0]['id'])
    for section in snapshot['sections']:
        section['items'] = [r for r in section['items'] if r['item_id'] != removed]
    assert data.validate_rendered(parsed, snapshot)['compared_pairs'] == 119


def test_duplicate_item_memberships_remain_distinct_tasks_with_original_native_id():
    source = load('catalog.json')
    source['categories'][1]['items'].append(copy.deepcopy(source['categories'][0]['items'][0]))
    parsed = catalog(source)
    item_id = str(source['categories'][0]['items'][0]['id'])
    rows = [r for r in parsed['result'] if r['item_id'] == item_id]
    assert len(rows) == 2
    assert parsed['inventory']['item_category_pairs'] == 146
    assert parsed['inventory']['unique_items'] == 145
    assert rows[0]['section_ids'] == rows[1]['section_ids'] == ['1142495', '1221244']
    context = load('contract-cases.json')['context']
    tasks = [contract.detail_task(row, next(s for s in parsed['sections'] if s['section_id'] == row['section_id']), context)
             for row in rows]
    assert tasks[0]['key'] != tasks[1]['key']
    assert tasks[0]['item_route'] != tasks[1]['item_route']
    source['categories'][1]['items'][-1]['itemPrice'] += 1
    with pytest.raises(data.MenufyDataError, match='conflicting_duplicate_item'):
        catalog(source)


def test_matching_nonzero_child_parent_id_is_valid_but_zero_never_becomes_task_category():
    source = load('catalog.json')
    source['categories'][0]['items'][0]['categoryId'] = source['categories'][0]['id']
    parsed = catalog(source)
    assert parsed['result'][0]['section_id'] == '1142495'
    assert parsed['result'][0]['source_category_id'] == 1142495
    original = catalog()['result'][0]
    assert original['source_category_id'] == 0
    assert original['section_ids'] == ['1142495']


@pytest.mark.parametrize('price,expected', [(0, 0), (7.5, 750), (3.95, 395),
                                          (99999999999999999999999999999, 9999999999999999999999999999900)])
def test_money_is_exact_and_never_rounded(price, expected):
    assert data.cents(price) == expected


@pytest.mark.parametrize('price', [True, None, '7.50', -1, 1.001, float('nan'), float('inf')])
def test_bad_catalog_prices_reject(price):
    with pytest.raises(data.MenufyDataError, match='invalid_price'):
        data.cents(price)


@pytest.mark.parametrize('price', ['', '-1.00', 'NaN', '1.001', '$3.00', '1,000.00', None, 1.0])
def test_bad_html_prices_reject(price):
    with pytest.raises(data.MenufyDataError, match='invalid_price'):
        data.cents(price, html=True)


@pytest.mark.parametrize('payload,code', [
    ('{"categories":', 'malformed_json'),
    ('{"categories":[],"categories":[]}', 'malformed_json'),
    ('{"categories":NaN}', 'malformed_json'),
    ('{"categories":1e999}', 'malformed_json'),
    ({'categories': [], 'forDelivery': True}, 'unsupported_source_fields'),
    ({'categories': []}, 'empty_catalog'),
    ({'categories': None}, 'empty_catalog'),
    ({}, 'missing_source_fields'),
    ([], 'missing_source_fields'),
])
def test_malformed_and_empty_catalogs_cannot_succeed(payload, code):
    with pytest.raises(data.MenufyDataError, match=code):
        catalog(payload)


@pytest.mark.parametrize('field,value,code', [
    ('id', True, 'invalid_id'), ('isActive', 'true', 'invalid_source_flag'),
    ('categoryType', 4, 'unsupported_category_type'),
    ('hoursToPrepare', -1, 'invalid_preparation_hours'),
    ('hours', [], 'unsupported_category_hours'),
    ('items', None, 'invalid_item_inventory'),
    ('name', '', 'invalid_source_text'),
])
def test_invalid_category_fields_reject(field, value, code):
    source = load('catalog.json')
    source['categories'][0][field] = value
    with pytest.raises(contract.MenufyContractError, match=code):
        catalog(source)


@pytest.mark.parametrize('field', ['isUnavailable', 'isCarryoutAvailable', 'hours', 'items', 'description'])
def test_missing_category_fields_are_not_fabricated(field):
    source = load('catalog.json')
    del source['categories'][0][field]
    with pytest.raises(data.MenufyDataError, match='missing_source_fields'):
        catalog(source)


@pytest.mark.parametrize('field,value,code', [
    ('categoryId', 42, 'item_category_mismatch'), ('categoryId', True, 'item_category_mismatch'),
    ('id', 0, 'invalid_id'), ('isItemCategoryOpen', None, 'invalid_source_flag'),
    ('itemQuantityAvailable', True, 'invalid_source_integer'),
    ('itemQuantityAvailable', -1, 'invalid_source_integer'),
    ('itemPrice', 1.001, 'invalid_price'), ('description', 42, 'invalid_source_text'),
])
def test_invalid_item_fields_reject(field, value, code):
    source = load('catalog.json')
    source['categories'][0]['items'][0][field] = value
    with pytest.raises(contract.MenufyContractError, match=code):
        catalog(source)


def test_duplicate_category_pair_and_unknown_source_fields_reject():
    source = load('catalog.json')
    source['categories'].append(copy.deepcopy(source['categories'][0]))
    with pytest.raises(data.MenufyDataError, match='duplicate_category_id'):
        catalog(source)
    source = load('catalog.json')
    source['categories'][0]['items'].append(copy.deepcopy(source['categories'][0]['items'][0]))
    with pytest.raises(data.MenufyDataError, match='duplicate_item_category_pair'):
        catalog(source)
    source = load('catalog.json')
    source['categories'][0]['items'][0]['priceRules'] = {'first_free': 1}
    with pytest.raises(data.MenufyDataError, match='unsupported_source_fields'):
        catalog(source)


@pytest.mark.parametrize('field,value,code', [
    ('day', 2, 'category_day_mismatch'), ('dayOfWeek', 'Tuesday', 'category_day_mismatch'),
    ('openTime', '11 AM', 'unsupported_category_hours'),
    ('openDateTime', '2026-11-15T11:00:00', 'unsupported_category_hours'),
    ('closeDateTime', '1900-01-01T14:31:00', 'unsupported_category_hours'),
    ('dayShutOff', 'false', 'invalid_source_flag'),
])
def test_bad_weekly_rules_are_not_reinterpreted_as_availability(field, value, code):
    source = load('catalog.json')
    source['categories'][0]['hours']['Monday'][0][field] = value
    with pytest.raises(data.MenufyDataError, match=code):
        catalog(source)


def test_missing_days_split_hours_and_shutoff_preserved_without_schedule_inference():
    parsed = catalog()
    lunch = next(s for s in parsed['sections'] if s['section_id'] == '1123849')['declared_hours']
    assert set(lunch) == {'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'}
    all_day = parsed['sections'][0]['declared_hours']
    assert len(all_day['Monday']) == 2
    assert all_day['Sunday'][0]['dayShutOff'] is True
    assert all_day['Sunday'][0]['isOpen24Hours'] is False
    source = load('catalog.json')
    source['categories'][0]['hours']['Sunday'][0]['isOpen24Hours'] = True
    with pytest.raises(data.MenufyDataError, match='conflicting_category_hours'):
        catalog(source)


def test_source_identity_and_currency_cannot_silently_change():
    with pytest.raises(contract.MenufyContractError, match='identity_mismatch'):
        catalog(expected_location_id='52987')
    with pytest.raises(contract.MenufyContractError, match='identity_mismatch'):
        catalog(requested_url='https://different-store.menufy.com/')
    with pytest.raises(data.MenufyDataError, match='unsupported_currency'):
        catalog(currency='CAD')


@pytest.mark.parametrize('mutation', ['missing_item', 'duplicate_item', 'extra_item', 'price', 'name', 'description_type', 'category'])
def test_incomplete_or_inconsistent_native_inventory_cannot_validate(mutation):
    snapshot = load('rendered-catalog.json')
    first = snapshot['sections'][0]['items'][0]
    if mutation == 'missing_item': snapshot['sections'][0]['items'].pop()
    elif mutation == 'duplicate_item': snapshot['sections'][0]['items'].append(copy.deepcopy(first))
    elif mutation == 'extra_item': first['item_id'] = '99999999'
    elif mutation == 'price': first['price_cents'] += 1
    elif mutation == 'name': first['name'] += ' different'
    elif mutation == 'description_type': first['description'] = False
    elif mutation == 'category': snapshot['sections'][0]['section_id'] = '0'
    with pytest.raises(contract.MenufyContractError):
        data.validate_rendered(catalog(), snapshot)


@pytest.mark.parametrize('index', range(3))
def test_options_match_all_frozen_native_choice_oracles(index):
    html, item, section = option_case(index)
    untouched = copy.deepcopy((item, section))
    parsed = data.parse_options(html, item, section, location_id='52986')
    expected = load('expected.json')['option_cases'][index]
    groups = parsed['option_groups'] + parsed['upsell_groups']
    assert parsed['base_price_cents'] == expected['base_price_cents']
    assert parsed['item_route'] == expected['item_route']
    assert parsed['options_parsed'] is True
    assert parsed['source_quantity'] == {'minimum': 1, 'maximum': 101, 'value': 1}
    assert len(groups) == len(expected['groups'])
    for actual, oracle in zip(groups, expected['groups'], strict=True):
        assert {k: actual[k] for k in oracle if k != 'choices'} == {k: v for k, v in oracle.items() if k != 'choices'}
        assert actual['required'] is (oracle['minimum'] > 0)
        assert len(actual['choices']) == len(oracle['choices'])
        for choice, expected_choice in zip(actual['choices'], oracle['choices'], strict=True):
            assert {k: choice[k] for k in expected_choice} == expected_choice
            assert choice['price_kind'] == 'additive'
            assert '+$' not in choice['name']
    assert (item, section) == untouched
    assert item['option_capture_status'] == 'pending'


def test_tempura_required_preparation_and_recommendations_remain_distinct():
    parsed = options()
    group = parsed['option_groups'][0]
    assert group['minimum'] == group['maximum'] == 1
    assert parsed['base_price_cents'] == 900
    assert [c['price_cents'] for c in group['choices']] == [0, 200, 400, 450]
    assert [c['name'] for c in group['choices']] == ['Veggie', 'Chicken', 'Shrimp & Veggie', 'Shrimp']
    assert not any(c['initially_selected'] for c in group['choices'])
    assert all(c['source_flags']['default'] == '0' for c in group['choices'])
    aac = options(index=0)
    assert len(aac['option_groups']) == 1
    assert len(aac['upsell_groups']) == 2
    assert all(g['role_basis'] == 'observed_heading' for g in aac['upsell_groups'])


@pytest.mark.parametrize('selector,attribute,value,code', [
    ('form', 'data-url', '/WebsiteItem/12063143/42', 'item_route_mismatch'),
    ('form', 'data-base-price', '10.00', 'item_price_mismatch'),
    ('form', 'data-price', '10.00', 'item_price_mismatch'),
    ('form', 'data-is-new-item', 'false', 'unsupported_pricing_state'),
    ('form', 'data-hr-modcredit', '1', 'unsupported_pricing_state'),
    ('.hr-options', 'data-free-balance', '1', 'unsupported_modifier_credit'),
    ('#quantity-input', 'value', '2', 'unsupported_quantity_state'),
    ('#quantity-input', 'max', '1.5', 'invalid_source_integer'),
    ('.item-option-multiselect', 'data-min', None, 'unsupported_option_attributes'),
    ('.item-option-multiselect', 'data-min', '2', 'unsupported_selection_limits'),
    ('.item-option-multiselect', 'data-max', '5', 'unsupported_selection_limits'),
    ('.item-option-multiselect', 'data-max', '0', 'unsupported_selection_limits'),
    ('.item-option-multiselect', 'data-error-id', 'wrong', 'broken_group_reference'),
    ('.item-option-multiselect', 'data-condition', 'some-choice', 'unsupported_option_attributes'),
    ('input.item-option-multiselect-checkbox', 'name', 'wrong', 'broken_choice_reference'),
    ('input.item-option-multiselect-checkbox', 'data-parent-id', 'multiselect-42', 'broken_choice_reference'),
    ('input.item-option-multiselect-checkbox', 'type', 'radio', 'broken_choice_reference'),
    ('input.item-option-multiselect-checkbox', 'data-default', '1', 'unsupported_default_or_credit_pricing'),
    ('input.item-option-multiselect-checkbox', 'data-hrdefault', '1', 'unsupported_default_or_credit_pricing'),
    ('input.item-option-multiselect-checkbox', 'data-pref', '1', 'unsupported_default_or_credit_pricing'),
    ('input.item-option-multiselect-checkbox', 'data-allow-modcredit', '1', 'unsupported_default_or_credit_pricing'),
    ('input.item-option-multiselect-checkbox', 'data-no-subcredit', '1', 'unsupported_default_or_credit_pricing'),
    ('input.item-option-multiselect-checkbox', 'data-price', '0.001', 'invalid_price'),
    ('input.item-option-multiselect-checkbox', 'data-size-price', '12.00', 'unsupported_option_attributes'),
    ('input.item-option-multiselect-checkbox', 'checked', '', 'unsupported_option_control'),
    ('input.item-option-multiselect-checkbox', 'required', '', 'broken_choice_reference'),
    ('input.item-option-multiselect-checkbox', 'onchange', 'updatePrice()', 'unsupported_inline_option_logic'),
    ('fieldset', 'disabled', '', 'unsupported_option_control'),
    ('.hr-options', 'style', 'visibility: hidden', 'unsupported_conditional_options'),
    ('span[for="133185266"]', 'for', '42', 'broken_choice_label_reference'),
    ('input[type="hidden"]', 'value', 'true', 'broken_choice_mirror'),
])
def test_broken_references_and_unsupported_semantics_reject(selector, attribute, value, code):
    original, _, _ = option_case()
    soup = BeautifulSoup(original, 'html.parser')
    target = soup.select_one(selector)
    if value is None: del target[attribute]
    else: target[attribute] = value
    with pytest.raises(contract.MenufyContractError, match=code):
        options(str(soup))


@pytest.mark.parametrize('field,value,code', [
    ('currency', 'EUR', 'unsupported_currency'), ('value', 10, 'item_price_mismatch'),
    ('item_id', 42, 'item_identity_mismatch'), ('item_list_id', 42, 'item_identity_mismatch'),
    ('item_name', 'Different Tempura', 'item_identity_mismatch'),
    ('item_list_name', 'Other Category', 'item_identity_mismatch'),
    ('item_variant', 'Large', 'unsupported_size_variant'),
])
def test_analytics_identity_price_and_currency_must_agree(field, value, code):
    original, _, _ = option_case()
    soup = BeautifulSoup(original, 'html.parser')
    script = soup.select_one('script')
    raw = script.get_text().split('_gaItem =', 1)[1].lstrip()
    record, _ = json.JSONDecoder().raw_decode(raw)
    if field in ('currency', 'value'): record[field] = value
    else: record['items'][0][field] = value
    script.string = '_gaItem = ' + json.dumps(record) + ';'
    with pytest.raises(data.MenufyDataError, match=code):
        options(str(soup))


def test_choice_label_charges_must_match_structured_charge():
    html, _, _ = option_case()
    soup = BeautifulSoup(html, 'html.parser')
    soup.select_one('input[id="133185267"]')['data-price'] = '3.00'
    with pytest.raises(data.MenufyDataError, match='choice_price_label_mismatch'):
        options(str(soup))


@pytest.mark.parametrize('mutation,code', [
    ('empty', 'missing_options_html'), ('login', 'missing_item_form'),
    ('truncated', 'malformed_options_html'), ('duplicate_attribute', 'malformed_options_html'),
    ('missing_group', 'unsupported_option_structure'), ('missing_choice', 'unsupported_selection_limits'),
    ('duplicate_choice', 'duplicate_option_id'), ('missing_analytics', 'missing_item_identity'),
    ('duplicate_analytics', 'missing_item_identity'), ('unknown_input', 'unsupported_option_control'),
    ('size_select', 'unsupported_option_control'), ('missing_mirror', 'broken_choice_mirror'),
    ('nested_group', 'unsupported_option_structure'),
    ('external_input', 'unsupported_option_structure'),
    ('unknown_button', 'unsupported_option_control'),
    ('pricing_script', 'unsupported_inline_option_logic'),
])
def test_missing_malformed_and_unhandled_html_cannot_appear_optionless(mutation, code):
    html, _, _ = option_case()
    soup = BeautifulSoup(html, 'html.parser')
    if mutation == 'empty': changed = ''
    elif mutation == 'login': changed = '<form id="login"></form>'
    elif mutation == 'truncated': changed = html[:-30]
    elif mutation == 'duplicate_attribute': changed = html.replace('data-base-price="9.00"', 'data-base-price="9.00" data-base-price="9.00"', 1)
    else:
        group = soup.select_one('.item-option-multiselect')
        if mutation == 'missing_group': group.decompose()
        elif mutation == 'missing_choice':
            for node in group.select('input.item-option-multiselect-checkbox'): node.parent.decompose()
        elif mutation == 'duplicate_choice': group.append(copy.deepcopy(group.select_one('input.item-option-multiselect-checkbox')))
        elif mutation == 'missing_analytics': soup.select_one('script').decompose()
        elif mutation == 'duplicate_analytics': soup.append(copy.deepcopy(soup.select_one('script')))
        elif mutation == 'unknown_input': soup.select_one('form').append(soup.new_tag('input', type='radio', value='large'))
        elif mutation == 'size_select': soup.select_one('form').append(soup.new_tag('select', id='size'))
        elif mutation == 'missing_mirror': soup.select_one('input[type="hidden"]').decompose()
        elif mutation == 'external_input': soup.append(soup.new_tag('input', type='checkbox'))
        elif mutation == 'unknown_button': soup.select_one('form').append(soup.new_tag('button', type='button'))
        elif mutation == 'pricing_script': soup.select_one('script').append('\nwindow.updateModifierPrices();')
        elif mutation == 'nested_group':
            nested = copy.deepcopy(group)
            nested['id'] = 'multiselect-42'
            for node in nested.find_all(id=True):
                node['id'] = 'nested-' + node['id']
            group.append(nested)
        changed = str(soup)
    with pytest.raises(contract.MenufyContractError, match=code):
        options(changed)


def test_errors_do_not_echo_sensitive_or_malformed_source_bodies():
    secret = 'fake-private-key-for-error-test'
    with pytest.raises(data.MenufyDataError) as error:
        catalog('{"categories": "' + secret)
    assert secret not in str(error.value)
    assert 'http' not in str(error.value)


def test_unrecognized_recommendation_heading_requires_review():
    html, _, _ = option_case(index=0)
    html = html.replace('Recommended Desserts', 'Recommended Drinks')
    with pytest.raises(data.MenufyDataError, match='unverified_upsell_classification'):
        options(html, index=0)
