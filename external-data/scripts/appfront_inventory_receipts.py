"""Replay source/native inventory gates from hash-verified acquisition evidence."""
from collections import Counter
from copy import deepcopy
from datetime import datetime,timezone
import math

from appfront_contract import AppFrontError,instant,digest,verify_fulfillment
from appfront_capture_storage import read,validate_packet
from appfront_data import parse_catalog,parse_directory,INTERPRETATION_VERSION
from appfront_browser import native_observation
from appfront_inventory import evaluate_inventory,bind_native,parse_popularity


def validate_inventory_document(document,*,max_age_hours=24,clock=None,popularity_ids=()):
    if document.get('kind')!='inventory_validation_evidence'or document.get('platform')!='appfront':raise AppFrontError('invalid_inventory_evidence')
    if isinstance(max_age_hours,bool)or not isinstance(max_age_hours,(int,float))or not math.isfinite(max_age_hours)or max_age_hours<=0:
        raise AppFrontError('invalid_freshness_policy')
    clock=clock or datetime.now(timezone.utc);run=document['run_id'];context=document['context'];refs=document['evidence']
    setup=read(refs['setup'],run);directory=validate_packet(read(refs['directory'],run))
    identity=parse_directory(directory['body'],source_url=directory['requested_url'],branch_id=context['branch_id'])
    if setup['context']!=context or setup['identity']!=identity or document['identity']!=identity:raise AppFrontError('inventory_setup_mismatch')
    for key in ('source_origin','business_id','branch_id','pos_inner_menu_id','serving_option_id','timezone'):
        if identity[key]!=context[key]:raise AppFrontError('inventory_identity_mismatch')
    packets={key:read(refs[key],run)for key in ('initial_catalog','final_catalog','best_sellers','availability')}
    for key,packet in packets.items():
        validate_packet(packet)
        verify_fulfillment(context,packet['native_before'],packet['native_after'],started_at=packet['started_at'],finished_at=packet['finished_at'])
        for phase in ('native_before','native_after'):
            if native_observation(packet[phase]['raw_state'],identity,context['schedule'])!=packet[phase]:raise AppFrontError('native_context_projection_mismatch')
        age=(clock-instant(packet['started_at'])).total_seconds()
        if age<0 or age>max_age_hours*3600:raise AppFrontError('inventory_evidence_stale')
    first,last=packets['initial_catalog'],packets['final_catalog']
    catalogs=[parse_catalog(p['body'],context,request_url=p['requested_url'],
                            interpretation_version=document.get('interpretation_version',INTERPRETATION_VERSION))for p in (first,last)]
    if catalogs[0]['inventory_version']!=catalogs[1]['inventory_version']:raise AppFrontError('inventory_changed_during_capture')
    initial=evaluate_inventory(catalogs[0],packets['availability']['body'],observed_at=first['finished_at'])
    final=evaluate_inventory(catalogs[1],packets['availability']['body'],observed_at=last['finished_at'])
    catalogs[0]['branch_availability']=deepcopy(initial['availability_current'])
    if any(initial[k]!=final[k]for k in ('ordinary_rule_fingerprint','offer_listing_fingerprint','time_basis')):raise AppFrontError('inventory_applicability_changed')
    frames=read(refs['discovery'],run);progress=frames['state']
    native_frames=[read(reference,run)for reference in frames['frames']]
    normalize=lambda cards:Counter((c['sectionId'],c['name'],c.get('text'))for c in cards)
    stable=(len(native_frames)>=3 and progress['stop_reason']=='inventory_stable'
            and all(n['url']==native_frames[0]['url']for n in native_frames)
            and all(normalize(n['cards'])==normalize(native_frames[0]['cards'])for n in native_frames))
    for state in native_frames:
        observed=native_observation(state,identity,context['schedule'])
        if observed['accepted']is not True:raise AppFrontError('native_context_changed')
        if not instant(first['finished_at'])<=instant(state['observed_at'])<=instant(last['started_at']):raise AppFrontError('native_frame_outside_bookends')
    native=read(refs['native_final'],run)
    if normalize(native['cards'])!=normalize(native_frames[-1]['cards']):raise AppFrontError('native_inventory_changed')
    popularity=parse_popularity(packets['best_sellers']['body'],catalogs[0],initial['ordinary_item_ids'])
    if popularity_ids and list(popularity_ids)!=popularity['item_ids']:raise AppFrontError('popularity_identity_mismatch')
    gate=bind_native(catalogs[0],initial,native['cards'],popularity_ids=popularity['item_ids']if popularity['supported']else(),traversal_complete=stable,context_verified=True)
    binding={'context':context,'inventory_time_basis':initial['time_basis'],'ordinary_rule_fingerprint':initial['ordinary_rule_fingerprint'],
             'offer_listing_fingerprint':initial['offer_listing_fingerprint'],'interpretation_version':catalogs[0]['interpretation_version']}
    return {'catalog':catalogs[0],'identity':identity,'evaluation':initial,'gate':gate,'popularity':popularity,'native':native,'binding':binding,'binding_key':digest(binding),
            'original_started_at':first['started_at'],'original_finished_at':last['finished_at'],'sources':deepcopy(refs),'run_id':run}
