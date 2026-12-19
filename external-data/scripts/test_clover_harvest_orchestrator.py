"""Clover fleet contracts with real disk receipts and offline browser fixtures."""
import argparse
import copy
import datetime as dt
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

import clover_capture_storage as storage
import menu_harvest_orchestrator_core as core
import orchestrate_clover_harvests as clover
import orchestrate_menu_harvests as fleet
import scrape_clover_menu as capture
from menu_capture_storage import atomic_json
from test_clover_catalog import SOURCE
from test_clover_camoufox_client import offline_environment, tiny_snapshot

RESOLVED = {'CAMOFOX_PROXY_HOST':'chosen-route','CAMOFOX_PROXY_PORT':'8000',
    'CAMOFOX_PROXY_USERNAME':'fixture','CAMOFOX_PROXY_PASSWORD':'private-fixture',
    'CAMOFOX_PROXY_GEO_MODE':'proxy-locked'}


def target(url='https://www.clover.com/online-ordering/merchant1?slug=false'):
    return clover.CloverTarget('Fixture Grill','Detroit',url)


def write_capture(path, t=None, run_id='saved-run', *, include_options=True):
    t = t or target()
    client = Mock();client.evaluate.return_value=tiny_snapshot()
    document,_=capture.wait_for_catalog(client,'offline',t.ordering_url,output=path,include_options=include_options)
    storage.seal_runtime_capture(document,path,run_id)
    document.update(capture_backend='official-camoufox',proxy_verified=True)
    atomic_json(path,document)
    return document


def set_capture_time(path, document, timestamp):
    document['capture_run']['captured_at']=timestamp
    proof=storage.read_json_artifact(document['completion']['artifact'])
    proof['capture_run']=copy.deepcopy(document['capture_run'])
    document['completion']['artifact']=storage.archive(path,'changed-test-time',proof)
    atomic_json(path,document)


@pytest.fixture
def worker_args(tmp_path,monkeypatch):
    args=clover.parser().parse_args([])
    args.profile_id=['selected-profile'];args.target_json=json.dumps(target().__dict__)
    args.output=str(tmp_path/'capture.json');args.done_file=str(tmp_path/'done.json')
    args.pool=tmp_path/'pool';args.profile_map=tmp_path/'map';args.secrets=tmp_path/'secrets'
    args.pool.write_text('{}');args.profile_map.write_text('{}')
    monkeypatch.setattr(clover,'resolve_profile',lambda *a:dict(RESOLVED))
    monkeypatch.setattr(clover,'load_export_file',lambda *a:{})
    return args


def test_discovery_reads_numbered_and_unnumbered_saved_comparison_tables(tmp_path):
    rows='| 1 | Fixture Grill | Detroit | https://dd.test | Clover | '+target().ordering_url+' |\n'
    rows+='| Fixture Grill | Detroit | https://dd.test | Clover | '+target().ordering_url+' |\n'
    rows+='| Other | Detroit | https://dd.test | Toast | https://toast.test |\n'
    path=tmp_path/'cohort.md';path.write_text(rows)
    assert clover.parse_cohort(path)==[target()]


def test_local_clover_comparison_cohort():
    path=Path(__file__).resolve().parents[2]/'external-data/menu-scraping/recent-doordash-pos-comparison-cohort.md'
    if not path.exists():
        pytest.skip('Local comparison cohort is unavailable')
    real=clover.parse_cohort(path)
    assert len(real)==4 and {t.name for t in real}=={"Zak's Grill",'La Pita','Taza Fresh Grill','Kickin Chicken'}


@pytest.mark.parametrize('url',['https://evil.test/online-ordering/merchant1',
    'https://www.clover.com/online-ordering/not-found',
    'http://www.clover.com/online-ordering/merchant1',
    'https://user:password@fixture.cloveronline.com/menu/all',
    'https://fixture.cloveronline.com.evil.test/menu/all',
    'https://fixture.cloveronline.com/menu/soup-item1'])
