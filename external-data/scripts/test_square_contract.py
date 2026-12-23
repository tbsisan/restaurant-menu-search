"""Offline contract/fixture checks. No browser, API requests or live captures."""
from copy import deepcopy
from decimal import Decimal
import hashlib
import json
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup
import pytest

from menu_capture_storage import read_artifact
import square_contract as c

FIXTURES = Path(__file__).parent / 'fixtures/square-v1'


def load(name):
    return json.loads((FIXTURES / name).read_text())


def cases():
    return load('contract-cases.json')


def verify(case):
    return c.verify_fulfillment(case['context'], case['before'], case['after'], **case['request_window'])


def query(url, **changes):
    parts = urlsplit(url)
    values = parse_qs(parts.query)
    values.update(changes)
    return urlunsplit(parts._replace(query=urlencode(values, doseq=True)))


def test_all_portable_fixture_hashes_and_scope_labels():
    manifest = load('provenance.json')
    assert manifest['fulfillment_verified_capture'] is False
    assert len(manifest['fixtures']) == 32
    for row in manifest['fixtures']:
        raw = read_artifact(row, root=FIXTURES)
        assert len(raw) == row['bytes']
        assert hashlib.sha256(raw).hexdigest() == row['sha256']
    assert cases()['fixture_kind'] == 'synthetic_contract_examples_not_live_observations'
    assert load('expected.json')['fixture_kind'] == 'research_expectations_not_verified_captures'
    assert not load('expected.json')['coverage_limits']['bracketed_capture_receipt_available']


@pytest.mark.parametrize('key', ['motzs', 'kgs', 'casa'])
def test_identity_matches_pruned_saved_bootstrap_and_location(key):
    expected = load('expected.json')['identities'][key]
    source = next(x for x in load('identity-sources.json')['cases'] if x['key'] == key)
    bootstrap = source['bootstrap']
    location = next(x for x in source['locations'] if x['id'] == expected['location_id'])
    assert str(bootstrap['siteData']['user']['id']) == expected['owner_id'] == location['owner_id']
    assert bootstrap['siteData']['site']['properties']['classicSiteID'] == expected['storefront_site_id']
    assert bootstrap['storeInfo']['merchant_id'] == expected['merchant_id']
    assert bootstrap['storeInfo']['currency'] == 'USD'
    assert location['site_id'] == expected['catalog_site_id']
    address = location['address']['data']
    assert [address[k] for k in ('street', 'city', 'region_code', 'postal_code')] == [
        expected[k] for k in ('street_address', 'city', 'state', 'postal_code')]
    assert c.validate_identity(expected, expected['source_url'], expected_identity=expected) == expected


def test_casa_has_different_storefront_and_catalog_sites_and_verified_location_alias():
    expected = load('expected.json')
    identity = expected['identities']['casa']
    assert identity['storefront_site_id'] == '660854665694175665'
    assert identity['catalog_site_id'] == '814758135130727793'
    url = identity['source_url'] + '?location=11ea67cecd175b76ae500cc47a2ae330'
    aliases = expected['casa']['location_aliases']
    with pytest.raises(c.SquareContractError, match='unresolved_location_alias'):
        c.validate_identity(identity, url)
    assert c.validate_identity(identity, url, location_aliases=aliases) == identity
    location = next(x for x in load('identity-sources.json')['cases'] if x['key'] == 'casa')['locations'][0]
    assert aliases[location['weebly_id']] == location['square_id'] == location['id']
    with pytest.raises(c.SquareContractError):
        c.validate_identity(identity, url, location_aliases={location['weebly_id']: 'OTHERLOCATION'})


@pytest.mark.parametrize('field', c.IDENTITY_KEYS)
def test_known_target_identity_cannot_silently_change(field):
    identity = load('expected.json')['identities']['motzs']
    expected = deepcopy(identity)
    identity[field] = 'https://wrong.square.site/' if field == 'source_url' else '12345'
    with pytest.raises(c.SquareContractError, match='identity_mismatch'):
        c.validate_identity(identity, expected['source_url'], expected_identity=expected)


@pytest.mark.parametrize('url', [
    'http://shop.square.site/', 'https://user:pass@shop.square.site/', 'https://127.0.0.1/',
    'https://square.site/', 'https://cdn5.editmysite.com/', 'https://shop.square.site:444/',
    'https://shop.square.site/product/thing/123', 'https://shop.square.site/ unexpected', '', None,
])
def test_unsupported_storefront_urls_reject(url):
    with pytest.raises(c.SquareContractError):
        c.canonical_url(url)


