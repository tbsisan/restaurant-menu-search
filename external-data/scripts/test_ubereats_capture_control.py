"""Uber Eats integration of shared pacing/retry control, entirely offline."""
import copy
import json
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest
import requests

import scrape_ubereats_menu as uber
import ubereats_capture as capture
import ubereats_capture_control as control
import ubereats_harvest_state as checkpoints
from test_ubereats_capture import run_capture, tiny_store, URL


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(capture.time,'sleep',lambda _:None)


@pytest.mark.parametrize('status,retryable',[(408,True),(429,True),(500,True),(503,True),(400,False),(403,False),(404,False)])
def test_http_classification_remains_in_uber_eats(status,retryable):
    client=Mock();client.evaluate.return_value={'http_status':status,'body':{}}
    with pytest.raises(capture.CaptureReadError) as caught:
        capture.post_read(client,'tab','getMenuItemV1',{})
    assert caught.value.retryable is retryable
    assert caught.value.http_status==status and not caught.value.recovery_required


@pytest.mark.parametrize('result,kind,retryable,recovery',[
    (None,'invalid_browser_response',True,True),
    ({'read_error':'network_fetch_error'},'network_fetch_error',True,False),
    ({'read_error':'request_timeout'},'request_timeout',True,False),
    ({'http_status':200,'read_error':'response_not_json'},'response_not_json',False,False),
    ({'http_status':200,'body':{'status':'failure','data':{}}},'unsuccessful_payload',False,False),
    ({'http_status':200,'body':{'status':'success','data':None}},'unsuccessful_payload',False,False),
])
def test_empty_invalid_and_api_failures_never_become_success(result,kind,retryable,recovery):
    client=Mock();client.evaluate.return_value=result
    outcome=control.capture_attempt(lambda:capture.post_read(client,'tab','getMenuItemV1',{}))
    assert not outcome['ok']
    diagnostic=control.describe_attempt(outcome)
    assert diagnostic['kind']==kind and diagnostic['retryable'] is retryable
    assert diagnostic['recovery_required'] is recovery


def test_rest_transport_failure_requires_context_reverification():
    client=Mock();client.evaluate.side_effect=requests.ConnectionError('service unavailable')
    with pytest.raises(capture.CaptureReadError) as caught:
        capture.post_read(client,'tab','getMenuItemV1',{})
    assert caught.value.retryable and caught.value.recovery_required


@pytest.mark.parametrize('case,kind,retryable',[
    ('success',None,False),('network','network_fetch_error',True),('timeout','request_timeout',True),
    ('body_timeout','request_timeout',True),('bad_json','response_not_json',False),('http_503','http_error',True),
])
def test_browser_request_envelope_preserves_context_and_classifies_failures(case,kind,retryable):
    runner=r'''
      const fs=require('fs'),vm=require('vm'),input=JSON.parse(fs.readFileSync(0,'utf8')),calls=[];
      const context={AbortSignal:{timeout:ms=>ms},fetch:async(url,options)=>{
        calls.push({url,...options,body:JSON.parse(options.body)});
        if(input.case==='network')throw new TypeError('network');
        if(input.case==='timeout')throw Object.assign(new Error('timeout'),{name:'TimeoutError'});
        return {status:input.case==='http_503'?503:200,json:async()=>{
          if(input.case==='body_timeout')throw Object.assign(new Error('timeout'),{name:'AbortError'});
          if(['bad_json','http_503'].includes(input.case))throw new SyntaxError('not JSON');
          return {status:'success',data:{uuid:'item'}};
        }};
      }};
      vm.runInNewContext(input.expression,context).then(result=>process.stdout.write(JSON.stringify({result,calls})));
    '''
    calls=[]
    class Client:
        def evaluate(self,tab,expression):
            result=subprocess.run(['node','-e',runner],input=json.dumps({'expression':expression,'case':case}),
                                  text=True,capture_output=True,check=True,timeout=10)
            data=json.loads(result.stdout);calls.extend(data['calls']);return data['result']
    body={'storeUuid':'store','menuItemUuid':'item','diningMode':'PICKUP','time':{'asap':True}}
    if kind:
        with pytest.raises(capture.CaptureReadError) as caught:capture.post_read(Client(),'tab','getMenuItemV1',body)
        assert caught.value.kind==kind and caught.value.retryable is retryable
        assert not caught.value.recovery_required
    else:
        result=capture.post_read(Client(),'tab','getMenuItemV1',body)
        assert result['request_body']==body and result['response']['body']['data']['uuid']=='item'
    assert calls[0]['url']=='/_p/api/getMenuItemV1'
    assert calls[0]['body']==body and calls[0]['credentials']=='include' and calls[0]['method']=='POST'


