"""Offline contract and preserved-source checks; no browser or live requests."""
import copy
from decimal import Decimal
import json
from pathlib import Path
import re

from bs4 import BeautifulSoup
import pytest

from menu_capture_storage import read_artifact
import menufy_contract as contract

FIXTURES = Path(__file__).parent / 'fixtures/menufy-v1'


def load(name):
    return json.loads((FIXTURES / name).read_text())


def cases():
    return load('contract-cases.json')


def task_inputs():
    expected = load('expected.json')
    item = expected['items'][0]
    section = next(s for s in expected['sections'] if s['section_id'] in item['section_ids'])
    return item, section, cases()['context']


def verify(case):
    return contract.verify_fulfillment(case['context'], case['before'], case['after'], **case['request_window'])


def test_portable_fixture_hashes_and_research_labels():
    provenance = load('provenance.json')
    assert provenance['fulfillment_verified'] is False
    assert provenance['schedule_enforcement_verified'] is False
    assert provenance['source_native_pairs'] == 2
    assert len(provenance['fixtures']) == 10
    for row in provenance['fixtures']:
        content = read_artifact({'path': row['path'], 'sha256': row['sha256']}, root=FIXTURES)
        assert len(content) == row['bytes']
        assert not re.search(rb'api[_-]?key\s*[=:]|__RequestVerificationToken|cartKey\s*[=:]', content, re.I)
    assert load('expected.json')['fixture_kind'] == 'research_extraction_expectations_not_verified_capture'
    assert cases()['fixture_kind'] == 'synthetic_contract_examples_not_live_observations'


def test_native_catalog_and_api_agree_including_parent_ids_and_empty_category():
    expected = load('expected.json')['catalog']
    categories = load('catalog.json')['categories']
    rendered = load('rendered-catalog.json')['sections']
    assert len(categories) == expected['categories'] == 18
    assert len(rendered) == expected['rendered_nonempty_categories'] == 17
    assert [str(c['id']) for c in categories if not c['items']] == expected['empty_category_ids']
    api = {str(c['id']): c for c in categories}
    seen = []
    for section in rendered:
        source = api[section['section_id']]
        assert source['name'] == section['name']
        source_items = {str(i['id']): i for i in source['items']}
        assert set(source_items) == {i['item_id'] for i in section['items']}
        for card in section['items']:
            item = source_items[card['item_id']]
            assert card['section_id'] == section['section_id']
            assert card['name'] == item['name']
            assert (card['description'] or '') == item['description']
            assert Decimal(str(item['itemPrice'])) * 100 == card['price_cents']
            assert card['has_upgrades'] is item['itemPriceHasUpgrades']
            seen.append(card['item_id'])
    assert len(seen) == expected['item_occurrences'] == 145
    assert len(set(seen)) == expected['unique_item_ids'] == 145
    assert {i['categoryId'] for c in categories for i in c['items']} == {0}
    assert {i['isItemCategoryOpen'] for c in categories for i in c['items']} == {False}
    # Returned/rendered items remain positive sightings while all category-open
    # flags are false. Neither those flags nor native presence prove orderability.


def test_identity_oracle_matches_saved_native_jsonld():
    expected = load('expected.json')['identity']
    source = load('identity-source.json')
    assert source['location_id'] == expected['location_id']
    assert source['jsonld']['name'] == expected['name']
    address = source['jsonld']['address']
    assert [address[k] for k in ('streetAddress', 'addressLocality', 'addressRegion', 'postalCode')] == [
        expected[k] for k in ('street_address', 'city', 'state', 'postal_code')]
    assert contract.validate_identity(expected, source['source_url'], expected_location_id='52986') == expected


def test_category_daypart_oracles_preserve_lunch_split_hours_and_shutoff():
    expected = load('expected.json')['schedule_expectations']
    categories = {str(c['id']): c for c in load('catalog.json')['categories']}
    assert expected['native_enforcement_verified'] is False
    for ident in expected['lunch_category_ids']:
        hours = categories[ident]['hours']
        assert set(hours) == set(expected['declared_days'])
        for day, intervals in hours.items():
            assert len(intervals) == 1
            row = intervals[0]
            assert row['dayOfWeek'] == day
            assert row['openTime'] == expected['open_time']
            assert row['closeTime'] == expected['close_time']
            assert row['dayShutOff'] is False
            assert row['isOpen24Hours'] is False
            assert row['openDateTime'].startswith(expected['placeholder_date'])
    hours = categories[expected['all_day_example_id']]['hours']
    assert [[r['openTime'], r['closeTime']] for r in hours['Monday']] == expected['monday_split_intervals']
    assert hours['Sunday'][0]['dayShutOff'] is True
    assert hours['Sunday'][0]['isOpen24Hours'] is False
    # Missing weekend entries in lunch hours are retained, not fabricated as
    # observed absence. Midnight shutoff does not mean 24-hour availability.


