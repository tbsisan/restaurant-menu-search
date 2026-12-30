"""Fleet contracts with real source/delta parsers and disk receipts, no network."""
import argparse
import copy
import datetime as dt
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

import beyondmenu_capture_storage as storage
import menu_harvest_orchestrator_core as core
import orchestrate_beyondmenu_harvests as bm
import orchestrate_menu_harvests as fleet
import scrape_beyondmenu_menu as scraper
from beyondmenu_discovery import DOCUMENT_JS,RENDERED_CATALOG_JS
from beyondmenu_options_api import CONTEXT_JS,ROOT_ITEM,SIZE_TRIGGER
from beyondmenu_options import OptionsError
from beyondmenu_capture_control import BrowserRequestError
from beyondmenu_fulfillment import fingerprint,parse_address,OrderingUnavailable
from menu_capture_storage import atomic_json
from test_beyondmenu_catalog import HTML,URL,document,snapshot
from test_beyondmenu_fulfillment import receipt,cart_html
from test_beyondmenu_options import fixture_delta,modifier
from test_beyondmenu_options_api import PROXY,context

TARGET=bm.BeyondMenuTarget('Fixture','Wyandotte',URL)
RESOLVED={'CAMOFOX_PROXY_HOST':'selected-route','CAMOFOX_PROXY_PORT':'8000',
    'CAMOFOX_PROXY_USERNAME':'fixture','CAMOFOX_PROXY_PASSWORD':'private-fixture','CAMOFOX_PROXY_GEO_MODE':'proxy-locked'}


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):monkeypatch.setattr('time.sleep',lambda _:None)


def install(monkeypatch,*,mode='pickup',failure=None):
    expected=receipt(mode)
    if mode=='delivery':expected['delivery_address']={'parts':parse_address(expected['state']['address']['value'])}
    html=HTML.replace('50898980','100').replace('50898981','101').replace('$7.49+','$3.99+').replace('$9.20','$2.00').replace('Lunch dish','Second item')
    html=html.replace('</body>',cart_html(mode)+'</body>')
    rendered=snapshot();rendered['fulfillment_state']=expected['state']
    for item,key,name,price in zip(rendered['items'],['100','101'],['Fixture item','Second item'],['$3.99+','$2.00']):
        item.update(item_id=key,name=name,price=price)
    data=context();values=dict(data['fields']);prefix='ctl00$cph$orderSettingsCtrl$'
    values[prefix+'hvOrderTypeID']='1' if mode=='pickup' else '2'
    if mode=='delivery':
        for key,suffix in [('street','tbStreetAddress'),('city','tbCity'),('state','ddState$dropDownList'),('zip','tbZipcode')]:
            values[prefix+'addressCtrl$'+suffix]=expected['delivery_address']['parts'][key]
    data['fields']=list(values.items())
    client=Mock(proxy=PROXY,route_verified=True);client.health.return_value=True;client.open_tab.return_value='owned'
    client.posts=[]
    def evaluate(tab,expr,**kw):
        if expr==scraper.MODAL_STATE_JS:return {'present':False,'visible':False}
        if DOCUMENT_JS in expr:return {**document(html),'fulfillment_before':expected['state'],'fulfillment_after':expected['state']}
        if expr==RENDERED_CATALOG_JS:return rendered
        if expr==scraper.PUBLIC_STATE_JS:return expected['state']
        if CONTEXT_JS in expr:return {**data,'fulfillment_before':expected['state'],'fulfillment_after':expected['state']}
        start=expr.rfind('})({"url"');assert start>=0
        fields=dict(json.JSONDecoder().raw_decode(expr[start+3:])[0]['fields']);item=fields[ROOT_ITEM]
        client.posts.append(item)
        if failure:raise failure
        body=fixture_delta(selected='12' if SIZE_TRIGGER in fields else '11',groups=modifier()) if item=='100' else fixture_delta(
            item='101',selected='21',sizes=[('21','Regular','2.00')],title='Second item')
        return {'status':200,'response_url':URL,'content_type':'text/plain','body':body,
                'fulfillment_before':expected['state'],'fulfillment_after':expected['state']}
    client.evaluate.side_effect=evaluate
    monkeypatch.setattr(scraper,'CamoufoxRestClient',lambda *_:client)
    monkeypatch.setattr(scraper,'select_order_mode',lambda *a,**kw:copy.deepcopy(expected))
    return client


