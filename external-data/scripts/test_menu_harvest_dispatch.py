"""Behavioral dispatch checks: fake workers, real supervisor state; no browsers."""
import argparse
import json
import os
import random
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pytest

import menu_harvest_orchestrator_core as core
import orchestrate_doordash_harvests as dd
import orchestrate_toast_harvests as toast
import orchestrate_menu_harvests as fleet


@dataclass
class Target:
    key: str='same-source-key'
    name: str='Example'
    city: str='Detroit'


@pytest.fixture
def setup(tmp_path,monkeypatch):
    profile_map=tmp_path/'profiles.json'
    profile_map.write_text(json.dumps({'profiles':[
        {'profile_id':'a','route_id':'one'}, {'profile_id':'alias-a','route_id':'one'},
        {'profile_id':'b','route_id':'two'}]}))
    pool=tmp_path/'pool.json';secrets=tmp_path/'secrets.env'
    pool.write_text(json.dumps({'providers':{'fixture':{'kind':'static','auth':{'username_env':'TEST_USER','password_env':'TEST_PASSWORD'},'endpoints':[{'id':r,'host':'proxy.test','port':8000} for r in ('one','two')]}}}))
    secrets.write_text('TEST_USER=fixture\nTEST_PASSWORD=fixture\n')
    args=argparse.Namespace(pool=pool,secrets=secrets,state=tmp_path/'state.json',profile_map=profile_map,profile_id=['a','b'],
        run=True,status=False,unpause_profile=None,clear_blocked_work=False,
        mean_per_section=2.0,mean_per_section_jitter=.2,average_concurrency=2.0,
        same_restaurant_cooldown_hours=0,poll_seconds=.01,duration_ema_alpha=.25,
        max_unproductive_attempts=1,random_seed=4,rotate_proxies=False,continuous=True,once=True)
    monkeypatch.setattr(core,'is_official_backend',lambda *args:True)
    monkeypatch.setattr(core,'profile_tabs',lambda *args,**kwargs:[])
    return args


def provider(tmp_path,name,*,completed=None,recent=None,blocked=None):
    target=Target()
    def launch(profile,target,mode,mean,state):
        job_id=f'{name}-{len(state["jobs"])}'
        job={'job_id':job_id,'pid':os.getpid(),'profile_id':profile,
             'target_key':target.key,'target_name':target.name,'mode':mode,
             'started_at':core.iso(),'done_file':str(tmp_path/(job_id+'.done.json'))}
        state['jobs'][job_id]=job
        return job
    return core.HarvestProvider(name,('pickup',) if name=='doordash' else ('takeout',),
        load_targets=lambda:[target],completed=lambda targets:completed or set(),
        recent=lambda targets,cooldown:recent or set(),
        output_path=lambda target,mode:tmp_path/(name+'-'+mode+'.json'),
        launch=launch,blocked=(lambda targets:blocked) if blocked else None)


def test_mixed_fleet_has_one_cap_and_exclusive_profile_assignments(setup,tmp_path):
    adapters=[provider(tmp_path,'doordash'),provider(tmp_path,'toast')]
    for _ in range(3):assert core.run_dispatch(setup,adapters,namespaced=True)==0
    state=core.read_state(setup.state)
    assert len(state['jobs'])==2
    assert {j['provider'] for j in state['jobs'].values()}=={'doordash','toast'}
    assert len({j['profile_id'] for j in state['jobs'].values()})==2
    assert {j['target_key'] for j in state['jobs'].values()}=={'doordash:same-source-key','toast:same-source-key'}


def test_completed_provider_does_not_complete_other_provider(setup,tmp_path):
    adapters=[provider(tmp_path,'doordash',completed={('same-source-key','pickup')}),provider(tmp_path,'toast')]
    assert core.run_dispatch(setup,adapters,namespaced=True)==0
    job=next(iter(core.read_state(setup.state)['jobs'].values()))
    assert job['provider']=='toast'
    assert job['mode']=='takeout'


