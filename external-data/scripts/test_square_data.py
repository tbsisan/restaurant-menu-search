"""Saved source/native comparisons and failure tests; strictly offline."""
from copy import deepcopy
from datetime import datetime
from functools import lru_cache
import gzip
import hashlib
import json
from pathlib import Path

import pytest

import square_contract as contract
import square_data as data

FIXTURES = Path(__file__).parent / 'fixtures'


@lru_cache(maxsize=None)
def _read(name):
    path = FIXTURES / name
    raw = gzip.decompress(path.read_bytes()) if path.suffix == '.gz' else path.read_bytes()
    return json.loads(raw)


def load(name):
    return deepcopy(_read(name))


def inputs(name='motzs', time='mon-lunch'):
    identity = load('square-v1/expected.json')['identities'][name]
    context = load('square-v1/contract-cases.json')['context']
    context.update({k: identity[k] for k in contract.IDENTITY_KEYS})
    if name == 'motzs':
        products = load('square-probe-v1/pickup-catalog-with-options.json')
        categories = load('square-probe-v1/categories.json')
        locations = load('square-probe-v1/locations.json')
    elif name == 'kgs':
        products = load('square-data-v1/kgs-products.json.gz')
        categories = load('square-data-v1/kgs-categories.json.gz')
        locations = load('square-data-v1/kgs-store-locations.json.gz')
        context.update(timezone='America/Detroit', schedule={'kind': 'scheduled', 'requested_for': '2026-11-16T12:00:00-05:00'})
    else:
        products = load('square-data-v1/casa-products.json.gz')
        responses = load('square-dayparts-probe-v1/' + time + '-api-context.json')
        categories = responses[0]['body']
        locations = load('square-data-v1/casa-store-locations.json.gz')
        requested = {'mon-lunch': '2026-11-16T12:05:00-08:00', 'mon-breakfast': '2026-11-16T08:20:00-08:00',
                     'sat-lunch': '2026-11-21T12:05:00-08:00'}[time]
        context.update(timezone='America/Los_Angeles', schedule={'kind': 'scheduled', 'requested_for': requested})
    ready = int(datetime.fromisoformat(context['schedule']['requested_for']).timestamp())
    return identity, context, ready, products, categories, locations


def parse(name='motzs', time='mon-lunch'):
    identity, context, ready, products, category_source, locations = inputs(name, time)
    categories = data.parse_categories(category_source, context, effective_ready_at=ready)
    page = data.parse_products(products, identity, categories)
    location = data.parse_location_settings(locations, identity)
    batches = []
    if name == 'motzs':
        raw = load('square-probe-v1/item-availabilities.json')
    elif name == 'casa':
        raw = load('square-dayparts-probe-v1/' + time + '-api-context.json')[1]['body']
    else:
        raw = None
    if raw:
        batches.append(data.parse_item_availability(raw, context, effective_ready_at=ready,
                       product_ids=[x['square_item_id'] for x in raw['data']]))
    return data.assemble_catalog([page], identity, categories, availability_batches=batches, location_settings=location)


def test_preserved_compressed_responses_are_complete_and_hash_verified():
    manifest = load('square-data-v1/provenance.json')
    assert len(manifest['fixtures']) == 5
    for row in manifest['fixtures']:
        raw = (FIXTURES / 'square-data-v1' / row['path']).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == row['sha256'] and len(raw) == row['bytes']
        expanded = gzip.decompress(raw)
        assert hashlib.sha256(expanded).hexdigest() == row['expanded_sha256'] == row['source_sha256']
        assert len(expanded) == row['expanded_bytes']
    expected = manifest['expectations']
    raw = (FIXTURES / 'square-data-v1' / expected['path']).read_bytes()
    assert hashlib.sha256(raw).hexdigest() == expected['sha256'] and len(raw) == expected['bytes']


@pytest.mark.parametrize('name,products,variants,groups', [('motzs', 15, 15, 7), ('kgs', 71, 116, 49), ('casa', 133, 196, 196)])
def test_all_three_saved_catalogs_parse_without_claiming_verified_capture(name, products, variants, groups):
    output = parse(name)
    assert load('square-data-v1/expected.json')['catalogs'][name] == {
        'products': products, 'variants': variants, 'modifier_groups': groups}
    assert output['platform'] == 'square' and output['schema_version'] == 1
    assert output['inventory']['products'] == products
    assert output['inventory']['variants'] == variants
    assert sum(len(x['option_groups']) for x in output['result']) == groups
    assert output['inventory']['source_pagination_complete'] is True
    assert output['inventory']['inventory_validated'] is False
    assert output['order_mode_verified'] is output['complete'] is False and output['order_mode'] is None
    assert not any(output['completion'].values())
    if name == 'kgs':
        assert all(x['contextual_availability'] is None for x in output['result'])
    if name == 'casa':
        assert output['inventory']['parsed_details_complete'] is False
        assert output['inventory']['availability_complete'] is False
    if name == 'motzs':
        assert output['inventory']['parsed_details_complete'] is output['inventory']['availability_complete'] is True