def write_capture(tmp_path,monkeypatch,*,mode='pickup',limit=0,run_id='fixture-run'):
    output=tmp_path/mode/'menu.json';client=install(monkeypatch,mode=mode)
    args=argparse.Namespace(server='fixture',user='profile',url=URL,output=output,latitude=42.2,longitude=-83.2,
        timezone='America/Detroit',order_mode=mode,options_delay=(0,0),detail_limit=limit,run_id=run_id)
    scraper.scrape(args)
    return output,json.loads(output.read_text()),client


def rebind(path,document):
    document.pop('runtime_receipt',None)
    document['runtime_receipt']=storage.archive(path,'runtime','fixture-proof',{'schema_version':1,
        'capture_run':document['capture_run'],'source_url':document['source_url'],'order_mode':document['order_mode'],
        'capture_sha256':fingerprint(document)})
    atomic_json(path,document)


def test_saved_discovery_uses_urls_not_presence_labels_and_normalizes_mode_flags(tmp_path):
    path=tmp_path/'targets.jsonl'
    rows=[{'name':'Lucky','city':'Wyandotte','pos_url':URL+'?owg_ot=to','result':'pickup_chooser'},
        {'name':'Alias','city':'Wyandotte','pos_url':URL,'result':'pickup_chooser'},
        {'name':'No URL','city':'Taylor','platforms':['BeyondMenu'],'pos_url':'https://o.spoton.com/one'},
        {'name':'Closed','city':'Taylor','pos_url':URL.replace('33250','222'),'result':'permanently_closed'}]
    path.write_text('\n'.join(json.dumps(r) for r in rows))
    targets=bm.parse_targets(path);assert len(targets)==1 and targets[0].ordering_url==URL
    path=tmp_path/'targets.md';path.write_text(f'| 1 | Fixture | Wyandotte | DD | BeyondMenu | {URL} |\n')
    assert bm.parse_targets(path)==[TARGET]


@pytest.mark.parametrize('url',['http://www.beyondmenu.com/33250/wyandotte/fixture.aspx','https://www.beyondmenu.com/',
    'https://evil.test/33250/wyandotte/fixture.aspx','https://u:p@www.beyondmenu.com/33250/wyandotte/fixture.aspx'])
def test_target_urls_reject_unrelated_sites_credentials_and_non_https(url):
    with pytest.raises(ValueError):bm.source_url(url)


def test_lookup_resumes_alias_checkpoint_and_preserves_damaged_canonical(tmp_path):
    old=tmp_path/'pickup/old-name.json';old.parent.mkdir()
    atomic_json(storage.checkpoint_path(old),storage.read_work(old,URL,'pickup'))
    assert bm.batch_path(tmp_path,TARGET)==old
    canonical=tmp_path/'pickup/fixture-wyandotte-33250-beyondmenu-pickup.json';canonical.write_text('{')
    assert bm.batch_path(tmp_path,TARGET)==canonical
    assert bm.batch_path(tmp_path,TARGET,'delivery').parent.name=='delivery'


