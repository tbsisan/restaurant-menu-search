from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest
import requests

import scrape_chownow_menu as worker
from chownow_browser import native_label
from chownow_contract import ChowNowError, api_url, local_time, storefront
from chownow_menu_data import parse_menu
from orchestrate_chownow_harvests import Target, discover, metrics, output_path
from test_chownow_menu_data import fixture, source

URL = 'https://www.chownow.com/order/17390/locations/24865?cn_channel=google_cn_marketplace'
TARGET = Target("Benito's Pizza", 'New Boston', '37135 Willow Rd', URL)


class Transport:
    proxy = {'host': 'test', 'port': 1}
    route_verified = True
    egress_evidence = {'verified': True}

    def __init__(self):
        self.opens = 0
        self.closes = 0

    def open_tab(self, *_):
        self.opens += 1
        return 'owned-tab'

    def close_tab(self, tab, *, strict):
        assert tab == 'owned-tab' and strict
        self.closes += 1


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, 'preflight', lambda *_: True)
    body = source()
    # This scenario is about lifecycle. Its synthetic maximum leaves all options resolvable.
    for group in body['modifier_categories']:
        if group['max_qty'] is None:
            group['max_qty'] = len(group['modifiers'])
    when = datetime.now(timezone.utc) + timedelta(days=1)
    slot = when.replace(second=0, microsecond=0).isoformat()
    token = when.astimezone(worker.local_time('202611191000', 'America/Detroit').tzinfo).strftime('%Y%m%d%H%M')
    local = local_time(token, TARGET.timezone)
    out = output_path(tmp_path, TARGET, slot)
    graph = parse_menu(body)
    records = {row['item_id']: row for row in graph['items']}
    cards = [{'name':row['name'], 'price':f"${records[row['id']]['price_cents']/100:.2f}"}
             for category in body['menu_categories'] for row in category['items'] if row['id'] in records]
    native = {'url': URL, 'addressHeader': TARGET.street, 'pickup': True, 'delivery': False,
              'closedNotice': False, 'start': None, 'date': None, 'cards': cards, 'when': native_label(local)}
    headers = fixture('menu-marketplace')['request_headers']

    class Browser:
        def __init__(self, *_):
            self.last_packet = None
            self.last_state = native

        def prepare(self, **kwargs):
            return {**storefront(URL), 'street': TARGET.street, 'city': TARGET.city, 'timezone': TARGET.timezone}, headers, {
                'kind': 'scheduled', 'token': token, 'accepted_at': local.isoformat()}, {}

        def state(self):
            return native

        def get(self, url, request_headers):
            assert url == api_url(storefront(URL), menu=True, token=token)
            self.last_packet = {'request': {'url': url, 'headers': request_headers}, 'body': json.dumps(body),
                                'started_at': worker.iso_now(), 'finished_at': worker.iso_now()}
            return body

    monkeypatch.setattr(worker, 'ChowNowBrowser', Browser)
    command = [URL, '--output', str(out), '--street', TARGET.street, '--city', TARGET.city,
               '--pickup-at', slot, '--limit-items', '0']
    return out, slot, command, body, Browser


def test_acquisition_survives_interruption_and_replay_keeps_original_observation(run):
    out, slot, command, _, _ = run
    first = Transport()
    before = worker.parser().parse_args(command)

    def signal():
        raise KeyboardInterrupt

    assert worker.capture(before, client=first, after_stage=signal) == 130
    assert first.opens == first.closes == 1 and not out.exists()
    staged = metrics(out, TARGET, requested=slot)
    assert staged['state'] == 'interrupted' and staged['staged_count'] == 142
    unchanged = worker.side(out, 'observations').read_bytes()
    receipt = json.loads(worker.side(out, 'checkpoint').read_text())['receipt']
    body_path = Path(receipt['source']['path'])
    saved = body_path.stat().st_mtime_ns
    second = Transport()
    assert worker.capture(worker.parser().parse_args(command), client=second) == 0
    assert second.opens == second.closes == 0
    assert body_path.stat().st_mtime_ns == saved
    assert worker.side(out, 'observations').read_bytes() == unchanged
    assert json.loads(worker.side(out, 'checkpoint').read_text())['receipt'] == receipt
    result = metrics(out, TARGET, requested=slot)
    assert result['accepted'] and result['menu_complete'] and not result['restaurant_complete']
    assert metrics(out, TARGET, requested=slot, age=1e-12)['state'] == 'stale'


