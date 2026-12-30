"""Clover special cards and non-redirecting legacy storefronts."""
from unittest.mock import Mock

import pytest

import clover_capture_storage as storage
from clover_catalog import CatalogError, CatalogNotReady, UnsupportedCatalogError, prepare_capture
from clover_discovery import legacy_menu_url
from clover_fulfillment import FulfillmentError
from clover_observation_history import project_inventory
from parse_clover_menu import parse_structured_capture
from scrape_clover_menu import wait_for_catalog
from test_clover_catalog import SOURCE, tiny_snapshot
from test_clover_camoufox_client import tiny_snapshot as mode_snapshot

LEGACY = 'https://www.clover.com/online-ordering/fixture'


def add_gift(menu):
    menu['items'].append({'id':'GIFTCARD_ITEM', 'name':'Gift card', 'price':0,
        'options':[], 'modifierGroupIds':[], 'categoryIds':['GIFTCARD'], 'available':True})
    menu['categories']['GIFTCARD'] = {'id':'GIFTCARD', 'name':'Gift card', 'sortOrder':42,
                                     'items':['GIFTCARD_ITEM']}


def gift_snapshot():
    snapshot = tiny_snapshot(catalog_change=add_gift)
    snapshot['cards'].append({'href':'/giftcard', 'name':'Gift card', 'price':'Custom value'})
    return snapshot


@pytest.mark.parametrize('options', [True, False])
def test_custom_value_gift_card_retains_evidence_outside_food_inventory(options):
    snapshot = gift_snapshot()
    capture = prepare_capture(snapshot, SOURCE, include_options=options)
    assert capture['catalog']['items'][-1]['id'] == 'GIFTCARD_ITEM'
    assert capture['coverage']['excluded_non_menu_ids'] == ['GIFTCARD_ITEM']
    assert capture['coverage']['unique_items'] == capture['coverage']['card_occurrences'] == 1
    assert capture['coverage']['categories'] == 1
    assert [i['item_id'] for i in capture['items']] == ['item1']
    assert ('option_groups' in capture['items'][0]) == options
    items, categories = project_inventory(capture)
    assert categories == {'main':'Main'} and len(items) == 1
    parsed = parse_structured_capture(capture)
    assert [i['item_id'] for s in parsed['menu_sections'] for i in s['items']] == ['item1']


@pytest.mark.parametrize('change', [
    lambda rows:rows.pop(), lambda rows:rows.pop(0), lambda rows:rows.append(rows[-1]),
    lambda rows:rows[-1].update(price='$0.00'), lambda rows:rows[-1].update(href='/menu/another'),
])
def test_gift_card_requires_an_exact_match_and_cannot_mask_missing_dishes(change):
    snapshot = gift_snapshot()
    change(snapshot['cards'])
    with pytest.raises(CatalogNotReady):
        prepare_capture(snapshot, SOURCE)


def test_unrecognized_gift_schema_still_rejected():
    def change(menu):
        add_gift(menu)
        menu['items'][-1]['modifierGroupIds'] = ['size']
    with pytest.raises(UnsupportedCatalogError, match='gift card'):
        prepare_capture(tiny_snapshot(catalog_change=change), SOURCE)


def legacy(**kwargs):
    return {'url':LEGACY, 'ready_state':'complete', 'flight_scripts':[], 'cards':[],
            'legacy_card_count':1, 'legacy_item_ids':['item1'], 'legacy_menu_merchants':['merchant1'],
            **kwargs}


def test_same_tab_slug_handoff_requires_verified_route_and_matching_inventory(tmp_path):
    client = Mock(route_verified=True)
    client.evaluate.side_effect = [legacy(), legacy()] + [tiny_snapshot()] * 3
    capture, _ = wait_for_catalog(client, 'owned', LEGACY, output=tmp_path/'out.json', pacing=Mock())
    client._post.assert_called_once()
    assert client._post.call_args.args == ('/tabs/owned/navigate', {'url':SOURCE})
    assert 0 < client._post.call_args.kwargs['timeout'] <= 60
    assert capture['source_url'] == LEGACY and capture['menu_url'] == SOURCE
    proof = storage.read_json_artifact(capture['completion']['artifact'])
    assert proof['observations'][0]['status'] == 'legacy_storefront'
    assert storage.read_json_artifact(proof['observations'][0]['artifact']) == legacy()
    storage.validate_inventory_proof(capture)
    assert not storage.capture_complete(capture, mode='pickup')


def test_merchant_id_redirect_to_verified_legacy_slug(tmp_path):
    requested = 'https://www.clover.com/online-ordering/A9DGDQ32Q5N5T'
    rendered = legacy(legacy_menu_merchants=['A9DGDQ32Q5N5T'])
    snapshot = tiny_snapshot(merchant_change=lambda merchant: merchant.update(id='A9DGDQ32Q5N5T'))
    client = Mock(route_verified=True)
    client.evaluate.side_effect = [rendered] + [snapshot] * 3
    capture, _ = wait_for_catalog(client, 'owned', requested, output=tmp_path/'out.json',
                                  pacing=Mock(), include_options=False)
    client._post.assert_called_once()
    assert client._post.call_args.args == ('/tabs/owned/navigate', {'url':SOURCE})
    assert capture['source_url'] == requested and capture['merchant']['id'] == 'A9DGDQ32Q5N5T'
    storage.validate_inventory_proof(capture, source_url=requested)


@pytest.mark.parametrize('merchants', [None, [], ['other'], ['merchant1', 'other']])
def test_id_redirect_requires_exact_single_merchant_request(merchants):
    rendered = legacy(legacy_menu_merchants=merchants)
    assert legacy_menu_url(rendered, 'https://www.clover.com/online-ordering/merchant1') is None