def test_complete_partial_and_delivery_evidence_are_mode_specific(tmp_path,monkeypatch):
    path,main,_=write_capture(tmp_path,monkeypatch)
    metric=bm.harvest_metrics(path,TARGET)
    assert metric['artifact_complete'] and metric['fresh'] and metric['successful']==2
    assert not bm.harvest_metrics(path,TARGET,mode='delivery')['artifact_complete']
    path,_,_=write_capture(tmp_path/'partial',monkeypatch,limit=1)
    metric=bm.harvest_metrics(path,TARGET);assert metric['catalog_complete'] and not metric['artifact_complete'] and metric['successful']==1
    path,_,_=write_capture(tmp_path/'delivery',monkeypatch,mode='delivery')
    assert bm.harvest_metrics(path,TARGET,mode='delivery')['artifact_complete']


def test_freshness_is_bound_and_oldest_detail_age_cannot_be_renewed_by_mtime(tmp_path,monkeypatch):
    path,main,_=write_capture(tmp_path,monkeypatch)
    old=dt.datetime.now(dt.timezone.utc)-dt.timedelta(days=2)
    main['capture_run']['captured_at']=old.isoformat();rebind(path,main)
    assert not bm.harvest_metrics(path,TARGET)['fresh']
    main['capture_run']['captured_at']=dt.datetime.now(dt.timezone.utc).isoformat()
    atomic_json(path,main)  # Mutable timestamp cannot override the bound receipt.
    assert bm.harvest_metrics(path,TARGET)['checkpoint_error']
    rebind(path,main)
    for item in main['result']:
        value=storage.json_artifact(item['option_receipt']);value['captured_at']=old.timestamp()
        ref=storage.archive(path,'options',item['item_id']+'-aged',value)
        item.update(value,option_receipt=ref)
    rebind(path,main)
    assert not bm.harvest_metrics(path,TARGET)['artifact_complete']


def test_source_and_raw_option_damage_never_complete_work(tmp_path,monkeypatch):
    path,main,_=write_capture(tmp_path,monkeypatch)
    ref=main['result'][0]['option_artifacts'][0]['artifact'];Path(ref['path']).write_text('broken')
    metric=bm.harvest_metrics(path,TARGET)
    assert not metric['artifact_complete'] and metric['checkpoint_error'] is None
    Path(main['raw_artifact']['path']).write_text('broken inventory')
    assert bm.harvest_metrics(path,TARGET)['checkpoint_error']


def test_future_bound_timestamp_and_inventory_tampering_do_not_complete(tmp_path,monkeypatch):
    path,main,_=write_capture(tmp_path,monkeypatch)
    main['capture_run']['captured_at']=(dt.datetime.now(dt.timezone.utc)+dt.timedelta(hours=1)).isoformat()
    rebind(path,main);assert not bm.harvest_metrics(path,TARGET)['artifact_complete']
    main['result'][0]['price']='$999.00'
    rebind(path,main);assert bm.harvest_metrics(path,TARGET)['checkpoint_error']


def worker_args(tmp_path,monkeypatch):
    args=bm.parser().parse_args(['--_worker','--profile-id','selected','--mode','pickup','--target-json',json.dumps(TARGET.__dict__),
        '--output',str(tmp_path/'pickup/menu.json'),'--done-file',str(tmp_path/'done.json'),'--mean-per-section','100'])
    for name in ('pool','profile_map','secrets'):
        path=tmp_path/(name+'.json');path.write_text('{}');setattr(args,name,path)
    monkeypatch.setattr(bm,'load_export_file',lambda _: {})
    monkeypatch.setattr(bm,'resolve_profile',lambda *a:RESOLVED)
    return args


def child(monkeypatch,*,failure=None):
    browser=install(monkeypatch,failure=failure);commands=[]
    def run(command,env,check):
        commands.append((command,env));option=lambda key:command[command.index(key)+1]
        args=argparse.Namespace(server='fixture',user=option('--user'),url=command[2],output=Path(command[3]),
            latitude=42.2,longitude=-83.2,timezone='America/Detroit',order_mode=option('--order-mode'),
            run_id=option('--run-id'),mean_per_category=float(option('--mean-per-category')),
            detail_limit=int(option('--detail-limit')),detail_max_age_hours=float(option('--detail-max-age-hours')),options_delay=(0,0))
        try:scraper.scrape(args);return SimpleNamespace(returncode=0)
        except (RuntimeError,ValueError,requests.RequestException):return SimpleNamespace(returncode=2)
    monkeypatch.setattr(bm.subprocess,'run',run)
    return browser,commands


