from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import pytest
from ezordernow_contract import *
from ezordernow_data import parse_catalog
from ezordernow_browser import EzOrderNowBrowser
from scrape_ezordernow_menu import scrape, parser, classify
import ezordernow_lifecycle as life
from menu_capture_storage import atomic_json

F = Path(__file__).with_name('fixtures') / 'ezordernow'
URL = 'https://www.ezordernow.com/allen-park-seafood-crafty-crab-allen-park-801884'


class Client:
    proxy = {'server': 'http://test-proxy.invalid:80'}
    route_verified = True
    egress_evidence = {'verified': True, 'verified_at': now()}
    def __init__(self): self.closed = []
    def health(self): return True
    def open_tab(self, *args): return 'owned'
    def screenshot(self, tab): return b'test screenshot fixture'
    def close_tab(self, tab, strict=False): self.closed.append(('tab', tab, strict))
    def close_session(self, strict=False): self.closed.append(('session', strict))


class Browser(EzOrderNowBrowser):
    def prepare(self):
        self.context = {'source_schema': SCHEMA, 'source_url': self.url,
            'restaurant_id': '1884', 'merchant_id': '801884', 'currency': 'USD',
            'timezone': 'America/New_York', 'order_mode': 'pickup', 'schedule': {'kind': 'asap'}}
        if self.expected_id and str(self.expected_id) != '1884':
            raise EzOrderNowError('restaurant_identity_mismatch')
        return self.context
    def state(self):
        raw = json.loads((F / 'crafty-catalog.json').read_text())
        cat = parse_catalog(raw, URL)
        return {'url': URL, 'observed_at': now(), 'runtime_verified': True,
            'dataset': {'restaurant_id': '1884', 'url_name': URL.rsplit('/', 1)[1]},
            'restaurant': {k: raw[k] for k in ('id', 'merchant_id', 'timezone', 'type_of_service',
                'is_open', 'is_break', 'is_view_only', 'enable_preorder')},
            'cart_empty': True, 'cart_when_for': None, 'recipe_ready': True,
            'open_label': 'Open', 'dialogs': [], 'cards': [{'name': i['name'],
                'price': '$' + format(i['price_cents'] / 100, '.2f'), 'category_id': i['category_ids'][0]}
                for i in cat['items']]}
    def get(self):
        self.requests += 1
        stamp = now()
        packet = {'requested_url': 'https://www.ezordernow.com/restaurants/1884/?t=1',
            'url': 'https://www.ezordernow.com/restaurants/1884/?t=1', 'status': 200,
            'content_type': 'application/json', 'header_names': ['Accept', 'X-Requested-With', 'X-CSRF-TOKEN'],
            'recipe_basis': 'current_browser_axios_defaults_v1', 'body': (F / 'crafty-catalog.json').read_text(),
            'started_at': stamp, 'finished_at': now()}
        self.last_response = packet
        self.last_reference = self.save('source-catalog', packet)
        return packet


def args(tmp_path, run_id='one'):
    return parser().parse_args([URL, str(tmp_path / 'capture.json'), '--user', 'fake', '--run-id', run_id,
        '--request-delay', '0', '0', '--retry-delay', '0', '0'])


def test_worker_saves_validated_bulk_graph_and_reuses_original_evidence(tmp_path):
    a = args(tmp_path)
    client = Client()
    cap = scrape(a, client, browser_class=Browser)
    assert cap['complete'] and cap['completion']['successful'] == 86 and not cap['completion']['restaurant_complete']
    checked = life.validate_publication(cap)
    original = checked['acquired_at']
    assert client.closed[-2:] == [('tab', 'owned', True), ('session', True)]
    manifest = json.loads(Path(str(a.output) + '.attempts.json').read_text())['capture']
    assert 'items' not in json.loads(Path(manifest['path']).read_text())
    assert life.read(manifest) == cap
    second = scrape(args(tmp_path, 'two'), Client(), browser_class=Browser)
    assert second['bulk_reused'] and second['new_successful'] == 0 and second['receipt'] == cap['receipt']
    assert life.validate_publication(second)['acquired_at'] == original
    h = json.loads(Path(str(a.output) + '.discovery-history.json').read_text())
    assert len(h['snapshots']) == 4 and len(h['inventories']) == 1


