"""Real saved native oracles plus explicitly synthetic malformed-data cases."""
import copy
from decimal import Decimal
import json
from pathlib import Path

from bs4 import BeautifulSoup
import pytest

from slice_contract import SliceContractError, detail_task, require_task_coverage
from slice_data import (SliceDataError, parse_catalog, parse_options, rendered_snapshot,
                        strict_json, validate_rendered)

FIXTURES = Path(__file__).parent / 'fixtures/slice-core-v3'
HTML = (FIXTURES / 'catalog-document.html').read_text()
EXPECTED = json.loads((FIXTURES / 'expected.json').read_text())
URL = EXPECTED['identity']['source_url']
SLUG = EXPECTED['identity']['web_slug']
SCRIPT = BeautifulSoup(HTML, 'html.parser').select_one('#state').get_text()
STATE = json.JSONDecoder().raw_decode(SCRIPT.split('window.__SLICE_REDUX_STATE__=', 1)[1].lstrip())[0]


def load(name):
    return json.loads((FIXTURES / name).read_text())


def modified(change):
    """Synthetic variation of the real document, never a new observed fixture."""
    state = copy.deepcopy(STATE)
    change(state)
    return HTML.replace(SCRIPT, 'window.__SLICE_REDUX_STATE__=' + json.dumps(state) + ';')


def raw_categories(state):
    return state['menus']['menus'][SLUG]['value']['categories']


def mounted(state):
    return state['menus']['menuStates'][SLUG]['categories']


def first(state):
    return raw_categories(state)[0]['groupedProducts'][0]


@pytest.fixture(scope='module')
def catalog():
    return parse_catalog(HTML, URL, requested_url=URL, expected_shop_id='42848')


def item(catalog, key='1000310047'):
    return next(i for i in catalog['result'] if i['item_id'] == key)


def options(catalog, *, wings=False):
    payload = load('wings-options.json' if wings else 'cheese-options.json')
    return parse_options(payload, item(catalog, '1000310806' if wings else '1000310047'), '42848')


def test_catalog_matches_independent_native_inventory_and_keeps_research_unverified(catalog):
    assert catalog['restaurant'] == EXPECTED['identity']
    assert {k: catalog['inventory'][k] for k in ('products', 'variants', 'categories', 'hidden_categories', 'hidden_products')} == {
        'products': 176, 'variants': 328, 'categories': 18, 'hidden_categories': 1, 'hidden_products': 1}
    assert validate_rendered(catalog, load('rendered-catalog.json')) is catalog
    snapshot = rendered_snapshot(HTML, URL)
    assert snapshot['restaurant_name'] == "Andy's Pizza & Subs"
    assert snapshot['card_instances_including_house_favorites'] == 178
    assert [i['item_id'] for i in catalog['promotional_items']] == ['1000310169', '1000310357']
    assert catalog['complete'] is False and catalog['order_mode'] is None
    assert catalog['order_mode_verified'] is False and catalog['inventory']['restaurant_complete'] is False
    assert catalog['source_fulfillment']['current']['fulfilment']['options']['confirmed']['initialState'] is True
    assert catalog['timezone'] == 'America/New_York'
    assert catalog['validation'] == {'raw_and_normalized_agree': True, 'jsonld_agrees': True,
                                     'document_dom_agrees': True, 'fulfillment_verified': False}
    for product in catalog['result']:
        assert product['options_captured'] is False and product['option_capture_status'] == 'pending'
        assert product['currency'] == 'USD' and isinstance(product['price_cents'], int)
        assert all(v['option_groups'] is None and v['option_capture_status'] == 'pending' for v in product['variants'])


def test_hidden_loyalty_popularity_and_same_name_variants_stay_separate(catalog):
    hidden = catalog['hidden_result']
    assert len(hidden) == 1 and hidden[0]['item_id'] == '1000759367'
    assert hidden[0]['is_loyalty_reward'] is True and hidden[0]['stock_status'] == 'unknown'
    assert hidden[0]['item_id'] not in {i['item_id'] for i in catalog['result']}
    assert catalog['hidden_sections'][0]['is_displayed'] is False
    assert item(catalog)['name'] == item(catalog, '1000312464')['name'] == 'Cheese Pizza'
    assert item(catalog)['price_cents'] == 800 and item(catalog, '1000312464')['price_cents'] == 925
    assert item(catalog)['is_best_seller'] is True
    assert item(catalog, '1000310169')['is_house_favorite'] is True
    assert len({i['item_id'] for i in catalog['result']}) == 176


