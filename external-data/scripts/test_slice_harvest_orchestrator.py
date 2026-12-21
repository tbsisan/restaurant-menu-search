"""Slice fleet contract with real receipt replay and synthetic browser fixtures."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import menu_harvest_orchestrator_core as core
from menu_capture_storage import atomic_json
import orchestrate_menu_harvests as fleet
import orchestrate_slice_harvests as adapter
import scrape_slice_menu as scraper
from test_slice_worker import Browser, URL, args as capture_args


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr('time.sleep', lambda _: None)


def target(**extra):
    return adapter.SliceTarget("Andy's Pizza", 'Southgate', URL, **extra)


def cohort(path, rows):
    atomic_json(path, {'schema_version': 1, 'targets': rows})
    return path


@pytest.fixture
def saved(tmp_path):
    scraper.scrape(capture_args(tmp_path, '--run-id', 'older'), Browser())
    return tmp_path/'pickup/capture.json'


def worker_args(tmp_path, output=None):
    a = adapter.parser().parse_args(['--_worker', '--target-json', json.dumps(target(expected_shop_id='42848').__dict__),
        '--profile-id', 'fixture-profile', '--mode', 'pickup', '--run-id', 'current',
        '--slice-item-id', '1000310047',
        '--output', str(output or tmp_path/'pickup/out.json'), '--done-file', str(tmp_path/'done.json')])
    for key in ('pool', 'profile_map'):
        p = tmp_path/(key+'.json'); atomic_json(p, {}); setattr(a, key, p)
    a.secrets = tmp_path/'secrets.env'; a.secrets.write_text('')
    return a


def test_saved_discovery_uses_actual_urls_and_hashes(tmp_path):
    html = tmp_path/'links.html'; html.write_text(f'<a href="{URL}?utm_source=test">Menu</a>')
    import hashlib
    evidence = {'path': str(html), 'sha256': hashlib.sha256(html.read_bytes()).hexdigest()}
    p = cohort(tmp_path/'targets.json', [
        {'name': "Andy's", 'city': 'Southgate', 'ordering_url': URL, 'link_evidence': evidence},
        {'name': 'Alias', 'city': 'Southgate', 'ordering_urls': [URL.replace('slicelife.com', 'www.slicelife.com')+'?ref=google']},
        {'name': 'Mention only', 'city': 'Detroit', 'providers': ['Slice']},
        {'name': 'Other provider', 'city': 'Detroit', 'pos_url': 'https://www.clover.com/online-ordering/test'}])
    values = adapter.discover_targets([p, p])
    assert len(values) == 1
    assert values[0].aliases == ('Alias',)
    assert len(values[0].provenance) == 2
    assert values[0].provenance[0]['link_evidence'] == evidence
    html.write_text('<a href="https://example.com">wrong</a>')
    with pytest.raises(ValueError): adapter.discover_targets([p])


def test_link_evidence_must_contain_exact_target(tmp_path):
    from menu_capture_storage import atomic_write
    evidence = atomic_write(tmp_path/'page.html', b'<a href="https://example.com">unrelated</a>')
    p = cohort(tmp_path/'targets.json', [{'name': 'Example', 'city': 'Southgate', 'ordering_url': URL, 'link_evidence': evidence}])
    with pytest.raises(ValueError, match='missing from hashed'): adapter.discover_targets([p])


def test_closed_and_conflicting_identity_not_dispatchable(tmp_path):
    rows = [{'name': 'Example', 'city': 'Southgate', 'ordering_url': URL, 'expected_shop_id': '42848'}]
    p = cohort(tmp_path/'targets.json', rows+[dict(rows[0], result='permanently_closed')])
    assert adapter.discover_targets([p]) == []
    cohort(p, rows+[dict(rows[0], expected_shop_id='123')])
    with pytest.raises(ValueError, match='Conflicting'): adapter.discover_targets([p])
    cohort(p, rows+[dict(rows[0], ordering_url=URL.replace('andy-s-pizza-subs-southgate', 'different-restaurant'))])
    with pytest.raises(ValueError, match='Multiple Slice URLs'): adapter.discover_targets([p])
    cohort(p, rows+[dict(rows[0], name='Renamed', result='permanently_closed')])
    assert adapter.discover_targets([p]) == []


def test_default_targets_are_evidence_backed():
    values = adapter.discover_targets([adapter.DEFAULT_TARGETS, adapter.DEFAULT_SUPPLEMENTS])
    assert len(values) == 5
    assert all(t.provenance[0]['link_evidence'] for t in values)


def test_output_lookup_reuses_alias_and_refuses_multiple_streams(saved):
    root = saved.parent.parent
    assert adapter.batch_path(root, target()) == saved
    assert adapter.batch_path(root, adapter.replace(target(), name='Renamed')) == saved
    atomic_json(saved.parent/'second.json.attempts.json', {'platform': 'slice', 'source_url': URL, 'order_mode': 'pickup'})
    with pytest.raises(ValueError, match='Multiple Slice outputs'): adapter.batch_path(root, target())


def test_damaged_canonical_and_alias_are_preserved(tmp_path, saved):
    canonical = adapter.batch_path(tmp_path/'new', target())
    canonical.parent.mkdir(parents=True); canonical.write_text('{')
    assert adapter.batch_path(tmp_path/'new', target()) == canonical
    assert adapter.harvest_metrics(canonical, target())['state'] == 'damaged'
    saved.write_text('{')
    assert adapter.batch_path(saved.parent.parent, target()) == saved  # valid identifying sidecars
    assert adapter.harvest_metrics(saved, target())['failure_effect'] == 'target'


def test_valid_partial_is_progress_never_menu_completion(saved):
    m = adapter.assess_attempt(saved, target(), 'older', 0)
    assert m['accepted'] and m['batch_complete'] and m['new_successful'] == 1
    assert m['successful'] == 1 and m['pending_products'] == m['inventory_products']-1
    assert not any(m[k] for k in ('artifact_complete', 'menu_complete', 'restaurant_complete', 'unproductive'))
    foreign = adapter.assess_attempt(saved, target(), 'another-worker', 0)
    assert not foreign['accepted'] and foreign['new_successful'] == 0
    a = adapter.parser().parse_args(['--restaurants', str(cohort(saved.parent.parent/'targets.json', [target().__dict__])),
        '--slice-cohort-only', '--output-dir', str(saved.parent.parent)])
    assert adapter.provider_adapter(a).completed([target()]) == set()


def test_new_failed_attempt_cannot_reuse_old_success(saved):
    adapter.record_worker_failure(saved, target(), 'new', core.iso(), 'worker_process_failed')
    m = adapter.assess_attempt(saved, target(), 'new', 1)
    assert not m['accepted'] and m['new_successful'] == 0
    assert m['successful'] == 1 and m['capture_run_id'] == 'older'
    assert adapter.assess_attempt(saved, target(), 'new', 0)['accepted'] is False
    assert not m['unproductive']


def test_rejected_or_tampered_receipts_cannot_report_success(saved):
    c = json.loads(saved.read_text()); c['result'][0]['name'] = 'Changed'
    atomic_json(saved, c)
    m = adapter.assess_attempt(saved, target(), 'older', 0)
    assert not m['accepted'] and m['state'] == 'damaged'
    assert m['target_failure'] == {'reason': 'evidence_invalid'} and not m['unproductive']


@pytest.mark.parametrize('kind,effect', [('browser_rate_limited', 'profile'), ('proxy_verification_error', 'profile'),
    ('unsupported_menu_structure', 'target'), ('data_rejected', 'target'), ('local_storage_error', 'target'),
    ('fulfillment_unverified', 'neutral'), ('interaction_unverified', 'neutral'), ('route_configuration_error', 'neutral'),
    ('interrupted', 'neutral'), ('worker_process_failed', 'neutral')])
def test_failure_classification(tmp_path, kind, effect):
    output = tmp_path/'pickup/out.json'
    adapter.record_worker_failure(output, target(), 'current', core.iso(), kind)
    m = adapter.assess_attempt(output, target(), 'current', 1)
    assert m['failure_effect'] == effect and m['unproductive'] == (effect == 'profile')
    assert bool(m['target_failure']) == (effect == 'target')


def test_missing_route_never_launches_child(tmp_path, monkeypatch):
    a = worker_args(tmp_path)
    monkeypatch.setattr(adapter, 'run_scraper', lambda *a, **k: pytest.fail('child launched without route'))
    assert adapter.worker(a) == 5
    done = json.loads(Path(a.done_file).read_text())
    assert done['metrics']['failure_kind'] == 'route_configuration_error'
    assert not done['unproductive'] and done['target_failure'] is None


def test_worker_forwards_route_and_uses_current_proof(tmp_path, monkeypatch):
    a = worker_args(tmp_path)
    a.slice_latitude, a.slice_longitude, a.slice_timezone = 40.64, -74.01, 'America/New_York'
    monkeypatch.setenv('CAMOUFOX_PROXY_SESSION_CODE', 'parent')
    monkeypatch.setenv('CAMOFOX_PROXY_PASSWORD', 'parent')
    monkeypatch.setenv('CAMOUFOX_USER_ID', 'parent')
    monkeypatch.setattr(adapter, 'resolve_profile', lambda *a: {'CAMOFOX_PROXY_HOST': 'fixture', 'CAMOFOX_PROXY_PORT': '8000',
        'CAMOFOX_PROXY_USERNAME': 'fixture', 'CAMOFOX_PROXY_PASSWORD': 'fixture', 'CAMOFOX_USER_ID': 'fixture-profile'})
    def child(command, *, env):
        assert not any(k.startswith('CAMOFOX_') for k in env)
        assert 'CAMOUFOX_PROXY_SESSION_CODE' not in env
        assert env['CAMOUFOX_USER_ID'] == 'fixture-profile' and env['CAMOUFOX_PROXY_HOST'] == 'fixture'
        child_args = scraper.parser().parse_args(command[2:])
        assert child_args.expected_shop_id == '42848' and child_args.user == 'fixture-profile'
        assert child_args.latitude == a.slice_latitude
        browser = Browser()
        scraper.scrape(child_args, browser)
        assert browser.open_calls[0][1:] == (40.64, -74.01, 'America/New_York')
        return 0
    monkeypatch.setattr(adapter, 'run_scraper', child)
    assert adapter.worker(a) == 0
    done = json.loads(Path(a.done_file).read_text())
    assert done['metrics']['accepted'] and done['metrics']['run_id'] == 'current'
    assert not done['metrics']['artifact_complete'] and not done['unproductive']


def test_exit_zero_without_capture_is_failed_and_old_output_not_overwritten(tmp_path, saved, monkeypatch):
    a = worker_args(tmp_path, saved)
    original = saved.read_bytes()
    monkeypatch.setattr(adapter, 'resolve_profile', lambda *a: {'CAMOFOX_PROXY_HOST': 'fixture', 'CAMOFOX_PROXY_PORT': '8000',
        'CAMOFOX_PROXY_USERNAME': 'fixture', 'CAMOFOX_PROXY_PASSWORD': 'fixture'})
    monkeypatch.setattr(adapter, 'run_scraper', lambda *a, **k: 0)
    assert adapter.worker(a) == 2
    assert saved.read_bytes() == original
    done = json.loads(Path(a.done_file).read_text())
    assert not done['metrics']['accepted'] and done['metrics']['successful_after'] == 1


def test_launch_forwards_scheduler_profile_output_and_options(tmp_path, monkeypatch):
    a = worker_args(tmp_path); a.output_dir = tmp_path/'outputs'; a.log_dir = tmp_path/'logs'
    a.slice_item_id = '1000310047'; a.slice_latitude = 40.7
    commands = []
    monkeypatch.setattr(adapter.subprocess, 'Popen', lambda c, **k: commands.append(c) or SimpleNamespace(pid=123))
    state = core.default_state()
    job = adapter.launch_worker(profile_id='chosen', target=target(), mode='pickup', mean_per_section=7, args=a, state=state)
    forwarded = adapter.parser().parse_args(commands[0][2:])
    assert forwarded.profile_id == ['chosen'] and forwarded.slice_item_id == a.slice_item_id
    assert forwarded.slice_latitude == 40.7 and Path(forwarded.output).parent.name == 'pickup'
    assert job['worker_scope'] == 'persistent_batch' and not job['sampling_applied']
    assert state['jobs'][job['job_id']] == job


def test_slice_stays_opt_in_and_now_allows_resumable_dispatch():
    defaults = fleet.parser().parse_args([])
    assert 'slice' not in defaults.providers
    a = fleet.parser().parse_args(['--providers', 'slice', '--run'])
    adapter.provider_adapter(a)
    a.once = True
    p = adapter.provider_adapter(a)
    assert p.name == 'slice' and p.modes == ('pickup',)  # mixed default order-mode=both


def test_mixed_registration_reaches_shared_dispatch(tmp_path, monkeypatch):
    a = fleet.parser().parse_args(['--providers', 'slice', '--output-dir', str(tmp_path), '--once'])
    def dispatch(args, providers, **kwargs):
        assert kwargs == {'namespaced': True}
        assert len(providers) == 1 and providers[0].name == 'slice'
        assert providers[0].output_path(target(), 'pickup').parent == tmp_path/'slice/pickup'
        return 17
    monkeypatch.setattr(fleet, 'run_dispatch', dispatch)
    assert fleet.scheduler(a) == 17


@pytest.mark.parametrize('flags', [['--slice-request-delay', '4', '2'], ['--slice-retry-delay', 'nan', '4'],
    ['--slice-latitude', '100'], ['--slice-max-request-attempts', '0']])
def test_invalid_settings_rejected_before_dispatch(flags):
    with pytest.raises(ValueError): adapter.provider_adapter(fleet.parser().parse_args(['--providers', 'slice', *flags]))


def test_damaged_evidence_not_overwritten_by_worker(tmp_path, saved, monkeypatch):
    a = worker_args(tmp_path, saved)
    saved.write_text('{')
    report = Path(str(saved)+'.attempts.json'); original = report.read_bytes()
    monkeypatch.setattr(adapter, 'run_scraper', lambda *a, **k: pytest.fail('damaged evidence launched'))
    assert adapter.worker(a) == 3
    assert report.read_bytes() == original and saved.read_text() == '{'
    done = json.loads(Path(a.done_file).read_text())
    assert not done['unproductive'] and done['target_failure']['reason'] == 'evidence_invalid'


def test_scheduler_worker_scraper_and_reap_with_synthetic_browser(tmp_path, monkeypatch):
    """Actual shared loop and worker entry points; only transport/browser faked."""
    cohort_path = cohort(tmp_path/'targets.json', [target(expected_shop_id='42848').__dict__])
    pool, mapping, secrets = tmp_path/'pool.json', tmp_path/'profiles.json', tmp_path/'secrets.env'
    atomic_json(pool, {'providers': {'fixture': {'kind': 'static', 'auth': {
        'username_env': 'SLICE_TEST_USER', 'password_env': 'SLICE_TEST_PASS'}, 'endpoints': [
        {'id': 'fixture-route', 'host': 'fixture', 'port': 8000}]}}})
    atomic_json(mapping, {'profiles': [{'profile_id': 'fixture-profile', 'route_id': 'fixture-route'}]})
    secrets.write_text('SLICE_TEST_USER=fixture\nSLICE_TEST_PASS=fixture\n')
    a = fleet.parser().parse_args(['--providers', 'slice', '--restaurants', str(cohort_path), '--slice-cohort-only',
        '--slice-item-id', '1000310047',
        '--profile-id', 'fixture-profile', '--pool', str(pool), '--profile-map', str(mapping), '--secrets', str(secrets),
        '--output-dir', str(tmp_path/'outputs'), '--state', str(tmp_path/'state.json'), '--log-dir', str(tmp_path/'logs'),
        '--mean-per-section', '1', '--average-concurrency', '1', '--run', '--once'])
    monkeypatch.setattr(core, 'is_official_backend', lambda *_: True)
    monkeypatch.setattr(core, 'profile_tabs', lambda *a, **k: [])
    def child(command, **kwargs):
        scraper.scrape(scraper.parser().parse_args(command[2:]), Browser())
        return 0
    launches = []
    def spawn(command, **kwargs):
        launches.append(command)
        assert adapter.worker(adapter.parser().parse_args(command[2:])) == 0
        return SimpleNamespace(pid=123456)
    monkeypatch.setattr(adapter, 'run_scraper', child)
    monkeypatch.setattr(adapter.subprocess, 'Popen', spawn)
    assert fleet.scheduler(a) == 0
    state = core.read_state(a.state)
    assert len(state['jobs']) == 1
    job = next(iter(state['jobs'].values()))
    assert job['provider'] == 'slice' and job['target_key'].startswith('slice:mi/')
    assert job['proxy_route_id'] == 'fixture-route'
    assert fleet.scheduler(a) == 0  # reaps; cooldown prevents repeated capture
    state = core.read_state(a.state)
    assert len(launches) == len(state['history']) == 1 and not state['jobs']
    assert state['paused_profiles'] == state['blocked_work'] == {}
    done = state['history'][0]
    assert done['status'] == 'finished' and done['worker_metrics']['batch_complete']
    assert not done['worker_metrics']['menu_complete']
    assert done['worker_metrics']['pending_products'] > 0


@pytest.mark.parametrize('timeout', [False, True])
def test_child_interruption_is_forwarded_and_cleanup_is_bounded(monkeypatch, timeout):
    class Child:
        calls = 0
        terminated = killed = False
        def wait(self, timeout=None):
            self.calls += 1
            if self.calls == 1: raise KeyboardInterrupt
            if self.calls == 2 and slow: raise adapter.subprocess.TimeoutExpired('fixture', timeout)
            return 130
        def terminate(self): self.terminated = True
        def kill(self): self.killed = True
    slow = timeout; child = Child()
    monkeypatch.setattr(adapter.subprocess, 'Popen', lambda *a, **k: child)
    with pytest.raises(KeyboardInterrupt): adapter.run_scraper(['fixture'], env={})
    assert child.terminated and child.killed == timeout


def test_worker_done_file_counts_progress_saved_before_interruption(tmp_path, monkeypatch):
    a = worker_args(tmp_path)
    monkeypatch.setattr(adapter, 'resolve_profile', lambda *a: {'CAMOFOX_PROXY_HOST': 'fixture', 'CAMOFOX_PROXY_PORT': '8000',
        'CAMOFOX_PROXY_USERNAME': 'fixture', 'CAMOFOX_PROXY_PASSWORD': 'fixture'})
    class InterruptedFinal(Browser):
        def evaluate(self, tab, expression, **kwargs):
            if expression == 'document.documentElement.outerHTML' and not getattr(self, 'interrupted', False):
                self.interrupted = True; raise KeyboardInterrupt
            return super().evaluate(tab, expression, **kwargs)
    def child(command, **kwargs):
        scraper.scrape(scraper.parser().parse_args(command[2:]), InterruptedFinal())
    monkeypatch.setattr(adapter, 'run_scraper', child)
    assert adapter.worker(a) == 130
    done = json.loads(Path(a.done_file).read_text())
    assert done['metrics']['new_successful'] == done['metrics']['successful_after'] == 1
    assert not done['metrics']['accepted'] and not done['unproductive'] and done['target_failure'] is None


def test_failure_report_restores_attempt_clock_from_checkpoint_if_sidecar_is_missing(tmp_path, saved):
    report = Path(str(saved)+'.attempts.json'); original = json.loads(report.read_text())
    report.unlink()
    assert adapter.record_worker_failure(saved, target(), original['run_id'], original['started_at'], 'interrupted') is None
    m = adapter.harvest_metrics(saved, target())
    assert m['latest_attempt']['status'] == 'interrupted' and not m['runtime_verified']
    assert m['successful'] == 1 and not m['menu_complete']


@pytest.mark.parametrize('age', [0, float('nan')])
def test_invalid_age_configuration_does_not_launch_or_penalize_profile(tmp_path, monkeypatch, age):
    a = worker_args(tmp_path); a.slice_max_age_hours = age
    monkeypatch.setattr(adapter, 'run_scraper', lambda *a, **k: pytest.fail('invalid settings launched child'))
    assert adapter.worker(a) == 2
    done = json.loads(Path(a.done_file).read_text())
    assert done['metrics']['failure_kind'] == 'worker_configuration_error' and not done['unproductive']


def test_launch_forwards_proportional_sampling_flags_from_shared_dispatch(tmp_path, monkeypatch):
    a = worker_args(tmp_path); a.output_dir = tmp_path/'outputs'; a.log_dir = tmp_path/'logs'
    a.slice_item_id = None
    commands = []
    monkeypatch.setattr(adapter.subprocess, 'Popen', lambda c, **k: commands.append(c) or SimpleNamespace(pid=456))
    state = core.default_state()
    state['_launch_sampling'] = {'target_fraction': 0.35, 'max_per_section': 20, 'overlap_rate': 0.12}
    job = adapter.launch_worker(profile_id='chosen', target=target(), mode='pickup', mean_per_section=3.5, args=a, state=state)
    forwarded = adapter.parser().parse_args(commands[0][2:])
    assert forwarded.target_fraction == 0.35
    assert forwarded.mean_per_section is None
    assert forwarded.max_per_section == 20
    assert forwarded.overlap_rate == 0.12
    assert job['sampling_applied'] is True
    assert job['target_fraction'] == 0.35 and job['max_per_section'] == 20 and job['overlap_rate'] == 0.12


def test_worker_forwards_proportional_sampling_and_legacy_mean_to_scraper(tmp_path, monkeypatch):
    from slice_test_support import SmallBrowser, IDS
    monkeypatch.setattr(adapter, 'resolve_profile', lambda *a: {'CAMOFOX_PROXY_HOST': 'fixture', 'CAMOFOX_PROXY_PORT': '8000',
        'CAMOFOX_PROXY_USERNAME': 'fixture', 'CAMOFOX_PROXY_PASSWORD': 'fixture', 'CAMOFOX_USER_ID': 'fixture-profile'})

    # 1. Proportional sampling + max-per-section + overlap-rate
    a = worker_args(tmp_path, tmp_path/'prop/pickup/out.json')
    a.slice_item_id = None
    a.mean_per_section = None
    a.target_fraction = 0.38
    a.max_per_section = 20
    a.overlap_rate = 0.12
    a.slice_sample_seed = 42
    a.slice_request_delay = [0.0, 0.0]
    a.slice_retry_delay = [0.0, 0.0]
    seen_prop = []

    def run_prop(command, *, env):
        child_args = scraper.parser().parse_args(command[2:])
        seen_prop.append(child_args)
        scraper.scrape(child_args, SmallBrowser(ids=tuple(IDS)))
        return 0

    monkeypatch.setattr(adapter, 'run_scraper', run_prop)
    assert adapter.worker(a) == 0
    assert seen_prop[0].target_fraction == 0.38
    assert seen_prop[0].mean_per_category is None
    assert seen_prop[0].max_per_section == 20
    assert seen_prop[0].overlap_rate == 0.12
    assert seen_prop[0].sample_seed == 42
    done = json.loads(Path(a.done_file).read_text())
    assert done['metrics']['accepted'] and done['metrics']['artifact_complete']

    # 2. Legacy --mean-per-section still forwards --mean-per-category cleanly
    b = worker_args(tmp_path, tmp_path/'legacy/pickup/out.json')
    b.done_file = str(tmp_path/'done-legacy.json')
    b.slice_item_id = None
    b.mean_per_section = 1.5
    b.target_fraction = None
    b.max_per_section = None
    b.overlap_rate = 0.0
    b.slice_sample_seed = 7
    b.slice_request_delay = [0.0, 0.0]
    b.slice_retry_delay = [0.0, 0.0]
    seen_legacy = []

    def run_legacy(command, *, env):
        child_args = scraper.parser().parse_args(command[2:])
        seen_legacy.append(child_args)
        scraper.scrape(child_args, SmallBrowser(ids=tuple(IDS)))
        return 0

    monkeypatch.setattr(adapter, 'run_scraper', run_legacy)
    assert adapter.worker(b) == 0
    assert seen_legacy[0].mean_per_category == 1.5
    assert seen_legacy[0].target_fraction is None
    assert seen_legacy[0].max_per_section is None
    assert seen_legacy[0].overlap_rate == 0.0


def test_fleet_dispatch_passes_sprint32_sampling_flags_to_slice(tmp_path, monkeypatch):
    from slice_test_support import SmallBrowser, IDS
    cohort_path = cohort(tmp_path/'targets.json', [target(expected_shop_id='42848').__dict__])
    pool, mapping, secrets = tmp_path/'pool.json', tmp_path/'profiles.json', tmp_path/'secrets.env'
    atomic_json(pool, {'providers': {'fixture': {'kind': 'static', 'auth': {
        'username_env': 'SLICE_TEST_USER', 'password_env': 'SLICE_TEST_PASS'}, 'endpoints': [
        {'id': 'route-1', 'host': 'fixture-1', 'port': 8000},
        {'id': 'route-2', 'host': 'fixture-2', 'port': 8000}]}}})
    atomic_json(mapping, {'profiles': [
        {'profile_id': 'prof-1', 'route_id': 'route-1'},
        {'profile_id': 'prof-2', 'route_id': 'route-2'}]})
    secrets.write_text('SLICE_TEST_USER=fixture\nSLICE_TEST_PASS=fixture\n')
    a = fleet.parser().parse_args([
        '--providers', 'slice', '--restaurants', str(cohort_path), '--slice-cohort-only',
        '--slice-request-delay', '0', '0', '--slice-retry-delay', '0', '0',
        '--pool', str(pool), '--profile-map', str(mapping), '--secrets', str(secrets),
        '--output-dir', str(tmp_path/'outputs'), '--state', str(tmp_path/'state.json'),
        '--log-dir', str(tmp_path/'logs'),
        '--target-fraction', '0.38', '--max-per-section', '20', '--overlap-rate', '0.12',
        '--restaurant-cooldown-jitter', '-0.20', '0.50', '--max-per-provider-concurrency', '2',
        '--rotate-proxies', '--average-concurrency', '2', '--random-seed', '11', '--run', '--once',
    ])
    monkeypatch.setattr(core, 'is_official_backend', lambda *_: True)
    monkeypatch.setattr(core, 'profile_tabs', lambda *a, **k: [])
    child_parsed = []

    def child(command, **kwargs):
        parsed = scraper.parser().parse_args(command[2:])
        child_parsed.append(parsed)
        scraper.scrape(parsed, SmallBrowser(ids=tuple(IDS)))
        return 0

    def spawn(command, **kwargs):
        assert adapter.worker(adapter.parser().parse_args(command[2:])) == 0
        return SimpleNamespace(pid=654321)

    monkeypatch.setattr(adapter, 'run_scraper', child)
    monkeypatch.setattr(adapter.subprocess, 'Popen', spawn)
    assert fleet.scheduler(a) == 0
    assert len(child_parsed) == 1
    assert 0.38 * 0.8 <= child_parsed[0].target_fraction <= 0.38 * 1.2
    assert child_parsed[0].max_per_section == 20
    assert child_parsed[0].overlap_rate == 0.12
    assert fleet.scheduler(a) == 0  # Reaps and recognizes full menu completion.
    state = core.read_state(a.state)
    assert not state['jobs'] and len(state['history']) == 1
    assert state['history'][0]['status'] == 'finished'
    assert state['history'][0]['worker_metrics']['artifact_complete'] is True


@pytest.mark.parametrize('flags', [
    ['--target-fraction', '0'],
    ['--target-fraction', '1.5'],
    ['--max-per-section', '0'],
    ['--overlap-rate', '1.5'],
])
def test_invalid_sampling_settings_rejected_before_dispatch(flags):
    with pytest.raises(ValueError):
        adapter.provider_adapter(fleet.parser().parse_args(['--providers', 'slice', *flags]))
