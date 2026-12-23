"""Offline resume, corruption, mode separation and durable batch behavior."""
import argparse
import copy
import json
import random
import shutil
from pathlib import Path
from unittest.mock import Mock

import pytest

import scrape_ubereats_menu as uber
import ubereats_capture as cap
import ubereats_harvest_state as state
from test_ubereats_capture import run_capture,tiny_store


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):monkeypatch.setattr(cap.time,'sleep',lambda _:None)


def target():return argparse.Namespace(ordering_url='https://www.ubereats.com/store/camino-real-mexican-grill-wyandotte/QXhsSH0yVSeESCNVX6sQDQ')


def test_partial_run_resumes_only_missing_item_on_another_profile_and_route(tmp_path,monkeypatch):
    args,c=run_capture(tmp_path,monkeypatch,budget=1);args.user='profile-a'
    first=Mock(wraps=cap.capture_options);monkeypatch.setattr(cap,'capture_options',first)
    with pytest.raises(RuntimeError,match='incomplete'):uber.scrape(args)
    assert first.call_count==1
    args,c=run_capture(tmp_path,monkeypatch,budget=1);args.user='profile-b';c.proxy['host']='second-route.test'
    second=Mock(wraps=cap.capture_options);monkeypatch.setattr(cap,'capture_options',second)
    uber.scrape(args)
    assert second.call_count==1
    doc=json.loads((tmp_path/'pickup/menu.json').read_text())
    assert doc['extraction_notes']['complete'] and doc['extraction_notes']['options_reused']==1
    metrics=state.harvest_metrics(tmp_path/'pickup/ubereats-harvest-state.json',target(),'pickup')
    assert metrics['artifact_complete'] and metrics['successful']==2


def test_interrupt_keeps_first_receipt_and_releases_mode_lock(tmp_path,monkeypatch):
    args,c=run_capture(tmp_path,monkeypatch);original=cap.capture_options
    def capture(*a):
        if capture.calls:raise KeyboardInterrupt()
        capture.calls+=1;return original(*a)
    capture.calls=0;monkeypatch.setattr(cap,'capture_options',capture)
    with pytest.raises(KeyboardInterrupt):uber.scrape(args)
    checkpoint=json.loads((tmp_path/'pickup/ubereats-harvest-state.json').read_text())
    assert sum(e['status']=='captured' for e in checkpoint['entries'].values())==1
    assert checkpoint['last_run']['status']=='interrupted'
    c.close_tab.assert_called_once_with('tab')
    args,_=run_capture(tmp_path,monkeypatch);spy=Mock(wraps=cap.capture_options);monkeypatch.setattr(cap,'capture_options',spy)
    uber.scrape(args);assert spy.call_count==1


def test_corrupt_receipt_invalidates_completion_and_is_recaptured(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch);uber.scrape(args)
    path=tmp_path/'pickup/ubereats-harvest-state.json';d=json.loads(path.read_text())
    artifact=next(iter(d['entries'].values()))['raw_artifact'];Path(artifact['path']).write_text('corrupted')
    assert not state.harvest_metrics(path,target(),'pickup')['artifact_complete']
    args,_=run_capture(tmp_path,monkeypatch);spy=Mock(wraps=cap.capture_options);monkeypatch.setattr(cap,'capture_options',spy)
    uber.scrape(args);assert spy.call_count==1
    assert state.harvest_metrics(path,target(),'pickup')['artifact_complete']


def test_changed_item_price_invalidates_only_that_receipt(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch);uber.scrape(args)
    args,_=run_capture(tmp_path,monkeypatch,price_bump=7);spy=Mock(wraps=cap.capture_options);monkeypatch.setattr(cap,'capture_options',spy)
    uber.scrape(args);assert spy.call_count==1


def test_copied_pickup_state_is_rejected_in_delivery_directory(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch);uber.scrape(args)
    other=tmp_path/'delivery';other.mkdir();shutil.copyfile(tmp_path/'pickup/ubereats-harvest-state.json',other/'ubereats-harvest-state.json')
    args,c=run_capture(tmp_path,monkeypatch,mode='delivery')
    with pytest.raises(ValueError,match='source/mode/schema mismatch'):uber.scrape(args)
    c.open_tab.assert_not_called()


def test_no_resume_forces_recapture_but_not_in_incremental_mode(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch);uber.scrape(args)
    args,_=run_capture(tmp_path,monkeypatch);args.no_resume=True
    spy=Mock(wraps=cap.capture_options);monkeypatch.setattr(cap,'capture_options',spy)
    uber.scrape(args);assert spy.call_count==2
    args.incremental_mean_per_section=1
    with pytest.raises(ValueError,match='requires options'):uber.scrape(args)


def test_incremental_queue_is_saved_and_unchanged_until_pending_work_finishes(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch,budget=1);args.incremental_mean_per_section=100
    uber.scrape(args)
    path=tmp_path/'pickup/ubereats-harvest-state.json';before=json.loads(path.read_text());queue=copy.deepcopy(before['active_batch'])
    assert len(queue['selected_keys'])==2 and not before['complete']
    args,_=run_capture(tmp_path,monkeypatch,budget=1);args.incremental_mean_per_section=.0001;args.user='other-route-profile'
    uber.scrape(args)
    after=json.loads(path.read_text());assert after['active_batch']['batch_id']==queue['batch_id']
    assert after['active_batch']['selected_keys']==queue['selected_keys']
    assert after['complete']