def test_original_freshness_and_hashed_source_damage_prevent_reuse(tmp_path):
    a = args(tmp_path); cap = scrape(a, Client(), browser_class=Browser)
    checked = life.validate_publication(cap)
    future = instant(checked['acquired_at']) + timedelta(hours=25)
    with pytest.raises(EzOrderNowError, match='expired'):
        life.receipt(cap['receipt'], cap['context'], 48, future)
    rec = life.read(cap['receipt'])
    wrapper = json.loads(Path(rec['response']['path']).read_text())
    Path(wrapper['source_body']['path']).write_text('damaged-source')
    with pytest.raises(EzOrderNowError): life.validate_publication(cap)


@pytest.mark.parametrize('field,value', [('type_of_service', 3), ('is_open', 0), ('enable_preorder', 1), ('id', 9999)])
def test_rehashed_accepted_flags_cannot_override_wrong_native_context(tmp_path, field, value):
    cap = scrape(args(tmp_path), Client(), browser_class=Browser)
    rec = life.read(cap['receipt']); proof = life.read(rec['before'])
    proof['accepted'] = True; proof['native']['restaurant'][field] = value
    rec['before'] = atomic_json(tmp_path / 'altered-proof.json', proof)
    cap['receipt'] = atomic_json(tmp_path / 'altered-receipt.json', rec)
    with pytest.raises(EzOrderNowError, match='fulfillment'):
        life.validate_publication(cap)


def test_failed_negotiation_keeps_original_source_and_successful_checkpoint(tmp_path):
    a = args(tmp_path); cap = scrape(a, Client(), browser_class=Browser)
    control = tmp_path / 'control.json'
    atomic_json(control, {'schema_version': 1, 'scope': 'ezordernow_bounded_lifecycle', 'html_once': True})
    a = args(tmp_path, 'two'); a.force_fresh = True; a.validation_control = control
    with pytest.raises(EzOrderNowError, match='content_type'):
        scrape(a, Client(), browser_class=Browser)
    assert json.loads(a.output.read_text()) == cap
    attempt = json.loads(Path(str(a.output) + '.attempts.json').read_text())
    assert attempt['status'] == 'failed' and attempt['cleanup_verified']
    assert attempt['diagnostic']['injected'] is True
    assert json.loads(control.read_text())['events'][0]['original']['sha256']
    assert life.validate_publication(cap)['catalog']['items']


def test_bounded_read_retry_checkpoints_fault_before_retry(tmp_path):
    a = args(tmp_path); control = tmp_path / 'control.json'
    atomic_json(control, {'schema_version': 1, 'scope': 'ezordernow_bounded_lifecycle', 'fail_before_get': 1})
    a.validation_control = control
    cap = scrape(a, Client(), browser_class=Browser)
    work = json.loads(Path(str(a.output) + '.checkpoint.json').read_text())
    stages = [s for s in work['stages'] if s['phase'] == 'catalog_get']
    assert len(stages[-1]['attempts']) == 2 and stages[-1]['attempts'][0]['retry_planned']
    assert cap['completion']['successful'] == 86


def test_interruption_after_durable_acquisition_resumes_parsing_without_get(tmp_path, monkeypatch):
    import scrape_ezordernow_menu as worker
    real_parse = worker.parse_catalog
    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt()
    monkeypatch.setattr(worker, 'parse_catalog', interrupt)
    a = args(tmp_path)
    with pytest.raises(KeyboardInterrupt):
        scrape(a, Client(), browser_class=Browser)
    w = json.loads(Path(str(a.output) + '.checkpoint.json').read_text())
    assert w['acquisition']['response'] and not w.get('receipt')
    acquired = life.read(w['acquisition']['response'])['started_at']
    monkeypatch.setattr(worker, 'parse_catalog', real_parse)
    cap = scrape(args(tmp_path, 'two'), Client(), browser_class=Browser)
    assert cap['acquisition_reused'] and cap['completion']['successful'] == 86
    assert life.validate_publication(cap)['acquired_at'] == acquired
    attempt = json.loads(Path(str(a.output) + '.attempts.json').read_text())
    assert attempt['source_requests'] == 0


