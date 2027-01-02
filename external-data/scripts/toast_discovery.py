"""Static Toast inventory discovery and source-bound JSON-LD coverage receipts."""
import hashlib
import json
import re
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import requests

import toast_app
from menu_browser_interactions import (
    PAGE_CHALLENGE_TIMEOUT_S, InteractionError, page_challenge_signal,
)
from toast_browser_interactions import ORDERING_STATE_JS, wait_for_toast_challenge
from toast_capture_control import ToastBatchError
from menu_capture_control import Pacing
from menu_capture_storage import atomic_json, atomic_write, read_artifact, validate_object
from menu_options_storage import expand_toast_document
from menu_virtualized_discovery import Observation, StopDiscovery, discover_static
from toast_options_api import menu_structure, menu_page_identity

METHOD = 'toast_static_inventory_v1'
POLICY = {'max_observations': 61, 'stable_frames': 2, 'min_observations': 9, 'timeout_s': 15}
SETTLE_S = .25
CARD_FIELDS = ('item_id', 'section', 'section_id', 'name', 'description', 'price')


def snapshot_expression(menu_expression, signature_expression):
    return r'''(() => { /* toast-inventory-snapshot */
      const {cards, headings}=__MENU__, signature=__SIGNATURE__;
      const state = __ORDERING_STATE__, restaurants = [];
      const resolve = ref => ref?.__ref ? state[ref.__ref] : ref;
      const clean = value => typeof value === 'string' ? value.trim() : '';
      for (const [key, value] of Object.entries(state?.ROOT_QUERY || {})) {
        if (!/^restaurantV2(?:ByShortUrl)?\(/.test(key)) continue;
        const r = resolve(value);
        if (r?.__typename !== 'Restaurant' || !r.guid) continue;
        // The page heading can refer to a different branch. Keep these
        // fields attached to their restaurant GUID, never a cart or user.
        const row = {guid:r.guid, short_url:r.shortUrl};
        const name = clean(r.name) || clean(r.whiteLabelName);
        if (name) row.name = name;
        const loc = resolve(r.location);
        if (clean(loc?.address1)) {
          row.address = {streetAddress:clean(loc.address1)};
          for (const [field, value] of Object.entries({
            address2:loc.address2, addressLocality:loc.city, addressRegion:loc.state,
            postalCode:loc.zip, addressCountry:loc.country
          })) if (clean(value)) row.address[field] = clean(value);
        }
        restaurants.push(row);
      }
      return {source_url:location.href, cards, headings, restaurants, ...__APP_EVIDENCE__,
        signature:typeof signature==='string'?JSON.parse(signature):signature,
        jsonld:[...document.querySelectorAll('script[type="application/ld+json"]')].map(s=>s.textContent)};
    })()'''.replace('__MENU__', menu_expression).replace('__SIGNATURE__', signature_expression).replace(
        '__ORDERING_STATE__', ORDERING_STATE_JS).replace('__APP_EVIDENCE__', toast_app.APP_EVIDENCE_JS)


def _clean(value):
    return ' '.join(value.split()).casefold() if isinstance(value, str) else ''


def hosted_order_redirect(requested, observed):
    """A Toast-hosted store can serve its scripts without a toasttab.com URL."""
    source, target = urlsplit(requested), urlsplit(observed)
    route = re.fullmatch(r'/online/([^/]+)/?', source.path)
    if not (source.scheme == target.scheme == 'https' and source.netloc.lower() == 'order.toasttab.com'
            and re.fullmatch(r'[a-z0-9][a-z0-9-]*\.toast\.site', target.netloc.lower())
            and route and target.path in ('/order/'+route[1], '/order/'+route[1]+'/')):
        return False
    mode = parse_qs(source.query, keep_blank_values=True).get('diningOption')
    return not mode or parse_qs(target.query, keep_blank_values=True).get('diningOption') == mode


