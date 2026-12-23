"""Offline Slice contract/fixture checks; no scraper or live browser required."""
import copy
from collections import Counter
from decimal import Decimal
import json
from pathlib import Path

from bs4 import BeautifulSoup
import pytest

from menu_capture_storage import read_artifact
import slice_contract as contract

FIXTURES = Path(__file__).parent / 'fixtures/slice-core-v3'


def load(name):
    return json.loads((FIXTURES / name).read_text())


def context():
    return load('contract-cases.json')['context']


def product():
    return load('expected.json')['products'][0]


def state():
    html = BeautifulSoup((FIXTURES / 'catalog-document.html').read_text(), 'html.parser')
    assignment = html.find('script', id='state').get_text()
    return json.JSONDecoder().raw_decode(assignment.split('window.__SLICE_REDUX_STATE__=', 1)[1].lstrip())[0]


def test_fixture_package_is_portable_and_hash_verified():
    provenance = load('provenance.json')
    assert provenance['fulfillment_verified'] is False
    assert len(provenance['fixtures']) == 11
    for row in provenance['fixtures']:
        assert read_artifact({'path': row['fixture'], 'sha256': row['sha256']}, root=FIXTURES)
    assert all(len(row['sha256']) == 64 for row in provenance['sources'])
    html = BeautifulSoup((FIXTURES / 'catalog-document.html').read_text(), 'html.parser')
    assert not html.select('script[src],iframe')
    env = [s.get_text() for s in html.find_all('script') if 'window.env =' in s.get_text()]
    assert env == ['window.env = {"ENABLE_MENU_V2":"false"};']


def test_three_independent_catalog_representations_agree_with_recorded_counts():
    expected = load('expected.json')
    saved = state()
    slug = expected['identity']['web_slug']
    categories = saved['menus']['menuStates'][slug]['categories']
    rendered = load('rendered-catalog.json')['categories']
    ld = load('catalog-jsonld.json')['hasMenu']['hasMenuSection']
    assert len(categories) == len(rendered) == len(ld) == expected['catalog']['displayed_categories']
    normalized = {str(c['id']): c for c in categories}
    jsonld = {c['name']: c['hasMenuItem'] for c in ld}
    count = variants = 0
    for category in rendered:
        current = normalized[category['section_id']]
        assert current['name'] == category['name']
        current_items = {str(i['id']): i for i in current['items']}
        # Slice reorders displayed cards; membership is stable, order need not be.
        assert set(current_items) == {i['item_id'] for i in category['items']}
        assert len(current_items) == len(category['items'])
        for dom in category['items']:
            item = current_items[dom['item_id']]
            assert dom['name'] == item['name']
            assert dom['description'] == ' '.join(item.get('description', '').split())
            assert dom['price_cents'] == item['price']
            count += 1
            variants += len(item['variants'])
        assert Counter((i['name'], i['description'], i['price_cents']) for i in category['items']) == Counter(
            (i['name'], ' '.join(i.get('description', '').split()), int(Decimal(i['offers']['price']) * 100))
            for i in jsonld[category['name']])
    assert count == expected['catalog']['products'] == 176
    assert variants == expected['catalog']['variants'] == 328
    raw = saved['menus']['menus'][slug]['value']['categories']
    hidden = [c for c in raw if not c['isDisplayed']]
    assert len(raw) == 19 and len(hidden) == 1
    assert str(hidden[0]['groupedProducts'][0]['id']) == expected['catalog']['loyalty_product_id']
    assert hidden[0]['groupedProducts'][0]['isLoyaltyReward'] is True
    assert load('rendered-catalog.json')['card_instances_including_house_favorites'] - count == 2


