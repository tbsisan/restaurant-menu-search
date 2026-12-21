"""Reusable category fragments and genuine per-fragment observation receipts.

Uses shared storage/history; no transport, scheduler or independent queue lives
here. Replaying a receipt does not write history or renew its source window.
"""
from datetime import datetime,timezone
from copy import deepcopy
from hungerrush_contract import SOURCE_SCHEMA,PARSER_VERSION,HungerRushError,digest
from hungerrush_data import parse_category
import hungerrush_capture_storage as storage
import menu_observation_history as history

def record_fragment(output,identity,ctx,url,packet,run_id,phase):
    parsed=parse_category(packet,identity,url);obs_id=run_id+'-'+phase+'-'+digest(url)[:12]
    scope={'provider':'hungerrush','restaurant_id':digest({k:identity[k]for k in ('site_id','business_id','store_id')}),'source_url':identity['source_url'],'order_mode':'pickup'}
    history.record_observation(str(output)+'.discovery-history.json',scope=scope,
        items=[{'item_id':storage.item_key(i),'category_ids':i['memberships'],'fields':{k:i[k]for k in ('item_id','name','description','displayed_price_text')}}for i in parsed['items']],
        categories={url:url},started_at=packet['started_at'],finished_at=packet['finished_at'],timezone=ctx['timezone'],context=ctx,complete=False,
        stop_reason=phase,warnings=['bounded_category_scope','pickup_time_unverified','numeric_modifier_charges_unsupported'],diagnostics={'run_id':run_id,'phase':phase,'category_url':url},observation_id=obs_id)
    return obs_id

def receipt(*,source,url,ctx,run_id,phase,roster_signature,max_age_hours,observation_id,runtime_evidence=None):
    storage.validate_age(max_age_hours)
    return {'schema_version':1,'platform':'hungerrush','kind':'category_fragment','source_schema':SOURCE_SCHEMA,'parser_version':PARSER_VERSION,
            'source':deepcopy(source),'category_url':url,'context':deepcopy(ctx),'run_id':run_id,'phase':phase,'roster_signature':roster_signature,
            'max_age_hours':max_age_hours,'observation_id':observation_id,'runtime_evidence':deepcopy(runtime_evidence)}

def validate(row,*,url,ctx,roster_signature,max_age_hours,clock=None,require_runtime=False,require_headed=False):
    if (row.get('schema_version')!=1 or row.get('platform')!='hungerrush'or row.get('kind')!='category_fragment'
            or row.get('source_schema')!=SOURCE_SCHEMA or row.get('parser_version')!=PARSER_VERSION):raise HungerRushError('category_receipt_incompatible')
    if row.get('category_url')!=url or row.get('context')!=ctx or row.get('roster_signature')!=roster_signature:raise HungerRushError('category_receipt_context_mismatch')
    packet=storage.read(row['source'],row['run_id']);storage.fresh(packet,min(max_age_hours,storage.validate_age(row['max_age_hours'])),clock or datetime.now(timezone.utc))
    if packet.get('method')!='GET'or packet.get('credentials_mode')!='same-origin':raise HungerRushError('invalid_category_request_recipe')
    runtime=row.get('runtime_evidence')
    if require_runtime and not runtime:raise HungerRushError('category_runtime_missing')
    if runtime:
        backend=storage.read(runtime['backend'],row['run_id']);egress=storage.read(runtime['egress'],row['run_id']);proof=storage.read(runtime['setup'],row['run_id'])
        if (backend.get('backend')!='official-camoufox'
                or (require_headed and backend.get('headless')is not False)
                or egress.get('verified')is not True or egress.get('browser_sha256')==egress.get('direct_sha256')
                or proof.get('context')!=ctx or storage.instant(egress['verified_at'])>storage.instant(packet['started_at'])):raise HungerRushError('category_runtime_invalid')
    parsed=parse_category(packet,ctx['identity'],url)
    return packet,parsed

def observation_binding(hist,row,packet,parsed):
    snap=next((s for s in hist['snapshots']if s['observation_id']==row['observation_id']),None)
    expected=history.normalize_inventory([{'item_id':storage.item_key(i),'category_ids':i['memberships'],'fields':{k:i[k]for k in ('item_id','name','description','displayed_price_text')}}for i in parsed['items']],{row['category_url']:row['category_url']})
    if (not snap or snap['context']!=row['context']or history.inventory_for(hist,snap)!=expected or snap['complete']is not False
            or storage.instant(snap['started_at'])!=storage.instant(packet['started_at'])or storage.instant(snap['finished_at'])!=storage.instant(packet['finished_at'])):raise HungerRushError('category_observation_binding_mismatch')
    return snap

def selection_scope(category_urls,requested_item_id):
    return digest({'categories':sorted(category_urls),'requested_item_id':requested_item_id})

def compatible_selection(previous,scope,eligible_keys):
    """A prior wider batch must never escape a new caller's explicit item scope."""
    if previous.get('scope_key')==scope:return deepcopy(previous)
    if previous.get('scope_key')is None and set(previous.get('selected_keys',[]))<=set(eligible_keys):return deepcopy(previous)
    return {}
