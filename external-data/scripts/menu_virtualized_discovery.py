"""Bounded static and virtualized discovery; providers own extraction/completeness.

New observations are published before any further browser read or action.
An unchanged item count alone is never evidence that traversal is finished.
"""
import copy
from dataclasses import dataclass, field
import math
import time


class StopDiscovery(RuntimeError):
    """An adapter's explicit, incomplete traversal stop reason."""
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Viewport:
    y: float
    height: float
    total: float

    def __post_init__(self):
        if (any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v)
                for v in (self.y, self.height, self.total)) or self.y < 0 or self.height <= 0 or self.total < 0):
            raise ValueError('Invalid discovery viewport')


@dataclass(frozen=True)
class Observation:
    items: list[dict]
    info: dict = field(default_factory=dict)
    # Providers can distinguish visible stable IDs from accumulated occurrence
    # keys and offscreen DOM/overscan records. None falls back to item keys.
    visible_keys: list | tuple | set | frozenset | None = None


@dataclass(frozen=True)
class OverlapPolicy:
    backtrack_fraction: float = .3
    max_backtracks: int = 2
    allow_connected_overshoot: bool = False

    def __post_init__(self):
        if (isinstance(self.backtrack_fraction,bool) or not isinstance(self.backtrack_fraction,(int,float)) or
                not math.isfinite(self.backtrack_fraction) or not 0 < self.backtrack_fraction < 1 or
                type(self.max_backtracks) is not int or self.max_backtracks < 1):
            raise ValueError('Invalid overlap recovery policy')


@dataclass(frozen=True)
class DiscoveryResult:
    items: list[dict]
    progress: dict
    error: Exception | None = None


def _accumulate(accumulated, observation, key, merge):
    """Validate an entire observation before publishing any of its changes."""
    if (not isinstance(observation, Observation) or not isinstance(observation.items, list) or
            not isinstance(observation.info, dict) or any(not isinstance(item, dict) for item in observation.items)):
        raise StopDiscovery('item_extraction_invalid')
    updated = dict(accumulated)
    observed_keys = set()
    for item in observation.items:
        item_key = key(item)
        try:
            if item_key is None:
                raise TypeError('missing item key')
            hash(item_key)
        except TypeError as error:
            raise StopDiscovery('item_key_invalid') from error
        observed_keys.add(item_key)
        item = copy.deepcopy(item)
        if item_key in updated and merge:
            item = merge(copy.deepcopy(updated[item_key]), item)
        if not isinstance(item, dict):
            raise StopDiscovery('item_merge_invalid')
        updated[item_key] = item
    try:
        if observation.visible_keys is not None and not isinstance(observation.visible_keys, (list, tuple, set, frozenset)):
            raise TypeError('invalid visible item IDs')
        visible = set(observation.visible_keys) if observation.visible_keys is not None else observed_keys
        if None in visible:
            raise TypeError('missing visible item ID')
    except TypeError as error:
        raise StopDiscovery('visible_item_keys_invalid') from error
    new = len(updated) - len(accumulated)
    changed = sum(value != accumulated[k] for k, value in updated.items() if k in accumulated)
    return updated, visible, new, changed


