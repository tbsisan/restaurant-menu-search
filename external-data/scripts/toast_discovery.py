"""Static Toast inventory discovery and source-bound JSON-LD coverage receipts."""
import hashlib
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import requests

from menu_capture_control import Pacing
from menu_capture_storage import atomic_json, atomic_write, read_artifact, validate_object
from menu_virtualized_discovery import Observation, StopDiscovery, discover_static
from toast_options_api import menu_structure, menu_page_identity

METHOD = 'toast_static_inventory_v1'
POLICY = {'max_observations': 61, 'stable_frames': 2, 'min_observations': 9, 'timeout_s': 15}
SETTLE_S = .25
CARD_FIELDS = ('item_id', 'section', 'section_id', 'name', 'description', 'price')


def snapshot_expression(menu_expression, signature_expression):
    return r'''(() => { /* toast-inventory-snapshot */
      const cards=__MENU__, signature=__SIGNATURE__;
      return {source_url:location.href, cards:typeof cards==='string'?JSON.parse(cards):cards,
        signature:typeof signature==='string'?JSON.parse(signature):signature,
        headings:[...document.querySelectorAll('h3')].filter(h=>!h.closest('a[data-testid^="add-to-cart-"]')).map(h=>({
          name:h.textContent.trim(), section_id:h.id.match(/^menuGroup-([a-f0-9-]+)-heading$/i)?.[1] || null})),
        jsonld:[...document.querySelectorAll('script[type="application/ld+json"]')].map(s=>s.textContent)};
    })()'''.replace('__MENU__', menu_expression).replace('__SIGNATURE__', signature_expression)


def _clean(value):
    return ' '.join(value.split()).casefold() if isinstance(value, str) else ''


def _source_matches(requested, resolved, snapshot):
    wanted, accepted, current = map(menu_page_identity, (requested, resolved, snapshot['source_url']))
    if current != accepted:
        return False
    if wanted != accepted and not (urlsplit(requested).hostname == 'order.toasttab.com' and
            wanted[1] == accepted[1] and all((snapshot.get('signature') or {}).get(key) is True
            for key in ('hasFulfillmentPanel', 'hasItemCard', 'hasToastAsset'))):
        return False
    for url in (requested, resolved):
        mode = parse_qs(urlsplit(url).query).get('diningOption')
        if mode and parse_qs(urlsplit(snapshot['source_url']).query).get('diningOption') != mode:
            return False
    return True


