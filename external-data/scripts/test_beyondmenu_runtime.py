"""Resume/recovery contracts using real parsers and saved raw delta receipts."""
import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

import beyondmenu_capture_storage as storage
import beyondmenu_capture_control as control
import beyondmenu_options_api as api
from beyondmenu_fulfillment import fingerprint
from menu_capture_control import Pacing
from menu_capture_storage import CheckpointError, CaptureLockedError, capture_lock, read_artifact
from test_beyondmenu_catalog import URL
from test_beyondmenu_fulfillment import receipt
from test_beyondmenu_options import fixture_delta,modifier
from test_beyondmenu_options_api import ITEM, SECOND, PROXY, context


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):monkeypatch.setattr('menu_capture_control.time.sleep',lambda _:None)


def menu(items=None):
    return {'result':copy.deepcopy([ITEM,SECOND] if items is None else items),'completion':{},'complete':False}


def client(*,fail=None,fulfillment=None):
    expected=fulfillment or receipt();state=copy.deepcopy(context())
    state['fields']=[[name,expected['schedule']['date'] if name.endswith('$hvLaterDate') else value] for name,value in state['fields']]
    browser=Mock(proxy=PROXY,route_verified=True)
    browser.posts=[];browser.forms=0;browser.next_token=None
    def evaluate(tab,expr,**kw):
        if api.CONTEXT_JS in expr:
            browser.forms+=1;browser.next_token='initial-token'
            return {**state,'fulfillment_before':expected['state'],'fulfillment_after':expected['state']}
        start=expr.rfind('})({"url"');assert start>=0
        args=json.JSONDecoder().raw_decode(expr[start+3:])[0];fields=dict(args['fields'])
        assert fields['__VIEWSTATE']==browser.next_token
        item=fields[api.ROOT_ITEM];size=fields.get(api.PREFIX+'hvMenuItemSizeID') if api.SIZE_TRIGGER in fields else None
        browser.posts.append((item,size))
        if fail:fail(browser,item,size)
        token='token-'+str(len(browser.posts));browser.next_token=token
        body=fixture_delta(selected='12' if size else '11',groups=modifier(),token=token) if item=='100' else fixture_delta(
            item='101',selected='21',sizes=[('21','Regular','2.00')],title='Second item',token=token)
        return {'status':200,'response_url':URL,'content_type':'text/plain','body':body,
                'fulfillment_before':expected['state'],'fulfillment_after':expected['state']}
    browser.evaluate.side_effect=evaluate
    return browser


def capture(browser,output,*,base=None,**kwargs):
    return api.capture_options(browser,'owned',base or menu(),URL,output,pacing=Pacing({'options_request':0}),
        fulfillment=kwargs.pop('fulfillment',receipt()),retry_delay=0,**kwargs)


def work(output):return json.loads(storage.checkpoint_path(output).read_text())


def test_limited_batches_resume_new_profile_without_repeating_success(tmp_path):
    output=tmp_path/'pickup/menu.json';first=client()
    result=capture(first,output,limit=1)
    assert first.posts==[('100',None),('100','12')] and not result['options_complete']
    assert work(output)['progress']['pending']==1 and work(output)['progress']['active_batch_pending']==0
    second=client();result=capture(second,output,limit=1)
    assert second.posts==[('101',None)] and result['options_complete']
    third=client();assert capture(third,output)['options_complete']
    third.evaluate.assert_not_called()
    assert len(work(output)['batch_history'])==2
    assert '__VIEWSTATE' not in storage.checkpoint_path(output).read_text()


def test_interrupt_keeps_exact_batch_and_earlier_success(tmp_path,monkeypatch):
    output=tmp_path/'menu.json'
    def fail(browser,item,size):
        if item=='101':raise KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):capture(client(fail=fail),output)
    previous=work(output)['selection']
    assert any(e['status']=='success' for e in work(output)['entries'].values())
    monkeypatch.setattr(api,'sample_categories',Mock(side_effect=AssertionError('Do not redraw outstanding batch')))
    browser=client();result=capture(browser,output,per_category=4,sample_seed=999)
    assert browser.posts==[('101',None)] and result['options_complete']
    assert work(output)['selection']==previous


def test_disappeared_items_are_deferred_and_history_retained(tmp_path):
    output=tmp_path/'menu.json'
    with pytest.raises(KeyboardInterrupt):capture(client(fail=lambda *_:(_ for _ in ()).throw(KeyboardInterrupt())),output)
    old=work(output)['selection']
    browser=client();assert capture(browser,output,base=menu([SECOND]))['options_complete']
    current=work(output)['selection']
    assert current['batch_id']==old['batch_id'] and len(current['deferred_keys'])==1
    assert current['deferred_keys'][0].startswith('100:') and browser.posts==[('101',None)]