def discover_static(read_items, key, *, max_observations=61, stable_frames=2,
                    min_observations=3, timeout_s=15, ready=None, merge=None,
                    before_read=None, on_progress=None, settle=None, browser_errors=(), clock=None):
    """Accumulate mounted snapshots without viewport reads or scrolling.

    Stability compares the current full observation, including removals and
    provider info, rather than its historical union. Providers own the optional
    readiness gate and final completeness check. Snapshots are durable before
    another read/wait; failed publication and interrupts propagate.
    A supplied monotonic clock can exclude time spent waiting for the page.
    """
    if (any(type(value) is not int or value < 1 for value in
            (max_observations, stable_frames, min_observations)) or
            min_observations > max_observations or isinstance(timeout_s, bool) or
            not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s) or timeout_s <= 0):
        raise ValueError('Invalid static discovery budgets')
    accumulated = {}
    previous = None
    trace = []
    state = {'phase': 'starting', 'stop_reason': None, 'frames': 0,
             'observed_item_count': 0, 'current_item_count': 0, 'stable_frames': 0, 'ready': False}
    publishing = False
    clock = time.monotonic if clock is None else clock
    started = clock()

    def publish(phase):
        nonlocal publishing
        state['phase'] = phase
        if on_progress:
            publishing = True
            on_progress(copy.deepcopy(list(accumulated.values())),
                        copy.deepcopy({**state, 'observation_trace': trace}))
            publishing = False

    def finish(reason, error=None):
        state['stop_reason'] = reason
        publish('finished')
        return DiscoveryResult(copy.deepcopy(list(accumulated.values())),
                               copy.deepcopy({**state, 'observation_trace': trace}), error)

    try:
        while True:
            if before_read:
                before_read()
            observation = read_items()
            accumulated, _, new, changed = _accumulate(accumulated, observation, key, merge)
            accepted = ready(observation) if ready else True
            if type(accepted) is not bool:
                raise StopDiscovery('readiness_invalid')
            current = copy.deepcopy((observation.items, observation.info))
            state.update(frames=state['frames']+1, observed_item_count=len(accumulated),
                         current_item_count=len(observation.items), ready=accepted,
                         stable_frames=state['stable_frames']+1 if current == previous else 0)
            previous = current
            if new or changed:
                publish('observed')
            trace.append({'frame': state['frames'], 'current_item_count': len(observation.items),
                          'observed_item_count': len(accumulated), 'new_items': new, 'updated_items': changed,
                          'stable_frames': state['stable_frames'], 'ready': accepted,
                          'extraction': copy.deepcopy(observation.info)})
            publish('frame')
            if clock() - started >= timeout_s:
                return finish('time_limit_reached')
            if accepted and state['frames'] >= min_observations and state['stable_frames'] >= stable_frames:
                return finish('inventory_stable')
            if state['frames'] >= max_observations:
                return finish('observation_limit_reached')
            if settle:
                settle()
    except StopDiscovery as error:
        if publishing:
            raise
        return finish(error.reason)
    except browser_errors as error:
        if publishing:
            raise
        return finish('browser_error', error)
    except BaseException as error:
        if not publishing:
            finish('interrupted' if isinstance(error, KeyboardInterrupt) else 'error')
        raise


