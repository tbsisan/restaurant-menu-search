"""Persistent provider adapters with mocked browser reads and real saved JSON."""
import argparse
import copy
import json
import random
from unittest.mock import Mock

import pytest

import spike_doordash_network_capture as dd
import grubhub_harvest_batch as gh
from grubhub_options import capture_key
from menu_capture_storage import atomic_json

DD_URL = 'https://www.doordash.com/store/test-42/?pickup=true'
GH_URL = 'https://www.grubhub.com/restaurant/test/1'


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(dd.time, 'sleep', lambda *a: None)


def dd_run(tmp_path, monkeypatch, items=None, complete=True):
    client = Mock()
    client.proxy = {'host':'proxy.test','port':8000,'username':'fixture','password':'fixture'}
    client.current_tab.return_value = 'tab'
    client.evaluate.return_value = DD_URL
    items = items if items is not None else [{'item_id':str(i),'name':f'Item {i}', 'section':'Main'} for i in range(1,13)]
    monkeypatch.setattr(dd, 'verify_existing_capture_profile', lambda *a: None)
    monkeypatch.setattr(dd, 'collect_items', lambda *a, **k: (copy.deepcopy(items),
        {'status':'complete' if complete else 'incomplete','stop_reason':'bottom_stable' if complete else 'scroll_limit_reached'}))
    monkeypatch.setattr(dd, 'browse_to_menu_section', lambda *a: None)
    monkeypatch.setattr(dd.Pacer, 'wait', lambda *a: 0)
    monkeypatch.setattr(dd.Pacer, 'maybe_browse_menu', lambda *a: None)
    monkeypatch.setattr(dd.secrets, 'randbits', lambda *a: 777)
    args = argparse.Namespace(store_id='42', output=tmp_path/'harvest.json', url=None, order_mode='pickup',
        items_file=None, sample_per_section=0, incremental_per_section=0, incremental_mean_per_section=100,
        sample_seed=1, limit=0, resume=True, pacing='fast', latitude=42, longitude=-83, timezone='America/Detroit')
    return args, client, items


def capture_ok(client, tab, store_id, item_id, query, *, fulfillment_type):
    return {'ok':True,'item_page':{'itemHeader':{'id':str(item_id)}},
            'diagnostic':{'outcome':'success','fulfillment_type':fulfillment_type}}


def test_doordash_queue_is_saved_before_first_request_and_resumes_without_sampling(tmp_path, monkeypatch):
    args, client, _ = dd_run(tmp_path, monkeypatch)
    def interrupt(*a, **k):
        checkpoint = json.loads(args.output.read_bytes())
        selected = checkpoint['harvest']['selection']
        assert selected['active_batch_seed'] == 777
        assert set(selected['active_batch_item_ids']) == {str(i) for i in range(1,13)}
        assert checkpoint['items'] == []
        raise KeyboardInterrupt()
    monkeypatch.setattr(dd, 'fetch_item_page', interrupt)
    with pytest.raises(KeyboardInterrupt):dd.cmd_harvest(client, args)
    args, client, _ = dd_run(tmp_path, monkeypatch);args.incremental_mean_per_section=.00001
    client.user_id='another-session';client.proxy['host']='another-proxy.test'
    monkeypatch.setattr(dd, 'sample_items_by_section_poisson', Mock(side_effect=AssertionError('Must resume committed queue')))
    capture = Mock(side_effect=capture_ok);monkeypatch.setattr(dd, 'fetch_item_page', capture)
    dd.cmd_harvest(client, args)
    assert capture.call_count == 12
    checkpoint = json.loads(args.output.read_bytes())
    assert checkpoint['complete']
    assert checkpoint['harvest']['selection']['active_batch_seed'] == 777