def test_worker_uses_selected_profile_route_mean_and_correlates_current_receipt(tmp_path,monkeypatch):
    args=worker_args(tmp_path,monkeypatch);browser,commands=child(monkeypatch)
    args.beyondmenu_options_delay=(5.,8.)
    monkeypatch.setenv('CAMOUFOX_PROXY_HOST','wrong-inherited-route')
    assert bm.worker(args)==0
    command,env=commands[0]
    assert command[command.index('--options-delay')+1:command.index('--options-delay')+3]==['5.0','8.0']
    assert command[command.index('--user')+1]=='selected' and env['CAMOUFOX_PROXY_HOST']=='selected-route'
    assert command[command.index('--mean-per-category')+1]=='100.0'
    done=json.loads(Path(args.done_file).read_text());assert done['metrics']['artifact_complete'] and done['metrics']['new_successful']==2
    assert done['target_failure'] is None and not done['unproductive']
    assert browser.close_session.call_count==0


def test_partial_worker_is_productive_and_stale_receipts_are_refreshed(tmp_path,monkeypatch):
    args=worker_args(tmp_path,monkeypatch);args.beyondmenu_max_option_items=1;child(monkeypatch)
    assert bm.worker(args)==0
    done=json.loads(Path(args.done_file).read_text());assert not done['metrics']['artifact_complete'] and done['metrics']['new_successful']==1
    assert not done['unproductive']
    browser,_=child(monkeypatch);assert bm.worker(args)==0
    assert browser.posts==['101']


@pytest.mark.parametrize('error,kind,target_failure',[
    (OptionsError('unsupported_nested_modifier_group'),'unsupported_menu_structure',True),
    (OptionsError('size_response_mismatch'),'options_rejected',True),
    (BrowserRequestError(403),'browser_access_denied',False),
    (BrowserRequestError(429),'browser_rate_limited',False),
    (requests.ConnectionError('private transport text'),'browser_transport_error',False)])
def test_failure_families_separate_target_and_profile_health(tmp_path,monkeypatch,error,kind,target_failure):
    args=worker_args(tmp_path,monkeypatch);child(monkeypatch,failure=error)
    assert bm.worker(args)!=0
    done=json.loads(Path(args.done_file).read_text())
    assert done['metrics']['failure_kind']==kind and bool(done['target_failure']) is target_failure
    assert done['unproductive'] is not target_failure
    assert 'private transport text' not in Path(args.done_file).read_text()


def test_ordering_disabled_is_local_to_this_visit(tmp_path,monkeypatch):
    args=worker_args(tmp_path,monkeypatch)
    child(monkeypatch,failure=OrderingUnavailable('Not accepting online orders'))
    assert bm.worker(args)!=0
    done=json.loads(Path(args.done_file).read_text())
    assert not done['unproductive'] and done['target_failure'] is None
    assert done['metrics']['ordering_availability']['status']=='ordering_unavailable'


def test_previous_success_or_wrong_run_report_cannot_satisfy_new_worker(tmp_path,monkeypatch):
    args=worker_args(tmp_path,monkeypatch);child(monkeypatch);assert bm.worker(args)==0
    monkeypatch.setattr(bm.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=0))
    assert bm.worker(args)==2
    done=json.loads(Path(args.done_file).read_text());assert done['metrics']['failure_kind']=='current_run_not_verified'
    assert not done['metrics']['artifact_complete']