def test_new_wrong_version_and_schema_failures_do_not_reuse_old_success(run, monkeypatch):
    out, slot, command, body, browser = run
    assert worker.capture(worker.parser().parse_args(command), client=Transport()) == 0
    original = out.read_bytes()
    prepare = browser.prepare

    def wrong_version(self, **kwargs):
        identity, headers, context, capability = prepare(self, **kwargs)
        return identity, dict(headers, Accept='application/json'), context, capability

    monkeypatch.setattr(browser, 'prepare', wrong_version)
    assert worker.capture(worker.parser().parse_args(command), client=Transport()) == 2
    result = metrics(out, TARGET, requested=slot)
    assert result['target_failure']['reason'] == 'wrong_api_version_or_channel' and not result['accepted']
    assert not result['unproductive'] and out.read_bytes() == original

    monkeypatch.setattr(browser, 'prepare', prepare)
    body['modifiers'][0]['nested_groups'] = ['unverified']
    assert worker.capture(worker.parser().parse_args(command), client=Transport()) == 2
    result = metrics(out, TARGET, requested=slot)
    assert result['target_failure']['reason'] == 'unsupported_menu_schema' and not result['accepted']
    assert not result['unproductive'] and out.read_bytes() == original


def test_transient_retry_uses_one_open_browser_when_the_tab_survives(run, monkeypatch):
    out, slot, command, _, browser = run
    get = browser.get
    calls = []

    def transient_then_success(self, url, headers):
        calls.append(url)
        if len(calls) == 1:
            raise requests.ConnectionError()
        return get(self, url, headers)

    monkeypatch.setattr(browser, 'get', transient_then_success)
    client = Transport()
    assert worker.capture(worker.parser().parse_args(command), client=client) == 0
    report = metrics(out, TARGET, requested=slot)['latest_attempt']
    assert [row['outcome'] for row in report['attempts']] == ['failure', 'success']
    assert client.opens == client.closes == 1


def test_rejected_context_and_preserved_native_body_bindings(run, monkeypatch):
    out, slot, command, _, browser = run
    real_state = browser.state

    def bad_state(self):
        native = real_state(self)
        return dict(native, delivery=True)
    monkeypatch.setattr(browser, 'state', bad_state)
    assert worker.capture(worker.parser().parse_args(command), client=Transport()) == 2
    assert metrics(out, TARGET, requested=slot)['target_failure']['reason'] == 'pickup_unverified'


def test_discovery_filters_wrong_hosts_and_deduplicates_locations(tmp_path):
    manifest = tmp_path / 'targets.json'
    row = {'ordering_url': URL, 'city': TARGET.city, 'street': TARGET.street, 'name': TARGET.name}
    manifest.write_text(json.dumps({'provider': 'chownow', 'targets': [
        row, row.copy(), dict(row, ordering_url=URL.replace('www.chownow.com', 'example.org')),
        dict(row, ordering_url=URL.replace('24865', '19893'), result='permanently_closed')]}))
    assert discover(manifest) == [TARGET]
    assert discover(manifest)[0].key == '17390/24865/google_cn_marketplace'


def test_empty_preview_remains_diagnostic_and_does_not_poison_profile(run, monkeypatch):
    out, slot, command, body, browser = run
    prepare = browser.prepare
    body.clear()

    def preview(self, **kwargs):
        identity, headers, context, capability = prepare(self, **kwargs)
        return identity, headers, dict(context, kind='preview'), capability

    monkeypatch.setattr(browser, 'prepare', preview)
    assert worker.capture(worker.parser().parse_args(command), client=Transport()) == 2
    result = metrics(out, TARGET, requested=slot)
    assert result['failure_kind'] == 'empty_preview' and not result['accepted']
    assert not result['unproductive'] and not result['target_failure'] and not out.exists()
    assert result['latest_attempt']['context']['kind'] == 'preview'


