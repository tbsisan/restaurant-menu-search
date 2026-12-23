from pathlib import Path
import json
import pytest
from orchestrate_ezordernow_harvests import *
from scrape_ezordernow_menu import scrape, classify
from test_ezordernow_worker import args, Client, Browser, URL


def target():
    return EzOrderNowTarget('Crafty Crab Allen Park', 'Allen Park', URL, '1884', '801884')


def test_saved_targets_canonical_identity_provenance_and_output_scope(tmp_path):
    f = tmp_path / 'targets.json'
    f.write_text(json.dumps({'schema_version': 1, 'targets': [
        {'name': 'Crafty Crab Allen Park', 'city': 'Allen Park', 'ordering_url': URL + '?source=google'},
        {'name': 'Crafty Crab Allen Park', 'city': 'Allen Park', 'ordering_url': URL,
         'expected_restaurant_id': 1884, 'expected_merchant_id': 801884}]}))
    ts = discover_targets([f])
    assert len(ts) == 1 and ts[0].key == target().key
    assert ts[0].expected_restaurant_id == '1884' and ts[0].expected_merchant_id == '801884'
    assert len(ts[0].provenance) == 2
    assert batch_path(tmp_path, target()).parent.name == 'pickup'
    with pytest.raises(EzOrderNowError): batch_path(tmp_path, target(), 'delivery')


def test_current_failed_attempt_never_uses_older_success_as_acceptance(tmp_path):
    a = args(tmp_path)
    cap = scrape(a, Client(), browser_class=Browser)
    m = harvest_metrics(a.output, target())
    assert m['accepted'] and m['menu_complete'] and m['successful'] == 86
    Path(str(a.output) + '.attempts.json').write_text(json.dumps({'platform': 'ezordernow',
        'source_url': URL, 'run_id': 'new-failed', 'status': 'failed', 'started_at': now(),
        'diagnostic': {'kind': 'source_data_rejected'}}))
    m = harvest_metrics(a.output, target(), run_id='new-failed')
    assert m['successful'] == 86 and not m['accepted'] and not m['menu_complete']
    assert m['target_failure'] and not m['unproductive']
    assert life.validate_publication(cap)['catalog']['items']


def test_wrong_expected_identity_fails_target_and_not_profile(tmp_path):
    a = args(tmp_path); scrape(a, Client(), browser_class=Browser)
    m = harvest_metrics(a.output, EzOrderNowTarget('Foreign', 'Allen Park', URL, '99999', '801884'))
    assert m['state'] == 'damaged' and m['target_failure'] and not m['unproductive']


def test_explicit_bulk_provider_ignores_item_sampling_and_force_refresh_is_opt_in(tmp_path):
    f = tmp_path / 'targets.json'
    f.write_text(json.dumps({'schema_version': 1, 'targets': [{'name': 'Crafty Crab Allen Park',
        'city': 'Allen Park', 'ordering_url': URL, 'expected_restaurant_id': '1884', 'expected_merchant_id': '801884'}]}))
    a = parser().parse_args(['--restaurants', str(f), '--output-dir', str(tmp_path / 'out'), '--ezordernow-cohort-only'])
    assert provider_adapter(a).name == 'ezordernow'
    assert a.ezordernow_max_source_requests == 4
    assert not a.ezordernow_force_fresh


def test_new_context_failure_keeps_its_domain_when_older_publication_is_invalid(tmp_path):
    a = args(tmp_path); cap = scrape(a, Client(), browser_class=Browser)
    cap['observed_availability']['restaurant_open'] = False
    a.output.write_text(json.dumps(cap))
    Path(str(a.output) + '.attempts.json').write_text(json.dumps({'platform': 'ezordernow',
        'source_url': URL, 'run_id': 'closed-later', 'status': 'failed', 'started_at': now(),
        'diagnostic': {'kind': 'fulfillment_unverified'}}))
    m = harvest_metrics(a.output, target(), run_id='closed-later')
    assert not m['accepted'] and m['successful'] == 86
    assert m['failure_kind'] == 'fulfillment_unverified' and m['failure_effect'] == 'neutral'