def test_sample_products_and_absolute_variant_prices_match_recorded_expectations(catalog):
    for expected in EXPECTED['products']:
        actual = item(catalog, expected['item_id'])
        for key in ('item_id', 'name', 'description', 'price_cents', 'stock_status', 'section_ids'):
            assert actual[key] == expected[key]
        assert [{k: v[k] for k in ('variant_id', 'name', 'price_cents', 'stock_status')} for v in actual['variants']] == expected['variants']
        assert all(v['price_basis'] == 'absolute_item_price' for v in actual['variants'])


def test_native_category_card_and_size_order_do_not_define_identity(catalog):
    snapshot = load('rendered-catalog.json')
    snapshot['categories'].reverse()
    for c in snapshot['categories']:
        c['items'].reverse()
    validate_rendered(catalog, snapshot)
    changed = modified(lambda s: mounted(s).reverse())
    assert parse_catalog(changed, URL)['inventory'] == catalog['inventory']
    payload = load('cheese-options.json')
    payload['productTypes'].reverse()
    assert parse_options(payload, item(catalog), '42848') == options(catalog)


def test_shared_product_has_one_row_and_preserves_both_category_memberships():
    state = copy.deepcopy(STATE)
    raw_categories(state)[1]['groupedProducts'].append(copy.deepcopy(first(state)))
    mounted(state)[1]['items'].append(copy.deepcopy(mounted(state)[0]['items'][0]))
    soup = BeautifulSoup(HTML.replace(SCRIPT, 'window.__SLICE_REDUX_STATE__=' + json.dumps(state) + ';'), 'html.parser')
    ld_script = next(s for s in soup.select('script[type="application/ld+json"]') if json.loads(s.get_text()).get('@type') == 'Restaurant')
    ld = json.loads(ld_script.get_text())
    ld['hasMenu']['hasMenuSection'][1]['hasMenuItem'].append(copy.deepcopy(ld['hasMenu']['hasMenuSection'][0]['hasMenuItem'][0]))
    ld_script.string = json.dumps(ld)
    second = soup.select('[data-name="menu-page-category"]')[1]
    second.select_one('[role="region"]').append(copy.deepcopy(soup.select_one('#productItem1000310047')))
    parsed = parse_catalog(str(soup), URL)
    assert len(parsed['result']) == 176
    assert item(parsed)['section_ids'] == ['1000045072', '1000045081']
    assert '1000310047' in parsed['sections'][1]['item_ids']


def test_availability_and_category_rules_survive_without_orderability_claims():
    def change(state):
        entry = mounted(state)[0]['items'][0]
        entry['isOutOfStock'] = True
        entry['outOfStockUntil'] = '2026-11-14T20:00:00+00:00'
        entry['variants'][0].pop('isOutOfStock')
        entry['variants'][0].pop('outOfStockUntil')
        raw_categories(state)[0]['availabilities'] = [{'dayOfWeek': 'Friday', 'startTime': '10:00', 'endTime': '14:00'}]
        raw_categories(state)[0]['shippingType'] = 'pickup'
    parsed = parse_catalog(modified(change), URL)
    product = item(parsed)
    assert product['stock_status'] == 'out_of_stock' and product['out_of_stock_until'].startswith('2026-11-14')
    assert product['availability_verified'] is False
    assert product['variants'][0]['stock_status'] == 'unknown'
    assert product['variants'][0]['source_availability'] == {}
    assert parsed['sections'][0]['availabilities'][0]['endTime'] == '14:00'
    assert parsed['sections'][0]['shipping_type'] == 'pickup'
    assert parsed['inventory']['daypart_rules_present'] and parsed['inventory']['category_fulfillment_rules_present']
    assert not parsed['complete'] and not parsed['order_mode_verified']


