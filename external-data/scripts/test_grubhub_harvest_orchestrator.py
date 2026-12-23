import argparse
import json
from pathlib import Path

import pytest

import orchestrate_grubhub_harvests as gh
from grubhub_harvest_batch import atomic_json,record_discovery
from grubhub_options import capture_key,write_checkpoint


def target():return gh.GrubhubTarget('Test','Detroit','test','https://www.grubhub.com/restaurant/test/1',42,-83)


def source(root,slug='test',**overrides):
    data={'restaurant':{'name':'Test','slug':slug,'city':'Detroit','latitude':42,'longitude':-83},'platforms':{'grubhub':{'url':'https://www.grubhub.com/restaurant/test/1'}}}
    data['restaurant'].update(overrides)
    path=root/slug/'sources.json';atomic_json(path,data);return path


def test_source_loader_validates_and_local_known_targets_are_ready(tmp_path):
    source(tmp_path)
    assert gh.load_targets(tmp_path)[0].key=='1'
    assert len(gh.load_targets(gh.DEFAULT_SOURCES_ROOT))>=3
    source(tmp_path,'missing',latitude=None)
    with pytest.raises(ValueError):gh.load_targets(tmp_path)


def test_duplicate_listing_is_rejected(tmp_path):
    source(tmp_path,'one');source(tmp_path,'two')
    with pytest.raises(ValueError,match='Duplicate'):gh.load_targets(tmp_path)


@pytest.mark.parametrize('mode',['delivery','pickup'])
def test_complete_requires_accepted_discovery_and_valid_mode_and_raw_artifact(tmp_path,mode):
    t=target();path=gh.batch_path(tmp_path,t,mode);raw=path.parent
    item={'id':'2','name':'Taco','price':'$5'};data={'schema_version':1,'source_url':t.ordering_url,'order_mode':mode,'complete':True,'harvest':{'selection':{'successful':1}}}
    record_discovery(data,raw,[item],[],True)
    artifact=raw/'api.json';artifact.write_text('{}')
    import hashlib
    entry={'status':'captured','method':'menu_item_api','scope':'all_returned_configurations','option_tree_complete':True,'option_groups':[],'request_context':{'locationMode':mode.upper()},'raw_artifact':{'path':str(artifact),'sha256':hashlib.sha256(artifact.read_bytes()).hexdigest()}}
    write_checkpoint(raw/'grubhub-options-checkpoint.json',t.ordering_url,{capture_key(t.ordering_url,item):entry})
    atomic_json(path,data)
    assert gh.harvest_metrics(path,t,mode)['artifact_complete']
    entry['request_context']['locationMode']='DELIVERY' if mode=='pickup' else 'PICKUP'
    write_checkpoint(raw/'grubhub-options-checkpoint.json',t.ordering_url,{capture_key(t.ordering_url,item):entry})
    assert not gh.harvest_metrics(path,t,mode)['artifact_complete']
    entry['request_context']['locationMode']=mode.upper()
    write_checkpoint(raw/'grubhub-options-checkpoint.json',t.ordering_url,{capture_key(t.ordering_url,item):entry})
    artifact.write_text('corrupted')
    assert not gh.harvest_metrics(path,t,mode)['artifact_complete']


@pytest.mark.parametrize('current,progress,menu_ok,unproductive',[(True,2,True,False),(True,0,True,True),(True,0,False,True),(False,2,True,True)])
@pytest.mark.parametrize('mode',['delivery','pickup'])
def test_worker_reports_current_progress_and_resolves_proxy(tmp_path,monkeypatch,current,progress,menu_ok,unproductive,mode):
    t=target();args=gh.parser().parse_args([]);args.mode=mode
    args.target_json=json.dumps(t.__dict__);args.profile_id=['test-profile'];args.output=str(tmp_path/'output');args.done_file=str(tmp_path/'done.json');args.mean_per_section=1.9
    args.pool=tmp_path/'pool';args.profile_map=tmp_path/'profiles';args.secrets=tmp_path/'secret'
    args.pool.write_text('{}');args.profile_map.write_text('{}')
    monkeypatch.setattr(gh,'load_export_file',lambda p:{})
    monkeypatch.setattr(gh,'resolve_profile',lambda *args:{'CAMOFOX_PROXY_HOST':'chosen-route','CAMOFOX_PROXY_PORT':'8000','CAMOFOX_PROXY_USERNAME':'fixture','CAMOFOX_PROXY_PASSWORD':'fixture'})
    monkeypatch.setattr(gh,'close_current_tab_only',lambda *args:None)
    monkeypatch.setenv('CAMOUFOX_PROXY_HOST','wrong-inherited-route')
    run={};commands=[]
    def metrics(*args):return {'successful':2,'active_batch_items':3,'active_batch_pending':1,'artifact_complete':False,'last_run':run}
    monkeypatch.setattr(gh,'harvest_metrics',metrics)
    def execute(command,env,check):
        commands.append(command);assert env['CAMOUFOX_PROXY_HOST']=='chosen-route'
        run.update(run_id=command[command.index('--run-id')+1] if current else 'stale',new_successful=progress,menu_complete=menu_ok)
        return argparse.Namespace(returncode=0)
    monkeypatch.setattr(gh.subprocess,'run',execute)
    assert gh.worker(args)==0
    done=json.loads(Path(args.done_file).read_text())
    assert done['unproductive'] is unproductive
    assert done['metrics']['current_run_reported'] is current
    command=commands[0]
    assert command[command.index('--order-mode')+1]==mode
    assert command[command.index('--output-dir')+1]==str(Path(args.output)/t.slug)


