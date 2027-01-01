"""Interaction contracts with stateful pages and deterministic clocks."""
import pytest
import requests

import menu_browser_interactions as ui


@pytest.fixture
def clock(monkeypatch):
    now = [0.0]
    sleeps = []
    monkeypatch.setattr(ui.time, 'monotonic', lambda: now[0])

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds
    monkeypatch.setattr(ui.time, 'sleep', sleep)
    return now, sleeps


def test_poll_waits_for_hydration_and_returns_last_read(clock):
    now, sleeps = clock
    result = ui.poll_until(lambda: {'cards': 3 if now[0] >= .5 else 0},
                           ready=lambda state: state['cards'] > 0, timeout_s=2)
    assert result.ready and result.value == {'cards': 3}
    assert result.attempts == 3 and result.elapsed_s == .5
    assert sleeps == [.25, .25]


def test_deadline_clips_final_sleep_and_does_not_sleep_after_timeout(clock):
    result = ui.poll_until(lambda: None, timeout_s=.6, poll_s=.25)
    assert not result.ready and result.value is None
    assert result.attempts == 4
    assert clock[0][0] == .6
    assert sum(clock[1]) == .6


def test_frozen_clock_still_has_finite_attempts(clock, monkeypatch):
    monkeypatch.setattr(ui.time, 'sleep', lambda _: None)
    result = ui.poll_until(lambda: False, timeout_s=1, poll_s=.25)
    assert not result.ready and result.attempts == 5


def test_blocker_time_counts_against_polling_deadline(clock):
    now, sleeps = clock
    def blocker():
        now[0] += 3
    result = ui.poll_until(lambda: None, before_poll=blocker, timeout_s=1)
    assert result.attempts == 1 and not result.ready
    assert sleeps == []


def test_browser_loss_is_not_treated_as_absent_ui(clock):
    calls = []
    def read():
        calls.append(1)
        raise requests.ConnectionError('browser gone')
    with pytest.raises(requests.ConnectionError):
        ui.poll_until(read, timeout_s=10)
    assert len(calls) == 1 and clock[1] == []


class BlockerPage:
    def __init__(self, kinds=('app', 'closed'), stuck=False):
        self.kinds = list(kinds)
        self.clicked = []
        self.stuck = stuck

    def probe(self):
        return {'kind': self.kinds[0], 'selector': '#' + self.kinds[0]} if self.kinds else None

    def click(self, tab, selector):
        self.clicked.append(selector)
        if not self.stuck:
            self.kinds.pop(0)


def test_two_recognized_blockers_in_sequence_are_verified(clock):
    page = BlockerPage()
    actions = []
    result = ui.dismiss_blockers(page, 'tab', page.probe,
                                 before_click=lambda state: actions.append(('before', state['kind'])),
                                 on_dismiss=lambda state: actions.append(('after', state['kind'])))
    assert [r['kind'] for r in result] == ['app', 'closed']
    assert page.clicked == ['#app', '#closed']
    assert actions == [('before', 'app'), ('after', 'app'), ('before', 'closed'), ('after', 'closed')]


def test_stuck_blocker_is_clicked_once_then_fails(clock):
    page = BlockerPage(stuck=True)
    with pytest.raises(ui.InteractionError, match='app did not close'):
        ui.dismiss_blockers(page, 'tab', page.probe, timeout_s=.5)
    assert page.clicked == ['#app']


def test_reappearing_blockers_are_bounded(clock):
    page = BlockerPage(('a', 'b', 'a', 'b'))
    with pytest.raises(ui.InteractionError, match='after 3 dismissals'):
        ui.dismiss_blockers(page, 'tab', page.probe)
    assert page.clicked == ['#a', '#b', '#a']


@pytest.mark.parametrize('malformed', [False, {}, {'kind': 'closed'}, 'null'])
def test_malformed_blocker_probe_cannot_authorize_a_click(clock, malformed):
    page = BlockerPage()
    with pytest.raises(ui.InteractionError):
        ui.dismiss_blockers(page, 'tab', lambda: malformed)
    assert page.clicked == []


