"""Pickup schedules, context isolation, old receipt reuse and menu coverage."""
import copy
from datetime import datetime,timedelta,timezone
import json
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from menu_capture_storage import atomic_json,CheckpointError
import scrape_skytab_menu as scraper
from skytab_api import decode_response,artifact,PUBLIC
from skytab_browser_interactions import prepare_pickup,DIALOG,LEGACY_DIALOG
from skytab_capture_storage import checkpoint_path,document,seal,validate_capture,digest
from skytab_coverage import coverage_path
from skytab_data import SkyTabError,ui_schedule,context_signature
from test_skytab_capture import browser,args,IDENT,MENU,LARGE,SMALL

ZONE='America/Detroit';B='fixture-second-menu'

@pytest.fixture(autouse=True)
def no_wait(monkeypatch):monkeypatch.setattr('time.sleep',lambda _:None)


def state(*,legacy=False,dialog=False,**changes):
    return {'url':('https://online.skytab.com/' if legacy else 'https://olo.shift4.com/')+IDENT+('/order-settings' if dialog else ''),
      'template':'legacy' if legacy else 'modern','gateway_url':None,'storefront_status':None,
      'timezone':ZONE,'observed_at':'2026-11-13T08:00:00+00:00','local_date':'2026-11-13',
      'dialog_open':dialog,'cart_visible':True,'committed_modes':['Takeout'],'committed_time':'Today at 11:30 AM',
      'takeout_available':True,'selected_takeout':True,'asap_selected':False,'asap_available':False,
      'later_selected':True,'selected_date':{'value':'Today','label':'Today'},
      'selected_slot':{'value':'2026-11-13T16:30:00.000Z','label':'11:30 AM'},
      'start_ready':True,'commit_text':'START ORDER','edit_ready':True,'active_menu_id':MENU,**changes}


@pytest.mark.parametrize('legacy',[False,True])
def test_native_scheduled_pickup_binds_draft_iso_and_committed_cart(legacy):
    c=Mock();c.evaluate.side_effect=[state(legacy=legacy,dialog=True),state(legacy=legacy)]
    result=prepare_pickup(c,'tab',IDENT)
    assert result['signature']==result['draft_signature']=={
        'store_id':IDENT,'order_mode':'pickup','schedule_kind':'scheduled','scheduled_for':'2026-11-13T16:30:00+00:00','timezone':ZONE}
    c.click.assert_called_once_with('tab',(LEGACY_DIALOG if legacy else DIALOG)+' button:has-text("START ORDER")')


def test_legacy_gateway_is_followed_once_then_takeout_is_selected():
    gateway=state(gateway_url='https://online.skytab.com/'+IDENT)
    c=Mock();c.evaluate.side_effect=[gateway,state(legacy=True,dialog=True,selected_takeout=False),state(legacy=True,dialog=True),state(legacy=True)]
    result=prepare_pickup(c,'tab',IDENT)
    assert result['actions']==['follow_legacy_gateway','select_takeout','start_order']
    assert c.click.call_count==3


def test_gateway_cycle_has_no_repeat_click():
    c=Mock();c.evaluate.return_value=state(gateway_url='https://online.skytab.com/'+IDENT)
    with pytest.raises(RuntimeError,match='gateway did not reach'):prepare_pickup(c,'tab',IDENT)
    assert c.click.call_count==1


def test_asap_is_preferred_when_the_dialog_offers_it():
    c=Mock();c.evaluate.side_effect=[state(dialog=True,asap_available=True),state(dialog=True,asap_selected=True),state(committed_time='ASAP about 30 minutes')]
    result=prepare_pickup(c,'tab',IDENT)
    assert result['schedule_kind']=='asap' and result['actions']==['select_asap','start_order']


@pytest.mark.parametrize('change',[
    {'selected_slot':{'value':'2026-11-13T15:30:00Z','label':'11:30 AM'}},
    {'selected_slot':None},{'selected_date':None},{'later_selected':False},
    {'timezone':'America/Los_Angeles'},
])
def test_unknown_or_mismatched_schedule_never_submits(change):
    c=Mock();c.evaluate.return_value=state(dialog=True,**change)
    with pytest.raises(RuntimeError):prepare_pickup(c,'tab',IDENT)
    c.click.assert_not_called()


