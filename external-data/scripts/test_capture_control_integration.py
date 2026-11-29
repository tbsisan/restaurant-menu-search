"""Provider adapters keep durable receipts across bounded retry/recovery."""
import argparse
import json
from unittest.mock import Mock

import pytest
import requests

import grubhub_capture_control as gh_control
from grubhub_options_api import ApiCaptureError
from test_grubhub_menu import gh
from test_detail_queue_integration import dd, dd_run, capture_ok


GH_URL='https://www.grubhub.com/restaurant/test/1'


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(dd.time,'sleep',lambda _:None)


def gh_run(tmp_path,monkeypatch,batch=True):
    client=Mock();client.proxy={'host':'fixture','port':8000,'username':'fixture','password':'fixture'}
    client.health.return_value=True;client.open_tab.return_value='tab';client.screenshot.return_value=None
    items=[{'id':str(n),'name':f'Item {n}','category_id':'main','category_name':'Main','price':'$5'} for n in (1,2)]
    def evaluate(tab,js):
        if js==gh.CATEGORY_TABS_JS:return ['Main']
        if js==gh.EXTRACT_JS:return [dict(item) for item in items]
        if js==gh.SCROLL_STATE_JS:return {'y':1000,'height':1000,'total':2000}
        return False
    client.evaluate.side_effect=evaluate
    monkeypatch.setattr(gh,'CamoufoxRestClient',lambda *args:client)
    monkeypatch.setattr(gh,'select_order_mode',Mock())
    args=argparse.Namespace(url=GH_URL,sources_file=None,restaurant_slug='test',restaurant_name='Test',
        latitude=42,longitude=-83,timezone='America/Detroit',address='',server='http://fixture',user='profile',
        max_stalls=1,max_scrolls=5,no_options=False,no_resume=False,max_option_items=2,order_mode='pickup',
        output_dir=tmp_path,incremental_mean_per_section=100 if batch else None,pacing='fast',random_seed=3)
    raw=tmp_path/'pickup/menus/raw'
    return args,client,raw


def gh_good():
    return {'status':'confirmed_optionless','option_groups':[],'option_tree_complete':True,
            'scope':'all_returned_configurations','request_context':{'locationMode':'PICKUP'}}


def test_doordash_current_failure_and_prior_success_survive_interrupt_in_recovery(tmp_path,monkeypatch):
    args,client,_=dd_run(tmp_path,monkeypatch,items=[{'item_id':str(n),'name':f'Item {n}','section':'Main'} for n in (1,2)])
    def fetch(client,tab,store,item,query,**kwargs):
        return capture_ok(client,tab,store,item,query,**kwargs) if item=='1' else dd.item_page_failure('camofox_evaluate_error',retryable=True)
    monkeypatch.setattr(dd,'fetch_item_page',fetch)
    def recover(*args):
        saved=json.loads(path.read_bytes());entries={i['item_id']:i for i in saved['items']}
        assert entries['1']['item_page']
        assert entries['2']['item_page_capture_attempts'][0]['recovery']=='pending'
        raise KeyboardInterrupt()
    path=args.output;monkeypatch.setattr(dd,'recover_tab',recover)
    with pytest.raises(KeyboardInterrupt):dd.cmd_harvest(client,args)
    saved=json.loads(path.read_bytes())
    assert not saved['complete'] and len(saved['items'])==2


def test_doordash_retry_success_keeps_history_and_removes_the_old_error(tmp_path,monkeypatch):
    args,client,_=dd_run(tmp_path,monkeypatch,items=[{'item_id':'1','name':'Taco','section':'Main'}])
    calls=[]
    def fetch(*args,**kwargs):
        calls.append(1)
        return dd.item_page_failure('http_error',retryable=True,http_status=503) if len(calls)==1 else capture_ok(*args,**kwargs)
    monkeypatch.setattr(dd,'fetch_item_page',fetch)
    restore=Mock();monkeypatch.setattr(dd,'recover_tab',restore)
    dd.cmd_harvest(client,args)
    saved=json.loads(args.output.read_bytes());entry=saved['items'][0]
    assert saved['complete'] and len(calls)==2 and 'error' not in entry
    assert [d['outcome'] for d in entry['item_page_capture_attempts']]==['failure','success']
    restore.assert_not_called()


