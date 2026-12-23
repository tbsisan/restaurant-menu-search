"""Cash App acquisition receipts, history and conservative publication readers."""
from copy import deepcopy
from datetime import datetime, timezone, timedelta
import hashlib
import json
from pathlib import Path
from cashapp_contract import (CashAppError, canonical_url, context, identity, instant,
    validate_request, fulfillment, completion)
from cashapp_data import decode_packet, extract_catalog
from cashapp_browser import selection_from_state
from menu_capture_storage import atomic_json, atomic_write, read_artifact, load_checkpoint
from menu_observation_history import record_observation

DEFAULT_MAX_AGE_HOURS = 24.


def now(): return datetime.now(timezone.utc).isoformat()


def save_object(output, value, kind='json'):
    if isinstance(value,dict) and isinstance(value.get('body'),str) and 'requested_url' in value:
        value=deepcopy(value);raw_body=value.pop('body').encode();body_key=hashlib.sha256(raw_body).hexdigest()
        body_path=Path(str(output)+'.artifacts')/(body_key+'.body')
        body_ref={'path':str(body_path.resolve()),'sha256':body_key}
        if body_path.exists():read_artifact(body_ref)
        else:atomic_write(body_path,raw_body)
        value['body_reference']=body_ref
    raw = (json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False) + '\n').encode()
    key = hashlib.sha256(raw).hexdigest(); path = Path(str(output) + '.artifacts') / (key + '.' + kind)
    if path.exists():
        ref = {'path': str(path.resolve()), 'sha256': key}; read_artifact(ref); return ref
    return atomic_write(path, raw)


def read_object(ref):
    value=json.loads(read_artifact(ref))
    if isinstance(value,dict) and 'body_reference' in value:
        value['body']=read_artifact(value.pop('body_reference')).decode()
    return value


def useful_acquisitions(work, *, max_age_hours=DEFAULT_MAX_AGE_HOURS, clock=None, require_headed=False):
    """Count authenticated saved bulk fragments without calling them complete.

    Older evidence remains inspectable, while useful progress expires by the
    original GET window. No union of different catalog runs is constructed.
    """
    clock=clock or datetime.now(timezone.utc);best=0;rejected=[]
    for acquisition in (work or {}).get('acquisitions',[]):
        try:
            packet=read_object(acquisition['packet']);decode_packet(packet)
            ident=acquisition['identity'];ctx=acquisition['context']
            if runtime:=acquisition.get('runtime'):
                backend=read_object(runtime['backend']);egress=read_object(runtime['egress'])
                if (backend.get('backend')!='official-camoufox' or type(backend.get('headless')) is not bool
                        or (require_headed and backend.get('headless') is not False) or not egress.get('verified')):
                    raise CashAppError('runtime_unverified')
            elif acquisition.get('stage') in ('acquired','extracted'):raise CashAppError('runtime_unverified')
            if context(ident)!=ctx or ident!=work.get('identity'):raise CashAppError('identity_mismatch')
            validate_request(packet['requested_url'],ctx,'catalog',acquisition['page_size'])
            if instant(packet['started_at'])!=instant(acquisition['acquired_at']):raise CashAppError('acquisition_time_changed')
            start=instant(packet['started_at']);finish=instant(packet['finished_at'])
            if not start<=finish<=clock or clock-start>timedelta(hours=max_age_hours):raise CashAppError('stale_acquisition')
            parsed=extract_catalog(packet['body']);best=max(best,parsed['counts']['items'])
        except (KeyError,ValueError,OSError,TypeError) as error:
            rejected.append({'run_id':acquisition.get('run_id'),'reason':getattr(error,'code','evidence_invalid')})
    return best,rejected


def reconcile_interrupted_history(output,work,*,max_age_hours=DEFAULT_MAX_AGE_HOURS):
    """Retain old source sightings at their original window, never invent a read."""
    for acquisition in work.get('acquisitions',[]):
        if acquisition.get('stage') not in ('acquired','extracted') or acquisition.get('history_recorded'):continue
        useful,_=useful_acquisitions({**work,'acquisitions':[acquisition]},max_age_hours=max_age_hours)
        if not useful:continue
        packet=read_object(acquisition['packet']);parsed=extract_catalog(packet['body'])
        record_history(output,acquisition['identity'],acquisition['context'],parsed,packet,acquisition['run_id'],False)
        acquisition['history_recorded']=True