@pytest.mark.parametrize('change,code', [
    (lambda s: s['shop']['shops'][SLUG]['value']['identifiers'].update(webSlug='mi/southgate/48195/wrong-store'), 'identity_mismatch'),
    (lambda s: s['shop']['shops'][SLUG]['value']['location'].update(zipcode='48146'), 'identity_mismatch'),
    (lambda s: s['menus']['menus'][SLUG].update(status='loading'), 'catalog_not_ready'),
    (lambda s: s['menus']['menus'][SLUG]['value'].update(categories=[]), 'empty_catalog'),
    (lambda s: raw_categories(s).append(copy.deepcopy(raw_categories(s)[0])), 'duplicate_source_id'),
    (lambda s: raw_categories(s)[0]['groupedProducts'].append(copy.deepcopy(first(s))), 'duplicate_source_id'),
    (lambda s: first(s)['productTypes'].append(copy.deepcopy(first(s)['productTypes'][0])), 'duplicate_source_id'),
    (lambda s: first(s).update(productTypes=[]), 'missing_variants'),
    (lambda s: first(s).update(basePrice='8.001'), 'invalid_price'),
    (lambda s: first(s).update(basePrice='7.99'), 'base_price_mismatch'),
    (lambda s: first(s).update(quantityPrices=[]), 'unsupported_source_fields'),
    (lambda s: raw_categories(s)[0].update(isDisplayed=None), 'invalid_source_flag'),
    (lambda s: raw_categories(s)[0].update(availabilities={}), 'unsupported_category_schedule'),
    (lambda s: mounted(s).pop(), 'catalog_state_mismatch'),
    (lambda s: mounted(s)[0]['items'].pop(), 'catalog_state_mismatch'),
    (lambda s: mounted(s)[0]['items'][0].update(price=True), 'invalid_price'),
    (lambda s: mounted(s)[0]['items'][0].update(isOutOfStock='false'), 'invalid_source_flag'),
    (lambda s: mounted(s)[0]['items'][0]['variants'].pop(), 'catalog_state_mismatch'),
    (lambda s: mounted(s)[0]['items'][0]['variants'][0].update(price=8.0), 'invalid_price'),
    (lambda s: mounted(s)[0]['items'][0].update(id=999999), 'catalog_state_mismatch'),
])
def test_catalog_rejects_missing_ambiguous_mislinked_and_unknown_data(change, code):
    with pytest.raises(SliceContractError, match=code):
        parse_catalog(modified(change), URL)


@pytest.mark.parametrize('change,code', [
    (lambda h: h.replace('"ENABLE_MENU_V2":"false"', '"ENABLE_MENU_V2":"true"'), 'unsupported_source_schema'),
    (lambda h: h.replace('id="state"', 'id="missing-state"'), 'unsupported_source_schema'),
    (lambda h: h.replace('</html>', ''), 'incomplete_document'),
    (lambda h: h.replace('window.__SLICE_REDUX_STATE__=', 'execute_me();window.__SLICE_REDUX_STATE__='), 'unsupported_embedded_state'),
    (lambda h: h.replace('window.__SLICE_REDUX_STATE__=', 'window.__SLICE_REDUX_STATE__={"bad":NaN};ignored='), 'malformed_json'),
])
def test_document_and_schema_failures_never_fall_back_to_jsonld(change, code):
    with pytest.raises(SliceContractError, match=code):
        parse_catalog(change(HTML), URL)


def test_raw_known_shop_and_requested_response_identity_are_all_bound():
    with pytest.raises(SliceContractError, match='identity_mismatch'):
        parse_catalog(HTML, URL, expected_shop_id='1234')
    with pytest.raises(SliceContractError, match='identity_mismatch'):
        parse_catalog(HTML, URL, requested_url=URL.replace('andy-s-pizza-subs-southgate', 'somewhere-else'))
    soup = BeautifulSoup(HTML, 'html.parser')
    soup.select_one('link[rel="canonical"]')['href'] = URL.replace('48195', '48146')
    with pytest.raises(SliceContractError, match='identity_mismatch'): parse_catalog(str(soup), URL)
    soup = BeautifulSoup(HTML, 'html.parser')
    soup.select_one('[data-name="shop-name"]').string = 'Another restaurant'
    with pytest.raises(SliceContractError, match='rendered_identity_mismatch'): parse_catalog(str(soup), URL)


