"""Third-provider discovery integration with frozen inventory and saved evidence."""
import copy
import json
from unittest.mock import Mock

import pytest
import requests

import scrape_ubereats_menu as uber
import ubereats_capture as capture
import ubereats_harvest_state as checkpoints
from test_ubereats_capture import run_capture


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(uber.time,'sleep',lambda _:None)


def card(item='1',category='Main',**fields):
    return {'item_id':item,'name':'Item '+item,'section_name':category,'in_featured_carousel':False,**fields}


def frame(items,y=0,total=100,height=100):
    return {'items':items,'position':{'y':y,'height':height,'total':total,'count':len(items) if isinstance(items,list) else 0}}


class Page:
    def __init__(self,frames):
        self.frames=frames;self.index=0;self.scrolls=[];self.item_reads=self.position_reads=0
    def evaluate(self,tab,js):
        if js==uber.MODAL_STATE_JS:return None
        if js==uber.COOKIE_NOTICE_STATE_JS:return {'present':False}
        if js==uber.EXTRACT_RATINGS_JS:
            self.item_reads+=1;value=self.frames[self.index]['items']
        elif js==uber.SCROLL_STATE_JS:
            self.position_reads+=1;value=self.frames[self.index]['position']
        else:raise AssertionError(js)
        if isinstance(value,BaseException):raise value
        return copy.deepcopy(value)
    def scroll(self,tab,amount):
        self.scrolls.append(amount);self.index=min(self.index+1,len(self.frames)-1)


def test_virtual_windows_retain_unmounted_ids_with_equal_card_counts():
    page=Page([frame([card('1'),card('2')],0,300),frame([card('2'),card('3')],70,300),
               frame([card('3'),card('4')],140,300),frame([card('4')],200,300)])
    result=uber.scroll_until_stable(page,'tab')
    assert [c['item_id'] for c in result['items']]==['1','2','3','4']
    assert result['stop_reason']=='stable_bottom' and result['progress']['stop_reason']=='bottom_stable'
    assert page.scrolls==[70]*5


def test_wheel_stall_on_unlocked_menu_uses_one_key_then_reads_cards():
    first = frame([card()], 0, 260)
    first['position']['page_down_safe'] = True
    page = Page([first, first, frame([card(), card('2')], 90, 260), frame([card('2')], 160, 260)])
    def press(tab, key):
        assert (tab, key) == ('tab', 'PageDown')
        page.index += 1
    page.press = Mock(side_effect=press)
    result = uber.scroll_until_stable(page, 'tab')
    page.press.assert_called_once()
    trace = result['progress']['scroll_trace']
    assert [r['extraction']['scroll_input'] for r in trace] == [
        'none', 'wheel_down', 'page_down', 'wheel_down', 'wheel_down', 'wheel_down']
    assert len(page.scrolls) == 4 and trace[2]['new_items'] == 1


@pytest.mark.parametrize('safe', [None, False, True])
def test_persistent_stall_never_claims_coverage_or_exceeds_budget(safe):
    start = frame([card()], 0, 260)
    start['position']['page_down_safe'] = safe
    page = Page([start])
    page.press = Mock()
    with pytest.raises(RuntimeError, match='consuming input'):
        uber.scroll_until_stable(page, 'tab')
    assert page.press.call_count == int(safe is True)
    assert len(page.scrolls) + page.press.call_count == 3


def test_category_and_carousel_occurrences_are_preserved_and_sparse_ratings_merged():
    featured=card('1','Featured',in_featured_carousel=True,like_percent=90,like_review_count=10,is_popular=True)
    ordinary=card('1','Main',like_percent=80,like_review_count=20)
    other=card('1','Drinks',like_percent=70)
    sparse={**featured,'like_percent':None,'like_review_count':None,'is_popular':False}
    page=Page([frame([featured,ordinary]),frame([sparse,ordinary,other])])
    result=uber.scroll_until_stable(page,'tab')
    by_key={uber.card_discovery_key(c):c for c in result['items']}
    assert len(by_key)==3
    assert by_key[('1','Featured',True)]['like_percent']==90
    assert by_key[('1','Featured',True)]['is_popular'] is False
    assert by_key[('1','Featured',True)]['popular_seen'] is True
    assert by_key[('1','Main',False)]['like_review_count']==20