def test_all_motzs_native_names_prices_categories_and_descriptions_match():
    output = parse()
    products = {p['item_id']: p for p in output['result']}
    for native in load('square-probe-v1/native-menu.json'):
        p = products[native['item_id']]
        assert (p['name'], p['price_cents']) == (native['name'], native['price_cents'])
        assert native['category'] in [s['name'] for s in p['sections']]
        assert p['price_basis'] == 'minimum_absolute_variant_price'
        assert p['variants'][0]['price_basis'] == 'absolute_item_price'
    assert '<p>' not in products['4DJAI2KXXQ7OSTX5CZOLORE2']['description']
    assert '<p>' in products['4DJAI2KXXQ7OSTX5CZOLORE2']['source_description']
    assert products['JEJPSDPNJKZ2QNIYGAJFEMPC']['option_capture_status'] == 'confirmed_optionless'


def test_native_modifier_defaults_and_paid_preview_use_additive_cents_and_keep_zero_sentinel():
    products = {p['item_id']: p for p in parse()['result']}
    burger = products['C75ZN4TNSJMCWO2SDVHRPTIJ']
    group = burger['option_groups'][0]
    assert group['min_choices'] == 1 and group['max_choices'] is None
    assert group['source_rules']['max_selected'] == 0
    assert group['maximum_semantics'] == 'source_zero_sentinel_unresolved'
    choices = {c['platform_choice_id']: c for c in group['choices']}
    native = load('square-probe-v1/cheeseburger-dialog.json')
    assert {c['platform_choice_id'] for c in group['choices'] if c['selected_by_default']} == {x['value'] for x in native['inputs'] if x['checked']}
    preview = load('square-probe-v1/cheeseburger-bacon-preview.json')
    assert burger['price_cents'] + sum(choices[key]['price_cents'] for key in preview['selected']) == 410
    assert all(c['price_basis'] == 'additive_charge' for c in choices.values())
    onion = products['KYS6Z36PHGPL5QROXGKU6367']['option_groups'][0]
    assert onion['min_choices'] == onion['max_choices'] == 1
    native = load('square-probe-v1/onion-rings-dialog.json')
    assert {c['platform_choice_id'] for c in onion['choices'] if c['selected_by_default']} == {x['value'] for x in native['inputs'] if x['checked']}


def test_casa_legacy_category_aliases_resolve_without_merging_unrelated_categories():
    output = parse('casa')
    products = {p['item_id']: p for p in output['result']}
    coffee = products['7XHP57GH7UYOIPHTLQ4V6GTP']
    assert '15' in coffee['source_category_ids'] and '15' not in coffee['section_ids']
    assert coffee['section_ids'] == ['5PUCUKSUQSZAOFNC6SQVJU2O']
    assert len(coffee['unresolved_category_ids']) > 0
    sides = products['W4GZUBPZTTHVAKFEMG2RFCB4']
    assert {'725XMAYP7XXFPWVQFVQ65STS', 'KZRL4PY2RRXRQCP63RYDAOLK'} <= set(sides['section_ids'])
    assert len(sides['variants']) == 14 and sides['variant_options'] == []
    native = load('square-dayparts-probe-v1/casa-sides-steak-preview.json')
    assert {v['variant_id']: v['name'] for v in sides['variants']} == {c['value']: c['text'] for c in native['selects'][0]['choices']}
    assert next(v['price_cents'] for v in sides['variants'] if v['variant_id'] == native['selects'][0]['value']) == 1195
    orphan = products['BNQJQ63HCTFCNVTVD6VSH3MQ']
    assert orphan['section_ids'] == [] and orphan['unresolved_category_ids']
    assert orphan['source_primary_category'] is None and orphan['source_category_references'] == []
    # The presence of a DESSERTS section cannot repair an ID relationship absent
    # from the source. Keep the returned product without inventing membership.
    section = next(s for s in output['sections'] if s['section_id'] == 'S2ATF6PAASY6V2F2GU2TTBQ3')
    assert section['source_preferred_item_ids'][0] == '680'
    first = next(p['item_id'] for p in products.values() if p['source_product_id'] == '680')
    assert section['preferred_item_ids'][0] == section['item_ids'][0] == first