def test_doordash_defers_disappearance_keeps_history_and_finishes_pending_batch_first(tmp_path, monkeypatch):
    args, client, items = dd_run(tmp_path, monkeypatch)
    calls = []
    def interrupt_after_one(*a, **k):
        if calls:raise KeyboardInterrupt()
        calls.append(a[3]);return capture_ok(*a, **k)
    monkeypatch.setattr(dd, 'fetch_item_page', interrupt_after_one)
    with pytest.raises(KeyboardInterrupt):dd.cmd_harvest(client, args)
    assert calls == ['1']
    changed = [i for i in items if i['item_id'] != '1'] + [{'item_id':'new','name':'New item','section':'Main'}]
    args, client, _ = dd_run(tmp_path, monkeypatch, changed);args.incremental_mean_per_section=.00001
    with monkeypatch.context() as resumed:
        resumed.setattr(dd, 'sample_items_by_section_poisson', Mock(side_effect=AssertionError('Unfinished queue must resume')))
        capture = Mock(side_effect=capture_ok);resumed.setattr(dd, 'fetch_item_page', capture)
        dd.cmd_harvest(client, args)
        assert {call.args[3] for call in capture.call_args_list} == {str(i) for i in range(2,13)}
    checkpoint = json.loads(args.output.read_bytes())
    assert not checkpoint['complete']
    assert '1' not in checkpoint['harvest']['selection']['active_batch_item_ids']
    assert any(i['item_id']=='1' and i.get('item_page') for i in checkpoint['items'])
    assert checkpoint['harvest']['counts']['successful_item_pages'] == 11
    args.incremental_mean_per_section=100
    capture=Mock(side_effect=capture_ok);monkeypatch.setattr(dd,'fetch_item_page',capture)
    dd.cmd_harvest(client,args)
    assert capture.call_count == 1 and capture.call_args.args[3] == 'new'
    assert json.loads(args.output.read_bytes())['complete']


