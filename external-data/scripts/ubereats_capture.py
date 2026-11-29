"""Verified Uber Eats request contexts, ID-based inventory, and modifier trees."""
from __future__ import annotations

import base64
import copy
import json
import math
import time
import uuid
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

import requests

from parse_ubereats_jsonld import merge_id_ratings
from menu_capture_storage import atomic_json as save_json
from menu_browser_interactions import poll_until, scroll_into_view

MODE_STATE_JS = r'''(() => ({url:location.href,selected:[...document.querySelectorAll('[data-testid^="modality-option-"]')].filter(e=>e.getAttribute('aria-checked')==='true').map(e=>e.getAttribute('data-testid').replace('modality-option-','')),offered:[...document.querySelectorAll('[data-testid^="modality-option-"]')].filter(e=>e.getAttribute('aria-disabled')!=='true').map(e=>e.getAttribute('data-testid').replace('modality-option-',''))}))()'''
BOOTSTRAP_JS = r'''(() => {const e=document.getElementById('__REACT_QUERY_STATE__');if(!e)return null;const d=JSON.parse(decodeURIComponent(e.textContent.trim()).replace(/\\u0022/g,'"'));return d.queries.filter(q=>Array.isArray(q.queryKey)&&q.queryKey[0]==='getStoreV1').map(q=>({queryKey:q.queryKey,data:q.state.data}));})()'''

MODE_TARGET_JS = r'''(() => {
 const e=document.querySelector(SELECTOR);
 if(!e)return {found:false};
 const r=e.getBoundingClientRect(),h=innerHeight;
 return {found:r.width>0&&r.height>0,visible:r.top>=0&&r.bottom<=h,
   direction:r.top<0?'up':'down',amount:Math.max(80,Math.min(h*.7,Math.abs(r.top-h*.3)))};
})()'''


class CaptureReadError(RuntimeError):
    """Uber Eats read failure with an explicit adapter-owned retry policy."""
    def __init__(self,message,*,kind,retryable=False,recovery_required=False,http_status=None):
        super().__init__(message)
        self.kind=kind
        self.retryable=retryable
        self.recovery_required=recovery_required
        self.http_status=http_status


def store_id_from_url(url):
    parsed = urlsplit(url)
    if parsed.hostname not in ('www.ubereats.com', 'ubereats.com'):
        raise ValueError('Expected an Uber Eats store URL')
    parts = parsed.path.strip('/').split('/')
    try:
        token = parts[parts.index('store') + 2]
        try:
            return str(uuid.UUID(token))
        except ValueError:
            return str(uuid.UUID(bytes=base64.urlsafe_b64decode(token + '=' * (-len(token) % 4))))
    except (ValueError, IndexError) as exc:
        raise ValueError('Cannot determine restaurant identity from store URL') from exc


def mode_path(path, mode):
    if mode not in ('pickup', 'delivery'):
        raise ValueError('An explicit pickup or delivery mode is required')
    path = Path(path)
    return path.parent / mode / path.name


def select_mode(client, tab, mode, dismiss):
    wanted = mode.upper()
    if mode not in ('pickup', 'delivery'):
        raise ValueError('An explicit pickup or delivery mode is required')
    clicked = False
    settled = 0
    def inspect():
        nonlocal clicked, settled
        dismiss(client, tab)
        state = client.evaluate(tab, MODE_STATE_JS)
        if not isinstance(state, dict):
            raise RuntimeError('Cannot inspect Uber Eats order mode')
        if state.get('selected') == [wanted]:
            settled += 1
        else:
            settled = 0
            if not clicked and wanted in state.get('offered', []):
                selector='[data-testid="modality-option-' + wanted + '"]'
                scroll_into_view(client,tab,
                    lambda: client.evaluate(tab,MODE_TARGET_JS.replace('SELECTOR',json.dumps(selector))),
                    max_scrolls=24,before_probe=lambda: dismiss(client,tab))
                client.click(tab,selector)
                clicked = True
        return state
    result=poll_until(inspect,ready=lambda state: settled>=5,
                      timeout_s=16,poll_s=.25,max_attempts=64)
    if result.ready:return result.value
    raise RuntimeError('Uber Eats order mode did not settle to ' + mode)