def test_late_rating_updates_reset_bottom_confirmation_and_preserve_zero():
    a=frame([card(like_percent=None)]);b=frame([card(like_percent=0)])
    snapshots=[]
    result=uber.scroll_until_stable(Page([a,b]),'tab',on_progress=lambda items,p:snapshots.append((items,p)))
    assert result['items'][0]['like_percent']==0
    assert result['progress']['scroll_trace'][1]['updated_items']==1
    assert result['progress']['scroll_trace'][1]['stable_bottom_frames']==0
    assert any(p['phase']=='observed' and items[0]['like_percent']==0 for items,p in snapshots)


def test_growing_document_cannot_reuse_earlier_bottom_confirmations():
    page=Page([frame([card()],n*50,100+n*50) for n in range(5)])
    result=uber.scroll_until_stable(page,'tab')
    assert all(r['stable_bottom_frames']==0 for r in result['progress']['scroll_trace'][:5])
    assert result['progress']['frames']==7


def test_final_allowed_window_is_saved_even_when_traversal_budget_is_exhausted():
    page=Page([frame([card('1')],0,1000),frame([card('2')],70,1000)]);snapshots=[]
    with pytest.raises(RuntimeError,match='scroll limit'):
        uber.scroll_until_stable(page,'tab',max_passes=1,on_progress=lambda items,p:snapshots.append((items,p)))
    items,progress=snapshots[-1]
    assert {i['item_id'] for i in items}=={'1','2'}
    assert progress['scrolls']==1 and progress['frames']==2 and progress['stop_reason']=='scroll_limit_reached'


@pytest.mark.parametrize('bad_items',[None,{},[{'item_id':''}]])
def test_malformed_extraction_is_bounded_without_scrolling(bad_items):
    page=Page([frame(bad_items)]);snapshots=[]
    with pytest.raises(RuntimeError,match='stable IDs'):
        uber.scroll_until_stable(page,'tab',on_progress=lambda items,p:snapshots.append((items,p)))
    assert page.item_reads==3 and not page.scrolls
    assert snapshots[-1][1]['stop_reason']=='item_extraction_invalid'


def test_observations_are_saved_before_malformed_viewport_reads():
    page=Page([frame([card()])]);page.frames[0]['position']=None;snapshots=[]
    with pytest.raises(RuntimeError,match='scroll position'):
        uber.scroll_until_stable(page,'tab',on_progress=lambda items,p:snapshots.append((items,p)))
    assert snapshots[0][0]==[card()] and snapshots[0][1]['phase']=='observed'
    assert page.position_reads==3 and not page.scrolls
    assert snapshots[-1][1]['stop_reason']=='scroll_state_invalid'


def test_legacy_frame_hook_and_summary_use_the_shared_traversal():
    page=Page([frame([card()])]);hook=Mock()
    result=uber.scroll_until_stable(page,'tab',on_frame=hook)
    assert result['y']==0 and result['height']==100 and result['total']==100 and result['count']==1
    assert result['scrolls']==2 and hook.call_count==result['progress']['frames']==3


