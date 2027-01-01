"""Bounded native browser actions. Adapters own selectors and UI recognition.

Reads may be polled; clicks are never implicitly retried. Transport errors
propagate to the scraper's recovery policy instead of looking like absent UI.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import inspect
import math
import sys
import time
from typing import Any, Callable

import requests


PAGE_CHALLENGE_TIMEOUT_S = 60.0
PAGE_CHALLENGE_POLL_S = 1.0
PAGE_IDENTITY_JS = "JSON.stringify({url: location.href, title: document.title})"


class InteractionError(RuntimeError):
    """A browser action could not be verified safely."""


class BlockerStillPresent(InteractionError):
    """The click returned but the same control remained through verification."""


class MenuScroll:
    """Issue one native movement per observation, including stall recovery."""

    def __init__(self, client, tab):
        self.client = client
        self.tab = tab
        self.reset()

    def reset(self):
        self.last_input = 'none'
        self._previous_y = None
        self._use_key = False

    def observe(self, y, *, allow_page_down):
        self._use_key = (allow_page_down and self.last_input == 'wheel_down'
                         and self._previous_y is not None and abs(y - self._previous_y) <= 2
                         and callable(getattr(self.client, 'press', None)))
        self._previous_y = y
        self.last_input = 'none'

    def forward(self, amount):
        # A second wheel can work after a stall. Combining it with PageDown
        # can skip an entire window of cards before the next read.
        if self._use_key:
            self.client.press(self.tab, 'PageDown')
            self.last_input = 'page_down'
        else:
            self.client.scroll(self.tab, amount)
            self.last_input = 'wheel_down'

    def back(self, amount):
        self.client.scroll(self.tab, amount, direction='up')
        self.last_input = 'wheel_up'


@dataclass(frozen=True)
class PollResult:
    value: Any
    ready: bool
    attempts: int
    elapsed_s: float


def poll_until(read: Callable, *, ready: Callable = bool, timeout_s: float = 10,
               poll_s: float | Callable = .25, max_attempts: int | None = None,
               before_poll: Callable | None = None, clock: Callable[[], float] | None = None) -> PollResult:
    """Read immediately, then wait within both a deadline and an attempt cap.

    The cap also bounds callers with mocked clocks/sleeps. A variable interval
    requires an explicit cap. This function never catches browser exceptions.
    A caller can supply a monotonic clock that excludes a separate wait budget.
    """
    if not math.isfinite(timeout_s) or timeout_s < 0:
        raise ValueError('timeout_s must be finite and nonnegative')
    if not callable(poll_s) and (not math.isfinite(poll_s) or poll_s <= 0):
        raise ValueError('poll_s must be finite and positive')
    if max_attempts is None:
        if callable(poll_s):
            raise ValueError('A variable poll interval requires max_attempts')
        max_attempts = math.ceil(timeout_s / poll_s) + 1
    if isinstance(max_attempts, bool) or not isinstance(max_attempts, int) or max_attempts < 1:
        raise ValueError('max_attempts must be a positive integer')
    clock = time.monotonic if clock is None else clock
    started = clock()
    deadline = started + timeout_s
    for attempt in range(1, max_attempts + 1):
        if before_poll:
            before_poll()
        value = read()
        matched = bool(ready(value))
        now = clock()
        if matched or attempt == max_attempts or now >= deadline:
            return PollResult(value, matched, attempt, now - started)
        interval = poll_s() if callable(poll_s) else poll_s
        if not math.isfinite(interval) or interval <= 0:
            raise ValueError('poll interval must be finite and positive')
        time.sleep(min(interval, deadline - now))
    raise AssertionError('unreachable')


def page_challenge_signal(url: str | None, title: str | None = None) -> str | None:
    """Detect the challenge markers used by the menu scrapers."""
    if isinstance(url, str) and '__cf_chl_' in url.lower():
        return 'cloudflare_challenge_url'
    title = ' '.join(title.lower().split()) if isinstance(title, str) else ''
    for phrase in ('just a moment', 'attention required', 'checking your browser',
                   'verify you are human', 'access denied'):
        if phrase in title:
            return phrase
    return None


_RELOAD_STATE_JS = """(() => {
  const visible = selector => [...document.querySelectorAll(selector)].some(e=>e.getClientRects().length);
  const dialog = visible('dialog[open],[role="dialog"],[aria-modal="true"]');
  const frame = visible('iframe[src*="challenges.cloudflare.com"],iframe[src*="captcha"]');
  return {
    url:location.href, title:document.title, y:scrollY,
    blocked:dialog || frame, dialog, frame,
    editable:!!document.activeElement?.closest('input,textarea,select,[contenteditable],[role="textbox"],iframe')
  };
})()"""


def reload_stalled_menu(client, tab, *, matches_url, restore, reason="Menu scroll stalled", diagnostics=None):
    """Refresh the verified tab once. Adapters must revalidate the active menu."""
    def skip(why):
        if diagnostics is not None:
            diagnostics["skip_reason"] = why
        return False

    if getattr(client, 'route_verified', False) is not True:
        return skip("route_unverified")

    def inspect_page():
        page = client.evaluate(tab, _RELOAD_STATE_JS)
        if not isinstance(page, dict) or not isinstance(page.get("url"), str):
            return skip("page_state_missing")
        if page_challenge_signal(page["url"], page.get("title")):
            return skip("access_check")
        if not matches_url(page["url"]):
            return skip("url_changed")
        if page.get("blocked") is not False:
            if page.get("dialog") is True:
                return skip("dialog_and_challenge_frame" if page.get("frame") is True else "dialog_visible")
            if page.get("frame") is True:
                return skip("challenge_frame")
            return skip("dialog_or_challenge_frame")
        return page

    if not inspect_page():
        return False
    print(f'{reason}. Reloading the same tab once and rechecking the menu.', flush=True)
    client.refresh(tab)
    # Let the provider handle its normal render, blocker and fulfillment checks.
    restore()
    page = inspect_page()
    if not page:
        raise InteractionError('Cannot verify the menu page after reload')
    # Firefox can restore the old offset. Never certify a truncated second pass.
    if page['y'] > 2:
        if page.get('editable') is not False:
            raise InteractionError('Cannot safely return to the menu top after scroll reload')
        client.press(tab, 'Home')
        if not poll_until(inspect_page, ready=lambda p: bool(p) and p['y'] <= 2,
                          timeout_s=2, poll_s=.25).ready:
            raise InteractionError('Menu did not return to the top after scroll reload')
    return True


def browser_read_failure(error):
    """Keep transport evidence without copying session URLs or request details."""
    status = getattr(error.response, 'status_code', None)
    transient = (500 <= status < 600 if isinstance(status, int) else
                 isinstance(error, (requests.ConnectionError, requests.Timeout, requests.HTTPError)))
    return {'status': 'unreachable', 'error_type': type(error).__name__,
            'http_status': status, 'transient': transient}


def wait_for_page_challenge(read: Callable, challenged: Callable, initial: dict, *,
                            provider: str, timeout_s: float | None = None) -> PollResult:
    """Keep polling the same tab if navigation interrupts an in-progress read.

    A lost read proves neither clearance nor a changed restaurant. Keep the
    confirmed challenge as the pending state until a real read succeeds. The
    original deadline still applies, and missing tabs go to normal recovery.
    """
    reported = set()

    def probe():
        try:
            value = read()
        except requests.RequestException as error:
            value = browser_read_failure(error)
            if not value['transient']:
                raise
        if isinstance(value, dict) and value.get('status') == 'unreachable' and value.get('transient'):
            label = value['error_type']
            if value['http_status'] is not None:
                label += f" HTTP {value['http_status']}"
            if label not in reported:
                print(f"{provider} page read interrupted ({label}). Continuing the same wait.", file=sys.stderr)
                reported.add(label)
            return initial
        return value

    budget = PAGE_CHALLENGE_TIMEOUT_S if timeout_s is None else timeout_s
    print(f'Waiting up to {budget:g}s for the page challenge to clear.', file=sys.stderr, flush=True)
    return poll_until(probe, ready=lambda value: not challenged(value),
                      timeout_s=budget, poll_s=PAGE_CHALLENGE_POLL_S)


def click_with_timeout(client, tab, selector: str, timeout_ms: int | None = None) -> None:
    """Call client.click with timeout_ms when the callable accepts it."""
    if timeout_ms is not None:
        try:
            params = inspect.signature(client.click).parameters
        except (TypeError, ValueError):
            params = {}
        if 'timeout_ms' in params:
            # A client error after issuing the click must never replay it.
            client.click(tab, selector, timeout_ms=timeout_ms)
            return
    client.click(tab, selector)


def dismiss_blockers(client, tab, probe: Callable, *, max_actions: int = 3,
                     timeout_s: float = 3, poll_s: float = .2,
                     before_click: Callable | None = None,
                     on_dismiss: Callable | None = None) -> list[dict]:
    """Dismiss recognized blockers once each; verify absence or a new blocker.

    ``probe`` returns None or {kind, selector, ...}. A stuck blocker never
    triggers repeated clicks. Unknown/malformed reads fail closed.
    """
    if max_actions < 1:
        raise ValueError('max_actions must be positive')

    def inspect():
        state = probe()
        if state is not None and (not isinstance(state, dict) or
                any(not isinstance(state.get(k), str) or not state[k] for k in ('kind', 'selector'))):
            raise InteractionError('Cannot inspect recognized blocker')
        return state

    def identity(state):
        return (state['kind'], state['selector']) if state else None

    dismissed = []
    found = inspect()
    for _ in range(max_actions):
        if found is None:
            return dismissed
        if before_click:
            before_click(found)
        try:
            click_with_timeout(client, tab, found['selector'], timeout_ms=found.get('click_timeout_ms', 6000))
        except requests.HTTPError as exc:
            if (found.get('no_conflict_retry')
                    or exc.response is None
                    or exc.response.status_code not in (409, 504)):
                raise
            # Target moved, vanished, or timed out before pointer press; re-read state within max_actions.
            time.sleep(poll_s)
            found = inspect()
            if found is None:
                return dismissed
            continue
        result = poll_until(inspect, ready=lambda state: identity(state) != identity(found),
                            timeout_s=timeout_s, poll_s=poll_s)
        if not result.ready:
            raise BlockerStillPresent(f"{found['kind']} did not close after native click")
        dismissed.append(found)
        if on_dismiss:
            on_dismiss(found)
        found = result.value
    if found is not None:
        raise InteractionError(f'Blockers kept appearing after {max_actions} dismissals')
    return dismissed


def scroll_into_view(client, tab, probe: Callable, *, max_scrolls: int = 3,
                     settle_s: float = .3, before_probe: Callable | None = None) -> dict:
    """Use native wheel input and adapter-supplied read-only geometry.

    ``probe`` returns {found, visible, direction, amount, ...}. The adapter
    determines viewport margins and target identity. No locator auto-scroll or
    JavaScript scrolling is used here, including during retries.
    """
    if max_scrolls < 0 or not math.isfinite(settle_s) or settle_s < 0:
        raise ValueError('Invalid scrolling bounds')
    for attempt in range(max_scrolls + 1):
        if before_probe:
            before_probe()
        state = probe()
        if not isinstance(state, dict) or not isinstance(state.get('found'), bool):
            raise InteractionError('Cannot inspect scroll target')
        if not state['found']:
            raise InteractionError('Scroll target is not mounted')
        if not isinstance(state.get('visible'), bool):
            raise InteractionError('Cannot inspect scroll target visibility')
        if state['visible']:
            return state
        if attempt == max_scrolls:
            break
        amount = state.get('amount')
        if (state.get('direction') not in ('up', 'down') or isinstance(amount, bool) or
                not isinstance(amount, (int, float)) or not math.isfinite(amount) or amount <= 0):
            raise InteractionError('Invalid scroll target geometry')
        client.scroll(tab, max(1, round(amount)), direction=state['direction'])
        if settle_s:
            time.sleep(settle_s)
    raise InteractionError('Scroll target did not enter the viewport')


def close_dialog(client, tab, is_open: Callable, *, before_press: Callable | None = None,
                 max_presses: int = 3, timeout_s: float = 2, poll_s: float = .2) -> None:
    """Close a caller-owned dialog with Escape and verify it has gone.

    Multiple presses are allowed for stacked overlays, with verification and
    blocker handling between presses. This is not a general page cleanup.
    """
    if max_presses < 1:
        raise ValueError('max_presses must be positive')

    def inspect():
        value = is_open()
        if not isinstance(value, bool):
            raise InteractionError('Cannot inspect item dialog')
        return value

    for _ in range(max_presses):
        if not inspect():
            return
        if before_press:
            before_press()
            # Dismissing a blocker can also unmount the underlying dialog.
            if not inspect():
                return
        client.press(tab, 'Escape')
        result = poll_until(inspect, ready=lambda value: not value,
                            timeout_s=timeout_s, poll_s=poll_s)
        if result.ready:
            return
    raise InteractionError('Item dialog did not close')


@contextmanager
def owned_dialog(*, is_open: Callable, open_dialog: Callable, cleanup: Callable):
    """Refuse an existing dialog; clean up even when opening raises or aborts.

    The caller must restrict cleanup to the dialog type opened by its action.
    A failed cleanup is fatal. During an existing failure it is chained so both
    errors remain inspectable, including on KeyboardInterrupt.
    """
    present = is_open()
    if not isinstance(present, bool):
        raise InteractionError('Cannot inspect item dialog ownership')
    if present:
        raise InteractionError('Refusing to replace an existing item dialog')
    try:
        open_dialog()
        yield
    except BaseException as error:
        try:
            cleanup()
        except Exception as cleanup_error:
            raise error from cleanup_error
        raise
    else:
        cleanup()
