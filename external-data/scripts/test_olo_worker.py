import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from olo_browser import DEFAULT_VENDOR, canonical_url, verify_native, verify_packet
from olo_data import OloError, parse_catalog, parse_detail
from olo_lifecycle import validate_publication
from scrape_olo_menu import parser, scrape
from menu_observation_history import read_history

FIXTURES = Path(__file__).with_name('fixtures') / 'olo'
URL = canonical_url('https://orders.logansroadhouse.com/menu/logans-roadhouse-372')


def load(name):
    return json.loads((FIXTURES / name).read_text())


class Client:
    closed = True
    proxy = {'port': 1}
    egress_evidence = {'verified': True}
    route_verified = True

    @staticmethod
    def health():
        return True

    def open_tab(self, *args):
        self.closed = False
        return 'tab'

    def close_session(self, *, strict):
        assert strict
        self.closed = True

    def current_tab(self):
        return None if self.closed else 'tab'


class Browser:
    def __init__(self, client, tab, url, vendor):
        self.context = {'source_url': url, 'slug': 'logans-roadhouse-372', 'vendor_id': vendor,
                        'order_mode': 'pickup', 'handoff_mode': 'CounterPickup', 'effective_time': 'asap'}

    def state(self, product=None):
        stamp = int(datetime.now(timezone.utc).timestamp() * 1000)
        path = '/menu/logans-roadhouse-372'
        return {'origin': 'https://orders.logansroadhouse.com', 'path': path + (f'/products/{product}' if product else ''),
                'product': product, 'brand': True, 'heading': "Logan's Roadhouse Southgate MI",
                'location': '13305 Eureka Road, Southgate, MI 48195', 'open': 'Open til 11pm',
                'pickup': 'Pickup', 'asap': True, 'add_item': 'Add Item $20.69' if product else '',
                'overlays': [], 'time_origin_ms': stamp - 1000, 'now_ms': stamp}

    @staticmethod
    def packet(raw, state):
        scope = raw['key'][1]
        path = '/api/vendors/' + str(scope)
        if raw['key'][0] == 'vendors/{1}/optiongroups':
            path += '/optiongroups'
        return {**raw, 'updated_ms': state['now_ms'] - 10, 'response_ms': state['now_ms'] - 12,
                'source_path': path, 'response_status': 200}

    def inventory(self):
        native = self.state()
        packet = self.packet(load('catalog.json'), native)
        cat = parse_catalog(packet, slug=self.context['slug'], vendor_id=self.context['vendor_id'])
        return cat, packet, native

    def close_detail(self):
        pass

    def detail(self, product):
        native = self.state(product['id'])
        packets = [self.packet(raw, native) for raw in load('sirloin-options.json')]
        return parse_detail(product, packets, self.context['vendor_id']), packets, native


def args(tmp_path):
    return parser().parse_args([URL, str(tmp_path / 'capture.json'), '--user', 'olo-test',
                                '--item-id', '55611604', '--retry-delay', '0', '0'])


def test_worker_publishes_only_current_partial_result(tmp_path):
    argv = args(tmp_path)
    client = Client()
    value = scrape(argv, client=client, browser_class=Browser)
    assert client.closed and not value['complete']
    assert value['completion']['successful'] == 1
    assert value['completion']['batch_complete']
    assert len(validate_publication(value)['55611604']['groups']) == 38
    history = read_history(str(argv.output) + '.discovery-history.json')
    assert [o['stop_reason'] for o in history['snapshots']] == ['initial', 'final']
    assert len(history['inventories']) == 1


def test_worker_keeps_incomplete_history_when_option_graph_breaks(tmp_path):
    class Broken(Browser):
        def detail(self, product):
            raise OloError('unresolved_option_group')

    argv = args(tmp_path)
    with pytest.raises(OloError, match='unresolved_option_group'):
        scrape(argv, client=Client(), browser_class=Broken)
    assert not argv.output.exists()
    attempt = json.loads(Path(str(argv.output) + '.attempts.json').read_text())
    assert attempt['diagnostic']['kind'] == 'source_data_rejected'
    assert attempt['cleanup_verified']
    history = read_history(str(argv.output) + '.discovery-history.json')
    assert history['snapshots'][-1]['stop_reason'] == 'incomplete'
    assert not history['snapshots'][-1]['complete']


def test_old_cache_and_delivery_label_cannot_verify_pickup():
    browser = Browser(None, None, URL, DEFAULT_VENDOR)
    cat, packet, native = browser.inventory()
    with pytest.raises(OloError, match='stale_cache_entry'):
        verify_packet({**packet, 'response_ms': native['time_origin_ms'] - 1}, native)
    with pytest.raises(OloError, match='pickup_asap_unverified'):
        verify_native({**native, 'pickup': 'Delivery'}, browser.context, cat['vendor'])


def test_new_run_resumes_selection_and_preserves_first_receipt(tmp_path):
    class TwoProducts(Browser):
        def detail(self, product):
            if product['id'] != '115890862':
                return super().detail(product)
            native = self.state(product['id'])
            native['add_item'] = 'Add Item $2.99'
            return parse_detail(product, [], self.context['vendor_id']), [], native

    argv = args(tmp_path)
    argv.item_id = None
    argv.item_ids = ['55611604', '115890862']
    one = scrape(argv, client=Client(), browser_class=TwoProducts)
    assert not one['completion']['batch_complete']
    first_receipt = one['receipts']['55611604']
    two = scrape(argv, client=Client(), browser_class=TwoProducts)
    assert two['completion']['batch_complete'] and two['new_successful'] == 1
    assert two['receipts']['55611604'] == first_receipt
    assert two['selection']['batch_run_id'] == one['selection']['batch_run_id']
    assert two['run']['run_id'] != one['run']['run_id']
    history = read_history(str(argv.output) + '.discovery-history.json')
    assert len(history['snapshots']) == 4 and len(history['inventories']) == 1


def test_expiry_uses_original_source_observation_and_regenerates(tmp_path):
    from datetime import timedelta
    from olo_lifecycle import scan_receipts
    argv = args(tmp_path)
    first = scrape(argv, client=Client(), browser_class=Browser)
    work = json.loads(Path(str(argv.output) + '.checkpoint.json').read_text())
    inventory, _, _ = Browser(None, None, URL, DEFAULT_VENDOR).inventory()
    expired_clock = datetime.now(timezone.utc) + timedelta(hours=25)
    valid, rejected = scan_receipts(work, inventory, 48, expired_clock)
    assert not valid and rejected == {'55611604': 'expired_detail_receipt'}
    assert first['receipts']['55611604'] == work['entries']['55611604']


def test_disappeared_item_defers_old_selection():
    from olo_lifecycle import choose_batch
    catalog, _, _ = Browser(None, None, URL, DEFAULT_VENDOR).inventory()
    rolls = '115890862'
    sirloin = '55611604'
    catalog['items'] = [p for p in catalog['items'] if p['id'] != rolls]
    work = {'entries': {}, 'selection': {'selected_keys': [rolls, sirloin], 'batch_run_id': 'first'}}
    plan = choose_batch(work, catalog, {}, requested=(rolls,), run_id='second')
    assert plan['deferred_keys'] == [rolls] and plan['pending_keys'] == [sirloin]
    assert plan['batch_run_id'] == 'first'