def test_entry_urls_and_custom_domains_normalize_without_proving_provider_or_pickup():
    assert c.canonical_url('https://SHOP.square.site/s/order/?fulfillment=DELIVERY#menu') == 'https://shop.square.site/'
    assert c.canonical_url('https://order.restaurant.example/s/order') == 'https://order.restaurant.example/'
    assert load('observed-fulfillment.json')['confirmed'] is False
    case = cases()
    with pytest.raises(c.SquareContractError, match='unverified_fulfillment'):
        c.verify_fulfillment(case['context'], load('observed-fulfillment.json'), case['after'], **case['request_window'])


@pytest.mark.parametrize('kwargs', [
    {'order_mode': 'delivery'}, {'order_mode': 'shipping'}, {'order_mode': 'both'},
    {'order_mode': None}, {'source_schema': 'square-developer-catalog'},
    {'source_schema': 'new-square-layout'}, {'schema_version': True},
    {'schema_version': 2}, {'schema_version': '1'}, {'currency': 'CAD'},
])
def test_unsupported_modes_currencies_and_schemas_reject(kwargs):
    with pytest.raises(c.SquareContractError):
        c.require_supported(**kwargs)


def test_scheduled_and_asap_contract_cases_need_explicit_native_and_api_proof():
    case = cases()
    assert c.validate_context(case['context']) == case['context']
    assert verify(case) == case['context']
    assert verify(case['asap']) == case['asap']['context']
    assert load('expected.json')['coverage_limits']['native_asap_verified'] is False


@pytest.mark.parametrize('schedule', [
    None, {'kind': 'unknown'}, {'kind': 'scheduled'}, {'kind': 'asap', 'requested_for': None},
    {'kind': 'scheduled', 'requested_for': '2026-11-16T11:15:00'},
    {'kind': 'scheduled', 'requested_for': '2026-11-16T11:15:00-04:00'},
    {'kind': 'scheduled', 'requested_for': '2026-11-14T11:15:00-05:00'},
    {'kind': 'scheduled', 'requested_for': '2026-11-16T11:15:00.5-05:00'},
])
def test_ambiguous_or_invalid_schedules_reject(schedule):
    context = cases()['context']
    context['schedule'] = schedule
    with pytest.raises(c.SquareContractError):
        c.validate_context(context)


@pytest.mark.parametrize('field,value', [
    ('timezone', 'bad/zone'), ('capture_date', '2026-11-1'), ('menu_key', 'all_dayparts'),
    ('currency', 'EUR'), ('owner_id', True), ('storefront_site_id', 'cms-uuid'),
])
def test_invalid_contexts_reject(field, value):
    context = cases()['context']
    context[field] = value
    with pytest.raises(c.SquareContractError):
        c.validate_context(context)


@pytest.mark.parametrize('field,value', [
    ('confirmed', False), ('basis', 'modal_closed'), ('basis', 'api_only'),
    ('selected_mode', 'delivery'), ('selected_mode', 'shipping'), ('location_id', 'OTHER'),
    ('schedule_kind', 'asap'), ('observed_at', '2026-11-15T20:00:00'),
    ('effective_ready_at', True), ('effective_ready_at', 1794846600),
])
def test_context_observations_cannot_change_or_use_unverified_inference(field, value):
    case = cases()
    case['after'][field] = value
    with pytest.raises(c.SquareContractError):
        verify(case)


def test_unbracketed_reads_reversed_windows_elapsed_times_and_asap_drift_reject():
    for start, finish in [('2026-11-16T01:39:59+00:00', '2026-11-16T01:40:02+00:00'),
                          ('2026-11-16T01:40:02+00:00', '2026-11-16T01:40:01+00:00'),
                          ('2026-11-16T01:40:01+00:00', '2026-11-16T01:40:04+00:00')]:
        case = cases()
        case['request_window'] = {'request_started_at': start, 'request_finished_at': finish}
        with pytest.raises(c.SquareContractError, match='fulfillment_context_changed'):
            verify(case)
    case = cases()['asap']
    case['after']['effective_ready_at'] += 60
    with pytest.raises(c.SquareContractError, match='fulfillment_context_changed'):
        verify(case)
    case = cases()
    case['before']['observed_at'] = '2026-11-16T16:15:01+00:00'
    case['after']['observed_at'] = '2026-11-16T16:15:04+00:00'
    case['request_window'] = {'request_started_at': '2026-11-16T16:15:02+00:00',
                              'request_finished_at': '2026-11-16T16:15:03+00:00'}
    with pytest.raises(c.SquareContractError):
        verify(case)