def replay_pending(output, *, max_age_hours=DEFAULT_MAX_AGE_HOURS):
    """Finish a validated interrupted publication without refreshing source time.

    This owns no browser. A candidate from before proof validation is rejected;
    any newer native/acquisition attempt also invalidates this replay path.
    """
    from menu_capture_storage import capture_lock
    with capture_lock(str(output)+'.lock'):
        work=load_checkpoint(str(output)+'.checkpoint.json',schema_version=1)
        if not work or not work.get('pending_publication'):raise CashAppError('no_validated_pending_publication')
        candidate=work['pending_publication'];capture=read_object(candidate['reference'])
        report=work.get('last_attempt') or {}
        if candidate.get('stage')!='validated' or candidate.get('run_id')!=report.get('run_id') or capture['run_id']!=candidate['run_id']:
            raise CashAppError('pending_publication_superseded')
        checked=checked_capture(capture,max_age_hours=max_age_hours)
        parsed=checked['parsed'];packet=read_object(capture['catalog_packet'])
        record_history(output,capture['identity'],capture['context'],parsed,packet,capture['run_id'],capture['complete'])
        atomic_json(output,capture)
        if candidate['reference'] not in work['captures']:work['captures'].append(candidate['reference'])
        candidate['stage']='published'
        report.update(status=capture['status'],complete=capture['complete'],finished_at=now(),replayed_at=now(),
            capture=candidate['reference'],stop_reason='replayed_original_acquisition')
        work.update(status=capture['status'],last_attempt=report)
        atomic_json(str(output)+'.checkpoint.json',work);atomic_json(str(output)+'.attempts.json',report)
        return capture


def selection_matches(saved, derived):
    # pickup_basis was added for the observed single-mode renderer; older
    # receipts retain enough raw state to recompute it without trusting flags.
    return set(derived)-set(saved)<={'pickup_basis'} and all(derived.get(k)==v for k,v in saved.items())


def as_recorded(saved, derived):
    """Judge receipts from before the "Prepared now" picker was recognized by the weaker basis they recorded.

    Otherwise the raw state recomputes to a newer label and a sound partial capture looks damaged,
    which blocks the store from being captured again.
    """
    if (saved.get('asap_basis')=='confirmed_native_relative_eta'
            and derived.get('asap_basis')=='confirmed_native_prepared_now'):
        return {**derived,'asap_basis':saved['asap_basis']}
    return derived


def checked_capture(capture, *, max_age_hours=DEFAULT_MAX_AGE_HOURS, clock=None, expected_url=None, require_headed=False):
    if not isinstance(max_age_hours, (float, int)) or isinstance(max_age_hours, bool) or not 0 < max_age_hours < float('inf'):
        raise CashAppError('invalid_freshness_policy')
    if not isinstance(capture, dict) or capture.get('platform') != 'cashapp' or capture.get('schema_version') != 1:
        raise CashAppError('invalid_capture')
    proof = read_object(capture['proof']); ctx = capture['context']; ident = capture['identity']
    if expected_url and canonical_url(expected_url) != ident['source_url']: raise CashAppError('identity_mismatch')
    location_packet = read_object(proof['locations'])
    locations = decode_packet(location_packet, 'nearby_locations')
    location = next((l for l in locations.get('local_locations', []) if l.get('token') == ident['location_token']), None)
    if location is None: raise CashAppError('identity_mismatch')
    native = read_object(proof['native'])
    original = identity(ident['source_url'], native['before']['profile']['brand_token'], location,
        expected_location=ident['location_token'])
    if original != ident or context(original) != ctx: raise CashAppError('identity_mismatch')
    if canonical_url(native['before']['url']) != ident['source_url'] or native['before']['profile']['cashtag'].lower() != ident['cashtag'].lower(): raise CashAppError('identity_mismatch')
    validate_request(location_packet['requested_url'], ctx, 'locations', capture['location_page_size'])
    filters = read_object(proof['filters']); decode_packet(filters, 'filters')
    validate_request(filters['requested_url'], ctx, 'catalog/filters', capture['page_size'])
    packet = read_object(capture['catalog_packet']); decode_packet(packet)
    validate_request(packet['requested_url'], ctx, 'catalog', capture['page_size'])
    if packet.get('url') != packet.get('requested_url') or packet.get('method') != 'GET' or packet.get('explicit_header_names') != ['Accept']:
        raise CashAppError('invalid_source_request')
    parsed = extract_catalog(packet['body'])
    if parsed != read_object(capture['parsed']): raise CashAppError('parsed_artifact_mismatch')
    start, finish = instant(packet['started_at']), instant(packet['finished_at'])
    clock = clock or datetime.now(timezone.utc)
    if not start <= finish <= clock or clock - start > timedelta(hours=max_age_hours): raise CashAppError('stale_acquisition')
    selected = selection_from_state(native['selection']['settings'],native['selection']['after'])
    selected = as_recorded(native['selection'],selected)
    if not selection_matches(native['selection'],selected): raise CashAppError('native_selection_mismatch')
    selected_after = selection_from_state(native['selection']['settings'],native['after'])
    if selected_after['bar'] != selected['bar']: selected_after['asap_selected'] = False
    selected_after = as_recorded(native['selection_after'],selected_after)
    if not selection_matches(native['selection_after'],selected_after): raise CashAppError('native_selection_mismatch')
    before = fulfillment(location, selected, observed_at=selected['observed_at'])
    after = fulfillment(location, selected_after, observed_at=selected_after['observed_at'])
    if not instant(before['observed_at']) <= start <= finish <= instant(after['observed_at']): raise CashAppError('context_window_mismatch')
    backend = read_object(proof['backend']); egress = read_object(proof['egress'])
    if proof.get('screenshot'):read_artifact(proof['screenshot'])
    if (backend.get('backend') != 'official-camoufox' or type(backend.get('headless')) is not bool
            or (require_headed and backend.get('headless') is not False) or not egress.get('verified')):
        raise CashAppError('runtime_unverified')
    if requested:=backend.get('requested_context'):
        if requested.get('geo_mode') not in ('explicit-wins','session-location') or requested.get('locale')!='en-US':raise CashAppError('unsupported_native_market_context')
        for observed in (native['before'],native['after']):
            if (observed.get('language','').lower()!='en-us' or observed.get('browser_language','').lower()!='en-us'
                    or observed.get('browser_timezone')!=requested.get('timezone')):
                raise CashAppError('native_market_context_mismatch')
    if not capture.get('cleanup_verified'): raise CashAppError('cleanup_unverified')
    summary = completion(terminal=parsed['terminal'], graph_valid=parsed['graph_valid'], nonempty=bool(parsed['items']),
        fulfillment_verified=before['accepted'] and after['accepted'], latest_attempt_valid=True, warnings=parsed['warnings'])
    if capture.get('completion') != summary or capture.get('complete') != summary['complete']:
        raise CashAppError('completion_mismatch')
    return {'capture': capture, 'parsed': parsed, 'completion': summary}


