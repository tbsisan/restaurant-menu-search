"""Shared static observations use real snapshots, without viewport/wheel mocks."""
import copy
from unittest.mock import Mock

import pytest

import menu_virtualized_discovery as discovery
from menu_virtualized_discovery import Observation, discover_static


class Frames:
    def __init__(self, values):
        self.values = values
        self.index = 0
        self.reads = self.waits = 0

    def read(self):
        self.reads += 1
        value = self.values[self.index]
        if isinstance(value, BaseException):
            raise value
        return copy.deepcopy(value)

    def settle(self):
        self.waits += 1
        self.index = min(self.index+1, len(self.values)-1)

    def run(self, **kwargs):
        return discover_static(self.read, lambda item: item.get('id'), settle=self.settle, **kwargs)


def frame(*ids, **info):
    return Observation([{'id': value} for value in ids], info)


def test_equal_counts_with_different_ids_reset_stability_and_preserve_all_observations():
    page = Frames([frame('a'), frame('b')])
    result = page.run()
    assert result.progress['stop_reason'] == 'inventory_stable'
    assert result.items == [{'id': 'a'}, {'id': 'b'}]
    assert result.progress['current_item_count'] == 1 and page.reads == 4
    assert [row['stable_frames'] for row in result.progress['observation_trace']] == [0, 0, 1, 2]


def test_removals_and_structured_info_changes_reset_static_stability():
    page = Frames([frame('a', 'b', expected=2), frame('a', expected=2), frame('a', expected=1)])
    result = page.run()
    assert result.progress['frames'] == 5 and len(result.items) == 2
    assert result.progress['observation_trace'][2]['stable_frames'] == 0


def test_readiness_gate_waits_through_a_stable_partial_inventory():
    page = Frames([frame('a', covered=False)]*4 + [frame('a', 'b', covered=True)])
    result = page.run(ready=lambda observation: observation.info['covered'])
    assert result.progress['frames'] == 7 and result.progress['ready']
    assert result.progress['observation_trace'][3]['stable_frames'] == 3


def test_minimum_observations_cannot_skip_late_changes():
    page = Frames([frame('a')]*8 + [frame('b')])
    result = page.run(min_observations=9)
    assert result.progress['frames'] == 11
    assert result.items[-1] == {'id': 'b'}


def test_progress_is_durable_before_wait_or_another_read():
    page = Frames([frame('a')])
    events = []
    def publish(items, progress):
        events.append(('save', progress['phase']))
        items.clear()
        progress.clear()
    def settle():
        assert events[-1] == ('save', 'frame')
        page.settle()
    result = discover_static(page.read, lambda item: item['id'], on_progress=publish, settle=settle)
    assert result.items == [{'id': 'a'}] and page.reads == 3


def test_failed_publication_prevents_wait_and_next_read():
    page = Frames([frame('a')])
    publish = Mock(side_effect=OSError('disk full'))
    with pytest.raises(OSError):
        page.run(on_progress=publish)
    assert page.reads == 1 and page.waits == 0 and publish.call_count == 1


@pytest.mark.parametrize('error', [ConnectionError('gone'), KeyboardInterrupt()])
def test_browser_failure_and_interrupt_publish_partial_observations(error):
    page = Frames([frame('a'), error])
    snapshots = []
    def capture():
        return page.run(on_progress=lambda items, progress: snapshots.append((items, progress)), browser_errors=(ConnectionError,))
    if isinstance(error, KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            capture()
    else:
        result = capture()
        assert result.error is error
    assert snapshots[-1][0] == [{'id': 'a'}]
    assert snapshots[-1][1]['stop_reason'] == ('interrupted' if isinstance(error, KeyboardInterrupt) else 'browser_error')


def test_invalid_frame_does_not_partially_publish_its_new_items():
    page = Frames([frame('old'), Observation([{'id': 'new'}, {'id': None}])])
    result = page.run()
    assert result.items == [{'id': 'old'}] and result.progress['stop_reason'] == 'item_key_invalid'


def test_budget_and_time_limits_return_explicit_incomplete_stop_reasons(monkeypatch):
    result = Frames([frame('a')]).run(max_observations=3, ready=lambda observation: False)
    assert result.progress['stop_reason'] == 'observation_limit_reached'
    times = iter([0, 2])
    monkeypatch.setattr(discovery.time, 'monotonic', lambda: next(times))
    result = Frames([frame('a')]).run(timeout_s=1)
    assert result.progress['stop_reason'] == 'time_limit_reached' and result.items == [{'id': 'a'}]


def test_nonboolean_readiness_fails_without_claiming_stability():
    result = Frames([frame('a')]).run(ready=lambda observation: 'true')
    assert result.progress['stop_reason'] == 'readiness_invalid'


@pytest.mark.parametrize('options', [
    {'max_observations': 0}, {'stable_frames': True}, {'min_observations': 0},
    {'min_observations': 4, 'max_observations': 3}, {'timeout_s': float('nan')}, {'timeout_s': 0},
])
def test_invalid_policy_stops_before_reading(options):
    read = Mock()
    with pytest.raises(ValueError):
        discover_static(read, Mock(), **options)
    read.assert_not_called()