def test_current_run_without_bound_receipt_is_not_accepted(tmp_path,monkeypatch):
    args=worker_args(tmp_path,monkeypatch);child(monkeypatch)
    run=bm.subprocess.run
    def unbound(*a,**kw):
        result=run(*a,**kw);path=Path(args.output);main=json.loads(path.read_text())
        main.pop('runtime_receipt');atomic_json(path,main)
        return result
    monkeypatch.setattr(bm.subprocess,'run',unbound)
    assert bm.worker(args)==2
    assert not json.loads(Path(args.done_file).read_text())['metrics']['current_run_reported']


def test_failed_new_open_does_not_erase_unpublished_saved_progress(tmp_path,monkeypatch):
    path,main,_=write_capture(tmp_path,monkeypatch,limit=1)
    path.unlink()  # No published main, as after an interrupted initial batch.
    state=storage.read_work(path,URL,'pickup');state['run_id']='new-open-failed'
    storage.save_work(path,state)
    metrics=bm.harvest_metrics(path,TARGET)
    assert metrics['successful']==1 and not metrics['artifact_complete']
    assert metrics['checkpoint_error'] is None


def test_missing_route_or_corrupt_checkpoint_prevents_child_launch(tmp_path,monkeypatch):
    args=worker_args(tmp_path,monkeypatch);run=Mock();monkeypatch.setattr(bm.subprocess,'run',run)
    monkeypatch.setattr(bm,'resolve_profile',lambda *a:{})
    assert bm.worker(args)==5;run.assert_not_called()
    Path(args.output).parent.mkdir();storage.checkpoint_path(args.output).write_text('{')
    assert bm.worker(args)==3;run.assert_not_called()
    assert not json.loads(Path(args.done_file).read_text())['unproductive']


def test_launch_and_mixed_cli_delegate_to_shared_scheduler(tmp_path,monkeypatch):
    args=bm.parser().parse_args(['--mean-per-section','2','--average-concurrency','1','--output-dir',str(tmp_path),'--log-dir',str(tmp_path/'logs')])
    args.random_seed=7
    popen=Mock(return_value=SimpleNamespace(pid=123));monkeypatch.setattr(bm.subprocess,'Popen',popen)
    state={'jobs':{}};job=bm.provider_adapter(args).launch('selected',TARGET,'pickup',2.4,state)
    assert job['profile_id']=='selected' and job['mode']=='pickup' and len(state['jobs'])==1
    command=popen.call_args.args[0];assert command[command.index('--mean-per-section')+1]=='2.4'
    parsed=bm.parser().parse_args(command[2:])
    assert parsed.random_seed==job['sample_seed'] and parsed.mode=='pickup' and parsed.profile_id==['selected']
    second=bm.provider_adapter(args).launch('other',TARGET,'pickup',2.4,state)
    assert second['sample_seed']!=job['sample_seed']
    assert '--pool' in command and '--profile-map' in command and '--secrets' in command
    adapters=[];monkeypatch.setattr(fleet,'run_dispatch',lambda args,providers,**kw:adapters.extend(providers) or 0)
    assert fleet.scheduler(fleet.parser().parse_args(['--providers','beyondmenu','clover','--output-dir',str(tmp_path)]))==0
    assert adapters[0].modes==('pickup',) and adapters[0].output_path(TARGET,'pickup').parent==tmp_path/'beyondmenu/pickup'


def test_provider_completion_cooldown_and_terminal_block_can_be_cleared(tmp_path,monkeypatch):
    args=bm.parser().parse_args(['--output-dir',str(tmp_path)])
    adapter=bm.provider_adapter(args);path=adapter.output_path(TARGET,'pickup')
    path.parent.mkdir(parents=True);args.output_dir=tmp_path
    atomic_json(Path(str(path)+'.attempts.json'),{'schema_version':1,'run_id':'old','source_url':URL,'order_mode':'pickup',
        'status':'failed','diagnostic':{'kind':'unsupported_menu_structure'}})
    assert adapter.blocked([TARGET])[(TARGET.key,'pickup')]['reason']=='unsupported_menu_structure'
    assert adapter.recent([TARGET],dt.timedelta(hours=1))=={TARGET.key}
    args.clear_blocked_work=True;assert adapter.blocked([TARGET])=={}