def test_partial_doordash_discovery_cannot_replace_or_defer_committed_queue(tmp_path, monkeypatch):
    args, client, items = dd_run(tmp_path, monkeypatch)
    monkeypatch.setattr(dd, 'fetch_item_page', Mock(side_effect=KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):dd.cmd_harvest(client, args)
    original = args.output.read_bytes()
    args, client, _ = dd_run(tmp_path, monkeypatch, items[:2], complete=False)
    capture=Mock();monkeypatch.setattr(dd,'fetch_item_page',capture)
    with pytest.raises(SystemExit,match='committed detail queue was left unchanged'):
        dd.cmd_harvest(client,args)
    capture.assert_not_called()
    assert args.output.read_bytes() == original


def test_old_flat_doordash_batch_resumes_with_its_saved_seed_and_valid_successes(tmp_path, monkeypatch):
    args, client, _ = dd_run(tmp_path, monkeypatch)
    atomic_json(args.output, {'store_id':'42','source_url':DD_URL,'complete':False,
        'harvest':{'schema_version':2,'selection':{'source':'live_discovery','fulfillment_type':'Pickup',
            'incremental_mean_per_section':1.5,'active_batch_seed':123,'active_batch_item_ids':['1','2']}},
        'items':[{'item_id':'1','item_page':{'itemHeader':{'id':'1'}},'item_page_capture':{'fulfillment_type':'Pickup'}}]})
    monkeypatch.setattr(dd,'sample_items_by_section_poisson',Mock(side_effect=AssertionError('Must use old saved selection')))
    capture=Mock(side_effect=capture_ok);monkeypatch.setattr(dd,'fetch_item_page',capture)
    dd.cmd_harvest(client,args)
    assert capture.call_count == 1 and capture.call_args.args[3] == '2'
    selection = json.loads(args.output.read_bytes())['harvest']['selection']
    assert selection['active_batch_item_ids'] == ['1','2'] and selection['active_batch_seed'] == 123


def test_grubhub_legacy_record_batch_resumes_without_rng_and_keeps_id(tmp_path):
    path=tmp_path/'state.json'
    items=[{'id':str(i),'name':f'Item {i}','price':'$5','category_id':'main'} for i in range(3)]
    keys=[capture_key(GH_URL,i) for i in items]
    old={'schema_version':1,'source_url':GH_URL,'order_mode':'pickup','complete':False,'history':[],
         'active_batch':{'batch_id':'saved-id','created_at':'old','mean_per_section':1.5,
                         'selected':[{'key':k,'item':i} for k,i in zip(keys,items)],'deferred_keys':[]}}
    atomic_json(path,old)
    state=gh.read_batch(path,GH_URL,'pickup')
    good={'status':'captured','option_tree_complete':True,'scope':'all_returned_configurations'}
    rng=Mock(side_effect=AssertionError('No new draws'))
    active=gh.select_batch(state,GH_URL,items,{keys[0]:good},.00001,rng)
    assert active == old['active_batch'] and active['batch_id']=='saved-id'
    assert gh.progress(state,GH_URL,items,{keys[0]:good})['active_batch_pending']==2
    assert not rng.mock_calls


def test_grubhub_changed_price_waits_for_old_pending_work_and_archives_deferrals(tmp_path):
    items=[{'id':str(i),'name':f'Item {i}','price':'$5','category_id':'main'} for i in range(3)]
    state=gh.read_batch(tmp_path/'state.json',GH_URL,'delivery')
    old=copy.deepcopy(gh.select_batch(state,GH_URL,items,{},100,random.Random(4)))
    changed=[{**items[0],'price':'$6'},items[1],items[2]]
    active=gh.select_batch(state,GH_URL,changed,{},100,random.Random(5))
    assert active['batch_id']==old['batch_id']
    assert capture_key(GH_URL,items[0]) in active['deferred_keys']
    good={'status':'captured','option_tree_complete':True,'scope':'all_returned_configurations'}
    entries={capture_key(GH_URL,i):good for i in items[1:]}
    fresh=gh.select_batch(state,GH_URL,changed,entries,100,random.Random(6))
    assert fresh['batch_id']!=old['batch_id']
    assert [x['key'] for x in fresh['selected']]==[capture_key(GH_URL,changed[0])]
    assert state['history'][0]['deferred_keys']==[capture_key(GH_URL,items[0])]


def test_grubhub_archived_batch_is_a_snapshot_not_a_live_alias(tmp_path):
    items=[{'id':'1','name':'Item','price':'$5','category_id':'main'}]
    state=gh.read_batch(tmp_path/'state.json',GH_URL,'pickup')
    active=gh.select_batch(state,GH_URL,items,{},100,random.Random(4))
    good={'status':'captured','option_tree_complete':True,'scope':'all_returned_configurations'}
    gh.select_batch(state,GH_URL,items,{capture_key(GH_URL,items[0]):good},100,random.Random(5))
    active['selected'][0]['item']['name']='changed later'
    assert state['history'][0]['selected'][0]['item']['name']=='Item'


def test_partial_grubhub_progress_cannot_make_committed_pending_work_disappear(tmp_path):
    items=[{'id':str(i),'name':f'Item {i}','price':'$5','category_id':'main'} for i in range(4)]
    state=gh.read_batch(tmp_path/'state.json',GH_URL,'delivery')
    active=gh.select_batch(state,GH_URL,items,{},100,random.Random(4))
    original=copy.deepcopy(active)
    good={'status':'captured','option_tree_complete':True,'scope':'all_returned_configurations'}
    report=gh.progress(state,GH_URL,items[:1],{capture_key(GH_URL,items[1]):good})
    assert report['active_batch_items']==4
    assert report['active_batch_pending']==3
    assert report['deferred_items']==0
    assert state['active_batch']==original


def test_historical_doordash_failure_cannot_block_a_complete_current_menu():
    status=dd.build_harvest_status(
        selected_items=[{'item_id':'current'}],
        results=[{'item_id':'current','item_page':{}},{'item_id':'hidden','item_page':None,'error':'old failure'}],
        discovery={'status':'complete','stop_reason':'bottom_stable'},
        selection={'source':'live_discovery'},finished=True)
    assert status['state']=='complete'
    assert status['failed_items']==[]
    assert status['counts']['successful_item_pages']==1


@pytest.mark.parametrize('mean', ['nan','inf','-inf'])
def test_doordash_cli_rejects_nonfinite_batch_mean_before_browser(tmp_path,monkeypatch,mean):
    import sys
    monkeypatch.setattr(sys,'argv',['capture','harvest','42',str(tmp_path/'out.json'),
                                   '--incremental-mean-per-section='+mean])
    client=Mock();monkeypatch.setattr(dd,'CamoufoxRestClient',client)
    with pytest.raises(SystemExit) as error:dd.main()
    assert error.value.code==2
    client.assert_not_called()