def test_per_category_sampler_selects_once_and_resumes_persisted_order(tmp_path,monkeypatch):
    output=tmp_path/'menu.json'
    with pytest.raises(KeyboardInterrupt):capture(client(fail=lambda *_:(_ for _ in ()).throw(KeyboardInterrupt())),output,per_category=1)
    before=work(output)['selection'];assert len(before['selected_keys'])==1
    monkeypatch.setattr(api,'sample_categories',Mock(side_effect=AssertionError('No redraw')))
    result=capture(client(),output,per_category=2,sample_seed=44)
    assert not result['options_complete'] and work(output)['selection']==before


@pytest.mark.parametrize('damage',['normalized','raw'])
def test_changed_or_missing_receipt_is_refetched_without_losing_evidence(tmp_path,damage):
    output=tmp_path/'menu.json';capture(client(),output,limit=1)
    entry=next(iter(work(output)['entries'].values()));normalized=json.loads(read_artifact(entry['receipt']))
    ref=entry['receipt'] if damage=='normalized' else normalized['option_artifacts'][0]['artifact']
    Path(ref['path']).write_text('damaged evidence')
    browser=client();capture(browser,output,limit=1)
    assert browser.posts==[('100',None),('100','12')]
    assert next(iter(work(output)['entries'].values()))['reuse_rejected']
    assert Path(ref['path']).read_bytes()==b'damaged evidence' or any(
        p.read_bytes()==b'damaged evidence' for p in Path(ref['path']).parent.glob('*.damaged-*'))


def test_valid_schema4_receipts_seed_the_queue_and_flags_do_not_replace_raw_proof(tmp_path):
    from menu_capture_storage import atomic_json
    output=tmp_path/'menu.json';old=capture(client(),output,limit=1)
    atomic_json(output,{'schema_version':4,'source_url':URL,'order_mode':'pickup','order_mode_verified':True,
        'fulfillment':receipt(),'result':old['result']})
    storage.checkpoint_path(output).unlink()
    browser=client();result=capture(browser,output)
    assert browser.posts==[('101',None)] and result['options_complete']
    state=work(output);entry=next(iter(state['entries'].values()))
    data=json.loads(read_artifact(entry['receipt']));data['option_groups'][0]['options'][0]['price_cents']=999999
    entry['receipt']=atomic_json(tmp_path/'altered-normalized.json',data)
    atomic_json(storage.checkpoint_path(output),state)
    browser=client();capture(browser,output)
    assert browser.posts==[('100',None),('100','12')]


def test_item_or_absolute_schedule_change_prevents_reuse(tmp_path):
    output=tmp_path/'menu.json';capture(client(),output,limit=1)
    changed=receipt();changed['schedule']['date']='2026-11-13'
    changed['state']['time']['value']='Friday 11/13 • 11:30 AM'
    changed['signature']['order_time']=changed['state']['time']['value'];changed['fingerprint']=fingerprint(changed['signature'])
    browser=client(fulfillment=changed);capture(browser,output,limit=1,fulfillment=changed)
    assert browser.posts==[('100',None),('100','12')]
    assert len(work(output)['entries'])==2
    changed=storage.dated_context(changed)
    assert storage.task_key(ITEM,changed)!=storage.task_key({**ITEM,'description':'Different'},changed)


def test_asap_dates_cannot_collapse_to_same_today_label():
    one=receipt();one['schedule'].update(kind='asap',date=None,minute=None);one['capture_date']='2026-11-11'
    two=copy.deepcopy(one);two['capture_date']='2026-11-12'
    assert storage.context_key(one)!=storage.context_key(two)


def test_explicit_freshness_refetches_old_valid_receipts(tmp_path):
    from menu_capture_storage import atomic_json
    import time
    output=tmp_path/'menu.json';capture(client(),output,limit=1)
    state=work(output);entry=next(iter(state['entries'].values()));data=json.loads(read_artifact(entry['receipt']))
    data['captured_at']=time.time()-7200
    entry['receipt']=storage.archive(output,'options','aged',data)
    atomic_json(storage.checkpoint_path(output),state)
    browser=client();capture(browser,output,limit=1,max_age_hours=1)
    assert browser.posts==[('100',None),('100','12')]


@pytest.mark.parametrize('kind',['json','schema','mode'])
def test_damaged_checkpoint_is_unchanged_and_stops_before_browser(tmp_path,kind):
    output=tmp_path/'menu.json';state=storage.read_work(output,URL,'pickup')
    if kind=='schema':state['entries']=[]
    if kind=='mode':state['order_mode']='delivery'
    path=storage.checkpoint_path(output);path.write_text('{' if kind=='json' else json.dumps(state));before=path.read_bytes()
    browser=client()
    with pytest.raises(CheckpointError):capture(browser,output)
    browser.evaluate.assert_not_called();assert path.read_bytes()==before


