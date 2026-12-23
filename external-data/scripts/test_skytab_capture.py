"""Observed JSON fixtures plus real disk/queue/receipt and mocked-browser runs."""
import argparse
import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

import scrape_skytab_menu as scraper
import skytab_api as api
import skytab_capture_storage as storage
from skytab_browser_interactions import STATE_JS
from skytab_data import SkyTabError,parse_catalog,parse_options,validate_rendered
from menu_capture_storage import CheckpointError,CaptureLockedError,capture_lock,read_artifact,atomic_json

FIX=Path(__file__).parent/'fixtures/skytab-api'
IDENT='4b7508de0db9b29690631f58f12071df';MENU='cd2c4f3c-f12c-4ba3-9b31-c7eb585c75d4'
URL='https://olo.shift4.com/'+IDENT
LARGE='44624e3f-93aa-46b6-9eb6-801727329971';SMALL='3fdd4597-b039-47ac-95d4-ca00170c2124'
PROXY={'host':'fixture','port':8000,'username':'fixture','password':'fixture'}

def load(name):return json.loads((FIX/(name+'.json')).read_text())


def dataset(two=False):
    store,cats,items,snap=map(load,('store-api','menu-categories-api','menu-items-api','rendered'))
    if two:
        cats['categories']=cats['categories'][:1];cats['categories'][0]['items']=[LARGE,SMALL]
        items['items']=[next(i for i in items['items'] if i['ref']==ident) for ident in (LARGE,SMALL)]
        snap['categories']=snap['categories'][:1];snap['cards']=[next(i for i in snap['cards'] if i['name']==name) for name in ('Large Pizza','Small Pizza')]
    return store,cats,items,snap


def catalog(two=False):
    store,cats,items,snap=dataset(two)
    return parse_catalog(store,cats,items,IDENT,MENU)


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):monkeypatch.setattr('time.sleep',lambda _:None)


def browser(two=True,fail=None):
    store,cats,items,snap=dataset(two);context=snap['context'];context['timezone']='America/Detroit';calls=[]
    c=Mock(proxy=PROXY,route_verified=False);c.health.return_value=True
    def open_tab(*args):c.route_verified=True;return 'owned-tab'
    c.open_tab.side_effect=open_tab;c.screenshot.return_value=b'fixture-png'
    def evaluate(tab,expression,**kwargs):
        if expression in (STATE_JS,api.MENU_JS):return copy.deepcopy(context)
        if expression==api.SNAPSHOT_JS:return copy.deepcopy(snap)
        if expression=='location.href':return URL
        if expression=='document.body.innerText':return 'Menu fixture'
        if expression=='document.documentElement.outerHTML':return '<main>Fixture</main>'
        index=expression.rfind('})(');assert index>=0
        args=json.JSONDecoder().raw_decode(expression[index+3:])[0];url=args['url'];calls.append(url)
        if fail:
            value=fail(url,calls)
            if value is not None:return value
        if url==api.STORE+IDENT:payload=store
        elif url.endswith('/categories'):payload=cats
        elif url.endswith('/items'):payload=items
        elif url.endswith('/'+LARGE):payload=load('large-pizza-options-api')
        elif url.endswith('/'+SMALL):payload=load('small-pizza-options-api')
        else:raise AssertionError('Unexpected fixture URL')
        return {'url':url,'status':200,'content_type':'application/json','retry_after':None,
                'body':json.dumps(payload),'context_before':copy.deepcopy(context),'context_after':copy.deepcopy(context)}
    c.evaluate.side_effect=evaluate
    return c,calls,snap


def args(tmp_path,*extra):
    return scraper.parser().parse_args([URL,str(tmp_path/'capture.json'),'--request-delay','0','0','--retry-delay','0','0',*extra])


def test_observed_catalog_and_all_rendered_category_item_prices():
    store,cats,items,snap=dataset();result=parse_catalog(store,cats,items,IDENT,MENU)
    assert result['inventory']=={'item_count':195,'item_occurrence_count':195,'category_count':13}
    assert validate_rendered(result,snap,IDENT,MENU) is result
    snap['cards'][0]['price']='$0.00'
    with pytest.raises(SkyTabError,match='price_mismatch'):validate_rendered(result,snap,IDENT,MENU)


