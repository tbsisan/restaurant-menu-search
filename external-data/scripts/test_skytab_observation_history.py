"""Shared active-menu history with saved native fixtures, no network/browser."""
import copy
from datetime import datetime,timedelta,timezone
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

import skytab_api as api
import scrape_skytab_menu as scraper
import skytab_observation_history as observations
import skytab_capture_storage as storage
from skytab_data import SkyTabError,parse_catalog
from skytab_coverage import coverage_path
from skytab_harvest_metrics import harvest_metrics
from menu_capture_storage import atomic_json,CheckpointError,read_artifact
from menu_observation_history import read_history,inventory_for,item_presence,normalize_inventory,digest
from test_skytab_capture import browser,args,IDENT,MENU,LARGE,SMALL,URL,dataset
from test_skytab_fulfillment_coverage import runtime_browser,B
from test_skytab_runtime import layout_browser


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr('time.sleep',lambda _:None)
    def no_network(*a,**kw):raise AssertionError('Offline fixtures cannot use the network')
    monkeypatch.setattr(requests.Session,'request',no_network)


def output(tmp_path):return scraper.pickup_path(tmp_path/'capture.json')
def history(tmp_path):return read_history(observations.history_path(output(tmp_path)))
def capture(tmp_path,*flags,client=None):
    if client is None:client,_,_=browser()
    return scraper.scrape(args(tmp_path,*flags),client)


def test_repeated_workers_share_inventory_and_catalog_bodies_without_extra_requests(tmp_path):
    first,calls,_=browser();one=capture(tmp_path,client=first);assert len(calls)==8
    second,calls,_=browser();two=capture(tmp_path,client=second);assert len(calls)==6
    ledger=history(tmp_path)
    assert len(ledger['snapshots'])==4 and len(ledger['inventories'])==1
    assert [r['diagnostics']['phase'] for r in ledger['snapshots']]==['initial','final','initial','final']
    assert all(r['complete'] and r['absence_supported'] for r in ledger['snapshots'])
    assert len(list((output(tmp_path).parent/'capture-raw/skytab').glob('catalog-body-*.txt')))==3
    assert not observations.current_capture(one) and observations.current_capture(two)
    assert harvest_metrics(output(tmp_path),URL)['artifact_complete']


def test_scope_unifies_both_provider_hosts_and_preserves_actual_urls(tmp_path):
    assert observations.scope(URL)==observations.scope('https://online.skytab.com/'+IDENT)
    capture(tmp_path);row=history(tmp_path)['snapshots'][0]
    assert row['context']['requested_source_url']==URL
    assert row['context']['resolved_source_url']==dataset(two=True)[3]['context']['url']


def test_disappearance_return_reuses_prior_version_and_keeps_historical_details(tmp_path):
    first=capture(tmp_path);c,_=layout_browser('missing');capture(tmp_path,client=c)
    c,calls=layout_browser();result=capture(tmp_path,client=c)
    ledger=history(tmp_path)
    assert len(ledger['inventories'])==2
    assert [item_presence(ledger,row,SMALL) for row in ledger['snapshots']][::2]==['present','absent','present']
    assert result['result'][1]['option_receipt']==first['result'][1]['option_receipt']
    assert not any('/menu/item/' in u for u in calls)


def test_all_native_memberships_are_scoped_to_the_active_menu(tmp_path):
    c,_=layout_browser('overlap');capture(tmp_path,client=c)
    ledger=history(tmp_path);row=ledger['snapshots'][0];item=inventory_for(ledger,row)['items'][LARGE]
    assert len(item['category_ids'])==2
    assert all(json.loads(key)[0]==MENU for key in item['category_ids'])


def test_partial_dom_keeps_positive_bound_api_inventory_without_absence(tmp_path):
    c,_,_=browser();evaluate=c.evaluate.side_effect
    def partial(tab,expression,**kw):
        result=evaluate(tab,expression,**kw)
        if expression==api.SNAPSHOT_JS:result['cards']=result['cards'][:1]
        return result
    c.evaluate.side_effect=partial
    with pytest.raises(SkyTabError,match='inventory_not_stable'):capture(tmp_path,client=c)
    ledger=history(tmp_path);row=ledger['snapshots'][0]
    assert not row['complete'] and item_presence(ledger,row,SMALL)=='present'
    assert item_presence(ledger,row,'missing')=='unknown'


@pytest.mark.parametrize('failure',[KeyboardInterrupt(),requests.ConnectionError('lost')])
def test_failed_rendered_read_retains_parsed_source_catalog(tmp_path,failure):
    c,_,_=browser();evaluate=c.evaluate.side_effect
    def lost(tab,expression,**kw):
        if expression==api.SNAPSHOT_JS:raise failure
        return evaluate(tab,expression,**kw)
    c.evaluate.side_effect=lost
    with pytest.raises(type(failure)):capture(tmp_path,client=c)
    ledger=history(tmp_path);row=ledger['snapshots'][0]
    assert not row['complete'] and item_presence(ledger,row,LARGE)=='present'
    assert row['diagnostics']['sources']['items']