@pytest.mark.parametrize('mode',['pickup','delivery'])
def test_transient_failure_retries_once_and_counts_unique_items_once(tmp_path,monkeypatch,mode):
    args,_=run_capture(tmp_path,monkeypatch,mode=mode)
    original=capture.capture_options;calls=[]
    def operation(*args):
        calls.append(1)
        if len(calls)==1:
            raise capture.CaptureReadError('HTTP 503',kind='http_error',http_status=503,retryable=True)
        return original(*args)
    monkeypatch.setattr(capture,'capture_options',operation)
    recover=Mock();monkeypatch.setattr(uber,'recover_detail_context',recover)
    uber.scrape(args)
    saved=json.loads((tmp_path/mode/'ubereats-harvest-state.json').read_bytes())
    first=next(iter(saved['entries'].values()))
    assert saved['complete'] and saved['last_run']['new_successful']==2
    assert saved['last_run']['attempted']==2 and saved['last_run']['request_attempts']==3
    assert [a['outcome'] for a in first['capture_attempts']]==['failure','success']
    menu=json.loads((tmp_path/mode/'menu.json').read_bytes())
    assert all('options_error' not in item for section in menu['menu']['sections'] for item in section['items'])
    recover.assert_not_called()


def test_checkpoint_failure_prevents_recovery_and_preserves_earlier_receipt(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch)
    original=capture.capture_options;calls=[]
    def operation(*args):
        calls.append(1)
        if len(calls)==2:raise requests.ConnectionError('browser lost')
        return original(*args)
    monkeypatch.setattr(capture,'capture_options',operation)
    save=capture.save_json
    def fail(path,data):
        if Path(path).name=='ubereats-harvest-state.json' and any(e['status']=='failed' for e in data['entries'].values()):
            raise OSError('disk full')
        return save(path,data)
    monkeypatch.setattr(capture,'save_json',fail)
    recover=Mock();monkeypatch.setattr(uber,'recover_detail_context',recover)
    with pytest.raises(OSError,match='disk full'):uber.scrape(args)
    recover.assert_not_called()
    saved=json.loads((tmp_path/'pickup/ubereats-harvest-state.json').read_bytes())
    assert len(saved['entries'])==1 and next(iter(saved['entries'].values()))['status']=='captured'
    assert len(calls)==2


def test_raw_artifact_write_failure_is_not_retried_as_a_capture_failure(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch)
    operation=Mock(wraps=capture.capture_options);monkeypatch.setattr(capture,'capture_options',operation)
    save=capture.save_json
    def fail(path,data):
        if Path(path).name.startswith('item-'):raise OSError('raw disk full')
        return save(path,data)
    monkeypatch.setattr(capture,'save_json',fail)
    recover=Mock();monkeypatch.setattr(uber,'recover_detail_context',recover)
    with pytest.raises(OSError,match='raw disk full'):uber.scrape(args)
    assert operation.call_count==1
    recover.assert_not_called()


def test_interrupted_recovery_saves_current_attempt_and_resumes_pending_queue(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch);args.incremental_mean_per_section=100
    original=capture.capture_options;calls=[]
    def operation(*args):
        calls.append(1)
        if len(calls)==2:raise requests.ConnectionError('browser lost')
        return original(*args)
    monkeypatch.setattr(capture,'capture_options',operation)
    path=tmp_path/'pickup/ubereats-harvest-state.json'
    def recover(*args):
        saved=json.loads(path.read_bytes());entries=list(saved['entries'].values())
        assert entries[0]['status']=='captured'
        assert entries[1]['capture_attempts'][0]['recovery']=='pending'
        assert saved['selection']['active_batch_pending']==1
        raise KeyboardInterrupt()
    monkeypatch.setattr(uber,'recover_detail_context',recover)
    with pytest.raises(KeyboardInterrupt):uber.scrape(args)
    before=json.loads(path.read_bytes())
    args,_=run_capture(tmp_path,monkeypatch);args.incremental_mean_per_section=.0001
    args.user='another-profile'
    spy=Mock(wraps=capture.capture_options);monkeypatch.setattr(capture,'capture_options',spy)
    uber.scrape(args)
    after=json.loads(path.read_bytes())
    assert after['complete'] and spy.call_count==1
    assert after['active_batch']==before['active_batch']