@pytest.mark.parametrize('mode',['pickup','delivery'])
def test_incomplete_coverage_retains_saved_queue_menu_and_receipts(tmp_path,monkeypatch,mode):
    args,_=run_capture(tmp_path,monkeypatch,mode=mode);uber.scrape(args)
    state_path=tmp_path/mode/'ubereats-harvest-state.json'
    before=json.loads(state_path.read_bytes());accepted=(tmp_path/mode/'menu.json').read_bytes()
    args,_=run_capture(tmp_path,monkeypatch,mode=mode,missing=True);args.incremental_mean_per_section=100
    planner=Mock();monkeypatch.setattr(checkpoints,'select_batch',planner)
    details=Mock();monkeypatch.setattr(capture,'capture_options',details)
    with pytest.raises(RuntimeError,match='coverage'):uber.scrape(args)
    after=json.loads(state_path.read_bytes())
    for field in ('active_batch','entries','accepted_discovery','accepted_menu'):assert after[field]==before[field]
    assert (tmp_path/mode/'menu.json').read_bytes()==accepted
    notes=json.loads((tmp_path/'evidence'/mode/'notes.json').read_bytes())
    progress=checkpoints.read_artifact(notes['discovery_progress_artifact'])
    assert progress['complete'] is False and len(progress['items'])==1
    assert progress['traversal']['stop_reason']=='bottom_stable'
    assert not notes['dom_coverage']['complete']
    planner.assert_not_called();details.assert_not_called()


@pytest.mark.parametrize('failure',[requests.ConnectionError('browser lost'),KeyboardInterrupt()])
def test_failed_discovery_retains_observations_and_previous_accepted_state(tmp_path,monkeypatch,failure):
    args,_=run_capture(tmp_path,monkeypatch);uber.scrape(args)
    path=tmp_path/'pickup/ubereats-harvest-state.json';before=json.loads(path.read_bytes())
    accepted=(tmp_path/'pickup/menu.json').read_bytes()
    args,client=run_capture(tmp_path,monkeypatch);args.incremental_mean_per_section=100
    base=client.evaluate.side_effect;reads=[]
    def evaluate(tab,js):
        if js==uber.EXTRACT_RATINGS_JS:
            reads.append(1)
            if len(reads)==2:raise failure
        return base(tab,js)
    client.evaluate.side_effect=evaluate
    with pytest.raises(type(failure)):uber.scrape(args)
    after=json.loads(path.read_bytes())
    for field in ('active_batch','entries','accepted_discovery','accepted_menu'):assert after[field]==before[field]
    assert (tmp_path/'pickup/menu.json').read_bytes()==accepted
    notes=json.loads((tmp_path/'evidence/pickup/notes.json').read_bytes())
    progress=checkpoints.read_artifact(notes['discovery_progress_artifact'])
    assert len(progress['items'])==1 and progress['complete'] is False
    assert progress['traversal']['stop_reason']==('interrupted' if isinstance(failure,KeyboardInterrupt) else 'browser_error')
    client.close_tab.assert_called_once_with('tab')


def test_progress_write_failure_prevents_geometry_reads_scrolling_and_details(tmp_path,monkeypatch):
    args,client=run_capture(tmp_path,monkeypatch)
    save=capture.save_json
    def fail(path,data):
        if path.name=='discovery-progress.json':raise OSError('disk full')
        return save(path,data)
    monkeypatch.setattr(capture,'save_json',fail)
    details=Mock();monkeypatch.setattr(capture,'capture_options',details)
    with pytest.raises(OSError,match='disk full'):uber.scrape(args)
    assert not any(call.args[1]==uber.SCROLL_STATE_JS for call in client.evaluate.call_args_list)
    client.scroll.assert_not_called();details.assert_not_called()


def test_accepted_discovery_contains_shared_trace_with_provider_completion_proof(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch);uber.scrape(args)
    saved=json.loads((tmp_path/'pickup/ubereats-harvest-state.json').read_bytes())
    accepted=checkpoints.read_artifact(saved['accepted_discovery'])
    assert accepted['complete'] and accepted['dom_coverage']['complete']
    assert accepted['traversal']['progress']['stop_reason']=='bottom_stable'
    assert accepted['traversal']['progress']['observed_item_count']==2
    assert checkpoints.harvest_metrics(tmp_path/'pickup/ubereats-harvest-state.json',mode='pickup')['artifact_complete']