def test_unknown_material_rule_fails_current_attempt_but_preserves_good_output(tmp_path):
    good = scrape(args(tmp_path), Client(), browser_class=Browser)
    class UnknownRuleBrowser(Browser):
        def get(self):
            p = super().get()
            d = json.loads(p['body'])
            item = next(i for c in d['menu_categories'] for i in c['menu_items'] if i['id'] == 1909376)
            item['menu_option_labels'][0]['input_type'] = 7
            p['body'] = json.dumps(d)
            self.last_response = p
            self.last_reference = self.save('source-unknown-rule', p)
            return p
    a = args(tmp_path, 'two'); a.force_fresh = True
    with pytest.raises(EzOrderNowError, match='unsupported_option_rules'):
        scrape(a, Client(), browser_class=UnknownRuleBrowser)
    assert json.loads(a.output.read_text()) == good
    attempt = json.loads(Path(str(a.output) + '.attempts.json').read_text())
    assert attempt['diagnostic']['kind'] == 'unsupported_source' and attempt['cleanup_verified']
    assert attempt['progress']['successful'] < 86


@pytest.mark.parametrize('status,kind,retry', [(429,'browser_capacity_unavailable',False),
    (409,'browser_configuration_error',False),(503,'browser_transport_error',True)])
def test_rest_failure_domains(status, kind, retry):
    import requests
    response = requests.Response(); response.status_code = status
    response._content = b'{"error":"configuration problem"}'
    d = classify(requests.HTTPError(response=response), 'catalog_get')
    assert d['kind'] == kind and d['retryable'] == retry


@pytest.mark.parametrize('status,kind,retry', [(429,'source_transport_error',True),
    (503,'source_transport_error',True),(401,'source_auth_error',False),
    (403,'source_auth_error',False),(400,'source_data_rejected',False),
    (404,'source_data_rejected',False),(409,'source_data_rejected',False)])
def test_source_failure_domains(status, kind, retry):
    e = EzOrderNowError('source_http_error'); e.http_status = status
    d = classify(e, 'catalog_get')
    assert d['kind'] == kind and d['retryable'] == retry


def test_explicit_observed_availability_is_verified_against_native_facts(tmp_path):
    cap = scrape(args(tmp_path), Client(), browser_class=Browser)
    assert cap['observed_availability']['restaurant_open']
    cap['observed_availability']['restaurant_open'] = False
    with pytest.raises(EzOrderNowError, match='observed_availability'):
        life.validate_publication(cap)


def test_rest_stale_reference_is_interaction_failure_and_neutral_to_proxy():
    import requests
    from orchestrate_ezordernow_harvests import failure_effect
    response = requests.Response(); response.status_code = 409
    response._content = b'{"error":"Unknown or stale snapshot reference: old"}'
    d = classify(requests.HTTPError(response=response), 'catalog_get')
    assert d['kind'] == 'interaction_unverified' and not d['retryable']
    assert failure_effect(d['kind']) == 'neutral'


def test_unobserved_endpoint_is_source_schema_failure_not_browser_transport():
    from menu_capture_control import Pacing
    class SemanticClient:
        def evaluate(self, tab, expression, timeout=None):
            return {'source_error': 'unsupported_request_endpoint', 'observed_at': now()}
    browser = EzOrderNowBrowser(SemanticClient(), 'owned', URL, pacing=Pacing({'request': 0}))
    browser.context = {'restaurant_id': '1884'}
    with pytest.raises(EzOrderNowError) as error:
        browser.get()
    d = classify(error.value, 'catalog_get')
    assert d['kind'] == 'unsupported_source' and not d['retryable']
