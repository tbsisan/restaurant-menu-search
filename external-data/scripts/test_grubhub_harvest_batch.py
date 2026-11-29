import json
import random

import pytest

from grubhub_options import capture_key
import grubhub_harvest_batch as batch

URL='https://www.grubhub.com/restaurant/test/1'
ITEMS=[{'id':str(i),'name':f'Item {i}','price':'$5','category_id':'main','category_name':'Main'} for i in range(3)]


def success():return {'status':'captured','option_tree_complete':True,'scope':'all_returned_configurations'}


def test_interrupted_queue_is_reused_despite_new_budget_and_session(tmp_path):
    path=tmp_path/'batch.json';state=batch.read_batch(path,URL,'delivery')
    active=batch.select_batch(state,URL,ITEMS,{},100,random.Random(4))
    original=json.loads(json.dumps(active));batch.atomic_json(path,state)
    entries={active['selected'][0]['key']:success()}
    restored=batch.read_batch(path,URL,'delivery')
    resumed=batch.select_batch(restored,URL,ITEMS,entries,.00001,random.Random(99))
    assert resumed['batch_id']==original['batch_id']
    assert resumed['selected']==original['selected']
    assert batch.progress(restored,URL,ITEMS,entries)['active_batch_pending']==2


def test_completed_batch_is_archived_and_featured_copies_do_not_duplicate_items(tmp_path):
    state=batch.read_batch(tmp_path/'state',URL,'delivery')
    featured={**ITEMS[0],'category_id':'popularItems','category_name':'Best Sellers'}
    active=batch.select_batch(state,URL,[featured]+ITEMS,{},100,random.Random(4))
    assert len(active['selected'])==3
    assert all(x['item']['category_id']=='main' for x in active['selected'])
    entries={x['key']:success() for x in active['selected']}
    new=batch.select_batch(state,URL,ITEMS,entries,1,random.Random(5))
    assert new['selected']==[]
    assert state['history'][0]['batch_id']==active['batch_id']
    assert batch.progress(state,URL,ITEMS,entries)['options_complete']


def test_changed_or_absent_items_are_deferred_without_erasing_old_results(tmp_path):
    state=batch.read_batch(tmp_path/'state',URL,'delivery')
    old=batch.select_batch(state,URL,ITEMS,{},100,random.Random(4))
    entries={capture_key(URL,ITEMS[0]):success()}
    new_items=[{**ITEMS[1],'price':'$6'},ITEMS[2]]
    resumed=batch.select_batch(state,URL,new_items,entries,.0001,random.Random(5))
    assert resumed['batch_id']==old['batch_id']
    assert capture_key(URL,ITEMS[1]) in resumed['deferred_keys']
    assert capture_key(URL,ITEMS[0]) in entries
    assert batch.progress(state,URL,new_items,entries)['active_batch_pending']==1


def test_partial_discovery_does_not_replace_last_accepted_snapshot(tmp_path):
    state=batch.read_batch(tmp_path/'batch',URL,'delivery')
    good=batch.record_discovery(state,tmp_path,ITEMS,['Main'],True)
    candidate=batch.record_discovery(state,tmp_path,[],['Main'],False)
    assert state['accepted_discovery']==good
    assert state['latest_discovery']==candidate
    assert good['path']!=candidate['path']


def test_source_and_mode_mismatch_are_rejected(tmp_path):
    path=tmp_path/'batch';batch.atomic_json(path,batch.read_batch(path,URL,'delivery'))
    with pytest.raises(ValueError):batch.read_batch(path,URL,'pickup')
    with pytest.raises(ValueError):batch.read_batch(path,URL+'/other','delivery')