def test_failed_click_is_never_retried(clock):
    class BrokenClick(BlockerPage):
        def click(self, tab, selector):
            self.clicked.append(selector)
            raise requests.Timeout('ambiguous click response')
    page = BrokenClick()
    with pytest.raises(requests.Timeout):
        ui.dismiss_blockers(page, 'tab', page.probe)
    assert page.clicked == ['#app']


def test_409_conflict_click_repolls_when_blocker_vanishes_or_animates(clock):
    class VanishingBlocker(BlockerPage):
        def click(self, tab, selector):
            self.clicked.append(selector)
            self.kinds.pop(0)
            resp = requests.Response()
            resp.status_code = 409
            raise requests.HTTPError('409 Conflict', response=resp)
    page = VanishingBlocker(('modal',))
    assert ui.dismiss_blockers(page, 'tab', page.probe, max_actions=1) == []
    assert page.clicked == ['#modal']

    class AnimatingBlocker(BlockerPage):
        def __init__(self):
            super().__init__(('modal',))
            self.conflicts = 1
        def click(self, tab, selector):
            self.clicked.append(selector)
            if self.conflicts:
                self.conflicts -= 1
                resp = requests.Response()
                resp.status_code = 409
                raise requests.HTTPError('409 Conflict', response=resp)
            self.kinds.pop(0)
    page2 = AnimatingBlocker()
    res = ui.dismiss_blockers(page2, 'tab', page2.probe, max_actions=3)
    assert [r['kind'] for r in res] == ['modal']
    assert page2.clicked == ['#modal', '#modal']


class ScrollPage:
    def __init__(self, y=1000, stuck=False):
        self.y = y
        self.stuck = stuck
        self.moves = []

    def probe(self):
        return {'found': True, 'visible': 100 <= self.y <= 500,
                'direction': 'down' if self.y > 500 else 'up', 'amount': 300}

    def scroll(self, tab, amount, direction='down'):
        self.moves.append((amount, direction))
        if not self.stuck:
            self.y += amount if direction == 'up' else -amount


def test_scrolling_reads_geometry_after_each_native_move(clock):
    page = ScrollPage()
    probes = []
    result = ui.scroll_into_view(page, 'tab', page.probe,
                                 before_probe=lambda: probes.append('dismiss blockers'))
    assert result['visible'] and page.y == 400
    assert page.moves == [(300, 'down'), (300, 'down')]
    assert len(probes) == 3


def test_already_visible_target_needs_no_input_or_delay(clock):
    page = ScrollPage(y=300)
    assert ui.scroll_into_view(page, 'tab', page.probe)['visible']
    assert page.moves == [] and clock[1] == []


def test_unresponsive_scroll_is_bounded(clock):
    page = ScrollPage(stuck=True)
    with pytest.raises(ui.InteractionError, match='did not enter'):
        ui.scroll_into_view(page, 'tab', page.probe, max_scrolls=2)
    assert len(page.moves) == 2


def test_disappeared_virtualized_target_stops_without_another_scroll(clock):
    page = ScrollPage()
    states = iter([page.probe(), {'found': False}])
    with pytest.raises(ui.InteractionError, match='not mounted'):
        ui.scroll_into_view(page, 'tab', lambda: next(states))
    assert len(page.moves) == 1


class DialogPage:
    def __init__(self):
        self.open = False
        self.opens = self.presses = 0
        self.overlay = False
        self.stuck = False

    def open_dialog(self):
        self.opens += 1
        self.open = True

    def press(self, tab, key):
        assert key == 'Escape'
        self.presses += 1
        if self.overlay:
            self.overlay = False
        elif not self.stuck:
            self.open = False

    def cleanup(self):
        ui.close_dialog(self, 'tab', lambda: self.open, timeout_s=.5)

    def owned(self, opener=None):
        return ui.owned_dialog(is_open=lambda: self.open,
                               open_dialog=opener or self.open_dialog, cleanup=self.cleanup)