@pytest.mark.parametrize('index', range(3))
def test_option_expectations_match_recorded_native_dialogs(index):
    expected = load('expected.json')['option_cases'][index]
    native = load('native-dialogs.json')['cases'][index]
    soup = BeautifulSoup((FIXTURES / expected['fixture']).read_text(), 'html.parser')
    form = soup.select_one('form#item-form')
    assert form['data-url'] == native['item_route'] == expected['item_route']
    assert Decimal(form['data-base-price']) * 100 == expected['base_price_cents']
    assert Decimal(native['form']['data-base-price']) * 100 == expected['base_price_cents']
    assert expected['source_native_pair_verified'] is (True if index < 2 else None)
    groups = form.select('.item-option-multiselect')
    assert len(groups) == len(native['groups']) == len(expected['groups'])
    for node, observed, oracle in zip(groups, native['groups'], expected['groups'], strict=True):
        assert node['id'] == observed['id'] == oracle['group_id']
        assert node['data-name'] == observed['name'] == oracle['name']
        assert int(node['data-min']) == observed['minimum'] == oracle['minimum']
        assert int(node['data-max']) == observed['maximum'] == oracle['maximum']
        assert oracle['role'] == ('upsell' if observed['recommendation_by_heading'] else 'modifier')
        inputs = node.select('input.item-option-multiselect-checkbox')
        assert len(inputs) == len(observed['choices']) == len(oracle['choices'])
        for choice, native_choice, expected_choice in zip(inputs, observed['choices'], oracle['choices'], strict=True):
            assert choice['id'] == native_choice['id'] == expected_choice['choice_id']
            assert choice['data-parent-id'] == node['id']
            assert ' '.join(choice.parent.get_text(' ', strip=True).split()) == native_choice['label'] == expected_choice['label']
            assert Decimal(choice['data-price']) * 100 == expected_choice['price_cents']
            assert native_choice['checked'] is expected_choice['initially_selected'] is False
            assert {k: native_choice[k] for k in expected_choice['source_flags']} == expected_choice['source_flags']


def test_required_single_choice_is_a_checkbox_group_and_zero_price_is_not_default():
    expected = load('expected.json')['option_cases'][1]
    soup = BeautifulSoup((FIXTURES / expected['fixture']).read_text(), 'html.parser')
    group = expected['groups'][0]
    assert group['minimum'] == group['maximum'] == 1
    assert {i['type'] for i in soup.select('input.item-option-multiselect-checkbox')} == {'checkbox'}
    assert [c['price_cents'] for c in group['choices']] == [0, 200, 400, 450]
    assert not any(c['initially_selected'] for c in group['choices'])
    assert all(c['source_flags']['default'] == '0' for c in group['choices'])


@pytest.mark.parametrize('value', [None, True, 1, 1.0, '', '0', '01', '-1', 'item-card-title-292'])
def test_rejects_non_native_ids(value):
    with pytest.raises(contract.MenufyContractError, match='invalid_id'):
        contract.stable_id(value)


def test_default_capabilities_and_custom_domain_url_normalization():
    assert contract.require_supported()['order_mode'] == 'pickup'
    assert contract.canonical_url('https://WWW.OrderTheSushiBarTaylor.com:443/?ref=google#menu') == 'https://www.orderthesushibartaylor.com/'
    assert contract.canonical_url('https://another-restaurant.menufy.com') == 'https://another-restaurant.menufy.com/'
    assert contract.canonical_url('https://www.newhunansouthgatemi.com/order') == 'https://www.newhunansouthgatemi.com/'
    assert contract.canonical_url('https://orderthesushibartaylor.com/') != contract.canonical_url('https://www.orderthesushibartaylor.com/')


@pytest.mark.parametrize('url', [
    'http://www.orderthesushibartaylor.com/', 'https://api.menufy.com/',
    'https://www.menufy.com/', 'https://menufy.com/', 'https://127.0.0.1/',
    'https://user:password@www.orderthesushibartaylor.com/',
    'https://www.orderthesushibartaylor.com:9443/',
    'https://www.orderthesushibartaylor.com/WebsiteItem/12284175/1142495',
    'https://www.orderthesushibartaylor.com/another-route',
    ' https://www.orderthesushibartaylor.com/', None,
])
def test_rejects_unsupported_url_shapes(url):
    with pytest.raises(contract.MenufyContractError, match='unsupported_restaurant_url'):
        contract.canonical_url(url)