def test_submitted_slot_change_is_rejected_without_click_replay():
    c=Mock();c.evaluate.side_effect=[state(dialog=True),state(committed_time='Today at 11:45 AM')]
    with pytest.raises(SkyTabError,match='committed_pickup_slot_changed'):prepare_pickup(c,'tab',IDENT)
    assert c.click.call_count==1


@pytest.mark.parametrize('label,observed,expected',[
    ('Tomorrow at 12:30 AM','2026-12-31T23:00:00Z','2027-01-01T05:30:00+00:00'),
    ('Sunday, 11/15 at 7:15 AM','2026-11-13T08:00:00Z','2026-11-15T12:15:00+00:00'),
])
def test_absolute_schedule_handles_relative_dates_and_year_rollover(label,observed,expected):
    assert ui_schedule(label,state(observed_at=observed))['scheduled_for']==expected


@pytest.mark.parametrize('label,observed',[
    ('Tomorrow at 2:30 AM','2026-03-07T12:00:00Z'), # nonexistent spring-forward time
    ('Tomorrow at 1:30 AM','2026-10-31T12:00:00Z'), # ambiguous fall-back time
    ('Monday, 11/15 at 7:15 AM','2026-11-13T08:00:00Z'), # wrong weekday
    ('Today at 1:00 AM','2026-11-13T08:00:00Z'), # past
    ('Whenever','2026-11-13T08:00:00Z'),
])
def test_ambiguous_invalid_and_past_schedule_labels_fail_closed(label,observed):
    with pytest.raises(SkyTabError):ui_schedule(label,state(observed_at=observed))


@pytest.mark.parametrize('changes',[
    {'committed_modes':['Delivery']},{'committed_time':'Today at 11:45 AM'},
    {'observed_at':'2026-11-14T08:00:00Z','local_date':'2026-11-14'},
    {'active_menu_id':B},{'timezone':'America/Los_Angeles'},
])
def test_response_context_cannot_change_mode_slot_date_menu_or_timezone(changes):
    before=state();after={**before,**changes};url=PUBLIC+IDENT+'/menu/item/'+LARGE
    raw={'url':url,'status':200,'content_type':'application/json','body':'{}','context_version':2,
         'context_before':before,'context_after':after}
    with pytest.raises(SkyTabError):decode_response(raw,url,IDENT,MENU,context_signature(before,IDENT),ZONE)


def runtime_browser(*,slot=None,active=MENU,multiple=False):
    c,calls,snap=browser();context=snap['context']
    context['active_menu_id']=active
    if slot is not None:
        now=datetime.now(timezone.utc);zone=ZoneInfo(ZONE);local=slot.astimezone(zone)
        day='Today' if local.date()==now.astimezone(zone).date() else 'Tomorrow'
        context.update(template='modern',observed_at=now.isoformat(),local_date=now.astimezone(zone).date().isoformat(),
            committed_time=day+' at '+local.strftime('%I:%M %p').lstrip('0'))
    original=c.evaluate.side_effect
    def evaluate(tab,expression,**kw):
        response=original(tab,expression,**kw)
        if isinstance(response,dict) and response.get('url','').endswith('/stores/'+IDENT) and multiple:
            body=json.loads(response['body']);other=copy.deepcopy(body['location']['menuSchedules'][0]);other.update(ref=B,name='Fixture second menu')
            body['location']['menuSchedules'].append(other);response['body']=json.dumps(body)
        return response
    c.evaluate.side_effect=evaluate
    return c,calls