@pytest.mark.parametrize('mode',['delivery','pickup'])
def test_shared_adapter_modes_and_worker_launch(tmp_path,monkeypatch,mode):
    args=gh.parser().parse_args(['--output-dir',str(tmp_path),'--log-dir',str(tmp_path/'logs'),'--order-mode',mode])
    args.mean_per_section=2
    calls=[]
    class Process:
        pid=123
        def __init__(self,command,**kwargs):calls.append(command)
    monkeypatch.setattr(gh.subprocess,'Popen',Process)
    state=gh.default_state();adapter=gh.provider_adapter(args)
    assert adapter.modes==(mode,)
    job=adapter.launch('profile',target(),mode,1.5,state)
    assert job['mode']==mode
    assert calls[0][calls[0].index('--mode')+1]==mode
    assert job['output']==str(gh.batch_path(tmp_path,target(),mode))
    assert calls[0][1]==str(Path(gh.__file__).resolve())
    assert '--_worker' in calls[0]


def test_zero_poisson_draw_is_not_a_profile_failure(tmp_path,monkeypatch):
    args=gh.parser().parse_args([]);args.target_json=json.dumps(target().__dict__);args.profile_id=['profile'];args.output=str(tmp_path);args.done_file=str(tmp_path/'done');args.mean_per_section=1
    args.pool=tmp_path/'pool';args.profile_map=tmp_path/'map';args.secrets=tmp_path/'secret'
    args.pool.write_text('{}');args.profile_map.write_text('{}')
    monkeypatch.setattr(gh,'load_export_file',lambda p:{})
    monkeypatch.setattr(gh,'resolve_profile',lambda *a:{'CAMOFOX_PROXY_HOST':'proxy.test','CAMOFOX_PROXY_PORT':'8000','CAMOFOX_PROXY_USERNAME':'fixture','CAMOFOX_PROXY_PASSWORD':'fixture'})
    monkeypatch.setattr(gh,'close_current_tab_only',lambda *a:None)
    data={'successful':0,'active_batch_items':0,'active_batch_pending':0,'artifact_complete':False,'last_run':{}}
    monkeypatch.setattr(gh,'harvest_metrics',lambda *a:data)
    def execute(command,**kwargs):
        data['last_run']={'run_id':command[command.index('--run-id')+1],'new_successful':0,'menu_complete':True}
        return argparse.Namespace(returncode=0)
    monkeypatch.setattr(gh.subprocess,'run',execute)
    gh.worker(args)
    assert not json.loads(Path(args.done_file).read_text())['unproductive']


def test_standalone_accepts_all_fulfillment_choices():
    for mode in ('delivery','pickup','both'):
        assert gh.parser().parse_args(['--order-mode',mode]).order_mode==mode


def test_both_mode_scheduling_checks_completion_separately(tmp_path,monkeypatch):
    source(tmp_path/'sources')
    args=gh.parser().parse_args(['--order-mode','both','--grubhub-sources-root',str(tmp_path/'sources'),'--output-dir',str(tmp_path/'output')])
    seen=[]
    def metrics(path,t,mode):
        seen.append((path,mode))
        return {'artifact_complete':mode=='delivery'}
    monkeypatch.setattr(gh,'harvest_metrics',metrics)
    adapter=gh.provider_adapter(args);targets=adapter.load_targets()
    assert adapter.modes==('delivery','pickup')
    assert adapter.completed(targets)=={('1','delivery')}
    assert seen[0][0]!=seen[1][0]