def branded_order_signature(requested, observed, signature):
    """Use the same DOM and origin evidence at navigation and receipt replay."""
    return (isinstance(signature, dict) and signature.get('hasFulfillmentPanel') is True
            and signature.get('hasItemCard') is True
            and (signature.get('hasToastAsset') is True or hosted_order_redirect(requested, observed)))


def _source_matches(requested, resolved, snapshot):
    wanted, accepted, current = map(menu_page_identity, (requested, resolved, snapshot['source_url']))
    if current != accepted:
        return False
    if wanted != accepted and not (urlsplit(requested).hostname == 'order.toasttab.com' and
            wanted[1] == accepted[1] and branded_order_signature(
                requested, snapshot['source_url'], snapshot.get('signature'))):
        return False
    for url in (requested, resolved):
        mode = parse_qs(urlsplit(url).query).get('diningOption')
        if mode and parse_qs(urlsplit(snapshot['source_url']).query).get('diningOption') != mode:
            return False
    return True


def _challenge_signal(snapshot):
    if not isinstance(snapshot, dict):
        return None
    signature = snapshot.get('signature')
    title = signature.get('title') if isinstance(signature, dict) else None
    return page_challenge_signal(snapshot.get('source_url'), title)


def stable_app_failure(snapshot, progress):
    """Require the same completed observation window for live and saved Toast pages."""
    signature = snapshot.get('signature') or {}
    trace = progress['observation_trace']
    minimum = POLICY['stable_frames']
    if (_challenge_signal(snapshot) or not signature.get('hasToastAsset') or signature.get('readyState') != 'complete'
            or progress['phase'] != 'finished'
            or progress['stop_reason'] not in ('time_limit_reached', 'observation_limit_reached')
            or progress['stable_frames'] < minimum or len(trace) != progress['frames']
            or len(trace) < POLICY['min_observations']):
        return False
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True, allow_nan=False).encode()).hexdigest()
    return all(row['extraction'].get('snapshot_sha256') == digest for row in trace[-(minimum + 1):])


def _category_repairs(snapshot, structure, groups):
    """Recover skipped subheadings only with an exact, ordered inventory match.

    Toast sometimes omits the h3 for a sole child named like its parent. The
    DOM walker then keeps the *previous* h3 until the next visible heading.
    Never infer this from item membership alone. Every occurrence, including
    repeated IDs across categories, must occupy its JSON-LD position.
    """
    cards, headings = snapshot['cards'], snapshot['headings']
    if (structure['matching_roots'] != 1 or structure['issues'] or
            not all(isinstance(row, dict) for row in cards + headings)):
        return []
    sections = {g['group_id']: g for g in structure['sections']}
    visible = [h for h in headings if h.get('section_id') is not None]
    ids = {h['section_id'] for h in visible}
    if (not visible or [h['section_id'] for h in visible] != [key for key in groups if key in ids]):
        return []
    # A leading Featured shelf can only add duplicates. It must never supply
    # a missing ordinary occurrence, even when the first subheading is hidden.
    start = len(cards) - sum(len(g['item_ids']) for g in groups.values())
    if start < 0:
        return []
    previous = None
    if start:
        featured = [c.get('item_id') for c in cards[:start]]
        ordinary = {c.get('item_id') for c in cards[start:] if c.get('section_id') in ids}
        if (len(set(featured)) != start or not set(featured) <= ordinary or
                not any(_clean(h.get('name')) == 'featured items' for h in headings) or
                any(_clean(c.get('section')) != 'featured items' or c.get('section_id') is not None
                    for c in cards[:start])):
            return []
        previous = (None, 'featured items')
    repairs = []
    names = {h['section_id']: _clean(h.get('name')) for h in visible}
    for key, group in groups.items():
        name = _clean(group['name'])
        stop = start + len(group['item_ids'])
        block = cards[start:stop]
        if [c.get('item_id') for c in block] != group['item_ids']:
            return []
        reason = None
        if key in names:
            previous = (key, names[key])
            if names[key] != name:
                if names[key] != name + 'offers' and not (
                        'toast_app' in snapshot and names[key] == name + 'offer'):
                    return []
                reason = 'offers_badge'
        else:
            parent = sections.get(group.get('only_child_of'))
            if (not previous or not parent or parent['item_ids'] or _clean(parent['name']) != name):
                return []
            reason = 'omitted_same_name_subheading'
        if any((c.get('section_id'), _clean(c.get('section'))) != previous for c in block):
            return []
        if reason:
            # Never choose between multiple real sections for a repaired
            # card. Explicitly headed repeats elsewhere remain supported.
            if (not (reason == 'offers_badge' and 'restaurant_guid' in structure) and
                    any(len(structure['item_groups'][item]) != 1 for item in group['item_ids'])):
                return []
            repairs.append({'start': start, 'stop': stop, 'section_id': key,
                            'section': group['name'], 'reason': reason})
        start = stop
    return repairs


