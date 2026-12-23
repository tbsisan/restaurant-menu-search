from pathlib import Path
import json
import pytest
import requests
from orchestrate_dinevate_harvests import *
from scrape_dinevate_menu import scrape, classify
from test_dinevate_worker import args, Client, Browser, URL


def target():
    return DinevateTarget('Seminole Subs', 'Dunedin', URL, restaurant_id(URL))


def test_discovery_aliases_maintenance_and_conflicting_location(tmp_path):
    p = tmp_path / 'targets.json'
    p.write_text(json.dumps({'schema_version': 1, 'targets': [
        {'name': 'Seminole Subs', 'city': 'Dunedin', 'provider': 'Dinevate', 'ordering_url': URL,
         'expected_restaurant_id': restaurant_id(URL), 'verified_aliases': [URL.replace('seminolesubs.com', 'alias.example')]},
        {'name': 'Bene', 'city': 'Southgate', 'result': 'maintenance', 'ordering_url': URL.replace('cml9weet90001acbk2kqovmhl', 'other')}
    ]}))
    targets = discover_targets([p])
    assert len(targets) == 1 and targets[0].key == target().key
    assert batch_path(tmp_path, target()) == tmp_path / 'pickup' / (digest(URL) + '.json')
    with pytest.raises(DinevateError):
        DinevateTarget('Wrong', 'Dunedin', URL, 'foreign')


def test_new_failure_cannot_be_masked_by_fresh_old_success(tmp_path):
    a = args(tmp_path)
    cap = scrape(a, Client(), browser_class=Browser)
    m = harvest_metrics(a.output, target())
    assert m['accepted'] and m['successful'] == 73 and m['acquisition_ready']
    Path(str(a.output) + '.attempts.json').write_text(json.dumps({
        'platform': 'dinevate', 'source_url': URL, 'run_id': 'new', 'started_at': now(),
        'status': 'failed', 'diagnostic': {'kind': 'unsupported_source'}}))
    m = harvest_metrics(a.output, target(), run_id='new')
    assert m['successful'] == 73 and not m['accepted'] and m['failure_effect'] == 'target'
    assert life.validate_publication(cap)


def test_wrong_target_or_attempt_is_evidence_failure(tmp_path):
    a = args(tmp_path)
    scrape(a, Client(), browser_class=Browser)
    Path(str(a.output) + '.attempts.json').write_text(json.dumps({'platform': 'foreign', 'source_url': URL, 'status': 'partial'}))
    m = harvest_metrics(a.output, target())
    assert m['state'] == 'damaged' and m['failure_effect'] == 'target' and not m['unproductive']


@pytest.mark.parametrize('status,expected,retry', [(429, 'source_transport_error', True),
    (503, 'source_transport_error', True), (401, 'source_auth_error', False),
    (403, 'source_auth_error', False), (404, 'source_data_rejected', False)])
def test_source_failure_domains(status, expected, retry):
    e = DinevateError('source_http_error'); e.http_status = status
    d = classify(e, 'catalog_get')
    assert d['kind'] == expected and d['retryable'] is retry
    assert failure_effect(d['kind']) != 'profile'


@pytest.mark.parametrize('status,message,expected', [
    (429, 'Session capacity', 'browser_capacity_unavailable'),
    (409, 'Unknown or stale snapshot reference', 'interaction_unverified'),
    (409, 'Session configuration does not match', 'browser_configuration_error'),
    (504, 'Browser operation timed out; session retained', 'interaction_unverified')])
def test_service_capacity_and_native_action_failures_do_not_penalize_proxy(status, message, expected):
    response = requests.Response(); response.status_code = status
    response._content = json.dumps({'error': message}).encode()
    error = requests.HTTPError(response=response)
    d = classify(error, 'native_prepare')
    assert d['kind'] == expected and failure_effect(d['kind']) == 'neutral'


def test_explicit_delivery_rejected_and_force_refresh_ignores_completion_only(monkeypatch):
    import orchestrate_dinevate_harvests as fleet
    a = parser().parse_args(['--mean-per-section','1','--average-concurrency','1','--once'])
    monkeypatch.setattr(fleet,'harvest_metrics',lambda *args,**kw:{'accepted':True,'menu_complete':True})
    assert provider_adapter(a).completed([target()]) == {(target().key,'pickup')}
    a.dinevate_force_refresh = True
    assert provider_adapter(a).completed([target()]) == set()
    a.order_mode = 'delivery'
    with pytest.raises(DinevateError,match='unsupported_order_mode'):provider_adapter(a)
