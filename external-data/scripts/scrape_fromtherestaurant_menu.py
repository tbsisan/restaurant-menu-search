#!/usr/bin/env python3
"""Capture read-only FOX Ordering catalog/details in an owned Camoufox session."""
from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import signal
import uuid
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from fromtherestaurant_contract import FoxError, FoxTarget, PROVIDER, SOURCE_SCHEMA, iid, pickup_context, route
from fromtherestaurant_data import catalog, detail
from fromtherestaurant_lifecycle import context_fresh, coverage, prepare_work, remember, side
from menu_capture_control import Pacing, run_capture
from menu_capture_storage import atomic_json, atomic_write, capture_lock
from menu_observation_history import digest, record_observation
from scrape_network_policy import require_capture_proxy

DEFAULT_AGE = 12.0
DEFAULT_SERVER = 'http://localhost:9377'
TIMEZONE = 'America/Detroit'
RETRYABLE = {'browser_transport', 'source_transient'}
BROWSER_FAILURES = {'browser_transport', 'browser_unavailable', 'proxy_unverified'}

READ = """(async () => {
  const target = new URL(URL_VALUE, location.href);
  if (target.origin !== location.origin) throw Error("cross-origin document");
  const response = await fetch(target.href, {method:"GET", credentials:"same-origin",
    redirect:"manual", cache:"no-store"});
  return {url:response.url, status:response.status, type:response.type,
    html:response.ok ? await response.text() : ""};
})()"""

# Current FOX pages expose no pre-cart fulfillment state. Recognize only explicit
# selected native state and an accepted timing label. With neither, keep preview evidence.
NATIVE_CONTEXT = r"""(() => {
  const visible = node => node.getClientRects().length && getComputedStyle(node).visibility === 'visible'
    && !node.closest('[inert],[aria-hidden=true]');
  const selected = [...document.querySelectorAll('[aria-checked=true],[aria-selected=true],[aria-pressed=true],input:checked')]
    .filter(visible).map(node => (node.getAttribute('aria-label') || node.labels?.[0]?.innerText
      || node.innerText || '').trim().replace(/\s+/g, ' '));
  return {mode:selected.find(value => /^(pickup|pick up|takeout|delivery)$/i.test(value)) || '',
    timing:selected.find(value => /^(asap|as soon as possible|scheduled)$/i.test(value)) || '',
    scheduled:[...document.querySelectorAll('time[datetime]')].filter(node => visible(node) && node.closest('[aria-label="Pickup time"]'))
      .map(node => node.getAttribute('datetime'))};
})()"""


def utc():
    return datetime.now(timezone.utc).isoformat()


def save_document(output, markup):
    """Store only public source DOM used by the parser and diagnostic headings."""
    page = BeautifulSoup(markup, 'html.parser')
    for element in page.select('script, style, link, meta, iframe, textarea, .side-cart, #rightCol, '
                               'form:has(input[type=password]), a[href*="/checkout/"]'):
        if element.parent is not None:
            element.decompose()
    for element in page.select('input'):
        if element.get('name') not in ('iid', 'qty', 'category', 'op') and not (element.get('name') or '').startswith('o_'):
            element.decompose()
    for element in page.find_all():
        for key in list(element.attrs):
            if key.startswith('on') or any(word in key for word in ('token', 'secret', 'session', 'credential')):
                del element.attrs[key]
    data = str(page).encode()
    checksum = hashlib.sha256(data).hexdigest()
    path = side(output, 'source').with_suffix('') / (checksum + '.html')
    if path.exists() and path.read_bytes() == data:
        return {'path': str(path.resolve()), 'sha256': checksum}
    return atomic_write(path, data)


def fetch_document(client, tab, url, *, kind):
    try:
        response = client.evaluate(tab, READ.replace('URL_VALUE', json.dumps(url)), timeout=45)
    except requests.RequestException as exc:
        raise FoxError('browser_transport') from exc
    if not isinstance(response, dict):
        raise FoxError('unsupported_response')
    status = response.get('status')
    if status in (408, 429, 500, 502, 503, 504):
        raise FoxError('source_transient', str(status))
    if status == 404 or status == 410:
        raise FoxError('unavailable_document', str(status))
    if response.get('type') == 'opaqueredirect' or status in (301, 302, 303, 307, 308):
        raise FoxError('redirected_document')
    if status != 200 or not isinstance(response.get('html'), str):
        raise FoxError('unsupported_response', str(status))
    if route(response['url'], kind=kind) != route(url, kind=kind):
        raise FoxError('document_scope_mismatch')
    return response


