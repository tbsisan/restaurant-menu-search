"""Toast timing distributions and failure policy over shared capture control."""
import random

import requests

from camoufox_rest_client import ProxyVerificationError
from menu_browser_interactions import InteractionError
from menu_capture_control import Pacing

CONTROL_DELAYS = {'retry': (1.0, 2.0), 'open_retry': (4.0, 7.0), 'optionless': 1.0}
MAX_OPEN_ATTEMPTS = 3
MAX_CAPTURE_ATTEMPTS = 2


class Pacer(Pacing):
    """Keep Toast's existing distribution; shared Pacing draws/sleeps/accounts."""
    def __init__(self, mode='human', long_breaks=True, *, delays=None):
        self.mode = mode
        self.long_breaks = long_breaks
        self.count = 0
        self.next_break = random.randint(18, 32)
        super().__init__({**CONTROL_DELAYS, 'detail': self._detail_delay, **(delays or {})})

    def _detail_delay(self):
        if self.mode == 'fast':
            return random.uniform(0.9, 2.2)
        self.count += 1
        if self.long_breaks and self.count >= self.next_break:
            delay = random.uniform(20, 55)
            self.next_break = self.count + random.randint(18, 32)
            return delay
        roll = random.random()
        if roll < 0.025:
            return min(random.lognormvariate(2.45, 0.35), 22.0)
        if roll < 0.12:
            return min(random.lognormvariate(1.55, 0.35), 10.0)
        return 1.0 + 2.0 * random.betavariate(2.2, 3.4)

    def wait(self):
        return self.pause('detail')


class ToastBatchError(RuntimeError):
    def __init__(self, message, *, kind, artifact=None):
        super().__init__(message)
        self.kind = kind
        self.artifact = artifact


def operation_attempt(operation):
    """Only classify known failures. Disk errors and interrupts propagate."""
    try:
        return {'value': operation(), 'diagnostic': {'outcome': 'success', 'retryable': False}}
    except (requests.RequestException, RuntimeError) as error:
        diagnostic = {'outcome': 'failure', 'retryable': False,
                      'kind': 'toast_operation_error', 'error_type': type(error).__name__}
        if isinstance(error, requests.RequestException):
            diagnostic.update(kind='browser_transport_error', retryable=True, recovery_required=True)
        elif isinstance(error, ProxyVerificationError):
            diagnostic['kind'] = 'proxy_verification_error'
        elif isinstance(error, ToastBatchError):
            diagnostic['kind'] = error.kind
            if error.artifact is not None:
                diagnostic['raw_artifact'] = error.artifact
        elif isinstance(error, InteractionError):
            diagnostic['kind'] = 'toast_interaction_error'
        return {'value': None, 'error': error, 'diagnostic': diagnostic}


def detail_attempt(operation):
    result = operation_attempt(operation)
    if result['diagnostic']['outcome'] == 'failure':
        return result
    value = result['value']
    if isinstance(value, dict) and value.get('modal_capture_status') in ('captured', 'confirmed_optionless'):
        return result
    if not isinstance(value, dict) or value.get('modal_capture_status') != 'failed':
        return {'value': None, 'error': RuntimeError('Invalid Toast detail result; checkpoint saved'),
                'diagnostic': {'outcome': 'failure', 'kind': 'toast_invalid_detail_result', 'retryable': False}}
    # Validation/dialog misses keep Toast's deferred, per-item failure policy.
    return {'value': value, 'item_failure': True,
            'diagnostic': {'outcome': 'failure', 'kind': 'toast_item_capture_failed', 'retryable': False}}


def describe_attempt(result):
    return result['diagnostic']