@pytest.mark.parametrize('which,cents,price',[('large',1250,190),('small',750,115)])
def test_observed_recursive_trees_preserve_composite_ids_and_size_prices(which,cents,price):
    payload=load(which+'-pizza-options-api');item=next(i for i in catalog()['result'] if i['item_id']==payload['item']['ref'])
    result=parse_options(payload,item);groups=result['option_groups'];roots=[g for g in groups if g['group_key'] in result['root_group_keys']]
    assert len(groups)==32 and len(roots)==4 and sum(len(g['options']) for g in roots)==39
    first=roots[0]['options'][0];assert first['price_cents']==price and item['price_cents']==cents
    child=next(g for g in groups if g['group_key']==first['child_group_keys'][0])
    assert child['parent_option_id']==first['platform_option_id'] and child['max_selections']==1
    assert [(o['name'],o['price_cents']) for o in child['options']]==[('Left Half',0),('Right Half',0)]
    assert all(o['platform_option_id'].startswith(first['platform_option_id']+',') for o in child['options'])
    assert result['conditional_choices_explored'] is False


@pytest.mark.parametrize('change,reason',[
    (lambda p:p['item'].update(ref=SMALL),'identity_mismatch'),
    (lambda p:p['item'].update(price=0),'price_changed'),
    (lambda p:p['item'].update(price=True),'invalid_price'),
    (lambda p:p['item'].update(priceRules={}), 'unsupported_item_fields'),
    (lambda p:p['item']['modifierSets'][0].update(maxModifiersPerSet=0),'selection_rule'),
    (lambda p:p['item']['modifierSets'][0].update(minModifiersPerSet=True),'selection_rule'),
    (lambda p:p['item']['modifierSets'][0]['modifiers'][0].update(quantity=2),'unsupported_modifier_quantity'),
    (lambda p:p['item']['modifierSets'][0]['modifiers'][0].update(ref='wrong-parent'),'parent_path_mismatch'),
    (lambda p:p['item']['modifierSets'][0]['modifiers'][0].update(modifierSets=None),'invalid_modifier_sets'),
])
def test_unknown_or_changed_detail_never_becomes_success(change,reason):
    payload=load('large-pizza-options-api');item=next(i for i in catalog()['result'] if i['item_id']==LARGE);change(payload)
    with pytest.raises(SkyTabError,match=reason):parse_options(payload,item)


def test_explicit_empty_tree_is_optionless_and_depth_limit_never_truncates():
    payload=load('large-pizza-options-api');item=next(i for i in catalog()['result'] if i['item_id']==LARGE)
    with pytest.raises(SkyTabError,match='depth'):parse_options(payload,item,max_depth=1)
    payload['item']['modifierSets']=[];result=parse_options(payload,item)
    assert result['option_capture_status']=='confirmed_optionless' and result['option_groups']==[]


@pytest.mark.parametrize('damage',['empty','duplicate','unreferenced','orphan','store','menu','price'])
def test_catalog_rejects_missing_ambiguous_and_wrong_source_data(damage):
    store,cats,items,_=dataset(two=True)
    if damage=='empty':items['items']=[]
    if damage=='duplicate':items['items'].append(copy.deepcopy(items['items'][0]))
    if damage=='unreferenced':cats['categories'][0]['items'].pop()
    if damage=='orphan':cats['categories'][0]['items'].append('unknown')
    if damage=='store':store['location']['locationRef']='other'
    if damage=='menu':store['location']['menuSchedules']=[]
    if damage=='price':items['items'][0]['price']=True
    with pytest.raises(SkyTabError):parse_catalog(store,cats,items,IDENT,MENU)


def test_real_capture_completes_only_after_catalog_and_every_detail_validate(tmp_path):
    c,calls,_=browser();result=scraper.scrape(args(tmp_path),c)
    assert result['complete'] and result['order_mode']=='pickup'
    assert storage.validate_capture(result)['successful_items']==2
    assert sum('/menu/item/' in u for u in calls)==2 and len(calls)==8
    assert c.open_tab.call_count==1 and c.close_tab.call_count==1 and c.close_session.call_count==1
    c.click.assert_not_called();c.scroll.assert_not_called()