def test_reaping_failed_worker_blocks_qualified_work_and_releases_other_provider(setup,tmp_path):
    adapters=[provider(tmp_path,'doordash'),provider(tmp_path,'toast')]
    core.run_dispatch(setup,adapters,namespaced=True)
    state=core.read_state(setup.state);job=next(iter(state['jobs'].values()))
    Path(job['done_file']).write_text(json.dumps({'finished_at':core.iso(),'exit_code':1,'unproductive':True,'metrics':{'new_successful':0}}))
    core.run_dispatch(setup,adapters,namespaced=True)
    state=core.read_state(setup.state)
    assert not state['paused_profiles']
    assert state['history'][-1]['failure_scope'] == 'work'
    assert core.work_key(job['target_key'],job['mode']) in state['blocked_work']
    remaining=next(iter(state['jobs'].values()))
    assert remaining['provider']!=job['provider']


def test_profile_verification_failure_pauses_only_the_assigned_profile(setup, tmp_path):
    adapters = [provider(tmp_path, 'doordash')]
    core.run_dispatch(setup, adapters, namespaced=True)
    job, = core.read_state(setup.state)['jobs'].values()
    receipt = core.browser_worker_receipt(core.PROFILE_FAILURE_EXIT_CODE, {}, True)
    Path(job['done_file']).write_text(json.dumps(receipt))
    core.run_dispatch(setup, adapters, namespaced=True)
    state = core.read_state(setup.state)
    assert state['history'][-1]['failure_scope'] == 'profile'
    assert list(state['paused_profiles']) == [job['profile_id']]
    assert state['paused_profiles'][job['profile_id']]['reason'] == 'browser_profile_verification_failed'
    assert not state['unproductive_attempts'] and not state['blocked_work']
    replacement, = state['jobs'].values()
    assert replacement['profile_id'] != job['profile_id']
    assert replacement['target_key'] == job['target_key']


def test_timed_retry_survives_restart_and_releases_profile_and_work_at_deadline(setup, tmp_path, monkeypatch):
    now = core.utcnow().replace(microsecond=0)
    monkeypatch.setattr(core, 'utcnow', lambda: now)
    adapter = provider(tmp_path, 'doordash')
    setup.profile_id = ['a']
    assert core.run_dispatch(setup, [adapter], namespaced=True) == 0
    job, = core.read_state(setup.state)['jobs'].values()
    deadline = now + timedelta(minutes=15)
    Path(job['done_file']).write_text(json.dumps({
        'finished_at': core.iso(now), 'exit_code': 75, 'unproductive': False, 'retry_at': core.iso(deadline)}))

    # Each poll starts a fresh dispatch process from the saved state.
    assert core.run_dispatch(setup, [adapter], namespaced=True) == 0
    state = core.read_state(setup.state)
    assert not state['jobs'] and not state['paused_profiles'] and not state['blocked_work']
    assert not state['unproductive_attempts']
    assert core.active_profile_cooldowns(state)['a']['retry_at'] == core.iso(deadline)
    setup.profile_id.append('b')
    now = deadline - timedelta(seconds=1)
    assert core.run_dispatch(setup, [adapter], namespaced=True) == 0
    assert not core.read_state(setup.state)['jobs']
    adapters = [adapter, provider(tmp_path, 'toast')]
    assert core.run_dispatch(setup, adapters, namespaced=True) == 0
    other, = core.read_state(setup.state)['jobs'].values()
    assert (other['profile_id'], other['provider']) == ('b', 'toast')
    now = deadline
    assert core.run_dispatch(setup, adapters, namespaced=True) == 0
    state = core.read_state(setup.state)
    assert not state['profile_cooldowns']
    assert {(j['profile_id'], j['provider']) for j in state['jobs'].values()} == {('a','doordash'), ('b','toast')}


