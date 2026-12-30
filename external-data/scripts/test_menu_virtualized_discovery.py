"""Shared traversal contracts with changing virtual windows and page geometry."""
import copy
from unittest.mock import Mock

import pytest

from menu_virtualized_discovery import discover, Observation, Viewport, StopDiscovery


def row(ids=(),y=0,total=100,height=100):
    return {'items':[{'id':str(key)} for key in ids],'position':Viewport(y,height,total)}


class Page:
    def __init__(self,frames):
        self.frames=frames;self.index=0;self.scrolls=[];self.reads=0;self.position_reads=0
    def items(self):
        self.reads+=1
        value=self.frames[self.index]['items']
        if isinstance(value,BaseException):raise value
        return Observation(copy.deepcopy(value))
    def position(self):
        self.position_reads+=1
        value=self.frames[self.index]['position']
        if isinstance(value,BaseException):raise value
        return value
    def scroll(self,amount):
        self.scrolls.append(amount)
        self.index=min(self.index+1,len(self.frames)-1)
    def run(self,**kwargs):
        options={'max_scrolls':20,'stable_bottom_frames':2,'stationary_frames':3,**kwargs}
        return discover(self.items,self.position,self.scroll,lambda item:item.get('id'),**options)


def test_virtual_windows_accumulate_ids_instead_of_stopping_on_equal_card_counts():
    page=Page([row(['a','b'],0,300),row(['b','c'],70,300),row(['c','d'],140,300),row(['d'],200,300)])
    result=page.run()
    assert [item['id'] for item in result.items]==list('abcd')
    assert result.progress['stop_reason']=='bottom_stable'
    assert result.progress['scrolls']==5 and page.scrolls==[70]*5


def test_mid_menu_flatline_is_allowed_while_the_viewport_keeps_moving():
    frames=[row(['first'],n*70,450) for n in range(5)]+[row(['late'],350,450)]
    result=Page(frames).run()
    assert {item['id'] for item in result.items}=={'first','late'}
    assert result.progress['stop_reason']=='bottom_stable'


def test_mid_menu_item_stalls_do_not_count_as_stable_bottom_observations():
    page=Page([row(['a'],n*70,380) for n in range(5)])
    result=page.run()
    trace=result.progress['scroll_trace']
    first_bottom=next(n for n,r in enumerate(trace) if r['at_bottom'])
    assert trace[first_bottom]['stalled_frames']>=3
    assert trace[first_bottom]['stable_bottom_frames']==0
    assert len(trace)>=first_bottom+3


def test_wheel_consumed_by_an_overlay_is_an_incomplete_stationary_stop():
    page=Page([row(['a'],0,1000)])
    result=page.run()
    assert result.progress['stop_reason']=='scroll_stalled'
    assert len(page.scrolls)==3 and result.items==[{'id':'a'}]


def test_bottom_following_a_growing_document_does_not_finish_early():
    frames=[row(['a'],n*50,100+n*50) for n in range(6)]
    result=Page(frames).run()
    trace=result.progress['scroll_trace']
    assert all(r['stable_bottom_frames']==0 for r in trace[:6])
    assert result.progress['stop_reason']=='bottom_stable' and len(trace)==8


def test_resized_viewport_resets_bottom_confirmation():
    page=Page([row(['a']),row(['a']),row(['a'],height=120,total=120)])
    result=page.run()
    assert result.progress['scroll_trace'][2]['stable_bottom_frames']==0
    assert result.progress['frames']==5


def test_updated_fields_reset_stalls_and_are_published_even_with_unchanged_ids():
    first=row(['a']);first['items'][0]['price']='$5'
    changed=row(['a']);changed['items'][0]['price']='$6'
    snapshots=[]
    result=Page([first,first,changed]).run(on_progress=lambda items,p:snapshots.append((items,p)))
    assert result.items==[{'id':'a','price':'$6'}]
    assert result.progress['scroll_trace'][2]['updated_items']==1
    assert result.progress['scroll_trace'][2]['stable_bottom_frames']==0
    assert any(p['phase']=='observed' and items[0]['price']=='$6' for items,p in snapshots)


