"""Continuity recovery on virtual windows, without contacting restaurant sites."""
import copy

import pytest

from menu_virtualized_discovery import discover, Observation, OverlapPolicy, Viewport


class Menu:
    def __init__(self, windows, *, total=240, y=0):
        self.windows=windows
        self.total=total
        self.y=y
        self.actions=[]
        self.waits=[]
        self.snapshots=[]

    def read(self):
        value=self.windows(self.y) if callable(self.windows) else self.windows[self.y]
        if isinstance(value,BaseException):raise value
        if isinstance(value,Observation):return copy.deepcopy(value)
        return Observation([{'id':str(i)} for i in value])

    def move(self,amount,direction='down'):
        self.actions.append((direction,amount,self.y))
        self.y=min(self.total-100,max(0,self.y+(amount if direction=='down' else -amount)))

    def run(self,**options):
        return discover(self.read,lambda:Viewport(self.y,100,self.total),self.move,lambda i:i['id'],
            **{'max_scrolls':20,'stable_bottom_frames':2,'stationary_frames':3,
               'scroll_back':lambda amount:self.move(amount,'up'),
               'settle':lambda:self.waits.append('normal'),
               'recovery_settle':lambda:self.waits.append('long'),
               'on_progress':lambda items,p:self.snapshots.append((items,p)),**options})


def windows(bridge=range(22,32)):
    return {0:range(15,28),70:range(28,37),40:bridge,10:range(22,32),140:range(36,45)}


def test_backtracking_bridges_disjoint_windows_and_restores_frontier_before_advancing():
    menu=Menu(windows())
    result=menu.run()
    assert result.progress['stop_reason']=='bottom_stable'
    assert {i['id'] for i in result.items}=={str(i) for i in range(15,45)}
    assert menu.actions[:4]==[('down',70,0),('up',30,70),('down',30,40),('down',70,70)]
    assert menu.waits[:4]==['normal','long','long','normal']
    assert len(result.progress['overlap_gaps'])==1
    gap=result.progress['overlap_gaps'][0]
    assert gap['status']=='resolved' and gap['resume_y']==70
    assert gap['backtracks'][0]['anchor_overlap_count']==6
    assert not result.progress['overlap_review_required']
    assert result.progress['scrolls']==result.progress['forward_scrolls']+result.progress['recovery_scrolls']


def test_second_backtrack_gets_another_longer_wait_and_retains_all_observations():
    menu=Menu(windows(bridge=range(28,37)))
    result=menu.run()
    assert menu.actions[:4]==[('down',70,0),('up',30,70),('up',30,40),('down',60,10)]
    assert menu.waits[:4]==['normal','long','long','long']
    assert result.progress['overlap_gaps'][0]['status']=='resolved'
    assert len(result.progress['overlap_gaps'][0]['backtracks'])==2
    assert len(result.items)==30


def test_failed_bridge_is_recorded_and_downward_traversal_continues():
    frames=windows(['intermediate-a']);frames[10]=['intermediate-b']
    menu=Menu(frames)
    result=menu.run()
    assert result.progress['stop_reason']=='bottom_stable'
    assert result.progress['overlap_review_required']
    assert len(result.progress['overlap_gaps'])==1
    gap=result.progress['overlap_gaps'][0]
    assert gap['status']=='unresolved' and gap['reason']=='no_overlap_bridge'
    assert gap['resume_y']==70
    assert menu.actions[4]==('down',70,70)
    assert {'intermediate-a','intermediate-b','44'}<={i['id'] for i in result.items}


def test_revisiting_anchor_alone_is_not_proof_of_a_bridge():
    result=Menu(windows(bridge=range(15,28))).run()
    gap=result.progress['overlap_gaps'][0]
    assert len(gap['backtracks'])==1 and gap['backtracks'][0]['anchor_overlap_count']==13
    assert gap['status']=='unresolved' and gap['reason']=='no_overlap_bridge'


def test_empty_forward_window_can_load_after_longer_recovery_wait():
    menu=Menu({});reads=[]
    def delayed(y):
        if y==70:
            reads.append(y)
            return [] if len(reads)==1 else range(28,37)
        return windows()[y]
    menu.windows=delayed
    result=menu.run()
    assert result.progress['overlap_gaps'][0]['forward_keys']==[]
    assert result.progress['overlap_gaps'][0]['status']=='resolved'
    assert len(result.items)==30


