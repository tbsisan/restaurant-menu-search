"""Third-provider queue integration with saved state and validated receipts."""
import copy
import json
from pathlib import Path
import random
from unittest.mock import Mock

import pytest

import scrape_ubereats_menu as uber
import ubereats_capture as capture
import ubereats_harvest_state as state
from test_ubereats_capture import run_capture, URL


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(capture.time, 'sleep', lambda _: None)


def items(*keys):
    return {key: {'section_uuid':'menu', 'subsection_uuid':'main'} for key in keys}


def test_version_one_checkpoint_resumes_without_rng_and_preserves_metadata(tmp_path):
    path=tmp_path/'state.json'
    original=state.read_state(path,URL,'pickup')
    original['active_batch']={'batch_id':'legacy-id','created_at':'previous-session',
                             'mean_per_section':1.5,'selected_keys':['done','retry'],
                             'deferred_keys':[],'extra_metadata':{'preserve':True}}
    capture.save_json(path,original)
    loaded=state.read_state(path,URL,'pickup')
    rng=Mock()
    active=state.select_batch(loaded,items('done','retry','new'),{'done'},.00001,rng)
    assert active==original['active_batch']
    assert state.progress(loaded,items('done','retry','new'),{'done'})['active_batch_pending']==1
    assert not rng.mock_calls
    assert json.loads(path.read_bytes())==original


def test_deferral_waits_for_pending_work_then_returned_item_is_eligible(tmp_path):
    saved=state.read_state(tmp_path/'state.json',URL,'delivery')
    saved['entries']={'retry':{'status':'failed'},'gone':{'status':'captured','legacy_receipt':True}}
    saved['active_batch']={'batch_id':'old-id','selected_keys':['gone','retry','done'],'deferred_keys':[]}
    receipts=copy.deepcopy(saved['entries'])
    rng=Mock()
    active=state.select_batch(saved,items('retry','done','fresh'),{'done'},100,rng)
    assert active['batch_id']=='old-id' and active['deferred_keys']==['gone']
    assert state.progress(saved,items('retry','done','fresh'),{'done'})['active_batch_pending']==1
    # Reappearing during the unfinished batch does not undo a committed deferral.
    assert state.select_batch(saved,items('gone','retry','done','fresh'),{'done'},100,rng) is active
    assert active['deferred_keys']==['gone'] and not rng.mock_calls
    fresh=state.select_batch(saved,items('gone','retry','done','fresh'),{'done','retry'},100,random.Random(4))
    assert fresh['batch_id']!='old-id' and set(fresh['selected_keys'])=={'gone','fresh'}
    assert saved['history'][0]['deferred_keys']==['gone']
    active['selected_keys'].append('changed later')
    assert saved['history'][0]['selected_keys']==['gone','retry','done']
    assert saved['entries']==receipts


def test_sampling_keeps_section_contexts_separate_and_excludes_valid_successes(tmp_path):
    class OnePerCategory(random.Random):
        def expovariate(self, rate):return 1
    visible=items('done','a','b','c','d')
    visible['c']['section_uuid']=visible['d']['section_uuid']='other-menu'
    saved=state.read_state(tmp_path/'state.json',URL,'pickup')
    active=state.select_batch(saved,visible,{'done','historical'},1.1,OnePerCategory(7))
    selected=set(active['selected_keys'])
    assert len(selected & {'a','b'})==1
    assert len(selected & {'c','d'})==1
    assert len(selected)==2


def test_partial_progress_does_not_defer_committed_work_or_count_old_receipts():
    saved={'active_batch':{'selected_keys':['a','b','c','d'],'deferred_keys':[]}}
    before=copy.deepcopy(saved)
    report=state.progress(saved,items('a'),{'b','historical'})
    assert report=={'successful':0,'visible_unique_items':1,'active_batch_items':4,
                    'active_batch_pending':3,'deferred_items':0,'options_complete':False}
    assert saved==before
    assert state.progress(saved,items('a'),{'a','historical'})['options_complete']