@pytest.mark.parametrize('unknown', [True, False])
def test_cards_outside_categories_must_be_known_promotional_repeats(unknown):
    soup = BeautifulSoup(HTML, 'html.parser')
    if unknown:
        soup.select_one('[data-type="featured-product-card"]')['id'] = 'productItem999999'
    else:
        soup.body.append(copy.deepcopy(soup.select_one('[data-type="menu-product-card"]')))
    with pytest.raises(SliceContractError, match='unaccounted_rendered_card'):
        parse_catalog(str(soup), URL)


@pytest.mark.parametrize('damage', ['price', 'missing', 'duplicate', 'extra', 'wrong_category', 'boolean_price'])
def test_native_inventory_is_checked_by_ids_fields_and_membership(catalog, damage):
    snapshot = load('rendered-catalog.json')
    first_category = snapshot['categories'][0]
    if damage == 'price': first_category['items'][0]['price_cents'] += 1
    if damage == 'boolean_price': first_category['items'][0]['price_cents'] = True
    if damage == 'missing': first_category['items'].pop()
    if damage == 'duplicate': first_category['items'].append(copy.deepcopy(first_category['items'][0]))
    if damage == 'extra': first_category['items'].append({**first_category['items'][0], 'item_id': '999999'})
    if damage == 'wrong_category': first_category['section_id'] = snapshot['categories'][1]['section_id']
    with pytest.raises(SliceContractError): validate_rendered(catalog, snapshot)


def test_parsed_options_match_all_74_independent_native_choice_prices(catalog):
    captures = {r['item_id']: r for r in [options(catalog), options(catalog, wings=True)]}
    checked = 0
    for native in load('native-dialogs.json')['cases']:
        parsed = captures[native['product_id']]
        variant = next(v for v in parsed['variants'] if v['variant_id'] == native['variant_id'])
        assert variant['price_cents'] == int(Decimal(native['selected_size'].rsplit('$', 1)[1]) * 100)
        rows = [(o['name'], o['price_cents']) for g in variant['option_groups'] for o in g['options']]
        assert rows == [(n['name'], n['price_cents']) for n in native['options']]
        assert all(o['selected'] is None for g in variant['option_groups'] for o in g['options'])
        checked += len(rows)
    assert checked == 74
    assert all(r['option_capture_status'] == 'success' and r['options_captured'] for r in captures.values())
    assert all(not r['conditional_choices_explored'] for r in captures.values())


def test_option_ids_rules_absent_flags_and_unknown_defaults_remain_distinct(catalog):
    cheese = options(catalog)
    crust, toppings = cheese['variants'][0]['option_groups']
    assert crust['platform_group_id'] == '630602' and crust['required'] is True
    assert crust['min_selections'] == 1 and crust['max_selections'] == 6
    assert toppings['source_rules'] == {'kind': 2}
    assert toppings['required'] is False and toppings['max_selections'] is None
    assert toppings['options'][1]['platform_option_id'] == '9443925'
    assert toppings['options'][1]['price_cents'] == 125
    assert toppings['options'][1]['price_records'] == [
        {'platform_price_id': str(ident), 'price_cents': 125, 'price_amount': '1.25', 'coverage': coverage,
         'source_kind': kind, 'price_basis': 'additive_modifier_charge'}
        for ident, coverage, kind in [(12454378, 'left', 2), (12454379, 'right', 3), (12454377, 'whole', 4)]]
    sauce = options(catalog, wings=True)['variants'][0]['option_groups'][0]
    assert sauce['selection'] == 'single_select' and sauce['required'] is True
    assert sauce['options'][0]['name'] == 'Plain' and sauce['options'][0]['selected'] is None
    assert sauce['default_selection_known'] is False


def test_asymmetric_placement_prices_are_preserved_as_additive_to_absolute_size_price(catalog):
    payload = load('cheese-options.json')
    pepperoni = next(s for s in payload['relationships']['selections'] if s['id'] == 9443925)
    pepperoni['prices'][0]['price'] = 55
    pepperoni['prices'][1]['price'] = 90
    before = copy.deepcopy(payload)
    parsed = parse_options(payload, item(catalog), '42848')
    variant = parsed['variants'][0]
    option = variant['option_groups'][1]['options'][1]
    assert variant['price_cents'] == 800 and option['price_cents'] == 125
    assert [(p['coverage'], p['price_cents']) for p in option['price_records']] == [('left', 55), ('right', 90), ('whole', 125)]
    assert payload == before  # Pure extraction must not mutate reusable source receipts.