def test_exhausted_browser_failure_is_profile_health_evidence(run, monkeypatch):
    out, slot, command, _, _ = run

    def unavailable(*_):
        raise requests.ConnectionError('injected transport unavailable')

    client = Transport()
    monkeypatch.setattr(client, 'open_tab', unavailable)
    assert worker.capture(worker.parser().parse_args(command), client=client) == 2
    result = metrics(out, TARGET, requested=slot)
    assert result['failure_kind'] == 'browser_transport_error' and result['unproductive']
    assert not result['target_failure']


def test_fleet_adapter_defaults_and_session_location_geo_mode(tmp_path, monkeypatch):
    import argparse
    import orchestrate_chownow_harvests as orch

    parser = argparse.ArgumentParser()
    orch.add_options(parser)
    parsed = parser.parse_args([])
    assert parsed.chownow_limit_items == 0

    # Continuous fleet runs (--run without --once) must be permitted.
    args = argparse.Namespace(
        run=True, status=False, once=False, clear_blocked_work=False,
        output_dir=tmp_path, chownow_targets=tmp_path / 'targets.json',
        chownow_pickup_at=None, chownow_max_age_hours=24.0, chownow_limit_items=0,
        chownow_require_headed=False,
    )
    provider = orch.provider_adapter(args)
    assert provider.name == 'chownow' and provider.modes == ('pickup',)

    # Nullable lat/lon/timezone in manifests fall back to Detroit defaults.
    manifest = tmp_path / 'targets.json'
    manifest.write_text(json.dumps({'provider': 'chownow', 'targets': [
        {'name': TARGET.name, 'city': TARGET.city, 'street': TARGET.street,
         'ordering_url': URL, 'latitude': None, 'longitude': None, 'timezone': None},
    ]}))
    discovered = discover(manifest)
    assert discovered == [TARGET]

    # Worker must use session-location so it does not 409-conflict with proxy-locked fleet profiles.
    seen_geo_modes = []

    class RecordingClient:
        def __init__(self, server, user_id, proxy, *, geo_mode=None):
            seen_geo_modes.append(geo_mode)

    monkeypatch.setattr(orch, 'resolve_profile', lambda *_: {
        'CAMOFOX_PROXY_KIND': 'static', 'CAMOFOX_PROXY_HOST': '127.0.0.1',
        'CAMOFOX_PROXY_PORT': '8080', 'CAMOFOX_PROXY_USERNAME': 'u', 'CAMOFOX_PROXY_PASSWORD': 'p',
    })
    monkeypatch.setattr(orch, 'CamoufoxRestClient', RecordingClient)
    monkeypatch.setattr(orch, 'capture', lambda configured, client=None: 0)
    pool = tmp_path / 'pool.json'
    pmap = tmp_path / 'map.json'
    sec = tmp_path / 'sec.env'
    pool.write_text('{}')
    pmap.write_text('{}')
    sec.write_text('')
    done = tmp_path / 'job.done.json'
    out = output_path(tmp_path, TARGET, None)
    wargs = argparse.Namespace(
        profile='test-profile', target_json=json.dumps({
            'name': TARGET.name, 'city': TARGET.city, 'street': TARGET.street,
            'ordering_url': URL, 'timezone': TARGET.timezone,
            'latitude': TARGET.latitude, 'longitude': TARGET.longitude,
        }),
        run_id='abc123', output=out, done_file=done, pool=pool, profile_map=pmap,
        secrets=sec, age=24.0, limit=0, pickup_at=None, require_headed=False,
    )
    orch.worker(wargs)
    assert seen_geo_modes == ['session-location']