def test_discovery_rejects_non_merchant_or_non_https_urls(url,tmp_path):
    path=tmp_path/'cohort.md';path.write_text('| Grill | Detroit | dd | Clover | '+url+' |')
    with pytest.raises(ValueError,match='Invalid Clover'):clover.parse_cohort(path)


def test_compatible_output_lookup_uses_merchant_identity_across_url_aliases(tmp_path):
    direct=target(SOURCE);path=tmp_path/'pickup/older-name.json'
    write_capture(path,direct)
    atomic_json(tmp_path/'unrelated.json',{'source_url':SOURCE,'menu_sections':[]})
    assert clover.batch_path(tmp_path,target())==path
    assert clover.harvest_metrics(path,target())['artifact_complete']
    canonical=tmp_path/'pickup'/f'fixture-grill-detroit-{target().key}-clover-pickup.json'
    canonical.write_text('damaged checkpoint')
    assert clover.batch_path(tmp_path,target())==canonical
    assert clover.harvest_metrics(canonical,target())['checkpoint_error']


def test_freshness_uses_hashed_capture_time_instead_of_file_mtime(tmp_path):
    path=tmp_path/'raw.json';document=write_capture(path)
    now=dt.datetime.now(dt.timezone.utc)
    set_capture_time(path,document,(now-dt.timedelta(hours=25)).isoformat())
    os.utime(path,None)
    assert not clover.harvest_metrics(path,target(),now=now)['artifact_complete']
    assert clover.harvest_metrics(path,target(),max_age_hours=48,now=now)['artifact_complete']
    document['capture_run']['captured_at']=now.isoformat()  # Cannot refresh just the mutable file.
    atomic_json(path,document)
    assert clover.harvest_metrics(path,target(),now=now)['checkpoint_error']


def test_future_missing_options_legacy_and_offline_proofs_do_not_complete_fleet_work(tmp_path):
    path=tmp_path/'raw.json';document=write_capture(path)
    set_capture_time(path,document,(dt.datetime.now(dt.timezone.utc)+dt.timedelta(hours=1)).isoformat())
    assert not clover.harvest_metrics(path,target())['artifact_complete']
    write_capture(path,include_options=False)
    assert not clover.harvest_metrics(path,target())['artifact_complete']
    client=Mock();client.evaluate.return_value=tiny_snapshot()
    offline,_=capture.wait_for_catalog(client,'offline',target().ordering_url,output=path)
    atomic_json(path,offline)
    assert storage.capture_complete(offline) and not clover.harvest_metrics(path,target())['artifact_complete']
    capture.save_capture(path,storage.rebuild(tiny_snapshot(),target().ordering_url,True),tiny_snapshot())
    assert not clover.harvest_metrics(path,target())['artifact_complete']


def test_old_dom_flags_cannot_impersonate_a_runtime_completion_proof(tmp_path):
    path=tmp_path/'legacy.json'
    atomic_json(path,{'source_url':target().ordering_url,'items':[],'complete':True,
        'options_captured':True,'completion':{'scope':'catalog'},'coverage':{'unique_items':999},
        'capture_run':{'run_id':'forged','captured_at':dt.datetime.now(dt.timezone.utc).isoformat()}})
    assert not clover.harvest_metrics(path,target())['artifact_complete']


