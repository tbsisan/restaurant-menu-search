"""Regression cases for Stardust's orphan IDs and Za Bros' mid-run price change."""
import copy
import json

import pytest

import scrape_ubereats_menu as scraper
import ubereats_capture as capture
import ubereats_harvest_state as state
from ubereats_menu_navigation import reconcile_inventory
from test_ubereats_capture import run_capture, tiny_store


@pytest.fixture(autouse=True)
def no_delay(monkeypatch):
    monkeypatch.setattr(capture.time, 'sleep', lambda _: None)


def orphan_store():
    store = tiny_store()['data']
    top = store['sections'][0]
    top['isTop'] = True
    top['subsectionUuids'] += ['orphan1', 'orphan2']
    payload = store['catalogSectionsMap'][top['uuid']][0]['payload']['standardItemsPayload']
    payload['catalogItems'][0]['title'] = 'Wings & Fries'
    seo = {'name': payload['title']['text'], 'hasMenuItem': [
        {'name': i['title'].replace('&','&amp;')} for i in payload['catalogItems']]}
    store['metaJson'] = json.dumps({'hasMenu': {'hasMenuSection': [seo]}})
    return store


def test_orphans_require_matching_top_menu_and_exact_dom_evidence():
    store = orphan_store()
    sections, checks = capture.inventory(store, 'pickup')
    assert not checks['complete']
    assert checks['declaration_only_candidates'] == ['orphan1', 'orphan2']
    cards = [{'section_name': s['name'], 'item_id': i['platform_item_id']} for s in sections for i in s['items']]
    progress = {'stop_reason': 'bottom_stable'}
    verified = reconcile_inventory(checks, sections, cards, progress)
    assert verified['complete'] and verified['loaded_categories'] == 1 and verified['declared_categories'] == 3
    for altered in [cards[1:], cards + [dict(cards[0], section_name='Hidden')], cards + [dict(cards[0], item_id='other')]]:
        assert not reconcile_inventory(checks, sections, altered, progress)['complete']
    for altered in [dict(progress, overlap_review_required=True), dict(progress, stop_reason='scroll_limit_reached')]:
        assert not reconcile_inventory(checks, sections, cards, altered)['complete']


@pytest.mark.parametrize('mutation', ['missing_metadata', 'different_item', 'secondary_menu', 'paginated'])
def test_unsupported_catalog_gaps_remain_incomplete(mutation):
    store = orphan_store()
    if mutation == 'missing_metadata':
        del store['metaJson']
    elif mutation == 'different_item':
        store['metaJson'] = store['metaJson'].replace('Wings', 'Fries')
    elif mutation == 'secondary_menu':
        store['sections'][0]['isTop'] = False
    else:
        store['catalogSectionPagingInfo']['nextPageToken'] = 'more'
    _, checks = capture.inventory(store, 'pickup')
    assert not checks['complete'] and not checks.get('declaration_only_candidates')


def test_message_banner_is_not_an_undeclared_menu_section():
    store = tiny_store()['data']
    banner = {'type': 'EATER_MESSAGE', 'catalogSectionUUID': 'message',
              'payload': {'type': 'eaterMessagingPayload', 'eaterMessagingPayload': {'eaterMessage': {}}}}
    store['catalogSectionsMap'][store['sections'][0]['uuid']].append(banner)
    assert capture.inventory(store, 'pickup')[1]['complete']
    banner['payload']['eaterMessagingPayload']['eaterMessage']['catalogItems'] = [{}]
    assert not capture.inventory(store, 'pickup')[1]['complete']


def offer_store():
    """Nicky D's extra AD_CANVAS row points at a regular burger, using a distinct ad UUID."""
    store = tiny_store()['data']
    menu = store['sections'][0]['uuid']
    rows = store['catalogSectionsMap'][menu]
    item = rows[0]['payload']['standardItemsPayload']['catalogItems'][0]
    ad = {'parent': {'template': 'STOREFRONT_SECTION_HEADER', 'additionalTrackingData': {
        'catalogSectionUUID': 'promo'}}, 'children': [{
            'uuid': 'placement', 'template': 'STOREFRONT_OFFERS_CARD',
            'tags': [{'state': 'ACTIVE', 'text': 'Buy 1, get a free item'}],
            'actionUrl': (f'ubereats://store/browse?itemUUID={item["uuid"]}&sectionUUID={menu}'
                          f'&storeUUID={store["uuid"]}&backToSource=true'),
        }]}
    rows.insert(0, {'type': 'AD_CANVAS', 'catalogSectionUUID': 'promo', 'payload': {
        'type': 'adCanvasPayload', 'adCanvasPayload': {'adsExperimentalStorePayload': ad}}})
    return store, ad