def test_terminal_item_failures_block_target_without_pausing_profile(setup,tmp_path):
    adapter=provider(tmp_path,'toast',blocked={('same-source-key','takeout'):{'reason':'terminal_toast_modal_failures','item_ids':['bad']}})
    assert core.run_dispatch(setup,[adapter],namespaced=True)==2
    state=core.read_state(setup.state)
    assert state['blocked_work']['toast:same-source-key|takeout']['item_ids']==['bad']
    assert state['paused_profiles']=={}
    assert not state['jobs']


def test_jitter_survives_restart_and_applies_to_checkpoint_and_profile(setup, tmp_path, monkeypatch):
    setup.same_restaurant_cooldown_hours = 0.25
    setup.same_restaurant_profile_cooldown_hours = 2
    setup.restaurant_cooldown_jitter = fleet.parser().parse_args(
        ['--restaurant-cooldown-jitter', '-0.20', '0.50']).restaurant_cooldown_jitter
    setup.profile_id = ['a', 'alias-a', 'b']
    adapter = provider(tmp_path, 'doordash')
    started = core.utcnow().replace(microsecond=0)
    now = started
    monkeypatch.setattr(core, 'utcnow', lambda: now)
    key = 'doordash:same-source-key'
    state = core.default_state()
    state['key_namespace'] = 'provider'
    state['history'].append(dict(target_key=key, started_at=core.iso(started),
                                 profile_id='a', proxy_route_id='one'))
    core.write_state(setup.state, state)
    waits = []
    saved = started + timedelta(minutes=3)

    def recent(targets, wait):
        waits.append(wait)
        return {t.key for t in targets if now - saved < wait}

    adapter.recent = recent
    assert core.run_dispatch(setup, [adapter], namespaced=True) == 0
    wait = waits[0]
    assert timedelta(minutes=12) <= wait <= timedelta(minutes=22.5)
    now = saved + wait - timedelta(seconds=1)
    assert core.run_dispatch(setup, [adapter], namespaced=True) == 0
    assert not core.read_state(setup.state)['jobs']
    now += timedelta(seconds=2)
    assert core.run_dispatch(setup, [adapter], namespaced=True) == 0
    assert waits == [wait] * 3
    job, = core.read_state(setup.state)['jobs'].values()
    assert job['profile_id'] == 'b'


@pytest.mark.parametrize('offset,minutes,profile_minutes', [(-0.2, 12, 96), (0.5, 22.5, 180)])
def test_jitter_extremes_and_provider_minimum(offset, minutes, profile_minutes):
    started = core.utcnow().replace(microsecond=0)
    key = 'doordash:store'
    state = core.default_state()
    state['history'].append(dict(target_key=key, started_at=core.iso(started),
                                 profile_id='a', proxy_route_id='one'))
    jitter = (offset, offset)

    def can_start(target, elapsed):
        return core.choose_work(
            [Target(target)], ('pickup',), state, timedelta(minutes=15), random.Random(1),
            provider_cooldown=timedelta(seconds=120), restaurant_cooldown_jitter=jitter,
            now=started + elapsed) is not None

    assert not can_start(key, timedelta(minutes=minutes, seconds=-1))
    assert can_start(key, timedelta(minutes=minutes, seconds=1))
    assert not can_start('doordash:other', timedelta(seconds=119))
    assert can_start('doordash:other', timedelta(seconds=120))
    assert can_start('toast:store', timedelta(seconds=1))
    routes = {'a': 'one', 'alias-a': 'one', 'b': 'two'}
    for seconds, expected in [(-1, ['b']), (1, list(routes))]:
        assert core.eligible_profile_candidates(
            list(routes), key, state, routes, profile_cooldown=timedelta(hours=2),
            restaurant_cooldown_jitter=jitter,
            now=started + timedelta(minutes=profile_minutes, seconds=seconds)) == expected


@pytest.mark.parametrize('bounds', [(-1.1, 0.5), (0.5, -0.2), (0, float('inf')), (float('nan'), 0)])
def test_invalid_restaurant_cooldown_jitter(setup, bounds):
    setup.restaurant_cooldown_jitter = bounds
    with pytest.raises(SystemExit, match='restaurant-cooldown-jitter'):
        core.validate_dispatch_args(setup)