def test_partial_capture_resumes_pending_queue_in_new_browser_without_recapturing_success(tmp_path):
    first,calls,_=browser();one=scraper.scrape(args(tmp_path,'--detail-limit','1'),first)
    assert not one['complete'] and one['result'][0]['options_captured'] and not one['result'][1]['options_captured']
    output=scraper.pickup_path(tmp_path/'capture.json');before=json.loads(storage.checkpoint_path(output).read_text())['selection']
    second,calls,_=browser();two=scraper.scrape(args(tmp_path),second)
    assert two['complete'] and not any(u.endswith('/'+LARGE) for u in calls) and sum('/menu/item/' in u for u in calls)==1
    assert json.loads(storage.checkpoint_path(output).read_text())['selection']==before
    third,calls,_=browser();assert scraper.scrape(args(tmp_path),third)['complete']
    assert not any('/menu/item/' in u for u in calls)


def test_interrupt_saves_success_and_resumes_exact_batch(tmp_path):
    def interrupt(url,calls):
        if url.endswith('/'+SMALL):raise KeyboardInterrupt
    first,_,_=browser(fail=interrupt)
    with pytest.raises(KeyboardInterrupt):scraper.scrape(args(tmp_path),first)
    output=scraper.pickup_path(tmp_path/'capture.json');work=json.loads(storage.checkpoint_path(output).read_text())
    assert any(e['status']=='success' for e in work['entries'].values()) and not output.exists()
    second,calls,_=browser();assert scraper.scrape(args(tmp_path),second)['complete']
    assert not any(u.endswith('/'+LARGE) for u in calls)


def test_retry_checkpoints_before_second_get_and_never_replays_native_settings(tmp_path):
    output=scraper.pickup_path(tmp_path/'capture.json')
    def timeout(url,calls):
        if url.endswith('/'+SMALL):
            count=calls.count(url)
            if count==1:raise requests.Timeout('PRIVATE transport text')
            work=json.loads(storage.checkpoint_path(output).read_text());entry=next(e for e in work['entries'].values() if e['item_id']==SMALL)
            assert entry['attempts'][0]['retry_planned'] and entry['attempts'][0]['retry_delay_s']==0
    c,calls,_=browser(fail=timeout);assert scraper.scrape(args(tmp_path),c)['complete']
    assert sum(u.endswith('/'+SMALL) for u in calls)==2;c.click.assert_not_called();c.refresh.assert_not_called()
    assert 'PRIVATE' not in storage.checkpoint_path(output).read_text()


def test_rate_limit_is_preserved_and_stops_without_retry_or_publication(tmp_path):
    def limited(url,calls):
        if '/menu/item/' in url:return {'url':url,'status':429,'body':'','retry_after':'120'}
    c,calls,_=browser(fail=limited)
    with pytest.raises(api.RequestError):scraper.scrape(args(tmp_path),c)
    assert sum('/menu/item/' in u for u in calls)==1
    output=scraper.pickup_path(tmp_path/'capture.json');assert not output.exists()
    report=json.loads(Path(str(output)+'.attempts.json').read_text())
    assert report['diagnostic']['kind']=='browser_rate_limited' and report['diagnostic']['retry_after']=='120'
    assert Path(report['diagnostic']['artifact']['path']).exists()


def test_corrupt_detail_raw_receipt_is_refetched_without_deleting_damaged_evidence(tmp_path):
    c,_,_=browser();result=scraper.scrape(args(tmp_path),c)
    receipt=storage.document(result['result'][0]['option_receipt']);path=Path(receipt['response']['path']);path.write_text('damaged')
    c,calls,_=browser();assert scraper.scrape(args(tmp_path),c)['complete']
    assert sum(u.endswith('/'+LARGE) for u in calls)==1 and not any(u.endswith('/'+SMALL) for u in calls)
    assert path.read_text()=='damaged'


