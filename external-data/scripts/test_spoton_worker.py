"""Real worker/browser/storage flow over a synthetic native REST transport."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

import pytest

import scrape_spoton_menu as worker
import spoton_capture_storage as storage
import spoton_browser as browser
import spoton_observation_history as history
from spoton_contract import SpotOnContractError
from spoton_test_support import Client,URL,BREAD,GARLIC
from menu_capture_storage import load_checkpoint,atomic_json,capture_lock,CaptureLockedError,CheckpointError
from menu_browser_interactions import poll_until


def args(tmp_path,**changes):
    a=worker.parser().parse_args([URL,str(tmp_path/'menu.json'),'--proxy-kind','static','--run-id','fixture-run',
        '--item-location-id',BREAD,'--request-delay','0','0','--retry-delay','0','0'])
    for k,v in changes.items():setattr(a,k,v)
    return a


def run(tmp_path,monkeypatch,client=None,**changes):
    client=client or Client();monkeypatch.setattr(worker,'now',client.now);monkeypatch.setattr(storage,'now',client.now)
    monkeypatch.setattr(browser,'poll_until',lambda read,**kw:poll_until(read,**dict(kw,timeout_s=.05,poll_s=.0001,max_attempts=5)))
    a=args(tmp_path,**changes);return worker.scrape(a,client),client,worker.pickup_path(a.output)


def test_one_item_capture_has_real_receipt_replay_and_partial_completion(tmp_path,monkeypatch):
    value,c,output=run(tmp_path,monkeypatch)
    assert len(value['result'])==90 and c.counts=={'type':1,'catalog':2,'detail':1}
    assert value['detail_batch']['requested_item_location_id']==BREAD and value['completion']['batch_complete']
    assert value['completion']['successful_tasks']==1 and value['completion']['pending_tasks']==89
    assert not value['complete'] and not value['completion']['menu_complete'] and not value['completion']['restaurant_complete']
    assert value['order_mode_verified'] and value['status']=='partial'
    assert storage.validate_capture(value,run_id='fixture-run',output=output)==value
    assert any('Yes, schedule pickup'in a[1]for a in c.actions if a[0]=='click')
    assert not any('menu-item-card'in a[1]or'Add to bag'in a[1]for a in c.actions)
    assert c.closed==[('tab','fixture-tab'),('session',None)]
    h=load_checkpoint(history.history_path(output));assert len(h['inventories'])==1 and len(h['snapshots'])==2
    assert all(s['complete']for s in h['snapshots'])
    inventory=next(iter(h['inventories'].values()));assert len(inventory['items'])==90
    assert 'option_groups'not in json.dumps(inventory)


def test_explicit_time_picker_uses_native_input_and_exact_selected_context(tmp_path,monkeypatch):
    c=Client();c.cookie=True;c.pickup=False
    value,c,_=run(tmp_path,monkeypatch,c,pickup_at='2026-11-17T17:00:00-05:00')
    assert value['context']['order_at']=='2026-11-17T17:00:00-05:00'
    assert ('press','Home')in c.actions and c.actions.count(('press','ArrowDown'))==2
    assert any('Dismiss'in a[1]for a in c.actions)and any('input[type="radio"]'in a[1]for a in c.actions)
    assert any('Update'in a[1]for a in c.actions)
    assert all('17%3A00%3A00-05%3A00'in u for route,u in c.calls if route!='type')


def test_asap_picker_reveals_calendar_through_native_scheduled_radio_before_selecting_date(tmp_path,monkeypatch):
    fixture_root=Path(__file__).parent/'fixtures/spoton-lifecycle-v1'
    provenance=load_checkpoint(fixture_root/'provenance.json')
    for name,checksum in provenance['files'].items():
        assert hashlib.sha256((fixture_root/name).read_bytes()).hexdigest()==checksum
    native=load_checkpoint(fixture_root/'pickup-picker-asap.json')
    assert native['radio_controls']==[{'value':'asap','checked':True,'visible':True},
                                     {'value':'custom_time','checked':False,'visible':True}]
    assert 'Schedule for later'in native['visible_labels']
    assert not native['calendar_buttons_present']and not native['time_dropdown_present']
    c=Client();c.schedule_mode='asap'
    value,c,_=run(tmp_path,monkeypatch,c,pickup_at='2026-11-17T17:00:00-05:00')
    clicks=[v for kind,v in c.actions if kind=='click']
    reveal=next(i for i,v in enumerate(clicks)if 'custom_time'in v)
    date=next(i for i,v in enumerate(clicks)if 'button[aria-label='in v)
    assert reveal<date and 'label:has(input[value="custom_time"])'in clicks[reveal]
    assert value['context']['order_at']=='2026-11-17T17:00:00-05:00'


@pytest.mark.parametrize('disabled,sticks,reason',[(True,True,'scheduled_pickup_unavailable'),(False,False,'scheduled_pickup_not_selected')])
def test_unaccepted_scheduling_radio_cannot_send_catalog_or_claim_capture(tmp_path,monkeypatch,disabled,sticks,reason):
    c=Client();c.schedule_mode='asap';c.schedule_disabled=disabled;c.schedule_click_sticks=sticks
    with pytest.raises(ValueError,match=reason):run(tmp_path,monkeypatch,c,pickup_at='2026-11-17T17:00:00-05:00')
    assert not c.counts
    assert not (tmp_path/'pickup/menu.json').exists()
    assert not any('button[aria-label='in v for kind,v in c.actions if kind=='click')
    assert ('press','Escape')in c.actions


def test_unknown_rules_preserve_the_entire_tree_without_successful_detail_claim(tmp_path,monkeypatch):
    c=Client()
    def mutate(route,number,body):
        if route=='detail':body['modifiers'][1]['implicitDefaultModOptionText']='Synthetic unverified implicit choice'
        return body
    c.mutate=mutate
    value,_,output=run(tmp_path,monkeypatch,c,item_location_id=GARLIC)
    assert not value['completion']['batch_complete'] and value['completion']['successful_tasks']==0
    item=next(r for r in value['result']if r['item_location_id']==GARLIC)
    assert item['coverage']['tree_complete']and item['coverage']['pricing_validated']and not item['coverage']['rules_validated']
    assert item['sub_item_groups'][0]['items'][0]['price_adjustment_cents']==0
    assert storage.validate_capture(value,output=output)


def test_retry_checkpoints_before_recovery_and_exhaustion_retains_rejected_bodies(tmp_path,monkeypatch):
    c=Client();c.failures[('detail',1)]=503
    value,c,output=run(tmp_path,monkeypatch,c)
    work=load_checkpoint(str(output)+'.checkpoint.json');stage=next(s for s in work['stages']if s['phase']=='item_detail_get')
    assert len(stage['attempts'])==2 and stage['attempts'][0]['recovery']=='restored'and stage['attempts'][0]['retry_planned']
    assert c.counts['detail']==2 and value['completion']['batch_complete']
    packets=[storage.read({'path':str(p),'sha256':hashlib.sha256(p.read_bytes()).hexdigest()},'fixture-run')for p in output.parent.glob('*-raw/item-detail-*.json')]
    assert {p['status']for p in packets}=={200,503}
    other=tmp_path/'exhausted';c=Client();c.failures={('detail',1):503,('detail',2):503}
    with pytest.raises(browser.SpotOnRequestError):run(other,monkeypatch,c)
    report=load_checkpoint(str(worker.pickup_path(args(other).output))+'.attempts.json')
    assert report['diagnostic']['kind']=='source_transport_error'and c.counts['detail']==2


@pytest.mark.parametrize('change',['delivery','time','dialog'])
def test_context_switch_is_saved_and_rejected_before_publication(tmp_path,monkeypatch,change):
    c=Client()
    def mutate(route,number):
        if route=='detail':
            if change=='delivery':c.pickup=False
            elif change=='time':c.accepted='2026-11-17T17:00:00-05:00'
            else:c.unknown=True
    c.after_fetch=mutate
    with pytest.raises(SpotOnContractError):run(tmp_path,monkeypatch,c)
    output=worker.pickup_path(args(tmp_path).output);assert not output.exists()
    report=load_checkpoint(str(output)+'.attempts.json');assert report['diagnostic']['kind']=='fulfillment_unverified'
    assert report['diagnostic']['artifact']and load_checkpoint(history.history_path(output))['snapshots'][-1]['complete']is False


@pytest.mark.parametrize('failure',['no_proxy','residential','backend','mode'])
def test_preflight_fails_closed_before_navigation(tmp_path,monkeypatch,failure):
    c=Client();changes={}
    if failure=='no_proxy':c.proxy={}
    elif failure=='residential':changes['proxy_kind']='rotating_residential'
    elif failure=='backend':c.official=False
    else:changes['order_mode']='delivery'
    with pytest.raises(SpotOnContractError):run(tmp_path,monkeypatch,c,**changes)
    assert c.opened==0


def test_interruption_preserves_detail_checkpoint_and_incomplete_history(tmp_path,monkeypatch):
    c=Client();c.interrupt=('catalog',2)
    with pytest.raises(KeyboardInterrupt):run(tmp_path,monkeypatch,c)
    output=worker.pickup_path(args(tmp_path).output);work=load_checkpoint(str(output)+'.checkpoint.json')
    assert work['status']=='interrupted' and any(u['status']=='success'for u in work['units'].values())
    unit=next(u for u in work['units'].values()if u['status']=='success')
    binding=storage.read(unit['inventory'],'fixture-run')
    assert storage.validate_setup(binding['evidence']['setup'],'fixture-run')
    h=load_checkpoint(history.history_path(output));assert [s['stop_reason']for s in h['snapshots']]==['initial','incomplete']
    assert not h['snapshots'][-1]['complete'] and c.closed


def test_repeated_work_reuses_body_blobs_and_inventory_without_renewing_evidence(tmp_path,monkeypatch):
    first,c,output=run(tmp_path,monkeypatch)
    before={p.name:(p.read_bytes(),p.stat().st_mtime_ns,p.stat().st_ino)for p in output.parent.glob('*-raw/source-*.txt')}
    old_capture=load_checkpoint(str(output)+'.attempts.json')['capture']
    second,c,_=run(tmp_path,monkeypatch,c,run_id='second-run')
    assert second['capture_run']['run_id']=='second-run'and storage.read(old_capture,'fixture-run')==first
    after={p.name:(p.read_bytes(),p.stat().st_mtime_ns,p.stat().st_ino)for p in output.parent.glob('*-raw/source-*.txt')}
    assert before==after
    h=load_checkpoint(history.history_path(output));assert len(h['inventories'])==1 and len(h['snapshots'])==4
    assert len(load_checkpoint(str(output)+'.checkpoint.json')['captures'])==2


def test_new_failure_cannot_be_concealed_by_old_published_success(tmp_path,monkeypatch):
    value,c,output=run(tmp_path,monkeypatch);old=output.read_bytes();c.interrupt=('catalog',3)
    with pytest.raises(KeyboardInterrupt):run(tmp_path,monkeypatch,c,run_id='failed-new-run')
    assert output.read_bytes()==old
    with pytest.raises(SpotOnContractError,match='newer_attempt_invalidates_output'):storage.validate_capture(value,output=output)


@pytest.mark.parametrize('tamper',['projection','body','run','native','history','runtime'])
def test_tampered_publication_artifacts_or_proofs_fail_replay(tmp_path,monkeypatch,tamper):
    value,_,output=run(tmp_path,monkeypatch)
    entry=next(iter(value['detail_receipts'].values()))
    if tamper=='projection':value['result'][0]['price_cents']+=1
    elif tamper=='body':
        packet=json.loads(Path(entry['packet']['path']).read_text());Path(packet['body_artifacts']['body']['path']).write_text('{}')
    elif tamper=='run':value['capture_run']['run_id']='other-run'
    elif tamper=='native':
        p=Path(entry['packet']['path']);d=json.loads(p.read_text());d['data']['native_after']['modes'][0]['checked']=False
        new=atomic_json(p,d);entry['packet']=new
    elif tamper=='history':
        p=history.history_path(output);d=json.loads(p.read_text());d['snapshots'][0]['context']['fulfillment_verified']=False;atomic_json(p,d)
    else:value['capture_run']['cleanup_verified']=False
    with pytest.raises((ValueError,OSError)):storage.validate_capture(value)


def test_changed_bookend_empty_or_unknown_data_and_cleanup_failure_cannot_publish(tmp_path,monkeypatch):
    for case in ('bookend','empty','schema','cleanup'):
        c=Client();c.fail_cleanup=case=='cleanup'
        def mutate(route,number,body):
            if route=='catalog'and case=='empty':return []
            if route=='catalog'and number==2 and case=='bookend':body[0]['menuItems'][0]['price']='123'
            if route=='detail'and case=='schema':body['unknownPricing']=True
            return body
        c.mutate=mutate;directory=tmp_path/case
        with pytest.raises((ValueError,RuntimeError)):run(directory,monkeypatch,c)
        assert not worker.pickup_path(args(directory).output).exists()


def test_damaged_checkpoint_and_lock_do_not_overwrite_existing_work(tmp_path,monkeypatch):
    output=worker.pickup_path(args(tmp_path).output);output.parent.mkdir(parents=True);path=Path(str(output)+'.checkpoint.json');path.write_text('{damaged')
    with pytest.raises(CheckpointError):run(tmp_path,monkeypatch)
    assert path.read_text()=='{damaged';path.unlink()
    with capture_lock(str(output)+'.lock'):
        with pytest.raises(CaptureLockedError):run(tmp_path,monkeypatch)


def test_current_parser_exports_validated_normalized_data_without_dropping_fields(tmp_path,monkeypatch):
    import parse_spoton_menu as parser
    import sys
    value,_,output=run(tmp_path,monkeypatch,item_location_id=GARLIC)
    destination=tmp_path/'export.json'
    monkeypatch.setattr(sys,'argv',['parse_spoton_menu.py',str(output),str(destination)])
    parser.main()
    assert json.loads(destination.read_text())==value


def test_transient_cookie_during_unresolved_pickup_is_observed_until_scheduling_takes_over(tmp_path,monkeypatch):
    c=Client();c.cookie=c.transient_cookie=True
    value,c,_=run(tmp_path,monkeypatch,c)
    assert value['completion']['batch_complete']
    assert not any('Dismiss'in a[1]for a in c.actions)
    assert any('Yes, schedule pickup'in a[1]for a in c.actions)


def test_incomplete_bootstrap_and_empty_modal_frame_cannot_look_ready(tmp_path,monkeypatch):
    c=Client();c.incomplete_setup_reads=1;c.no_modal_reads=3
    value,c,_=run(tmp_path,monkeypatch,c)
    assert value['completion']['batch_complete']and any('Yes, schedule pickup'in a[1]for a in c.actions)
    c=Client();c.incomplete_setup_reads=100
    with pytest.raises(browser.SpotOnBrowserError,match='unsupported_storefront_bootstrap'):run(tmp_path/'bad',monkeypatch,c)
    output=worker.pickup_path(args(tmp_path/'bad').output);report=load_checkpoint(str(output)+'.attempts.json')
    assert report['diagnostic']['kind']=='unsupported_menu_structure'
    assert storage.read(report['diagnostic']['artifact'],'fixture-run')['jsonld']=={}


def test_ambiguous_native_timeout_is_not_automatically_clicked_again(tmp_path,monkeypatch):
    import requests
    from menu_browser_interactions import InteractionError
    c=Client();original=c.click
    def click(tab,selector):
        if 'Yes, schedule pickup'in selector:
            c.actions.append(('click',selector));response=requests.Response();response.status_code=504
            raise requests.HTTPError(response=response)
        return original(tab,selector)
    c.click=click
    with pytest.raises(InteractionError):run(tmp_path,monkeypatch,c)
    assert sum('Yes, schedule pickup'in a[1]for a in c.actions)==1
    report=load_checkpoint(str(worker.pickup_path(args(tmp_path).output))+'.attempts.json')
    assert report['diagnostic']['kind']=='interaction_unverified'and report['diagnostic']['native_http_status']==504
    assert report['diagnostic']['artifact']
