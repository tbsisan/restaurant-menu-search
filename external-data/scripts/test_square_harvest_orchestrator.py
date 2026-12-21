"""Square target identity, evidence metrics and scheduler → worker integration."""
from datetime import datetime,timedelta,timezone
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import orchestrate_menu_harvests as fleet
import orchestrate_square_harvests as adapter
import square_harvest_targets as targets
import menu_harvest_orchestrator_core as core
import scrape_square_menu as scraper
from menu_capture_storage import atomic_json,load_checkpoint
from square_capture_storage import validate_capture
from square_harvest_metrics import harvest_metrics,assess_attempt
from square_test_support import Client

URL='https://motzs-burgers-southgate.square.site/'
LOCATION='LJKY3TFS7ZK9G'
ALIAS='11f12ec706f1b62786c83cecef6d615a'


def target(**changes):return targets.SquareTarget(**dict({'name':'Motz','city':'Southgate','ordering_url':URL},**changes))


def cohort(path,rows):
    atomic_json(path,{'schema_version':1,'provider':'square','targets':rows});return path


def capture_args(path,**changes):
    args=scraper.parser().parse_args([URL,str(path),'--run-id','original','--proxy-kind','static','--page-size','5','--max-catalog-pages','1',
        '--request-delay','0','0','--retry-delay','0','0'])
    for k,v in changes.items():setattr(args,k,v)
    return args


def fresh_client():
    from zoneinfo import ZoneInfo
    from square_browser import native_time_label
    client=Client()
    now_utc=datetime.now(timezone.utc).replace(microsecond=0)
    zone=ZoneInfo('America/New_York')
    local_midnight=datetime.combine(now_utc.astimezone(zone).date(),datetime.min.time(),tzinfo=zone).astimezone(timezone.utc)
    client.clock=max(now_utc-timedelta(minutes=5),local_midnight)
    if client.clock==local_midnight:
        def tick():
            client.clock+=timedelta(milliseconds=10)
            return client.clock.isoformat()
        client.now=tick
    ready_dt=(now_utc+timedelta(minutes=30)).replace(second=0)
    client.ready=int(ready_dt.timestamp())
    client.label=native_time_label(ready_dt.isoformat(),client.clock.isoformat(),'America/New_York')
    return client


def run_scrape(args,client):
    original=scraper.now;scraper.now=client.now
    try:return scraper.scrape(args,client)
    finally:scraper.now=original


@pytest.fixture
def saved(tmp_path):
    path=tmp_path/'pickup/menu.json';run_scrape(capture_args(path),fresh_client());return path


def local_route(tmp_path,kind='static'):
    pool,mapping,secrets=tmp_path/'pool.json',tmp_path/'profiles.json',tmp_path/'secrets.env'
    atomic_json(pool,{'providers':{'fixture':{'kind':kind,'auth':{'username_env':'SQUARE_TEST_USER','password_env':'SQUARE_TEST_PASS'},
        'endpoints':[{'id':'fixture-route','host':'fixture.invalid','port':8080}]}}})
    atomic_json(mapping,{'profiles':[{'profile_id':'fixture-profile','route_id':'fixture-route'}]})
    secrets.write_text('SQUARE_TEST_USER=fixture-user\nSQUARE_TEST_PASS=fixture-password\n')
    return pool,mapping,secrets


def worker_args(tmp_path,output=None):
    pool,mapping,secrets=local_route(tmp_path)
    return adapter.parser().parse_args(['--_worker','--profile-id','fixture-profile','--target-json',json.dumps(target(expected_location_id=LOCATION).__dict__),
        '--output',str(output or tmp_path/'pickup/menu.json'),'--done-file',str(tmp_path/'done.json'),'--mode','pickup',
        '--run-id','new-run','--pool',str(pool),'--profile-map',str(mapping),'--secrets',str(secrets),
        '--square-page-size','5','--square-max-catalog-pages','1','--square-request-delay','0','0','--square-retry-delay','0','0'])


def test_default_saved_discovery_and_verified_location_aliases():
    values=adapter.discover_targets([adapter.DEFAULT_TARGETS,adapter.DEFAULT_SUPPLEMENTS])
    assert len(values)>=4
    motz=next(t for t in values if t.ordering_url==URL)
    assert dict(motz.location_aliases)[ALIAS]==LOCATION and motz.location_hint==ALIAS
    assert motz.key==URL+'#location='+LOCATION
    assert 'location='+ALIAS in motz.request_url and 'location_id='+LOCATION in motz.request_url
    kgs=next(t for t in values if t.ordering_url=='https://kgs-aa-grill.square.site/')
    assert kgs.expected_location_id=='WPQNKHBDAAFEP'