def bootstrap_context(queries, expected_id, mode):
    if not isinstance(queries, list):
        raise RuntimeError('Uber Eats store bootstrap is unavailable')
    candidates = [q for q in queries if q.get('data', {}).get('uuid') == expected_id
                  and len(q.get('queryKey', [])) >= 3
                  and isinstance(q['queryKey'][1], dict)
                  and q['queryKey'][1].get('storeUuid') == expected_id
                  and q['queryKey'][1].get('diningMode') == mode.upper()]
    if len(candidates) != 1:
        raise RuntimeError('Store bootstrap identity/mode mismatch or ambiguity')
    query = candidates[0]['queryKey']
    global_context = query[2]
    if not isinstance(global_context, dict) or global_context.get('diningMode') != mode.upper():
        raise RuntimeError('Store request and page dining modes disagree')
    body = copy.deepcopy(query[1])
    if not isinstance(body.get('time'), dict) or not body['time']:
        raise RuntimeError('Store request has no explicit order-time context')
    if global_context.get('deliveryTime') != body['time']:
        raise RuntimeError('Store request and page order times disagree')
    return {'order_mode': mode, 'store_uuid': expected_id, 'request_body': body,
            'query_key': query, 'verification_basis': 'selected_ui_and_reloaded_bootstrap_and_fresh_request'}


def post_read(client, tab, endpoint, body):
    if endpoint not in ('getStoreV1', 'getMenuItemV1'):
        raise ValueError('Unsupported read endpoint')
    expression = r'''(async()=>{
      let r;
      try{r=await fetch('/_p/api/ENDPOINT',{method:'POST',headers:{'content-type':'application/json','x-csrf-token':'x'},credentials:'include',body:JSON.stringify(BODY),signal:AbortSignal.timeout(25000)});}
      catch(e){return {read_error:e.name==='AbortError'||e.name==='TimeoutError'?'request_timeout':'network_fetch_error'};}
      try{return {http_status:r.status,body:await r.json()};}
      catch(e){return {http_status:r.status,read_error:e.name==='AbortError'||e.name==='TimeoutError'?'request_timeout':'response_not_json'};}
    })()'''
    try:
        result = client.evaluate(tab, expression.replace('ENDPOINT', endpoint).replace('BODY', json.dumps(body)))
    except requests.RequestException as error:
        raise CaptureReadError(endpoint+' browser transport failure',kind='browser_transport_error',
                               retryable=True,recovery_required=True) from error
    if not isinstance(result,dict):
        raise CaptureReadError(endpoint+' invalid browser result',kind='invalid_browser_response',
                               retryable=True,recovery_required=True)
    status=result.get('http_status')
    if result.get('read_error') in ('network_fetch_error','request_timeout') and status in (None,200):
        raise CaptureReadError(endpoint+' '+result['read_error'],kind=result['read_error'],retryable=True,http_status=status)
    if type(status) is not int or status!=200:
        raise CaptureReadError(endpoint+' HTTP failure',kind='http_error',http_status=status,
                               retryable=type(status) is int and (status in (408,429) or status>=500))
    if result.get('read_error'):
        raise CaptureReadError(endpoint+' response was not JSON',kind='response_not_json',http_status=status)
    payload = result.get('body')
    if not isinstance(payload, dict) or payload.get('status') != 'success' or not isinstance(payload.get('data'), dict):
        raise CaptureReadError(endpoint+' returned an unsuccessful/missing data payload',
                               kind='unsuccessful_payload',http_status=status)
    return {'endpoint': endpoint, 'request_body': copy.deepcopy(body), 'response': result}