def test_final_inventory_change_preserves_published_main_and_saves_new_receipts(tmp_path):
    c,_,_=browser();scraper.scrape(args(tmp_path,'--detail-limit','1'),c)
    output=scraper.pickup_path(tmp_path/'capture.json');before=output.read_bytes()
    c,calls,snap=browser();original=c.evaluate.side_effect
    def changed(tab,expression,**kw):
        result=original(tab,expression,**kw)
        if '/menu/item/' not in expression and 'fetch(args.url' in expression and '/items"' in expression:
            if sum(u.endswith('/items') for u in calls)>=2:
                payload=json.loads(result['body']);payload['items'][0]['price']+=1;result['body']=json.dumps(payload)
                snap['cards'][0]['price']='$12.51'
        return result
    c.evaluate.side_effect=changed
    with pytest.raises(SkyTabError,match='inventory_changed'):scraper.scrape(args(tmp_path),c)
    assert output.read_bytes()==before


def test_proxy_required_even_when_skipping_options(tmp_path):
    c,_,_=browser();c.proxy=None
    with pytest.raises(RuntimeError,match='proxy'):scraper.scrape(args(tmp_path,'--no-options'),c)
    c.open_tab.assert_not_called()


def test_damaged_checkpoint_and_lock_prevent_target_navigation(tmp_path):
    output=scraper.pickup_path(tmp_path/'capture.json');output.parent.mkdir();path=storage.checkpoint_path(output);path.write_text('{')
    c,_,_=browser()
    with pytest.raises(CheckpointError):scraper.scrape(args(tmp_path),c)
    c.open_tab.assert_not_called();assert path.read_text()=='{'
    path.unlink()
    with capture_lock(str(output)+'.lock'):
        with pytest.raises(CaptureLockedError):scraper.scrape(args(tmp_path),c)
    c.open_tab.assert_not_called()


def test_main_digest_and_flags_cannot_claim_unverified_completion(tmp_path):
    c,_,_=browser();main=scraper.scrape(args(tmp_path,'--detail-limit','1'),c)
    main['complete']=True
    with pytest.raises(SkyTabError,match='runtime_digest'):storage.validate_capture(main)
    output=scraper.pickup_path(tmp_path/'capture.json');main.pop('runtime_receipt');storage.seal(main,output)
    with pytest.raises(SkyTabError,match='completion_flags'):storage.validate_capture(main)


@pytest.mark.parametrize('change',['mode','menu'])
def test_context_change_during_response_is_rejected_without_another_get(tmp_path,change):
    _,_,_,snap=dataset(two=True)
    def drift(url,calls):
        if '/menu/item/' not in url:return None
        after=copy.deepcopy(snap['context'])
        if change=='mode':after['committed_modes']=['Delivery']
        else:after['active_menu_id']='different-menu'
        return {'url':url,'status':200,'content_type':'application/json','body':json.dumps(load('large-pizza-options-api')),
                'context_before':snap['context'],'context_after':after}
    c,calls,_=browser(fail=drift)
    with pytest.raises(SkyTabError):scraper.scrape(args(tmp_path),c)
    assert sum('/menu/item/' in u for u in calls)==1
    assert not scraper.pickup_path(tmp_path/'capture.json').exists()


def test_empty_rendered_inventory_cannot_complete_even_with_nonempty_api(tmp_path,monkeypatch):
    c,_,snap=browser();snap['cards']=[]
    discover=api.discover_static
    monkeypatch.setattr(api,'discover_static',lambda *a,**kw:discover(*a,**kw,max_observations=3))
    with pytest.raises(SkyTabError,match='inventory_not_stable'):scraper.scrape(args(tmp_path),c)
    assert not scraper.pickup_path(tmp_path/'capture.json').exists()