def test_provider_mentions_do_not_bind_unrelated_urls(tmp_path):
    p=tmp_path/'state.jsonl';p.write_text('\n'.join(json.dumps(r) for r in [
        {'name':'Wrong','city':'Taylor','providers':['Square','DoorDash'],'pos_url':'https://www.clover.com/'},
        {'name':'Custom','city':'Taylor','square_url':'https://order.example/'},
        {'name':'Native','city':'Taylor','ordering_url':'https://somewhere.square.site/'},
        {'name':'Typed','city':'Taylor','ordering_urls':[{'provider':'square','url':'https://shop.example/'}]}]))
    values=adapter.discover_targets([p]);assert {t.name for t in values}=={'Custom','Native','Typed'}
    assert all(t.provenance[0]['sha256']==hashlib.sha256(p.read_bytes()).hexdigest() for t in values)


def test_markdown_labels_bind_only_their_own_link(tmp_path):
    p=tmp_path/'rows.md';p.write_text('| Store | Taylor | [Square](https://order.example/) [DoorDash](https://wrong.example/) |\n')
    assert [t.ordering_url for t in adapter.discover_targets([p])]==['https://order.example/']


def test_custom_domain_root_and_s_order_are_one_target(tmp_path):
    p=cohort(tmp_path/'rows.json',[{'name':'Custom','city':'Taylor','ordering_url':'https://order.example/s/order?location_id=ABC'},
        {'name':'New name','city':'Taylor','ordering_url':'https://order.example/?location_id=ABC'}])
    result=adapter.discover_targets([p]);assert len(result)==1 and result[0].aliases==('New name',)


def test_verified_aliases_merge_without_guessing(tmp_path):
    base=json.loads(adapter.DEFAULT_SUPPLEMENTS.read_text())['targets'][0]
    alias=dict(base,ordering_url=URL+'?location='+ALIAS);alias.pop('expected_location_id');alias.pop('identity_evidence')
    p=cohort(tmp_path/'rows.json',[alias,base])
    assert len(adapter.discover_targets([p]))==1
    cohort(p,[alias,dict(base,identity_evidence=None)])
    with pytest.raises(ValueError,match='Unresolved'):adapter.discover_targets([p])


@pytest.mark.parametrize('change',['hash','location','city'])
def test_saved_identity_proof_must_match(tmp_path,change):
    base=json.loads(adapter.DEFAULT_SUPPLEMENTS.read_text())['targets'][0]
    if change=='hash':base['identity_evidence']['sha256']='0'*64
    elif change=='location':base['expected_location_id']='WRONG'
    else:base['city']='Detroit'
    with pytest.raises(ValueError):adapter.discover_targets([cohort(tmp_path/'rows.json',[base])])


def test_branches_share_storefront_but_not_key_output_or_closure(tmp_path):
    rows=[dict(target(expected_location_id='BRANCH1').__dict__,result='permanently_closed'),target(expected_location_id='BRANCH2').__dict__]
    values=adapter.discover_targets([cohort(tmp_path/'rows.json',rows)])
    assert len(values)==1 and values[0].expected_location_id=='BRANCH2'
    assert adapter.batch_path(tmp_path,target(expected_location_id='BRANCH1'))!=adapter.batch_path(tmp_path,values[0])


def test_closed_record_without_url_suppresses_saved_target(tmp_path):
    rows=[target().__dict__,{'name':'Motz','city':'Southgate','result':'permanently_closed'}]
    assert adapter.discover_targets([cohort(tmp_path/'closed.json',rows)])==[]


@pytest.mark.parametrize('query',['?location=a&location=b','?location_id=','?location_id=OTHER'])
def test_conflicting_location_queries_reject(query):
    with pytest.raises(ValueError):target(ordering_url=URL+query,expected_location_id=LOCATION)


def test_output_lookup_renaming_aliases_and_damage(saved,tmp_path):
    root=saved.parent.parent;t=target(expected_location_id=LOCATION,location_hint=ALIAS)
    assert adapter.batch_path(root,t)==saved
    saved.write_text('{damaged')
    assert adapter.batch_path(root,t)==saved  # checkpoint still authenticates location aliases
    assert harvest_metrics(saved,t)['state']=='damaged'
    atomic_json(saved.parent/'another.json',{'schema_version':1,'platform':'square','source_url':URL,'order_mode':'pickup',
        'restaurant':{'location_id':LOCATION},'location_settings':{'location_aliases':{ALIAS:LOCATION}}})
    with pytest.raises(ValueError,match='Multiple Square'):adapter.batch_path(root,t)


