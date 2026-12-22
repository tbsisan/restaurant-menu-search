"""Uber Eats detail failure policy and restoration of a frozen pricing context."""
import requests

import ubereats_capture as capture


class ContextRestorationError(RuntimeError):
    pass


def capture_attempt(operation):
    try:
        result,groups=operation()
        return {'ok':True,'result':result,'groups':groups}
    except Exception as error:
        diagnostic={'outcome':'failure','kind':'item_validation_error','retryable':False}
        if isinstance(error,capture.CaptureReadError):
            diagnostic.update(kind=error.kind,retryable=error.retryable,recovery_required=error.recovery_required)
            if error.http_status is not None:diagnostic['http_status']=error.http_status
        elif isinstance(error,requests.RequestException):
            diagnostic.update(kind='browser_transport_error',retryable=True,recovery_required=True)
        return {'ok':False,'error':type(error).__name__+': '+str(error),'diagnostic':diagnostic}


def describe_attempt(outcome):
    return {'outcome':'success','retryable':False} if outcome['ok'] else outcome['diagnostic']


def recover_detail_context(client,tab,url,mode,lat,lon,timezone,context,sections,dismiss):
    """Reverify the exact frozen mode/time/page context and complete inventory.

    Never switch a queue's receipt keys to a new pricing context mid-capture.
    A missing owned tab may reopen only through the proxy-verifying client;
    unrelated tabs are not adopted, refreshed or closed.
    """
    if not client.proxy or mode not in ('pickup','delivery') or context['order_mode']!=mode:
        return None
    identity=capture.store_id_from_url(url)
    if identity!=context['store_uuid']:return None
    is_sched_fallback = (
        context.get('verification_basis') == 'closed_store_scheduled_fallback'
        and bool(context.get('scheduled_url'))
    )
    target_url = context['scheduled_url'] if is_sched_fallback else url
    created=None
    try:
        existing=client.current_tab()
        if existing:
            if existing!=tab or not client.route_verified:return None
            if capture.store_id_from_url(client.evaluate(existing,'location.href'))!=identity:return None
            restored=existing
        else:
            restored=created=client.open_tab(target_url,lat,lon,timezone)
            if not client.route_verified:
                raise ContextRestorationError('Recovered Uber Eats proxy route was not verified')
        if is_sched_fallback:
            capture.select_mode(client,restored,mode,dismiss)
            store=capture.read_store(client,restored,context)
            fresh=context
        else:
            fresh,store=capture.verified_context(client,restored,url,mode,dismiss)
            if fresh!=context:
                raise ContextRestorationError('Uber Eats request/page pricing or order-time context changed during recovery')
        if (store['request_body']!=context['request_body'] or
                store['response']['body']['data'].get('uuid')!=identity):
            raise ContextRestorationError('Uber Eats recovered store response identity/context mismatch')
        current,checks=capture.inventory(store['response']['body']['data'],mode)
        if not checks['complete'] or capture.signature(current)!=capture.signature(sections):
            raise ContextRestorationError('Uber Eats inventory changed or became incomplete during recovery')
        if capture.store_id_from_url(client.evaluate(restored,'location.href'))!=identity:
            raise ContextRestorationError('Uber Eats restaurant changed during recovery')
        return restored,store
    except BaseException:
        if created:client.close_tab(created)
        raise