def test_rehashed_normalized_receipt_cannot_replace_raw_price_evidence(tmp_path):
    c,_,_=browser();scraper.scrape(args(tmp_path),c)
    output=scraper.pickup_path(tmp_path/'capture.json');work=json.loads(storage.checkpoint_path(output).read_text())
    entry=next(e for e in work['entries'].values() if e['item_id']==LARGE)
    receipt=storage.document(entry['receipt']);receipt['normalized']['option_groups'][0]['options'][0]['price_cents']=9999
    entry['receipt']=api.artifact(output,'tampered-normalized',receipt);atomic_json(storage.checkpoint_path(output),work)
    c,calls,_=browser();assert scraper.scrape(args(tmp_path),c)['complete']
    assert sum(u.endswith('/'+LARGE) for u in calls)==1 and not any(u.endswith('/'+SMALL) for u in calls)


def test_aged_receipt_is_refetched_and_cannot_be_renewed_with_mtime(tmp_path):
    import time
    c,_,_=browser();scraper.scrape(args(tmp_path),c)
    output=scraper.pickup_path(tmp_path/'capture.json');work=json.loads(storage.checkpoint_path(output).read_text())
    entry=next(e for e in work['entries'].values() if e['item_id']==LARGE)
    receipt=storage.document(entry['receipt']);raw=storage.document(receipt['response']);raw['captured_at']=time.time()-90000
    receipt['captured_at']=raw['captured_at'];receipt['response']=api.artifact(output,'aged-response',raw)
    entry['receipt']=api.artifact(output,'aged-normalized',receipt);atomic_json(storage.checkpoint_path(output),work)
    c,calls,_=browser();assert scraper.scrape(args(tmp_path),c)['complete']
    assert sum(u.endswith('/'+LARGE) for u in calls)==1


@pytest.mark.parametrize('field,value',[('finished_at','2099-01-01T00:00:00+00:00'),('started_at','2000-01-01T00:00:00+00:00')])
def test_resealed_invalid_run_times_do_not_qualify_capture(tmp_path,field,value):
    c,_,_=browser();main=scraper.scrape(args(tmp_path),c);main['capture_run'][field]=value
    main.pop('runtime_receipt');storage.seal(main,scraper.pickup_path(tmp_path/'capture.json'))
    with pytest.raises(SkyTabError,match='chronology'):storage.validate_capture(main)



def test_programmatic_delivery_request_is_not_silently_changed_to_pickup(tmp_path):
    settings=args(tmp_path);settings.order_mode='delivery';c,_,_=browser()
    with pytest.raises(SkyTabError,match='unsupported_order_mode'):scraper.scrape(settings,c)
    c.open_tab.assert_not_called()


@pytest.mark.parametrize('field,value',[('options_scope','all_possible_options'),('fulfillment',{})])
def test_completion_scope_and_fulfillment_remain_required_after_resealing(tmp_path,field,value):
    c,_,_=browser();main=scraper.scrape(args(tmp_path),c);main[field]=value;main.pop('runtime_receipt')
    storage.seal(main,scraper.pickup_path(tmp_path/'capture.json'))
    with pytest.raises(SkyTabError):storage.validate_capture(main)


def test_main_receipts_rebuild_missing_checkpoint_without_repeating_detail_requests(tmp_path):
    c,_,_=browser();scraper.scrape(args(tmp_path),c)
    storage.checkpoint_path(scraper.pickup_path(tmp_path/'capture.json')).unlink()
    c,calls,_=browser();assert scraper.scrape(args(tmp_path),c)['complete']
    assert not any('/menu/item/' in u for u in calls)


def test_rejected_detail_links_saved_raw_response_and_leaves_main_unpublished(tmp_path):
    _,_,_,snap=dataset(two=True)
    def changed(url,calls):
        if '/menu/item/' in url:
            payload=load('large-pizza-options-api');payload['item']['price']=0
            return {'url':url,'status':200,'content_type':'application/json','body':json.dumps(payload),
                    'context_before':snap['context'],'context_after':snap['context']}
    c,_,_=browser(fail=changed)
    with pytest.raises(SkyTabError):scraper.scrape(args(tmp_path),c)
    output=scraper.pickup_path(tmp_path/'capture.json');assert not output.exists()
    report=json.loads(Path(str(output)+'.attempts.json').read_text())
    assert storage.document(report['diagnostic']['artifact'])['status']==200