def test_real_variant_option_definitions_link_by_ids_and_missing_links_remain_partial():
    products = {p['item_id']: p for p in parse('casa')['result']}
    brigadeiro = products['BNQJQ63HCTFCNVTVD6VSH3MQ']
    assert [v['name'] for v in brigadeiro['variants']] == ['Unit', 'Box of 5']
    assert len(brigadeiro['variant_options']) == 1
    assert all(v['option_choices'][0]['option_id'] == brigadeiro['variant_options'][0]['option_id'] for v in brigadeiro['variants'])
    fruit = products['MTEBK5IZWTKH22NV32YN6NPY']
    assert [v['name'] for v in fruit['variants']] == ['12oz.', 'Small', '16oz.', 'Large']
    assert fruit['variant_options'][0]['choice_order'] == ['12oz.', '16oz.']
    assert all(v['option_choices'] == [] and v['unresolved_option_ids'] for v in fruit['variants'] if v['name'] in ('Small', 'Large'))
    assert all(v['option_choices'] and not v['unresolved_option_ids'] for v in fruit['variants'] if v['name'] in ('12oz.', '16oz.'))
    assert fruit['option_capture_status'] == 'partial' and not fruit['options_captured']
    expected = load('square-data-v1/expected.json')['casa_unresolved_option_case']
    assert sorted(v['variant_id'] for v in fruit['variants'] if v['unresolved_option_ids']) == sorted(expected['unlinked_variant_ids'])


@pytest.mark.parametrize('time,available,saturday', [('mon-breakfast', False, False), ('mon-lunch', True, False), ('sat-lunch', True, True)])
def test_requested_dayparts_keep_declared_hours_availability_and_native_visibility_separate(time, available, saturday):
    output = parse('casa', time)
    product = next(x for x in output['result'] if x['item_id'] == 'H44KFCTB2M3KFA663H6IKDM7')
    a = product['contextual_availability']
    assert a['available'] is available and a['effective_ready_at'] == output['effective_ready_at']
    assert product['rendered_visibility'] == 'unknown'
    sections = {s['section_id']: s for s in output['sections']}
    assert sections['725XMAYP7XXFPWVQFVQ65STS']['contextual_availability']['should_display_now'] is saturday
    lunch = sections['KZRL4PY2RRXRQCP63RYDAOLK']
    assert lunch['declared_hours']['direct']['MON'] == [{'open': '11:20:00', 'close': '17:00:00'}]
    assert lunch['declared_hours']['direct']['SAT'] == []
    breakfast = sections['UAWLZZZONWPLDJZSV3TU3RHG']
    assert breakfast['declared_hours']['effective'] is None
    assert breakfast['declared_hours']['is_custom_times'] is False


def test_inherited_hours_location_hours_and_zero_untracked_inventory_are_not_guessed():
    output = parse()
    section = next(s for s in output['sections'] if s['section_id'] == 'BEQAPB6WPTJQDYT3ZC3S6S2Z')
    assert section['declared_hours']['basis'] == 'root'
    assert section['declared_hours']['direct']['MON'] == []
    assert section['declared_hours']['effective']['MON'][0]['open'] == '11:15:00'
    assert output['location_settings']['declared_hours']['pickup']['MON'][0]['open'] == '11:00:00'
    for p in output['result']:
        for v in p['variants']:
            if v['source_availability']['inventory'] == 0 and not v['source_availability']['inventory_tracking_enabled']:
                assert v['stock_status'] == 'available'
    assert any(p['unresolved_category_ids'] for p in output['result'])
    assert any(w['code'] == 'category_references_outside_returned_tree' for w in output['warnings'])


def test_hidden_categories_items_modifiers_choices_and_unavailable_prices_survive():
    identity, context, ready, products, cats, _ = inputs()
    cats['data'][0]['published'] = False
    products['data'][0]['visibility'] = 'hidden'
    products['data'][0]['modifiers']['data'][0]['hidden_from_customer'] = True
    products['data'][0]['modifiers']['data'][0]['choices'][0]['hidden'] = True
    categories = data.parse_categories(cats, context, effective_ready_at=ready)
    page = data.parse_products(products, identity, categories)
    output = data.assemble_catalog([page], identity, categories)
    assert output['sections'] == [] and len(output['hidden_sections']) == 6
    assert len(output['result']) == 15 and output['result'][0]['source_visibility'] == 'hidden'
    assert output['result'][0]['option_groups'][0]['hidden']
    assert output['result'][0]['option_groups'][0]['choices'][0]['hidden']
    assert all(p['contextual_availability'] is None for p in output['result'])