def test_history_alone_identifies_native_branch_and_canonical_damage_is_retained(tmp_path):
    t=target(expected_location_id=LOCATION);canonical=adapter.batch_path(tmp_path,t)
    canonical.parent.mkdir();canonical.write_text('{broken')
    assert adapter.batch_path(tmp_path,t)==canonical
    canonical.unlink()
    atomic_json(canonical.parent/'alias.json.discovery-history.json',{'schema_version':2,
        'scope':{'provider':'square','restaurant_id':LOCATION,'source_url':URL,'order_mode':'pickup'},'inventories':{},'snapshots':[]})
    assert adapter.batch_path(tmp_path,t).name=='alias.json'
    assert adapter.batch_path(tmp_path,target(expected_location_id='OTHER')).name!='alias.json'


def test_partial_page_counts_details_without_restaurant_completion(saved):
    m=assess_attempt(saved,target(expected_location_id=LOCATION),'original',0)
    assert m['accepted'] and m['successful']==m['new_successful']==5 and m['inventory_items']==15 and m['pending_items']==10
    assert m['batch_complete'] and m['availability_checked']==5
    assert not any(m[k] for k in ('menu_complete','restaurant_complete','artifact_complete')) and m['freshness_evaluated']
    for changed in [target(expected_location_id='WRONG'),target(city='Detroit'),target(location_hint='BAD_ALIAS')]:
        assert harvest_metrics(saved,changed)['state']=='damaged'


def test_checkpoint_context_cannot_disagree_with_authenticated_setup(saved):
    path=str(saved)+'.checkpoint.json';work=load_checkpoint(path);work['context']['location_id']='WRONG';atomic_json(path,work)
    m=harvest_metrics(saved,target())
    assert m['state']=='damaged' and not m['runtime_verified']


def test_old_output_cannot_satisfy_new_empty_or_failed_attempt(saved):
    assert not assess_attempt(saved,target(),'absent',0)['accepted']
    assert assess_attempt(saved,target(),'absent',0)['new_successful']==0
    old=saved.read_bytes();started=(datetime.now(timezone.utc)+timedelta(microseconds=1)).isoformat()
    assert adapter.record_worker_failure(saved,target(),'new-failed',started,'worker_process_failed') is None
    m=assess_attempt(saved,target(),'new-failed',1)
    assert not m['accepted'] and m['new_successful']==0 and not m['runtime_verified'] and m['state']=='failed'
    assert old==saved.read_bytes()
    with pytest.raises(ValueError,match='newer_attempt'):validate_capture(json.loads(old),output=saved)


def test_wrapper_cannot_overwrite_newer_checkpoint_mirror(saved):
    path=str(saved)+'.checkpoint.json';work=load_checkpoint(path)
    mirror=work['last_attempt'];mirror.update(run_id='new-owner',started_at=datetime.now(timezone.utc).isoformat())
    atomic_json(path,work);old=Path(path).read_bytes()
    assert adapter.record_worker_failure(saved,target(),'older-wrapper','2026-11-16T10:00:00+00:00','worker_process_failed')=='newer_attempt_owns_output'
    assert Path(path).read_bytes()==old


def test_interrupted_units_survive_without_becoming_complete(tmp_path):
    output=tmp_path/'pickup/menu.json';client=fresh_client();client.interrupt=('availability',1)
    with pytest.raises(KeyboardInterrupt):run_scrape(capture_args(output),client)
    m=assess_attempt(output,target(),'original',130)
    assert m['successful']==m['new_successful']==5 and m['availability_checked']==0 and m['saved_units']==2
    assert not m['accepted'] and not m['batch_complete'] and not m['unproductive']
    work=load_checkpoint(str(output)+'.checkpoint.json');ref=next(u['receipt'] for u in work['units'].values())
    Path(ref['path']).write_text('{}')
    assert harvest_metrics(output,target())['state']=='damaged'


@pytest.mark.parametrize('kind,effect,pause',[('unsupported_menu_structure','target',False),('data_rejected','target',False),
    ('interaction_unverified','neutral',False),('fulfillment_unverified','neutral',False),('browser_transport_error','profile',True),
    ('source_rate_limited','profile',True),('proxy_verification_error','profile',True),('route_configuration_error','neutral',False),('interrupted','neutral',False)])