def test_bulk_keys_are_order_independent_but_bind_all_identity_time_and_page_parameters():
    case = cases()
    task = case['tasks'][2]
    assert task == c.bulk_task(task['context'], task['kind'], effective_ready_at=task['effective_ready_at'],
                               product_ids=list(reversed(task['product_ids'])))
    assert 'proxy' not in task and 'run_id' not in task and 'profile' not in task
    page = case['tasks'][0]
    assert c.bulk_task(page['context'], page['kind'], effective_ready_at=page['effective_ready_at'], page=2, per_page=200)['key'] != page['key']
    for field in c.IDENTITY_KEYS:
        context = deepcopy(page['context'])
        context[field] = 'https://other.square.site/' if field == 'source_url' else '12345'
        changed = c.bulk_task(context, page['kind'], effective_ready_at=page['effective_ready_at'], page=1, per_page=200)
        assert changed['key'] != page['key']


@pytest.mark.parametrize('kind,kwargs', [
    ('item_detail', {}), ('catalog_page', {'page': True, 'per_page': 200}),
    ('catalog_page', {'page': 1, 'per_page': 0}), ('availability_batch', {'product_ids': []}),
    ('availability_batch', {'product_ids': ['SAME', 'SAME']}), ('categories', {'page': 1}),
])
def test_unsupported_or_empty_work_units_reject(kind, kwargs):
    with pytest.raises(c.SquareContractError):
        c.bulk_task(cases()['context'], kind, effective_ready_at=1794845700, **kwargs)


@pytest.mark.parametrize('index', range(3))
def test_synthetic_bulk_receipt_descriptors_are_structurally_valid(index):
    case = cases()
    assert c.validate_receipt_descriptor(case['receipts'][index], case['tasks'][index]) == case['receipts'][index]


@pytest.mark.parametrize('index,changes', [
    (0, {'fulfillments[]': ['delivery']}), (0, {'fulfillments[]': ['pickup', 'delivery']}),
    (0, {'include': ['images,options,modifiers,categories']}), (0, {'page': ['2']}),
    (0, {'fulfillment': ['delivery']}), (1, {'ready_at': ['1794859500']}),
    (1, {'product_counts_fulfillments[]': ['delivery']}), (2, {'ids[]': ['OTHER']}),
])
def test_pickup_context_must_match_actual_api_queries(index, changes):
    case = cases()
    receipt = case['receipts'][index]
    receipt['request_url'] = query(receipt['request_url'], **changes)
    with pytest.raises(c.SquareContractError, match='request_context_mismatch'):
        c.validate_receipt_descriptor(receipt, case['tasks'][index])


def test_request_uses_storefront_site_and_keeps_the_different_catalog_site_in_identity():
    case = cases()
    context = case['context']
    identity = load('expected.json')['identities']['casa']
    context.update({k: identity[k] for k in c.IDENTITY_KEYS})
    task = c.bulk_task(context, 'catalog_page', effective_ready_at=1794845700, page=1, per_page=200)
    url = case['receipts'][0]['request_url'].replace('/users/155300637/sites/343170172626858332/',
        '/users/131259657/sites/660854665694175665/').replace('/LJKY3TFS7ZK9G/', '/DASY1MB5Z9YVH/')
    assert c.validate_request(task, url) == url
    with pytest.raises(c.SquareContractError):
        c.validate_request(task, url.replace('660854665694175665', '814758135130727793'))


@pytest.mark.parametrize('mutation', ['product', 'sku', 'group', 'option', 'relations', 'site', 'page',
                                    'availability', 'schema', 'body', 'failed', 'time', 'task'])