def test_successful_browser_recovery_updates_tab_and_saves_store_evidence(tmp_path,monkeypatch):
    args,client=run_capture(tmp_path,monkeypatch)
    original=capture.capture_options;calls=[]
    def operation(*args):
        calls.append(args[1])
        if len(calls)==1:raise requests.ConnectionError('browser lost')
        return original(*args)
    monkeypatch.setattr(capture,'capture_options',operation)
    def recover(client,tab,url,mode,lat,lon,tz,context,sections,dismiss):
        saved=json.loads((tmp_path/'pickup/ubereats-harvest-state.json').read_bytes())
        assert next(iter(saved['entries'].values()))['capture_diagnostic']['recovery']=='pending'
        return 'restored-tab',capture.read_store(client,tab,context)
    monkeypatch.setattr(uber,'recover_detail_context',recover)
    uber.scrape(args)
    saved=json.loads((tmp_path/'pickup/ubereats-harvest-state.json').read_bytes())
    assert saved['complete'] and calls==['tab','restored-tab','restored-tab']
    assert len(saved['last_run']['recovery_artifacts'])==1
    assert checkpoints.read_artifact(saved['last_run']['recovery_artifacts'][0])['endpoint']=='getStoreV1'
    client.close_tab.assert_called_once_with('restored-tab')


@pytest.mark.parametrize('recovery_ok',[False,True])
def test_failed_or_exhausted_browser_recovery_stops_with_queue_intact(tmp_path,monkeypatch,recovery_ok):
    args,_=run_capture(tmp_path,monkeypatch);args.incremental_mean_per_section=100
    operation=Mock(side_effect=requests.ConnectionError('lost'));monkeypatch.setattr(capture,'capture_options',operation)
    def recover(client,tab,url,mode,lat,lon,tz,context,sections,dismiss):
        return ('restored',capture.read_store(client,tab,context)) if recovery_ok else None
    monkeypatch.setattr(uber,'recover_detail_context',recover)
    with pytest.raises(RuntimeError,match='recovery failed or exhausted'):uber.scrape(args)
    saved=json.loads((tmp_path/'pickup/ubereats-harvest-state.json').read_bytes())
    assert operation.call_count==(2 if recovery_ok else 1)
    assert saved['selection']['active_batch_pending']==2
    assert not saved['complete']


def recovery_fixture(monkeypatch):
    query=tiny_store();context=capture.bootstrap_context([query],query['data']['uuid'],'pickup')
    sections,_=capture.inventory(query['data'],'pickup')
    raw={'endpoint':'getStoreV1','request_body':copy.deepcopy(context['request_body']),
         'response':{'http_status':200,'body':{'status':'success','data':query['data']}}}
    verified=Mock(return_value=(copy.deepcopy(context),copy.deepcopy(raw)))
    monkeypatch.setattr(capture,'verified_context',verified)
    client=Mock();client.proxy={'host':'proxy.test'};client.route_verified=True
    client.current_tab.return_value='owned';client.evaluate.return_value=URL;client.open_tab.return_value='new'
    return client,context,sections,raw,verified


def restore(client,context,sections):
    return control.recover_detail_context(client,'owned',URL,'pickup',42,-83,'America/Detroit',context,sections,Mock())


@pytest.mark.parametrize('change',['request_time','page_context','mode','price','inventory','store_identity'])
def test_restoration_rejects_changed_pricing_time_or_inventory(monkeypatch,change):
    client,context,sections,raw,verified=recovery_fixture(monkeypatch)
    fresh=copy.deepcopy(context)
    if change=='request_time':fresh['request_body']['time']={'asap':False,'scheduledAt':123}
    elif change=='page_context':fresh['query_key'][2]['new_pricing_field']='different'
    elif change=='mode':fresh['order_mode']='delivery'
    elif change=='store_identity':raw['response']['body']['data']['uuid']='wrong-store'
    else:
        payload=next(iter(raw['response']['body']['data']['catalogSectionsMap'].values()))[0]['payload']['standardItemsPayload']
        if change=='price':payload['catalogItems'][0]['price']+=1
        else:payload['catalogItems'].clear()
    verified.return_value=(fresh,raw)
    with pytest.raises(control.ContextRestorationError):restore(client,context,sections)