def test_capture_lock_prevents_another_writer_before_requests(tmp_path):
    output=tmp_path/'menu.json';browser=client()
    with capture_lock(storage.lock_path(output)):
        with pytest.raises(CaptureLockedError):capture(browser,output)
    browser.evaluate.assert_not_called()


def test_retry_checkpoints_before_reload_and_uses_fresh_tokens(tmp_path,monkeypatch):
    output=tmp_path/'menu.json'
    def fail(browser,item,size):
        if item=='101' and browser.posts.count(('101',None))==1:raise requests.Timeout('PRIVATE transport text')
    browser=client(fail=fail)
    def navigate(path,body):
        saved=work(output);entries=list(saved['entries'].values())
        assert entries[0]['status']=='success'
        diagnostic=entries[1]['attempts'][-1]
        assert diagnostic['retry_planned'] and diagnostic['recovery']=='pending'
        assert diagnostic['retry_delay_s']==0
    browser._post.side_effect=navigate
    monkeypatch.setattr('beyondmenu_discovery.discover_catalog',lambda *a,**k:menu())
    assert capture(browser,output)['options_complete']
    assert browser.posts==[('100',None),('100','12'),('101',None),('101',None)] and browser.forms==2
    entry=list(work(output)['entries'].values())[1]
    assert [a['outcome'] for a in entry['attempts']]==['failure','success']
    assert entry['attempts'][0]['recovery']=='restored'
    assert 'PRIVATE' not in storage.checkpoint_path(output).read_text()


def test_retry_budget_is_bounded_and_changed_inventory_blocks_recovery(tmp_path,monkeypatch):
    def fail(browser,item,size):
        if item=='101':raise requests.ConnectionError('private')
    browser=client(fail=fail);output=tmp_path/'bounded.json'
    monkeypatch.setattr('beyondmenu_discovery.discover_catalog',lambda *a,**k:menu())
    with pytest.raises(requests.ConnectionError):capture(browser,output)
    assert browser.posts.count(('101',None))==2 and browser._post.call_count==1
    browser=client(fail=fail);output=tmp_path/'changed.json'
    monkeypatch.setattr('beyondmenu_discovery.discover_catalog',lambda *a,**k:menu([SECOND]))
    with pytest.raises(api.OptionsError,match='inventory_changed'):capture(browser,output)
    assert browser.posts.count(('101',None))==1
    assert list(work(output)['entries'].values())[1]['attempts'][0]['recovery']=='failed'


def test_failed_checkpoint_prevents_reload_backoff_and_second_request(tmp_path,monkeypatch):
    output=tmp_path/'menu.json'
    def fail(browser,item,size):
        if item=='101':raise requests.Timeout('private')
    save=api.save_work
    def disk_full(path,value):
        if any(e['attempts'] and e['attempts'][-1]['outcome']=='failure' for e in value['entries'].values()):raise OSError('disk full')
        return save(path,value)
    monkeypatch.setattr(api,'save_work',disk_full)
    browser=client(fail=fail)
    with pytest.raises(OSError):capture(browser,output)
    assert browser.posts.count(('101',None))==1;browser._post.assert_not_called()


@pytest.mark.parametrize('error,phase,retryable',[
    (requests.Timeout('private'),'detail',True),(requests.Timeout('private'),'fulfillment',False),
    (api.OptionsError('unsupported_nested'),'detail',False),(control.BackendError('bad'),'backend',False),
    (control.BrowserRequestError(503),'detail',True),(control.BrowserRequestError(403),'detail',False)])
def test_only_known_transient_read_failures_retry(error,phase,retryable):
    diagnostic=control.classify(error,phase)
    assert diagnostic['retryable'] is retryable and 'private' not in json.dumps(diagnostic)


@pytest.mark.parametrize('error',[OSError('disk'),KeyboardInterrupt(),TypeError('bug')])
def test_unknown_or_storage_errors_are_not_classified(error):
    with pytest.raises(type(error)):control.attempt(Mock(side_effect=error),'detail')


def test_rate_limit_checkpoints_and_stops_without_reload_or_retry(tmp_path):
    def fail(browser,item,size):
        if item=='101':raise control.BrowserRequestError(429,retry_after='120')
    browser=client(fail=fail);output=tmp_path/'limited.json'
    with pytest.raises(control.BrowserRequestError):capture(browser,output)
    assert browser.posts.count(('101',None))==1
    browser._post.assert_not_called()
    entries=list(work(output)['entries'].values())
    assert entries[0]['status']=='success'
    diagnostic=entries[1]['attempts'][-1]
    assert diagnostic['kind']=='browser_rate_limited' and diagnostic['retry_after']=='120'
    assert not diagnostic['retry_planned'] and not diagnostic['recovery_required']