def test_incomplete_or_mismatched_bulk_descriptors_reject(mutation):
    case = cases()
    index = 2 if mutation == 'availability' else 0
    receipt, task = case['receipts'][index], case['tasks'][index]
    if mutation == 'product': receipt['coverage']['products'].pop()
    elif mutation == 'sku': receipt['coverage']['products'][0]['sku_ids'] = []
    elif mutation == 'group': receipt['coverage']['products'][0]['modifier_group_ids'] = ['A', 'A']
    elif mutation == 'option': receipt['coverage']['products'][0].pop('option_ids')
    elif mutation == 'relations': receipt['coverage']['products'][0]['complete_relations'].remove('skus')
    elif mutation == 'site': receipt['coverage']['products'][0]['catalog_site_id'] = '12345'
    elif mutation == 'page': receipt['coverage']['pagination']['total_pages'] = 2
    elif mutation == 'availability': receipt['coverage']['product_ids'].pop()
    elif mutation == 'schema': receipt['source_schema'] = 'unknown'
    elif mutation == 'body': receipt['body']['sha256'] = 'bad'
    elif mutation == 'failed': receipt['status'] = 500
    elif mutation == 'time': receipt['request_finished_at'] = '2026-11-16T01:39:00+00:00'
    elif mutation == 'task': receipt['task_key'] = 'wrong'
    with pytest.raises(c.SquareContractError):
        c.validate_receipt_descriptor(receipt, task)


def test_descriptor_validation_is_not_artifact_authentication():
    case = cases()
    receipt = case['receipts'][0]
    receipt['body']['sha256'] = '0' * 64
    c.validate_receipt_descriptor(receipt, case['tasks'][0])
    with pytest.raises(ValueError, match='Artifact hash mismatch'):
        read_artifact(receipt['body'], root=FIXTURES)


def progress(case, selected=None, successful=None, **kwargs):
    keys = [t['key'] for t in case['tasks']]
    return c.completion_summary(case['tasks'], keys if selected is None else selected,
        keys if successful is None else successful, inventory_validated=True, relations_validated=True,
        **{'context_verified': True, 'latest_attempt_valid': True, **kwargs})


def test_batch_completion_is_distinct_from_menu_and_restaurant_coverage():
    case = cases()
    key = case['tasks'][0]['key']
    partial = progress(case, [key], [key])
    assert partial['batch_complete'] and not partial['complete'] and partial['pending_units'] == 2
    done = progress(case)
    assert done['menu_complete'] and done['complete'] and not done['restaurant_complete']
    assert not progress(case, [])['batch_complete']
    # Historical successes outside the current task set never increase progress.
    assert progress(case, successful=[key, 'old-success'])['successful_units'] == 1


@pytest.mark.parametrize('flag', ['inventory_validated', 'relations_validated', 'context_verified', 'latest_attempt_valid'])
def test_completion_requires_current_validated_evidence(flag):
    case = cases()
    options = dict(inventory_validated=True, relations_validated=True, context_verified=True, latest_attempt_valid=True)
    options[flag] = False
    keys = [t['key'] for t in case['tasks']]
    result = c.completion_summary(case['tasks'], keys, keys, **options)
    assert result['complete'] is result['restaurant_complete'] is False
    if flag == 'context_verified':
        assert result['successful_units'] == 0 and not result['batch_complete']
    if flag == 'latest_attempt_valid':
        assert result['successful_units'] == 3 and not result['batch_complete']


def test_interruption_keeps_validated_progress_but_cannot_publish_an_old_success():
    case = cases()
    key = case['tasks'][0]['key']
    result = progress(case, successful=[key], latest_attempt_valid=False)
    assert result['successful_units'] == 1 and result['pending_units'] == 2
    assert not result['batch_complete'] and not result['complete']


def test_empty_catalog_only_duplicate_or_mixed_context_plans_cannot_complete():
    case = cases()
    assert not c.completion_summary([], [], [], inventory_validated=True, relations_validated=True,
        context_verified=True, latest_attempt_valid=True)['complete']
    case['tasks'] = case['tasks'][:1]
    assert not progress(case)['complete']
    case['tasks'] *= 2
    with pytest.raises(c.SquareContractError):
        progress(case)
    case = cases()
    context = deepcopy(case['context'])
    context['capture_date'] = '2026-11-16'
    case['tasks'][1] = c.bulk_task(context, 'categories', effective_ready_at=1794845700)
    with pytest.raises(c.SquareContractError, match='mixed_capture_contexts'):
        progress(case)