def test_failure_attribution(tmp_path,kind,effect,pause):
    p=tmp_path/'pickup/menu.json'
    atomic_json(str(p)+'.attempts.json',{'schema_version':1,'platform':'square','source_url':URL,'order_mode':'pickup',
        'run_id':'failed','status':'failed','started_at':'2026-11-16T10:00:00+00:00','finished_at':'2026-11-16T10:01:00+00:00','diagnostic':{'kind':kind}})
    m=assess_attempt(p,target(),'failed',1)
    assert m['failure_effect']==effect and m['unproductive'] is pause


def test_worker_rejects_missing_or_residential_routes_without_launch(tmp_path,monkeypatch):
    args=worker_args(tmp_path);Path(args.secrets).write_text('');launches=[]
    monkeypatch.setattr(adapter,'run_scraper',lambda *a,**k:launches.append(a))
    assert adapter.worker(args)==5 and not launches
    local_route(tmp_path,'rotating_residential');assert adapter.worker(args)==5 and not launches
    assert not load_checkpoint(args.done_file)['unproductive']


def test_real_worker_forwarding_current_capture_and_route_env(tmp_path,monkeypatch):
    args=worker_args(tmp_path);seen=[]
    monkeypatch.setenv('CAMOUFOX_PROXY_HOST','inherited-wrong-route');monkeypatch.setenv('CAMOFOX_PROXY_PASSWORD','inherited-secret')
    def child(command,*,env):
        seen.append(command)
        assert env['CAMOUFOX_PROXY_HOST']=='fixture.invalid' and env['CAMOUFOX_PROXY_KIND']=='static'
        assert 'CAMOFOX_PROXY_PASSWORD' not in env and 'fixture-password' not in str(command)
        assert command[command.index('--user')+1]=='fixture-profile'
        with patch.dict(os.environ,env,clear=True):run_scrape(scraper.parser().parse_args(command[2:]),fresh_client())
        return 0
    monkeypatch.setattr(adapter,'run_scraper',child)
    assert adapter.worker(args)==0 and len(seen)==1
    done=load_checkpoint(args.done_file)
    assert done['metrics']['accepted'] and done['metrics']['successful']==5 and not done['unproductive']


def test_exit_zero_without_current_capture_cannot_reuse_old_success(saved,tmp_path,monkeypatch):
    args=worker_args(tmp_path,saved);old=saved.read_bytes()
    monkeypatch.setattr(adapter,'run_scraper',lambda *a,**k:0)
    assert adapter.worker(args)==2 and saved.read_bytes()==old
    assert not load_checkpoint(args.done_file)['metrics']['accepted']


def test_launch_uses_shared_profile_and_bounded_options(tmp_path,monkeypatch):
    args=worker_args(tmp_path);args.log_dir=tmp_path/'logs';args.output_dir=tmp_path/'outputs'
    commands=[]
    def launch(command,**kw):commands.append(command);assert kw['start_new_session'];return SimpleNamespace(pid=4321)
    monkeypatch.setattr(adapter.subprocess,'Popen',launch);state={'jobs':{}}
    job=adapter.launch_worker(profile_id='fixture-profile',target=target(),mode='pickup',mean_per_section=8,args=args,state=state)
    command=commands[0]
    assert command[command.index('--square-page-size')+1]=='5' and command[command.index('--profile-id')+1]=='fixture-profile'
    assert '--mean-per-category' not in command and job['sampling_applied'] is False
    assert state['jobs'][job['job_id']]==job


def test_provider_and_mixed_fleet_keep_square_opt_in(tmp_path,monkeypatch,saved):
    p=cohort(tmp_path/'targets.json',[target(expected_location_id=LOCATION).__dict__])
    args=adapter.parser().parse_args(['--restaurants',str(p),'--square-cohort-only','--output-dir',str(tmp_path)])
    provider=adapter.provider_adapter(args);values=provider.load_targets()
    assert len(values)==1 and provider.name=='square' and provider.modes==('pickup',)
    assert provider.completed(values)==set() and values[0].key in provider.recent(values,timedelta(hours=1))
    assert 'square' not in fleet.parser().parse_args([]).providers
    args=fleet.parser().parse_args(['--providers','square','--restaurants',str(p),'--square-cohort-only','--output-dir',str(tmp_path)])
    def dispatch(a,providers,*,namespaced):
        assert namespaced and [p.name for p in providers]==['square'];assert providers[0].load_targets()==values;return 17
    monkeypatch.setattr(fleet,'run_dispatch',dispatch);assert fleet.scheduler(args)==17


