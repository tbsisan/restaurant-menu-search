"""Grubhub source projection, compact receipts, legacy snapshots and worker hooks."""
import json
from pathlib import Path

import pytest
import requests

import grubhub_observation_history as observations
from grubhub_harvest_batch import record_discovery
from grubhub_options import capture_key
from menu_capture_storage import atomic_json, read_artifact, CheckpointError
from menu_observation_history import read_history, inventory_for, item_presence, category_presence
from test_capture_control_integration import gh_run, gh_good
from test_grubhub_menu import gh


@pytest.fixture(autouse=True)
def no_real_waits(monkeypatch):
    monkeypatch.setattr(gh.time,'sleep',lambda *_:None)


URL = 'https://www.grubhub.com/restaurant/test/1'
ITEMS = [{'id':'1','name':'Soup','price':'$5','description':'Tomato','category_id':'lunch','category_name':'Lunch'},
         {'id':'2','name':'Steak','price':'$20','category_id':'dinner','category_name':'Dinner'}]
MODE = {'ui_verified':True,'selected_mode':'pickup'}


def record(raw, **changes):
    options = {'traversal':{'stop_reason':'bottom_stable'},'started_at':'2026-11-14T16:00:00Z',
        'finished_at':'2026-11-14T16:01:00Z','timezone':'America/Detroit','mode_context':MODE}
    options.update(changes)
    return observations.record_discovery(raw,URL,'pickup',options.pop('items',ITEMS),
        options.pop('tabs',['Lunch','Dinner']),options.pop('complete',True),**options)


def test_featured_copy_and_card_order_keep_one_inventory_and_all_memberships(tmp_path):
    featured={**ITEMS[0],'category_id':'popularItems','category_name':'Best Sellers','description':''}
    first=record(tmp_path,items=[featured]+ITEMS)
    second=record(tmp_path,items=list(reversed(ITEMS))+[featured])
    history=read_history(observations.history_path(tmp_path))
    assert len(history['snapshots'])==2 and len(history['inventories'])==1
    item=inventory_for(history,history['snapshots'][0])['items']['1']
    assert item['category_ids']==['lunch','popularItems'] and item['fields']['description']=='Tomato'
    receipt=json.loads(read_artifact(first))
    assert receipt['schema_version']==2 and 'items' not in receipt
    assert first['observation']['inventory_id']==second['observation']['inventory_id']
    restored=observations.read_discovery(second)
    assert len(restored['items'])==3
    assert {capture_key(URL,i) for i in restored['items']}=={capture_key(URL,i) for i in ITEMS+[featured]}
    row=history['snapshots'][-1]
    assert row['absence_supported'] and row['context']['schedule_kind']=='unverified'
    assert row['local_finished_at']=='2026-11-14T11:01:00-05:00'


def test_disappearance_return_and_membership_change_keep_history(tmp_path):
    record(tmp_path)
    record(tmp_path,items=ITEMS[1:],tabs=['Dinner'])
    record(tmp_path)
    moved=[{**ITEMS[0],'category_id':'dinner','category_name':'Dinner'},ITEMS[1]]
    record(tmp_path,items=moved,tabs=['Dinner'])
    history=read_history(observations.history_path(tmp_path))
    assert len(history['inventories'])==3
    assert [item_presence(history,row,'1') for row in history['snapshots']]==['present','absent','present','present']
    assert category_presence(history,history['snapshots'][-1],'lunch')=='absent'
    assert history['snapshots'][0]['inventory_id']==history['snapshots'][2]['inventory_id']
    assert inventory_for(history,history['snapshots'][-1])['items']['1']['category_ids']==['dinner']