def test_worker_passes_selected_profile_route_and_correlates_real_capture_receipts(worker_args,monkeypatch):
    client=Mock(proxy={'host':'chosen-route','port':8000,'username':'fixture','password':'private-fixture'},route_verified=True)
    client.health.return_value=True;client.open_tab.return_value='owned';client.evaluate.return_value=tiny_snapshot()
    monkeypatch.setattr(capture,'CamoufoxRestClient',lambda *a:client)
    monkeypatch.setenv('CAMOUFOX_PROXY_HOST','wrong-inherited-route')
    monkeypatch.setenv('CAMOUFOX_PROXY_GEO_MODE','explicit-wins')
    monkeypatch.setenv('CAMOUFOX_PROXY_SESSION_CODE','wrong-inherited-session')
    commands=[]
    def execute(command,**kwargs):
        commands.append(command);env=kwargs['env']
        assert env['CAMOUFOX_PROXY_HOST']=='chosen-route' and env['CAMOUFOX_PROXY_GEO_MODE']=='proxy-locked'
        assert 'CAMOUFOX_PROXY_SESSION_CODE' not in env
        assert command[command.index('--user')+1]=='selected-profile'
        assert '--no-options' not in command and command[command.index('--order-mode')+1]=='pickup'
        capture.scrape(argparse.Namespace(server='http://offline',user='selected-profile',
            url=command[2],output=Path(command[3]),run_id=command[command.index('--run-id')+1],
            latitude=42,longitude=-83,timezone='America/Detroit',no_options=False))
        return argparse.Namespace(returncode=0)
    monkeypatch.setattr(clover.subprocess,'run',execute)
    assert clover.worker(worker_args)==0
    done=json.loads(Path(worker_args.done_file).read_text())
    assert not done['unproductive'] and done['target_failure'] is None
    assert done['metrics']['artifact_complete'] and done['metrics']['new_successful']==1
    assert done['metrics']['completion_scope']=='catalog'
    assert done['metrics']['run_id']==clover.harvest_metrics(worker_args.output,target())['run_id']
    assert 'private-fixture' not in json.dumps(done)
    client.close_tab.assert_called_once_with('owned');client.close_session.assert_not_called()


def test_compatible_alias_is_used_when_refreshing_existing_output(worker_args,monkeypatch):
    write_capture(Path(worker_args.output),target(SOURCE))
    def execute(command,**kw):
        assert command[2]==SOURCE
        return argparse.Namespace(returncode=2)
    monkeypatch.setattr(clover.subprocess,'run',execute)
    assert clover.worker(worker_args)==2


@pytest.mark.parametrize('failure,exit_code,unproductive',[
    ('unsupported_catalog',4,False),('catalog_invalid',2,False),('inventory_incomplete',2,False),
    ('proxy_verification_error',5,True),('browser_transport_error',2,True),('backend_unavailable',2,True)])
def test_worker_failure_classification_controls_target_vs_profile_health(worker_args,monkeypatch,failure,exit_code,unproductive):
    def execute(command,**kw):
        atomic_json(worker_args.output+'.attempts.json',{'schema_version':1,
            'run_id':command[command.index('--run-id')+1], 'source_url':command[2],
            'status':'not_retryable','order_mode':'pickup','attempts':[{'outcome':'failure','kind':failure}]})
        return argparse.Namespace(returncode=exit_code)
    monkeypatch.setattr(clover.subprocess,'run',execute)
    assert clover.worker(worker_args)==exit_code
    done=json.loads(Path(worker_args.done_file).read_text())
    assert done['unproductive'] is unproductive and done['metrics']['failure_kind']==failure
    assert bool(done['target_failure']) is not unproductive


def test_previous_success_cannot_satisfy_new_worker_that_did_not_publish(worker_args,monkeypatch):
    document=write_capture(Path(worker_args.output))
    atomic_json(worker_args.output+'.attempts.json',{'schema_version':1,'run_id':document['capture_run']['run_id'],
        'source_url':target().ordering_url,'status':'success','attempts':[]})
    monkeypatch.setattr(clover.subprocess,'run',lambda *a,**kw:argparse.Namespace(returncode=0))
    assert clover.worker(worker_args)==2
    done=json.loads(Path(worker_args.done_file).read_text())
    assert not done['metrics']['artifact_complete'] and done['metrics']['failure_kind']=='completion_not_verified'


def test_worker_rejects_missing_route_before_subprocess_and_reports_failure(worker_args,monkeypatch):
    monkeypatch.setattr(clover,'resolve_profile',lambda *a:{})
    execute=Mock();monkeypatch.setattr(clover.subprocess,'run',execute)
    assert clover.worker(worker_args)==5
    execute.assert_not_called()
    assert json.loads(Path(worker_args.done_file).read_text())['metrics']['failure_kind']=='route_configuration_error'