def read_store(client, tab, context):
    if context['request_body'].get('diningMode') != context['order_mode'].upper():
        raise RuntimeError('Store request mode mismatch')
    state = client.evaluate(tab, MODE_STATE_JS)
    if not isinstance(state, dict) or state.get('selected') != [context['order_mode'].upper()]:
        raise RuntimeError('UI order mode changed during capture')
    result = post_read(client, tab, 'getStoreV1', context['request_body'])
    if result['response']['body']['data'].get('uuid') != context['store_uuid']:
        raise RuntimeError('Store response identity mismatch')
    return result


def verified_context(client, tab, url, mode, dismiss):
    expected = store_id_from_url(url)
    select_mode(client, tab, mode, dismiss)
    # Embedded scripts are snapshots of the original navigation. Reload the
    # selected UI URL to get an acknowledged current mode/time, not stale state.
    client.refresh(tab)
    client.wait(tab, 1000)
    select_mode(client, tab, mode, dismiss)
    queries = client.evaluate(tab, BOOTSTRAP_JS)
    context = bootstrap_context(queries, expected, mode)
    result = read_store(client, tab, context)
    return context, result


def finite_price(value):
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def inventory(store, mode):
    """Only declared menu sections; ignore recommendation catalogs outside them."""
    errors = []
    result = []
    expected = set()
    seen_sections = set()
    if store.get('shouldRenderAllItems') is not True:
        errors.append('server_does_not_confirm_all_items_loaded')
    paging = store.get('catalogSectionPagingInfo')
    if not isinstance(paging, dict) or any(v for k, v in paging.items() if k != 'isFirstPage'):
        errors.append('unknown_or_pending_store_pagination')
    menus = store.get('sections')
    catalogs = store.get('catalogSectionsMap')
    if not isinstance(menus, list) or not menus or not isinstance(catalogs, dict):
        raise RuntimeError('Store inventory is missing declared menus/catalogs')
    for menu in menus:
        menu_id = menu.get('uuid')
        declared = menu.get('subsectionUuids')
        sections = catalogs.get(menu_id)
        if not isinstance(declared, list) or not isinstance(sections, list):
            errors.append('missing_declared_menu:' + str(menu_id));continue
        mapped = {s.get('catalogSectionUUID'): s for s in sections if isinstance(s, dict)}
        if len(mapped) != len(sections):errors.append('duplicate_catalog_section_ids')
        for sid in declared:
            expected.add((menu_id, sid))
            section = mapped.get(sid)
            if not section:
                errors.append('missing_category:' + str(sid));continue
            seen_sections.add((menu_id, sid))
            payload = section.get('payload', {})
            if payload.get('type') != 'standardItemsPayload':
                errors.append('unsupported_category_payload:' + str(sid));continue
            data = payload.get('standardItemsPayload')
            if not isinstance(data, dict) or data.get('sectionUUID') != menu_id:
                errors.append('category_identity_mismatch:' + str(sid));continue
            title = data.get('title', {}).get('text')
            if not isinstance(title, str) or not title.strip():
                errors.append('missing_category_title:' + str(sid));continue
            if data.get('paginationEnabled') is not False:
                errors.append('category_paginated_or_unknown:' + str(sid))
            entries = data.get('catalogItems')
            if not isinstance(entries, list):
                errors.append('missing_category_items:' + str(sid));continue
            if title.strip().casefold() == 'featured items':
                continue
            parsed = []
            seen_ids = set()
            for item in entries:
                identity = item.get('uuid')
                if (not isinstance(identity, str) or not identity or identity in seen_ids
                        or item.get('sectionUuid') != menu_id or item.get('subsectionUuid') != sid
                        or not isinstance(item.get('title'), str) or not item['title'].strip()
                        or not finite_price(item.get('price'))):
                    errors.append('invalid_or_duplicate_item:' + str(identity));continue
                seen_ids.add(identity)
                parsed.append({'platform_item_id': identity, 'name': item['title'],
                               'description': item.get('itemDescription') or '',
                               'price_minor_units': item['price'],
                               'price': str(Decimal(str(item['price'])) / 100),
                               'price_text': item.get('priceTagline', {}).get('text'),
                               'currency': store.get('currencyCode'), 'order_mode': mode,
                               'section_uuid': menu_id, 'subsection_uuid': sid,
                               'has_customizations': item.get('hasCustomizations'),
                               'is_available': item.get('isAvailable'), 'is_sold_out': item.get('isSoldOut')})
            result.append({'name': title.strip(), 'platform_section_id': sid, 'menu_uuid': menu_id, 'items': parsed})
        extra = set(mapped) - set(declared)
        if extra:errors.append('undeclared_catalog_sections:' + ','.join(sorted(extra)))
    count = sum(len(s['items']) for s in result)
    if not count:errors.append('empty_inventory')
    if not store.get('currencyCode'):errors.append('missing_currency')
    return result, {'complete': not errors, 'errors': sorted(set(errors)), 'item_occurrences': count,
                    'unique_item_ids': len({i['platform_item_id'] for s in result for i in s['items']}),
                    'declared_categories': len(expected), 'loaded_categories': len(seen_sections)}