def test_context_change_retains_each_pending_batch_and_reuses_only_matching_receipts(tmp_path):
    slot=(datetime.now(timezone.utc)+timedelta(hours=6)).replace(second=0,microsecond=0)
    first,calls=runtime_browser(slot=slot);one=scraper.scrape(args(tmp_path,'--detail-limit','1'),first)
    output=scraper.pickup_path(tmp_path/'capture.json');before=json.loads(checkpoint_path(output).read_text())
    original_batch=before['selection']['batch_id'];original_ref=one['result'][0]['option_receipt']
    second,calls=runtime_browser(slot=slot+timedelta(minutes=15));two=scraper.scrape(args(tmp_path,'--detail-limit','1'),second)
    assert sum('/menu/item/' in u for u in calls)==1
    assert one['context']!=two['context'] and not two['complete']
    third,calls=runtime_browser(slot=slot);three=scraper.scrape(args(tmp_path),third)
    assert three['complete'] and sum('/menu/item/' in u for u in calls)==1 and not any(u.endswith('/'+LARGE) for u in calls)
    assert three['result'][0]['option_receipt']==original_ref
    work=json.loads(checkpoint_path(output).read_text())
    assert work['selection']['batch_id']==original_batch and len(work['context_selections'])==2
    index=json.loads(coverage_path(output).read_text())
    assert len(index['captures'])==3 and all(Path(r['capture']['path']).exists() for r in index['captures'])


def test_finished_active_menu_does_not_complete_other_advertised_menus(tmp_path):
    first,calls=runtime_browser(multiple=True);one=scraper.scrape(args(tmp_path),first)
    assert one['menu_complete'] and one['options_complete'] and not one['complete']
    assert [r['status'] for r in one['menu_coverage']['menus']]==['complete','pending']
    assert validate_capture(one)['complete'] is False
    second,calls=runtime_browser(multiple=True,active=B);two=scraper.scrape(args(tmp_path),second)
    assert two['menu_complete'] and two['complete'] and all(r['status']=='complete' for r in two['menu_coverage']['menus'])
    assert validate_capture(two,_menu_only=True)['complete'] is False
    assert sum('/menu/item/' in u for u in calls)==2 # separate menu context requires its own proofs
    output=scraper.pickup_path(tmp_path/'capture.json');index=json.loads(coverage_path(output).read_text())
    assert index['restaurant_complete'] and len(index['captures'])==2
    old=document(index['captures'][0]['capture']);assert old['active_menu']['menu_id']==MENU and old['menu_complete'] and not old['complete']
    # Alternating menus builds a receipt DAG; validating active menu evidence
    # does not recursively trust/replay its ancestors' aggregate claims.
    third,calls=runtime_browser(multiple=True);three=scraper.scrape(args(tmp_path),third)
    assert three['complete'] and not any('/menu/item/' in u for u in calls)


def test_different_pickup_schedule_cannot_satisfy_another_menus_coverage(tmp_path):
    slot=(datetime.now(timezone.utc)+timedelta(hours=6)).replace(second=0,microsecond=0)
    c,_=runtime_browser(slot=slot,multiple=True);scraper.scrape(args(tmp_path),c)
    c,_=runtime_browser(slot=slot+timedelta(minutes=15),active=B,multiple=True);result=scraper.scrape(args(tmp_path),c)
    assert result['menu_complete'] and not result['complete']
    assert [r['status'] for r in result['menu_coverage']['menus']]==['pending','complete']