def test_unclassified_worker_error_is_not_mislabeled_as_proxy_configuration(worker_args,monkeypatch):
    monkeypatch.setattr(clover.subprocess,'run',Mock(side_effect=RuntimeError('implementation problem')))
    with pytest.raises(RuntimeError):clover.worker(worker_args)
    done=json.loads(Path(worker_args.done_file).read_text())
    assert done['exit_code']==1 and done['metrics']['failure_kind']=='worker_failed'


def test_damaged_capture_blocks_worker_without_pausing_profile(worker_args,monkeypatch):
    Path(worker_args.output).write_text('damaged')
    execute=Mock();monkeypatch.setattr(clover.subprocess,'run',execute)
    assert clover.worker(worker_args)==3
    execute.assert_not_called()
    done=json.loads(Path(worker_args.done_file).read_text())
    assert done['target_failure']['reason']=='checkpoint_invalid' and not done['unproductive']


def test_damaged_child_output_blocks_target_even_if_child_exits_zero(worker_args,monkeypatch):
    def execute(*a,**kw):
        Path(worker_args.output).write_text('damaged child output')
        return argparse.Namespace(returncode=0)
    monkeypatch.setattr(clover.subprocess,'run',execute)
    assert clover.worker(worker_args)==3
    done=json.loads(Path(worker_args.done_file).read_text())
    assert done['target_failure']['reason']=='checkpoint_invalid' and not done['unproductive']


def test_launch_uses_shared_configuration_and_explicit_mode(tmp_path,monkeypatch):
    args=clover.parser().parse_args([]);args.log_dir=tmp_path/'logs';args.output_dir=tmp_path/'data'
    commands=[]
    monkeypatch.setattr(clover.subprocess,'Popen',lambda command,**kw:commands.append((command,kw)) or argparse.Namespace(pid=123))
    state=core.default_state()
    job=clover.provider_adapter(args).launch('chosen-profile',target(),'pickup',2,state)
    command,kwargs=commands[0]
    assert command[command.index('--profile-id')+1]=='chosen-profile'
    assert command[command.index('--output')+1]==job['output']
    for flag in ('--pool','--profile-map','--secrets'):assert flag in command
    assert '--mean-per-section' not in command and '--pacing' not in command
    assert job['mode']=='pickup' and state['jobs'][job['job_id']] is job and kwargs['start_new_session']
    assert command[command.index('--mode')+1]=='pickup'
    assert clover.batch_path(args.output_dir,target(),'pickup')!=clover.batch_path(args.output_dir,target(),'delivery')
    with pytest.raises(ValueError):clover.batch_path(args.output_dir,target(),'catalog')


def test_provider_completion_terminal_blocks_and_artifact_cooldown(tmp_path):
    args=clover.parser().parse_args([]);args.output_dir=tmp_path
    adapter=clover.provider_adapter(args);path=adapter.output_path(target(),'pickup')
    document=write_capture(path)
    assert adapter.completed([target()])=={(target().key,'pickup')}
    assert adapter.recent([target()],dt.timedelta(hours=1))=={target().key}
    set_capture_time(path,document,(dt.datetime.now(dt.timezone.utc)-dt.timedelta(hours=25)).isoformat())
    assert adapter.completed([target()])==set()
    atomic_json(str(path)+'.attempts.json',{'schema_version':1,'run_id':'failed','source_url':target().ordering_url,
        'status':'not_retryable','order_mode':'pickup','attempts':[{'kind':'unsupported_catalog'}]})
    assert adapter.blocked([target()])[(target().key,'pickup')]['reason']=='unsupported_catalog'


def test_worker_target_failure_is_reaped_without_poisoning_profile(tmp_path):
    done=tmp_path/'done.json'
    atomic_json(done,{'finished_at':core.iso(),'exit_code':4,'unproductive':False,
        'metrics':{'failure_kind':'unsupported_catalog'},'target_failure':{'reason':'unsupported_catalog','key':'unrelated'}})
    state=core.default_state();state['jobs']['job']={'pid':999999,'done_file':str(done),
        'started_at':core.iso(),'profile_id':'healthy','target_key':'clover:id-merchant1','mode':'catalog'}
    core.reap_jobs(state,ema_alpha=.25,max_unproductive_attempts=2)
    assert state['paused_profiles']=={} and state['unproductive_attempts']=={}
    assert set(state['blocked_work'])=={'clover:id-merchant1|catalog'}
    assert state['history'][0]['worker_metrics']['failure_kind']=='unsupported_catalog'