@pytest.mark.parametrize('changes',[
    {'items':[]}, {'complete':False}, {'tabs':['Lunch','Dinner','Missing']},
    {'traversal':{'stop_reason':'bottom_stable','overlap_review_required':True,'overlap_gaps':[{'reason':'no_overlap_bridge'}]}},
    {'mode_context':None}, {'items':[{'id':'1','name':'Uncategorized'}]},
    {'mode_context':{**MODE,'last_restaurant_request_mode':'DELIVERY'}},
])
def test_uncertain_or_empty_observation_cannot_establish_absence(tmp_path,changes):
    record(tmp_path,**changes)
    history=read_history(observations.history_path(tmp_path));row=history['snapshots'][-1]
    assert not row['absence_supported'] and item_presence(history,row,'missing')=='unknown'


@pytest.mark.parametrize('field,value',[('name','Different Soup'),('price','$6'),('description','Different portion')])
def test_conflicting_copies_retain_exact_source_and_fleet_task_keys(tmp_path,field,value):
    alternative={**ITEMS[0],field:value,'category_id':'other','category_name':'Other'}
    items=ITEMS+[alternative]
    evidence=record(tmp_path,items=items,tabs=['Lunch','Dinner','Other'])
    receipt=json.loads(read_artifact(evidence))
    assert receipt['schema_version']==2 and 'items' not in receipt
    restored=observations.read_discovery(evidence)['items']
    assert sorted(restored,key=lambda item:(item['id'],item['category_id']))==sorted(items,key=lambda item:(item['id'],item['category_id']))
    reordered=[dict(reversed(list(item.items()))) for item in reversed(items)]
    second=record(tmp_path,items=reordered,tabs=['Lunch','Dinner','Other'])
    assert json.loads(read_artifact(second))['source_items_artifact']==receipt['source_items_artifact']
    assert len(list((tmp_path/'grubhub-discovery/source-items').glob('*.json')))==1
    history=read_history(observations.history_path(tmp_path));row=history['snapshots'][-1]
    assert 'conflicting_card_fields' in row['warnings'] and not row['absence_supported']
    assert row['diagnostics']['conflicting_item_ids']==['1']


def legacy(raw,name,stamp,items=ITEMS):
    return atomic_json(raw/'grubhub-discovery'/name,{'source_url':URL,'order_mode':'pickup',
        'observed_at':stamp,'complete':True,'category_tabs':['Lunch','Dinner'],'items':items})


def test_legacy_sources_read_and_seed_chronologically_without_modification(tmp_path):
    # Filename order deliberately differs from observation time.
    newer=legacy(tmp_path,'a.json','2026-09-14T17:00:00Z',ITEMS[1:])
    older=legacy(tmp_path,'z.json','2026-09-14T16:00:00Z')
    originals={ref['path']:Path(ref['path']).read_bytes() for ref in (newer,older)}
    assert observations.read_discovery(newer,require_latest=True)['items']==ITEMS[1:]
    history=observations.prepare_history(tmp_path,URL,'pickup')
    assert len(history['snapshots'])==2
    assert history['snapshots'][0]['finished_at']=='2026-09-14T16:00:00Z'
    assert history['snapshots'][0]['timezone'] is None
    assert item_presence(history,history['snapshots'][-1],'1')=='unknown'
    assert observations.read_discovery(newer,require_latest=True)['items']==ITEMS[1:]
    with pytest.raises(ValueError,match='predates'):
        observations.read_discovery(older,require_latest=True)
    record(tmp_path)
    assert len(read_history(observations.history_path(tmp_path))['snapshots'])==3
    assert all(Path(path).read_bytes()==content for path,content in originals.items())


def test_latest_partial_does_not_erase_or_qualify_old_accepted_discovery(tmp_path):
    state={'source_url':URL,'order_mode':'pickup'}
    accepted=record_discovery(state,tmp_path,ITEMS,['Lunch','Dinner'],True,mode_context=MODE)
    current=record_discovery(state,tmp_path,ITEMS[1:],['Dinner'],False,mode_context=MODE)
    assert state['accepted_discovery']==accepted and state['latest_discovery']==current
    assert observations.read_discovery(accepted)['complete']
    with pytest.raises(ValueError,match='latest'):
        observations.read_discovery(accepted,require_latest=True)