def test_sample_product_oracles_keep_size_prices_and_distinct_same_name_products():
    saved = state()
    categories = saved['menus']['menuStates'][context()['web_slug']]['categories']
    items = {str(i['id']): i for c in categories for i in c['items']}
    for expected in load('expected.json')['products']:
        actual = items[expected['item_id']]
        assert actual['name'] == expected['name']
        assert actual.get('description', '') == expected['description']
        assert actual['price'] == expected['price_cents']
        assert [(str(v['id']), v['name'], v['price']) for v in actual['variants']] == [
            (v['variant_id'], v['name'], v['price_cents']) for v in expected['variants']]
    assert items['1000310047']['name'] == items['1000312464']['name'] == 'Cheese Pizza'
    assert items['1000310047']['price'] != items['1000312464']['price']


def test_native_choice_oracles_match_saved_api_across_four_size_states():
    expected = load('expected.json')
    payloads = [load(row['fixture']) for row in expected['option_cases']]
    for api, counts in zip(payloads, expected['option_cases'], strict=True):
        assert len(api['productTypes']) == counts['variants']
        assert len(api['relationships']['addons']) == counts['groups']
        assert len(api['relationships']['selections']) == counts['choices']
        assert sum(len(s['prices']) for s in api['relationships']['selections']) == counts['price_records']
    checked = 0
    for native in load('native-dialogs.json')['cases']:
        api = next(p for p in payloads if any(str(v['id']) == native['variant_id'] for v in p['productTypes']))
        variant = next(v for v in api['productTypes'] if str(v['id']) == native['variant_id'])
        assert str(variant['productId']) == native['product_id']
        assert int(Decimal(native['selected_size'].rsplit('$', 1)[1]) * 100) == variant['price']
        groups = {g['id']: g for g in api['relationships']['addons']}
        choices = {s['id']: s for s in api['relationships']['selections']}
        api_rows = []
        for group_id in variant['addonIds']:
            for selection_id in groups[group_id]['selectionIds']:
                selection = choices[selection_id]
                price = next((p for p in selection['prices'] if p.get('kind') == 4), selection['prices'][0])
                api_rows.append((' '.join(selection['name'].split()), price['price']))
        assert api_rows == [(row['name'], row['price_cents']) for row in native['options']]
        checked += len(api_rows)
    assert checked == expected['native_comparison_count'] == 74


def test_selection_rules_default_and_placement_are_preserved_without_invented_coverage():
    groups = {str(g['id']): g for name in ['cheese-options.json', 'wings-options.json']
              for g in load(name)['relationships']['addons']}
    assert groups['630602']['required'] is True and groups['630602']['limit'] == 6
    assert 'required' not in groups['630606'] and 'limit' not in groups['630606']
    assert groups['630606']['kind'] == 2
    assert groups['630933']['required'] is True and groups['630933']['limit'] == 1
    native = load('native-dialogs.json')
    wings = next(c for c in native['cases'] if c['label'] == 'wings-dialog')
    assert next(o for o in wings['options'] if o['name'] == 'Plain')['selected'] is True
    assert all(s in native['placement_dialog_text'] for s in ['Left Half', 'Right Half', 'Whole'])
    assert native['placement_totals_verified'] is False
    assert load('missing-api-key.json')['type'] == 'INVALID_API_KEY'


def test_default_request_is_pickup_and_all_synthetic_unsupported_requests_reject():
    assert contract.require_supported()['order_mode'] == 'pickup'
    for case in load('unsupported-cases.json')['cases']:
        with pytest.raises(contract.SliceContractError, match='unsupported_'):
            contract.require_supported(**case)


@pytest.mark.parametrize('version', [True, False, 1.0, '1', None, 0, 2])
def test_schema_version_is_an_exact_supported_integer(version):
    with pytest.raises(contract.SliceContractError, match='unsupported_capture_schema'):
        contract.require_supported(schema_version=version)


@pytest.mark.parametrize('mode', ['delivery', 'both', '', None, 'takeout', True])
def test_unimplemented_modes_do_not_fall_back_to_pickup(mode):
    with pytest.raises(contract.SliceContractError, match='unsupported_order_mode'):
        contract.require_supported(order_mode=mode)