@pytest.mark.parametrize('url', [
    'http://www.clover.com/online-ordering/merchant1',
    'https://other.example/online-ordering/merchant1',
    'https://www.clover.com/online-ordering/other',
    'https://www.clover.com/online-ordering/merchant1?slug=true',
])
def test_id_redirect_cannot_override_conflicting_source(url):
    assert legacy_menu_url(legacy(), url) is None


@pytest.mark.parametrize('kwargs', [
    {'legacy_item_ids':['other']},
    {'legacy_item_ids':['item1','item1'], 'legacy_card_count':2},
    {'legacy_menu_merchants':['other']},
    {'legacy_menu_merchants':['other','merchant1']},
])
def test_handoff_rejects_conflicting_merchant_or_card_occurrences(tmp_path,kwargs):
    client = Mock(route_verified=True)
    client.evaluate.side_effect = [legacy(**kwargs), tiny_snapshot()]
    with pytest.raises(CatalogError, match='Legacy Clover'):
        wait_for_catalog(client, 'owned', LEGACY, output=tmp_path/'out.json', pacing=Mock())


@pytest.mark.parametrize('url', [
    LEGACY+'?slug=false', LEGACY+'?slug=true&slug=false', LEGACY+'/menu',
    'https://www.clover.com/online-ordering/not-found',
    'https://www.clover.com/online-ordering/0123ABC',
    'https://other.example/online-ordering/fixture', SOURCE,
])
def test_legacy_handoff_never_guesses_from_merchant_ids_or_other_hosts(url):
    assert legacy_menu_url(legacy(url=url), url) is None


@pytest.mark.parametrize('kwargs', [
    {'ready_state':'loading'}, {'legacy_card_count':0}, {'legacy_item_ids':['']},
    {'url':LEGACY+'-wrong'}, {'known_blocker':'modal'}, {'flight_scripts':['script']},
])
def test_no_handoff_without_complete_legacy_evidence(kwargs):
    assert legacy_menu_url(legacy(**kwargs), LEGACY) is None


@pytest.mark.parametrize('verified,mode', [(False,None), (True,'pickup')])
def test_unverified_route_or_open_cart_never_navigates(tmp_path,verified,mode):
    client = Mock(route_verified=verified)
    client.evaluate.return_value = legacy()
    with pytest.raises(CatalogNotReady):
        wait_for_catalog(client, 'owned', LEGACY, output=tmp_path/'out.json',
                         mode=mode, pacing=Mock(), policy={'max_observations':3})
    client._post.assert_not_called()


def test_pickup_proof_for_gift_card_store_survives_rebuild(tmp_path):
    snapshot = mode_snapshot(catalog_change=add_gift)
    snapshot['cards'] = gift_snapshot()['cards']
    client = Mock()
    client.evaluate.return_value = snapshot
    capture, _ = wait_for_catalog(client, 'owned', LEGACY, output=tmp_path/'out.json', mode='pickup', pacing=Mock())
    assert storage.capture_complete(capture, mode='pickup')
    assert not storage.capture_complete(capture, mode='delivery')
    assert [option['price_cents'] for option in capture['items'][0]['option_groups'][0]['options']] == [449,549]
    client._post.assert_not_called()


def test_legacy_url_cannot_override_contradictory_mode_proof(tmp_path):
    client = Mock(route_verified=True)
    client.evaluate.return_value = mode_snapshot(mode='delivery')
    with pytest.raises(FulfillmentError, match='changed'):
        wait_for_catalog(client, 'owned', LEGACY, output=tmp_path/'out.json', mode='pickup', pacing=Mock())
    client._post.assert_not_called()


@pytest.mark.parametrize("gift_present,pseudo_count,expected", [
    (True, 1, True), (True, 0, True), (True, 2, False), (False, 1, False)
])
def test_legacy_gift_card_is_matched_only_with_verified_catalog_gift(gift_present, pseudo_count, expected):
    from clover_discovery import verify_legacy_menu
    capture = prepare_capture(gift_snapshot() if gift_present else tiny_snapshot(), SOURCE)
    old = legacy(legacy_item_ids=['item1'] + ['giftcard-item'] * pseudo_count)
    if expected:
        verify_legacy_menu(old, capture)
    else:
        with pytest.raises(CatalogError, match='card IDs'):
            verify_legacy_menu(old, capture)
    old['legacy_item_ids'].remove('item1')
    with pytest.raises(CatalogError, match='card IDs'):
        verify_legacy_menu(old, capture)


@pytest.mark.parametrize('path,rendered,ok', [
    ('/menu/item1', '/menu/item1?menu=lunch', True),
    ('/menu/other', '/menu/item1', False),
    ('/store/item1', '/menu/item1', False),
    ('/menu/item1', '/store/item1', False),
    ('/menu/soup-item1', '/menu/item1', False),
    ('/menu/item1', '/menu/soup-item1', False),
    ('/menu/item1', 'https://fixture.cloveronline.com:4000/menu/item1', False),
    ('/menu/item1', 'http://fixture.cloveronline.com/menu/item1', False),
    ('/menu/item1', 'https://other.example/menu/item1', False),
])
def test_bare_clover_item_id_requires_the_catalog_and_rendered_card(path, rendered, ok):
    def change(menu):
        menu['items'][0].update(name='.', itemUrl='fixture.cloveronline.com' + path)
    snapshot = tiny_snapshot(catalog_change=change)
    snapshot['cards'][0].update(name='.', href=rendered)
    if ok:
        item, = prepare_capture(snapshot, SOURCE)['items']
        assert item['item_id'] == 'item1' and item['href'] == '/menu/item1'
    else:
        with pytest.raises(CatalogError):
            prepare_capture(snapshot, SOURCE)