def test_explicit_optionless_response_is_supported_but_missing_groups_are_not(catalog):
    payload = load('cheese-options.json')
    for variant in payload['productTypes']: variant['addonIds'] = []
    payload['relationships']['addons'] = []
    payload['relationships']['selections'] = []
    parsed = parse_options(payload, item(catalog), '42848')
    assert parsed['option_capture_status'] == 'confirmed_optionless'
    assert all(v['option_capture_status'] == 'confirmed_optionless' and v['option_groups'] == [] for v in parsed['variants'])
    payload['productTypes'][0].pop('addonIds')
    with pytest.raises(SliceContractError, match='missing_source_fields'): parse_options(payload, item(catalog), '42848')


def test_option_availability_free_and_signed_additive_prices_are_not_guessed(catalog):
    payload = load('wings-options.json')
    plain = payload['relationships']['selections'][0]
    plain['unavailable'] = True
    plain['prices'][0]['price'] = -25
    parsed = parse_options(payload, item(catalog, '1000310806'), '42848')
    option = parsed['variants'][0]['option_groups'][0]['options'][0]
    assert option['available'] is False and option['price_cents'] == -25 and option['price_amount'] == '-0.25'
    assert option['availability_verified'] is False
    assert parsed['variants'][0]['option_groups'][0]['options'][1]['available'] is None


@pytest.mark.parametrize('target', ['product', 'variant'])
def test_detail_availability_cannot_silently_contradict_catalog(catalog, target):
    payload = load('cheese-options.json')
    row = payload['relationships']['products'][0] if target == 'product' else payload['productTypes'][0]
    row['unavailable'] = True
    with pytest.raises(SliceContractError, match='availability_changed'):
        parse_options(payload, item(catalog), '42848')


@pytest.mark.parametrize('change,code', [
    (lambda p: p.update(shopId=1234), 'identity_mismatch'),
    (lambda p: p['productTypes'].pop(), 'incomplete_variant_coverage'),
    (lambda p: p['productTypes'].append(copy.deepcopy(p['productTypes'][0])), 'duplicate_source_id'),
    (lambda p: p['productTypes'][0].update(productId=1234), 'variant_relationship_mismatch'),
    (lambda p: p['productTypes'][0].update(price=0), 'price_changed'),
    (lambda p: p['productTypes'][0].update(price=True), 'invalid_price'),
    (lambda p: p['productTypes'][0].update(price=8.0), 'invalid_price'),
    (lambda p: p['productTypes'][0].update(price=-1), 'invalid_price'),
    (lambda p: p['productTypes'][0].update(addonIds=[999999]), 'broken_group_reference'),
    (lambda p: p['productTypes'][0]['addonIds'].append(p['productTypes'][0]['addonIds'][0]), 'duplicate_reference'),
    (lambda p: p['relationships']['products'][0].update(id=1234), 'product_relationship_mismatch'),
    (lambda p: p['relationships']['products'][0].update(price=0), 'price_changed'),
    (lambda p: p['relationships']['products'][0].update(name='Wrong dish'), 'product_changed'),
    (lambda p: p['relationships']['products'][0]['productTypeIds'].pop(), 'incomplete_variant_coverage'),
    (lambda p: p['relationships']['products'][0].update(categoryId=999999), 'category_relationship_mismatch'),
    (lambda p: p['relationships']['categories'][0].update(productIds=[1234]), 'category_relationship_mismatch'),
    (lambda p: p['relationships']['addons'].pop(), 'broken_group_reference'),
    (lambda p: p['relationships']['addons'][0].update(selectionIds=[999999]), 'broken_choice_reference'),
    (lambda p: p['relationships']['addons'][0].update(required='true'), 'invalid_source_flag'),
    (lambda p: p['relationships']['addons'][0].update(limit=0), 'unsupported_selection_rule'),
    (lambda p: p['relationships']['addons'][0].update(limit=True), 'unsupported_selection_rule'),
    (lambda p: p['relationships']['addons'][0].update(selectionIds=[]), 'empty_required_group'),
    (lambda p: p['relationships']['addons'][0].update(kind=3), 'unsupported_group_kind'),
    (lambda p: p['relationships']['addons'][0].update(quantity=2), 'unsupported_source_fields'),
    (lambda p: p['relationships']['selections'].pop(), 'broken_choice_reference'),
    (lambda p: p['relationships']['selections'][0].update(prices=[]), 'incomplete_price_coverage'),
    (lambda p: p['relationships']['selections'][0]['prices'][0].update(price=True), 'invalid_price'),
    (lambda p: p['relationships']['selections'][0]['prices'][0].update(price=1.25), 'invalid_price'),
    (lambda p: p['relationships']['selections'][0].update(unavailable='false'), 'invalid_source_flag'),
    (lambda p: p['relationships']['selections'][0]['prices'][0].update(kind=99), 'unsupported_price_kind'),
    (lambda p: p['relationships']['selections'][0].update(addonIds=[]), 'unsupported_source_fields'),
    (lambda p: p['relationships'].update(modifierGroups=[]), 'unsupported_source_fields'),
])
def test_option_graph_failures_are_explicit_and_never_become_empty_options(catalog, change, code):
    payload = load('cheese-options.json')
    change(payload)
    with pytest.raises(SliceContractError, match=code): parse_options(payload, item(catalog), '42848')