def record_history(output, ident, ctx, parsed, packet, run_id, complete):
    scope = {'provider': 'cashapp', 'restaurant_id': ident['location_token'], 'source_url': ident['source_url'], 'order_mode': 'pickup'}
    # Cards only: the bulk graph is stored once via content-addressed artifacts.
    return record_observation(str(output) + '.history.json', scope=scope,
        items=[{'item_id': i['id'], 'category_ids': i['category_ids'], 'fields': {'name': i['title'],
            'min_price_minor': min(v['price_money']['amount'] for v in i['variants']),
            'max_price_minor': max(v['price_money']['amount'] for v in i['variants'])}} for i in parsed['items'].values()],
        categories={k: v['name'] for k,v in parsed['categories'].items()},
        started_at=packet['started_at'], finished_at=packet['finished_at'], timezone=ident['timezone'],
        context=ctx, complete=complete, stop_reason='scoped_menu_complete' if complete else 'preview_or_partial',
        warnings=parsed['warnings'] + ([] if complete else ['unverified_served_context']),
        diagnostics={'run_id': run_id, 'graph_signature': parsed['graph_signature']}, observation_id=run_id)


def metrics(output, source_url=None, *, max_age_hours=DEFAULT_MAX_AGE_HOURS, expected_location_id=None, require_headed=False):
    base = {'successful': 0, 'menu_complete': False, 'runtime_verified': False, 'state': 'missing',
        'latest_attempt': None, 'failure_kind': None, 'failure_effect': None, 'context': None}
    try:
        report = load_checkpoint(str(output) + '.attempts.json'); work = load_checkpoint(str(output) + '.checkpoint.json')
        if expected_location_id and (work or {}).get('identity') and work['identity']['location_token']!=expected_location_id:
            raise CashAppError('identity_mismatch')
        reports = [r for r in (report, (work or {}).get('last_attempt')) if r]
        if reports:
            report = max(reports, key=lambda r: instant(r['started_at']))
            if report.get('platform') != 'cashapp' or source_url and canonical_url(report['source_url']) != canonical_url(source_url): raise CashAppError('identity_mismatch')
            base['latest_attempt'] = report
        capture = load_checkpoint(output)
        useful,rejected=useful_acquisitions(work,max_age_hours=max_age_hours,require_headed=require_headed)
        base.update(successful=useful,useful_rejections=rejected)
        if not capture:
            if useful:base['state']='partial'
            return base
        result = checked_capture(capture, max_age_hours=max_age_hours, expected_url=source_url, require_headed=require_headed)
        if expected_location_id and capture['identity']['location_token']!=expected_location_id:raise CashAppError('identity_mismatch')
        latest = bool(report and report.get('run_id') == capture['run_id'] and report.get('status') in ('complete','partial'))
        base.update(successful=result['parsed']['counts']['items'], runtime_verified=True,
            menu_complete=latest and result['completion']['complete'], context=capture['context'],
            capture_run_id=capture['run_id'],latest_attempt_valid=latest,
            state='complete' if latest and result['completion']['complete'] else 'partial')
    except CashAppError as e:
        base.update(state='stale' if e.code == 'stale_acquisition' else 'damaged', failure_kind=e.code,
            failure_effect=None if e.code == 'stale_acquisition' else 'target')
    except (OSError, ValueError, KeyError, TypeError): base.update(state='damaged', failure_kind='evidence_invalid', failure_effect='target')
    return base