def test_identity_uses_shop_id_and_canonical_route_not_item_query_or_name():
    identity = load('expected.json')['identity']
    original = identity['source_url'].replace('https://', 'https://www.') + '?view_product=1000310047&utm_source=google#menu'
    assert contract.canonical_url(original) == identity['source_url']
    assert contract.validate_identity(identity, original, expected_shop_id='42848') == identity
    changed = {**identity, 'shop_id': '1234'}
    with pytest.raises(contract.SliceContractError, match='identity_mismatch'):
        contract.validate_identity(changed, original, expected_shop_id='42848')


@pytest.mark.parametrize('url', [
    'http://slicelife.com/restaurants/mi/southgate/48195/andy-s-pizza-subs-southgate/menu',
    'https://evil.example/restaurants/mi/southgate/48195/andy-s-pizza-subs-southgate/menu',
    'https://slicelife.com.evil.example/restaurants/mi/southgate/48195/andy-s-pizza-subs-southgate/menu',
    'https://user:password@slicelife.com/restaurants/mi/southgate/48195/andy-s-pizza-subs-southgate/menu',
    'https://slicelife.com:9377/restaurants/mi/southgate/48195/andy-s-pizza-subs-southgate/menu',
    'https://slicelife.com/restaurants/mi/southgate/48195/../menu',
    'https://slice\nlife.com/restaurants/mi/southgate/48195/andy-s-pizza-subs-southgate/menu',
    'https://slicelife.com/pizza-delivery/mi-southgate', None,
])
def test_unverified_url_shapes_reject(url):
    with pytest.raises(contract.SliceContractError, match='unsupported_restaurant_url'):
        contract.canonical_url(url)


def test_synthetic_pickup_observations_are_labeled_and_real_probe_is_rejected():
    cases = load('contract-cases.json')
    assert cases['fixture_kind'].startswith('synthetic_')
    assert contract.verify_fulfillment(cases['context'], cases['before'], cases['after']) == cases['context']
    probe = load('probe-fulfillment.json')
    assert probe['options']['confirmed']['forDelivery'] is True
    assert probe['options']['confirmed']['initialState'] is True
    with pytest.raises(contract.SliceContractError, match='unverified_fulfillment'):
        contract.verify_fulfillment(cases['context'], probe, probe)


@pytest.mark.parametrize('damage', [
    {'confirmed': False}, {'confirmed': 1}, {'initial_state': True}, {'selected_mode': 'delivery'},
    {'observed_at': '2026-11-13T19:00:00'}, {'observed_at': '2026-11-14T19:00:00+00:00'},
    {'observed_at': '2026-11-13T18:59:00+00:00'}, {'context': {}},
])
def test_changed_uncommitted_naive_and_reversed_context_observations_reject(damage):
    cases = load('contract-cases.json')
    with pytest.raises(contract.SliceContractError):
        contract.verify_fulfillment(cases['context'], cases['before'], {**cases['after'], **damage})


@pytest.mark.parametrize('changes', [
    {'order_mode': 'delivery'}, {'source_schema': 'slice-menu-v2'}, {'shop_id': True},
    {'schedule': {'kind': 'scheduled', 'scheduled_for': '2026-11-14T19:00:00Z'}},
    {'menu_key': 'all-menus'}, {'timezone': 'not/a/timezone'}, {'capture_date': '2026-11-31'},
    {'profile_id': 'must-not-affect-work-identity'},
])
def test_unsupported_or_ambiguous_contexts_are_not_task_keys(changes):
    with pytest.raises(contract.SliceContractError):
        contract.context_key({**context(), **changes})


def test_task_is_whole_product_and_stable_across_ordering_and_run_metadata():
    original = product()
    first = contract.detail_task(original, context())
    changed = copy.deepcopy(original)
    changed['variants'].reverse()
    changed['run_id'] = 'another-run'
    changed['profile_id'] = 'another-profile'
    changed['proxy_id'] = 'another-route'
    assert contract.detail_task(changed, context()) == first
    assert first['product_id'] == '1000310047' and len(first['variant_ids']) == 4
    assert len(first['key']) > 64


