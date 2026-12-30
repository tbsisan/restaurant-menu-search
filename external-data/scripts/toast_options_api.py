"""Toast modifier trees through the verified official-browser GraphQL route.

The recipe was observed on 2026-11-09; see artifacts/toast-investigation-20261109.
Session values stay in memory. Persisted receipts contain only public identifiers,
query hashes and response data. No item dialogs or direct-network requests occur.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
import hashlib
import json
import math
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit
from uuid import UUID

import requests

import toast_app
from menu_capture_storage import atomic_write, read_artifact

METHOD = 'toast_graphql_v1'
SCHEMA_VERSION = 1
ENDPOINT = 'https://ws-api.toasttab.com/do-federated-gateway/v1/graphql'
CLIENT_VERSION = '4069'
NESTING_LEVEL = 10
OPERATIONS = (
    ('MenuItemDetails', 'f6a3d854d28ac2c8f48502354372a9a08cc63d2c'),
    ('doMenuItem', 'cb5e8dec3ff45dbb890034e6148859e5603f6086'),
)


class OptionsCaptureError(RuntimeError):
    def __init__(self, reason, *, artifact=None, fatal=False):
        # Only locally chosen reason codes, never browser headers or exceptions.
        super().__init__(reason)
        self.artifact = artifact
        self.fatal = fatal


CONTEXT_JS = r'''(() => {
  let apollo=null, ordering=null, session=null;
  for (const script of document.scripts) {
    const text=script.textContent || '';
    if (text.trimStart().startsWith('window.__APOLLO_STATE__')) {
      // More JavaScript assignments follow this JSON object. Decode the first
      // JSON value in Python, without evaluating the page's JavaScript.
      apollo=text.slice(text.indexOf('=')+1).trimStart();
    }
    const orderingMatch=text.match(/^\s*window\.__OO_STATE__\s*=\s*/m);
    if (orderingMatch) ordering=text.slice(orderingMatch.index+orderingMatch[0].length);
    const match=text.match(/\bvar\s+_session_id\s*=\s*['"]([^'"]+)['"]/);
    if (match) session=match[1];
  }
  return {source_url:location.href,apollo_state:ordering ? null : apollo,ordering_state:ordering,session_id:session,
    jsonld:[...document.querySelectorAll('script[type="application/ld+json"]')].map(s=>s.textContent)};
})()'''


def _guid(value):
    if not isinstance(value, str):
        raise ValueError('missing_uuid')
    try:
        return str(UUID(value))
    except (ValueError, AttributeError) as error:
        raise ValueError('invalid_uuid') from error


def _page_identity(url):
    parsed = urlsplit(url)
    match = re.match(r'^/(?:online|order)/([^/]+)(?:/|$)', parsed.path)
    if parsed.scheme != 'https' or not parsed.hostname or not match:
        raise ValueError('unsupported_order_page')
    return parsed.netloc.lower(), unquote(match[1])


def menu_page_identity(url):
    """Inventory also supports older branded /order pages without a slug."""
    parsed = urlsplit(url)
    if parsed.hostname == 'toast.app':
        slug = toast_app.order_slug(url)
        if not slug:
            raise ValueError('unsupported_toast_app_order_page')
        return 'toast.app', slug
    if (parsed.scheme == 'https' and parsed.hostname and parsed.hostname != 'order.toasttab.com'
            and re.match(r'^/order/item-[^/]+$', parsed.path)):
        return parsed.netloc.lower(), ''
    try:
        return _page_identity(url)
    except ValueError:
        parsed = urlsplit(url)
        if (parsed.scheme == 'https' and parsed.hostname and parsed.hostname != 'order.toasttab.com'
                and parsed.path.rstrip('/') == '/order'):
            return parsed.netloc.lower(), ''
        raise


def menu_structure(source_url, jsonld, *, allow_root_order=False, strict_ids=True):
    """One source-bound JSON-LD decoder for item options and inventory coverage."""
    identify = menu_page_identity if allow_root_order else _page_identity
    identity = identify(source_url)
    item_groups, sections, issues = {}, {}, []
    item_stores = set()
    roots = 0

    def identifier(value):
        if strict_ids:
            return _guid(value)
        if not isinstance(value, str) or not value.strip():
            raise ValueError('missing_menu_identifier')
        # DOM coverage treats stable IDs as opaque; GraphQL keeps its UUID rule.
        try:
            return _guid(value)
        except ValueError:
            return unquote(value)

    def visit(value, group=None, only_child=False):
        if isinstance(value, list):
            for child in value:
                visit(child, group, only_child)
        elif isinstance(value, dict):
            kind = value.get('@type')
            if kind == 'MenuSection':
                parent = group
                ident = urlsplit(value.get('@id', ''))
                if identify(value.get('@id', '')) != identity:
                    raise ValueError('menu_section_source_mismatch')
                group = {'group_id': identifier(ident.fragment), 'name': value.get('name')}
                old = sections.get(group['group_id'])
                if old is not None and old['name'] != group['name']:
                    issues.append('conflicting_section_names')
                section = sections.setdefault(group['group_id'], {**group, 'item_ids': []})
                if only_child and parent and old is None:
                    section['only_child_of'] = parent['group_id']
                elif old is not None:
                    section.pop('only_child_of', None)
            if kind == 'MenuItem' and group is not None:
                if not value.get('url'):
                    issues.append('menu_item_url_missing')
                else:
                    owner = identify(value['url'])
                    if owner != identity:
                        # A slug-less branded page may still link items under its store's
                        # slug. Accept that only while every item names the same store.
                        if identity[1] or owner[0] != identity[0]:
                            raise ValueError('menu_item_source_mismatch')
                    item_stores.add(owner[1])
                    if len(item_stores) > 1:
                        raise ValueError('menu_item_source_mismatch')
                    item = identifier(urlsplit(value['url']).path.rsplit('_', 1)[-1])
                    choices = item_groups.setdefault(item, [])
                    if group not in choices:
                        choices.append(group)
                    ids = sections[group['group_id']]['item_ids']
                    if item not in ids:
                        ids.append(item)
            for key, child in value.items():
                if isinstance(child, (dict, list)):
                    sole = (kind == 'MenuSection' and key == 'hasMenuSection'
                            and isinstance(child, list) and len(child) == 1)
                    visit(child, group, sole)

    def menus(value):
        nonlocal roots
        if isinstance(value, list):
            for child in value:
                menus(child)
        elif isinstance(value, dict):
            if value.get('@type') == 'Restaurant' and 'hasMenu' in value:
                if identify(value.get('@id') or value.get('url', '')) == identity:
                    roots += 1
                    visit(value['hasMenu'])
            for child in value.get('@graph', []):
                menus(child)

    for text in jsonld:
        try:
            value = json.loads(text)
        except (ValueError, TypeError):
            issues.append('malformed_jsonld')
            continue
        menus(value)
    return {'item_groups': item_groups, 'sections': list(sections.values()),
            'matching_roots': roots, 'issues': sorted(set(issues)),
            **({'item_store': next(iter(item_stores))} if not identity[1] and any(item_stores) else {})}


@dataclass(frozen=True)
class OptionsContext:
    source_url: str
    restaurant_guid: str
    item_groups: dict
    session_id: str = field(repr=False)
    request_groups: dict = field(default_factory=dict)


def _ordering_menus(ordering, restaurant_guid):
    """Only follow menu references from a query for this restaurant."""
    for key, page in ordering.get('ROOT_QUERY', {}).items():
        if not key.startswith('paginatedMenuItems:') or not isinstance(page, dict):
            continue
        try:
            query = json.loads(key.split(':', 1)[1])
            if _guid(query['input']['restaurantGuid']) != restaurant_guid:
                continue
        except (ValueError, KeyError, TypeError):
            continue
        for ref in page.get('menus') or []:
            menu = ordering.get(ref.get('__ref'), {}) if isinstance(ref, dict) else {}
            if isinstance(menu, dict) and menu.get('__typename') == 'Menu':
                yield menu


def _request_groups(ordering, restaurant_guid):
    """Toast can display a dish in a different group from its modifier lookup."""
    result = {}
    for menu in _ordering_menus(ordering, restaurant_guid):
        for group in menu.get('groups') or []:
            if not isinstance(group, dict) or group.get('__typename') != 'MenuGroup':
                continue
            for item in group.get('items') or []:
                if not isinstance(item, dict) or item.get('__typename') != 'MenuItem':
                    continue
                if not item.get('itemGroupGuid'):
                    continue
                try:
                    pair = (_guid(group.get('guid')), _guid(item.get('guid')))
                except ValueError:
                    continue
                # Keep conflicting mappings ambiguous. Validate the request ID
                # at selection so a malformed dish cannot interrupt other items.
                result.setdefault(pair, set()).add(str(item['itemGroupGuid']))
    return result


def parse_context(snapshot):
    """Bind the exact ordering slug to one restaurant and its JSON-LD groups."""
    try:
        if not isinstance(snapshot, dict):
            raise ValueError('context_not_object')
        source_url = snapshot['source_url']
        identity = menu_page_identity(source_url)
        session = snapshot['session_id']
        if not isinstance(session, str) or not session or len(session) > 512:
            raise ValueError('session_missing')
        locations = snapshot.get('locations')
        ordering = {}
        if snapshot.get('ordering_state') is not None:
            ordering = json.JSONDecoder().raw_decode(snapshot['ordering_state'])[0]
            roots = ordering.get('ROOT_QUERY', {}).values()
            values = [ordering.get(v['__ref'], {}) if isinstance(v, dict) and '__ref' in v else v for v in roots]
            locations = [{'short_url': v.get('shortUrl'), 'restaurant_guid': v.get('guid')}
                         for v in values if isinstance(v, dict) and v.get('__typename') == 'Restaurant']
        elif snapshot.get('apollo_state') is not None:
            cache = json.JSONDecoder().raw_decode(snapshot['apollo_state'])[0]
            locations = [{'short_url': v.get('shortUrl'), 'restaurant_guid': v.get('externalId')}
                         for v in cache.values() if isinstance(v, dict) and v.get('__typename') == 'RestaurantLocation']
        structure = menu_structure(source_url, snapshot['jsonld'], allow_root_order=not identity[1])
        store = identity[1] or structure.get('item_store')
        if store:
            restaurants = {_guid(loc['restaurant_guid']) for loc in locations
                           if loc.get('short_url') == store}
        elif ordering:
            # A slug-less branded /order page names no store, so the page's own
            # ordering state must hold exactly one. Marketing locations don't count.
            restaurants = {_guid(loc['restaurant_guid']) for loc in locations}
        else:
            raise ValueError('restaurant_identity_ambiguous')
        if len(restaurants) != 1:
            raise ValueError('restaurant_identity_ambiguous')
        item_groups = structure['item_groups']
        if not item_groups:
            raise ValueError('menu_item_inventory_missing')
        restaurant_guid = next(iter(restaurants))
        return OptionsContext(source_url, restaurant_guid, item_groups, session,
                              _request_groups(ordering, restaurant_guid))
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise OptionsCaptureError('toast_api_context_unavailable', fatal=True) from error


def item_target(context, item):
    try:
        item_id = _guid(str(item.get('item_id', '')))
        groups = context.item_groups.get(item_id, [])
        if item.get('section_id'):
            candidates = [g for g in groups if g['group_id'] == _guid(item['section_id'])]
        else:
            candidates = [g for g in groups if g['name'] == item.get('section')] or groups
        ids = {g['group_id'] for g in candidates}
        if len(ids) != 1:
            raise ValueError('item_group_missing_or_ambiguous')
        section_id = next(iter(ids))
        request_ids = context.request_groups.get((section_id, item_id), ids)
        if len(request_ids) != 1:
            raise ValueError('ambiguous_request_group')
        return {'restaurant_guid': context.restaurant_guid, 'item_id': item_id,
                'group_id': _guid(next(iter(request_ids))), 'source_url': context.source_url,
                **({'any_time': True} if item.get('any_time') else {})}
    except (TypeError, ValueError) as error:
        raise OptionsCaptureError('toast_api_item_group_missing_or_ambiguous') from error


def request_body(target):
    inputs = (
        {'input': {'restaurantGuid': target['restaurant_guid'], 'itemGroupGuid': target['group_id'],
                   'itemGuid': target['item_id'], 'includeSlugs': False}, 'nestingLevel': NESTING_LEVEL},
        {'input': {'restaurantGuid': target['restaurant_guid'], 'menuGroupGuid': target['group_id'],
                   'menuItemGuid': target['item_id'], 'visibility': 'TOAST_ONLINE_ORDERING'}},
    )
    if target.get('any_time'):  # A dish not offered right now is otherwise answered "Menu item not found."
        for variables in inputs:
            variables['input']['respectAvailability'] = False
    return [{'operationName': name, 'variables': variables,
             'extensions': {'persistedQuery': {'version': 1, 'sha256Hash': digest}}}
            for (name, digest), variables in zip(OPERATIONS, inputs)]


def fetch_expression(context, target):
    headers = {'content-type': 'application/json', 'apollographql-client-name': 'sites-web-client',
               'apollographql-client-version': CLIENT_VERSION, 'toast-session-id': context.session_id,
               'toast-graphql-operation': ','.join(name for name, _ in OPERATIONS),
               'toast-persistent-query-hash': ','.join(digest for _, digest in OPERATIONS)}
    args = {'url': ENDPOINT, 'headers': headers, 'body': request_body(target),
            'origin': urlsplit(context.source_url).netloc.lower(), 'slug': menu_page_identity(context.source_url)[1]}
    return r'''(async args => {
      const match=location.pathname.match(/^\/(?:online|order)\/([^/]+)(?:\/|$)/);
      const samePage=args.slug ? match && decodeURIComponent(match[1])===args.slug
        : /^\/order(?:\/?|\/item-[^/]+)$/.test(location.pathname);
      if(location.protocol!=='https:' || location.host.toLowerCase()!==args.origin || !samePage)
        return {error:'source_changed'};
      const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),15000);
      try {
        const response=await fetch(args.url,{method:'POST',headers:args.headers,
          credentials:'include',signal:controller.signal,body:JSON.stringify(args.body)});
        try {return {http_status:response.status,body:await response.json()};}
        catch (_) {return {http_status:response.status,error:'response_not_json'};}
      } catch (_) {return {error:'request_failed'};}
      finally {clearTimeout(timer);}
    })(%s)''' % json.dumps(args)


def normalize_options(response, target):
    """Validate identity and both operations before accepting even an empty tree."""
    if not isinstance(response, dict) or response.get('http_status') != 200:
        raise ValueError('http_or_browser_error')
    body = response.get('body')
    if not isinstance(body, list) or len(body) != 2:
        raise ValueError('invalid_graphql_batch')
    if any(not isinstance(part, dict) or part.get('errors') for part in body):
        raise ValueError('graphql_errors')
    if any(not isinstance(part.get('data'), dict) for part in body):
        raise ValueError('graphql_data_missing')
    details = body[0]['data'].get('menuItemDetails')
    companion = body[1]['data'].get('doMenus_findMenuItem')
    if not isinstance(details, dict) or not isinstance(companion, dict) or not isinstance(companion.get('menuItem'), dict):
        raise ValueError('item_details_missing')
    if details.get('guid') != target['item_id'] or details.get('itemGroupGuid') != target['group_id']:
        raise ValueError('response_item_identity_mismatch')
    references = companion.get('menuResponse')
    if not isinstance(references, dict):
        raise ValueError('modifier_references_missing')
    for name in ('modifierGroupReferences', 'modifierOptionReferences', 'preModifierGroupReferences'):
        if not isinstance(references.get(name), list):
            raise ValueError('modifier_references_invalid')
    def indexed(values):
        result = {}
        for value in values:
            if not isinstance(value, dict):
                raise ValueError('modifier_reference_invalid')
            guid = _guid(value.get('guid'))
            if guid in result:
                prev = {k: v for k, v in result[guid].items() if k != 'referenceId'}
                curr = {k: v for k, v in value.items() if k != 'referenceId'}
                if prev != curr:
                    raise ValueError('modifier_reference_ambiguous')
            else:
                result[guid] = value
        return result

    group_refs = indexed(references['modifierGroupReferences'])
    option_refs = indexed(references['modifierOptionReferences'])

    def limit(value):
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError('selection_limit_invalid')
        return value

    def groups(values, depth=1):
        if not isinstance(values, list):
            raise ValueError('modifier_groups_missing')
        if depth >= NESTING_LEVEL and values:
            raise ValueError('modifier_nesting_limit_reached')
        result = []
        for value in values:
            if not isinstance(value, dict):
                raise ValueError('modifier_group_invalid')
            guid = _guid(value.get('guid'))
            if guid not in group_refs or not isinstance(value.get('name'), str):
                raise ValueError('modifier_group_reference_missing')
            if 'minSelections' not in value or 'maxSelections' not in value:
                raise ValueError('selection_limits_missing')
            minimum, maximum = limit(value.get('minSelections')), limit(value.get('maxSelections'))
            if minimum is not None and maximum is not None and minimum > maximum:
                raise ValueError('selection_limits_reversed')
            if not isinstance(value.get('pricingMode'), str) or not value['pricingMode']:
                raise ValueError('pricing_mode_missing')
            if not isinstance(value.get('modifiers'), list) or not value['modifiers']:
                raise ValueError('modifier_choices_missing')
            options = []
            for modifier in value['modifiers']:
                if not isinstance(modifier, dict):
                    raise ValueError('modifier_invalid')
                item_id = _guid(modifier.get('itemGuid'))
                price = modifier.get('price')
                # INCLUDED groups can return null: no separate charge is stated. Keep null, not 0.
                included = price is None and 'price' in modifier and value['pricingMode'] == 'INCLUDED'
                if (not isinstance(modifier.get('name'), str) or item_id not in option_refs or
                        not included and (isinstance(price, bool) or not isinstance(price, (int, float))
                                          or not math.isfinite(price))):
                    raise ValueError('modifier_identity_or_price_invalid')
                if any(type(modifier.get(k)) is not bool for k in ('isDefault', 'selected', 'allowsDuplicates', 'outOfStock')):
                    raise ValueError('modifier_flags_missing')
                options.append({'item_id': item_id, 'item_group_id': modifier.get('itemGroupGuid'),
                    'name': modifier['name'], 'price': price, 'is_default': modifier['isDefault'],
                    'selected': modifier['selected'], 'allows_duplicates': modifier['allowsDuplicates'],
                    'out_of_stock': modifier['outOfStock'], 'calories': modifier.get('calories'),
                    'option_groups': groups(modifier.get('modifierGroups'), depth+1),
                    'toast_reference': copy.deepcopy(option_refs[item_id])})
            required = minimum > 0 if minimum is not None else None
            result.append({'group_id': guid, 'group': value['name'],
                'subtitle': 'Required' if required else 'Optional' if required is False else '',
                'required': required, 'min_selections': minimum, 'max_selections': maximum,
                'selection': 'single_select' if maximum == 1 else 'multi_select',
                'pricing_mode': value['pricingMode'], 'portions': copy.deepcopy(value.get('portions')),
                'toast_reference': copy.deepcopy(group_refs[guid]), 'options': options})
        return result

    normalized = groups(details.get('modifierGroups'))
    if not normalized and (option_refs or references['preModifierGroupReferences']):
        raise ValueError('empty_tree_with_modifier_references')
    return {'option_groups': normalized, 'option_capture_method': METHOD,
            'options_schema_version': SCHEMA_VERSION, 'option_tree_complete': True,
            'options_scope': 'returned_tree_nesting_level_10',
            'toast_modifier_references': copy.deepcopy(references),
            'api_item_metadata': {key: copy.deepcopy(details.get(key)) for key in (
                'guid', 'itemGroupGuid', 'name', 'description', 'prices', 'outOfStock',
                'unitOfMeasure', 'usesFractionalQuantity', 'stockAcrossLocations', 'timeBasedRules')},
            'request_context': copy.deepcopy(target)}


def capture_options(client, tab_id, item, raw_dir):
    """Fetch once; the existing Toast worker owns retries and checkpointing."""
    try:
        cached = getattr(client, '_toast_options_context', None)
        if not isinstance(cached, tuple) or len(cached) != 2 or cached[0] != tab_id:
            context = parse_context(client.evaluate(tab_id, CONTEXT_JS))
            client._toast_options_context = (tab_id, context)
        else:
            context = cached[1]
        target = item_target(context, item)
        response = client.evaluate(tab_id, fetch_expression(context, target), timeout=45)
    except requests.RequestException:
        client._toast_options_context = None
        raise
    receipt = {'schema_version': SCHEMA_VERSION, 'method': METHOD,
               'endpoint': ENDPOINT, 'request_context': target,
               'request_body': request_body(target), 'response': response}
    content = (json.dumps(receipt, ensure_ascii=False, indent=2, allow_nan=False)+'\n').encode('utf-8')
    digest = hashlib.sha256(content).hexdigest()
    path = Path(raw_dir) / 'toast-options-api' / f"{target['restaurant_guid']}-{target['item_id']}-{digest[:16]}.json"
    artifact = atomic_write(path, content)
    errors = [e.get('message') for part in response.get('body', []) if isinstance(part, dict)
              for e in part.get('errors', []) if isinstance(e, dict)] if isinstance(response, dict) and isinstance(response.get('body'), list) else []
    status = response.get('http_status') if isinstance(response, dict) else None
    fatal = (isinstance(response, dict) and (response.get('error') in ('source_changed','request_failed','response_not_json') or
              status in (401, 403, 408, 429) or (type(status) is int and status >= 500))) or any(
        isinstance(message, str) and (message.startswith('PersistedQuery') or message == 'Forbidden') for message in errors)
    if fatal:
        client._toast_options_context = None
        raise OptionsCaptureError('toast_api_context_or_recipe_rejected', artifact=artifact, fatal=True)
    try:
        result = normalize_options(response, target)
    except (ValueError, TypeError, AttributeError) as error:
        raise OptionsCaptureError('toast_api_response_invalid', artifact=artifact) from error
    result['option_raw_artifact'] = artifact
    return result


def reusable_capture(entry):
    """New API receipts are only reusable when bytes and source identity validate."""
    if entry.get('option_capture_method') != METHOD:
        # Existing DOM captures retain their established resume behavior.
        return entry.get('option_capture_method') in (None, 'toast_dom')
    if entry.get('options_schema_version') != SCHEMA_VERSION or entry.get('option_tree_complete') is not True:
        return False
    try:
        receipt = json.loads(read_artifact(entry.get('option_raw_artifact')))
        if (receipt.get('method') != METHOD or receipt.get('schema_version') != SCHEMA_VERSION or
                receipt.get('endpoint') != ENDPOINT):
            return False
        target = entry['request_context']
        canonical_id = str(entry.get('canonical_source_item_id') or entry.get('item_id'))
        if target != receipt.get('request_context') or target.get('item_id') != canonical_id:
            return False
        if receipt.get('request_body') != request_body(target):
            return False
        expected = normalize_options(receipt['response'], target)
        return all(entry.get(key) == value for key, value in expected.items())
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return False