def test_interrupt_inside_progress_callback_keeps_one_observation(tmp_path,monkeypatch):
    discover=api.discover_static
    def interrupted(*a,**kw):
        publish=kw['on_progress']
        def progress(items,value):
            publish(items,value)
            if value['phase']=='observed':raise KeyboardInterrupt()
        kw['on_progress']=progress
        return discover(*a,**kw)
    monkeypatch.setattr(api,'discover_static',interrupted)
    with pytest.raises(KeyboardInterrupt):capture(tmp_path)
    ledger=history(tmp_path)
    assert len(ledger['snapshots'])==1 and ledger['snapshots'][0]['stop_reason']=='interrupted'


def test_interrupted_options_preserve_discovery_and_successful_receipts(tmp_path):
    def interrupt(url,calls):
        if url.endswith('/'+SMALL):raise KeyboardInterrupt()
    c,_,_=browser(fail=interrupt)
    with pytest.raises(KeyboardInterrupt):capture(tmp_path,client=c)
    ledger=history(tmp_path);assert len(ledger['snapshots'])==1 and ledger['snapshots'][0]['complete']
    metrics=harvest_metrics(output(tmp_path),URL)
    assert metrics['catalog_complete'] and metrics['successful']==1 and not metrics['artifact_complete']
    c,calls,_=browser();capture(tmp_path,client=c)
    assert not any(u.endswith('/'+LARGE) for u in calls)


def test_active_menus_have_independent_current_observations_and_coverage(tmp_path):
    c,_=runtime_browser(multiple=True);one=capture(tmp_path,client=c)
    c,_=runtime_browser(multiple=True,active=B);two=capture(tmp_path,client=c)
    assert not one['complete'] and two['complete']
    assert observations.current_capture(one) and observations.current_capture(two)
    ledger=history(tmp_path);assert len(ledger['inventories'])==2
    assert [r['context']['menu_id'] for r in ledger['snapshots']]==[MENU,MENU,B,B]
    assert harvest_metrics(output(tmp_path),URL)['restaurant_complete']


def test_scheduled_pickup_contexts_remain_independent_and_exact(tmp_path):
    slot=(datetime.now(timezone.utc)+timedelta(hours=6)).replace(second=0,microsecond=0)
    c,_=runtime_browser(slot=slot);one=capture(tmp_path,client=c)
    c,_=runtime_browser(slot=slot+timedelta(minutes=15));two=capture(tmp_path,client=c)
    assert observations.current_capture(one) and observations.current_capture(two)
    rows=history(tmp_path)['snapshots'];assert len({r['context']['requested_signature']['scheduled_for'] for r in rows})==2
    assert all(r['context']['timezone']=='America/Detroit' for r in rows)


def test_changed_final_catalog_is_observed_and_cannot_publish_old_success(tmp_path):
    capture(tmp_path);before=output(tmp_path).read_bytes();c,calls,snap=browser();evaluate=c.evaluate.side_effect
    def changed(tab,expression,**kw):
        result=evaluate(tab,expression,**kw)
        if 'fetch(args.url' in expression and '/items"' in expression and sum(u.endswith('/items') for u in calls)>=2:
            body=json.loads(result['body']);body['items'][0]['price']+=1;result['body']=json.dumps(body);snap['cards'][0]['price']='$12.51'
        return result
    c.evaluate.side_effect=changed
    with pytest.raises(SkyTabError,match='inventory_changed'):capture(tmp_path,client=c)
    assert output(tmp_path).read_bytes()==before
    ledger=history(tmp_path);assert len(ledger['inventories'])==2
    assert ledger['snapshots'][-1]['diagnostics']['phase']=='final'
    assert not harvest_metrics(output(tmp_path),URL)['artifact_complete']


def test_wrong_order_mode_does_not_attribute_prices(tmp_path):
    c,_,_=browser();evaluate=c.evaluate.side_effect;reads=[]
    def changed(tab,expression,**kw):
        result=evaluate(tab,expression,**kw)
        if expression==api.MENU_JS:
            reads.append(True)
            if len(reads)>1:result['committed_modes']=['Delivery']
        return result
    c.evaluate.side_effect=changed
    with pytest.raises(SkyTabError):capture(tmp_path,client=c)
    ledger=history(tmp_path);row=ledger['snapshots'][0]
    assert not row['complete'] and not inventory_for(ledger,row)['items']