def inventory_cards(snapshot, checks):
    """Project checked category assignments without rewriting the raw evidence."""
    cards = list(snapshot['cards'])
    for repair in checks.get('category_repairs', []):
        for index in range(repair['start'], repair['stop']):
            cards[index] = {**cards[index], 'section_id': repair['section_id'], 'section': repair['section']}
    return cards


def inventory_structure(snapshot):
    if urlsplit(snapshot['source_url']).hostname == 'toast.app':
        return toast_app.structure(snapshot)
    return menu_structure(snapshot['source_url'], snapshot['jsonld'], allow_root_order=True, strict_ids=False)


def coverage(snapshot, requested, resolved, *, catalog_only=False):
    """Check full item/category membership; Featured shelves do not fill gaps."""
    validate_object(snapshot, fields={'source_url': str, 'cards': list, 'headings': list, 'jsonld': list})
    reasons = []
    if _challenge_signal(snapshot):
        reasons.append('challenge_blocked')
    if not _source_matches(requested, resolved, snapshot):
        reasons.append('source_changed')
    if not reasons and requested == resolved == snapshot['source_url'] and toast_app.missing_page_notice(snapshot):
        return {'complete': False, 'reasons': ['toast_page_not_found']}
    structure = toast_app.catalog_structure(snapshot) if catalog_only else inventory_structure(snapshot)
    reasons.extend(structure['issues'])
    app_order = bool(toast_app.order_slug(snapshot['source_url']))
    groups = {group['group_id']: group for group in structure['sections']
              if group['item_ids'] and (app_order or _clean(group['name']) != 'featured items')}
    expected = {item for group in groups.values() for item in group['item_ids']}
    if any(not _clean(group['name']) for group in groups.values()):
        reasons.append('structured_category_name_missing')
    expected_pairs = {(group_id, item) for group_id, group in groups.items() for item in group['item_ids']}
    actual, pairs, invalid, ambiguous, unpriced = set(), set(), [], [], set()
    repairs = [] if reasons else _category_repairs(snapshot, structure, groups)
    corrections = {'category_repairs': repairs} if repairs else {}
    for index, card in enumerate(inventory_cards(snapshot, corrections)):
        if not isinstance(card, dict) or not isinstance(card.get('item_id'), str) or not card['item_id']:
            invalid.append(index)
            continue
        item = card['item_id']
        actual.add(item)
        if not isinstance(card.get('name'), str) or not card['name'].strip():
            invalid.append(index)
        if card.get('price') in (None, ''):
            unpriced.add(item)
        elif not isinstance(card['price'], str):
            invalid.append(index)
        if toast_app.is_shelf(card) or (not app_order and _clean(card.get('section')) == 'featured items'):
            continue
        group_id = card.get('section_id')
        candidates = [group['group_id'] for group in structure['item_groups'].get(item, [])
                      if _clean(group['name']) == _clean(card.get('section'))]
        if group_id is None and len(candidates) == 1:
            group_id = candidates[0]
        if group_id not in candidates:
            ambiguous.append(item)
        else:
            pairs.add((group_id, item))
    seen_groups = {repair['section_id'] for repair in repairs}
    for heading in snapshot['headings']:
        if not isinstance(heading, dict):
            raise ValueError('invalid_menu_heading')
        for group_id, group in groups.items():
            if (_clean(heading.get('name')) == _clean(group['name']) and
                    heading.get('section_id') in (None, group_id)):
                seen_groups.add(group_id)
    missing, extra = expected - actual, actual - expected
    missing_pairs, missing_groups = expected_pairs - pairs, set(groups) - seen_groups
    if not expected or not structure['matching_roots']:
        reasons.append('structured_inventory_missing')
    if not actual:
        reasons.append('empty_inventory')
    for value, reason in ((missing, 'missing_items'), (extra, 'unexpected_items'),
                          (missing_pairs, 'missing_category_items'), (missing_groups, 'missing_categories'),
                          (invalid, 'invalid_cards'), (ambiguous, 'ambiguous_card_categories')):
        if value:
            reasons.append(reason)
    return {**corrections, 'complete': not reasons, 'reasons': sorted(set(reasons)),
            'expected_items': len(expected), 'rendered_items': len(actual),
            'expected_categories': len(groups), 'expected_category_items': len(expected_pairs),
            'missing_item_ids': sorted(missing), 'unexpected_item_ids': sorted(extra),
            'missing_category_ids': sorted(missing_groups),
            'missing_category_items': [list(pair) for pair in sorted(missing_pairs)],
            'invalid_card_indexes': sorted(set(invalid)), 'ambiguous_item_ids': sorted(set(ambiguous)),
            'unpriced_item_ids': sorted(unpriced)}