def test_partial_discovery_preserves_accepted_snapshot_and_menu(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch);uber.scrape(args)
    path=tmp_path/'pickup/ubereats-harvest-state.json';before=json.loads(path.read_text());menu=(tmp_path/'pickup/menu.json').read_bytes()
    args,_=run_capture(tmp_path,monkeypatch,missing=True)
    with pytest.raises(RuntimeError,match='coverage'):uber.scrape(args)
    after=json.loads(path.read_text());assert after['accepted_discovery']==before['accepted_discovery']
    assert (tmp_path/'pickup/menu.json').read_bytes()==menu
    assert after['last_run']['menu_complete'] is False


def test_previous_standalone_menu_receipts_can_seed_new_checkpoints_offline(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch);uber.scrape(args)
    (tmp_path/'pickup/ubereats-harvest-state.json').unlink()
    args,_=run_capture(tmp_path,monkeypatch);spy=Mock(wraps=cap.capture_options);monkeypatch.setattr(cap,'capture_options',spy)
    uber.scrape(args);spy.assert_not_called()


def test_mode_lock_rejects_second_writer(tmp_path):
    with state.capture_lock(tmp_path/'capture.lock'):
        with pytest.raises(RuntimeError,match='Another capture owns'):
            with state.capture_lock(tmp_path/'capture.lock'):pass


def test_item_key_includes_order_time_but_not_browser_or_proxy():
    q=tiny_store();ctx=cap.bootstrap_context([q],q['data']['uuid'],'pickup');ss,_=cap.inventory(q['data'],'pickup');item=ss[0]['items'][0]
    a=state.item_key(ctx,item);ctx['profile']='other';ctx['proxy']='other';assert state.item_key(ctx,item)==a
    ctx['request_body']['time']={'asap':False,'scheduledAt':123};assert state.item_key(ctx,item)!=a


def test_missing_old_versions_are_deferred_then_new_versions_sampled():
    s={'active_batch':{'selected_keys':['old'],'deferred_keys':[]},'history':[]}
    visible={'new':{'section_uuid':'menu','subsection_uuid':'cat'}}
    active=state.select_batch(s,visible,set(),100,rng=random.Random(1))
    assert s['history'][0]['deferred_keys']==['old']
    assert active['selected_keys']==['new']


def test_zero_poisson_draw_is_inventory_complete_without_false_full_completion(tmp_path,monkeypatch):
    class Zero:
        def expovariate(self,*a):return 1000
        def sample(self,items,n):return []
        def shuffle(self,items):pass
    original=state.select_batch
    monkeypatch.setattr(state,'select_batch',lambda s,v,k,m:original(s,v,k,m,Zero()))
    args,_=run_capture(tmp_path,monkeypatch);args.incremental_mean_per_section=.01
    spy=Mock(wraps=cap.capture_options);monkeypatch.setattr(cap,'capture_options',spy)
    uber.scrape(args);spy.assert_not_called()
    metrics=state.harvest_metrics(tmp_path/'pickup/ubereats-harvest-state.json',target(),'pickup')
    assert metrics['last_run']['menu_complete']
    assert metrics['active_batch_items']==0
    assert not metrics['artifact_complete']


def test_matching_hash_does_not_excuse_wrong_request_mode(tmp_path,monkeypatch):
    import hashlib
    args,_=run_capture(tmp_path,monkeypatch);uber.scrape(args)
    path=tmp_path/'pickup/ubereats-harvest-state.json';d=json.loads(path.read_text());entry=next(iter(d['entries'].values()))
    raw_path=Path(entry['raw_artifact']['path']);raw=json.loads(raw_path.read_text());raw['request_body']['diningMode']='DELIVERY'
    raw_path.write_text(json.dumps(raw));entry['raw_artifact']['sha256']=hashlib.sha256(raw_path.read_bytes()).hexdigest();cap.save_json(path,d)
    assert not state.harvest_metrics(path,target(),'pickup')['artifact_complete']
    args,_=run_capture(tmp_path,monkeypatch);spy=Mock(wraps=cap.capture_options);monkeypatch.setattr(cap,'capture_options',spy)
    uber.scrape(args);assert spy.call_count==1


def test_manifest_flag_alone_cannot_complete_corrupt_published_menu(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch);uber.scrape(args)
    (tmp_path/'pickup/menu.json').write_text('{}')
    assert not state.harvest_metrics(tmp_path/'pickup/ubereats-harvest-state.json',target(),'pickup')['artifact_complete']


def test_legacy_menu_import_cannot_rekey_receipts_into_a_changed_pricing_context(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch);uber.scrape(args)
    path=tmp_path/'pickup/menu.json';menu=json.loads(path.read_text());context=copy.deepcopy(menu['request_context'])
    context['request_body']['pricingRegion']='different-region'
    checkpoint=state.read_state(tmp_path/'new-state.json',target().ordering_url,'pickup')
    state.seed_from_menu(checkpoint,path,context,menu['menu']['sections'])
    assert checkpoint['entries']=={}
