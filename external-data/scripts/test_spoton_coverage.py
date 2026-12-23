"""Source/native step-6 evidence, versioned interpretation and unsupported formats."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess

import pytest

import spoton_data as data
import spoton_browser as browser
import scrape_spoton_menu as worker
import spoton_capture_storage as storage
from spoton_harvest_targets import SpotOnTarget, discover_targets
from spoton_test_support import Client, GARLIC, BREAD
from test_spoton_data import catalog, detail, load
from test_spoton_worker import run
from menu_capture_storage import load_checkpoint

F = Path(__file__).parent / 'fixtures/spoton-coverage-v2'


def fixture(name): return json.loads((F / name).read_text())


def test_curated_source_and_native_payload_hashes_and_dependency():
    provenance = fixture('provenance.json')
    for name, checksum in provenance['files'].items():
        assert hashlib.sha256((F / name).read_bytes()).hexdigest() == checksum
    for ref in provenance['external_fixture_dependencies']:
        assert hashlib.sha256((F / ref['path']).read_bytes()).hexdigest() == ref['sha256']
    responses = fixture('location-responses.json')['responses']
    assert len({r['file'] for r in responses}) == 2
    for response in responses: assert hashlib.sha256((F / response['file']).read_bytes()).hexdigest() == response['sha256']


def test_zero_maximum_is_uncapped_in_current_interpretation_and_not_an_unknown():
    parsed = detail(menu=catalog(interpretation_version=2)); group = parsed['option_groups'][1]
    expected = fixture('expected.json')['garlic']
    assert group['minimum'] == 0 and group['maximum'] is None and group['maximum_kind'] == 'unbounded'
    assert group['source_rules'] == {'minimum': 0, 'maximum': 0}
    assert parsed['options_captured'] and parsed['coverage']['rules_validated']
    assert not parsed['unresolved']
    assert sum(c['price_cents'] for c in group['choices']) == expected['addition_total_cents']
    assert parsed['price_cents'] + sum(c['price_cents'] for c in group['choices']) == expected['preview_unit_total_cents']
    assert expected['preview_quantity_two_cents'] == 2 * expected['preview_unit_total_cents']
    native = fixture('garlic-eight-native.json')['dialogs'][0]
    checked = {c['aria'] for c in native['controls'] if c['type'] == 'checkbox' and c['checked']}
    assert checked == {c['name'] for c in group['choices']} and len(checked) == 8
    assert len(fixture('garlic-clicks.json')) == 8
    source = (F / 'native-rule-module.js.txt').read_text()
    assert '0===e&&0===t?null' in source and 'Select ' in source and ' or more' in source


def test_historical_interpretation_preserves_prior_uncertainty_and_does_not_upgrade_receipts():
    old = detail(menu=catalog(interpretation_version=1))
    assert not old['options_captured'] and any(i['code'] == 'unresolved_zero_maximum' for i in old['unresolved'])
    assert 'maximum_kind' not in old['option_groups'][1]
    current = detail(menu=catalog(interpretation_version=2))
    assert current['options_captured'] and current['price_cents'] == old['price_cents']
    assert current['sub_item_groups'][0]['items'][0]['price_adjustment_cents'] == 0
    assert current['sub_item_groups'][0]['maximum_kind'] == 'bounded'


@pytest.mark.parametrize('minimum,maximum,kind,unresolved', [
    (0, 0, 'unbounded', False), (1, 0, 'unbounded', False),
    (0, 2, 'bounded', False), (2, 2, 'bounded', False),
    (0, 4, 'unresolved', True), (4, 0, 'unbounded', True)])
def test_current_limit_mapping_keeps_unverified_quantity_semantics_partial(minimum, maximum, kind, unresolved):
    # Synthetic boundary cases; not additional native restaurant examples.
    issues = []
    limits = data._limits({'min': minimum, 'max': maximum}, 3, 'synthetic', issues, interpretation_version=2)
    assert limits['maximum_kind'] == kind and bool(issues) == unresolved
    assert limits['required'] == (minimum > 0)
    assert limits['source_rules'] == {'minimum': minimum, 'maximum': maximum}
    assert limits['maximum'] == (maximum if 0 < maximum <= 3 else None)


@pytest.mark.parametrize('version', [True, 0, 3, 2.0, '2'])
def test_unknown_interpretation_versions_do_not_establish_success(version):
    with pytest.raises(ValueError, match='unsupported_interpretation_version'): catalog(interpretation_version=version)


def test_parser_upgrade_refreshes_previously_partial_receipt_and_preserves_its_history(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, 'CURRENT_INTERPRETATION_VERSION', 1)
    first, c, output = run(tmp_path, monkeypatch, item_location_id=GARLIC, run_id='old-interpretation')
    original = load_checkpoint(str(output) + '.attempts.json')['capture']; before = Path(original['path']).read_bytes()
    assert first['completion']['successful_tasks'] == 0
    monkeypatch.setattr(worker, 'CURRENT_INTERPRETATION_VERSION', 2)
    rejected = []; previous = c.mutate
    def observe(route, number, body):
        if route == 'detail': rejected.extend(load_checkpoint(str(output) + '.checkpoint.json')['reuse_rejections'])
        return previous(route, number, body) if previous else body
    c.mutate = observe
    second, _, _ = run(tmp_path, monkeypatch, c, item_location_id=GARLIC, run_id='new-interpretation')
    assert any(r['reason'] == 'parser_evidence_stale' for r in rejected)
    assert c.counts['detail'] == 2 and second['completion']['batch_complete'] and second['completion']['successful_tasks'] == 1
    assert second['interpretation_version'] == 2
    assert Path(original['path']).read_bytes() == before
    storage.validate_capture(first); storage.validate_capture(second, output=output)


def test_supported_optionless_receipt_can_migrate_interpretation_without_refetch(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, 'CURRENT_INTERPRETATION_VERSION', 1)
    first, c, output = run(tmp_path, monkeypatch, item_location_id=BREAD, run_id='old-optionless')
    monkeypatch.setattr(worker, 'CURRENT_INTERPRETATION_VERSION', 2)
    second, _, _ = run(tmp_path, monkeypatch, c, item_location_id=BREAD, run_id='new-optionless')
    assert c.counts['detail'] == 1 and second['completion']['reused_successful'] == 1
    assert second['interpretation_version'] == 2
    storage.validate_capture(first); storage.validate_capture(second, output=output)


def project_setup(page_props, url, text=''):
    script = '''const vm=require('node:vm'),fs=require('node:fs');const i=JSON.parse(fs.readFileSync(0,'utf8'));
    const context={document:{getElementById:()=>({textContent:JSON.stringify({props:{pageProps:i.props}})}),body:{innerText:i.text},querySelectorAll:()=>[]},
    location:{href:i.url,pathname:new URL(i.url).pathname}};process.stdout.write(JSON.stringify(vm.runInNewContext(i.expression,context)));'''
    result = subprocess.run(['node', '-e', script], input=json.dumps({'props': page_props, 'url': url, 'text': text, 'expression': browser.SETUP}),
                            text=True, capture_output=True, check=True)
    return json.loads(result.stdout)


def test_new_location_storefront_is_recognized_with_a_safe_projection():
    source = fixture('location-surface.json'); location = dict(source['location'], paymentTokenizationKey='synthetic-secret', email='synthetic@example.invalid')
    props = {'dehydratedState': {'queries': [{'queryKey': ['businessLocation', location['blid']], 'state': {'data': location}}]}}
    value = project_setup(props, source['url'])
    assert value['surface'] == 'location_menu_v1' and value['location'] == source['location']
    assert 'synthetic-secret' not in json.dumps(value) and 'email' not in value['location']


def test_ordering_unavailable_needs_both_the_source_flag_and_native_surface():
    source = fixture('unavailable-input.json'); props = {'dehydratedState': {'queries': [
        {'queryKey': ['merchant', source['merchant']['merchantId']], 'state': {'data': source['merchant']}}]}}
    value = project_setup(props, source['url'], source['native_text'])
    assert value['surface'] == 'ordering_unavailable' and value['merchant']['isOrderingAvailable'] is False
    assert project_setup(props, source['url'], 'A different page') is None
    props['dehydratedState']['queries'][0]['state']['data']['isOrderingAvailable'] = True
    assert project_setup(props, source['url'], source['native_text']) is None


@pytest.mark.parametrize('surface,reason,kind', [('location_menu_v1', 'unsupported_location_menu_storefront', 'unsupported_menu_structure'),
    ('ordering_unavailable', 'ordering_unavailable', 'ordering_unavailable')])
def test_unsupported_or_unavailable_sources_stop_without_capture_or_proxy_blame(tmp_path, monkeypatch, surface, reason, kind):
    c = Client(); evaluate = c.evaluate
    def read(tab, expression, **kwargs):
        return {'surface': surface, 'url': 'https://o.spoton.com/BL-7031-50F5-D4CB'} if 'SPOTON_SETUP_V1' in expression else evaluate(tab, expression, **kwargs)
    c.evaluate = read
    with pytest.raises(ValueError, match=reason): run(tmp_path, monkeypatch, c)
    p = tmp_path / 'pickup/menu.json'; report = load_checkpoint(str(p) + '.attempts.json')
    assert not p.exists() and not c.counts and report['diagnostic']['kind'] == kind
    assert storage.read(report['diagnostic']['artifact'], 'fixture-run')['surface'] == surface
    from spoton_harvest_metrics import failure_effect
    assert failure_effect(kind) == ('target' if kind == 'unsupported_menu_structure' else 'neutral')


def test_native_location_size_prices_defaults_and_future_contexts_are_not_classic_schema():
    responses = {r['label']: r for r in fixture('location-responses.json')['responses']}
    soup = json.loads((F / responses['wonton']['file']).read_text()); assert soup['id'] == '982260'
    assert soup['price'] == 379 and soup['modifierGroups'][0]['modifiers'][1]['price'] == 180
    assert soup['price'] + soup['modifierGroups'][0]['modifiers'][1]['price'] == 559
    assert all(not c['isDefault'] for g in soup['modifierGroups'] for c in g['modifiers'])
    before = fixture('wonton-native.json')['dialogs'][0]['controls']; after = fixture('wonton-quart-native.json')['dialogs'][0]['controls']
    assert all(c['aria_checked'] == 'false' for c in before if c['role'] in ('radio', 'checkbox'))
    assert next(c for c in after if c['testid'] == 'radio-button-Quart')['aria_checked'] == 'true'
    lunch = json.loads((F / responses['lunch']['file']).read_text()); dinner = json.loads((F / responses['dinner']['file']).read_text())
    assert lunch == dinner and len([r for g in lunch['menuGroups'] for r in g['menuItems']]) == 221
    assert '16%3A30' in responses['lunch']['url'] and '22%3A00' in responses['dinner']['url']
    assert '11:30 AM' in fixture('lunch-accepted.json')['header'] and '5:00 PM' in fixture('dinner-accepted.json')['header']
    assert not fixture('expected.json')['requested_time_tests']['actual_daypart_transition_observed']
    with pytest.raises(ValueError): catalog(source=lunch, interpretation_version=2)


def test_navigation_retains_the_saved_host_while_work_identity_normalizes(tmp_path):
    short = 'https://o.spoton.com/BL-7031-50F5-D4CB'
    target = SpotOnTarget('New Hunan', 'Southgate', short)
    assert target.key == 'https://order.spoton.com/BL-7031-50F5-D4CB' and target.request_url == short
    path = tmp_path / 'targets.json'; path.write_text(json.dumps({'schema_version': 1, 'targets': [target.__dict__]}))
    assert discover_targets([path])[0].request_url == short
    with pytest.raises(ValueError, match='navigation'): SpotOnTarget('New Hunan', 'Southgate', short, navigation_url='https://order.spoton.com/BL-CFED-9C78-6BFB')