def _card_key(card):
    item = card.get('item_id')
    if not isinstance(item, str) or not item:
        return None
    return item, 'featured' if toast_app.is_shelf(card) else card.get('section_id') or card.get('section')


def _cards(cards):
    return [{field: card.get(field) for field in CARD_FIELDS} for card in cards]


def _archive(output,document):
    content=(json.dumps(document,ensure_ascii=False,indent=2,allow_nan=False)+'\n').encode()
    checksum=hashlib.sha256(content).hexdigest()
    path=Path(output).resolve().parent/(Path(output).stem+'-raw')/'toast-discovery'/(checksum+'.json')
    return atomic_write(path,content)


def discover_menu(client, tab, expression, output, requested, resolved, *, policy=None, pacing=None,
                  on_observation=None):
    """Publish partial observations separately; accept only a stable full snapshot."""
    policy = {**POLICY, **(policy or {})}
    pacing = pacing if pacing is not None else Pacing({'static_discovery': SETTLE_S})
    latest, checks = {}, {}
    last_bound={};bound_cards={}
    challenge_wait_s = 0.0
    progress_path = Path(str(Path(output).resolve()) + '.discovery.json')

    def snapshot():
        return client.evaluate(tab, expression)

    def read():
        nonlocal latest, checks, last_bound, challenge_wait_s
        latest = snapshot()
        if _challenge_signal(latest):
            waited = wait_for_toast_challenge(snapshot, _challenge_signal, latest,
                                              timeout_s=max(0.0, PAGE_CHALLENGE_TIMEOUT_S - challenge_wait_s))
            challenge_wait_s += waited.elapsed_s
            latest = waited.value
            if not waited.ready:
                checks = {'complete': False, 'reasons': ['challenge_blocked'], 'challenge_signal': _challenge_signal(latest)}
                raise StopDiscovery('challenge_timeout')
        try:
            if isinstance(latest,dict) and isinstance(latest.get('cards'),list) and _source_matches(requested,resolved,latest):
                last_bound=latest
                for card in latest['cards']:
                    if isinstance(card,dict) and _card_key(card) is not None:
                        bound_cards[_card_key(card)]=card
        except (ValueError,TypeError,KeyError):
            pass
        try:
            checks = coverage(latest, requested, resolved)
        except (ValueError, TypeError, AttributeError, KeyError) as exc:
            reason = 'toast_app_pickup_unverified' if str(exc) == 'toast_app_pickup_unverified' else 'structured_snapshot_invalid'
            checks = {'complete': False, 'reasons': [reason]}
            if not isinstance(latest, dict) or not isinstance(latest.get('cards'), list):
                raise StopDiscovery('item_extraction_invalid')
        if 'source_changed' in checks.get('reasons', []):
            raise StopDiscovery('source_changed')
        digest = hashlib.sha256(json.dumps(latest, sort_keys=True, allow_nan=False).encode()).hexdigest()
        return Observation(inventory_cards(latest, checks), {'snapshot_sha256': digest, 'coverage': checks})

    def publish(items, progress):
        atomic_json(progress_path, {'schema_version': 1, 'method': METHOD, 'requested_source_url': requested,
            'resolved_source_url': resolved, 'complete': False, 'snapshot': latest,
            'coverage': checks, 'observed_items': items, 'traversal': progress, 'policy': policy})
        if on_observation is not None and progress['phase']=='finished' and (
                progress['stop_reason']!='inventory_stable' or checks.get('complete') is not True):
            rejected={'schema_version':1,'method':METHOD,'requested_source_url':requested,
                'resolved_source_url':resolved,'snapshot':last_bound,'coverage':checks,
                'traversal':progress,'policy':policy,'complete':False,'observation_system':True}
            on_observation(rejected,_archive(output,rejected),list(bound_cards.values()))

    result = discover_static(read, _card_key, **policy, ready=lambda observation: checks.get('complete') is True,
                             on_progress=publish, settle=lambda: pacing.pause('static_discovery'),
                             browser_errors=(requests.RequestException,),
                             clock=lambda: time.monotonic() - challenge_wait_s)
    if result.error is not None:
        raise result.error
    if (checks.get('reasons') == ['toast_page_not_found'] and not result.items and not bound_cards
            and stable_app_failure(latest, result.progress)):
        raise ToastBatchError('Toast ordering page not found', kind='toast_page_not_found')
    if result.progress['stop_reason'] != 'inventory_stable' or checks.get('complete') is not True:
        raise InteractionError('Toast discovery incomplete ('+result.progress['stop_reason']+': '+
                               ', '.join(checks.get('reasons', []))+'); existing checkpoint left unchanged')
    accepted = {'schema_version': 1, 'method': METHOD, 'requested_source_url': requested,
                'resolved_source_url': resolved, 'snapshot': latest, 'coverage': checks,
                'traversal': result.progress, 'policy': policy, 'complete': True}
    if on_observation is not None:accepted['observation_system']=True
    artifact = _archive(output,accepted)
    atomic_json(progress_path, {**accepted, 'observed_items': result.items, 'accepted_artifact': artifact})
    proof={'schema_version':1,'method':METHOD,'complete':True,'artifact':artifact}
    # The currently selected branch is distinct from suggested nearby locations.
    slug = menu_page_identity(latest['source_url'])[1] or menu_page_identity(requested)[1]
    guids = {r['guid'] for r in latest.get('restaurants', []) if isinstance(r, dict)
             and isinstance(r.get('guid'), str) and (not slug or r.get('short_url') == slug)}
    if len(guids) == 1:
        proof['restaurant_guid'] = guids.pop()
    cards = inventory_cards(latest, checks)
    if on_observation is not None:proof['observation']=on_observation(accepted,artifact,cards)
    return cards,proof