@pytest.mark.parametrize('age',[0,-1,float('nan'),float('inf')])
def test_invalid_freshness_rejected_before_dispatch(age):
    args=bm.parser().parse_args([]);args.beyondmenu_max_age_hours=age
    with pytest.raises(ValueError):bm.provider_adapter(args)


def test_real_adapter_uses_shared_cap_routes_cooldown_and_target_failure_reaping(tmp_path,monkeypatch):
    from test_menu_harvest_dispatch import provider
    profile_map=tmp_path/'map';profile_map.write_text(json.dumps({'profiles':[
        {'profile_id':'a','route_id':'one'},{'profile_id':'b','route_id':'two'}]}))
    pool=tmp_path/'pool';pool.write_text(json.dumps({'providers':{'fixture':{'kind':'static',
        'auth':{'username_env':'USER','password_env':'PASS'},
        'endpoints':[{'id':r,'host':'proxy.test','port':8000} for r in ('one','two')]}}}))
    secrets=tmp_path/'secrets';secrets.write_text('USER=fixture\nPASS=fixture\n')
    args=bm.parser().parse_args(['--run','--once','--continuous','--mean-per-section','1','--average-concurrency','2',
        '--same-restaurant-cooldown-hours','1','--profile-id','a','--profile-id','b','--rotate-proxies'])
    args.profile_map=profile_map;args.pool=pool;args.secrets=secrets;args.state=tmp_path/'state'
    args.output_dir=tmp_path/'data';args.log_dir=tmp_path/'logs'
    monkeypatch.setattr(core,'is_official_backend',lambda *a:True);monkeypatch.setattr(core,'profile_tabs',lambda *a:[])
    monkeypatch.setattr(bm,'parse_targets',lambda *a:[TARGET])
    monkeypatch.setattr(bm.subprocess,'Popen',lambda *a,**kw:SimpleNamespace(pid=os.getpid()))
    adapters=[provider(tmp_path,'doordash'),bm.provider_adapter(args)]
    for _ in range(3):assert core.run_dispatch(args,adapters,namespaced=True)==0
    state=core.read_state(args.state)
    assert len(state['jobs'])==2 and {j['provider'] for j in state['jobs'].values()}=={'doordash','beyondmenu'}
    assert len({j['profile_id'] for j in state['jobs'].values()})==2
    assert len({j['proxy_route_id'] for j in state['jobs'].values()})==2
    job=next(j for j in state['jobs'].values() if j['provider']=='beyondmenu')
    atomic_json(job['done_file'],{'finished_at':core.iso(),'exit_code':0,'unproductive':False,'metrics':{}})
    assert core.run_dispatch(args,adapters,namespaced=True)==0
    state=core.read_state(args.state);assert len(state['jobs'])==1
    # Restoring a registered job after supervisor restart still blocks only
    # its qualified work key and leaves the healthy profile available.
    state['jobs'][job['job_id']]=job;core.write_state(args.state,state)
    atomic_json(job['done_file'],{'finished_at':core.iso(),'exit_code':2,'unproductive':False,
        'metrics':{'failure_kind':'unsupported_menu_structure'},'target_failure':{'reason':'unsupported_menu_structure'}})
    core.run_dispatch(args,adapters,namespaced=True)
    state=core.read_state(args.state)
    assert state['blocked_work'][core.work_key('beyondmenu:'+TARGET.key,'pickup')]['reason']=='unsupported_menu_structure'
    assert state['paused_profiles']=={}


@pytest.mark.parametrize('delay',[(2,1),(-1,2),(float('nan'),3),(1,float('inf'))])
def test_invalid_request_pacing_rejected_before_dispatch(delay):
    args=bm.parser().parse_args([]);args.beyondmenu_options_delay=delay
    with pytest.raises(ValueError):bm.provider_adapter(args)