def test_doordash_stops_after_browser_retry_budget_instead_of_failing_every_remaining_item(tmp_path,monkeypatch):
    args,client,_=dd_run(tmp_path,monkeypatch,items=[{'item_id':str(n),'name':f'Item {n}','section':'Main'} for n in (1,2)])
    fetch=Mock(return_value=dd.item_page_failure('camofox_evaluate_error',retryable=True))
    monkeypatch.setattr(dd,'fetch_item_page',fetch)
    restore=Mock(return_value='restored');monkeypatch.setattr(dd,'recover_tab',restore)
    dd.cmd_harvest(client,args)
    saved=json.loads(args.output.read_bytes())
    assert fetch.call_count==2 and restore.call_count==1 and not saved['complete']
    assert len(saved['items'])==1 and len(saved['items'][0]['item_page_capture_attempts'])==2


@pytest.mark.parametrize('batch',[True,False])
def test_grubhub_saves_receipts_and_diagnostics_before_recovery_in_both_paths(tmp_path,monkeypatch,batch):
    args,client,raw=gh_run(tmp_path,monkeypatch,batch)
    calls=[]
    def capture(client,tab,item,**kwargs):
        calls.append((item['id'],tab))
        if item['id']=='2' and calls.count(('2','tab'))==1 and tab=='tab':
            raise ApiCaptureError('browser lost',kind='browser_transport_error',retryable=True,recovery_required=True)
        return gh_good()
    monkeypatch.setattr(gh,'capture_options',capture)
    def restore(*args):
        entries=json.loads((raw/'grubhub-options-checkpoint.json').read_bytes())['entries']
        by_id={e['item_evidence']['id']:e for e in entries.values()}
        assert by_id['1']['option_tree_complete']
        assert by_id['2']['capture_attempts'][0]['recovery']=='pending'
        if batch:
            state=json.loads((raw/'grubhub-harvest-state.json').read_bytes())
            assert state['harvest']['selection']['active_batch_pending']==1
        return 'restored-tab'
    monkeypatch.setattr(gh,'recover_detail_context',restore)
    gh.scrape(args)
    entries=json.loads((raw/'grubhub-options-checkpoint.json').read_bytes())['entries']
    retried=next(e for e in entries.values() if e['item_evidence']['id']=='2')
    assert ('2','restored-tab') in calls and len(calls)==3
    assert [a['outcome'] for a in retried['capture_attempts']]==['failure','success']
    assert retried['capture_attempts'][0]['recovery']=='restored'
    if batch:
        state=json.loads((raw/'grubhub-harvest-state.json').read_bytes())
        assert state['complete'] and state['last_run']['new_successful']==2
        assert state['last_run']['option_items_attempted']==2
    client.close_tab.assert_called_once_with('restored-tab')