@pytest.mark.parametrize('value', [b'\xff', '{', '{"data":[],"data":[]}', '{"data":[{"x":1,"x":2}]}',
                                   '{"data":NaN}', '{"data":Infinity}', '{"data":1e309}',
                                   {'data': float('nan')}, None, [], {}, {'data': None}])
def test_malformed_or_wrong_response_shapes_fail(value):
    identity, context, ready, _, cats, _ = inputs()
    categories = data.parse_categories(cats, context, effective_ready_at=ready)
    with pytest.raises(data.SquareDataError):
        data.parse_products(value, identity, categories)


@pytest.mark.parametrize('amount', [True, -1, 1.001, '1.00', None, float('inf')])
def test_bad_or_unsupported_charge_precision_is_never_rounded_or_coerced(amount):
    with pytest.raises(data.SquareDataError):
        data.cents(amount)


@pytest.mark.parametrize('mutation', ['merchant', 'owner', 'site', 'native_id', 'sku_parent', 'sku_legacy_parent',
    'sku_price_units', 'sku_price_bool', 'range', 'duplicate_sku', 'missing_skus', 'missing_modifiers',
    'conditional_product', 'conditional_sku', 'nested_group', 'quantity_group', 'group_parent', 'choice_parent',
    'negative_choice_price', 'max_rule', 'optionless_null', 'preorder', 'buyer_price', 'measurement'])
def test_broken_links_missing_relations_and_unsupported_behaviors_fail(mutation):
    identity, context, ready, products, cats, _ = inputs()
    p = products['data'][0]
    sku = p['skus']['data'][0]
    group = p['modifiers']['data'][0]
    if mutation == 'merchant': p['merchant_id'] = 'OTHER'
    elif mutation == 'owner': p['owner_id'] = '123'
    elif mutation == 'site': p['site_id'] = '123'
    elif mutation == 'native_id': p['square_id'] = 'OTHER'
    elif mutation == 'sku_parent': sku['product_square_id'] = 'OTHER'
    elif mutation == 'sku_legacy_parent': sku['site_product_id'] = 'OTHER'
    elif mutation == 'sku_price_units': sku['price']['current_subunits'] += 1
    elif mutation == 'sku_price_bool': sku['price']['current_subunits'] = True
    elif mutation == 'range': p['price']['high_subunits'] += 100; p['price']['high'] += 1
    elif mutation == 'duplicate_sku': p['skus']['data'].append(deepcopy(sku))
    elif mutation == 'missing_skus': p['skus']['data'] = []
    elif mutation == 'missing_modifiers': p.pop('modifiers')
    elif mutation == 'conditional_product': p['conditional_groups'] = []
    elif mutation == 'conditional_sku': sku['conditional_groups'] = []
    elif mutation == 'nested_group': group['children'] = []
    elif mutation == 'quantity_group': group['allow_quantities'] = True
    elif mutation == 'group_parent': group['site_product_id'] = 'OTHER'
    elif mutation == 'choice_parent': group['choices'][0]['site_modifier_set_id'] = 'OTHER'
    elif mutation == 'negative_choice_price': group['choices'][0]['price'] = -1
    elif mutation == 'max_rule': group['min_selected'] = 2; group['max_selected'] = 1
    elif mutation == 'optionless_null': p['options'] = None
    elif mutation == 'preorder': p['preordering']['pickup'] = True
    elif mutation == 'buyer_price': sku['has_buyer_controlled_price'] = True
    elif mutation == 'measurement': p['has_multiple_measurement_units'] = True
    categories = data.parse_categories(cats, context, effective_ready_at=ready)
    with pytest.raises(data.SquareDataError):
        data.parse_products(products, identity, categories)


def test_incomplete_nested_relation_pagination_cannot_look_complete():
    identity, context, ready, products, cats, _ = inputs()
    products['data'][0]['skus']['meta'] = {'pagination': {'total': 2, 'count': 1, 'per_page': 1, 'current_page': 1, 'total_pages': 2}}
    categories = data.parse_categories(cats, context, effective_ready_at=ready)
    with pytest.raises(data.SquareDataError, match='incomplete_relation'):
        data.parse_products(products, identity, categories)