def discover(read_items, read_viewport, scroll, key, *, max_scrolls=60,
             stable_bottom_frames=3, stationary_frames=4, scroll_fraction=.7,
             max_scroll_pixels=None, bottom_tolerance=8, geometry_tolerance=1,
             merge=None, before_read=None, on_items=None, on_progress=None,
             settle=None, browser_errors=(), scroll_back=None, recovery_settle=None,
             overlap_policy=OverlapPolicy(), scroll_limit_reached=None, reload_on_stall=None):
    """Accumulate all mounted windows and return a reason, not a completeness claim.

    The budget counts wheel actions; a final read always follows the last
    allowed action. If the first window is empty, start with a short wheel
    movement and give late cards one extra read before advancing again.
    An optional provider predicate can end the scroll budget
    early based on the latest frame, after bottom and stall checks. It cannot
    extend max_scrolls. Bottom confirmation requires consecutive bottom reads with
    unchanged geometry and no new/updated items. Stationary mid-list failure
    is separate from ordinary item stalls while the document keeps moving.
    Checkpoint errors and interrupts propagate; selected browser errors return
    an incomplete result with all observations retained. Disjoint visible
    windows trigger bounded backtracks followed by restoration of the saved
    forward position. Recovery uses the same wheel budget, resets bottom/stall
    confirmations, and requires a separate longer settling callback. A recovery
    clamped at the top can add bounded read-only waits without wheel input.
    Unresolved gaps are review warnings; provider completeness gates still own
    acceptance. An optional provider callback may reload and reverify once
    after a stationary stop. Its replacement pass starts with empty evidence
    and spends only the remaining scroll budget.
    """
    if (type(max_scrolls) is not int or max_scrolls < 0 or
            any(type(v) is not int or v < 1 for v in (stable_bottom_frames, stationary_frames))):
        raise ValueError('Invalid discovery budgets')
    if (not isinstance(scroll_fraction, (int,float)) or isinstance(scroll_fraction,bool) or
            not math.isfinite(scroll_fraction) or not 0 < scroll_fraction < 1):
        raise ValueError('Discovery scrolling must overlap viewports')
    for value in (bottom_tolerance, geometry_tolerance):
        if not isinstance(value,(int,float)) or isinstance(value,bool) or not math.isfinite(value) or value < 0:
            raise ValueError('Invalid discovery tolerance')
    if max_scroll_pixels is not None and (type(max_scroll_pixels) is not int or max_scroll_pixels < 1):
        raise ValueError('Invalid discovery pixel cap')
    if not isinstance(overlap_policy,OverlapPolicy):raise ValueError('Invalid overlap recovery policy')
    if scroll_back is not None and recovery_settle is None:
        raise ValueError('Overlap recovery requires an explicit longer settling policy')
    accumulated = {}
    trace = []
    state = {'phase':'starting','stop_reason':None,'scrolls':0,'frames':0,
             'observed_item_count':0,'stalled_frames':0,'stable_bottom_frames':0,'stationary_frames':0,
             'forward_scrolls':0,'recovery_scrolls':0,'overlap_gaps':[],'overlap_review_required':False}
    previous = None
    previous_bottom = False
    previous_visible = set()
    motion = 'initial'
    gap = None
    publishing = False

    def log_keys(keys):
        return sorted(keys,key=repr)

    def review_flags():
        state['overlap_review_required']=any(e['status']!='resolved' for e in state['overlap_gaps'])

    def end_gap(reason=None):
        nonlocal gap
        if gap is not None:
            gap['event'].update(status='unresolved',reason=reason or 'no_overlap_bridge')
            gap=None
            review_flags()

    def publish(phase):
        nonlocal publishing
        state['phase'] = phase
        if on_progress:
            publishing = True
            on_progress(copy.deepcopy(list(accumulated.values())), copy.deepcopy({**state,'scroll_trace':trace}))
            publishing = False

    def finish(reason, error=None):
        end_gap(reason)
        retry = state.get('scroll_reload')
        if retry and retry['outcome'] in ('reloading', 'restarted'):
            retry['outcome'] = 'bottom_reached' if reason == 'bottom_stable' else reason
        state['stop_reason'] = reason
        publish('finished')
        return DiscoveryResult(copy.deepcopy(list(accumulated.values())),
                               copy.deepcopy({**state,'scroll_trace':trace}), error)

    def observe_window():
        if before_read:
            before_read()
        observation = read_items()
        return observation, _accumulate(accumulated, observation, key, merge)

    try:
        while True:
            observation, changes = observe_window()
            if motion == 'initial_nudge' and settle and not observation.items:
                # Let a lazy render catch up without sending a second input or
                # counting a stationary read as evidence of a stalled scroll.
                settle()
                observation, changes = observe_window()
            accumulated, visible, new, changed = changes
            state.update(frames=state['frames']+1, observed_item_count=len(accumulated))
            state['stalled_frames'] = state['stalled_frames']+1 if not new and not changed else 0
            if new or changed:
                publish('observed')  # Durable before geometry reads or detail hooks.
            if on_items:
                on_items(copy.deepcopy(observation.items))
            position = read_viewport()
            if not isinstance(position,Viewport):raise StopDiscovery('scroll_state_invalid')
            bottom = position.y + position.height >= position.total - bottom_tolerance
            same = previous is not None and all(abs(a-b) <= geometry_tolerance for a,b in (
                (position.y,previous.y),(position.height,previous.height),(position.total,previous.total)))
            quiet = not new and not changed
            overlap_count=len(previous_visible & visible)
            if gap is None and motion=='forward' and previous_visible and not overlap_count:
                event={'gap_id':len(state['overlap_gaps'])+1,'frame':state['frames'],
                    'previous_keys':log_keys(previous_visible),'forward_keys':log_keys(visible),
                    'previous_y':previous.y,'forward_y':position.y,'backtracks':[], 'status':'recovering'}
                state['overlap_gaps'].append(event)
                if scroll_back is None:
                    event.update(status='unresolved',reason='recovery_unavailable')
                else:
                    gap={'event':event,'anchor':set(previous_visible),'forward':set(visible),
                         'windows':[set(previous_visible),set(visible)],'frontier_y':position.y,
                         'attempts':0,'phase':'backtrack'}
                review_flags()
            elif gap is not None:
                gap['windows'].append(set(visible))
                if motion=='backtrack':
                    gap['event']['backtracks'].append({'attempt':gap['attempts'],'frame':state['frames'],
                        'y':position.y,'visible_keys':log_keys(visible),
                        'anchor_overlap_count':len(gap['anchor'] & visible)})
                    if gap['anchor'] & visible or gap['attempts']>=overlap_policy.max_backtracks:
                        gap['phase']='resume'
                elif motion=='resume':
                    # Check that observed windows connect the previous list to
                    # the forward list; merely revisiting the old list is not
                    # evidence that the gap between them was covered.
                    connected=set(gap['anchor'])
                    for _ in gap['windows']:
                        for window in gap['windows']:
                            if connected & window:connected.update(window)
                    reached=abs(position.y-gap['frontier_y'])<=geometry_tolerance
                    bridged=bool(visible & connected) and (not gap['forward'] or bool(gap['forward'] & connected))
                    # Native wheel steps can pass the requested pixel. Require an
                    # intermediate frame linking the anchor to cards still
                    # visible on resumption. A blank tail can never qualify.
                    if (overlap_policy.allow_connected_overshoot and not reached and quiet
                            and 0 < position.y-gap['frontier_y'] < position.height
                            and gap['event']['previous_y'] < previous.y < gap['frontier_y']
                            and previous_visible & gap['anchor']
                            and visible & previous_visible & gap['forward']):
                        reached = True
                        gap['event']['connected_overshoot'] = True
                    gap['event'].update(resume_y=position.y,resume_keys=log_keys(visible),
                        status='resolved' if reached and bridged else 'unresolved',
                        reason=None if reached and bridged else ('frontier_not_restored' if not reached else 'no_overlap_bridge'))
                    gap=None
                    review_flags()
            recovering=gap is not None or motion in ('backtrack','resume')
            state['stable_bottom_frames'] = state['stable_bottom_frames']+1 if not recovering and bottom and previous_bottom and same and quiet else 0
            state['stationary_frames'] = state['stationary_frames']+1 if not recovering and not bottom and same and quiet else 0
            trace.append({'frame':state['frames'],'scrolls':state['scrolls'],
                'observed_item_count':len(accumulated),'new_items':new,'updated_items':changed,
                'scroll_y':position.y,'viewport_height':position.height,'scroll_height':position.total,
                'at_bottom':bottom,'stalled_frames':state['stalled_frames'],
                'motion':motion,'visible_item_count':len(visible),'overlap_count':overlap_count,
                'stable_bottom_frames':state['stable_bottom_frames'],'stationary_frames':state['stationary_frames'],
                'extraction':copy.deepcopy(observation.info)})
            publish('frame')
            if state['stable_bottom_frames'] >= stable_bottom_frames:
                return finish('bottom_stable')
            if state['stationary_frames'] >= stationary_frames:
                if (reload_on_stall is None or 'scroll_reload' in state or state['scrolls'] >= max_scrolls
                        or (scroll_limit_reached and scroll_limit_reached(copy.deepcopy(trace[-1])))):
                    return finish('scroll_stalled')
                retry = state['scroll_reload'] = {
                    'outcome': 'reloading', 'scrolls': state['scrolls'], 'frames': state['frames'],
                    'observed_item_count': len(accumulated), 'scroll_y': position.y,
                    'viewport_height': position.height, 'scroll_height': position.total,
                    'inputs': [r['extraction'].get('scroll_input') for r in trace[-stationary_frames:]],
                }
                publish('reloading')
                if not reload_on_stall():
                    retry['outcome'] = 'skipped'
                    return finish('scroll_stalled')
                retry['outcome'] = 'restarted'
                # Keep the original action counters. Only the fresh pass can
                # establish overlap, a stable bottom or item coverage.
                accumulated.clear()
                trace.clear()
                previous, previous_bottom, previous_visible = None, False, set()
                motion = 'initial'
                state.update(frames=0, observed_item_count=0, stalled_frames=0,
                             stable_bottom_frames=0, stationary_frames=0,
                             overlap_gaps=[], overlap_review_required=False)
                publish('restarted')
                continue
            if state['scrolls'] >= max_scrolls or (
                scroll_limit_reached and scroll_limit_reached(copy.deepcopy(trace[-1]))
            ):
                return finish('scroll_limit_reached')
            previous, previous_bottom, previous_visible = position, bottom, visible
            if gap is not None:
                if gap['phase']=='backtrack':
                    gap['attempts']+=1
                    amount=min(round(position.y),max(1,round(position.height*overlap_policy.backtrack_fraction)))
                    motion='backtrack'
                    action=scroll_back
                else:
                    amount=max(0,round(gap['frontier_y']-position.y))
                    motion='resume'
                    action=scroll
                if amount:
                    state['scrolls']+=1
                    state['recovery_scrolls']+=1
                    action(amount)
                recovery_settle()
                continue
            nudge = motion == 'initial' and not accumulated and not bottom
            fraction = min(scroll_fraction, .5) if nudge else scroll_fraction
            amount = max(1,round(position.height * fraction))
            if max_scroll_pixels is not None:amount = min(amount,max_scroll_pixels)
            state['scrolls'] += 1
            state['forward_scrolls'] += 1
            motion = 'initial_nudge' if nudge else 'forward'
            scroll(amount)
            if settle:settle()
    except StopDiscovery as error:
        if publishing:raise
        return finish(error.reason)
    except browser_errors as error:
        if publishing:raise
        return finish('browser_error',error)
    except BaseException as error:
        if not publishing:
            finish('interrupted' if isinstance(error,KeyboardInterrupt) else 'error')
        raise
