import json
from pathlib import Path

from menu_capture_storage import atomic_json
import orchestrate_menu_harvests as central
import orchestrate_olo_harvests as olo
from scrape_olo_menu import scrape
from test_olo_worker import Browser, Client, args


def target():
    return olo.targets_from([olo.DEFAULT_TARGETS], olo.DEFAULT_SUPPLEMENTS)[0]


def test_central_opt_in_discovery_and_mode_specific_output(tmp_path):
    assert 'olo' not in central.parser().parse_args([]).providers
    value = central.parser().parse_args(['--providers', 'olo', '--olo-cohort-only'])
    assert value.providers == ['olo']
    assert target().vendor_id == '73003'
    assert target().host == 'orders.logansroadhouse.com'
    assert olo.output_path(tmp_path, target(), 'pickup').parent == tmp_path / 'pickup'


def test_current_failure_does_not_inherit_old_accepted_artifact(tmp_path):
    argv = args(tmp_path)
    value = scrape(argv, client=Client(), browser_class=Browser)
    first = olo.metrics(argv.output, target(), 24, value['run']['run_id'])
    assert first['accepted'] and first['successful'] == 1 and not first['artifact_complete']
    path = Path(str(argv.output) + '.attempts.json')
    attempt = json.loads(path.read_text())
    atomic_json(path, {**attempt, 'status': 'failed', 'run_id': 'next-failed',
                      'diagnostic': {'kind': 'source_auth_error'}})
    second = olo.metrics(argv.output, target(), 24, 'next-failed')
    assert not second['accepted'] and not second['artifact_complete']
    assert second['successful'] == 1
    assert second['target_failure'] == {'reason': 'source_auth_error'}
    assert not second['unproductive']


def test_source_authentication_and_browser_exit_are_distinct():
    import requests
    from olo_data import OloError
    from scrape_olo_menu import classify

    path = Path(__file__).resolve().parents[2] / 'artifacts/olo-data-path-probe-20261117/vendor.json'
    observed = json.loads(path.read_text())
    assert observed['status'] == 403 and 'forgery' in observed['data']['error']
    source = classify(OloError('source_access_rejected'), 'initial_inventory')
    transport = classify(requests.ConnectionError('local browser transport test'), 'initial_inventory')
    assert not source['retryable'] and olo.phase_effect(source['kind']) == 'target'
    assert transport['retryable'] and olo.phase_effect(transport['kind']) == 'profile'