def test_artifact_cooldown_and_external_tabs_hold_work(setup,tmp_path,monkeypatch):
    adapter=provider(tmp_path,'doordash',recent={'same-source-key'})
    setup.same_restaurant_cooldown_hours=1
    core.run_dispatch(setup,[adapter])
    assert not core.read_state(setup.state)['jobs']
    adapter=provider(tmp_path,'doordash')
    monkeypatch.setattr(core,'profile_tabs',lambda *args:[{'tabId':'user-owned'}])
    core.run_dispatch(setup,[adapter])
    assert not core.read_state(setup.state)['jobs']


def test_future_poisson_clock_and_continuous_override(setup,tmp_path):
    state=core.default_state();state['next_dispatch_at']=core.iso(core.utcnow()+timedelta(hours=1))
    core.write_state(setup.state,state)
    setup.continuous=False
    core.run_dispatch(setup,[provider(tmp_path,'doordash')])
    assert not core.read_state(setup.state)['jobs']
    setup.continuous=True
    core.run_dispatch(setup,[provider(tmp_path,'doordash')])
    assert len(core.read_state(setup.state)['jobs'])==1


def test_rotation_waits_for_an_actual_alternate_route(setup,tmp_path):
    setup.rotate_proxies=True
    setup.profile_id=['a','alias-a','b']
    state=core.default_state();state['history']=[{'restaurant_key':'same-source-key','profile_id':'a','proxy_route_id':'one','started_at':core.iso()}]
    core.write_state(setup.state,state)
    core.run_dispatch(setup,[provider(tmp_path,'doordash')])
    assert next(iter(core.read_state(setup.state)['jobs'].values()))['profile_id']=='b'


def test_status_and_dry_run_do_not_require_or_mutate_live_state(setup,tmp_path,monkeypatch,capsys):
    setup.run=False;setup.status=True
    monkeypatch.setattr(core,'is_official_backend',lambda *args:pytest.fail('Status must work offline'))
    core.run_dispatch(setup,[provider(tmp_path,'doordash')])
    assert 'active=0' in capsys.readouterr().out
    assert not setup.state.exists()
    setup.status=False
    core.run_dispatch(setup,[provider(tmp_path,'doordash')])
    assert not setup.state.exists()
    assert not setup.state.with_name(setup.state.name+'.lock').exists()


def test_state_namespace_rejects_silent_mixing_with_legacy_state(setup,tmp_path):
    core.run_dispatch(setup,[provider(tmp_path,'doordash')])
    with pytest.raises(ValueError,match='namespace'):
        core.run_dispatch(setup,[provider(tmp_path,'doordash')],namespaced=True)


def test_lock_rejects_second_writer_but_allows_status(setup,tmp_path):
    with core.scheduler_lock(setup.state,True):
        with pytest.raises(RuntimeError,match='another scheduler'):
            core.run_dispatch(setup,[provider(tmp_path,'doordash')])
        setup.status=True;setup.run=False
        assert core.run_dispatch(setup,[provider(tmp_path,'doordash')])==0


@pytest.mark.parametrize('module',[dd,toast])
def test_legacy_entrypoints_use_shared_dispatch(module,monkeypatch):
    calls=[]
    monkeypatch.setattr(module,'run_dispatch',lambda args,providers:calls.append(providers) or 42)
    args=module.parser().parse_args([])
    assert module.scheduler(args)==42
    assert len(calls[0])==1
    assert calls[0][0].name==('doordash' if module is dd else 'toast')


