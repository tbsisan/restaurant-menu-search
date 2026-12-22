"""Grubhub failure classification and verified browser-context restoration."""
from urllib.parse import urlsplit

import requests

from grubhub_options import complete_capture
from grubhub_options_api import ApiCaptureError
from grubhub_order_mode import select_order_mode
from menu_capture_control import Pacing


def capture_attempt(operation):
    try:
        return operation()
    except (requests.RequestException, RuntimeError) as error:
        diagnostic={'outcome':'failure','kind':'option_capture_error','retryable':False}
        if isinstance(error,ApiCaptureError):
            diagnostic.update(kind=error.kind,retryable=error.retryable,recovery_required=error.recovery_required)
            if error.http_status is not None:diagnostic['http_status']=error.http_status
        elif isinstance(error,requests.RequestException):
            diagnostic.update(kind='browser_transport_error',retryable=True,recovery_required=True)
        return {'status':'failed','error':type(error).__name__+': '+str(error),'capture_failure':diagnostic}


def describe_attempt(outcome):
    if complete_capture(outcome):
        return {'outcome':'success','retryable':False}
    return outcome.get('capture_failure') or {
        'outcome':'failure','kind':'option_capture_incomplete' if outcome.get('status')!='failed' else 'option_capture_error',
        'retryable':False,
    }


def restaurant_identity(url):
    parsed=urlsplit(url)
    parts=parsed.path.strip('/').split('/')
    if (parsed.hostname in ('www.grubhub.com','grubhub.com') and len(parts)>=3
            and parts[0]=='restaurant' and parts[2].isdigit()):
        return parts[2]
    return None


def recover_detail_context(client,tab,url,mode,lat,lon,timezone,pacing=None,*,allow_closed_preorder=False):
    """Restore only this capture's restaurant, proxy route and explicit mode.

    Never adopt an unrelated tab or treat a failed tab lookup as a missing tab.
    New tabs use the shared client's browser-egress verification before target
    navigation. Refreshing clears stale scheduling/menu request templates.
    """
    identity=restaurant_identity(url)
    if not identity or mode not in ('pickup','delivery') or not client.proxy:
        return None
    pacing=pacing if pacing is not None else Pacing({'recovery_render':2})
    created=None
    try:
        existing=client.current_tab()
        if existing:
            if existing!=tab or restaurant_identity(client.evaluate(existing,'location.href'))!=identity:
                return None
            restored=existing
            client.refresh(restored)
        else:
            restored=created=client.open_tab(url,lat,lon,timezone)
            if not client.route_verified:
                raise RuntimeError('Recovered browser route was not verified')
        client.wait(restored,timeout_ms=15000)
        pacing.pause('recovery_render')
        if restaurant_identity(client.evaluate(restored,'location.href'))!=identity:
            raise RuntimeError('Recovered Grubhub restaurant mismatch')
        if allow_closed_preorder:
            try:
                select_order_mode(client,restored,mode,allow_closed_preorder=True)
            except TypeError:
                select_order_mode(client,restored,mode)
        else:
            select_order_mode(client,restored,mode)
        if restaurant_identity(client.evaluate(restored,'location.href'))!=identity:
            raise RuntimeError('Grubhub restaurant changed while restoring mode')
        return restored
    except (requests.RequestException,RuntimeError,ValueError):
        if created:
            client.close_tab(created)
        return None