@pytest.mark.parametrize('change', ['price', 'variant_price', 'variant_added', 'description', 'availability', 'date'])
def test_changed_product_or_context_invalidates_task_identity(change):
    original = product()
    current = copy.deepcopy(original)
    scope = context()
    if change == 'price': current['price_cents'] += 1
    if change == 'variant_price': current['variants'][0]['price_cents'] += 1
    if change == 'variant_added': current['variants'].append({**current['variants'][0], 'variant_id': '999999'})
    if change == 'description': current['description'] += ' changed'
    if change == 'availability': current['variants'][0]['stock_status'] = 'out_of_stock'
    if change == 'date': scope['capture_date'] = '2026-11-14'
    assert contract.detail_task(current, scope)['key'] != contract.detail_task(original, context())['key']


@pytest.mark.parametrize('damage', ['no_variants', 'duplicate', 'bool_price', 'float_price', 'missing_stock'])
def test_ambiguous_products_cannot_be_queued(damage):
    value = product()
    if damage == 'no_variants': value['variants'] = []
    if damage == 'duplicate': value['variants'].append(copy.deepcopy(value['variants'][0]))
    if damage == 'bool_price': value['price_cents'] = True
    if damage == 'float_price': value['variants'][0]['price_cents'] = 8.00
    if damage == 'missing_stock': value['variants'][0].pop('stock_status')
    with pytest.raises(contract.SliceContractError): contract.detail_task(value, context())


@pytest.mark.parametrize('damage', ['missing_size', 'extra_size', 'duplicate_size', 'wrong_product', 'wrong_shop'])
def test_partial_or_mislinked_size_responses_cannot_satisfy_a_task(damage):
    task = contract.detail_task(product(), context())
    api = load('cheese-options.json')
    params = {'shop_id': str(api['shopId']), 'product_id': str(api['productTypes'][0]['productId']),
              'variant_ids': [str(v['id']) for v in api['productTypes']]}
    contract.require_task_coverage(task, **params)
    if damage == 'missing_size': params['variant_ids'].pop()
    if damage == 'extra_size': params['variant_ids'].append('999999')
    if damage == 'duplicate_size': params['variant_ids'].append(params['variant_ids'][0])
    if damage == 'wrong_product': params['product_id'] = '1000312464'
    if damage == 'wrong_shop': params['shop_id'] = '1234'
    with pytest.raises(contract.SliceContractError): contract.require_task_coverage(task, **params)


def test_batch_menu_and_restaurant_completeness_are_distinct():
    partial = contract.completion_summary(['a', 'b'], ['a'], ['a'], inventory_validated=True)
    assert partial['batch_complete'] and not partial['menu_complete'] and not partial['complete']
    full = contract.completion_summary(['a', 'b'], ['b'], ['a', 'b'], inventory_validated=True)
    assert full['menu_complete'] and full['complete'] and not full['restaurant_complete']
    unverified = contract.completion_summary(['a', 'b'], ['b'], ['a', 'b'], inventory_validated=False)
    assert not unverified['complete'] and not unverified['batch_complete']
    assert unverified['scope'] == 'active_menu'


def test_empty_and_fully_disappeared_batches_are_not_complete():
    for inventory, selection, successes in [([], [], []), (['b'], [], []), (['b'], ['a'], [])]:
        result = contract.completion_summary(inventory, selection, successes, inventory_validated=True)
        assert not result['complete'] and not result['batch_complete']
    result = contract.completion_summary(['b'], ['a'], ['a'], inventory_validated=True)
    assert result['deferred_products'] == 1 and result['successful_products'] == 0


@pytest.mark.parametrize('inputs', [
    (['a', 'a'], ['a'], ['a'], []), (['a'], ['a'], ['a'], ['other']),
    (['a'], ['a'], [True], []),
])
def test_invalid_progress_facts_cannot_claim_completion(inputs):
    with pytest.raises(contract.SliceContractError):
        contract.completion_summary(*inputs, inventory_validated=True)