def test_history_is_bounded_and_existing_history_is_preserved(tmp_path):
    saved=state.read_state(tmp_path/'state.json',URL,'pickup')
    saved['history']=[{'batch_id':str(n)} for n in range(100)]
    saved['active_batch']={'batch_id':'retired','selected_keys':['done'],'deferred_keys':[]}
    state.select_batch(saved,items('done','fresh'),{'done'},100,random.Random(7))
    assert len(saved['history'])==100
    assert saved['history'][0]['batch_id']=='1'
    assert saved['history'][-1]['batch_id']=='retired'


def test_queue_is_durable_before_first_read_and_resumes_on_another_route(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch)
    args.incremental_mean_per_section=100
    path=tmp_path/'pickup/ubereats-harvest-state.json'
    def interrupt(*args):
        saved=json.loads(path.read_bytes())
        assert len(saved['active_batch']['selected_keys'])==2
        assert saved['entries']=={}
        assert saved['selection']['active_batch_pending']==2
        raise KeyboardInterrupt()
    monkeypatch.setattr(capture,'capture_options',interrupt)
    with pytest.raises(KeyboardInterrupt):uber.scrape(args)
    previous=json.loads(path.read_bytes())['active_batch']
    args,client=run_capture(tmp_path,monkeypatch)
    args.incremental_mean_per_section=.00001
    args.user='another-profile';client.proxy['host']='another-route.test'
    monkeypatch.setattr(state,'sample_categories',Mock(side_effect=AssertionError('Must resume committed batch')))
    spy=Mock(wraps=capture.capture_options);monkeypatch.setattr(capture,'capture_options',spy)
    uber.scrape(args)
    saved=json.loads(path.read_bytes())
    assert spy.call_count==2 and saved['complete']
    assert saved['active_batch']==previous


def test_partial_discovery_preserves_pending_queue_receipts_and_accepted_snapshot(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch,budget=1)
    args.incremental_mean_per_section=100
    uber.scrape(args)
    path=tmp_path/'pickup/ubereats-harvest-state.json'
    before=json.loads(path.read_bytes())
    assert before['selection']['active_batch_pending']==1
    args,_=run_capture(tmp_path,monkeypatch,missing=True)
    args.incremental_mean_per_section=1
    planner=Mock(side_effect=AssertionError('Partial discovery must not plan work'))
    monkeypatch.setattr(state,'select_batch',planner)
    with pytest.raises(RuntimeError,match='coverage'):uber.scrape(args)
    after=json.loads(path.read_bytes())
    for field in ('active_batch','entries','accepted_discovery','selection'):
        assert after[field]==before[field]
    planner.assert_not_called()


@pytest.mark.parametrize('damage',['bad_hash','failed_status'])
def test_only_invalidated_receipt_is_retried_in_existing_batch(tmp_path,monkeypatch,damage):
    args,_=run_capture(tmp_path,monkeypatch)
    uber.scrape(args)
    path=tmp_path/'pickup/ubereats-harvest-state.json'
    saved=json.loads(path.read_bytes());previous=copy.deepcopy(saved['active_batch'])
    key,entry=next(iter(saved['entries'].items()))
    if damage=='bad_hash':
        Path(entry['raw_artifact']['path']).write_text('damaged')
    else:
        entry['status']='failed'
        capture.save_json(path,saved)
    args,_=run_capture(tmp_path,monkeypatch)
    args.incremental_mean_per_section=.00001
    monkeypatch.setattr(state,'sample_categories',Mock(side_effect=AssertionError('Invalidated receipt remains pending')))
    spy=Mock(wraps=capture.capture_options);monkeypatch.setattr(capture,'capture_options',spy)
    uber.scrape(args)
    after=json.loads(path.read_bytes())
    assert spy.call_count==1 and after['complete']
    assert after['active_batch']==previous
    assert after['entries'][key]['status']=='captured'
