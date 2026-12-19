"""Offline regression tests for slow and ambiguous Uber Eats mode changes."""
import json
import subprocess
from unittest.mock import Mock

import pytest
import requests

import ubereats_capture as capture


@pytest.fixture
def browser(monkeypatch):
    client = Mock()
    client.clock = 0.0
    client.state = {'selected': ['DELIVERY'], 'offered': ['DELIVERY', 'PICKUP']}
    client.observations = []
    client.target = {'found': True, 'visible': True}

    def advance(seconds):
        client.clock += seconds

    def evaluate(tab, js):
        if js == capture.MODE_STATE_JS:
            client.observations.append((client.click.call_count, client.state['selected']))
            return dict(client.state)
        assert 'modality-option-PICKUP' in js
        return client.target

    monkeypatch.setattr(capture.time, 'monotonic', lambda: client.clock)
    monkeypatch.setattr(capture.time, 'sleep', advance)
    client.evaluate.side_effect = evaluate
    return client


def http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(response=response)


def test_slow_click_still_gets_five_fresh_observations(browser):
    def click(*_):
        browser.clock += 17
        browser.state['selected'] = ['PICKUP']

    browser.click.side_effect = click
    assert capture.select_mode(browser, 'tab', 'pickup', Mock())['selected'] == ['PICKUP']
    assert browser.observations[-5:] == [(1, ['PICKUP'])] * 5
    assert browser.click.call_count == 1


@pytest.mark.parametrize('error', [requests.Timeout(), http_error(504)])
def test_late_success_after_timeout_never_reclicks(browser, error):
    def dismiss(*_):
        if browser.clock >= 1:
            browser.state['selected'] = ['PICKUP']

    browser.click.side_effect = error
    assert capture.select_mode(browser, 'tab', 'pickup', dismiss)['selected'] == ['PICKUP']
    assert browser.observations[-5:] == [(1, ['PICKUP'])] * 5
    assert browser.click.call_count == 1


def test_timeout_retries_once_after_confirming_opposite_and_rescrolling(browser):
    def click(*_):
        if browser.click.call_count == 1:
            browser.target = {'found': True, 'visible': False, 'direction': 'up', 'amount': 170}
            raise http_error(504)
        assert browser.observations[-1] == (1, ['DELIVERY'])
        browser.state['selected'] = ['PICKUP']

    browser.scroll.side_effect = lambda *a, **kw: browser.target.update(visible=True)
    browser.click.side_effect = click
    assert capture.select_mode(browser, 'tab', 'pickup', Mock())['selected'] == ['PICKUP']
    browser.scroll.assert_called_once_with('tab', 170, direction='up')
    assert browser.click.call_count == 2


def test_mode_switch_during_scroll_skips_stale_retry(browser):
    def click(*_):
        browser.target = {'found': True, 'visible': False, 'direction': 'up', 'amount': 100}
        raise http_error(504)

    def scroll(*a, **kw):
        browser.target['visible'] = True
        browser.state['selected'] = ['PICKUP']

    browser.click.side_effect = click
    browser.scroll.side_effect = scroll
    assert capture.select_mode(browser, 'tab', 'pickup', Mock())['selected'] == ['PICKUP']
    assert browser.click.call_count == 1


@pytest.mark.parametrize('error,clicks,timeouts', [(http_error(504), 2, 2), (None, 1, 0)])
def test_wrong_mode_stays_unverified_with_bounded_safe_diagnostic(browser, error, clicks, timeouts):
    browser.state.update(url='private-url', offered=['DELIVERY', 'PICKUP', 'private-label'])
    browser.click.side_effect = error
    with pytest.raises(RuntimeError, match='did not settle') as exc:
        capture.select_mode(browser, 'tab', 'pickup', Mock())
    assert browser.click.call_count == clicks
    assert f'clicks={clicks}, click_timeouts={timeouts}' in str(exc.value)
    assert 'selected=DELIVERY' in str(exc.value)
    assert 'private' not in str(exc.value)


def test_transport_errors_other_than_timeouts_propagate(browser):
    browser.click.side_effect = http_error(502)
    with pytest.raises(requests.HTTPError):
        capture.select_mode(browser, 'tab', 'pickup', Mock())
    assert browser.click.call_count == 1


