"""Actual Square worker/browser logic on a synthetic REST/native UI transport."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from menu_capture_storage import read_artifact,atomic_json,CheckpointError,capture_lock,CaptureLockedError
from menu_observation_history import read_history,item_presence
import scrape_square_menu as worker_module
from scrape_square_menu import parser,pickup_path
from square_browser import SquareBrowserError,SquareRequestError
from square_contract import SquareContractError
from square_capture_storage import artifact,read,validate_capture
from square_test_support import Client


def scrape(a,client=None,**kwargs):
    original=worker_module.now
    if client is not None:worker_module.now=client.now
    try:return worker_module.scrape(a,client,**kwargs)
    finally:worker_module.now=original


def args(tmp_path,**changes):
    a=parser().parse_args(['https://motzs-burgers-southgate.square.site/',str(tmp_path/'motzs.json')])
    a.proxy_kind='datacenter';a.request_delay=(0,0);a.retry_delay=(0,0)
    for key,value in changes.items():setattr(a,key,value)
    return a


def saved(path):return json.loads(Path(path).read_text())


def test_real_worker_native_selector_context_and_replay_validation(tmp_path):
    a=args(tmp_path);client=Client();result=scrape(a,client)
    output=pickup_path(a.output)
    assert result['status']=='complete' and result['order_mode_verified'] is True
    assert result['context']['schedule']=={'kind':'scheduled','requested_for':'2026-11-16T11:15:00-05:00'}
    assert result['inventory']['products']==15 and result['completion']['batch_complete']
    assert result['complete'] and result['completion']['menu_complete'] and not result['completion']['restaurant_complete']
    assert result['completion']['worker_scope']=='resumable_bulk_catalog'
    assert client.closed and client.session_closed and len(client.clicks)==3
    assert validate_capture(saved(output),output=output)==result
    history=read_history(str(output)+'.discovery-history.json')
    assert len(history['inventories'])==1 and len(history['snapshots'])==2
    assert {s['diagnostics']['phase'] for s in history['snapshots']}=={'initial','final'}
    assert all(s['context']['pickup_context']['schedule']['requested_for']=='2026-11-16T11:15:00-05:00' for s in history['snapshots'])
    assert all(s['local_started_at'].startswith('2026-11-16') for s in history['snapshots'])
    for row in history['inventories'].values():
        assert 'option_groups' not in json.dumps(row)
    blobs=list((output.parent/(output.stem+'-raw')).glob('source-*.txt'))
    assert len(blobs)==5  # locations, schedule, categories, products, availability; identical bookends reuse bytes.


def test_one_page_limit_does_not_traverse_remaining_catalog_pages(tmp_path):
    client=Client();result=scrape(args(tmp_path,page_size=5,max_catalog_pages=1),client)
    assert result['inventory']['products']==5 and result['inventory']['source_total_pages']==3
    assert not result['inventory']['source_pagination_complete']
    assert result['completion']['batch_complete'] and not result['complete']
    assert client.requests.count('products')==2  # first page plus same-page final verification.


def test_late_location_dialog_is_selected_instead_of_waited_out(tmp_path):
    class LateDialogClient(Client):
        def state(self):
            state=super().state()
            if not self.requests:
                state.update(header=[],dialogs=[],location_dialog=False,buttons=[],radios=[])
            return state
    client=LateDialogClient();result=scrape(args(tmp_path),client)
    assert result['order_mode_verified'] and len(client.clicks)==3


def test_native_delivery_default_is_explicitly_changed_to_pickup(tmp_path):
    client=Client();client.mode='Delivery'
    result=scrape(args(tmp_path),client)
    assert result['order_mode']=='pickup' and result['order_mode_verified']
    assert '"Pickup"' in client.clicks[0]


def test_delivery_chooser_without_location_radios_is_switched_to_pickup(tmp_path):
    class DeliveryChooser(Client):
        def state(self):
            state=super().state()
            if self.modal and self.mode=='Delivery':
                state.update(location_dialog=False,fulfillment_dialog=True,radios=[],
                    dialogs=['Pickup Delivery Shipping Enter delivery address View menu'])
            return state
    client=DeliveryChooser();client.mode='Delivery'
    result=scrape(args(tmp_path),client)
    assert result['order_mode_verified'] and client.mode=='Pickup' and len(client.clicks)==3


def test_delivery_header_rendered_before_its_chooser_is_not_rejected(tmp_path):
    class LateChooser(Client):
        early=2
        def state(self):
            state=super().state()
            if self.modal and self.early:
                self.early-=1
                state.update(header=['Delivery','Tomorrow: 11:50 AM - 12:00 PM'],dialogs=[],location_dialog=False,buttons=[],radios=[])
            return state
    client=LateChooser();client.mode='Delivery'
    result=scrape(args(tmp_path),client)
    assert result['order_mode_verified'] and client.mode=='Pickup'


def test_pickup_only_location_chooser_does_not_require_mode_tabs(tmp_path):
    class PickupOnly(Client):
        def state(self):
            state=super().state()
            if self.modal:state['buttons']=[b for b in state['buttons'] if b['text']!='Pickup']
            return state
    client=PickupOnly();result=scrape(args(tmp_path),client)
    assert result['order_mode_verified'] and len(client.clicks)==2


def test_homepage_order_online_link_navigates_to_s_order(tmp_path):
    class MultiPageStorefront(Client):
        on_order_page=False
        def state(self):
            state=super().state()
            if not self.on_order_page:
                state.update(header=[],dialogs=[],location_dialog=False,fulfillment_dialog=False,buttons=[],radios=[],
                    order_links=[{'href':'/s/order','text':'Order Online'},{'href':'/s/order','text':'Order now'}])
            return state
        def click(self,tab,selector):
            if '/s/order' in selector:
                self.clicks.append(selector);self.on_order_page=True;self.url='https://motzs-burgers-southgate.square.site/s/order'
                return
            super().click(tab,selector)
    client=MultiPageStorefront();result=scrape(args(tmp_path),client)
    assert result['order_mode_verified'] and any('/s/order' in c for c in client.clicks)


def test_stale_pickup_header_does_not_authorize_another_mode_only_chooser(tmp_path):
    class OtherMode(Client):
        def state(self):
            state=super().state()
            if self.modal:state['buttons']=[dict(b,text='Delivery') if b['text']=='Pickup' else b for b in state['buttons']]
            return state
    client=OtherMode()
    with pytest.raises(SquareContractError,match='unverified_pickup'):scrape(args(tmp_path),client)
    assert not client.clicks


@pytest.mark.parametrize('requested',[None,'asap'])
def test_native_asap_label_and_effective_time_are_preserved(tmp_path,requested,monkeypatch):
    from datetime import datetime,timezone
    client=Client();client.label='As soon as possible';client.clock=datetime(2026,11,16,16,0,tzinfo=timezone.utc)
    monkeypatch.setattr('scrape_square_menu.now',client.now)
    result=scrape(args(tmp_path,pickup_at=requested),client)
    assert result['context']['schedule']=={'kind':'asap'} and result['effective_ready_at']==1794845700


def test_unresolved_option_links_publish_partial_coverage_instead_of_success(tmp_path):
    class PartialClient(Client):
        def evaluate(self,tab,expression,timeout=90):
            packet=super().evaluate(tab,expression,timeout)
            if isinstance(packet,dict) and ('/products?' in packet.get('requested_url','') or '/products/' in packet.get('requested_url','') and '/skus' not in packet['requested_url']):
                body=json.loads(packet['body'])
                row=body['data'][0] if isinstance(body['data'],list) else body['data']
                row['options']['data']=[{'id':'SIZE','square_id':'SIZE','name':'Size',
                    'renderer':'dropdown','choice_order':['Small','Large'],'required':True,'max_length':None,
                    'sort_order':0,'created_at':'synthetic','updated_at':'synthetic'}]
                packet['body']=json.dumps(body)
            return packet
    a=args(tmp_path);result=scrape(a,PartialClient())
    assert not result['completion']['batch_complete'] and result['completion']['successful_units']==2
    assert result['result'][0]['option_capture_status']=='partial'
    assert not result['result'][0]['options_captured']
    assert validate_capture(result,output=pickup_path(a.output))==result


def test_more_than_one_availability_batch_is_context_bound(tmp_path):
    client=Client();result=scrape(args(tmp_path,availability_batch_size=6),client)
    assert client.requests.count('availability')==3 and result['inventory']['availability_complete']
    assert result['completion']['successful_units']==5


@pytest.mark.parametrize('change', ['missing_proxy','residential','backend','egress','mode'])
def test_preflight_rejects_unapproved_routes_backends_and_modes(tmp_path,change):
    a=args(tmp_path);client=Client()
    if change=='missing_proxy':client.proxy=None
    elif change=='residential':a.proxy_kind='rotating_residential'
    elif change=='backend':client.official=False
    elif change=='egress':client.route_verified=False
    else:a.order_mode='delivery'
    with pytest.raises(SquareContractError):scrape(a,client)
    assert client.requests==[]
    if change!='egress':assert client.opened==0


def test_retry_saves_rejected_packet_and_attempt_diagnostics(tmp_path):
    a=args(tmp_path);client=Client();client.failures[('products',1)]=503
    result=scrape(a,client);assert result['completion']['batch_complete']
    report=saved(str(pickup_path(a.output))+'.attempts.json')
    work=saved(str(pickup_path(a.output))+'.checkpoint.json')
    stage=next(s for s in work['stages'] if s['phase']=='initial_catalog_page_get')
    assert len(stage['attempts'])==2 and stage['attempts'][0]['retry_planned']
    assert stage['attempts'][0]['recovery']=='restored'
    rejected=read(stage['attempts'][0]['artifact'],report['run_id'])
    assert rejected['status']==503 and 'controlled rejection' in rejected['body']


def test_body_survives_a_failed_post_request_context_read_before_recovery(tmp_path):
    import requests
    from square_browser import STATE
    class AfterReadFailureClient(Client):
        faulted=False
        def evaluate(self,tab,expression,timeout=90):
            if expression==STATE and self.requests and self.requests[-1]=='products' and not self.faulted:
                self.faulted=True
                raise requests.ConnectionError('synthetic context read failure')
            return super().evaluate(tab,expression,timeout)
    a=args(tmp_path);result=scrape(a,AfterReadFailureClient())
    work=saved(str(pickup_path(a.output))+'.checkpoint.json')
    stage=next(s for s in work['stages'] if s['phase']=='initial_catalog_page_get')
    packet=read(stage['attempts'][0]['artifact'],result['capture_run']['run_id'])
    assert packet['status']==200 and len(json.loads(packet['body'])['data'])==15
    assert packet['native_after'] is None and packet['native_after_error_type']=='ConnectionError'
    assert len(stage['attempts'])==2 and result['completion']['batch_complete']


def test_interruption_preserves_unit_receipts_and_incomplete_sighting(tmp_path):
    a=args(tmp_path);client=Client();client.interrupt=('availability',1)
    with pytest.raises(KeyboardInterrupt):scrape(a,client)
    output=pickup_path(a.output);work=saved(str(output)+'.checkpoint.json')
    assert work['status']=='interrupted' and len(work['units'])==2
    assert client.closed and client.session_closed and not output.exists()
    history=read_history(str(output)+'.discovery-history.json')
    snapshot=history['snapshots'][-1]
    assert snapshot['diagnostics']['phase']=='incomplete' and not snapshot['absence_supported']
    assert item_presence(history,snapshot,'C75ZN4TNSJMCWO2SDVHRPTIJ')=='present'
    second=Client();second.clock=client.clock
    result=scrape(a,second);assert result['completion']['batch_complete']
    assert len(read_history(str(output)+'.discovery-history.json')['inventories'])==1


def test_new_failed_attempt_cannot_be_hidden_by_old_saved_output(tmp_path):
    a=args(tmp_path);first=Client();result=scrape(a,first);output=pickup_path(a.output)
    client=Client();client.clock=first.clock;client.failures[('products',2)]=403
    with pytest.raises(SquareRequestError):scrape(a,client)
    assert saved(output)==result
    with pytest.raises(SquareContractError,match='newer_attempt_invalidates_output'):
        validate_capture(saved(output),output=output)
    work=saved(str(output)+'.checkpoint.json')
    assert work['last_attempt']['status']=='failed' and work['last_attempt']['diagnostic']['kind']=='source_access_denied'


def test_native_context_change_is_not_retried_as_a_proxy_failure(tmp_path):
    a=args(tmp_path);client=Client();client.change_header_on=('products',1)
    with pytest.raises(SquareContractError):scrape(a,client)
    assert client.requests.count('products')==1
    work=saved(str(pickup_path(a.output))+'.checkpoint.json')
    assert work['last_attempt']['diagnostic']['kind']=='fulfillment_unverified'


def test_cleanup_failure_prevents_publication(tmp_path):
    a=args(tmp_path);client=Client();client.fail_cleanup=True
    with pytest.raises(RuntimeError):scrape(a,client)
    assert not pickup_path(a.output).exists() and client.session_closed


def test_damaged_checkpoints_and_concurrent_writers_are_not_reset(tmp_path):
    a=args(tmp_path);output=pickup_path(a.output);output.parent.mkdir()
    checkpoint=Path(str(output)+'.checkpoint.json');checkpoint.write_text('{damaged')
    with pytest.raises(CheckpointError):scrape(a,Client())
    assert checkpoint.read_text()=='{damaged'
    checkpoint.unlink()
    with capture_lock(str(output)+'.lock'):
        with pytest.raises(CaptureLockedError):scrape(a,Client())


@pytest.mark.parametrize('field', ['order_mode_verified','complete','price','pointer','native_mode','api_mode','body','bool_schema','numeric_verified'])
def test_saved_capture_replay_detects_forged_output_and_tampered_evidence(tmp_path,field):
    a=args(tmp_path);result=scrape(a,Client());changed=deepcopy(result)
    if field=='order_mode_verified':changed[field]=False
    elif field=='complete':changed[field]=not changed[field]
    elif field=='price':changed['result'][0]['price_cents']+=1
    elif field=='pointer':changed['discovery_observations']['initial']['inventory_id']='wrong'
    elif field=='bool_schema':changed['schema_version']=True
    elif field=='numeric_verified':changed['order_mode_verified']=1
    else:
        unit=read(changed['evidence']['final'][1],changed['capture_run']['run_id'])
        packet_ref=unit['packet']
        envelope=saved(packet_ref['path'])
        if field in ('native_mode','api_mode'):
            if field=='native_mode':envelope['data']['native_after']['header'][0]='Delivery from 18714 Eureka Rd'
            else:
                for key in ('requested_url','response_url'):envelope['data'][key]=envelope['data'][key].replace('pickup','delivery')
            ref=atomic_json(packet_ref['path'],envelope)
            # A newly hashed envelope cannot authenticate a changed native context.
            unit['packet']=ref
            changed['evidence']['final'][1]=artifact(pickup_path(a.output),'forged-unit',unit,changed['capture_run']['run_id'])
        else:Path(envelope['body_artifacts']['body']['path']).write_text('{}')
    with pytest.raises((SquareContractError,ValueError)):
        validate_capture(changed)


def test_unchanged_source_bytes_and_inventory_reuse_across_runs(tmp_path):
    a=args(tmp_path);first=Client();scrape(a,first);output=pickup_path(a.output)
    directory=output.parent/(output.stem+'-raw');before={p.name for p in directory.glob('source-*.txt')}
    second=Client();second.clock=first.clock;scrape(a,second)
    assert {p.name for p in directory.glob('source-*.txt')}==before
    history=read_history(str(output)+'.discovery-history.json')
    assert len(history['inventories'])==1 and len(history['snapshots'])==4