def test_mixed_entrypoint_keeps_provider_modes_and_worker_paths(monkeypatch,tmp_path):
    captured=[]
    monkeypatch.setattr(fleet,'run_dispatch',lambda args,providers,**kwargs:captured.append((providers,kwargs)) or 0)
    args=fleet.parser().parse_args(['--output-dir',str(tmp_path),'--mean-per-section','2','--average-concurrency','1'])
    assert fleet.scheduler(args)==0
    adapters,flags=captured[0]
    assert flags['namespaced'] is True
    assert adapters[0].modes==('delivery','pickup')
    assert adapters[1].modes==('takeout',)
    target=dd.Restaurant('Test','Detroit','https://www.doordash.com/store/test-1/','1')
    assert adapters[0].output_path(target,'pickup').parent==tmp_path/'doordash'
    target=toast.ToastTarget('Test','Detroit','https://toast.test')
    assert adapters[1].output_path(target,'takeout').parent==tmp_path/'toast'


@pytest.mark.parametrize('module',[dd,toast])
def test_real_adapters_keep_worker_commands_and_checkpoints(module,tmp_path,monkeypatch):
    launched=[]
    class Process:
        pid=12345
        def __init__(self,args,**kwargs):launched.append((args,kwargs))
    monkeypatch.setattr(module.subprocess,'Popen',Process)
    args=module.parser().parse_args(['--output-dir',str(tmp_path/'artifacts'),'--log-dir',str(tmp_path/'logs')])
    if module is dd:
        target=dd.Restaurant('Example','Detroit','https://www.doordash.com/store/example-1/','1')
        mode='pickup'
    else:
        target=toast.ToastTarget('Example','Detroit','https://toast.test?diningOption=takeout')
        mode='takeout'
    state=core.default_state()
    job=module.provider_adapter(args).launch('profile-a',target,mode,1.9,state)
    command,kwargs=launched[0]
    assert Path(command[1]).name==Path(module.__file__).name
    assert '--_worker' in command
    assert command[command.index('--profile-id')+1]=='profile-a'
    assert command[command.index('--output')+1]==job['output']
    assert command[command.index('--mean-per-section')+1]=='1.9'
    assert kwargs['start_new_session'] is True
    assert job['mode']==mode
    assert state['jobs'][job['job_id']] is job


def test_all_complete_stops_without_launching_and_legacy_state_remains_usable(setup,tmp_path):
    state=core.default_state();state['history']=[{'restaurant_key':'same-source-key','started_at':core.iso(),'profile_id':'a','mode':'pickup'}]
    core.write_state(setup.state,state)
    adapter=provider(tmp_path,'doordash',completed={('same-source-key','pickup')})
    assert core.run_dispatch(setup,[adapter])==0
    state=core.read_state(setup.state)
    assert not state['jobs']
    assert state['history'][0]['restaurant_key']=='same-source-key'


def test_rotation_holds_dispatch_when_alternate_profiles_are_busy(setup,tmp_path,monkeypatch):
    setup.rotate_proxies=True;setup.profile_id=['a','b']
    state=core.default_state();state['history']=[{'restaurant_key':'same-source-key','profile_id':'a','proxy_route_id':'one','started_at':core.iso()}]
    core.write_state(setup.state,state)
    monkeypatch.setattr(core,'profile_tabs',lambda p:[{'tabId':'held'}] if p=='b' else [])
    core.run_dispatch(setup,[provider(tmp_path,'doordash')])
    state=core.read_state(setup.state)
    assert not state['jobs']
    assert state['next_dispatch_at'] is None


def test_grubhub_joins_the_same_pool_without_increasing_capacity(setup,tmp_path):
    adapters=[provider(tmp_path,'doordash'),provider(tmp_path,'toast'),provider(tmp_path,'grubhub')]
    adapters[2].modes=('delivery',)
    for _ in range(4):core.run_dispatch(setup,adapters,namespaced=True)
    jobs=core.read_state(setup.state)['jobs']
    assert len(jobs)==2
    assert len({j['profile_id'] for j in jobs.values()})==2
    assert all(j['target_key'].startswith(j['provider']+':') for j in jobs.values())