def observe(output, target, snapshot, context, started_at, run_id, *, complete):
    cards = [{'item_id': key, 'category_ids': row['category_ids'], 'fields': {
        'name': row['name'], 'description': row['description'], 'price_cents': row['price_cents'],
        'availability': row['availability']}} for key, row in snapshot['items'].items()]
    record_observation(side(output, 'observations'), scope={'provider': PROVIDER, 'restaurant_id': target.key,
        'source_url': target.url, 'order_mode': 'pickup'}, items=cards,
        categories={key: row['name'] for key, row in snapshot['categories'].items()},
        started_at=started_at, finished_at=utc(), timezone=TIMEZONE, context=context, complete=complete,
        stop_reason='catalog_parsed' if complete else 'pickup_unverified',
        warnings=[] if complete else ['preview_context'], observation_id=run_id)


def read_context(client, tab, requested):
    state = client.evaluate(tab, NATIVE_CONTEXT, timeout=12)
    if not isinstance(state, dict):
        raise FoxError('pickup_unverified')
    selected = state.get('mode', '').casefold()
    if selected not in ('pickup', 'pick up', 'takeout'):
        raise FoxError('pickup_unverified')
    timing = state.get('timing', '').casefold()
    if timing in ('asap', 'as soon as possible'):
        return pickup_context(mode='pickup', timing='asap', requested=requested, evidence='native_selected_asap')
    if timing == 'scheduled' and len(state.get('scheduled', [])) == 1:
        return pickup_context(mode='pickup', timing='scheduled', accepted_at=state['scheduled'][0], evidence='native_selected_schedule', requested=requested)
    raise FoxError('pickup_time_unverified')


def with_retry(load, report, output, pacing, max_attempts):
    def attempt():
        try:
            return load(), None
        except FoxError as error:
            return None, error
        except requests.RequestException:
            return None, FoxError('browser_transport')

    def describe(result):
        error = result[1]
        return {'outcome': 'failure', 'code': error.code, 'retryable': error.code in RETRYABLE} if error else {'outcome': 'success'}

    def checkpoint(_result, attempts):
        report.setdefault('requests', {}).update({report['phase']: attempts})
        atomic_json(side(output, 'attempt'), report)

    value, error = run_capture(attempt, describe, checkpoint, max_attempts=max_attempts, pacing=pacing).value
    if error:
        raise error
    return value