def test_grubhub_interrupt_in_recovery_resumes_only_pending_work(tmp_path,monkeypatch):
    args,_,raw=gh_run(tmp_path,monkeypatch)
    monkeypatch.setattr(gh,'capture_options',Mock(side_effect=ApiCaptureError('lost',retryable=True,recovery_required=True)))
    monkeypatch.setattr(gh,'recover_detail_context',Mock(side_effect=KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):gh.scrape(args)
    before=json.loads((raw/'grubhub-harvest-state.json').read_bytes())
    entries=json.loads((raw/'grubhub-options-checkpoint.json').read_bytes())['entries']
    assert next(iter(entries.values()))['capture_attempts'][0]['recovery']=='pending'
    args,_,_=gh_run(tmp_path,monkeypatch)
    capture=Mock(return_value=gh_good());monkeypatch.setattr(gh,'capture_options',capture)
    gh.scrape(args)
    after=json.loads((raw/'grubhub-harvest-state.json').read_bytes())
    assert after['active_batch']==before['active_batch'] and after['complete']
    assert capture.call_count==2


def test_grubhub_checkpoint_failure_prevents_recovery(tmp_path,monkeypatch):
    args,_,_=gh_run(tmp_path,monkeypatch)
    monkeypatch.setattr(gh,'capture_options',Mock(side_effect=ApiCaptureError('lost',retryable=True,recovery_required=True)))
    monkeypatch.setattr(gh,'write_checkpoint',Mock(side_effect=OSError('disk full')))
    restore=Mock();monkeypatch.setattr(gh,'recover_detail_context',restore)
    with pytest.raises(OSError,match='disk full'):gh.scrape(args)
    restore.assert_not_called()


def test_grubhub_stops_after_browser_retry_budget_with_queue_intact(tmp_path,monkeypatch):
    args,_,raw=gh_run(tmp_path,monkeypatch)
    capture=Mock(side_effect=ApiCaptureError('lost',retryable=True,recovery_required=True))
    monkeypatch.setattr(gh,'capture_options',capture)
    restore=Mock(return_value='restored');monkeypatch.setattr(gh,'recover_detail_context',restore)
    with pytest.raises(RuntimeError,match='checkpoint saved'):gh.scrape(args)
    saved=json.loads((raw/'grubhub-harvest-state.json').read_bytes())
    assert capture.call_count==2 and restore.call_count==1
    assert saved['harvest']['selection']['active_batch_pending']==2


@pytest.mark.parametrize('retryable,expected',[(True,2),(False,1)])
def test_grubhub_classified_failures_obey_budget_and_do_not_restore_for_http(tmp_path,monkeypatch,retryable,expected):
    args,client,raw=gh_run(tmp_path,monkeypatch);args.max_option_items=1
    capture=Mock(side_effect=ApiCaptureError('HTTP error',kind='menu_item_http_error',retryable=retryable))
    monkeypatch.setattr(gh,'capture_options',capture)
    restore=Mock();monkeypatch.setattr(gh,'recover_detail_context',restore)
    gh.scrape(args)
    assert capture.call_count==expected
    entry=next(iter(json.loads((raw/'grubhub-options-checkpoint.json').read_bytes())['entries'].values()))
    assert len(entry['capture_attempts'])==expected and not entry['capture_attempts'][-1]['retry_planned']
    restore.assert_not_called()


def recovery_client():
    client=Mock();client.proxy={'host':'fixture'};client.route_verified=True
    client.current_tab.return_value='owned';client.evaluate.return_value=GH_URL;client.open_tab.return_value='new'
    return client


def test_grubhub_restoration_refreshes_owned_store_and_reselects_explicit_mode(monkeypatch):
    client=recovery_client();select=Mock();monkeypatch.setattr(gh_control,'select_order_mode',select)
    assert gh_control.recover_detail_context(client,'owned',GH_URL,'pickup',42,-83,'America/Detroit')=='owned'
    client.refresh.assert_called_once_with('owned')
    select.assert_called_once_with(client,'owned','pickup')


@pytest.mark.parametrize('failure',['lookup','unrelated_tab','wrong_store','unspecified_mode'])
def test_grubhub_recovery_refuses_unverified_or_unrelated_contexts(monkeypatch,failure):
    client=recovery_client()
    if failure=='lookup':client.current_tab.side_effect=requests.ConnectionError('service down')
    if failure=='unrelated_tab':client.current_tab.return_value='someone-else'
    if failure=='wrong_store':client.evaluate.return_value='https://www.grubhub.com/restaurant/other/2'
    mode=None if failure=='unspecified_mode' else 'pickup'
    assert gh_control.recover_detail_context(client,'owned',GH_URL,mode,42,-83,'America/Detroit') is None
    client.open_tab.assert_not_called();client.refresh.assert_not_called();client.close_tab.assert_not_called()


@pytest.mark.parametrize('verified',[True,False])
def test_grubhub_missing_tab_reopens_only_with_verified_proxy_route(monkeypatch,verified):
    client=recovery_client();client.current_tab.return_value=None;client.route_verified=verified
    select=Mock();monkeypatch.setattr(gh_control,'select_order_mode',select)
    result=gh_control.recover_detail_context(client,'owned',GH_URL,'pickup',42,-83,'America/Detroit')
    assert result==('new' if verified else None)
    if verified:
        select.assert_called_once_with(client,'new','pickup')
    else:
        client.close_tab.assert_called_once_with('new');select.assert_not_called()