def coverage(snapshot, requested, resolved):
    """Check full item/category membership; Featured shelves do not fill gaps."""
    validate_object(snapshot, fields={'source_url': str, 'cards': list, 'headings': list, 'jsonld': list})
    reasons = []
    if not _source_matches(requested, resolved, snapshot):
        reasons.append('source_changed')
    structure = menu_structure(snapshot['source_url'], snapshot['jsonld'], allow_root_order=True, strict_ids=False)
    reasons.extend(structure['issues'])
    groups = {group['group_id']: group for group in structure['sections']
              if group['item_ids'] and _clean(group['name']) != 'featured items'}
    expected = {item for group in groups.values() for item in group['item_ids']}
    if any(not _clean(group['name']) for group in groups.values()):
        reasons.append('structured_category_name_missing')
    expected_pairs = {(group_id, item) for group_id, group in groups.items() for item in group['item_ids']}
    actual, pairs, invalid, ambiguous, unpriced = set(), set(), [], [], set()
    for index, card in enumerate(snapshot['cards']):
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
        if _clean(card.get('section')) == 'featured items':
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
    seen_groups = set()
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
    return {'complete': not reasons, 'reasons': sorted(set(reasons)),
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
    return item, 'featured' if _clean(card.get('section')) == 'featured items' else card.get('section_id') or card.get('section')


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
    progress_path = Path(str(Path(output).resolve()) + '.discovery.json')

    def read():
        nonlocal latest, checks,last_bound
        latest = client.evaluate(tab, expression)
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
        except (ValueError, TypeError, AttributeError, KeyError):
            checks = {'complete': False, 'reasons': ['structured_snapshot_invalid']}
            if not isinstance(latest, dict) or not isinstance(latest.get('cards'), list):
                raise StopDiscovery('item_extraction_invalid')
        if 'source_changed' in checks.get('reasons', []):
            raise StopDiscovery('source_changed')
        digest = hashlib.sha256(json.dumps(latest, sort_keys=True, allow_nan=False).encode()).hexdigest()
        return Observation(latest['cards'], {'snapshot_sha256': digest, 'coverage': checks})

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
                             browser_errors=(requests.RequestException,))
    if result.error is not None:
        raise result.error
    if result.progress['stop_reason'] != 'inventory_stable' or checks.get('complete') is not True:
        from menu_browser_interactions import InteractionError
        raise InteractionError('Toast discovery incomplete ('+result.progress['stop_reason']+': '+
                               ', '.join(checks.get('reasons', []))+'); existing checkpoint left unchanged')
    accepted = {'schema_version': 1, 'method': METHOD, 'requested_source_url': requested,
                'resolved_source_url': resolved, 'snapshot': latest, 'coverage': checks,
                'traversal': result.progress, 'policy': policy, 'complete': True}
    if on_observation is not None:accepted['observation_system']=True
    artifact = _archive(output,accepted)
    atomic_json(progress_path, {**accepted, 'observed_items': result.items, 'accepted_artifact': artifact})
    proof={'schema_version':1,'method':METHOD,'complete':True,'artifact':artifact}
    if on_observation is not None:proof['observation']=on_observation(accepted,artifact,latest['cards'])
    return latest['cards'],proof


def inventory_signature(snapshot):
    structure = menu_structure(snapshot['source_url'], snapshot['jsonld'], allow_root_order=True, strict_ids=False)
    return (_cards(snapshot['cards']), sorted((group['group_id'], group['name'], tuple(sorted(group['item_ids'])))
                                            for group in structure['sections'] if group['item_ids']))


def same_discovery(first, last):
    return inventory_signature(json.loads(read_artifact(first['artifact']))['snapshot']) == inventory_signature(
        json.loads(read_artifact(last['artifact']))['snapshot'])


def verified_discovery(document, *, require_final=False):
    """Recompute coverage from immutable evidence and bind it to published cards."""
    try:
        proof = (document.get('harvest') or {})['discovery']
        validate_object(proof, schema_version=1, fields={'method': str, 'artifact': dict})
        if proof.get('method') != METHOD or proof.get('complete') is not True:
            return False
        signatures = []
        names = ('artifact', 'final_artifact') if require_final else ('artifact',)
        for name in names:
            accepted = json.loads(read_artifact(proof[name]))
            validate_object(accepted, schema_version=1, fields={'snapshot': dict, 'traversal': dict, 'policy': dict})
            if (accepted.get('method') != METHOD or accepted.get('complete') is not True or
                    accepted['requested_source_url'] != document['source_url'] or
                    accepted['traversal'].get('stop_reason') != 'inventory_stable'):
                return False
            policy, trace = accepted['policy'], accepted['traversal']
            if (type(policy.get('stable_frames')) is not int or policy['stable_frames'] < 1 or
                    type(policy.get('min_observations')) is not int or policy['min_observations'] < 1 or
                    type(trace.get('stable_frames')) is not int or type(trace.get('frames')) is not int or
                    trace.get('ready') is not True or
                    trace.get('current_item_count') != len(accepted['snapshot']['cards']) or
                    trace.get('stable_frames', -1) < policy['stable_frames'] or trace.get('frames', 0) < policy['min_observations']):
                return False
            checks = coverage(accepted['snapshot'], document['source_url'], accepted['resolved_source_url'])
            if not (checks['complete'] and checks == accepted['coverage'] and
                    _cards(accepted['snapshot']['cards']) == _cards(document['result'])):
                return False
            signatures.append(inventory_signature(accepted['snapshot']))
        return all(signature == signatures[0] for signature in signatures)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return False
