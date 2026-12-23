from pathlib import Path
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from kwickpos_capture import evidence, read_receipt
from kwickpos_browser import graph_maps
from kwickpos_data import KwickError
from scrape_kwickpos_menu import capture
from test_kwickpos_data import fixture


class Browser:
    proxy = {'host': 'test'}
    route_verified = True
    egress_evidence = {'verified': True}

    def __init__(self, *, closed=False, mushroom_price=None):
        self.closed = closed
        self.selected = False
        self.tab = None
        self.mushroom_price = mushroom_price

    def health(self):
        return True

    def open_tab(self, *args):
        self.tab = 'tab'
        return self.tab

    def close_tab(self, tab, *, strict):
        self.tab = None

    def close_session(self, *, strict):
        self.tab = None

    def current_tab(self):
        return self.tab

    def screenshot(self, _):
        return b'fixture'

    def click(self, _, selector):
        if 'Close' in selector and self.closed:
            self.closed = False
        elif 'Pick up' in selector:
            self.selected = True
        else:
            raise AssertionError(selector)

    def evaluate(self, _, expression, **kwargs):
        from kwickpos_browser import GRAPH, INVENTORY, STATE
        from kwickpos_capture import now
        if expression == STATE:
            return {**fixture('native')['merchant'], 'observed_at': now(), 'navigation': 1,
                    'attributed': True, 'has_catalog': True,
                    'pickup_label': 'Pick up, scheduled 20 mins.' if self.selected else 'Pick up',
                    'dialogs': [{'dialog': 'We are currently closed', 'text': 'Closed', 'close': True}] if self.closed else []}
        if expression == INVENTORY:
            return {'inventory': None}
        assert expression == GRAPH
        catalog = fixture('split-catalog')
        if self.mushroom_price is not None:
            catalog['Iids']['436']['price'] = self.mushroom_price
        return {'url': 'https://gusus.kwickmenu.com/', 'navigation': 1, 'observed_at': now(),
                'catalog': json.dumps(catalog), 'pools': json.dumps(fixture('split-pools')),
                'resources': ['https://gusus.kwickmenu.com/kmcos.php?h=fixture']}


def arguments(path):
    return SimpleNamespace(url='https://gusus.kwickmenu.com/', output=path, merchant='Gus & Us Grill',
                           address=fixture('native')['merchant']['address'], user='test', run_id='test',
                           max_age_hours=24, server='localhost')


def test_pickup_receipt_replays_and_history_deduplicates(tmp_path):
    args = arguments(tmp_path / 'pickup.json')
    result = capture(args, Browser())
    assert result['accepted'] and not result['complete']
    _, parsed = read_receipt(result['acquisition'])
    assert parsed['inventory_signature'] == result['inventory_signature']
    history = json.loads(Path(str(args.output) + '.discovery-history.json').read_text())
    assert len(history['snapshots']) == 2 and len(history['inventories']) == 1


def test_closed_capture_is_preview_only(tmp_path):
    args = arguments(tmp_path / 'pickup.json')
    result = capture(args, Browser(closed=True))
    assert result['status'] == 'browse_preview' and not result['accepted']
    assert not args.output.exists() and Path(str(args.output) + '.preview.json').exists()
    with pytest.raises(KwickError, match='unverified_pickup_context'):
        read_receipt(result['acquisition'])


def test_cross_run_reuse_retains_original_acquisition_time(tmp_path):
    args = arguments(tmp_path / 'pickup.json')
    first = capture(args, Browser())
    args.run_id = 'second'
    second = capture(args, Browser())
    assert second['source_reused'] and first['acquisition'] == second['acquisition']
    assert second['current_acquisition'] != first['current_acquisition']
    original = evidence(first['acquisition'])['acquired_at']
    assert evidence(second['acquisition'])['acquired_at'] == original
    assert len(list((tmp_path / 'pickup-raw' / 'source').glob('*.json'))) == 1
    clock = datetime.now(timezone.utc) + timedelta(days=2)
    with pytest.raises(KwickError, match='expired_acquisition'):
        read_receipt(second['acquisition'], clock=clock)

    args.run_id = 'changed'
    changed = capture(args, Browser(mushroom_price='8.49'))
    assert not changed['source_reused']
    assert changed['acquisition'] != second['acquisition']
    assert len(list((tmp_path / 'pickup-raw' / 'source').glob('*.json'))) == 2


def test_wrong_merchant_is_source_error_and_owned_session_is_closed(tmp_path):
    args = arguments(tmp_path / 'pickup.json')
    args.address = 'Different address'
    browser = Browser()
    with pytest.raises(KwickError, match='merchant_identity_unverified'):
        capture(args, browser)
    attempt = json.loads(Path(str(args.output) + '.attempts.json').read_text())
    assert attempt['diagnostic']['kind'] == 'source_data_rejected'
    assert attempt['cleanup_verified'] and browser.current_tab() is None


def test_cross_origin_pool_is_rejected():
    source = {'url': 'https://gusus.kwickmenu.com/', 'pools': json.dumps(fixture('split-pools')),
              'catalog': json.dumps(fixture('split-catalog')),
              'resources': ['https://elsewhere.kwickmenu.com/kmcos.php?h=fixture']}
    with pytest.raises(KwickError, match='foreign_modifier_pool'):
        graph_maps(source, source['url'])