def test_continuous_live_dispatch_is_allowed_while_remaining_opt_in():
    provider=adapter.provider_adapter(adapter.parser().parse_args(['--run']))
    assert provider.name=='square' and provider.modes==('pickup',)
    assert 'square' not in fleet.parser().parse_args([]).providers


@pytest.mark.parametrize('requested,expected',[
    (None,True),('2026-11-16T11:15:00-05:00',True),
    ('2026-11-16T16:15:00+00:00',True),('2026-11-16T11:30:00-05:00',False),('asap',False)])
def test_completion_requires_the_requested_pickup_schedule(tmp_path,monkeypatch,requested,expected):
    output=tmp_path/'pickup/menu.json'
    client=Client();monkeypatch.setattr(scraper,'now',client.now)
    scraper.scrape(capture_args(output,page_size=200,max_catalog_pages=0),client)
    monkeypatch.setattr(adapter,'harvest_metrics',lambda path,t,**kw:harvest_metrics(path,t,clock=client.clock,**kw))
    p=cohort(tmp_path/'targets.json',[target(expected_location_id=LOCATION).__dict__])
    command=['--restaurants',str(p),'--square-cohort-only','--output-dir',str(tmp_path)]
    if requested:command+=['--square-pickup-at',requested]
    provider=adapter.provider_adapter(adapter.parser().parse_args(command));values=provider.load_targets()
    assert bool(provider.completed(values)) is expected


def test_scheduler_reaps_success_and_target_failure_without_pausing_profile(tmp_path):
    done=tmp_path/'done.json';atomic_json(done,{'finished_at':'2026-11-16T10:01:00+00:00','exit_code':1,'unproductive':False,
        'metrics':{'accepted':False},'target_failure':{'reason':'unsupported_menu_structure'}})
    state={'jobs':{'a':{'job_id':'a','pid':0,'provider':'square','profile_id':'profile','target_key':'square:'+target().key,
        'target_name':'Motz','mode':'pickup','started_at':'2026-11-16T10:00:00+00:00','done_file':str(done)}},
        'history':[],'paused_profiles':{},'blocked_work':{},'unproductive_attempts':{}}
    core.reap_jobs(state,ema_alpha=.2,max_unproductive_attempts=2)
    assert not state['jobs'] and not state['paused_profiles'] and len(state['blocked_work'])==1


def test_actual_dispatch_worker_scraper_and_restart_with_fixture_transport(tmp_path,monkeypatch):
    pool,mapping,secrets=local_route(tmp_path)
    rows=cohort(tmp_path/'targets.json',[target(expected_location_id=LOCATION).__dict__])
    args=fleet.parser().parse_args(['--providers','square','--restaurants',str(rows),'--square-cohort-only',
        '--profile-id','fixture-profile','--pool',str(pool),'--profile-map',str(mapping),'--secrets',str(secrets),
        '--output-dir',str(tmp_path/'outputs'),'--state',str(tmp_path/'state.json'),'--log-dir',str(tmp_path/'logs'),
        '--square-page-size','5','--square-max-catalog-pages','1','--square-request-delay','0','0','--square-retry-delay','0','0',
        '--mean-per-section','1','--average-concurrency','1','--run','--once','--continuous'])
    monkeypatch.setattr(core,'is_official_backend',lambda *a:True)
    monkeypatch.setattr(core,'profile_tabs',lambda *a,**k:[])
    launches=[]
    def child(command,*,env):
        with patch.dict(os.environ,env,clear=True):run_scrape(scraper.parser().parse_args(command[2:]),fresh_client())
        return 0
    def launch(command,**kwargs):
        launches.append(command);assert adapter.worker(adapter.parser().parse_args(command[2:]))==0
        return SimpleNamespace(pid=os.getpid())
    monkeypatch.setattr(adapter,'run_scraper',child);monkeypatch.setattr(adapter.subprocess,'Popen',launch)
    assert fleet.scheduler(args)==0 and len(launches)==1
    assert fleet.scheduler(args)==0 and len(launches)==1  # actual cooldown across scheduler processes/state reads
    state=core.read_state(args.state);assert not state['jobs'] and len(state['history'])==1 and not state['paused_profiles']
    m=state['history'][0]['worker_metrics']
    assert m['accepted'] and m['successful']==5 and m['pending_items']==10 and not m['menu_complete']