def capture(target, output, client, *, proxy_kind, run_id=None, item_id=None, requested=None,
            limit=1, max_attempts=2, request_delay=(1., 2.), retry_delay=(3., 6.),
            age=DEFAULT_AGE, require_headed=False, mean=1.0):
    if limit < 1 or max_attempts < 1 or not math.isfinite(age) or age <= 0 or not math.isfinite(mean) or mean <= 0:
        raise FoxError('invalid_capture_limits')
    if item_id is not None:
        iid(item_id)
    if requested not in (None, 'asap'):
        parsed = datetime.fromisoformat(requested)
        if parsed.utcoffset() is None:
            raise FoxError('pickup_time_unverified')
    run_id = run_id or uuid.uuid4().hex
    pacing = Pacing({'request': request_delay, 'retry': retry_delay})
    output = Path(output).resolve()
    report = {'schema_version': 1, 'provider': PROVIDER, 'source_schema': SOURCE_SCHEMA,
              'run_id': run_id, 'target': asdict(target), 'scope_key': target.key,
              'requested': requested, 'started_at': utc(), 'status': 'running', 'phase': 'initialization'}
    opened = False
    with capture_lock(str(output) + '.lock'):
        atomic_json(side(output, 'attempt'), report)
        try:
            require_capture_proxy(client.proxy, 'FOX Ordering')
            if proxy_kind not in ('static','datacenter'):
                raise FoxError('datacenter_proxy_required')
            health = requests.get(client.server + '/health', timeout=8).json()
            if health.get('backend') != 'official-camoufox' or (require_headed and health.get('headless') is not False):
                raise FoxError('browser_unavailable')
            report['headless'] = health.get('headless')
            report['phase'] = 'open'
            opened = True
            tab = client.open_tab(target.url, 42.33, -83.19, TIMEZONE)
            if not client.route_verified or not client.egress_evidence:
                raise FoxError('proxy_unverified')
            report['route'] = client.egress_evidence
            try:
                context = read_context(client, tab, requested)
                if not context_fresh(context):
                    raise FoxError('pickup_time_unverified')
                verified = True
            except FoxError as exc:
                if exc.code not in ('pickup_unverified', 'pickup_time_unverified'):
                    raise
                context = {'mode': 'unverified', 'requested_mode': 'pickup',
                           'timing': 'unverified', 'requested': requested, 'reason': exc.code}
                verified = False
            report['context'] = context
            report['phase'] = 'catalog'
            report['started_catalog_at'] = utc()

            def parse_catalog():
                result = fetch_document(client, tab, target.url, kind='menu')
                report['catalog_artifact'] = save_document(output, result['html'])
                return catalog(result['html'], result['url'], target)

            snapshot = with_retry(parse_catalog, report, output, pacing, max_attempts)
            report['catalog_digest'] = digest(snapshot)
            observe(output, target, snapshot, context, report['started_catalog_at'], run_id, complete=verified)
            eligible = {key: x for key, x in snapshot['items'].items() if x['availability'] != 'disabled'}
            if item_id is not None and item_id not in eligible:
                raise FoxError('item_unavailable')
            if verified:
                original, work, evidence, batch = prepare_work(output, target, context, snapshot,
                    report['catalog_artifact'], item_id=item_id, limit=limit, mean=mean, age=age, seed=run_id)
                report.update(coverage(work, eligible, evidence))
                report['selected_items'] = work['selected']
                report['attempted'] = 0
                atomic_json(side(output, 'attempt'), report)
            else:
                batch = [item_id] if item_id else list(eligible)[:limit]
                evidence = {}
            unverified = []
            for key in batch:
                report['phase'] = 'detail_' + key
                row = eligible[key]
                pacing.pause('request')

                def parse_detail():
                    result = fetch_document(client, tab, row['detail_url'], kind='item')
                    artifact = save_document(output, result['html'])
                    report.setdefault('detail_artifacts', {})[key] = artifact
                    parsed = detail(result['html'], result['url'], target, row)
                    return {'artifact': artifact, 'acquired_at': utc(), 'item_signature': digest(row), 'detail': parsed}

                receipt = with_retry(parse_detail, report, output, pacing, max_attempts)
                if verified:
                    remember(output, original, work, key, receipt)
                    if receipt['detail']['option_status'] == 'verified':
                        evidence[key] = receipt
                        report.update(coverage(work, eligible, evidence))
                    else:
                        unverified.append(key)
                    report['attempted'] += 1
                    atomic_json(side(output, 'attempt'), report)
                else:
                    evidence[key] = receipt
            if verified:
                if read_context(client, tab, requested) != context or not context_fresh(context):
                    raise FoxError('pickup_context_changed')
                report['phase'] = 'bookend'
                bookend = with_retry(parse_catalog, report, output, pacing, max_attempts)
                if read_context(client, tab, requested) != context or not context_fresh(context):
                    raise FoxError('pickup_context_changed')
                if digest(bookend) != digest(snapshot):
                    raise FoxError('catalog_changed_during_capture')
                work['bookend_artifact'] = report['catalog_artifact']
                atomic_json(side(output, 'checkpoint'), original)
                summary = coverage(work, eligible, evidence)
                if not evidence:
                    raise FoxError('options_unverified')
                report.update(**summary, unresolved_items=unverified,
                              status='complete' if summary['menu_complete'] else 'partial')
                artifact = atomic_json(output, {'schema_version': 1, 'run_id': run_id, 'target': asdict(target),
                    'source_schema': SOURCE_SCHEMA, 'context': context, 'catalog': snapshot, 'details': evidence,
                    'coverage': summary, 'bookend_artifact': work['bookend_artifact']})
                report['publication'] = artifact
                return 0
            report.update(status='preview', failure_kind=context['reason'], attempted=len(batch),
                          successful=0, preview_details=len(evidence), eligible_count=len(eligible),
                          batch_complete=False, menu_complete=False)
            atomic_json(side(output, 'preview'), {'schema_version': 1, 'run_id': run_id, 'target': asdict(target),
                'source_schema': SOURCE_SCHEMA, 'context': context, 'catalog': snapshot, 'details': evidence})
            return 2
        except KeyboardInterrupt:
            report.update(status='interrupted', failure_kind='interrupted')
            return 130
        except (ProxyVerificationError, requests.RequestException, OSError, ValueError, RuntimeError) as exc:
            if not isinstance(exc, FoxError):
                code = ('proxy_unverified' if isinstance(exc, ProxyVerificationError)
                        else 'browser_transport' if isinstance(exc, requests.RequestException) else 'capture_failed')
            else:
                code = exc.code
            report.update(status='failed', failure_kind=code)
            return 2
        finally:
            if opened:
                client.close_session()
            if report['status'] in ('failed', 'interrupted'):
                report.update(batch_complete=False, menu_complete=False)
            report['finished_at'] = utc()
            atomic_json(side(output, 'attempt'), report)
            print(f"FOX {report['status']} {report.get('failure_kind', '')}", flush=True)


def interrupt(*_args):
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('url')
    for key in ('name','street','city','postal-code','proxy-kind'):
        parser.add_argument('--' + key, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--user', default='fox-' + uuid.uuid4().hex[:10])
    parser.add_argument('--server', default=DEFAULT_SERVER)
    parser.add_argument('--item-id')
    parser.add_argument('--pickup-at')
    parser.add_argument('--require-headed', action='store_true')
    parser.add_argument('--limit', type=int, default=1)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, interrupt)
    target = FoxTarget(args.url, args.name, args.street, args.city, args.postal_code)
    return capture(target, args.output, CamoufoxRestClient(args.server, args.user, geo_mode='explicit-wins'),
                   proxy_kind=args.proxy_kind, item_id=args.item_id, requested=args.pickup_at,
                   limit=args.limit, require_headed=args.require_headed)


if __name__ == '__main__':
    raise SystemExit(main())