def inventory_signature(snapshot):
    structure = inventory_structure(snapshot)
    return (structure.get('restaurant_guid'), structure.get('details'), _cards(snapshot['cards']),
            sorted((group['group_id'], group['name'], tuple(sorted(group['item_ids'])))
                                            for group in structure['sections'] if group['item_ids']))


def same_discovery(first, last):
    return inventory_signature(json.loads(read_artifact(first['artifact']))['snapshot']) == inventory_signature(
        json.loads(read_artifact(last['artifact']))['snapshot'])


def _card_tuple(card):
    item_id = card.get('canonical_source_item_id') or card.get('item_id')
    return (item_id, *(card.get(field) for field in CARD_FIELDS if field != 'item_id'))


def _verified_snapshot_cards(document, *, require_final=False):
    """Validate immutable discovery proof(s) for one Toast document and return checked cards."""
    proof = (document.get('harvest') or {})['discovery']
    validate_object(proof, schema_version=1, fields={'method': str, 'artifact': dict})
    if proof.get('method') != METHOD or proof.get('complete') is not True:
        return None
    signatures = []
    checked_cards = None
    names = ('artifact', 'final_artifact') if require_final else ('artifact',)
    for name in names:
        accepted = json.loads(read_artifact(proof[name]))
        validate_object(accepted, schema_version=1, fields={'snapshot': dict, 'traversal': dict, 'policy': dict})
        if (accepted.get('method') != METHOD or accepted.get('complete') is not True or
                accepted['requested_source_url'] != document['source_url'] or
                accepted['traversal'].get('stop_reason') != 'inventory_stable'):
            return None
        policy, trace = accepted['policy'], accepted['traversal']
        if (type(policy.get('stable_frames')) is not int or policy['stable_frames'] < 1 or
                type(policy.get('min_observations')) is not int or policy['min_observations'] < 1 or
                type(trace.get('stable_frames')) is not int or type(trace.get('frames')) is not int or
                trace.get('ready') is not True or
                trace.get('current_item_count') != len(accepted['snapshot']['cards']) or
                trace.get('stable_frames', -1) < policy['stable_frames'] or trace.get('frames', 0) < policy['min_observations']):
            return None
        checks = coverage(accepted['snapshot'], document['source_url'], accepted['resolved_source_url'])
        if not (checks['complete'] and checks == accepted['coverage']):
            return None
        checked_cards = inventory_cards(accepted['snapshot'], checks)
        signatures.append(inventory_signature(accepted['snapshot']))
    if not all(signature == signatures[0] for signature in signatures):
        return None
    return checked_cards


