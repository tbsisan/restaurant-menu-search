from datetime import datetime, timedelta
import json

from camoufox_rest_client import ProxyVerificationError
from menu_capture_storage import atomic_json
from orchestrate_owner_harvests import Target, metrics
from owner_contract import OwnerError
from owner_menu_data import location_listing, unpack
import scrape_owner_menu as worker
from test_owner_menu_data import fixture


def test_interrupted_bulk_resume_latest_failure_and_expiry(tmp_path, monkeypatch):
    target = Target('Taqueria Mi Pueblo', 'Detroit', '7278 Dix St',
                    'https://mipueblorestaurant.com/menu')
    output = tmp_path / 'pickup' / 'mi-pueblo.json'
    source = fixture('mi-pueblo')
    location = location_listing(unpack(source)[1])[0]
    accepted = (datetime.now().astimezone() + timedelta(hours=4)).isoformat()
    from zoneinfo import ZoneInfo
    accepted = datetime.fromisoformat(accepted).astimezone(ZoneInfo(location['timezone'])).isoformat()
    observed = {'mode': 'pickup', 'kind': 'scheduled', 'location_id': location['location_id'],
                'street_address': location['street_address'], 'accepted_at': accepted}
    label = datetime.fromisoformat(accepted).strftime('Pickup time: %b %d, %I:%M %p')
    native_state = {'pickupSelected': True, 'documentUrl': source['documentUrl'],
                    'pickupButtons': [{'label': label, 'disabled': False}]}
    failure = None
    clients = []

    class Browser:
        def __init__(self, *args):
            self.last_state = None
            self.last_source = None

        def prepare(self, **kwargs):
            if failure:
                raise failure
            return location, observed, native_state

        def source(self):
            return source

    class Client:
        route_verified = True

        def __init__(self, label):
            self.egress_evidence = {'verified': True, 'browser_sha256': label}
            self.closed = []
            self.destinations = []
            clients.append(self)

        def open_tab(self, destination, *_):
            self.destinations.append(destination)
            return 'owned'

        def close_tab(self, tab, *, strict):
            assert strict
            self.closed.append(tab)

    args = worker.parser().parse_args([target.ordering_url, '--street', target.street, '--city', target.city,
        '--output', str(output), '--target-key', target.key, '--pickup-at', accepted, '--limit-items', '0'])
    monkeypatch.setattr(worker, 'OwnerBrowser', Browser)
    monkeypatch.setattr(worker, 'browser_preflight', lambda *_: None)

    def interrupt_after_receipt():
        assert worker.sibling(output, '.checkpoint.json').is_file()
        raise KeyboardInterrupt

    assert worker.capture(args, client=Client('one'), after_stage=interrupt_after_receipt) == 130
    interrupted = metrics(output, target, requested=accepted)
    assert interrupted['state'] == 'interrupted' and not interrupted['accepted']
    assert interrupted['staged_validated_count'] == 111
    assert not output.exists()
    path, = (output.parent / 'source').glob('*.json')
    modified = path.stat().st_mtime_ns

    assert worker.capture(args, client=Client('two')) == 0
    successful = metrics(output, target, requested=accepted)
    assert successful['accepted'] and successful['menu_complete'] and not successful['restaurant_complete']
    assert successful['successful'] == 111
    assert successful['latest_attempt']['reused_stage'] and successful['latest_attempt']['replayed_stage']
    assert clients[1].destinations == [worker.EGRESS_URLS[0]]
    assert path.stat().st_mtime_ns == modified
    stale = metrics(output, target, requested=accepted, age_hours=1e-12)
    assert stale['state'] == 'stale' and stale['successful'] == 0 and not stale['menu_complete']

    publication = output.read_bytes()
    failure = OwnerError('unsupported_source_schema')
    assert worker.capture(args, client=Client('three')) == 2
    failed = metrics(output, target, requested=accepted)
    assert failed['staged_validated_count'] == 111
    assert failed['target_failure']['reason'] == 'unsupported_source_schema' and not failed['unproductive']
    assert not failed['accepted'] and not failed['menu_complete'] and output.read_bytes() == publication

    failure = ProxyVerificationError('test route')
    assert worker.capture(args, client=Client('four')) == 2
    failed = metrics(output, target, requested=accepted)
    assert failed['unproductive'] and failed['target_failure'] is None
    assert all(client.closed == ['owned'] for client in clients)
    history = json.loads(worker.sibling(output, '.observations.json').read_text())
    assert len(history['snapshots']) == 4 and len(history['inventories']) == 2


def test_source_hash_corruption_cannot_claim_completion(tmp_path):
    target = Target('Example', 'Detroit', '10 Main St', 'https://example.com/menu')
    payload = tmp_path / 'published.json'
    report = {'target_key': target.key, 'requested_pickup_at': None, 'status': 'complete',
              'run_id': 'example', 'publication': atomic_json(payload, {'run_id': 'example'})}
    atomic_json(worker.sibling(payload, '.attempt.json'), report)
    payload.write_text('{}')
    result = metrics(payload, target)
    assert result['state'] == 'damaged' and not result['accepted']


def test_headless_service_is_accepted_unless_headed_is_required(monkeypatch):
    from types import SimpleNamespace
    health = {'backend': 'official-camoufox', 'headless': True}
    monkeypatch.setattr(worker.requests, 'get', lambda *_, **__: SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: health))
    monkeypatch.setattr(worker, 'require_capture_proxy', lambda *_: None)
    client = SimpleNamespace(proxy={'host': 'proxy'}, current_tab=lambda: None)
    base = ['https://example.com/menu', '--street', '1 Main St', '--city', 'Detroit', '--output', 'x', '--proxy-kind', 'static']
    assert worker.browser_preflight(client, worker.parser().parse_args(base)) is True
    for args, broken in ((base + ['--require-headed'], health), (base, {'backend': 'camofox', 'headless': True})):
        health = broken
        try:
            worker.browser_preflight(client, worker.parser().parse_args(args))
        except OwnerError as error:
            assert error.code in ('headed_backend_required', 'official_backend_unavailable')
        else:
            raise AssertionError('preflight accepted the wrong browser service')