def test_existing_dialog_is_left_untouched(clock):
    page = DialogPage()
    page.open = True
    with pytest.raises(ui.InteractionError, match='existing item dialog'):
        with page.owned():
            pytest.fail('must not enter capture')
    assert page.open and page.opens == page.presses == 0


@pytest.mark.parametrize('failure', [RuntimeError('bad data'), KeyboardInterrupt()])
def test_owned_dialog_cleanup_on_capture_failure_or_interrupt(clock, failure):
    page = DialogPage()
    with pytest.raises(type(failure)):
        with page.owned():
            raise failure
    assert not page.open and page.opens == page.presses == 1


def test_cleanup_after_click_opens_dialog_but_response_times_out(clock):
    page = DialogPage()
    def partial_open():
        page.open_dialog()
        raise requests.Timeout('click response lost')
    with pytest.raises(requests.Timeout):
        with page.owned(partial_open):
            pytest.fail('opener failed')
    assert not page.open and page.opens == page.presses == 1


def test_successful_owned_dialog_cleans_up_and_can_handle_a_late_overlay(clock):
    page = DialogPage()
    with page.owned():
        page.overlay = True
    assert not page.open and page.presses == 2


def test_dialog_closing_after_blocker_dismissal_needs_no_escape(clock):
    page = DialogPage()
    page.open_dialog()
    ui.close_dialog(page, 'tab', lambda: page.open,
                    before_press=lambda: setattr(page, 'open', False))
    assert page.presses == 0


def test_stuck_owned_dialog_is_fatal_after_success(clock):
    page = DialogPage()
    page.stuck = True
    with pytest.raises(ui.InteractionError, match='did not close'):
        with page.owned():
            pass
    assert page.presses == 3 and page.open


def test_capture_failure_and_cleanup_failure_are_both_preserved(clock):
    page = DialogPage()
    page.stuck = True
    with pytest.raises(ValueError, match='invalid options') as caught:
        with page.owned():
            raise ValueError('invalid options')
    assert isinstance(caught.value.__cause__, ui.InteractionError)
    assert page.presses == 3


@pytest.mark.parametrize('case', ['unchecked', 'challenge', 'modal', 'wrong_store', 'changed', 'top', 'offset', 'locked'])
def test_reload_on_verified_tab_only(clock, case):
    from unittest.mock import Mock
    client = Mock(route_verified=case != 'unchecked')
    state = dict(url='store', y=50, blocked=case == 'modal', editable=False,
                 title='Just a moment' if case == 'challenge' else 'Menu')
    if case == 'wrong_store':
        state['url'] = 'other'
    client.evaluate.side_effect = lambda tab, js: dict(state)

    def restore():
        if case == 'changed':
            state['url'] = 'other'
        if case == 'top':
            state['y'] = 0

    def home(tab, key):
        assert tab == 'tab' and key == 'Home'
        if case != 'locked':
            state['y'] = 0
    client.press.side_effect = home

    diagnostics = {}
    def run():
        return ui.reload_stalled_menu(client, 'tab', matches_url=lambda u: u == 'store', restore=restore,
                                      diagnostics=diagnostics)

    if case in ('changed', 'locked'):
        with pytest.raises(ui.InteractionError):
            run()
    elif case in ('top', 'offset'):
        assert run()
    else:
        assert not run()
        assert diagnostics["skip_reason"] == {"unchecked": "route_unverified", "challenge": "access_check",
                                               "modal": "dialog_or_challenge_frame", "wrong_store": "url_changed"}[case]
        client.refresh.assert_not_called()
        return
    client.refresh.assert_called_once_with('tab')
    assert client.press.call_count == int(case in ('offset', 'locked'))