def test_schema_one_asap_receipt_survives_upgrade_without_refetch(tmp_path):
    c,_=runtime_browser();main=scraper.scrape(args(tmp_path),c)
    output=scraper.pickup_path(tmp_path/'capture.json');work=json.loads(checkpoint_path(output).read_text())
    item=main['result'][0];receipt=document(item['option_receipt']);raw=document(receipt['response'])
    raw.pop('context_version',None)
    for key in ('context_before','context_after'):raw[key].pop('timezone',None)
    receipt['response']=artifact(output,'legacy-response-fixture',raw)
    legacy_ref=artifact(output,'legacy-option-fixture',receipt)
    oldref=item['option_receipt'];item['option_receipt']=legacy_ref
    for entry in work['entries'].values():
        if entry.get('receipt')==oldref:entry['receipt']=legacy_ref
    main.update(schema_version=1,complete=True);main['completion']['scope']='active_menu_returned_recursive_modifier_trees'
    for key in ('known_menus','menu_complete','menu_coverage'):main.pop(key,None)
    seal(main,output);validate_capture(main);atomic_json(output,main);atomic_json(checkpoint_path(output),work)
    coverage_path(output).unlink() # simulate the pre-integration layout
    before=digest(main)
    c,calls=runtime_browser();upgraded=scraper.scrape(args(tmp_path),c)
    assert upgraded['schema_version']==2 and upgraded['complete'] and not any('/menu/item/' in u for u in calls)
    assert upgraded['result'][0]['option_receipt']==legacy_ref
    index=json.loads(coverage_path(output).read_text())
    assert any(digest(document(r['capture']))==before for r in index['captures'])


def test_tampered_menu_completion_cannot_hide_a_pending_menu(tmp_path):
    c,_=runtime_browser(multiple=True);result=scraper.scrape(args(tmp_path),c)
    result['complete']=True;result['menu_coverage']['complete']=True
    result['menu_coverage']['menus'][1]['status']='complete'
    seal(result,scraper.pickup_path(tmp_path/'capture.json'))
    with pytest.raises(SkyTabError,match='coverage'):validate_capture(result)


def test_damaged_coverage_index_stops_before_navigation(tmp_path):
    output=scraper.pickup_path(tmp_path/'capture.json');output.parent.mkdir(parents=True)
    coverage_path(output).write_text('{ damaged')
    c,_=runtime_browser()
    with pytest.raises(CheckpointError):scraper.scrape(args(tmp_path),c)
    c.open_tab.assert_not_called()


def test_partially_mounted_controls_are_polled_before_native_input():
    c=Mock();c.evaluate.side_effect=[state(dialog=True,takeout_available=False),
        state(dialog=True,selected_slot=None,start_ready=False),state(dialog=True),state()]
    result=prepare_pickup(c,'tab',IDENT)
    assert result['schedule_kind']=='scheduled' and c.click.call_count==1


def test_asap_response_timezone_drift_is_also_rejected():
    before=state(committed_time='ASAP about 30 minutes');url=PUBLIC+IDENT+'/menu/item/'+LARGE
    raw={'url':url,'status':200,'content_type':'application/json','body':'{}','context_version':2,
         'context_before':before,'context_after':{**before,'timezone':'America/Los_Angeles'}}
    with pytest.raises(SkyTabError,match='timezone_changed'):decode_response(raw,url,IDENT,MENU,context_signature(before,IDENT),ZONE)


def test_damaged_other_menu_snapshot_remains_incomplete_and_is_not_deleted(tmp_path):
    c,_=runtime_browser(multiple=True);scraper.scrape(args(tmp_path),c)
    output=scraper.pickup_path(tmp_path/'capture.json');index=json.loads(coverage_path(output).read_text())
    path=Path(index['captures'][0]['capture']['path']);path.write_text('{ damaged')
    c,_=runtime_browser(multiple=True,active=B);result=scraper.scrape(args(tmp_path),c)
    assert result['menu_complete'] and not result['complete']
    assert result['menu_coverage']['menus'][0]['status']=='stale_or_damaged'
    assert path.read_text()=='{ damaged' and validate_capture(result)['complete'] is False


def test_missing_coverage_index_is_recovered_from_linked_immutable_snapshots(tmp_path):
    c,_=runtime_browser(multiple=True);scraper.scrape(args(tmp_path),c)
    c,_=runtime_browser(multiple=True,active=B);scraper.scrape(args(tmp_path),c)
    output=scraper.pickup_path(tmp_path/'capture.json');coverage_path(output).unlink()
    c,calls=runtime_browser(multiple=True);result=scraper.scrape(args(tmp_path),c)
    assert result['complete'] and not any('/menu/item/' in u for u in calls)
    assert {r['menu_id'] for r in json.loads(coverage_path(output).read_text())['captures']}=={MENU,B}


