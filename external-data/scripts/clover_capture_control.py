"""Clover failure policy; shared control owns retry/checkpoint/backoff ordering."""
from datetime import datetime, timezone

import requests

from camoufox_rest_client import ProxyVerificationError
from clover_catalog import CatalogError, CatalogNotReady, UnsupportedCatalogError
from menu_capture_control import Pacing
from menu_browser_interactions import InteractionError
from clover_fulfillment import FulfillmentError, OrderingUnavailable

MAX_ATTEMPTS = 2
DELAYS = {'retry': (1.0, 2.0), 'static_discovery': .25}


class BackendError(RuntimeError):
    pass


class BrowserResponseError(RuntimeError):
    pass


def classify(error):
    """Only known failures are retryable; never persist raw transport messages."""
    result = {'outcome':'failure', 'retryable':False, 'recovery_required':False,
              'error_type':type(error).__name__}
    if isinstance(error, ProxyVerificationError):
        result['kind'] = 'proxy_verification_error'
    elif isinstance(error, UnsupportedCatalogError):
        result.update(kind='unsupported_catalog', reason=str(error))
    elif isinstance(error, CatalogNotReady):
        result.update(kind='inventory_incomplete', reason=str(error))
    elif isinstance(error, CatalogError):
        result.update(kind='catalog_invalid', reason=str(error))
    elif isinstance(error, BackendError):
        result['kind'] = 'backend_unavailable'
    elif isinstance(error, BrowserResponseError):
        result['kind'] = 'browser_response_invalid'
    elif isinstance(error, OrderingUnavailable):
        result.update(kind='ordering_unavailable', reason=str(error),
                      observed_at=datetime.now(timezone.utc).isoformat())
    elif isinstance(error, FulfillmentError):
        result.update(kind='fulfillment_unverified',reason=str(error))
    elif isinstance(error, InteractionError):
        result.update(kind='browser_interaction_error', reason=str(error))
    elif isinstance(error, requests.RequestException):
        result['kind'] = 'browser_transport_error'
        if isinstance(error, requests.HTTPError):
            status = error.response.status_code if error.response is not None else None
            result['http_status'] = status
            result['retryable'] = status == 429 or (isinstance(status, int) and 500 <= status < 600)
            if status == 409:result['kind'] = 'profile_settings_conflict'
            elif status in (401, 403):result['kind'] = 'browser_access_denied'
        else:
            result['retryable'] = isinstance(error, (requests.ConnectionError, requests.Timeout))
        result['recovery_required'] = result['retryable']
    else:
        raise TypeError('Unclassified Clover operation failure') from error
    return result


def pacer():
    return Pacing(DELAYS)