def test_undeclared_offer_reuses_the_declared_item_and_keeps_its_price():
    store, _ = offer_store()
    sections, checks = capture.inventory(store, 'pickup')
    assert checks['complete'] and checks['item_occurrences'] == 2 and len(sections) == 1
    promoted, other = sections[0]['items']
    assert promoted['offer_labels'] == ['Buy 1, get a free item']
    assert 'offer_labels' not in other
    assert capture.signature(sections) == capture.signature(capture.inventory(tiny_store()['data'], 'pickup')[0])


@pytest.mark.parametrize('mutation', ['storeUUID', 'sectionUUID', 'itemUUID', 'another_item', 'catalog', 'template'])
def test_unknown_offers_are_still_incomplete(mutation):
    store, ad = offer_store()
    card = ad['children'][0]
    if mutation == 'catalog':
        card['catalogItems'] = [{}]
    elif mutation == 'template':
        card['template'] = 'UNKNOWN'
    elif mutation == 'another_item':
        ad['children'].append(dict(card, actionUrl=card['actionUrl'].replace('itemUUID=', 'itemUUID=wrong')))
    else:
        card['actionUrl'] += '&' + mutation + '=wrong'
    sections, checks = capture.inventory(store, 'pickup')
    assert not checks['complete'] and 'undeclared_catalog_sections:promo' in checks['errors']
    assert 'offer_labels' not in sections[0]['items'][0]


def simulate_price_change(tmp_path, monkeypatch, *, unstable=False):
    args, client = run_capture(tmp_path, monkeypatch)
    ctx, original = capture.verified_context()
    updated = copy.deepcopy(original)
    data = updated['response']['body']['data']
    category = next(iter(data['catalogSectionsMap'].values()))[0]
    category['payload']['standardItemsPayload']['catalogItems'][0]['price'] += 100
    prices = {i['uuid']: i['price'] for i in category['payload']['standardItemsPayload']['catalogItems']}
    replies = iter([updated, original if unstable else updated])
    monkeypatch.setattr(capture, 'read_store', lambda *a: next(replies))
    get_options = capture.capture_options

    def current(client, tab, context, item, allowed):
        item = {**item, 'price_minor_units': prices[item['platform_item_id']]}
        return get_options(client, tab, context, item, allowed)

    monkeypatch.setattr(capture, 'capture_options', current)
    return args, updated


def test_confirmed_price_only_update_rekeys_validated_fresh_receipts(tmp_path, monkeypatch):
    args, updated = simulate_price_change(tmp_path, monkeypatch)
    scraper.scrape(args)
    folder = tmp_path / 'pickup'
    doc = json.loads((folder / 'menu.json').read_text())
    assert doc['extraction_notes']['price_refresh']['changed_items'] == 1
    assert capture.signature(doc['menu']['sections']) == capture.signature(
        capture.inventory(updated['response']['body']['data'], 'pickup')[0])
    path = folder / 'ubereats-harvest-state.json'
    metrics = state.harvest_metrics(path, mode='pickup')
    assert metrics['artifact_complete'] and metrics['successful'] == 2 and not metrics['active_batch_pending']
    saved = json.loads(path.read_text())
    assert set(saved['entries']) == set(saved['active_batch']['selected_keys'])
    assert len(json.loads((folder / 'ubereats-discovery-history.json').read_text())['snapshots']) == 2


def test_price_update_without_confirmation_preserves_old_menu(tmp_path, monkeypatch):
    args, _ = simulate_price_change(tmp_path, monkeypatch, unstable=True)
    dest = tmp_path / 'pickup/menu.json'
    dest.parent.mkdir()
    dest.write_text('previous')
    with pytest.raises(RuntimeError, match='catalog changed'):
        scraper.scrape(args)
    assert dest.read_text() == 'previous'
    assert not state.harvest_metrics(dest.with_name('ubereats-harvest-state.json'), mode='pickup')['artifact_complete']


def test_prior_batch_receipts_cannot_be_moved_to_a_new_price(tmp_path, monkeypatch):
    args, _ = run_capture(tmp_path, monkeypatch)
    scraper.scrape(args)
    path = tmp_path / 'pickup/ubereats-harvest-state.json'
    previous = json.loads(path.read_text())['entries']
    args, _ = simulate_price_change(tmp_path, monkeypatch)
    with pytest.raises(RuntimeError, match='catalog changed'):
        scraper.scrape(args)
    assert json.loads(path.read_text())['entries'] == previous