def test_fleet_grubhub_adapter_honors_requested_mode_and_output_root(monkeypatch,tmp_path):
    captured=[]
    monkeypatch.setattr(fleet,'run_dispatch',lambda args,providers,**kw:captured.extend(providers) or 0)
    args=fleet.parser().parse_args(['--providers','grubhub','--output-dir',str(tmp_path),'--order-mode','pickup'])
    fleet.scheduler(args)
    assert len(captured)==1
    assert captured[0].name=='grubhub'
    assert captured[0].modes==('pickup',)
    import orchestrate_grubhub_harvests as gh
    t=gh.GrubhubTarget('Test','Detroit','test','https://www.grubhub.com/restaurant/test/1',42,-83)
    assert captured[0].output_path(t,'pickup')==tmp_path/'grubhub/test/pickup/menus/raw/grubhub-harvest-state.json'


def test_ordering_unavailable_skips_only_this_dispatch(setup, tmp_path):
    adapters = [provider(tmp_path, 'clover')]
    assert core.run_dispatch(setup, adapters, namespaced=True) == 0
    job, = core.read_state(setup.state)['jobs'].values()
    Path(job['done_file']).write_text(json.dumps({
        'finished_at':core.iso(), 'exit_code':2, 'unproductive':False,
        'metrics':{'ordering_availability':{'status':'ordering_unavailable'}}}))
    assert core.run_dispatch(setup, adapters, namespaced=True) == 2
    state = core.read_state(setup.state)
    assert state['history'][-1]['status'] == 'ordering_unavailable'
    assert not state['jobs'] and not state['blocked_work']
    assert not state['paused_profiles'] and not state['unproductive_attempts']
    assert core.run_dispatch(setup, adapters, namespaced=True) == 0
    assert len(core.read_state(setup.state)['jobs']) == 1


def test_dispatch_loop_caches_provider_scans_until_reap_or_ttl(setup, tmp_path, monkeypatch):
    setup.once = False
    setup.poll_seconds = 1.0
    setup.max_concurrency = 2
    setup.average_concurrency = 2
    setup.min_concurrency = 2
    calls = {'doordash': 0, 'toast': 0}
    done = {'doordash': False, 'toast': False}

    def make_counting_provider(name):
        base = provider(tmp_path, name)
        def completed(targets):
            calls[name] += 1
            return {('same-source-key', base.modes[0])} if done[name] else set()
        return core.HarvestProvider(
            name=base.name, modes=base.modes, load_targets=base.load_targets,
            completed=completed, recent=base.recent, output_path=base.output_path,
            launch=base.launch, blocked=base.blocked,
        )

    adapters = [make_counting_provider('doordash'), make_counting_provider('toast')]
    sleeps = {'n': 0}

    def fake_sleep(_seconds):
        sleeps['n'] += 1
        state = core.read_state(setup.state)
        if sleeps['n'] == 2:
            # Finish ONLY the first job (leaving the other provider untouched)
            first_job = next(iter(state['jobs'].values()))
            done[first_job['provider']] = True
            Path(first_job['done_file']).write_text(json.dumps({
                'finished_at': core.iso(), 'exit_code': 0, 'unproductive': False, 'metrics': {'new_successful': 1},
            }))
        elif sleeps['n'] == 3:
            # Finish the remaining job so dispatch exits cleanly
            for job in state['jobs'].values():
                done[job['provider']] = True
                Path(job['done_file']).write_text(json.dumps({
                    'finished_at': core.iso(), 'exit_code': 0, 'unproductive': False, 'metrics': {'new_successful': 1},
                }))
        elif sleeps['n'] > 6:
            raise RuntimeError('loop did not terminate')

    monkeypatch.setattr(core.time, 'sleep', fake_sleep)
    assert core.run_dispatch(setup, adapters, namespaced=True) == 0
    # 4 loop iterations occurred, but each provider only re-scanned on init + after its own job reaped (= 2 scans each, not 4).
    assert calls == {'doordash': 2, 'toast': 2}
