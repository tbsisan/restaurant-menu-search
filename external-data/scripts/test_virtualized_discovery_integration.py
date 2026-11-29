"""Provider evidence, category semantics and failure boundaries of shared discovery."""
import copy
import json
from unittest.mock import Mock

import pytest
import requests

from test_doordash_harvest import spike as dd, ScriptedDiscoveryClient
from test_grubhub_menu import gh, run_fake
from test_capture_control_integration import gh_run
import grubhub_harvest_batch as batches


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(dd.time,'sleep',lambda _:None)


def test_doordash_late_membership_and_ratings_are_checkpointed_without_new_ids():
    class Client(ScriptedDiscoveryClient):
        def evaluate(self,tab,js,timeout=60):
            if js==dd.COLLECT_STEP_JS:
                return {'items':[{'item_id':'1','name':'Taco','card_price':'$5',
                    'section':'Main' if self.scrolls else 'Most Ordered',
                    'sections':['Main' if self.scrolls else 'Most Ordered'],
                    'like_percent':90 if self.scrolls else None,'like_review_count':10 if self.scrolls else None}],
                    'eligible_cards_in_view':1,'selector_counts':{}}
            return super().evaluate(tab,js,timeout)
    saved=[];client=Client(cards=1)
    items,discovery=dd.collect_items(client,'tab',checkpoint_callback=lambda value:saved.append(copy.deepcopy(value)))
    assert discovery['status']=='complete'
    assert items[0]['section']=='Most Ordered' and items[0]['sections']==['Most Ordered','Main']
    assert items[0]['like_percent']==90 and items[0]['like_review_count']==10
    assert any(row[0].get('sections')==['Most Ordered','Main'] for row in saved)
    assert discovery['scroll_trace'][1]['updated_items']==1
    assert discovery['scroll_trace'][1]['stable_bottom_frames']==0


def test_doordash_navigation_change_cannot_combine_two_restaurants():
    class Client(ScriptedDiscoveryClient):
        def evaluate(self,tab,js,timeout=60):
            if js==dd.COLLECT_STEP_JS and self.scrolls:return {'error':'collection_state_url_mismatch'}
            return super().evaluate(tab,js,timeout)
    client=Client(cards=2)
    items,discovery=dd.collect_items(client,'tab')
    assert len(items)==2 and len(client.scrolls)==1
    assert discovery['status']=='incomplete' and discovery['stop_reason']=='collection_state_url_mismatch'


def test_doordash_final_problem_signal_blocks_completion_even_after_collecting_items():
    class Client(ScriptedDiscoveryClient):
        page_reads=0
        def evaluate(self,tab,js,timeout=60):
            value=super().evaluate(tab,js,timeout)
            if js==dd.DISCOVERY_PAGE_STATE_JS:
                self.page_reads+=1
                if self.page_reads>1:value['problem_signals']=['verify you are human']
            return value
    items,discovery=dd.collect_items(Client(cards=2),'tab')
    assert items and discovery['status']=='incomplete' and discovery['stop_reason']=='page_problem_signaled'


def test_doordash_malformed_frame_is_retried_without_scrolling_or_certifying_empty_menu():
    client=ScriptedDiscoveryClient(cards=2,invalid_collection_steps=100)
    items,discovery=dd.collect_items(client,'tab')
    assert not items and not client.scrolls
    assert discovery['status']=='incomplete' and discovery['stop_reason']=='collection_step_invalid'
    assert discovery['transient_evaluation_retries']['collection_step']==3


def test_doordash_discovery_merge_keeps_zero_ratings_and_first_useful_price():
    merged=dd.merge_discovery_item({'item_id':'1','name':'Taco','card_price':'$5','like_percent':0,'sections':['Main']},
                                  {'item_id':'1','name':'Changed','card_price':'$6','like_percent':90,'sections':['Drinks']})
    assert merged['card_price']=='$5' and merged['like_percent']==0 and merged['name']=='Taco'
    assert merged['sections']==['Main','Drinks']


def test_partial_standalone_grubhub_discovery_retains_accepted_menu(tmp_path,monkeypatch):
    run_fake(tmp_path,monkeypatch)
    menu=tmp_path/'external-data/menu-scraping/test/menus/grubhub-menu-test.json';accepted=menu.read_bytes()
    run_fake(tmp_path,monkeypatch,max_scrolls=3)
    assert menu.read_bytes()==accepted
    candidate=next(menu.parent.glob('raw/grubhub-candidate-*-menu.json'))
    notes=json.loads(candidate.read_bytes())['extraction_notes']
    assert not notes['menu_complete'] and notes['traversal']['stop_reason']=='scroll_limit_reached'


@pytest.mark.parametrize('failure',[requests.ConnectionError('gone'),KeyboardInterrupt()])
def test_grubhub_discovery_failure_saves_observations_without_changing_queue(tmp_path,monkeypatch,failure):
    args,client,raw=gh_run(tmp_path,monkeypatch,batch=True)
    raw.mkdir(parents=True)
    path=raw/'grubhub-harvest-state.json'
    previous=batches.read_batch(path,args.url,'pickup')
    previous['active_batch']={'batch_id':'committed','selected':[{'key':'old','item':{'id':'old'}}],'deferred_keys':[]}
    batches.atomic_json(path,previous)
    base=client.evaluate.side_effect;reads=[]
    def evaluate(tab,js):
        if js==gh.EXTRACT_JS:
            reads.append(1)
            if len(reads)==2:raise failure
        return base(tab,js)
    client.evaluate.side_effect=evaluate
    with pytest.raises(type(failure)):gh.scrape(args)
    progress=json.loads((raw/'grubhub-discovery-progress.json').read_bytes())
    assert len(progress['items'])==2 and progress['complete'] is False
    assert progress['traversal']['stop_reason']==('interrupted' if isinstance(failure,KeyboardInterrupt) else 'browser_error')
    updated=json.loads(path.read_bytes())
    assert updated['active_batch']==previous['active_batch']
    assert updated['history']==previous['history']
    assert updated['last_run']['status']==progress['traversal']['stop_reason']
    assert updated['last_run']['option_items_attempted']==0
    assert updated['latest_discovery']['complete'] is False
    client.close_tab.assert_called_once_with('tab')


def test_grubhub_progress_write_failure_prevents_scroll_and_detail_capture(tmp_path,monkeypatch):
    args,client,_=gh_run(tmp_path,monkeypatch,batch=False)
    write=gh.atomic_json
    def fail(path,data):
        if path.name=='grubhub-discovery-progress.json':raise OSError('disk full')
        return write(path,data)
    monkeypatch.setattr(gh,'atomic_json',fail)
    capture=Mock();monkeypatch.setattr(gh,'capture_options',capture)
    with pytest.raises(OSError,match='disk full'):gh.scrape(args)
    client.scroll.assert_not_called();capture.assert_not_called()


def test_grubhub_malformed_frames_cannot_look_like_an_empty_complete_menu(tmp_path,monkeypatch):
    args,client,raw=gh_run(tmp_path,monkeypatch,batch=True)
    base=client.evaluate.side_effect
    client.evaluate.side_effect=lambda tab,js:None if js==gh.EXTRACT_JS else base(tab,js)
    gh.scrape(args)
    saved=json.loads((raw/'grubhub-discovery-progress.json').read_bytes())
    assert saved['traversal']['stop_reason']=='item_extraction_invalid' and not saved['items']
    state=json.loads((raw/'grubhub-harvest-state.json').read_bytes())
    assert not state['complete'] and state['active_batch'] is None