def test_reconciled_catalog_requires_same_gaps_at_both_reads(tmp_path, monkeypatch):
    args, _ = run_capture(tmp_path, monkeypatch)
    ctx, original = capture.verified_context()
    store = original['response']['body']['data']
    top = store['sections'][0]
    top['isTop'] = True
    top['subsectionUuids'].append('orphan')
    payload = store['catalogSectionsMap'][top['uuid']][0]['payload']['standardItemsPayload']
    seo = {'name': payload['title']['text'], 'hasMenuItem': [
        {'name': i['title']} for i in payload['catalogItems']]}
    store['metaJson'] = json.dumps({'hasMenu': {'hasMenuSection': [seo]}})
    monkeypatch.setattr(capture, 'verified_context', lambda *a: (ctx, copy.deepcopy(original)))
    monkeypatch.setattr(capture, 'read_store', lambda *a: copy.deepcopy(original))
    scraper.scrape(args)
    path = tmp_path / 'pickup/ubereats-harvest-state.json'
    assert state.harvest_metrics(path, mode='pickup')['artifact_complete']
    dest = path.with_name('menu.json')
    saved = dest.read_bytes()
    args, _ = run_capture(tmp_path, monkeypatch)
    monkeypatch.setattr(capture, 'verified_context', lambda *a: (ctx, copy.deepcopy(original)))
    with pytest.raises(RuntimeError, match='catalog changed'):
        scraper.scrape(args)
    assert dest.read_bytes() == saved


def test_omitted_secondary_menu_and_top_orphans_reconcile_with_warnings(tmp_path, monkeypatch):
    """Empty/alcohol-stripped secondary menus (like Stardust '$1 shots') reconcile only after exact DOM coverage."""
    store = orphan_store()
    store['sections'].append({
        'uuid': 'menu-shots',
        'title': '$1 shots',
        'subtitle': 'Tue 8:00 PM – 10:00 PM',
        'isTop': False,
        'subsectionUuids': ['sub-shots'],
    })
    sections, checks = capture.inventory(store, 'pickup')
    assert not checks['complete']
    assert checks['declaration_only_candidates'] == ['orphan1', 'orphan2']
    assert checks['declaration_only_menu_candidates'] == ['menu-shots']
    assert checks['omitted_empty_menus'][0]['title'] == '$1 shots'

    # Fail closed if subsectionsMap actually has metadata for the missing secondary menu
    with_submap = copy.deepcopy(store)
    with_submap['subsectionsMap'] = {'sub-shots': {'title': 'Shots'}}
    _, submap_checks = capture.inventory(with_submap, 'pickup')
    assert not submap_checks['complete']
    assert not submap_checks.get('declaration_only_menu_candidates')
    assert not submap_checks.get('declaration_only_candidates')

    # Reconciles cleanly with explicit warnings only when DOM matches every loaded item exactly
    cards = [{'menu_uuid': s['menu_uuid'], 'section_name': s['name'], 'item_id': i['platform_item_id']}
             for s in sections for i in s['items']]
    progress = {'stop_reason': 'bottom_stable'}
    verified = reconcile_inventory(checks, sections, cards, progress)
    assert verified['complete'] is True
    assert verified['errors'] == []
    assert verified['declaration_only_category_ids'] == ['orphan1', 'orphan2']
    assert verified['declaration_only_menu_ids'] == ['menu-shots']
    assert 'omitted_declaration_only_menus:1' in verified['warnings']
    assert 'omitted_declaration_only_categories:2' in verified['warnings']

    # Empty-footer overlap gaps (scrolling past the last menu card into the empty footer)
    # do not block reconciliation when all loaded cards match 100%, while mid-menu gaps still block.
    footer_gap = {
        'stop_reason': 'bottom_stable',
        'overlap_review_required': True,
        'menus': [{
            'menu_uuid': 'menu-main',
            'scroll_trace': [
                {'frame': 4, 'visible_item_count': 2},
                {'frame': 5, 'visible_item_count': 0},
                {'frame': 6, 'visible_item_count': 0},
                {'frame': 7, 'visible_item_count': 0},
            ],
        }],
        'overlap_gaps': [{
            'menu_uuid': 'menu-main',
            'status': 'unresolved', 'reason': 'frontier_not_restored',
            'forward_keys': [], 'resume_keys': [],
            'backtracks': [{'attempt': 1, 'frame': 6, 'anchor_overlap_count': 0}],
        }],
    }
    assert reconcile_inventory(checks, sections, cards, footer_gap)['complete'] is True
    mid_menu_gap = copy.deepcopy(footer_gap)
    mid_menu_gap['overlap_gaps'][0]['resume_keys'] = ['some-card']
    assert reconcile_inventory(checks, sections, cards, mid_menu_gap)['complete'] is False
    items_after_gap = copy.deepcopy(footer_gap)
    items_after_gap['menus'][0]['scroll_trace'][-1]['visible_item_count'] = 1
    assert reconcile_inventory(checks, sections, cards, items_after_gap)['complete'] is False

    # End-to-end scrape skips the omitted menu in traverse_menus and certifies harvest_metrics
    args, _ = run_capture(tmp_path, monkeypatch)
    ctx, original = capture.verified_context()
    original['response']['body']['data'] = copy.deepcopy(store)
    monkeypatch.setattr(capture, 'verified_context', lambda *a: (ctx, copy.deepcopy(original)))
    monkeypatch.setattr(capture, 'read_store', lambda *a: copy.deepcopy(original))
    scraper.scrape(args)
    path = tmp_path / 'pickup/ubereats-harvest-state.json'
    assert state.harvest_metrics(path, mode='pickup')['artifact_complete'] is True
