"""Uber Eats fleet adapter contracts without browser launches or network."""
import argparse
import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

import orchestrate_ubereats_harvests as ue
import orchestrate_menu_harvests as fleet
import menu_harvest_orchestrator_core as core

URL='https://www.ubereats.com/store/camino-real-mexican-grill-wyandotte/QXhsSH0yVSeESCNVX6sQDQ'
RESOLVED={'CAMOFOX_PROXY_HOST':'chosen-route','CAMOFOX_PROXY_PORT':'8000','CAMOFOX_PROXY_USERNAME':'fixture','CAMOFOX_PROXY_PASSWORD':'fixture'}


def target():return ue.UberEatsTarget('Camino','Wyandotte','camino',URL,42,-83)


def test_source_loader_and_duplicate_identity_rejection(tmp_path):
    d={'restaurant':{'name':'Test','latitude':42,'longitude':-83},'platforms':{'ubereats':{'url':URL}}}
    p=tmp_path/'one/sources.json';p.parent.mkdir();p.write_text(json.dumps(d))
    target = ue.load_targets(tmp_path)[0]
    assert (target.key, target.slug) == ('41786c48-7d32-5527-8448-23555fab100d', 'one')
    p=tmp_path/'two/sources.json';p.parent.mkdir();p.write_text(json.dumps(d))
    with pytest.raises(ValueError,match='Duplicate'):ue.load_targets(tmp_path)


def test_provider_modes_have_separate_checkpoints_and_completion(monkeypatch,tmp_path):
    args=ue.parser().parse_args(['--order-mode','both']);args.output_dir=tmp_path
    monkeypatch.setattr(ue,'load_targets',lambda *a:[target()])
    monkeypatch.setattr(ue,'harvest_metrics',lambda path,t,mode:{'artifact_complete':mode=='delivery'})
    adapter=ue.provider_adapter(args)
    assert adapter.modes==('delivery','pickup')
    assert adapter.completed([target()])=={(target().key,'delivery')}
    assert adapter.output_path(target(),'pickup')==tmp_path/'camino/menus/pickup/ubereats-harvest-state.json'
    assert adapter.output_path(target(),'delivery')!=adapter.output_path(target(),'pickup')


@pytest.mark.parametrize('current,new,active,menu_ok,expected',[(True,1,2,True,False),(True,0,0,True,False),
                                                             (False,99,0,True,True),(True,0,2,True,True),(True,1,2,False,True)])
def test_worker_reports_only_current_run_and_preserves_proxy_route(tmp_path,monkeypatch,current,new,active,menu_ok,expected):
    args=ue.parser().parse_args([]);args.profile_id=['profile'];args.target_json=json.dumps(target().__dict__)
    args.mode='pickup';args.output=str(tmp_path/'data');args.done_file=str(tmp_path/'done.json');args.mean_per_section=1
    args.pool=tmp_path/'pool';args.profile_map=tmp_path/'map';args.secrets=tmp_path/'secret'
    args.pool.write_text('{}');args.profile_map.write_text('{}')
    monkeypatch.setattr(ue,'load_export_file',lambda *a:{})
    monkeypatch.setattr(ue,'resolve_profile',lambda *a:RESOLVED)
    monkeypatch.setenv('CAMOUFOX_PROXY_HOST','wrong-inherited-route')
    metrics={'successful':0,'active_batch_items':active,'active_batch_pending':active,'artifact_complete':False,'last_run':{}}
    monkeypatch.setattr(ue,'harvest_metrics',lambda *a:copy.deepcopy(metrics))
    commands=[]
    def execute(command,**kwargs):
        commands.append(command)
        assert kwargs['env']['CAMOUFOX_PROXY_HOST']=='chosen-route'
        run_id=command[command.index('--run-id')+1]
        metrics.update(successful=new,last_run={'run_id':run_id if current else 'stale','new_successful':new,'menu_complete':menu_ok})
        return argparse.Namespace(returncode=0)
    monkeypatch.setattr(ue.subprocess,'run',execute);monkeypatch.setattr(ue,'close_current_tab_only',lambda *a:None)
    assert ue.worker(args)==0
    d=json.loads(Path(args.done_file).read_text());assert d['unproductive'] is expected
    assert d['metrics']['new_successful']==(new if current else 0)
    assert commands[0][commands[0].index('--order-mode')+1]=='pickup'
    assert '--incremental-mean-per-section' in commands[0]


def test_launch_passes_mode_limits_and_namespaces_checkpoint(tmp_path,monkeypatch):
    args=ue.parser().parse_args([]);args.log_dir=tmp_path/'logs';args.output_dir=tmp_path/'data';args.mean_per_section=1
    commands=[]
    monkeypatch.setattr(ue.subprocess,'Popen',lambda command,**kw:commands.append(command) or argparse.Namespace(pid=123))
    state=core.default_state();job=ue.launch_worker(profile_id='profile',target=target(),mode='pickup',mean_per_section=.5,args=args,state=state)
    assert commands[0][commands[0].index('--mode')+1]=='pickup'
    assert job['output']==str(ue.batch_path(args.output_dir,target(),'pickup'))
    assert state['jobs'][job['job_id']]==job


def test_ubereats_joins_the_existing_shared_cap_and_profile_pool(tmp_path,monkeypatch):
    from test_menu_harvest_dispatch import provider
    p=tmp_path/'map.json';p.write_text(json.dumps({'profiles':[{'profile_id':'a','route_id':'one'},{'profile_id':'b','route_id':'two'}]}))
    pool=tmp_path/'pool';pool.write_text(json.dumps({'providers':{'fixture':{'auth':{'username_env':'USER','password_env':'PASS'},'endpoints':[{'id':r,'host':'proxy.test','port':8000} for r in ('one','two')]}}}))
    secrets=tmp_path/'secrets';secrets.write_text('USER=fixture\nPASS=fixture\n')
    args=fleet.parser().parse_args(['--run','--once','--continuous','--mean-per-section','1','--average-concurrency','2','--same-restaurant-cooldown-hours','0','--profile-id','a','--profile-id','b'])
    args.state=tmp_path/'state';args.profile_map=p;args.pool=pool;args.secrets=secrets
    monkeypatch.setattr(core,'is_official_backend',lambda *a:True);monkeypatch.setattr(core,'profile_tabs',lambda *a:[])
    adapters=[provider(tmp_path,n) for n in ('doordash','toast','grubhub','ubereats')]
    for _ in range(5):assert core.run_dispatch(args,adapters,namespaced=True)==0
    jobs=core.read_state(args.state)['jobs'];assert len(jobs)==2 and len({j['profile_id'] for j in jobs.values()})==2


def test_combined_cli_registers_ubereats_and_shared_output_root(monkeypatch,tmp_path):
    captured=[];monkeypatch.setattr(fleet,'run_dispatch',lambda args,providers,**kw:captured.extend(providers) or 0)
    args=fleet.parser().parse_args(['--providers','ubereats','--output-dir',str(tmp_path),'--order-mode','pickup'])
    fleet.scheduler(args);assert captured[0].name=='ubereats' and captured[0].modes==('pickup',)
    assert captured[0].output_path(target(),'pickup')==tmp_path/'ubereats/camino/menus/pickup/ubereats-harvest-state.json'