def test_offscreen_shared_card_does_not_establish_visible_overlap():
    def frame(y):
        ids=windows()[y]
        return Observation([{'id':'offscreen'}]+[{'id':str(i)} for i in ids],visible_keys=list(ids))
    result=Menu(frame).run()
    assert len(result.progress['overlap_gaps'])==1
    assert 'offscreen' not in result.progress['overlap_gaps'][0]['previous_keys']
    assert 'offscreen' in {i['id'] for i in result.items}


def test_stable_visible_ids_are_independent_of_occurrence_and_price_keys():
    menu=Menu(lambda y:Observation([{'id':'1','price':y}],visible_keys=['1']))
    result=discover(
        menu.read,lambda:Viewport(menu.y,100,240),menu.move,lambda i:(i['id'],i['price']),
        max_scrolls=4,stable_bottom_frames=2)
    assert not result.progress['overlap_gaps'] and len(result.items)==3


@pytest.mark.parametrize('budget',[1,2,3])
def test_recovery_respects_total_input_budget_and_saves_final_window(budget):
    menu=Menu(windows(bridge=range(28,37)))
    result=menu.run(max_scrolls=budget)
    assert result.progress['stop_reason']=='scroll_limit_reached'
    assert len(menu.actions)==budget
    assert result.progress['overlap_review_required']
    assert result.progress['overlap_gaps'][0]['reason']=='scroll_limit_reached'
    assert {str(i) for i in range(15,37)}<={i['id'] for i in result.items}


def test_nonmoving_backtracks_at_top_are_bounded_and_do_not_repeat_gap():
    reads=[]
    def frame(y):
        reads.append(y)
        return ['old'] if len(reads)==1 else ['new']
    menu=Menu(frame,total=100)
    result=menu.run()
    assert result.progress['stop_reason']=='bottom_stable'
    assert len(result.progress['overlap_gaps'])==1
    assert len(result.progress['overlap_gaps'][0]['backtracks'])==2
    assert result.progress['recovery_scrolls']==0
    assert menu.waits.count('long')==3 and len(reads)<10


@pytest.mark.parametrize('failure',[ConnectionError('browser lost'),KeyboardInterrupt()])
def test_interrupted_backtrack_preserves_items_and_unresolved_gap(failure):
    frames=windows();frames[40]=failure
    menu=Menu(frames)
    if isinstance(failure,KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):menu.run()
        items,progress=menu.snapshots[-1]
    else:
        result=menu.run(browser_errors=(ConnectionError,));items,progress=result.items,result.progress
        assert result.error is failure
    assert {str(i) for i in range(15,37)}=={i['id'] for i in items}
    assert progress['overlap_review_required']
    assert progress['overlap_gaps'][0]['status']=='unresolved'
    assert progress['stop_reason']==('interrupted' if isinstance(failure,KeyboardInterrupt) else 'browser_error')
    assert len(menu.actions)==2


def test_checkpoint_failure_before_upward_input_stops_recovery():
    menu=Menu(windows())
    def checkpoint(items,p):
        if p['overlap_gaps']:raise OSError('disk full')
    with pytest.raises(OSError,match='disk full'):menu.run(on_progress=checkpoint)
    assert menu.actions==[('down',70,0)]


@pytest.mark.parametrize('fraction,attempts',[(0,2),(1,2),(float('nan'),2),(.3,0),(.3,True)])
def test_invalid_recovery_policy_is_rejected(fraction,attempts):
    with pytest.raises(ValueError):OverlapPolicy(fraction,attempts)


def test_recovery_requires_explicit_longer_settling_policy_before_input():
    menu=Menu(windows())
    with pytest.raises(ValueError,match='longer settling'):menu.run(recovery_settle=None)
    assert not menu.actions


def test_missing_recovery_adapter_still_records_review_warning():
    menu=Menu(windows())
    result=menu.run(scroll_back=None)
    assert result.progress['stop_reason']=='bottom_stable'
    assert result.progress['overlap_review_required']
    assert result.progress['overlap_gaps'][0]['reason']=='recovery_unavailable'
