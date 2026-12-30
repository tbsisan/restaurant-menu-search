"""BeyondMenu failure policy over shared bounded capture/recovery control."""
import requests

from beyondmenu_catalog import CatalogError, CatalogNotReady
from beyondmenu_fulfillment import FulfillmentError, OrderingUnavailable
from beyondmenu_options import OptionsError
from camoufox_rest_client import ProxyVerificationError
from menu_browser_interactions import InteractionError
from menu_capture_control import Pacing, run_capture

MAX_OPEN_ATTEMPTS = 3
MAX_DETAIL_ATTEMPTS = 2
# Conservative continuation after a headed run hit HTTP429 at 1–2.6s.
# This is not a measured universal limit; see scraper-policy-review entry 48.
OPTIONS_REQUEST_DELAY = (4., 7.)
DELAYS = {'retry': (1., 2.), 'open_retry': (4., 7.)}


class BackendError(RuntimeError):
    pass


class BrowserRequestError(RuntimeError):
    """A failed same-session read request, not a parser or input failure."""
    def __init__(self, status=None, *, artifact=None, retry_after=None):
        super().__init__('BeyondMenu browser data request failed')
        self.status, self.artifact = status, artifact
        self.retry_after = retry_after if isinstance(retry_after,str) and len(retry_after)<=128 else None


def classify(error, phase):
    diagnostic = {'outcome': 'failure', 'retryable': False, 'recovery_required': False,
                  'error_type': type(error).__name__}
    if isinstance(error, ProxyVerificationError):
        diagnostic['kind'] = 'proxy_verification_error'
    elif isinstance(error, OrderingUnavailable):
        diagnostic.update(kind='ordering_unavailable', reason=str(error))
        if getattr(error, 'menu_error', None):
            diagnostic['unavailable_menu_error'] = error.menu_error
    elif isinstance(error, FulfillmentError):
        diagnostic['kind'] = 'fulfillment_unverified'
    elif isinstance(error, OptionsError):
        diagnostic.update(kind='unsupported_menu_structure' if str(error).startswith('unsupported_') else 'options_rejected', reason=str(error))
    elif isinstance(error, CatalogNotReady):
        diagnostic['kind'] = 'inventory_incomplete'
    elif isinstance(error, CatalogError):
        diagnostic['kind'] = 'catalog_rejected'
    elif isinstance(error, BackendError):
        diagnostic['kind'] = 'backend_unavailable'
    elif isinstance(error, InteractionError):
        diagnostic['kind'] = 'interaction_unverified'
    elif isinstance(error, (requests.RequestException, BrowserRequestError)):
        status = error.status if isinstance(error, BrowserRequestError) else (
            error.response.status_code if error.response is not None else None)
        diagnostic.update(kind='browser_transport_error', http_status=status)
        if status in (401,403):diagnostic['kind']='browser_access_denied'
        if status==429:
            # Checkpoint and stop the route. Immediate reload/settings input
            # increases traffic and can obscure the original rate-limit error.
            diagnostic['kind']='browser_rate_limited'
            if getattr(error,'retry_after',None) is not None:diagnostic['retry_after']=error.retry_after
        diagnostic['retryable'] = (isinstance(status, int) and 500 <= status < 600 or
            status is None and isinstance(error, (BrowserRequestError, requests.ConnectionError, requests.Timeout)))
        # No automatic repeat of mode/settings/blocker input, even on 504.
        if phase in ('fulfillment', 'blocker'): diagnostic['retryable'] = False
        diagnostic['recovery_required'] = diagnostic['retryable'] and phase == 'detail'
    else:
        raise TypeError('Unclassified BeyondMenu failure') from error
    artifact = getattr(error, 'artifact', None)
    if artifact is not None: diagnostic['artifact'] = artifact
    return diagnostic


def attempt(operation, phase):
    try:
        return {'value': operation(), 'diagnostic': {'outcome': 'success', 'retryable': False}}
    except (requests.RequestException, ProxyVerificationError, CatalogError, OptionsError,
            InteractionError, BackendError, BrowserRequestError) as error:
        return {'error': error, 'diagnostic': classify(error, phase)}


def execute(operation, checkpoint, *, phase, max_attempts=MAX_DETAIL_ATTEMPTS, pacing=None, recover=None):
    """Disk failures, interrupts and unknown programming errors are never retried."""
    result = run_capture(lambda: attempt(operation, phase), lambda packet: packet['diagnostic'],
        checkpoint, max_attempts=max_attempts, pacing=pacing or Pacing({'retry': DELAYS['retry']}), recover=recover)
    if 'error' in result.value: raise result.value['error']
    return result.value['value']