def signature(sections):
    return sorted((s['menu_uuid'], s['platform_section_id'], i['platform_item_id'], i['name'],
                   str(i['price_minor_units']), i['description'], i['currency'],
                   i['is_available'], i['is_sold_out'], i['has_customizations'])
                  for s in sections for i in s['items'])


def check_coverage(sections, cards):
    expected = {(s['name'], i['platform_item_id']) for s in sections for i in s['items']}
    observed = {(c.get('section_name'), c.get('item_id')) for c in cards}
    missing = sorted(expected - observed)
    known = {i['platform_item_id'] for s in sections for i in s['items']}
    unexpected = sorted({c['item_id'] for c in cards if c.get('item_id')} - known)
    return {'complete': not missing and not unexpected,
            'missing_occurrences': [{'category': s, 'item_id': i} for s, i in missing],
            'unexpected_item_ids': unexpected}


def attach_ratings(sections, cards):
    by_id = {}
    for card in cards:
        if card.get('item_id'):by_id.setdefault(card['item_id'], []).append(card)
    for section in sections:
        for item in section['items']:
            copies = by_id.get(item['platform_item_id'])
            if not copies:continue
            rating = merge_id_ratings(copies)
            for key in ('like_percent', 'like_review_count', 'featured_rank'):
                if rating.get(key) is not None:item[key] = rating[key]
            item['is_popular'] = bool(rating.get('is_popular'))
            item['in_featured_carousel'] = bool(rating.get('in_featured_carousel'))
            item['ratings_link_method'] = 'item_id'