def test_stock_metadata_is_preserved_without_claiming_orderability():
    store,cats,items,_=dataset(two=True);items['items'][0]['stockStatus']={'status':'out','count':0}
    catalog=parse_catalog(store,cats,items,IDENT,MENU);projected,categories=observations.project_inventory(catalog)
    fields=normalize_inventory(projected,categories)['items'][LARGE]['fields']
    assert json.loads(fields['stock_status_json'])=={'status':'out','count':0} and not fields['availability_verified']


def test_option_payloads_do_not_join_inventory_identity(tmp_path):
    main=capture(tmp_path);changed=copy.deepcopy(main)
    changed['result'][0]['option_groups'][0]['options'][0]['price_cents']=999
    def projection(value):return digest(normalize_inventory(*observations.project_inventory(value)))
    assert projection(main)==projection(changed)


def test_inventory_only_capture_records_both_discoveries_without_option_completion(tmp_path):
    result=capture(tmp_path,'--no-options')
    assert not result['complete'] and not result['menu_complete']
    assert len(history(tmp_path)['snapshots'])==2
    assert all(r['complete'] for r in history(tmp_path)['snapshots'])


def test_failed_backend_refresh_keeps_output_but_cannot_inherit_complete(tmp_path):
    capture(tmp_path);before=output(tmp_path).read_bytes();c,_,_=browser();c.health.return_value=False
    with pytest.raises(SkyTabError,match='backend_unavailable'):capture(tmp_path,client=c)
    assert output(tmp_path).read_bytes()==before
    value=harvest_metrics(output(tmp_path),URL)
    assert value['successful']==2 and not value['runtime_verified'] and not value['artifact_complete']


def test_owned_cleanup_failure_revokes_current_success_without_losing_facts(tmp_path):
    c,_,_=browser();c.close_tab.side_effect=requests.Timeout('cleanup lost')
    with pytest.raises(requests.Timeout):capture(tmp_path,client=c)
    value=harvest_metrics(output(tmp_path),URL)
    assert output(tmp_path).exists() and len(history(tmp_path)['snapshots'])==2
    assert value['successful']==2 and not value['runtime_verified'] and not value['artifact_complete']
    assert value['latest_attempt']['diagnostic']['phase']=='cleanup'


def test_missing_or_corrupt_history_stops_before_backend(tmp_path):
    capture(tmp_path);path=observations.history_path(output(tmp_path));path.unlink();c,_,_=browser()
    with pytest.raises(CheckpointError,match='history_missing'):capture(tmp_path,client=c)
    path.write_text('{bad')
    with pytest.raises(CheckpointError):capture(tmp_path,client=c)
    assert path.read_text()=='{bad';c.health.assert_not_called();c.open_tab.assert_not_called()


def test_legacy_evidence_is_undated_and_reused_without_new_catalog_copies(tmp_path):
    main=capture(tmp_path);out=output(tmp_path)
    for phase in ('initial','final'):
        proof=storage.document(main['completion'][phase+'_inventory']);proof.pop('observation');proof.pop('observation_system')
        main['completion'][phase+'_inventory']=api.artifact(out,'legacy-inventory',proof)
        main['completion'].pop(phase+'_observation')
    storage.seal(main,out);atomic_json(out,main)
    storage.checkpoint_path(out).unlink();Path(str(out)+'.attempts.json').unlink();coverage_path(out).unlink()
    observations.history_path(out).unlink();before=out.read_bytes()
    work=storage.read_work(out,IDENT);coverage={'captures':[]}
    observations.prepare_history(out,URL,work,coverage)
    ledger=history(tmp_path)
    assert not ledger['snapshots'] and ledger['undated_legacy_artifacts']==[work['current_inventory']]
    assert out.read_bytes()==before
    c,calls,_=browser();result=capture(tmp_path,client=c)
    assert result['complete'] and not any('/menu/item/' in u for u in calls)


@pytest.mark.parametrize('field',['history_path','observation_id','inventory_id'])
def test_forged_observation_pointer_cannot_certify_completion(tmp_path,field):
    main=capture(tmp_path);main['completion']['final_observation'][field]='missing'
    storage.seal(main,output(tmp_path));atomic_json(output(tmp_path),main)
    assert not harvest_metrics(output(tmp_path),URL)['artifact_complete']


def test_catalog_response_bodies_are_lossless_and_damage_is_preserved(tmp_path):
    value={'body':'{"items":["é"]}','captured_at':1,'context_before':{}}
    first=api.artifact(tmp_path/'capture.json','items',value)
    assert storage.document(first)==value
    envelope=json.loads(read_artifact(first));body=envelope['body_artifact'];Path(body['path']).write_text('damaged')
    with pytest.raises(ValueError,match='hash mismatch'):storage.document(first)
    second=api.artifact(tmp_path/'capture.json','items',{**value,'captured_at':2})
    assert storage.document(second)=={**value,'captured_at':2}
    assert any(p.read_bytes()==b'damaged' for p in Path(body['path']).parent.glob('*.damaged-*'))