@pytest.mark.parametrize('budget',[0,1,2])
def test_final_window_is_read_after_the_last_allowed_wheel_action(budget):
    page=Page([row([n],n*70,1000) for n in range(4)])
    result=page.run(max_scrolls=budget)
    assert result.progress['stop_reason']=='scroll_limit_reached'
    assert page.reads==budget+1 and len(page.scrolls)==budget
    assert result.items[-1]['id']==str(budget)


def test_new_observations_are_saved_before_a_browser_loss_in_geometry_read():
    frame=row(['saved']);frame['position']=ConnectionError('gone')
    page=Page([frame]);snapshots=[]
    result=page.run(browser_errors=(ConnectionError,),on_progress=lambda items,p:snapshots.append((items,p)))
    assert result.items==[{'id':'saved'}] and isinstance(result.error,ConnectionError)
    assert result.progress['stop_reason']=='browser_error'
    assert snapshots[0][1]['phase']=='observed' and snapshots[0][0]==result.items
    assert snapshots[-1][1]['phase']=='finished' and not page.scrolls


def test_navigation_abort_keeps_previous_source_observations_and_does_not_move():
    frame=row([]);frame['items']=StopDiscovery('collection_url_changed')
    page=Page([row(['old'],0,1000),frame])
    result=page.run()
    assert result.items==[{'id':'old'}]
    assert result.progress['stop_reason']=='collection_url_changed' and len(page.scrolls)==1


def test_interrupt_during_scroll_publishes_partial_progress_and_propagates():
    page=Page([row(['saved'],0,1000)]);snapshots=[]
    def interrupt(amount):raise KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        discover(page.items,page.position,interrupt,lambda item:item['id'],
                 on_progress=lambda items,p:snapshots.append((items,p)))
    assert snapshots[-1][0]==[{'id':'saved'}]
    assert snapshots[-1][1]['stop_reason']=='interrupted'


def test_failed_checkpoint_prevents_any_further_read_or_input():
    page=Page([row(['saved'],0,1000)]);checkpoint=Mock(side_effect=OSError('disk full'))
    with pytest.raises(OSError,match='disk full'):page.run(on_progress=checkpoint)
    assert page.position_reads==0 and page.scrolls==[] and checkpoint.call_count==1


def test_snapshots_and_detail_hooks_cannot_mutate_the_accumulated_records():
    page=Page([row(['a'])]);snapshots=[]
    def snapshot(items,progress):
        snapshots.append(progress);items.clear();progress['scroll_trace'].clear()
    def details(items):items[0]['id']='mutated'
    result=page.run(on_progress=snapshot,on_items=details)
    assert result.items==[{'id':'a'}] and len(result.progress['scroll_trace'])==3
    assert all(p['scroll_trace']==[] for p in snapshots)


def test_provider_merge_can_preserve_memberships_without_duplicating_an_item():
    a=row(['a']);a['items'][0]['categories']=['Featured']
    b=row(['a']);b['items'][0]['categories']=['Main']
    def merge(previous,current):
        return {**previous,'categories':list(dict.fromkeys(previous['categories']+current['categories']))}
    result=Page([a,b]).run(merge=merge)
    assert result.items==[{'id':'a','categories':['Featured','Main']}]
    assert result.progress['scroll_trace'][1]['updated_items']==1


def test_invalid_frame_is_atomic_and_cannot_erase_valid_earlier_observations():
    bad=row([]);bad['items']=[{'id':'new'},{'id':None}]
    page=Page([row(['saved'],0,1000),bad])
    result=page.run()
    assert result.items==[{'id':'saved'}] and result.progress['stop_reason']=='item_key_invalid'


def test_empty_bottom_is_only_a_traversal_stop_not_a_menu_completeness_claim():
    result=Page([row([])]).run()
    assert result.progress['stop_reason']=='bottom_stable' and result.items==[]
    assert 'complete' not in result.progress


def test_empty_first_screen_gives_late_cards_a_read_without_scrolling_past_them():
    page = Page([row([], 0, 260), row([], 50, 260)])
    blockers = Mock()
    def settle():
        if page.reads == 2:
            page.frames[1] = row(['late'], 50, 260)
    result = page.run(max_scrolls=1, settle=settle, before_read=blockers)
    assert page.scrolls == [50] and page.reads == blockers.call_count == 3
    assert result.items == [{'id': 'late'}]
    assert result.progress['stop_reason'] == 'scroll_limit_reached'
    assert result.progress['scroll_trace'][-1]['motion'] == 'initial_nudge'