def _proven_card_tuples(document, *, require_final=False):
    """Cards of one capture, proven by the page alone or together with Toast's all-menus answer."""
    page_cards = _verified_snapshot_cards(document, require_final=require_final)
    if page_cards is None:
        return None
    if (document.get('harvest') or {}).get('full_catalog') is not None:
        from toast_full_catalog import proven_cards
        return proven_cards(document, page_cards)
    result = document.get('result') or []
    return {_card_tuple(card) for card in page_cards} if _cards(page_cards) == _cards(result) else None


def verified_discovery(document, *, require_final=False):
    """Recompute coverage from immutable evidence and bind it to published cards."""
    try:
        checked_cards = _verified_snapshot_cards(document, require_final=require_final)
        if checked_cards is None:
            return False
        dp_cov = document.get('daypart_coverage')
        if not (isinstance(dp_cov, dict) and dp_cov.get('merged') is True and isinstance(dp_cov.get('slices'), list) and len(dp_cov['slices']) > 1):
            return _proven_card_tuples(document, require_final=require_final) is not None

        # Multi-slice merged document: verify primary cards plus every contributing slice receipt.
        union_card_tuples = {_card_tuple(card) for card in checked_cards}
        primary_tuples = set(union_card_tuples)
        for srec in dp_cov['slices']:
            if not isinstance(srec, dict) or not isinstance(srec.get('receipt'), dict):
                return False
            slice_raw = json.loads(read_artifact(srec['receipt']))
            slice_doc = expand_toast_document(slice_raw)
            if slice_doc.get('source_url') != document['source_url']:
                return False
            slice_tuples = _proven_card_tuples(slice_doc, require_final=require_final)
            if slice_tuples is None:
                return False
            union_card_tuples.update(slice_tuples)

        published_tuples = {_card_tuple(card) for card in document['result']}
        return primary_tuples <= published_tuples and published_tuples <= union_card_tuples
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError):
        return False