@pytest.mark.parametrize('damage',['scope','inventory','complete','observation','missing_history'])
def test_compact_receipt_damage_is_rejected(tmp_path,damage):
    evidence=record(tmp_path)
    document=json.loads(read_artifact(evidence))
    if damage=='scope': document['order_mode']='delivery'
    elif damage=='inventory': document['observation']['inventory_id']='0'*64
    elif damage=='complete': document['complete']=False
    elif damage=='observation': document['observation']['observation_id']='missing'
    else: observations.history_path(tmp_path).unlink()
    forged=atomic_json(tmp_path/'receipt.json',document)
    with pytest.raises(ValueError):observations.read_discovery(forged)


def test_missing_history_with_compact_receipts_is_not_silently_rebuilt(tmp_path):
    record(tmp_path)
    observations.history_path(tmp_path).unlink()
    with pytest.raises(CheckpointError,match='history_missing'):
        observations.prepare_history(tmp_path,URL,'pickup')
    assert not observations.history_path(tmp_path).exists()


def test_bad_legacy_snapshot_leaves_source_intact_and_no_new_history(tmp_path):
    path=tmp_path/'grubhub-discovery/bad.json';path.parent.mkdir();path.write_text('{bad')
    with pytest.raises(CheckpointError):observations.prepare_history(tmp_path,URL,'pickup')
    assert path.read_text()=='{bad' and not observations.history_path(tmp_path).exists()


@pytest.mark.parametrize('batch,inventory_only',[(True,False),(False,False),(False,True)])
def test_worker_records_all_capture_paths_and_reuses_identical_inventory(tmp_path,monkeypatch,batch,inventory_only):
    args,client,raw=gh_run(tmp_path,monkeypatch,batch=batch)
    args.no_options=inventory_only
    monkeypatch.setattr(gh,'select_order_mode',lambda *args:MODE)
    monkeypatch.setattr(gh,'capture_options',lambda *args,**kw:gh_good())
    gh.scrape(args);gh.scrape(args)
    history=read_history(observations.history_path(raw))
    assert len(history['snapshots'])==2 and len(history['inventories'])==1
    assert history['snapshots'][-1]['absence_supported']
    menu=json.loads((raw.parent/'grubhub-menu-test.json').read_text())
    assert menu['extraction_notes']['observation']['observation_id']==history['snapshots'][-1]['observation_id']
    assert any(path.endswith('grubhub-discovery-history.json') for path in menu['raw_artifacts'])


@pytest.mark.parametrize('batch',[True,False])
def test_interrupted_details_keep_observation_and_prior_receipts(tmp_path,monkeypatch,batch):
    args,client,raw=gh_run(tmp_path,monkeypatch,batch=batch)
    monkeypatch.setattr(gh,'select_order_mode',lambda *args:MODE)
    calls=[]
    def capture(*args,**kwargs):
        calls.append(1)
        if len(calls)==2:raise KeyboardInterrupt()
        return gh_good()
    monkeypatch.setattr(gh,'capture_options',capture)
    with pytest.raises(KeyboardInterrupt):gh.scrape(args)
    history=read_history(observations.history_path(raw));row=history['snapshots'][-1]
    assert len(history['snapshots'])==1
    assert row['complete'] is batch
    assert row['absence_supported'] is batch
    if not batch:assert row['stop_reason']=='interrupted'
    saved=json.loads((raw/'grubhub-options-checkpoint.json').read_text())
    assert len(saved['entries'])==1
    client.close_tab.assert_called();client.close_session.assert_called()


def test_browser_loss_records_positive_partial_observation(tmp_path,monkeypatch):
    args,client,raw=gh_run(tmp_path,monkeypatch,batch=True)
    base=client.evaluate.side_effect
    def evaluate(tab,js):
        if js==gh.SCROLL_STATE_JS:raise requests.ConnectionError('browser lost')
        return base(tab,js)
    client.evaluate.side_effect=evaluate
    monkeypatch.setattr(gh,'select_order_mode',lambda *args:MODE)
    with pytest.raises(requests.ConnectionError):gh.scrape(args)
    history=read_history(observations.history_path(raw));row=history['snapshots'][-1]
    assert row['stop_reason']=='browser_error' and not row['absence_supported']
    assert set(inventory_for(history,row)['items'])=={'1','2'}


