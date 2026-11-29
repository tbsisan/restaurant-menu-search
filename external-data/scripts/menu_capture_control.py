"""Shared delays and bounded detail retries; adapters classify and restore UI."""
import copy
from dataclasses import dataclass
import math
import random
import time


class Pacing:
    """Named, configurable delays: seconds, a uniform range, or a sampler.

    Samplers belong to the provider when its timing distribution is specific
    to that scraper. Draw and sleep are separate so retry plans can be saved
    before any backoff or recovery. Zero is an explicit no-delay policy.
    """
    def __init__(self, delays, *, rng=None):
        self.delays = dict(delays)
        self.rng = rng if rng is not None else random
        self.total_slept = 0.0

    @staticmethod
    def _seconds(value):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
            raise ValueError('Delays must be finite, nonnegative seconds')
        return float(value)

    def draw(self, name):
        spec = self.delays[name]
        if callable(spec):
            value = spec()
        elif isinstance(spec, (tuple, list)):
            if len(spec) != 2:
                raise ValueError('A delay range needs two bounds')
            low, high = map(self._seconds, spec)
            if high < low:
                raise ValueError('Delay range bounds are reversed')
            value = self.rng.uniform(low, high)
        else:
            value = spec
        return self._seconds(value)

    def sleep(self, seconds):
        seconds = self._seconds(seconds)
        if seconds:
            time.sleep(seconds)
        self.total_slept += seconds
        return seconds

    def pause(self, name):
        return self.sleep(self.draw(name))


@dataclass(frozen=True)
class RetryResult:
    value: object
    attempts: list[dict]
    stop_reason: str


def retry_allowed(diagnostic, attempt, max_attempts):
    return attempt < max_attempts and diagnostic.get('outcome') != 'success' and diagnostic.get('retryable') is True


def run_capture(attempt, describe, checkpoint, *, max_attempts=2, pacing=None, recover=None):
    """Run a bounded capture, saving every completed attempt before recovery.

    ``describe(value)`` supplies outcome, retryable and recovery_required;
    platform classification is never inferred here. ``checkpoint(value,
    attempts)`` must save both receipts and diagnostics. A failed checkpoint
    prevents recovery, delays and further requests. No browser input is
    retried implicitly, and interrupts/unclassified operation errors propagate.
    """
    if type(max_attempts) is not int or max_attempts < 1:
        raise ValueError('max_attempts must be a positive integer')
    pacing = pacing if pacing is not None else Pacing({'retry': 0})
    diagnostics = []
    for number in range(1, max_attempts + 1):
        started = time.monotonic()
        value = attempt()
        diagnostic = copy.deepcopy(describe(value))
        if (not isinstance(diagnostic, dict) or diagnostic.get('outcome') not in ('success', 'failure') or
                any(type(diagnostic.get(key, False)) is not bool for key in ('retryable', 'recovery_required'))):
            raise ValueError('Invalid capture diagnostic')
        diagnostic.update(attempt=number, max_attempts=max_attempts,
                          elapsed_ms=round((time.monotonic() - started) * 1000))
        retry = retry_allowed(diagnostic, number, max_attempts)
        diagnostic['retry_planned'] = retry
        if retry and diagnostic.get('recovery_required'):
            diagnostic['recovery'] = 'pending'
        diagnostics.append(diagnostic)

        def save():
            checkpoint(value, copy.deepcopy(diagnostics))

        save()
        if diagnostic['outcome'] == 'success':
            return RetryResult(value, diagnostics, 'success')
        if not retry:
            return RetryResult(value, diagnostics, 'attempt_limit' if diagnostic.get('retryable') else 'not_retryable')
        # Save the attempt even if an optional/custom delay sampler fails.
        diagnostic['retry_delay_s'] = pacing.draw('retry')
        save()
        if diagnostic.get('recovery_required'):
            try:
                restored = recover(copy.deepcopy(diagnostic)) is True if recover is not None else False
            except Exception as error:
                diagnostic.update(recovery='failed', recovery_error_type=type(error).__name__)
                save()
                raise
            diagnostic['recovery'] = 'restored' if restored else 'failed'
            save()
            if not restored:
                return RetryResult(value, diagnostics, 'recovery_failed')
        pacing.sleep(diagnostic['retry_delay_s'])
    raise AssertionError('unreachable')