def test_mixed_cli_keeps_clover_pickup_default_and_supports_explicit_delivery(tmp_path,monkeypatch):
    adapters=[];monkeypatch.setattr(fleet,'run_dispatch',lambda args,providers,**kw:adapters.extend(providers) or 0)
    args=fleet.parser().parse_args(['--providers','doordash','clover','--order-mode','pickup','--output-dir',str(tmp_path)])
    fleet.scheduler(args)
    assert adapters[0].modes==('pickup',) and adapters[1].modes==('pickup',)
    assert adapters[1].output_path(target(),'pickup').parent==tmp_path/'clover/pickup'
    adapters.clear()
    fleet.scheduler(fleet.parser().parse_args(['--providers','clover','--clover-order-mode','delivery']))
    assert adapters[0].modes==('delivery',)
    assert 'clover' in fleet.parser().parse_args([]).providers


@pytest.mark.parametrize('age',['0','-1','nan','inf'])
def test_bad_freshness_policy_rejected_before_dispatch(age):
    args=clover.parser().parse_args(['--clover-max-age-hours',age])
    with pytest.raises(ValueError,match='finite and positive'):clover.provider_adapter(args)


def test_actual_clover_adapter_joins_shared_cap_rotation_and_cooldown(tmp_path,monkeypatch):
    from test_menu_harvest_dispatch import provider
    profile_map=tmp_path/'map';profile_map.write_text(json.dumps({'profiles':[
        {'profile_id':'a','route_id':'one'},{'profile_id':'b','route_id':'two'}]}))
    pool=tmp_path/'pool';pool.write_text(json.dumps({'providers':{'fixture':{'kind':'static',
        'auth':{'username_env':'USER','password_env':'PASS'},
        'endpoints':[{'id':r,'host':'proxy.test','port':8000} for r in ('one','two')]}}}))
    secrets=tmp_path/'secrets';secrets.write_text('USER=fixture\nPASS=fixture\n')
    args=clover.parser().parse_args(['--run','--once','--continuous','--average-concurrency','2',
        '--same-restaurant-cooldown-hours','1','--profile-id','a','--profile-id','b','--rotate-proxies'])
    args.profile_map=profile_map;args.pool=pool;args.secrets=secrets;args.state=tmp_path/'state'
    args.output_dir=tmp_path/'data';args.log_dir=tmp_path/'logs'
    monkeypatch.setattr(core,'is_official_backend',lambda *a:True);monkeypatch.setattr(core,'profile_tabs',lambda *a:[])
    monkeypatch.setattr(clover,'parse_cohort',lambda *a:[target()])
    monkeypatch.setattr(clover.subprocess,'Popen',lambda *a,**kw:argparse.Namespace(pid=os.getpid()))
    adapters=[provider(tmp_path,'doordash'),clover.provider_adapter(args)]
    for _ in range(3):assert core.run_dispatch(args,adapters,namespaced=True)==0
    state=core.read_state(args.state)
    assert len(state['jobs'])==2 and {j['provider'] for j in state['jobs'].values()}=={'doordash','clover'}
    assert len({j['profile_id'] for j in state['jobs'].values()})==2
    assert len({j['proxy_route_id'] for j in state['jobs'].values()})==2
    job=next(j for j in state['jobs'].values() if j['provider']=='clover')
    atomic_json(job['done_file'],{'finished_at':core.iso(),'exit_code':0,'unproductive':False,'metrics':{}})
    assert core.run_dispatch(args,adapters,namespaced=True)==0
    state=core.read_state(args.state)
    assert len(state['jobs'])==1  # Shared target cooldown prevents immediate repeat.
