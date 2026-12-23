"""Real parsers/disk evidence with browser I/O simulated; no live traffic."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path

import pytest

import scrape_skytab_menu as scraper
from skytab_capture_storage import checkpoint_path, document, seal
from skytab_coverage import coverage_path
from skytab_data import SkyTabError
from skytab_harvest_metrics import harvest_metrics, assess_attempt, failure_effect
from menu_capture_storage import atomic_json
from test_skytab_capture import args, browser, URL, LARGE, SMALL
from test_skytab_fulfillment_coverage import runtime_browser, B
from test_skytab_runtime import layout_browser


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr('time.sleep', lambda _: None)


def output(tmp_path):
    return scraper.pickup_path(tmp_path/'capture.json')


def capture(tmp_path, *flags, client=None):
    if client is None:
        client, _, _ = browser()
    return scraper.scrape(args(tmp_path, *flags), client)


def metrics(tmp_path, **kwargs):
    return harvest_metrics(output(tmp_path), URL, **kwargs)


def edit(path, change):
    value=json.loads(Path(path).read_text()); change(value); atomic_json(path,value)


def test_missing_and_unsupported_work_are_not_complete(tmp_path):
    missing=metrics(tmp_path)
    assert missing['state']=='missing' and not missing['artifact_complete']
    unsupported=metrics(tmp_path,mode='delivery')
    assert unsupported['state']=='unsupported' and unsupported['failure_effect']=='target'
    assessed=assess_attempt(output(tmp_path),URL,run_id='unsupported-worker',exit_code=2,mode='delivery')
    assert assessed['target_failure']=={'reason':'unsupported_order_mode'} and not assessed['unproductive']


def test_fresh_publication_has_distinct_scope_and_immutable_current_run(tmp_path):
    main=capture(tmp_path)
    value=metrics(tmp_path)
    assert value['state']=='complete' and value['successful']==2 and value['pending_items']==0
    assert value['batch_complete'] and value['menu_complete'] and value['restaurant_complete']
    assert value['runtime_verified'] and value['current_run_reported'] and value['new_successful']==2
    assert value['unadvertised_menus']=='unknown'
    assert document(value['latest_attempt']['capture'])==main
    assessed=assess_attempt(output(tmp_path),URL,run_id=main['capture_run']['run_id'],exit_code=0)
    assert assessed['accepted'] and assessed['artifact_complete'] and not assessed['unproductive']


def test_completed_sample_does_not_complete_menu(tmp_path):
    capture(tmp_path,'--per-category','1','--sample-seed','5')
    value=metrics(tmp_path)
    assert value['batch_complete'] and value['batch_exhausted'] and value['active_batch_pending']==0
    assert value['successful']==1 and value['pending_items']==1
    assert not value['menu_complete'] and not value['restaurant_complete'] and value['state']=='partial'


def test_completed_menu_does_not_complete_restaurant(tmp_path):
    c,_=runtime_browser(multiple=True);capture(tmp_path,client=c)
    value=metrics(tmp_path)
    assert value['menu_complete'] and not value['restaurant_complete']
    assert [r['status'] for r in value['menus']]==['complete','pending']
    c,_=runtime_browser(multiple=True,active=B);capture(tmp_path,client=c)
    assert metrics(tmp_path)['restaurant_complete']


def test_other_scheduled_context_does_not_complete_required_menus(tmp_path):
    slot=(datetime.now(timezone.utc)+timedelta(hours=5)).replace(second=0,microsecond=0)
    c,_=runtime_browser(slot=slot,multiple=True);capture(tmp_path,client=c)
    c,_=runtime_browser(slot=slot+timedelta(minutes=15),active=B,multiple=True);capture(tmp_path,client=c)
    value=metrics(tmp_path)
    assert value['menu_complete'] and not value['restaurant_complete']
    assert [r['status'] for r in value['menus']]==['pending','complete']


def test_requested_context_mismatch_cannot_complete(tmp_path):
    main=capture(tmp_path)
    context={**main['context'],'menu_id':'other-menu'}
    assert not metrics(tmp_path,context=context)['restaurant_complete']


def test_interrupted_unpublished_checkpoint_has_valid_progress(tmp_path):
    def interrupt(url,calls):
        if url.endswith('/'+SMALL):raise KeyboardInterrupt
    c,_,_=browser(fail=interrupt)
    with pytest.raises(KeyboardInterrupt):capture(tmp_path,client=c)
    assert not output(tmp_path).exists()
    value=metrics(tmp_path)
    assert value['successful']==1 and value['pending_items']==1 and value['new_successful']==1
    assert value['active_batch_pending']==1 and not value['menu_complete'] and not value['artifact_complete']
    assessed=assess_attempt(output(tmp_path),URL,run_id=value['run_id'],exit_code=130)
    assert assessed['productive'] and assessed['new_successful']==1
    assert not assessed['unproductive'] and assessed['profile_health_effect']=='neutral'


def test_old_success_cannot_satisfy_new_failed_open_but_receipts_survive(tmp_path):
    old=capture(tmp_path); before=metrics(tmp_path)
    c,_,_=browser();c.health.return_value=False
    settings=args(tmp_path);settings.run_id='new-failed-open'
    with pytest.raises(SkyTabError):scraper.scrape(settings,c)
    assert document(old['runtime_receipt'])
    value=metrics(tmp_path)
    assert value['successful']==2 and value['menu_complete']
    assert not value['restaurant_complete'] and not value['current_run_reported']
    assessed=assess_attempt(output(tmp_path),URL,run_id=settings.run_id,exit_code=2,before=before)
    assert not assessed['accepted'] and not assessed['artifact_complete'] and assessed['new_successful']==0
    assert assessed['failure_kind']=='backend_unavailable' and assessed['failure_effect']=='environment'
    assert not assessed['unproductive']


def test_expected_run_id_and_nonzero_exit_cannot_inherit_success(tmp_path):
    main=capture(tmp_path)
    for run,code in [('other-worker',0),(main['capture_run']['run_id'],2)]:
        value=assess_attempt(output(tmp_path),URL,run_id=run,exit_code=code)
        assert not value['accepted'] and not value['artifact_complete']


def test_newer_partial_inventory_supersedes_old_complete_main(tmp_path):
    capture(tmp_path)
    def interrupt(url,calls):
        if url.endswith('/'+SMALL):raise KeyboardInterrupt
    c,_=layout_browser('price',fail=interrupt)
    with pytest.raises(KeyboardInterrupt):capture(tmp_path,client=c)
    value=metrics(tmp_path)
    assert value['successful']==1 and value['pending_items']==1
    assert value['inventory_run_id']==value['run_id'] and not value['menu_complete']
    assert not value['restaurant_complete']


def test_expired_detail_becomes_pending_and_reopens_batch(tmp_path):
    main=capture(tmp_path)
    # Put the reader just beyond the first detail's TTL, but inside the second.
    first=main['result'][0]['captured_at'];second=main['result'][1]['captured_at']
    now=datetime.fromtimestamp(second+0.01,timezone.utc)
    ttl=(now.timestamp()-(first+second)/2)/3600
    value=metrics(tmp_path,now=now,max_age_hours=ttl)
    assert not value['artifact_complete'] and value['active_batch_pending']>=1
    assert value['successful']<2 and value['pending_items']>=1
    assert any('stale' in row['reason'] for row in value['rejected_details'])


def test_receipts_and_inventory_expire_at_local_day_boundary(tmp_path):
    main=capture(tmp_path)
    tomorrow=datetime.now(timezone.utc)+timedelta(days=1)
    value=metrics(tmp_path,now=tomorrow,max_age_hours=72)
    assert value['state']=='stale' and not value['fresh']
    assert value['successful']==0 and value['pending_items']==2 and value['active_batch_pending']==2


def test_scheduled_slot_expiry_is_not_completion(tmp_path):
    slot=(datetime.now(timezone.utc)+timedelta(hours=2)).replace(second=0,microsecond=0)
    c,_=runtime_browser(slot=slot);capture(tmp_path,client=c)
    value=metrics(tmp_path,now=slot+timedelta(seconds=1))
    assert not value['fresh'] and not value['artifact_complete'] and value['successful']==0


def test_damaged_individual_receipt_is_pending_without_hiding_good_receipt(tmp_path):
    main=capture(tmp_path)
    receipt=document(main['result'][0]['option_receipt'])
    path=Path(receipt['response']['path']);path.write_text('damaged detail')
    value=metrics(tmp_path)
    assert value['successful']==1 and value['pending_items']==1 and value['active_batch_pending']==1
    assert not value['menu_complete'] and not value['artifact_complete']
    assert path.read_text()=='damaged detail'


@pytest.mark.parametrize('area',['checkpoint','inventory','main','attempt','index'])
def test_damaged_top_level_evidence_blocks_completion_and_is_left_unchanged(tmp_path,area):
    main=capture(tmp_path);out=output(tmp_path)
    paths={'checkpoint':checkpoint_path(out),'inventory':Path(main['completion']['final_inventory']['path']),
        'main':out,'attempt':Path(str(out)+'.attempts.json'),'index':coverage_path(out)}
    path=paths[area];path.write_text('{ damaged '+area)
    value=metrics(tmp_path)
    assert not value['artifact_complete'] and value['state']=='damaged'
    assert path.read_text()=='{ damaged '+area


@pytest.mark.parametrize('field,value',[('complete',False),('menu_complete',False),('catalog_complete',False)])
def test_resealed_false_completion_flags_are_rejected(tmp_path,field,value):
    main=capture(tmp_path);main[field]=value;seal(main,output(tmp_path));atomic_json(output(tmp_path),main)
    assert not metrics(tmp_path)['artifact_complete']


def test_resealed_fabricated_pending_menu_completion_is_rejected(tmp_path):
    c,_=runtime_browser(multiple=True);main=capture(tmp_path,client=c)
    main['complete']=True;main['menu_coverage']['complete']=True;main['menu_coverage']['menus'][1]['status']='complete'
    seal(main,output(tmp_path));atomic_json(output(tmp_path),main)
    assert not metrics(tmp_path)['artifact_complete']


def test_future_run_chronology_is_rejected(tmp_path):
    main=capture(tmp_path)
    main['capture_run']['finished_at']=(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()
    seal(main,output(tmp_path));atomic_json(output(tmp_path),main)
    assert metrics(tmp_path)['state']=='damaged'


def test_success_report_needs_correct_immutable_capture_reference(tmp_path):
    capture(tmp_path);out=output(tmp_path)
    def change(report):report['capture']['sha256']='0'*64
    edit(str(out)+'.attempts.json',change)
    edit(coverage_path(out),lambda index:change(index['last_attempt']))
    value=metrics(tmp_path)
    assert not value['runtime_verified'] and not value['artifact_complete']
    assessed=assess_attempt(out,URL,run_id=value['run_id'],exit_code=2)
    # Bad required current evidence is a target/evidence issue, not a proxy diagnosis.
    assert assessed['failure_effect']=='target' and not assessed['unproductive']


def test_interrupted_new_valid_receipts_are_gains_not_prior_reuse(tmp_path):
    capture(tmp_path,'--detail-limit','1');before=metrics(tmp_path)
    c,_,_=browser();original=c.evaluate.side_effect;seen=[False]
    def evaluate(tab,expression,**kw):
        value=original(tab,expression,**kw)
        if 'fetch(args.url' in expression and '/menu/item/' in expression:seen[0]=True
        elif seen[0] and 'fetch(args.url' in expression:raise KeyboardInterrupt
        return value
    c.evaluate.side_effect=evaluate
    with pytest.raises(KeyboardInterrupt):capture(tmp_path,client=c)
    after=metrics(tmp_path)
    assessed=assess_attempt(output(tmp_path),URL,run_id=after['run_id'],exit_code=130,before=before)
    assert assessed['successful']==2 and assessed['new_successful']==1
    assert not assessed['menu_complete'] and not assessed['artifact_complete'] and not assessed['unproductive']


def test_zero_sample_is_neutral_and_incomplete(tmp_path):
    main=capture(tmp_path,'--mean-per-category','1e-12','--sample-seed','0')
    value=assess_attempt(output(tmp_path),URL,run_id=main['capture_run']['run_id'],exit_code=0)
    assert value['accepted'] and not value['batch_complete'] and not value['artifact_complete']
    assert not value['unproductive'] and value['profile_health_effect']=='neutral'


@pytest.mark.parametrize('status,kind,effect',[(429,'browser_rate_limited','profile'),(404,'source_request_unavailable','target'),(403,'browser_access_denied','profile')])
def test_failure_health_classification_with_preserved_rejection(tmp_path,status,kind,effect):
    def fail(url,calls):
        if '/menu/item/' in url:return {'url':url,'status':status,'body':'fixture rejection'}
    c,_,_=browser(fail=fail)
    with pytest.raises(RuntimeError):capture(tmp_path,client=c)
    read=metrics(tmp_path)
    value=assess_attempt(output(tmp_path),URL,run_id=read['run_id'],exit_code=2)
    assert value['failure_kind']==kind and value['failure_effect']==effect
    assert bool(value['target_failure'])==(effect=='target')
    assert value['unproductive']==(effect=='profile')
    assert document(value['latest_attempt']['diagnostic']['artifact'])['body']=='fixture rejection'


@pytest.mark.parametrize('kind,effect',[
    ('data_rejected','target'),('unsupported_menu_structure','target'),
    ('route_configuration_error','environment'),('backend_unavailable','environment'),
    ('proxy_verification_error','profile'),('interrupted','neutral'),('worker_error','unknown')])
def test_failure_classes_do_not_conflate_target_and_profile(kind,effect):
    assert failure_effect(kind)==effect


def test_reader_does_not_modify_any_evidence(tmp_path):
    capture(tmp_path)
    before={str(p):p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    metrics(tmp_path)
    after={str(p):p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    assert before==after


def test_missing_checkpoint_uses_published_proofs_without_creating_files(tmp_path):
    capture(tmp_path);checkpoint_path(output(tmp_path)).unlink()
    assert metrics(tmp_path)['artifact_complete']
    assert not checkpoint_path(output(tmp_path)).exists()


def test_new_repair_publication_is_not_blocked_by_damaged_old_archive(tmp_path):
    c,_=runtime_browser(multiple=True);capture(tmp_path,client=c)
    index=json.loads(coverage_path(output(tmp_path)).read_text())
    path=Path(index['captures'][0]['capture']['path']);path.write_text('old damaged archive')
    c,_=runtime_browser(multiple=True);capture(tmp_path,client=c)
    c,_=runtime_browser(multiple=True,active=B);capture(tmp_path,client=c)
    assert metrics(tmp_path)['artifact_complete']
    assert path.read_text()=='old damaged archive'


def test_expiry_of_one_reused_detail_keeps_the_other_fresh_detail(tmp_path,monkeypatch):
    import skytab_capture_storage as storage
    import skytab_api as api
    moment=[datetime.now(timezone.utc)-timedelta(minutes=2)]
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            return moment[0].astimezone(tz) if tz else moment[0].replace(tzinfo=None)
    monkeypatch.setattr(scraper,'datetime',Clock)
    monkeypatch.setattr(storage,'datetime',Clock)
    monkeypatch.setattr(api.time,'time',lambda:moment[0].timestamp())
    capture(tmp_path,'--detail-limit','1')
    moment[0]+=timedelta(seconds=60)
    capture(tmp_path)
    moment[0]+=timedelta(seconds=30)
    value=metrics(tmp_path,now=moment[0],max_age_hours=60/3600)
    assert value['catalog_fresh'] and not value['fresh'] and value['state']=='stale'
    assert value['successful']==1 and value['pending_items']==1 and value['active_batch_pending']==1
    assert not value['batch_complete'] and not value['menu_complete'] and not value['artifact_complete']


def test_missing_report_after_new_preflight_does_not_resurrect_old_success(tmp_path):
    capture(tmp_path)
    c,_,_=browser();c.health.return_value=False
    with pytest.raises(SkyTabError):capture(tmp_path,client=c)
    Path(str(output(tmp_path))+'.attempts.json').unlink()
    index=json.loads(coverage_path(output(tmp_path)).read_text())
    # Simulate process death before updating the coverage projection, too.
    index['last_attempt']=document(index['captures'][0]['capture'])['capture_run']
    index['last_attempt'].update(schema_version=1,platform='skytab',source_url=URL,
        order_mode='pickup',status='success',complete=True,menu_complete=True)
    atomic_json(coverage_path(output(tmp_path)),index)
    value=metrics(tmp_path)
    assert value['successful']==2 and not value['artifact_complete']
    assert value['latest_attempt']['report_source']=='checkpoint_only'


def test_main_normalized_option_tampering_cannot_hide_behind_good_archive(tmp_path):
    main=capture(tmp_path)
    main['result'][0]['option_groups'][0]['name']='tampered group'
    seal(main,output(tmp_path));atomic_json(output(tmp_path),main)
    assert not metrics(tmp_path)['artifact_complete']


@pytest.mark.parametrize('value',[{'menus':'invalid'},None,{'menus':[None]}])
def test_malformed_coverage_body_returns_damage_instead_of_crashing(tmp_path,value):
    main=capture(tmp_path);main['menu_coverage']=value
    seal(main,output(tmp_path));atomic_json(output(tmp_path),main)
    assert metrics(tmp_path)['state']=='damaged'


def test_report_flags_cannot_override_publication(tmp_path):
    capture(tmp_path);out=output(tmp_path)
    edit(str(out)+'.attempts.json',lambda r:r.update(complete=False))
    edit(coverage_path(out),lambda r:r['last_attempt'].update(complete=False))
    assert not metrics(tmp_path)['artifact_complete']


def test_newer_index_failure_overrides_an_old_attempt_file(tmp_path):
    capture(tmp_path);out=output(tmp_path)
    old=Path(str(out)+'.attempts.json').read_bytes()
    c,_,_=browser();c.health.return_value=False
    with pytest.raises(SkyTabError):capture(tmp_path,client=c)
    Path(str(out)+'.attempts.json').write_bytes(old)
    value=metrics(tmp_path)
    assert value['failure_kind']=='backend_unavailable' and not value['artifact_complete']


def test_latest_invalid_archive_cannot_fall_back_to_older_completed_menu(tmp_path):
    c,_=runtime_browser(multiple=True);capture(tmp_path,client=c)
    c,_=runtime_browser(multiple=True);capture(tmp_path,client=c)
    out=output(tmp_path);index=json.loads(coverage_path(out).read_text())
    latest=Path(index['captures'][-1]['capture']['path']);latest.write_text('latest damaged')
    c,_=runtime_browser(multiple=True,active=B);capture(tmp_path,client=c)
    assert not metrics(tmp_path)['artifact_complete']


def test_bad_saved_sampling_draw_blocks_completion(tmp_path):
    capture(tmp_path,'--per-category','1','--sample-seed','5')
    out=output(tmp_path)
    edit(checkpoint_path(out),lambda cp:cp['selection'].update(selected_keys=cp['selection']['eligible_keys']))
    value=metrics(tmp_path)
    assert not value['artifact_complete'] and value['state']=='damaged'


def test_disappeared_item_progress_keeps_deferral_and_separate_menu_counts(tmp_path):
    def interrupt(url,calls):
        if url.endswith('/'+LARGE):raise KeyboardInterrupt
    c,_=layout_browser(fail=interrupt)
    with pytest.raises(KeyboardInterrupt):capture(tmp_path,client=c)
    c,_=layout_browser('missing');capture(tmp_path,'--no-options',client=c)
    value=metrics(tmp_path)
    assert value['inventory_items']==1 and value['deferred_items']==1
    assert value['active_batch_items']==1 and value['active_batch_pending']==1
    assert value['pending_items']==1 and not value['batch_complete']


@pytest.mark.parametrize('reason,kind',[
    ('browser_proxy_egress_unverified','proxy_verification_error'),
    ('fulfillment_context_changed','fulfillment_unverified'),
    ('pickup_timezone_changed','fulfillment_unverified'),
    ('source_ordering_unavailable','source_unavailable'),
    ('unsupported_modifier_quantity','unsupported_menu_structure'),
    ('invalid_api_json','data_rejected')])
def test_scraper_diagnostics_classify_context_and_schema_failures_separately(reason,kind):
    assert scraper.classify(SkyTabError(reason))['kind']==kind


@pytest.mark.parametrize('field,value',[('run_baseline_receipts',[]),('inventory_started_at','invalid'),('run_id',False)])
def test_invalid_checkpoint_runtime_metadata_is_reported(tmp_path,field,value):
    capture(tmp_path)
    edit(checkpoint_path(output(tmp_path)),lambda cp:cp.update({field:value}))
    assert metrics(tmp_path)['state']=='damaged'


def test_legacy_report_without_direct_capture_ref_uses_matching_immutable_index(tmp_path):
    capture(tmp_path);out=output(tmp_path)
    edit(str(out)+'.attempts.json',lambda r:r.pop('capture'))
    edit(coverage_path(out),lambda index:index['last_attempt'].pop('capture'))
    assert metrics(tmp_path)['artifact_complete']


def test_step2_report_and_checkpoint_reuse_only_exact_immutable_publication(tmp_path):
    capture(tmp_path);out=output(tmp_path)
    def old_report(r):
        r.pop('capture');r.pop('finished_at')
    edit(str(out)+'.attempts.json',old_report)
    edit(coverage_path(out),lambda index:old_report(index['last_attempt']))
    def old_checkpoint(cp):
        for key in ('inventory_run_id','inventory_started_at','attempt_started_at','run_baseline_receipts'):
            cp.pop(key,None)
    edit(checkpoint_path(out),old_checkpoint)
    value=metrics(tmp_path)
    assert value['artifact_complete'] and value['successful']==2
    edit(str(out)+'.attempts.json',lambda r:r.update(run_id='new-worker-without-evidence'))
    assert not metrics(tmp_path)['artifact_complete']


def test_detail_cannot_postdate_its_immutable_publication(tmp_path,monkeypatch):
    import skytab_capture_storage as storage
    from skytab_api import artifact
    main=capture(tmp_path);out=output(tmp_path)
    finished=datetime.fromisoformat(main['capture_run']['finished_at'])
    stamp=(finished+timedelta(microseconds=1)).timestamp()
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):
            value=finished+timedelta(seconds=1)
            return value.astimezone(tz) if tz else value.replace(tzinfo=None)
    monkeypatch.setattr(storage,'datetime',Clock)
    item=main['result'][0];receipt=document(item['option_receipt']);raw=document(receipt['response'])
    raw['captured_at']=stamp;receipt['captured_at']=stamp
    receipt['response']=artifact(out,'postdated-raw-fixture',raw)
    item['option_receipt']=artifact(out,'postdated-receipt-fixture',receipt);item['captured_at']=stamp
    seal(main,out);atomic_json(out,main)
    with pytest.raises(SkyTabError,match='detail_timestamp_after_publication'):storage.validate_capture(main)
    reference=artifact(out,'postdated-capture-fixture',main)
    edit(str(out)+'.attempts.json',lambda r:r.update(capture=reference))
    def index_update(index):
        index['captures'][-1]['capture']=reference;index['current_capture']=reference
        index['last_attempt']['capture']=reference
    edit(coverage_path(out),index_update)
    value=metrics(tmp_path,now=finished+timedelta(seconds=1))
    assert not value['menu_complete'] and not value['artifact_complete']


def test_missing_main_can_use_immutable_publication_and_checkpoint(tmp_path):
    capture(tmp_path);output(tmp_path).unlink()
    assert metrics(tmp_path)['artifact_complete']


def test_rate_limit_after_valid_gains_keeps_productivity_and_pauses_route(tmp_path):
    def limited(url,calls):
        if url.endswith('/'+SMALL):return {'url':url,'status':429,'body':'fixture rate limit'}
    c,_,_=browser(fail=limited)
    with pytest.raises(RuntimeError):capture(tmp_path,client=c)
    value=metrics(tmp_path)
    assessed=assess_attempt(output(tmp_path),URL,run_id=value['run_id'],exit_code=2)
    assert assessed['new_successful']==1 and assessed['productive']
    assert assessed['profile_health_effect']=='pause' and assessed['unproductive']


def test_old_complete_inventory_with_failed_final_check_is_not_menu_complete(tmp_path):
    c,_,_=browser();original=c.evaluate.side_effect;detail_count=[0]
    def evaluate(tab,expression,**kw):
        value=original(tab,expression,**kw)
        if 'fetch(args.url' in expression and '/menu/item/' in expression:detail_count[0]+=1
        if detail_count[0]==2 and 'fetch(args.url' in expression and '/categories' in expression:
            raise KeyboardInterrupt
        return value
    c.evaluate.side_effect=evaluate
    with pytest.raises(KeyboardInterrupt):capture(tmp_path,client=c)
    value=metrics(tmp_path)
    assert value['successful']==2 and value['batch_complete']
    assert not value['menu_complete'] and not value['restaurant_complete']


@pytest.mark.parametrize('scenario',['interrupted','source','rate_limit','empty'])
def test_assessment_is_compatible_with_shared_fleet_health_reaping(tmp_path,scenario):
    import menu_harvest_orchestrator_core as core
    if scenario=='empty':
        capture(tmp_path,'--mean-per-category','1e-12','--sample-seed','0');code=0
    else:
        def fail(url,calls):
            if '/menu/item/' in url:
                if scenario=='interrupted':raise KeyboardInterrupt
                return {'url':url,'status':404 if scenario=='source' else 429,'body':'fixture rejection'}
        c,_,_=browser(fail=fail)
        with pytest.raises(KeyboardInterrupt if scenario=='interrupted' else RuntimeError):capture(tmp_path,client=c)
        code=130 if scenario=='interrupted' else 2
    value=metrics(tmp_path)
    assessment=assess_attempt(output(tmp_path),URL,run_id=value['run_id'],exit_code=code)
    done=tmp_path/'done.json'
    atomic_json(done,{'exit_code':code,'finished_at':core.iso(),'metrics':assessment,
        'unproductive':assessment['unproductive'],'target_failure':assessment['target_failure']})
    state=core.default_state()
    state['jobs']['fixture']={'pid':999999,'done_file':str(done),'started_at':core.iso(),
        'profile_id':'offline-profile','target_key':'skytab-fixture','target_name':'Fixture','mode':'pickup'}
    core.reap_jobs(state,ema_alpha=.25,max_unproductive_attempts=2)
    assert bool(state['paused_profiles'])==(scenario=='rate_limit')
    assert bool(state['blocked_work'])==(scenario=='source')