def normalize_options(data, currency):
    """Validate every returned child branch; retain all raw group/option fields."""
    if not isinstance(data.get('customizationsList'), list):
        raise RuntimeError('Missing modifier tree; not an optionless result')
    if data.get('customizationDetailsItems'):
        raise RuntimeError('Unsupported alternate customization details')
    if not finite_price(data.get('price')):
        raise RuntimeError('Missing/nonfinite item base price')
    groups = []
    def walk(raw_groups, parent_key=None, parent_option=None, path=()):
        if not isinstance(raw_groups, list):raise RuntimeError('Malformed child modifier list')
        seen = set()
        for index, raw in enumerate(raw_groups):
            if not isinstance(raw, dict) or not raw.get('uuid') or not isinstance(raw.get('options'), list):
                raise RuntimeError('Malformed modifier group')
            if not isinstance(raw.get('title'), str) or not raw['title'].strip():
                raise RuntimeError('Missing modifier group title')
            if raw['uuid'] in seen:raise RuntimeError('Duplicate sibling modifier group')
            seen.add(raw['uuid'])
            for bound in ('minPermitted', 'maxPermitted'):
                if not isinstance(raw.get(bound), int) or isinstance(raw[bound], bool) or raw[bound] < 0:
                    raise RuntimeError('Missing/invalid modifier selection bounds')
            if raw['minPermitted'] > raw['maxPermitted']:raise RuntimeError('Inconsistent selection bounds')
            if raw['minPermitted'] and not raw['options']:raise RuntimeError('Required group has no options')
            key = '/'.join((*path, str(index) + ':' + raw['uuid']))
            group = {**copy.deepcopy(raw), 'group_key': key, 'group': raw.get('title'),
                     'platform_group_id': raw['uuid'],
                     'parent_group_key': parent_key, 'parent_option_id': parent_option,
                     'required': raw['minPermitted'] > 0, 'min_select': raw['minPermitted'],
                     'max_select': raw['maxPermitted'], 'options': []}
            groups.append(group)
            option_ids = set()
            for option in raw['options']:
                if (not isinstance(option, dict) or not option.get('uuid') or option['uuid'] in option_ids
                        or not finite_price(option.get('price')) or not isinstance(option.get('childCustomizationList'), list)):
                    raise RuntimeError('Malformed modifier option or unresolved child branch')
                option_ids.add(option['uuid'])
                if (not isinstance(option.get('title'), str) or not option['title'].strip()
                        or not finite_price(option.get('defaultQuantity')) or option['defaultQuantity'] < 0):
                    raise RuntimeError('Missing option title/default quantity')
                parsed = {**copy.deepcopy(option), 'id': option['uuid'], 'platform_option_id': option['uuid'],
                          'name': option.get('title'), 'currency': currency,
                          'price_minor_units': option['price'], 'price_cents': option['price'],
                          'price_unit': 'minor_units', 'price_basis': 'api_price_component'}
                parsed.pop('childCustomizationList')
                before = len(groups)
                walk(option['childCustomizationList'], key, option['uuid'], (*path, key.split('/')[-1], option['uuid']))
                parsed['child_group_keys'] = [g['group_key'] for g in groups[before:] if g['parent_group_key'] == key and g['parent_option_id'] == option['uuid']]
                group['options'].append(parsed)
    walk(data['customizationsList'])
    return groups


def capture_options(client, tab, context, item, allowed_contexts=None):
    body = {'storeUuid': context['store_uuid'], 'sectionUuid': item['section_uuid'],
            'subsectionUuid': item['subsection_uuid'], 'menuItemUuid': item['platform_item_id'],
            'diningMode': context['order_mode'].upper(), 'time': context['request_body']['time'],
            'cbType': 'EATER_ENDORSED', 'isEditFlow': False}
    result = post_read(client, tab, 'getMenuItemV1', body)
    return result, validate_item_response(result, context, item, allowed_contexts)


def validate_item_response(result, context, item, allowed_contexts=None):
    if not isinstance(result, dict):
        raise RuntimeError('Malformed item response receipt')
    body = result.get('request_body') or {}
    if not isinstance(body, dict):
        raise RuntimeError('Malformed item request receipt')
    if (result.get('endpoint') != 'getMenuItemV1' or body.get('storeUuid') != context['store_uuid']
            or body.get('diningMode') != context['order_mode'].upper()
            or body.get('time') != context['request_body']['time']
            or body.get('menuItemUuid') != item['platform_item_id']
            or body.get('sectionUuid') != item['section_uuid'] or body.get('subsectionUuid') != item['subsection_uuid']):
        raise RuntimeError('Item request identity/mode/time mismatch')
    response = result.get('response') or {}
    if not isinstance(response, dict):
        raise RuntimeError('Malformed item response envelope')
    payload = response.get('body') or {}
    if not isinstance(payload, dict):
        raise RuntimeError('Malformed item response body')
    if response.get('http_status') != 200 or payload.get('status') != 'success' or not isinstance(payload.get('data'), dict):
        raise RuntimeError('Unsuccessful cached item response')
    data = payload['data']
    allowed = allowed_contexts or {(item['section_uuid'], item['subsection_uuid'])}
    if (data.get('uuid') != item['platform_item_id']
            or (data.get('sectionUuid'), data.get('subsectionUuid')) not in allowed):
        raise RuntimeError('Item response identity/context mismatch')
    if not data.get('customizationsList') and (data.get('hasCustomizations') or item.get('has_customizations')):
        raise RuntimeError('Customization indicator conflicts with empty modifier tree')
    return normalize_options(data, item['currency'])