@pytest.mark.parametrize('record', ['addons', 'selections'])
def test_orphan_option_records_cannot_be_silently_discarded(catalog, record):
    payload = load('cheese-options.json')
    extra = copy.deepcopy(payload['relationships'][record][0])
    extra['id'] = 999999
    payload['relationships'][record].append(extra)
    with pytest.raises(SliceContractError, match='unreferenced_option_records'): parse_options(payload, item(catalog), '42848')


def test_missing_or_duplicate_placement_and_reassigned_price_ids_reject(catalog):
    payload = load('cheese-options.json')
    topping = next(s for s in payload['relationships']['selections'] if len(s['prices']) == 3)
    topping['prices'].pop()
    with pytest.raises(SliceContractError, match='incomplete_price_coverage'): parse_options(payload, item(catalog), '42848')
    payload = load('cheese-options.json')
    payload['relationships']['selections'][1]['prices'][0]['id'] = payload['relationships']['selections'][0]['prices'][0]['id']
    with pytest.raises(SliceContractError, match='price_owner_mismatch'): parse_options(payload, item(catalog), '42848')


@pytest.mark.parametrize('body', [b'\xff', '{', 'null', '[]', '{"shopId":42848,"shopId":1}', '{"price":NaN}',
                                 '{"price":Infinity}', '{"type":"INVALID_API_KEY"}'])
def test_malformed_or_rejected_responses_cannot_become_success(catalog, body):
    with pytest.raises(SliceContractError): parse_options(body, item(catalog), '42848')


@pytest.mark.parametrize('value', [None, {}, 'not-a-list', True])
@pytest.mark.parametrize('path', [
    ('productTypes',), ('relationships',), ('relationships', 'products'),
    ('relationships', 'addons'), ('relationships', 'selections'), ('relationships', 'categories'),
    ('relationships', 'addons', 0), ('relationships', 'selections', 0),
    ('relationships', 'selections', 0, 'prices'), ('productTypes', 0, 'addonIds'),
])
def test_malformed_container_types_have_source_errors_not_unclassified_crashes(catalog, path, value):
    payload = load('cheese-options.json')
    parent = payload
    for key in path[:-1]: parent = parent[key]
    parent[path[-1]] = value
    with pytest.raises(SliceContractError): parse_options(payload, item(catalog), '42848')


def test_successful_extraction_fits_one_product_detail_task_without_claiming_pickup(catalog):
    scope = load('contract-cases.json')['context']  # Explicitly synthetic context.
    before = copy.deepcopy(catalog)
    for product_id, fixture in [('1000310047', 'cheese-options.json'), ('1000310806', 'wings-options.json')]:
        product = item(catalog, product_id)
        task = detail_task(product, scope)
        parsed = parse_options((FIXTURES / fixture).read_bytes(), product, '42848')
        require_task_coverage(task, shop_id='42848', product_id=parsed['item_id'],
                              variant_ids=[v['variant_id'] for v in parsed['variants']])
        assert detail_task(parsed, scope) == task
    assert catalog == before and catalog['order_mode_verified'] is False