@pytest.mark.parametrize('failure',['lookup','unrelated_tab','wrong_store','unverified_route'])
def test_restoration_refuses_unrelated_or_unverified_context_before_actions(monkeypatch,failure):
    client,context,sections,_,verified=recovery_fixture(monkeypatch)
    if failure=='lookup':client.current_tab.side_effect=requests.ConnectionError('unavailable')
    elif failure=='unrelated_tab':client.current_tab.return_value='someone-else'
    elif failure=='wrong_store':client.evaluate.return_value=URL.replace('QXhsSH0yVSeESCNVX6sQDQ','7Jz3eyDOQ8qkHgoupCc03w')
    else:client.route_verified=False
    if failure=='lookup':
        with pytest.raises(requests.ConnectionError):restore(client,context,sections)
    else:assert restore(client,context,sections) is None
    verified.assert_not_called();client.open_tab.assert_not_called();client.refresh.assert_not_called()
    client.close_tab.assert_not_called()


def test_missing_tab_reopens_via_proxy_and_retains_frozen_context(monkeypatch):
    client,context,sections,_,verified=recovery_fixture(monkeypatch)
    client.current_tab.return_value=None
    recovered=restore(client,context,sections)
    assert recovered[0]=='new'
    client.open_tab.assert_called_once_with(URL,42,-83,'America/Detroit')
    assert verified.call_args.args[1:4]==('new',URL,'pickup')


def test_owned_tab_restoration_reverifies_original_mode_and_context(monkeypatch):
    client,context,sections,_,verified=recovery_fixture(monkeypatch)
    recovered=restore(client,context,sections)
    assert recovered[0]=='owned'
    assert verified.call_args.args[1:4]==('owned',URL,'pickup')
    client.open_tab.assert_not_called()


def test_new_tab_without_verified_route_is_closed_before_context_requests(monkeypatch):
    client,context,sections,_,verified=recovery_fixture(monkeypatch)
    client.current_tab.return_value=None
    def open_tab(*args):
        client.route_verified=False
        return 'new'
    client.open_tab.side_effect=open_tab
    with pytest.raises(control.ContextRestorationError,match='proxy route'):restore(client,context,sections)
    verified.assert_not_called();client.close_tab.assert_called_once_with('new')


def test_new_tab_is_closed_when_reverification_is_interrupted(monkeypatch):
    client,context,sections,_,verified=recovery_fixture(monkeypatch)
    client.current_tab.return_value=None;verified.side_effect=KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):restore(client,context,sections)
    client.close_tab.assert_called_once_with('new')


def test_changed_recovery_context_retains_accepted_menu_queue_and_prior_success(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch);uber.scrape(args)
    menu=tmp_path/'pickup/menu.json';accepted=menu.read_bytes()
    args,client=run_capture(tmp_path,monkeypatch);args.no_resume=True
    client.current_tab.return_value='tab'
    evaluate=client.evaluate.side_effect
    client.evaluate.side_effect=lambda tab,js: URL if js=='location.href' else evaluate(tab,js)
    verified=capture.verified_context;verifications=[]
    def verify(*args):
        context,raw=verified(*args);context=copy.deepcopy(context);verifications.append(1)
        if len(verifications)>1:context['request_body']['time']={'asap':False,'scheduledAt':123}
        return context,raw
    monkeypatch.setattr(capture,'verified_context',verify)
    operation=capture.capture_options;calls=[]
    def fail_second(*args):
        calls.append(1)
        if len(calls)==2:raise requests.ConnectionError('lost')
        return operation(*args)
    monkeypatch.setattr(capture,'capture_options',fail_second)
    with pytest.raises(control.ContextRestorationError,match='context changed'):uber.scrape(args)
    saved=json.loads((tmp_path/'pickup/ubereats-harvest-state.json').read_bytes())
    entries=list(saved['entries'].values())
    assert entries[0]['status']=='captured' and entries[1]['status']=='failed'
    assert entries[1]['capture_diagnostic']['recovery_error_type']=='ContextRestorationError'
    assert saved['selection']['active_batch_pending']==1 and len(calls)==2
    assert menu.read_bytes()==accepted