def test_initial_nudge_respects_caps_and_never_repeats_while_empty():
    page = Page([row([], 0, 480), row([], 50, 480), row([], 120, 480)])
    settle = Mock()
    result = page.run(max_scrolls=2, settle=settle)
    assert page.scrolls == [50, 70] and settle.call_count == 3
    assert result.progress['forward_scrolls'] == 2
    for limits, expected in [({'max_scrolls': 0}, []), ({'scroll_fraction': .3}, [30]),
                             ({'max_scroll_pixels': 20}, [20])]:
        page = Page([row([], 0, 480)])
        page.run(**{'max_scrolls': 1, **limits})
        assert page.scrolls == expected


def test_pixel_cap_never_overrides_overlap_for_short_viewports():
    small=Page([row(['a'],0,1000)]);small.run(max_scrolls=1,max_scroll_pixels=700)
    large=Page([row(['a'],0,10000,height=2000)]);large.run(max_scrolls=1,max_scroll_pixels=700)
    assert small.scrolls==[70] and large.scrolls==[700]


@pytest.mark.parametrize('options',[{'max_scrolls':-1},{'max_scrolls':True},{'stable_bottom_frames':0},
    {'stationary_frames':0},{'scroll_fraction':1},{'scroll_fraction':float('nan')},
    {'bottom_tolerance':-1},{'max_scroll_pixels':0}])
def test_invalid_configuration_stops_before_reading_the_browser(options):
    read=Mock()
    with pytest.raises(ValueError):discover(read,Mock(),Mock(),Mock(),**options)
    read.assert_not_called()


@pytest.mark.parametrize('values',[(0,0,100),(float('nan'),100,100),(0,100,float('inf')),(True,100,100),(-1,100,100)])
def test_invalid_viewport_values_are_rejected(values):
    with pytest.raises(ValueError):Viewport(*values)


def test_scroll_reload_discards_old_windows_and_keeps_the_action_budget():
    page = Page([row(['old'], 0, 25230, 634)])
    snapshots = []

    def reload():
        assert snapshots[-1][1]['phase'] == 'reloading'
        page.frames = [row(['fresh'])]
        return True

    result = page.run(reload_on_stall=reload, max_scrolls=5,
                      on_progress=lambda items, state: snapshots.append((items, state)))
    assert result.items == [{'id': 'fresh'}]
    assert result.progress['stop_reason'] == 'bottom_stable'
    assert result.progress['frames'] == len(result.progress['scroll_trace']) == 3
    assert result.progress['scrolls'] == len(page.scrolls) == 5
    assert result.progress['scroll_reload']['outcome'] == 'bottom_reached'
    assert result.progress['scroll_reload']['scrolls'] == 3
    assert result.progress['scroll_reload']['scroll_height'] == 25230
    assert not result.progress['overlap_gaps']
    assert sum(p['phase'] == 'finished' for _, p in snapshots) == 1


@pytest.mark.parametrize('cap,allow,expected,actions', [
    (3, True, 'scroll_stalled', 3), (4, True, 'scroll_limit_reached', 4),
    (10, True, 'scroll_stalled', 6), (10, False, 'scroll_stalled', 3),
])
def test_stationary_reload_at_most_once(cap, allow, expected, actions):
    page = Page([row(['a'], 0, 1000)])
    reload = Mock(return_value=allow)
    result = page.run(max_scrolls=cap, reload_on_stall=reload)
    assert result.progress['stop_reason'] == expected
    assert result.progress['scrolls'] == len(page.scrolls) == actions
    assert reload.call_count == int(cap > 3)


def test_ordinary_lazy_render_and_early_budget_never_reload():
    reload = Mock()
    moving = Page([row(['a'], 70*n, 380) for n in range(5)])
    assert moving.run(reload_on_stall=reload).progress['stop_reason'] == 'bottom_stable'
    stalled = Page([row(['a'], 0, 1000)])
    stalled.run(reload_on_stall=reload, scroll_limit_reached=lambda frame: frame['scrolls'] == 3)
    reload.assert_not_called()