def test_damaged_history_stops_before_browser_work(tmp_path,monkeypatch):
    args,client,raw=gh_run(tmp_path,monkeypatch)
    raw.mkdir(parents=True);path=observations.history_path(raw);path.write_text('{bad')
    with pytest.raises(CheckpointError):gh.scrape(args)
    assert path.read_text()=='{bad'
    client.health.assert_not_called();client.open_tab.assert_not_called()


def test_modes_keep_independent_histories(tmp_path,monkeypatch):
    args,client,pickup_raw=gh_run(tmp_path,monkeypatch,batch=False)
    args.no_options=True
    monkeypatch.setattr(gh,'select_order_mode',lambda client,tab,mode:{'ui_verified':True,'selected_mode':mode})
    gh.scrape(args)
    args.order_mode='delivery'
    gh.scrape(args)
    pickup=read_history(observations.history_path(pickup_raw))
    delivery=read_history(observations.history_path(tmp_path/'menus/raw'))
    assert pickup['scope']['order_mode']=='pickup' and delivery['scope']['order_mode']=='delivery'
    assert len(pickup['snapshots'])==len(delivery['snapshots'])==1


def test_fleet_cannot_use_old_complete_batch_after_new_nonbatch_observation(tmp_path):
    import orchestrate_grubhub_harvests as fleet
    from test_grubhub_harvest_orchestrator import target
    from grubhub_options import write_checkpoint
    t=target();path=fleet.batch_path(tmp_path,t,'pickup');raw=path.parent
    item=ITEMS[0]
    state={'schema_version':1,'source_url':t.ordering_url,'order_mode':'pickup','complete':True,
           'harvest':{'selection':{'successful':1}}}
    record_discovery(state,raw,[item],['Lunch'],True,mode_context=MODE)
    artifact=atomic_json(raw/'api.json',{})
    entry={'status':'captured','method':'menu_item_api','scope':'all_returned_configurations',
        'option_tree_complete':True,'option_groups':[],'request_context':{'locationMode':'PICKUP'},'raw_artifact':artifact}
    write_checkpoint(raw/'grubhub-options-checkpoint.json',t.ordering_url,{capture_key(t.ordering_url,item):entry})
    atomic_json(path,state)
    assert fleet.harvest_metrics(path,t,'pickup')['artifact_complete']
    partial={'source_url':t.ordering_url,'order_mode':'pickup'}
    record_discovery(partial,raw,[],['Lunch'],False,mode_context=MODE)
    metrics=fleet.harvest_metrics(path,t,'pickup')
    assert not metrics['artifact_complete'] and metrics['successful']==1
    assert json.loads(path.read_text())['complete']  # Reader does not rewrite old state.


def test_conflicting_source_artifact_corruption_is_not_accepted(tmp_path):
    items=ITEMS+[{**ITEMS[0],'price':'$6','category_id':'other','category_name':'Other'}]
    evidence=record(tmp_path,items=items,tabs=['Lunch','Dinner','Other'])
    receipt=json.loads(read_artifact(evidence));path=Path(receipt['source_items_artifact']['path'])
    path.write_text('{bad')
    with pytest.raises(ValueError):observations.read_discovery(evidence)
    with pytest.raises(CheckpointError,match='hash_mismatch'):
        record(tmp_path,items=items,tabs=['Lunch','Dinner','Other'])
    assert path.read_text()=='{bad'


def test_same_category_price_changes_during_discovery_preserve_both_task_keys(tmp_path):
    items=[{**ITEMS[0],'price':'$6'},*ITEMS]
    evidence=record(tmp_path,items=items)
    restored=observations.read_discovery(evidence)['items']
    assert {capture_key(URL,i) for i in restored}=={capture_key(URL,i) for i in items}