@pytest.mark.parametrize('kwargs,code', [
    ({'order_mode': 'delivery'}, 'unsupported_order_mode'),
    ({'order_mode': 'both'}, 'unsupported_order_mode'),
    ({'order_mode': 'dine_in'}, 'unsupported_order_mode'),
    ({'order_mode': None}, 'unsupported_order_mode'),
    ({'source_schema': 'unknown'}, 'unsupported_source_schema'),
    ({'schema_version': True}, 'unsupported_capture_schema'),
    ({'schema_version': '1'}, 'unsupported_capture_schema'),
    ({'schema_version': 2}, 'unsupported_capture_schema'),
])
def test_unsupported_modes_and_schemas_reject(kwargs, code):
    with pytest.raises(contract.MenufyContractError, match=code):
        contract.require_supported(**kwargs)


def test_identity_cannot_change_with_same_name_or_url():
    identity = load('expected.json')['identity']
    with pytest.raises(contract.MenufyContractError, match='identity_mismatch'):
        contract.validate_identity(identity, identity['source_url'], expected_location_id='52987')
    with pytest.raises(contract.MenufyContractError, match='identity_mismatch'):
        contract.validate_identity(identity, 'https://another-restaurant.menufy.com/')


def test_scheduled_and_asap_descriptors_are_not_fulfillment_proof():
    case = cases()
    assert contract.validate_context(case['context']) == case['context']
    assert verify(case) == case['context']
    context = copy.deepcopy(case['context'])
    context['schedule'] = {'kind': 'asap'}
    assert contract.validate_context(context) == context
    with pytest.raises(contract.MenufyContractError, match='unverified_fulfillment'):
        contract.verify_fulfillment(case['context'], load('observed-fulfillment.json'), case['after'], **case['request_window'])


@pytest.mark.parametrize('schedule', [
    {'kind': 'unknown'}, {'kind': 'scheduled'},
    {'kind': 'scheduled', 'requested_for': '2026-11-16T11:30:00'},
    {'kind': 'scheduled', 'requested_for': '2026-11-16T11:30:00-04:00'},
    {'kind': 'scheduled', 'requested_for': '2026-11-14T11:30:00-05:00'},
    {'kind': 'asap', 'requested_for': None}, None,
])
def test_rejects_unsupported_or_ambiguous_schedules(schedule):
    context = cases()['context']
    context['schedule'] = schedule
    with pytest.raises(contract.MenufyContractError):
        contract.validate_context(context)


@pytest.mark.parametrize('field,value', [('timezone', 'bad/zone'), ('capture_date', '2026-11-1'),
                                        ('menu_key', 'all_dayparts'), ('order_mode', 'delivery')])
def test_invalid_context_scope_rejects(field, value):
    context = cases()['context']
    context[field] = value
    with pytest.raises(contract.MenufyContractError):
        contract.validate_context(context)


@pytest.mark.parametrize('field,value', [('confirmed', False), ('committed', False),
                                        ('dine_in', True), ('dine_in', None),
                                        ('native_order_type', 'Delivery'), ('selected_mode', 'delivery'),
                                        ('observed_at', '2026-11-15T20:00:15')])
def test_fulfillment_requires_committed_non_dine_in_pickup(field, value):
    case = cases()
    case['after'][field] = value
    with pytest.raises(contract.MenufyContractError, match='unverified_fulfillment'):
        verify(case)


def test_context_changes_unbracketed_reads_and_elapsed_schedules_reject():
    case = cases()
    case['after']['context']['schedule']['requested_for'] = '2026-11-16T12:00:00-05:00'
    with pytest.raises(contract.MenufyContractError, match='unverified_fulfillment'):
        verify(case)
    case = cases()
    case['request_window']['request_finished_at'] = '2026-11-15T20:01:00+00:00'
    with pytest.raises(contract.MenufyContractError, match='fulfillment_context_changed'):
        verify(case)
    case = cases()
    case['request_window']['request_finished_at'] = '2026-11-15T19:00:00+00:00'
    with pytest.raises(contract.MenufyContractError, match='fulfillment_context_changed'):
        verify(case)
    case = cases()
    for context in (case['context'], case['before']['context'], case['after']['context']):
        context['schedule']['requested_for'] = '2026-11-15T14:00:00-05:00'
    with pytest.raises(contract.MenufyContractError, match='fulfillment_context_changed'):
        verify(case)


