"""Hash-authenticated HungerRush sources over shared atomic storage and history."""
from copy import deepcopy
from datetime import datetime,timezone,timedelta
import hashlib
import json
import math
import re
from pathlib import Path
from menu_capture_storage import atomic_json,atomic_write,read_artifact,load_checkpoint
import menu_observation_history as history
from menu_virtualized_discovery import discover_static,Observation
from hungerrush_contract import *
from hungerrush_data import parse_category,parse_detail,parse_shell

STORAGE_VERSION = 1
TABLE_KEY = 'option_groups_table'
VERSION_KEY = 'option_groups_storage_version'
REF_PREFIX = 'og_'
_ITEM_TOKEN = '__HR_ITEM__'
_DETAIL_GROUP_SECTIONS = ('sizes', 'modifiers', 'preferences', 'half_controls')


def _is_group_ref(value):
    return isinstance(value, str) and value.startswith(REF_PREFIX) and len(value) >= 8


def _intern_group(group, table):
    encoded = json.dumps(group, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    gid = REF_PREFIX + hashlib.sha256(encoded).hexdigest()[:10]
    if gid not in table:
        table[gid] = group
    return gid


def _contains_token(obj):
    if isinstance(obj, str):
        return _ITEM_TOKEN in obj
    if isinstance(obj, list):
        return any(_contains_token(x) for x in obj)
    if isinstance(obj, dict):
        return any(_contains_token(k) or _contains_token(v) for k, v in obj.items())
    return False


def _templatize(obj, ident):
    prefix = ident + '_'
    tprefix = _ITEM_TOKEN + '_'
    if isinstance(obj, str):
        return _ITEM_TOKEN if obj == ident else obj.replace(prefix, tprefix)
    if isinstance(obj, list):
        return [_templatize(x, ident) for x in obj]
    if isinstance(obj, dict):
        return {_templatize(k, ident): _templatize(v, ident) for k, v in obj.items()}
    return obj


def _instantiate(obj, ident):
    prefix = ident + '_'
    tprefix = _ITEM_TOKEN + '_'
    if isinstance(obj, str):
        return ident if obj == _ITEM_TOKEN else obj.replace(tprefix, prefix)
    if isinstance(obj, list):
        return [_instantiate(x, ident) for x in obj]
    if isinstance(obj, dict):
        return {_instantiate(k, ident): _instantiate(v, ident) for k, v in obj.items()}
    return obj


def _compact_detail(detail, table):
    if not isinstance(detail, dict):
        return deepcopy(detail)
    ident = detail.get('item_id')
    use_token = isinstance(ident, str) and bool(re.fullmatch(r'i\d+', ident)) and not _contains_token(detail)
    tmpl = (lambda v: _templatize(v, ident)) if use_token else deepcopy
    out = dict(detail)
    by_id = {}
    for sec in _DETAIL_GROUP_SECTIONS:
        for idx, row in enumerate(detail.get(sec) or []):
            if isinstance(row, dict):
                by_id.setdefault((row.get('id'), row.get('control_type')), []).append((sec, idx, row))
    for sec in _DETAIL_GROUP_SECTIONS:
        rows = detail.get(sec)
        if isinstance(rows, list) and rows:
            t_rows = []
            for r in rows:
                rc = tmpl(r)
                if sec == 'modifiers' and isinstance(rc.get('quantity_choices'), list) and rc['quantity_choices']:
                    rc['quantity_choices'] = _intern_group({'kind': 'choice_list', 'options': rc['quantity_choices']}, table)
                if sec in ('preferences', 'half_controls') and isinstance(rc.get('choices'), list) and rc['choices']:
                    rc['choices'] = _intern_group({'kind': 'choice_list', 'options': rc['choices']}, table)
                t_rows.append(rc)
            grp = {'kind': sec, 'options': t_rows}
            if use_token:
                grp['item_prefix_token'] = _ITEM_TOKEN
            out[sec] = _intern_group(grp, table)
    controls = detail.get('controls')
    if isinstance(controls, list) and controls:
        entries = []
        for c in controls:
            matched = None
            if isinstance(c, dict):
                for sec, idx, orig in by_id.get((c.get('id'), c.get('control_type')), ()):
                    if c == orig:
                        matched = {'$ref': sec, 'index': idx}
                        break
            if matched is not None:
                entries.append(matched)
            else:
                cc = tmpl(c)
                if isinstance(cc.get('choices'), list) and cc['choices']:
                    cc['choices'] = _intern_group({'kind': 'choice_list', 'options': cc['choices']}, table)
                if isinstance(cc.get('quantity_choices'), list) and cc['quantity_choices']:
                    cc['quantity_choices'] = _intern_group({'kind': 'choice_list', 'options': cc['quantity_choices']}, table)
                entries.append(cc)
        grp = {'kind': 'controls', 'entries': entries}
        if use_token:
            grp['item_prefix_token'] = _ITEM_TOKEN
        out['controls'] = _intern_group(grp, table)
    return out


def _expand_detail(detail, table):
    if not isinstance(detail, dict):
        return deepcopy(detail)
    out = dict(detail)
    ident = out.get('item_id')
    for sec in _DETAIL_GROUP_SECTIONS:
        val = out.get(sec)
        if _is_group_ref(val):
            if val not in table:
                raise HungerRushError('missing_option_group_ref', val)
            grp = table[val]
            tok = grp.get('item_prefix_token')
            rows = []
            for r in grp['options']:
                rc = dict(r)
                for ckey in ('quantity_choices', 'choices'):
                    ref = rc.get(ckey)
                    if _is_group_ref(ref):
                        if ref not in table:
                            raise HungerRushError('missing_option_group_ref', ref)
                        rc[ckey] = deepcopy(table[ref]['options'])
                if tok and isinstance(ident, str):
                    rc = _instantiate(rc, ident)
                else:
                    rc = deepcopy(rc)
                rows.append(rc)
            out[sec] = rows
    cval = out.get('controls')
    if _is_group_ref(cval):
        if cval not in table:
            raise HungerRushError('missing_option_group_ref', cval)
        grp = table[cval]
        tok = grp.get('item_prefix_token')
        controls = []
        for entry in grp['entries']:
            if isinstance(entry, dict) and '$ref' in entry and 'index' in entry:
                sec = entry['$ref']
                idx = entry['index']
                if sec not in _DETAIL_GROUP_SECTIONS or not isinstance(out.get(sec), list) or not isinstance(idx, int) or not (0 <= idx < len(out[sec])):
                    raise HungerRushError('invalid_option_group_ref', str(entry))
                controls.append(deepcopy(out[sec][idx]))
            else:
                cc = dict(entry)
                for ckey in ('choices', 'quantity_choices'):
                    ref = cc.get(ckey)
                    if _is_group_ref(ref):
                        if ref not in table:
                            raise HungerRushError('missing_option_group_ref', ref)
                        cc[ckey] = deepcopy(table[ref]['options'])
                if tok and isinstance(ident, str):
                    cc = _instantiate(cc, ident)
                else:
                    cc = deepcopy(cc)
                controls.append(cc)
        out['controls'] = controls
    return out


def compact_hungerrush_document(doc):
    """Losslessly deduplicate HungerRush units[*].detail into top-level option_groups_table."""
    if not isinstance(doc, dict) or not isinstance(doc.get('units'), dict):
        return deepcopy(doc)
    working = expand_hungerrush_document(doc) if TABLE_KEY in doc else doc
    table = {}
    out = {k: v for k, v in working.items() if k not in ('units', TABLE_KEY, VERSION_KEY)}
    new_units = {}
    for key, unit in working['units'].items():
        if isinstance(unit, dict) and isinstance(unit.get('detail'), dict):
            uc = dict(unit)
            uc['detail'] = _compact_detail(unit['detail'], table)
            new_units[key] = uc
        else:
            new_units[key] = unit
    if table:
        out[VERSION_KEY] = STORAGE_VERSION
        out[TABLE_KEY] = table
    out['units'] = new_units
    return out


def expand_hungerrush_document(doc):
    """Transparently expand option_groups_table refs in HungerRush captures/checkpoints."""
    if not isinstance(doc, dict) or TABLE_KEY not in doc:
        return doc
    table = doc.get(TABLE_KEY)
    if not isinstance(table, dict):
        raise HungerRushError('invalid_option_groups_table')
    out = {k: v for k, v in doc.items() if k not in ('units', TABLE_KEY, VERSION_KEY)}
    units = doc.get('units')
    if isinstance(units, dict):
        new_units = {}
        for key, unit in units.items():
            if isinstance(unit, dict) and isinstance(unit.get('detail'), dict):
                uc = dict(unit)
                uc['detail'] = _expand_detail(unit['detail'], table)
                new_units[key] = uc
            else:
                new_units[key] = unit
        out['units'] = new_units
    return out


def read_checkpoint(path):
    doc = load_checkpoint(path)
    return expand_hungerrush_document(doc) if doc is not None else None


def read_publication(path):
    doc = load_checkpoint(path)
    return expand_hungerrush_document(doc) if doc is not None else None

def now():return datetime.now(timezone.utc).isoformat()
def instant(v):
    t=datetime.fromisoformat(v.replace('Z','+00:00'))
    if t.utcoffset()is None:raise HungerRushError('invalid_capture_time')
    return t

def artifact(output,label,value,run_id):
    folder=Path(str(output)+'.raw');folder.mkdir(parents=True,exist_ok=True);folder.chmod(0o700)
    value=deepcopy(value)
    if isinstance(value,dict)and isinstance(value.get('body'),str):
        body=value.pop('body').encode();checksum=hashlib.sha256(body).hexdigest();path=folder/('body-'+checksum+'.txt')
        if path.exists():
            if path.read_bytes()!=body:raise HungerRushError('damaged_source_blob')
            ref={'path':str(path.resolve()),'sha256':checksum}
        else:ref=atomic_write(path,body)
        value['body_reference']=ref
    wrapper={'schema_version':1,'platform':'hungerrush','run_id':run_id,'label':label,'data':value}
    return atomic_json(folder/(label+'-'+digest(wrapper)+'.json'),wrapper)

def read(ref,run_id=None):
    w=json.loads(read_artifact(ref));v=deepcopy(w['data'])
    if w.get('schema_version')!=1 or w.get('platform')!='hungerrush'or run_id is not None and w.get('run_id')!=run_id:raise HungerRushError('invalid_artifact_binding')
    if isinstance(v,dict)and'body_reference'in v:v['body']=read_artifact(v.pop('body_reference')).decode()
    return v

def validate_age(age):
    if isinstance(age,bool)or not isinstance(age,(int,float))or not math.isfinite(age)or age<=0:raise HungerRushError('invalid_max_age')
    return age

def fresh(packet,age,clock):
    validate_age(age);start=instant(packet['started_at']);finish=instant(packet['finished_at'])
    if not start<=finish<=clock or clock-start>timedelta(hours=age):raise HungerRushError('stale_evidence')

def item_key(item):return digest({k:item[k]for k in ('item_id','request_context')})
def merge_items(a,b):
    omitted={'memberships','raw_attributes','source_membership_attributes'}
    if {k:v for k,v in a.items()if k not in omitted}!={k:v for k,v in b.items()if k not in omitted}:raise HungerRushError('conflicting_item_context')
    def request_attributes(row):return {k:v for k,v in row['raw_attributes'].items()if k not in ('data-item-grp','style')}
    if request_attributes(a)!=request_attributes(b):raise HungerRushError('conflicting_item_context')
    sources={**a.get('source_membership_attributes',{m:a['raw_attributes']for m in a['memberships']}),**b.get('source_membership_attributes',{m:b['raw_attributes']for m in b['memberships']})}
    return {**a,'memberships':sorted(set(a['memberships'])|set(b['memberships'])),'source_membership_attributes':sources}

def inventory(packets,identity):
    rows={}
    for category,packet in packets.items():
        parsed=parse_category(packet,identity,category)
        for row in parsed['items']:
            key=item_key(row);rows[key]=merge_items(rows[key],row)if key in rows else row
    # Shared static validator validates deterministic complete server fragments, without extra live fetches.
    items=sorted(rows.values(),key=item_key)
    result=discover_static(lambda:Observation(items,{'categories':sorted(packets)}),item_key,max_observations=3,stable_frames=2,min_observations=3,timeout_s=1)
    if result.progress['stop_reason']!='inventory_stable':raise HungerRushError('incomplete_inventory')
    return result.items

def signature(items):return digest(sorted(items,key=item_key))
def roster_signature(rows):
    return digest(sorted((r['url'],r['label'],r['raw_attributes'].get('title'))for r in rows))
def record(output,identity,ctx,items,packets,run_id,phase):
    categories={k:k for k in packets}
    start=min((p['started_at']for p in packets.values()),default=now());end=max((p['finished_at']for p in packets.values()),default=start)
    return history.record_observation(str(output)+'.discovery-history.json',scope={'provider':'hungerrush','restaurant_id':digest({k:identity[k]for k in ('site_id','business_id','store_id')}),'source_url':identity['source_url'],'order_mode':'pickup'},
        items=[{'item_id':item_key(i),'category_ids':i['memberships'],'fields':{k:i[k]for k in ('item_id','name','description','displayed_price_text')}}for i in items],
        categories=categories,started_at=start,finished_at=end,timezone=ctx['timezone'],context=ctx,
        complete=False,stop_reason=phase,warnings=['bounded_category_scope','pickup_time_unverified','numeric_modifier_charges_unsupported'],
        diagnostics={'run_id':run_id,'phase':phase},observation_id=run_id+'-'+phase)

def reusable(unit,item,ctx,*,max_age_hours,clock,require_headed=False):
    from hungerrush_daypart import strip_daypart_item_fields
    base_item=strip_daypart_item_fields(item)
    if unit.get('context')!=ctx or unit.get('parser_version')!=PARSER_VERSION or unit.get('task')!=detail_task(base_item,ctx):raise HungerRushError('receipt_context_mismatch')
    if unit.get('item_binding')!=base_item:raise HungerRushError('item_binding_changed')
    age=min(max_age_hours,validate_age(unit['max_age_hours']))
    if unit.get('acquisition_category_receipts'):
        import hungerrush_category_acquisition as category_acquisition
        original={k:category_acquisition.validate(r,url=k,ctx=ctx,roster_signature=unit['acquisition_roster_signature'],max_age_hours=age,clock=clock,require_runtime=True,require_headed=require_headed)[0]for k,r in unit['acquisition_category_receipts'].items()}
        if {k:r['source']for k,r in unit['acquisition_category_receipts'].items()}!=unit['acquisition_inventory']:raise HungerRushError('original_category_receipt_binding_mismatch')
    else:original={k:read(r,unit['acquired_run_id'])for k,r in unit['acquisition_inventory'].items()}
    for p in original.values():fresh(p,age,clock)
    if base_item not in inventory(original,ctx['identity']):raise HungerRushError('original_inventory_binding_changed')
    packet=read(unit['source'],unit['acquired_run_id'])
    if packet.get('method')!='GET'or packet.get('credentials_mode')!='same-origin'or packet.get('header_names')!=['X-Requested-With']:raise HungerRushError('invalid_request_recipe')
    fresh(packet,age,clock)
    if max(instant(p['finished_at'])for p in original.values())>instant(packet['started_at']):raise HungerRushError('detail_precedes_original_inventory')
    parsed=parse_detail(packet,ctx['identity'],base_item)
    if parsed!=unit['detail']or parsed['coverage']['observed_controls']is not True:raise HungerRushError('receipt_projection_mismatch')
    return parsed

def scan(work,items,ctx,*,max_age_hours,clock,require_headed=False):
    work=expand_hungerrush_document(work) if isinstance(work,dict) else work
    good={};rejected={}
    for item in items:
        key=detail_task(item,ctx)['key'];u=work.get('units',{}).get(key)
        if u:
            try:good[key]=reusable(u,item,ctx,max_age_hours=max_age_hours,clock=clock,require_headed=require_headed)
            except (ValueError,KeyError,TypeError,OSError)as e:rejected[key]=getattr(e,'code',type(e).__name__)
    return good,rejected

def validate_publication(value,*,output=None,max_age_hours=24,clock=None,requested_time=None,require_headed=False):
    value=expand_hungerrush_document(value)
    if isinstance(value.get('daypart_coverage'),dict)and value['daypart_coverage'].get('merged')is True:
        from hungerrush_daypart import validate_merged_publication
        return validate_merged_publication(value,output=output,max_age_hours=max_age_hours,clock=clock,requested_time=requested_time,require_headed=require_headed)
    from hungerrush_daypart import strip_daypart_item_fields
    clock=clock or datetime.now(timezone.utc);max_age_hours=min(validate_age(max_age_hours),validate_age(value['max_age_hours']))
    if value.get('platform')!='hungerrush'or value.get('source_schema')!=SOURCE_SCHEMA or value.get('parser_version')!=PARSER_VERSION:raise HungerRushError('unsupported_capture')
    ctx=value['context'];validate_identity(ctx['identity'],value['source_url']);require_supported(mode=ctx['mode'],capability=value['capability'])
    if requested_time!=ctx['requested_time']:raise HungerRushError('requested_time_mismatch')
    if ctx['orderable_verified']or ctx['accepted_time']is not None:raise HungerRushError('unsupported_orderability_claim')
    run=value['capture_run']
    if not all(run.get(k)is True for k in ('backend_verified','egress_verified','cleanup_verified')):raise HungerRushError('invalid_runtime')
    backend=read(value['evidence']['backend'],run['run_id']);egress=read(value['evidence']['egress'],run['run_id'])
    if backend.get('backend')!='official-camoufox'or (require_headed and backend.get('headless')is not False) or egress.get('verified')is not True or egress.get('browser_sha256')==egress.get('direct_sha256'):raise HungerRushError('invalid_runtime')
    proof=read(value['evidence']['setup'],run['run_id']);final_native=read(value['evidence']['final_setup'],run['run_id'])
    shells=[parse_shell(proof['native']['html'],proof['native']['url']),parse_shell(final_native['html'],final_native['url'])]
    if proof['context']!=ctx or any(s['identity']!={k:v for k,v in ctx['identity'].items()if k!='bundle_sha256'}or s['mode_selected']!='pickup'for s in shells):raise HungerRushError('setup_context_mismatch')
    if 'bundle_sha256'in ctx['identity']:
        bundle=read(proof['source_bundle'],run['run_id']);fresh(bundle,max_age_hours,clock)
        if bundle['url']!=ctx['identity']['bundle_url']or hashlib.sha256(bundle['body'].encode()).hexdigest()!=ctx['identity']['bundle_sha256']:raise HungerRushError('bundle_hash_mismatch')
    if roster_signature(shells[0]['categories'])!=roster_signature(shells[1]['categories']):raise HungerRushError('category_roster_drift')
    if not set(value['category_scope'])<=set(r['url']for r in shells[0]['categories']):raise HungerRushError('category_scope_mismatch')
    maps=[];packet_maps=[]
    for phase in ('initial','final'):
        if value['evidence'].get('category_receipts'):
            import hungerrush_category_acquisition as category_acquisition
            rows=value['evidence']['category_receipts'][phase]
            if {k:r['source']for k,r in rows.items()}!=value['evidence'][phase]:raise HungerRushError('category_source_binding_mismatch')
            packets={k:category_acquisition.validate(r,url=k,ctx=ctx,roster_signature=roster_signature(shells[0]['categories']),max_age_hours=max_age_hours,clock=clock,require_runtime=True,require_headed=require_headed)[0]for k,r in rows.items()}
        else:packets={k:read(r,run['run_id'])for k,r in value['evidence'][phase].items()}
        packet_maps.append(packets)
        if set(packets)!=set(value['category_scope']):raise HungerRushError('incomplete_category_acquisition')
        for p in packets.values():fresh(p,max_age_hours,clock)
        maps.append(inventory(packets,ctx['identity']))
    first=min(instant(p['started_at'])for p in packet_maps[0].values());last=max(instant(p['finished_at'])for p in packet_maps[1].values())
    if value['evidence'].get('category_receipts'):
        current_packets=[packet_maps[n][url]for n,phase in enumerate(('initial','final'))for url,row in value['evidence']['category_receipts'][phase].items()if row['run_id']==run['run_id']]
        valid=instant(run['started_at'])<=instant(egress['verified_at'])<=instant(run['finished_at'])and all(instant(egress['verified_at'])<=instant(p['started_at'])<=instant(p['finished_at'])<=instant(run['finished_at'])for p in current_packets)
    else:valid=instant(run['started_at'])<=instant(egress['verified_at'])<=first<=last<=instant(run['finished_at'])
    if not valid:raise HungerRushError('invalid_runtime_window')
    if signature(maps[0])!=signature(maps[1])or maps[0]!=[strip_daypart_item_fields(r)for r in value['result']]:raise HungerRushError('inventory_drift')
    units=value['units'];good={}
    for item in maps[0]:
        key=detail_task(item,ctx)['key']
        if key in units:good[key]=reusable(units[key],item,ctx,max_age_hours=max_age_hours,clock=clock,require_headed=require_headed)
    detail_windows=[read(units[k]['source'])for k in good]+[read(r,run['run_id'])for r in value['evidence'].get('detail_acquisitions',[])]
    cutoff=max([instant(p['finished_at'])for p in packet_maps[0].values()]+[instant(p['finished_at'])for p in detail_windows])
    if any(instant(p['started_at'])<cutoff for p in packet_maps[1].values()):raise HungerRushError('final_bookend_precedes_detail_or_source')
    keys=[detail_task(i,ctx)['key']for i in maps[0]if i['has_options']]
    if value['catalog_only_item_ids']!=[i['item_id']for i in maps[0]if not i['has_options']]:raise HungerRushError('invalid_catalog_only_scope')
    expected=completion_summary(catalog_complete=True,inventory_keys=keys,successful_keys=list(good),latest_attempt_valid=True,context_verified=False,selected_keys=value['selected_keys'],deferred_keys=value['deferred_keys'])
    if expected!=value['completion']or value['complete']!=expected['complete']:raise HungerRushError('invalid_completion_claim')
    if output is not None:
        current=load_checkpoint(str(output)+'.attempts.json');work=read_checkpoint(str(output)+'.checkpoint.json')
        expected_scope={'provider':'hungerrush','restaurant_id':digest({k:ctx['identity'][k]for k in ('site_id','business_id','store_id')}),'source_url':ctx['identity']['source_url'],'order_mode':'pickup'}
        hist=history.read_history(str(output)+'.discovery-history.json',scope=expected_scope)
        if not hist:raise HungerRushError('observation_history_missing')
        for phase,rows,packets in zip(('initial','final'),maps,packet_maps):
            if value['evidence'].get('category_receipts'):
                for url,row in value['evidence']['category_receipts'][phase].items():
                    category_acquisition.observation_binding(hist,row,packets[url],parse_category(packets[url],ctx['identity'],url))
                continue
            snap=next((s for s in hist['snapshots']if s['observation_id']==run['run_id']+'-'+phase),None)
            expected_inventory=history.normalize_inventory([{'item_id':item_key(i),'category_ids':i['memberships'],'fields':{k:i[k]for k in ('item_id','name','description','displayed_price_text')}}for i in rows],{k:k for k in packets})
            if not snap or snap['context']!=ctx or history.inventory_for(hist,snap)!=expected_inventory or snap['complete']is not False:raise HungerRushError('observation_history_binding_mismatch')
        if not current or current.get('run_id')!=run['run_id']or current.get('status')not in ('partial','complete')or current!=work.get('last_attempt'):raise HungerRushError('newer_attempt_invalidates_output')
        pub=expand_hungerrush_document(read(current['publication'],run['run_id']))
        if pub!=value or any(work['units'].get(k)!=u for k,u in value['units'].items()):raise HungerRushError('current_publication_binding_mismatch')
    return value