def test_late_pickup_control_becomes_clickable_without_scrolling(browser):
    browser.state['offered'] = ['DELIVERY']
    browser.target = {'found': True, 'blocked': 'disabled'}

    def dismiss(*_):
        if browser.clock >= 30:
            browser.state['offered'] = ['DELIVERY', 'PICKUP']
        if browser.clock >= 59.75:
            browser.target = {'found': True, 'visible': True}

    def click(*_):
        assert browser.clock == 59.75
        browser.state['selected'] = ['PICKUP']

    browser.click.side_effect = click
    assert capture.select_mode(browser, 'tab', 'pickup', dismiss)['selected'] == ['PICKUP']
    assert browser.clock == 60.75
    browser.click.assert_called_once()
    browser.scroll.assert_not_called()


@pytest.mark.parametrize('reason', ['disabled', 'obstructed', 'hidden'])
def test_blocked_pickup_waits_one_minute_without_moving(browser, reason):
    browser.target = {'found': True, 'blocked': reason}
    with pytest.raises(RuntimeError, match=f'blocker={reason}'):
        capture.select_mode(browser, 'tab', 'pickup', Mock())
    assert browser.clock == 60
    browser.click.assert_not_called()
    browser.scroll.assert_not_called()


def test_late_blocker_does_not_restart_readiness_budget(browser):
    browser.state['offered'] = ['DELIVERY']

    def dismiss(*_):
        if browser.clock >= 45:
            browser.state['offered'] = ['DELIVERY', 'PICKUP']
            browser.target = {'found': True, 'blocked': 'obstructed'}

    with pytest.raises(RuntimeError, match='blocker=obstructed'):
        capture.select_mode(browser, 'tab', 'pickup', dismiss)
    assert browser.clock == 60
    browser.click.assert_not_called()
    browser.scroll.assert_not_called()


def test_pickup_disappears_during_preclick_check_then_returns(browser):
    def dismiss(*_):
        if len(browser.observations) == 1:
            browser.state['offered'] = ['DELIVERY']
        if browser.clock >= 35:
            browser.state['offered'] = ['DELIVERY', 'PICKUP']

    def click(*_):
        assert browser.clock == 35
        browser.state['selected'] = ['PICKUP']

    browser.click.side_effect = click
    assert capture.select_mode(browser, 'tab', 'pickup', dismiss)['selected'] == ['PICKUP']
    browser.click.assert_called_once()
    browser.scroll.assert_not_called()


def test_disabled_parent_during_preclick_check_prevents_stale_click(browser):
    # AlTayeb's parent was disabled but the radio itself still looked offered.
    def dismiss(*_):
        if len(browser.observations) == 1:
            browser.target = {'found': True, 'blocked': 'disabled'}

    with pytest.raises(RuntimeError, match='blocker=disabled'):
        capture.select_mode(browser, 'tab', 'pickup', dismiss)
    assert browser.clock == 60
    browser.click.assert_not_called()
    browser.scroll.assert_not_called()


def test_already_selected_pickup_needs_no_click_even_if_parent_disabled(browser):
    browser.state['selected'] = ['PICKUP']
    browser.target = {'found': True, 'blocked': 'disabled'}
    assert capture.select_mode(browser, 'tab', 'pickup', Mock())['selected'] == ['PICKUP']
    assert browser.observations == [(0, ['PICKUP'])] * 5
    browser.click.assert_not_called()
    browser.scroll.assert_not_called()


def test_target_probe_distinguishes_disabled_covered_and_offscreen():
    probe = capture.MODE_TARGET_JS.replace('SELECTOR', '"[data-testid=modality-option-PICKUP]"')
    script = """
        const innerHeight=800, header={}, label={};
        let top=10, disabled=null;
        const style={pointerEvents:'auto',visibility:'visible'};
        const getComputedStyle=()=>style;
        const control={getBoundingClientRect:()=>({top,left:10,height:40,width:40}),
                       closest:selector=>disabled && selector.split(',').includes(disabled),
                       contains:node=>node===label};
        let hit=header;
        const document={querySelector:()=>control, elementFromPoint:()=>hit};
        const probe=()=>""" + probe + """;
        const states=[probe()];
        hit=label;
        states.push(probe());
        style.pointerEvents='none';
        states.push(probe());
        style.pointerEvents='auto';
        disabled='[aria-disabled="true"]';
        states.push(probe());
        disabled='[disabled]';
        states.push(probe());
        disabled=null;
        top=-200;
        states.push(probe());
        console.log(JSON.stringify(states));
    """
    covered, clear, css, aria, parent, above = json.loads(subprocess.check_output(['node', '-e', script], text=True))
    assert covered['blocked'] == 'obstructed'
    assert clear['visible'] is True
    assert css['blocked'] == aria['blocked'] == parent['blocked'] == 'disabled'
    assert above['visible'] is False and above['direction'] == 'up'