@pytest.mark.parametrize('mutation', ['count', 'total', 'pages', 'page', 'bool', 'empty', 'duplicate_product'])
def test_top_level_pagination_cannot_hide_truncation_or_duplicates(mutation):
    identity, context, ready, products, cats, _ = inputs()
    page = products['meta']['pagination']
    if mutation == 'count': page['count'] -= 1
    elif mutation == 'total': page['total'] += 1
    elif mutation == 'pages': page['total_pages'] += 1
    elif mutation == 'page': page['current_page'] += 1
    elif mutation == 'bool': page['count'] = True
    elif mutation == 'empty': products['data'] = []; page.update(total=0, count=0)
    elif mutation == 'duplicate_product': products['data'][0] = deepcopy(products['data'][1])
    categories = data.parse_categories(cats, context, effective_ready_at=ready)
    with pytest.raises(data.SquareDataError):
        data.parse_products(products, identity, categories)


@pytest.mark.parametrize('mutation', ['parent', 'root', 'depth', 'duplicate', 'alias', 'hours', 'clock', 'availability'])
def test_bad_category_hierarchy_aliases_or_schedules_fail(mutation):
    _, context, ready, _, cats, _ = inputs()
    row = cats['data'][0]['children'][0]
    if mutation == 'parent': row['parent'] = 'OTHER'
    elif mutation == 'root': row['root_parent_category_id'] = 'OTHER'
    elif mutation == 'depth': row['depth'] = 0
    elif mutation == 'duplicate': cats['data'][0]['children'].append(deepcopy(row))
    elif mutation == 'alias': row['site_category_id'] = cats['data'][0]['id']
    elif mutation == 'hours': row['availability']['pickup']['root_hours'].pop('MON')
    elif mutation == 'clock': row['availability']['pickup']['root_hours']['MON'][0]['open'] = '25:00:00'
    elif mutation == 'availability': row['availability']['pickup']['should_display_now'] = 'true'
    with pytest.raises(data.SquareDataError):
        data.parse_categories(cats, context, effective_ready_at=ready)


@pytest.mark.parametrize('mutation', ['missing', 'duplicate', 'extra', 'flag', 'reason'])
def test_availability_requires_exact_ids_and_explicit_source_flags(mutation):
    _, context, ready, _, _, _ = inputs()
    raw = load('square-probe-v1/item-availabilities.json')
    ids = [x['square_item_id'] for x in raw['data']]
    if mutation == 'missing': raw['data'].pop()
    elif mutation == 'duplicate': raw['data'].append(deepcopy(raw['data'][0]))
    elif mutation == 'extra': raw['data'][0]['square_item_id'] = 'OTHER'
    elif mutation == 'flag': raw['data'][0]['availability']['pickup']['available'] = 1
    elif mutation == 'reason': raw['data'][0]['availability']['pickup']['reasons'] = [None]
    with pytest.raises(data.SquareDataError):
        data.parse_item_availability(raw, context, effective_ready_at=ready, product_ids=ids)


def test_synthetic_multi_page_layout_can_resume_partially_without_false_completion():
    identity, context, ready, raw, cats, _ = inputs()
    categories = data.parse_categories(cats, context, effective_ready_at=ready)
    pages = []
    for i, start in enumerate(range(0, 15, 7), 1):
        chunk = deepcopy(raw)
        chunk['data'] = raw['data'][start:start + 7]
        chunk['meta']['pagination'].update(current_page=i, per_page=7, total_pages=3, count=len(chunk['data']))
        pages.append(data.parse_products(chunk, identity, categories))
    partial = data.assemble_catalog([pages[0], pages[2]], identity, categories)
    assert len(partial['result']) == 8 and not partial['inventory']['source_pagination_complete']
    complete = data.assemble_catalog(pages, identity, categories)
    assert len(complete['result']) == 15 and complete['inventory']['source_pagination_complete']
    assert not complete['complete']
    with pytest.raises(data.SquareDataError, match='mixed_or_duplicate_pages'):
        data.assemble_catalog([pages[0], pages[0]], identity, categories)
    corrupt = deepcopy(pages[1]); corrupt['pagination']['total'] = 16
    with pytest.raises(data.SquareDataError, match='mixed_or_duplicate_pages'):
        data.assemble_catalog([pages[0], corrupt], identity, categories)