def test_failed_current_attempt_keeps_history_without_inheriting_completion(tmp_path):
    from skytab_browser_interactions import STATE_JS
    c,_=runtime_browser();result=scraper.scrape(args(tmp_path),c)
    output=scraper.pickup_path(tmp_path/'capture.json');before=output.read_bytes()
    index=json.loads(coverage_path(output).read_text());captures=copy.deepcopy(index['captures'])
    c,_=runtime_browser();original=c.evaluate.side_effect
    def evaluate(tab,expression,**kw):
        if expression==STATE_JS:return state(storefront_status='ordering_unavailable')
        return original(tab,expression,**kw)
    c.evaluate.side_effect=evaluate
    with pytest.raises(SkyTabError,match='source_ordering_unavailable'):scraper.scrape(args(tmp_path),c)
    index=json.loads(coverage_path(output).read_text())
    assert output.read_bytes()==before and index['captures']==captures
    assert not index['restaurant_complete'] and index['last_successful_coverage']['restaurant_complete']
    assert index['availability']=='ordering_unavailable' and index['last_attempt']['status']=='failed'
    assert index['last_attempt']['run_id']!=result['capture_run']['run_id']


def test_damaged_context_selection_stops_before_navigation(tmp_path):
    c,_=runtime_browser();scraper.scrape(args(tmp_path),c)
    output=scraper.pickup_path(tmp_path/'capture.json');work=json.loads(checkpoint_path(output).read_text())
    work['context_selections']={'broken':[]};atomic_json(checkpoint_path(output),work)
    c,_=runtime_browser()
    with pytest.raises(CheckpointError):scraper.scrape(args(tmp_path),c)
    c.open_tab.assert_not_called()


def test_slot_change_during_item_request_is_terminal_and_checkpointed(tmp_path):
    slot=(datetime.now(timezone.utc)+timedelta(hours=6)).replace(second=0,microsecond=0)
    c,calls=runtime_browser(slot=slot);original=c.evaluate.side_effect
    local=(slot+timedelta(minutes=15)).astimezone(ZoneInfo(ZONE))
    label=('Today' if local.date()==datetime.now(ZoneInfo(ZONE)).date() else 'Tomorrow')+' at '+local.strftime('%I:%M %p').lstrip('0')
    def evaluate(tab,expression,**kw):
        response=original(tab,expression,**kw)
        if isinstance(response,dict) and '/menu/item/' in response.get('url',''):
            response['context_after']['committed_time']=label
        return response
    c.evaluate.side_effect=evaluate
    with pytest.raises(SkyTabError,match='fulfillment_context_changed'):scraper.scrape(args(tmp_path),c)
    assert sum('/menu/item/' in u for u in calls)==1
    output=scraper.pickup_path(tmp_path/'capture.json');work=json.loads(checkpoint_path(output).read_text())
    assert work['status']=='failed' and any(e['status']=='failed' for e in work['entries'].values())
    assert not output.exists()


def test_damaged_checkpoint_context_stops_before_navigation(tmp_path):
    c,_=runtime_browser();scraper.scrape(args(tmp_path),c)
    output=scraper.pickup_path(tmp_path/'capture.json');work=json.loads(checkpoint_path(output).read_text())
    work['context']='damaged';atomic_json(checkpoint_path(output),work)
    c,_=runtime_browser()
    with pytest.raises(CheckpointError):scraper.scrape(args(tmp_path),c)
    c.open_tab.assert_not_called()


@pytest.mark.parametrize('protocol',[3,True,'2'])
def test_unknown_context_protocol_never_qualifies_a_receipt(protocol):
    before=state(committed_time='ASAP about 30 minutes');url=PUBLIC+IDENT+'/menu/item/'+LARGE
    raw={'url':url,'status':200,'content_type':'application/json','body':'{}','context_version':protocol,
         'context_before':before,'context_after':before}
    with pytest.raises(SkyTabError,match='unsupported_context_protocol'):decode_response(raw,url,IDENT,MENU)