def test_motzs_native_prices_defaults_paid_choice_and_hours_are_preserved():
    expected = load('expected.json')['motzs']
    source = load(expected['catalog_fixture'])
    products = {x['id']: x for x in source['data']}
    native = load('../square-probe-v1/native-menu.json')
    assert len(products) == source['meta']['pagination']['total'] == expected['products'] == 15
    assert sum(len(p['skus']['data']) for p in products.values()) == expected['skus']
    for row in native:
        p = products[row['item_id']]
        assert p['name'] == row['name']
        assert p['price']['low_subunits'] == row['price_cents']
    for case in expected['native_cases']:
        p = products[case['item_id']]
        assert p['skus']['data'][0]['price']['current_subunits'] == case['price_cents']
        for group in case['groups']:
            g = next(g for g in p['modifiers']['data'] if g['id'] == group['id'])
            assert (g['min_selected'], g['max_selected']) == (group['minimum_source'], group['maximum_source'])
            assert [x['id'] for x in g['choices'] if x['selected_by_default']] == group['default_choice_ids']
    burger = products['C75ZN4TNSJMCWO2SDVHRPTIJ']
    bacon = next(x for g in burger['modifiers']['data'] for x in g['choices'] if x['id'] == expected['bacon_choice_id'])
    assert Decimal(str(bacon['price'])) * 100 == expected['bacon_additive_price_cents']
    preview = load('../square-probe-v1/cheeseburger-bacon-preview.json')
    assert len(preview['selected']) == 2 and 'Add to order\n$4.10' in preview['dialog']
    root = load('../square-probe-v1/categories.json')['data'][0]
    section = next(s for s in root['children'] if s['id'] == expected['inheritance_category_id'])
    availability = section['availability']['pickup']
    assert availability['hours']['MON'] == []
    assert availability['root_hours']['MON'] == [{'open': '11:15:00', 'close': '18:30:00'}]
    assert expected['unresolved_cheeseburger_category_id'] in burger['categoryIds']
    unfiltered = load('../square-probe-v1/unfiltered-summary.json')
    assert len(unfiltered['all_ids']) == unfiltered['source_total'] == expected['unfiltered_products']
    assert sorted(x['name'] for x in unfiltered['extra_products']) == sorted(expected['additional_unfiltered_items'])


def test_casa_variant_ids_and_absolute_price_match_native_despite_empty_option_definitions():
    expected = load('expected.json')['casa']
    index = load(expected['index_fixture'])
    assert len(index['data']) == expected['products']
    assert sum(len(p['sku_ids']) for p in index['data']) == expected['skus']
    assert sum(len(p['sku_ids']) > 1 for p in index['data']) == expected['products_with_multiple_skus']
    selected = load(expected['selected_products_fixture'])
    assert len(selected['data']) == expected['portable_full_product_records'] == 4
    sides = next(p for p in selected['data'] if p['id'] == expected['sides_item_id'])
    assert len(sides['skus']['data']) == expected['sides_sku_count'] == 14
    assert sides['options']['data'] == []
    native = load('../square-dayparts-probe-v1/casa-sides-steak-preview.json')
    assert {x['id']: x['name'] for x in sides['skus']['data']} == {x['value']: x['text'] for x in native['selects'][0]['choices']}
    steak = next(x for x in sides['skus']['data'] if x['id'] == expected['selected_sku_id'])
    assert native['selects'][0]['value'] == steak['id']
    assert steak['price']['current_subunits'] == expected['selected_sku_absolute_price_cents'] == 1195
    assert 'Add to order\n$11.95' in native['text']


def test_category_schedules_and_requested_time_availability_do_not_become_actual_observations():
    expected = load('expected.json')['casa']
    assert not load('expected.json')['coverage_limits']['actual_time_daypart_transition_observed']
    shrimp = 'H44KFCTB2M3KFA663H6IKDM7'
    for i, context in enumerate(expected['category_dayparts']):
        responses = load(context['fixture'])
        categories = {x['id']: x for x in responses[0]['body']['data']}
        items = {x['square_item_id']: x['availability']['pickup'] for x in responses[1]['body']['data']}
        for r in responses:
            assert int(parse_qs(urlsplit(r['url']).query)['ready_at'][0]) == context['ready_at']
        assert {ident: categories[ident]['availability']['pickup']['should_display_now'] for ident in context['category_display']} == context['category_display']
        assert {ident: items[ident]['available'] for ident in context['item_available']} == context['item_available']
        assert items[shrimp]['available'] is (i != 0)
        assert categories[expected['breakfast_category_id']]['availability']['pickup']['is_custom_times'] is False
        if i < 2:
            label = 'casa-monday-0820' if i == 0 else 'casa-monday-noon'
            card = load('../square-dayparts-probe-v1/' + label + '-shrimp-card.json')
            assert ('Available later' in BeautifulSoup(card['html'], 'html.parser').get_text()) is (i == 0)
        else:
            assert context['native_comparison'] is False