def test_task_is_pair_scoped_and_ignores_session_and_unrelated_memberships():
    item, section, context = task_inputs()
    task = contract.detail_task(item, section, context)
    item.update(profile='new-profile', proxy='new-route', run_id='new-run')
    item['section_ids'].append('1123837')
    assert contract.detail_task(item, section, context) == task
    other = load('expected.json')['sections'][1]
    second = contract.detail_task(item, other, context)
    assert second['key'] != task['key']
    assert second['item_route'] == '/WebsiteItem/12284175/1123837'
    assert task['item_route'] == '/WebsiteItem/12284175/1142495'
    contract.require_task_coverage(task, location_id='52986', item_id='12284175', section_id='1142495', item_route=task['item_route'])


@pytest.mark.parametrize('change', ['price', 'name', 'description', 'upgrades', 'availability', 'quantity', 'hours', 'schedule', 'date'])
def test_task_changes_when_price_rules_or_context_change(change):
    item, section, context = task_inputs()
    old = contract.detail_task(item, section, context)
    if change == 'price': item['price_cents'] += 1
    elif change == 'name': item['name'] += ' Large'
    elif change == 'description': item['description'] += ' New preparation.'
    elif change == 'upgrades': item['has_upgrades'] = not item['has_upgrades']
    elif change == 'availability': item['source_availability']['isItemCategoryOpen'] = True
    elif change == 'quantity': item['quantity_available'] = 0
    elif change == 'hours': section['declared_hours']['Monday'][0]['closeTime'] = '2:00 PM'
    elif change == 'schedule': context['schedule'] = {'kind': 'asap'}
    elif change == 'date': context['capture_date'] = '2026-11-16'
    assert contract.detail_task(item, section, context)['key'] != old['key']


@pytest.mark.parametrize('field,value', [('price_cents', True), ('price_cents', -1), ('price_cents', 7.5),
                                        ('section_ids', ['0']), ('section_ids', ['1142495', '1142495']),
                                        ('description', None), ('quantity_available', True)])
def test_invalid_normalized_items_cannot_become_tasks(field, value):
    item, section, context = task_inputs()
    item[field] = value
    with pytest.raises(contract.MenufyContractError):
        contract.detail_task(item, section, context)


@pytest.mark.parametrize('field,value', [('location_id', '52987'), ('item_id', '12284176'),
                                        ('section_id', '1123837'), ('section_id', '0'),
                                        ('item_route', '/WebsiteItem/12284175/0')])
def test_wrong_restaurant_item_or_enclosing_category_cannot_satisfy_task(field, value):
    task = contract.detail_task(*task_inputs())
    fields = {k: task[k] for k in ('location_id', 'item_id', 'section_id', 'item_route')}
    fields[field] = value
    with pytest.raises(contract.MenufyContractError):
        contract.require_task_coverage(task, **fields)


def test_sample_batch_completion_is_not_menu_or_restaurant_completion():
    progress = contract.completion_summary(['a', 'b'], ['a'], ['a', 'old-task'], inventory_validated=True)
    assert progress['batch_complete'] is True
    assert progress['pending_tasks'] == 1
    assert progress['menu_complete'] is progress['restaurant_complete'] is progress['complete'] is False
    done = contract.completion_summary(['a', 'b'], ['b'], ['a', 'b'], inventory_validated=True)
    assert done['complete'] is done['menu_complete'] is True
    assert done['restaurant_complete'] is False


def test_empty_unvalidated_and_fully_deferred_batches_cannot_succeed():
    empty = contract.completion_summary([], [], ['old'], inventory_validated=True)
    unverified = contract.completion_summary(['a'], ['a'], ['a'], inventory_validated=False)
    deferred = contract.completion_summary(['a'], ['gone'], [], inventory_validated=True)
    for progress in (empty, unverified, deferred):
        assert progress['batch_complete'] is progress['menu_complete'] is progress['restaurant_complete'] is False
    assert deferred['deferred_tasks'] == 1


def test_success_for_previous_context_or_card_version_does_not_complete_current_task():
    item, section, context = task_inputs()
    old = contract.detail_task(item, section, context)['key']
    item['price_cents'] += 100
    current = contract.detail_task(item, section, context)['key']
    progress = contract.completion_summary([current], [current], [old], inventory_validated=True)
    assert progress['successful_tasks'] == 0
    assert progress['pending_tasks'] == 1
    assert progress['complete'] is False


@pytest.mark.parametrize('args,kwargs', [
    ((['a', 'a'], ['a'], ['a']), {'inventory_validated': True}),
    ((['a'], ['a'], ['a'], ['b']), {'inventory_validated': True}),
    ((['a'], ['a'], ['a']), {'inventory_validated': 1}),
])
def test_bad_completion_inputs_reject(args, kwargs):
    with pytest.raises(contract.MenufyContractError):
        contract.completion_summary(*args, **kwargs)
