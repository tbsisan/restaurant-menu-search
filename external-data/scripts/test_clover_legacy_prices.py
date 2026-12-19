"""Regression for the legacy Fisherman's Net page in the Dec 16 midday run."""
from unittest.mock import Mock

import pytest

import clover_capture_storage as storage
from clover_catalog import CatalogError
from clover_discovery import legacy_menu_url
from scrape_clover_menu import wait_for_catalog
from test_clover_catalog import SOURCE, tiny_snapshot

LEGACY = 'https://www.clover.com/online-ordering/fixture'
ITEMS = [f'item{i}' for i in range(71)]
PLACEMENTS = ITEMS + ITEMS[:5]


def legacy_snapshot(**changes):
    return dict({'url': LEGACY, 'ready_state': 'complete', 'flight_scripts': [], 'cards': [],
                 'legacy_card_count': 75, 'legacy_item_ids': PLACEMENTS,
                 'legacy_menu_merchants': ['merchant1']}, **changes)


def structured_snapshot():
    def populate(menu):
        template = menu['items'][0]
        menu['items'] = [
            dict(template, id=i, name=i, itemUrl=f'fixture.cloveronline.com/menu/soup-{i}',
                 categoryIds=['main', 'lunch'] if i in ITEMS[:5] else ['main'])
            for i in ITEMS
        ]
        menu['categories']['main']['items'] = ITEMS
        menu['categories']['lunch'] = dict(id='lunch', name='Lunch', sortOrder=1, items=ITEMS[:5])

    snapshot = tiny_snapshot(catalog_change=populate)
    snapshot['cards'] = [dict(href=f'/menu/soup-{i}', name=i, price='$0.00') for i in PLACEMENTS]
    return snapshot


def test_legacy_price_count_does_not_limit_structured_inventory(tmp_path):
    client = Mock(route_verified=True)
    client.evaluate.side_effect = [legacy_snapshot()] + [structured_snapshot()] * 3
    capture, _ = wait_for_catalog(client, 'owned', LEGACY, output=tmp_path/'out.json', pacing=Mock())
    client._post.assert_called_once()
    assert client._post.call_args.args == ('/tabs/owned/navigate', {'url': SOURCE})
    assert capture['coverage']['unique_items'] == 71
    assert capture['coverage']['card_occurrences'] == 76
    storage.validate_inventory_proof(capture)
    assert not storage.capture_complete(capture, mode='pickup')


@pytest.mark.parametrize('changes', [
    {'legacy_menu_merchants': ['another']},
    {'legacy_item_ids': PLACEMENTS[:-1] + [ITEMS[0]]},  # Same unique IDs, different repeats.
    {'legacy_item_ids': PLACEMENTS + ['missing']},
])
def test_unpriced_placements_still_require_exact_merchant_and_inventory(tmp_path, changes):
    client = Mock(route_verified=True)
    client.evaluate.side_effect = [legacy_snapshot(**changes), structured_snapshot()]
    with pytest.raises(CatalogError, match='Legacy Clover'):
        wait_for_catalog(client, 'owned', LEGACY, output=tmp_path/'out.json', pacing=Mock())


@pytest.mark.parametrize('changes', [
    {'legacy_menu_merchants': []}, {'legacy_menu_merchants': ['merchant1', 'another']},
    {'legacy_menu_merchants': ['']}, {'legacy_item_ids': PLACEMENTS[:-1] + ['']},
    {'legacy_card_count': 77}, {'legacy_card_count': 0}, {'legacy_card_count': None},
])
def test_partial_legacy_price_evidence_requires_merchant_and_valid_card_ids(changes):
    assert legacy_menu_url(legacy_snapshot(**changes), LEGACY) is None