def test_inputs_are_not_mutated_and_cross_context_availability_cannot_be_attached():
    identity, context, ready, products, cats, locations = inputs()
    before = deepcopy((identity, context, products, cats, locations))
    categories = data.parse_categories(cats, context, effective_ready_at=ready)
    page = data.parse_products(products, identity, categories)
    data.parse_location_settings(locations, identity)
    data.assemble_catalog([page], identity, categories)
    assert (identity, context, products, cats, locations) == before
    raw = load('square-probe-v1/item-availabilities.json')
    other = deepcopy(context); other['schedule']['requested_for'] = '2026-11-16T12:15:00-05:00'
    batch = data.parse_item_availability(raw, other, effective_ready_at=ready + 3600,
                                        product_ids=[r['square_item_id'] for r in raw['data']])
    with pytest.raises(data.SquareDataError, match='mixed_capture_contexts'):
        data.assemble_catalog([page], identity, categories, availability_batches=[batch])


@pytest.mark.parametrize('mutation', ['location', 'site', 'address', 'zone', 'hours', 'business', 'flag', 'settings'])
def test_location_settings_do_not_accept_a_different_restaurant_or_fabricate_missing_hours(mutation):
    identity, _, _, _, _, raw = inputs()
    row = raw['data'][0]
    if mutation == 'location': row['id'] = 'OTHER'
    elif mutation == 'site': row['site_id'] = '123'
    elif mutation == 'address': row['address']['data']['street'] = 'Wrong street'
    elif mutation == 'zone': row['pickup_timezone'] = 'Invalid/Zone'
    elif mutation == 'hours': row['pickup_hours'] = {}
    elif mutation == 'business': row['square_business_hours'] = 'not json'
    elif mutation == 'flag': row['pickup_enabled'] = 'true'
    elif mutation == 'settings': row['pickup_settings'] = None
    with pytest.raises(data.SquareDataError):
        data.parse_location_settings(raw, identity)


@pytest.mark.parametrize('mutation', ['membership', 'primary', 'category_name', 'sku_option', 'option_parent', 'quantity_price'])
def test_relationship_errors_are_rejected_without_name_based_repair(mutation):
    identity, context, ready, products, cats, _ = inputs('casa')
    item_id = ('7XHP57GH7UYOIPHTLQ4V6GTP' if mutation in ('membership', 'primary', 'category_name')
               else 'BNQJQ63HCTFCNVTVD6VSH3MQ')
    p = next(p for p in products['data'] if p['id'] == item_id)
    if mutation == 'membership': p['categories']['data'][0]['site_category_id'] = 'OTHER'
    elif mutation == 'primary': p['category']['data']['id'] = 'OTHER'
    elif mutation == 'category_name': p['categories']['data'][0]['name'] = 'Wrong category'
    elif mutation == 'sku_option': p['skus']['data'][0]['option_choices']['data'][0]['option_set_square_id'] = 'OTHER'
    elif mutation == 'option_parent': p['skus']['data'][0]['option_choices']['data'][0]['option_set_id'] = 'OTHER'
    elif mutation == 'quantity_price': p['skus']['data'][0]['price']['quantity_breaks'] = []
    categories = data.parse_categories(cats, context, effective_ready_at=ready)
    with pytest.raises(data.SquareDataError):
        data.parse_products(products, identity, categories)


def test_one_sku_cannot_belong_to_two_products_even_with_matching_parent_fields():
    identity, context, ready, products, cats, _ = inputs()
    duplicate_id = products['data'][0]['skus']['data'][0]['id']
    sku = products['data'][1]['skus']['data'][0]
    sku.update(id=duplicate_id, square_id=duplicate_id, site_product_sku_id=duplicate_id)
    categories = data.parse_categories(cats, context, effective_ready_at=ready)
    with pytest.raises(data.SquareDataError, match='duplicate_sku_id'):
        data.parse_products(products, identity, categories)


def test_unrelated_identity_cannot_label_an_assembled_catalog_and_batches_cannot_overlap():
    identity, context, ready, products, cats, _ = inputs()
    categories = data.parse_categories(cats, context, effective_ready_at=ready)
    page = data.parse_products(products, identity, categories)
    other = load('square-v1/expected.json')['identities']['kgs']
    with pytest.raises(data.SquareDataError, match='identity_mismatch'):
        data.assemble_catalog([page], other, categories)
    raw = load('square-probe-v1/item-availabilities.json')
    batch = data.parse_item_availability(raw, context, effective_ready_at=ready,
                                        product_ids=[r['square_item_id'] for r in raw['data']])
    with pytest.raises(data.SquareDataError, match='overlapping_or_unknown_availability'):
        data.assemble_catalog([page], identity, categories, availability_batches=[batch, batch])
