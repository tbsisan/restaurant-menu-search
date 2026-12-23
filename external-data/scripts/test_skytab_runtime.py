"""Real receipt/queue disk state with saved API data; never opens a browser."""
import copy
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

import scrape_skytab_menu as scraper
import skytab_api as api
import skytab_detail_queue as queue
from skytab_capture_storage import checkpoint_path,document,task_key
from skytab_coverage import coverage_path
from menu_capture_storage import atomic_json,CheckpointError
from test_skytab_capture import browser,args,IDENT,LARGE,SMALL
from test_skytab_fulfillment_coverage import runtime_browser,B

@pytest.fixture(autouse=True)
def no_wait(monkeypatch):monkeypatch.setattr('time.sleep',lambda _:None)


def output(tmp_path):return scraper.pickup_path(tmp_path/'capture.json')
def work(tmp_path):return json.loads(checkpoint_path(output(tmp_path)).read_text())
def report(tmp_path):return json.loads(Path(str(output(tmp_path))+'.attempts.json').read_text())
def details(calls):return [u.rsplit('/',1)[-1] for u in calls if '/menu/item/' in u]


def layout_browser(layout=None,fail=None):
    client,calls,_=browser(fail=fail);original=client.evaluate.side_effect
    def evaluate(tab,expression,**kw):
        response=original(tab,expression,**kw)
        if expression==api.SNAPSHOT_JS:
            if layout=='overlap':
                response['categories'].append({'section_id':'fixture-featured','section':'Fixture repeated category'})
                response['cards'] += [{**c,'section_id':'fixture-featured'} for c in list(response['cards'])]
            elif layout=='missing':response['cards']=[c for c in response['cards'] if c['name']!='Small Pizza']
            elif layout=='price':
                for c in response['cards']:
                    if c['name']=='Small Pizza':c['price']='$7.75'
            elif layout=='reverse':response['cards'].reverse()
        elif isinstance(response,dict) and response.get('status')==200:
            body=json.loads(response['body']);url=response['url']
            if url.endswith('/categories'):
                if layout=='overlap':body['categories'].append({**copy.deepcopy(body['categories'][0]),'ref':'fixture-featured','name':'Fixture repeated category'})
                elif layout=='missing':
                    for section in body['categories']:section['items']=[i for i in section['items'] if i!=SMALL]
                elif layout=='reverse':
                    for section in body['categories']:section['items'].reverse()
            elif url.endswith('/items'):
                if layout=='missing':body['items']=[i for i in body['items'] if i['ref']!=SMALL]
                elif layout=='price':
                    for i in body['items']:
                        if i['ref']==SMALL:i['price']=775
            elif url.endswith('/'+SMALL) and layout=='price':body['item']['price']=775
            response['body']=json.dumps(body)
        return response
    client.evaluate.side_effect=evaluate
    return client,calls


def test_shared_category_sampler_excludes_valid_successes_before_drawing(tmp_path,monkeypatch):
    c,calls=layout_browser();first=scraper.scrape(args(tmp_path,'--item-id',LARGE),c)
    saved=first['result'][0]['option_receipt'];observed=[];original=queue.sample_categories
    def sample(groups,successful,**kw):
        observed.append((copy.deepcopy(groups),set(successful)))
        return original(groups,successful,**kw)
    monkeypatch.setattr(queue,'sample_categories',sample)
    c,calls=layout_browser();second=scraper.scrape(args(tmp_path,'--per-category','1','--sample-seed','9'),c)
    assert details(calls)==[SMALL] and second['result'][0]['option_receipt']==saved
    assert len(observed)==1 and all(set(keys).isdisjoint(observed[0][1]) for keys in observed[0][0].values())
    assert second['detail_progress']['new_successful']==1 and second['detail_progress']['reused_successful']==1


def test_overlapping_categories_capture_one_tree_per_unique_item(tmp_path):
    c,calls=layout_browser('overlap');result=scraper.scrape(args(tmp_path,'--per-category','5','--sample-seed','7'),c)
    assert details(calls)==[LARGE,SMALL] and result['inventory']['item_occurrence_count']==4
    assert result['detail_batch']['eligible_categories']==2 and len(result['detail_batch']['selected_keys'])==2
    assert result['detail_progress']['successful']==2 and result['complete']


def test_pending_batch_keeps_seed_order_and_policy_when_flags_change(tmp_path,monkeypatch):
    c,_=layout_browser();first=scraper.scrape(args(tmp_path,'--per-category','2','--sample-seed','7','--detail-limit','1'),c)
    original=copy.deepcopy(first['detail_batch']);monkeypatch.setattr(queue,'sample_categories',Mock(side_effect=AssertionError('must not redraw')))
    c,calls=layout_browser();second=scraper.scrape(args(tmp_path,'--mean-per-category','0.1','--sample-seed','999','--item-id','not-current'),c)
    assert second['detail_batch']==original and details(calls)==[SMALL]
    assert second['detail_progress']['active_batch_pending']==0 and second['complete']


def test_committed_order_survives_inventory_reordering(tmp_path):
    def interrupt(url,calls):
        if url.endswith('/'+LARGE):raise KeyboardInterrupt
    c,_=layout_browser(fail=interrupt)
    with pytest.raises(KeyboardInterrupt):scraper.scrape(args(tmp_path,'--per-category','2','--sample-seed','7'),c)
    batch=work(tmp_path)['selection']['batch_id']
    c,calls=layout_browser('reverse');result=scraper.scrape(args(tmp_path),c)
    assert details(calls)==[LARGE,SMALL] and result['detail_batch']['batch_id']==batch


def test_missing_and_reappearing_items_are_deferred_until_batch_retirement(tmp_path):
    def interrupt(url,calls):
        if url.endswith('/'+LARGE):raise KeyboardInterrupt
    c,_=layout_browser(fail=interrupt)
    with pytest.raises(KeyboardInterrupt):scraper.scrape(args(tmp_path,'--per-category','2','--sample-seed','7'),c)
    original=work(tmp_path)['selection'];small_key=next(k for k in original['selected_keys'] if k.startswith(SMALL+':'))
    c,calls=layout_browser('missing');scraper.scrape(args(tmp_path,'--no-options'),c)
    assert work(tmp_path)['selection']['deferred_keys']==[small_key] and not details(calls)
    c,calls=layout_browser();third=scraper.scrape(args(tmp_path,'--per-category','1','--sample-seed','99'),c)
    assert details(calls)==[LARGE] and not third['menu_complete']
    assert third['detail_batch']['batch_id']==original['batch_id'] and third['detail_progress']['deferred_items']==1
    c,calls=layout_browser();fourth=scraper.scrape(args(tmp_path,'--per-category','1','--sample-seed','99'),c)
    assert details(calls)==[SMALL] and fourth['complete']
    assert any(b['batch_id']==original['batch_id'] and small_key in b['deferred_keys'] for b in work(tmp_path)['batch_history'])
    assert fourth['detail_progress']['historical_deferred_items']==1


def test_price_changed_item_is_a_new_task_without_repeating_other_success(tmp_path):
    c,_=layout_browser();old=scraper.scrape(args(tmp_path),c)
    c,calls=layout_browser('price');new=scraper.scrape(args(tmp_path),c)
    assert details(calls)==[SMALL] and new['result'][0]['option_receipt']==old['result'][0]['option_receipt']
    assert new['result'][1]['price_cents']==775 and new['detail_progress']['successful']==2
    assert len(work(tmp_path)['entries'])==3


def test_catalog_only_does_not_commit_or_replace_sampling_policy(tmp_path):
    c,calls=layout_browser();first=scraper.scrape(args(tmp_path,'--no-options'),c)
    assert not work(tmp_path)['selection'] and 'detail_batch' not in first and not details(calls)
    c,calls=layout_browser();second=scraper.scrape(args(tmp_path,'--per-category','1','--sample-seed','5'),c)
    assert len(details(calls))==1 and second['detail_batch']['per_category']==1
    c,calls=layout_browser();scraper.scrape(args(tmp_path,'--no-options'),c)
    assert work(tmp_path)['selection']==second['detail_batch'] and not details(calls)


def test_zero_poisson_draw_is_successful_neutral_and_not_menu_completion(tmp_path):
    c,calls=layout_browser();result=scraper.scrape(args(tmp_path,'--mean-per-category','1e-12','--sample-seed','0'),c)
    assert not details(calls) and not result['menu_complete'] and not result['complete']
    assert result['detail_progress']['sampling_zero_draw'] and not result['detail_progress']['batch_complete']
    assert result['detail_progress']['incomplete_items']==2
    assert report(tmp_path)['status']=='success' and report(tmp_path)['stop_reason']=='sample_empty'
    assert report(tmp_path)['profile_health_effect']=='neutral'
    c,calls=layout_browser();later=scraper.scrape(args(tmp_path,'--mean-per-category','100','--sample-seed','7'),c)
    assert later['detail_batch']['batch_id']!=result['detail_batch']['batch_id'] and later['complete']


def test_omitted_seed_is_generated_and_saved_fresh_for_each_new_batch(tmp_path,monkeypatch):
    seeds=iter((0,1));monkeypatch.setattr(queue.secrets,'randbits',lambda _:next(seeds))
    c,_=layout_browser();one=scraper.scrape(args(tmp_path,'--mean-per-category','1e-12'),c)
    c,_=layout_browser();two=scraper.scrape(args(tmp_path,'--mean-per-category','1e-12'),c)
    assert one['detail_batch']['sample_seed']==0 and two['detail_batch']['sample_seed']==1
    assert one['detail_batch']['batch_id']!=two['detail_batch']['batch_id']


def test_batch_and_progress_are_durable_before_first_detail_request(tmp_path):
    def inspect(url,calls):
        if url.endswith('/'+LARGE):
            saved=work(tmp_path);value=report(tmp_path)['progress']
            assert saved['selection']['sample_seed']==5 and saved['selection']['inventory_reference']
            assert value['active_batch_pending']==2 and value['current_item_id']==LARGE
            assert value['new_successful']==0 and value['inventory_items']==2
    c,_=layout_browser(fail=inspect);scraper.scrape(args(tmp_path,'--per-category','2','--sample-seed','5'),c)
    assert report(tmp_path)['progress']['new_successful']==2


def test_get_failure_is_checkpointed_before_read_only_recovery(tmp_path):
    failed=[False];observed=[False]
    def fail(url,calls):
        if url.endswith('/'+LARGE) and calls.count(url)==1:
            failed[0]=True;return {'url':url,'status':503,'body':'fixture failure'}
    c,calls=layout_browser(fail=fail);original=c.evaluate.side_effect
    def evaluate(tab,expression,**kw):
        if failed[0] and not observed[0] and expression==api.MENU_JS:
            observed[0]=True
            entry=next(e for e in work(tmp_path)['entries'].values() if e['item_id']==LARGE)
            attempt=entry['attempts'][-1]
            assert attempt['recovery']=='pending' and attempt['retry_delay_s']==0
            assert document(attempt['artifact'])['status']==503
        return original(tab,expression,**kw)
    c.evaluate.side_effect=evaluate;result=scraper.scrape(args(tmp_path,'--item-id',LARGE),c)
    assert observed[0] and details(calls)==[LARGE,LARGE] and result['result'][0]['options_captured']
    entry=next(e for e in work(tmp_path)['entries'].values() if e['item_id']==LARGE)
    assert entry['attempts'][0]['recovery']=='restored'
    c.click.assert_not_called();c.refresh.assert_not_called()


def test_context_drift_during_recovery_stops_before_another_get(tmp_path):
    failed=[False]
    def fail(url,calls):
        if url.endswith('/'+LARGE):failed[0]=True;return {'url':url,'status':503,'body':'fixture failure'}
    c,calls=layout_browser(fail=fail);original=c.evaluate.side_effect
    def evaluate(tab,expression,**kw):
        value=original(tab,expression,**kw)
        if failed[0] and expression==api.MENU_JS:value['committed_modes']=['Delivery']
        return value
    c.evaluate.side_effect=evaluate
    with pytest.raises(RuntimeError):scraper.scrape(args(tmp_path),c)
    assert details(calls)==[LARGE]
    entry=next(e for e in work(tmp_path)['entries'].values() if e['item_id']==LARGE)
    assert entry['attempts'][0]['recovery']=='failed' and not output(tmp_path).exists()
    c.click.assert_not_called();c.refresh.assert_not_called()


@pytest.mark.parametrize('status,kind',[(429,'browser_rate_limited'),(404,'source_request_unavailable')])
def test_terminal_responses_are_preserved_without_retry(tmp_path,status,kind):
    def fail(url,calls):
        if '/menu/item/' in url:return {'url':url,'status':status,'body':'fixture rejected','retry_after':'60'}
    c,calls=layout_browser(fail=fail)
    with pytest.raises(api.RequestError):scraper.scrape(args(tmp_path,'--max-request-attempts','9'),c)
    assert len(details(calls))==1 and report(tmp_path)['diagnostic']['kind']==kind
    assert document(report(tmp_path)['diagnostic']['artifact'])['body']=='fixture rejected'


def test_request_attempt_limit_is_configurable_and_bounded(tmp_path):
    def fail(url,calls):
        if url.endswith('/'+LARGE) and calls.count(url)<3:return {'url':url,'status':503,'body':'fixture retry'}
    c,calls=layout_browser(fail=fail);result=scraper.scrape(args(tmp_path,'--item-id',LARGE,'--max-request-attempts','3'),c)
    assert details(calls)==[LARGE,LARGE,LARGE] and result['result'][0]['options_captured']


def test_missing_checkpoint_restores_batch_policy_and_successes(tmp_path):
    c,_=layout_browser();first=scraper.scrape(args(tmp_path,'--per-category','2','--sample-seed','5','--detail-limit','1'),c)
    checkpoint_path(output(tmp_path)).unlink()
    c,calls=layout_browser();second=scraper.scrape(args(tmp_path,'--mean-per-category','100','--sample-seed','99'),c)
    assert details(calls)==[SMALL] and second['detail_batch']==first['detail_batch']
    assert second['result'][0]['option_receipt']==first['result'][0]['option_receipt']


def test_missing_checkpoint_recovers_published_captures_in_other_menu_contexts(tmp_path):
    c,_=runtime_browser(multiple=True);first=scraper.scrape(args(tmp_path),c)
    c,_=runtime_browser(multiple=True,active=B);scraper.scrape(args(tmp_path),c)
    checkpoint_path(output(tmp_path)).unlink()
    c,calls=runtime_browser(multiple=True);last=scraper.scrape(args(tmp_path),c)
    assert not details(calls) and last['complete'] and last['result'][0]['option_receipt']==first['result'][0]['option_receipt']


def test_bad_sampling_metadata_is_not_silently_reset(tmp_path):
    c,_=layout_browser();scraper.scrape(args(tmp_path,'--per-category','2','--sample-seed','5','--detail-limit','1'),c)
    cp=work(tmp_path);cp['selection']['sample_seed']='bad';atomic_json(checkpoint_path(output(tmp_path)),cp)
    before=checkpoint_path(output(tmp_path)).read_bytes();c,_=layout_browser()
    with pytest.raises(CheckpointError):scraper.scrape(args(tmp_path),c)
    assert checkpoint_path(output(tmp_path)).read_bytes()==before;c.open_tab.assert_not_called()


def test_fulfillment_transport_failure_is_never_replayed(tmp_path):
    import requests
    from skytab_browser_interactions import STATE_JS
    c,_=layout_browser();original=c.evaluate.side_effect
    def evaluate(tab,expression,**kw):
        if expression==STATE_JS:raise requests.Timeout('private native outcome')
        return original(tab,expression,**kw)
    c.evaluate.side_effect=evaluate
    with pytest.raises(requests.Timeout):scraper.scrape(args(tmp_path,'--max-request-attempts','9'),c)
    assert report(tmp_path)['diagnostic']['retryable'] is False
    assert len([s for s in work(tmp_path)['stages'] if s['phase']=='fulfillment'])==1
    c.click.assert_not_called()


def test_startup_failures_have_current_run_diagnostics_without_navigation(tmp_path):
    c,_=layout_browser();c.health.return_value=False
    with pytest.raises(RuntimeError):scraper.scrape(args(tmp_path),c)
    assert report(tmp_path)['status']=='failed' and report(tmp_path)['diagnostic']['kind']=='backend_unavailable'
    c.open_tab.assert_not_called()


@pytest.mark.parametrize('field,value',[('mean_per_category',0),('mean_per_category',float('nan')),('mean_per_category',True),('per_category',0),('per_category',True),('sample_seed','bad'),('max_request_attempts',0)])
def test_invalid_runtime_settings_stop_before_backend_or_navigation(tmp_path,field,value):
    c,_=layout_browser();settings=args(tmp_path);setattr(settings,field,value)
    with pytest.raises(ValueError):scraper.scrape(settings,c)
    c.health.assert_not_called();c.open_tab.assert_not_called()


def test_real_process_restart_uses_new_simulated_profile_proxy_without_repeating_success(tmp_path):
    worker=Path(__file__).parent/'fixtures/skytab-api/runtime/worker.py';witnesses=[]
    for number,interrupt in enumerate((True,False)):
        witness=tmp_path/f'witness-{number}.json';scenario=tmp_path/f'scenario-{number}.json'
        scenario.write_text(json.dumps({'output':str(tmp_path/'capture.json'),'witness':str(witness),
            'profile':f'offline-profile-{number}','proxy':f'offline-proxy-{number}', 'interrupt':interrupt,
            'flags':['--per-category','2','--sample-seed',str(5 if number==0 else 999)]}))
        done=subprocess.run([sys.executable,str(worker),str(scenario)],capture_output=True,text=True,timeout=30)
        assert done.returncode==(130 if interrupt else 0),done.stderr[-2000:]
        witnesses.append(json.loads(witness.read_text()))
    one,two=witnesses
    assert one['pid']!=two['pid'] and one['profile']!=two['profile'] and one['simulated_proxy']!=two['simulated_proxy']
    assert one['batch_id']==two['batch_id'] and one['selection']==two['selection']
    assert two['selection']['sample_seed']==5 and len(two['detail_urls'])==1 and two['detail_urls'][0].endswith('/'+SMALL)
    assert two['progress']['reused_successful']==1 and two['progress']['new_successful']==1


def test_explicit_seed_reproduces_a_new_selection(tmp_path):
    selected=[]
    for folder in ('one','two'):
        c,calls=layout_browser();result=scraper.scrape(args(tmp_path/folder,'--per-category','1','--sample-seed','27'),c)
        selected.append((result['detail_batch']['selected_keys'],details(calls)))
    assert selected[0]==selected[1] and len(selected[0][0])==1


def test_bad_archived_snapshot_is_reported_during_missing_checkpoint_recovery(tmp_path):
    c,_=runtime_browser(multiple=True);scraper.scrape(args(tmp_path),c)
    c,_=runtime_browser(multiple=True,active=B);scraper.scrape(args(tmp_path),c)
    index=json.loads(coverage_path(output(tmp_path)).read_text());path=Path(index['captures'][0]['capture']['path'])
    path.write_text('damaged archive');checkpoint_path(output(tmp_path)).unlink()
    c,calls=runtime_browser(multiple=True);result=scraper.scrape(args(tmp_path),c)
    assert len(details(calls))==2 and result['complete'] and work(tmp_path)['recovery_issues']
    assert path.read_text()=='damaged archive'


def test_sampling_can_be_reproduced_from_saved_inventory_and_eligibility(tmp_path):
    import random
    from skytab_capture_storage import read_inventory
    c,_=layout_browser();result=scraper.scrape(args(tmp_path,'--per-category','1','--sample-seed','27'),c)
    batch=result['detail_batch'];catalog=read_inventory(batch['inventory_reference'],IDENT)
    tasks={task_key(i,result['context']):i for i in catalog['result']};by_id={i['item_id']:k for k,i in tasks.items()}
    groups={s['section_id']:[by_id[i] for i in s['item_ids'] if by_id[i] in batch['eligible_keys']] for s in catalog['sections']}
    selected,_=queue.sample_categories(groups,count=batch['per_category'],rng=random.Random(batch['sample_seed']))
    assert [k for k in tasks if k in selected]==batch['selected_keys']


def test_published_archive_recovers_when_main_and_checkpoint_are_missing(tmp_path):
    c,_=layout_browser();first=scraper.scrape(args(tmp_path,'--per-category','2','--sample-seed','5','--detail-limit','1'),c)
    checkpoint_path(output(tmp_path)).unlink();output(tmp_path).unlink()
    c,calls=layout_browser();second=scraper.scrape(args(tmp_path,'--per-category','1','--sample-seed','99'),c)
    assert details(calls)==[SMALL] and second['detail_batch']==first['detail_batch']
    assert second['result'][0]['option_receipt']==first['result'][0]['option_receipt']


def test_client_configuration_failure_has_sanitized_current_attempt_diagnostics(tmp_path,monkeypatch):
    monkeypatch.setattr(scraper,'CamoufoxRestClient',Mock(side_effect=ValueError('private configuration detail')))
    with pytest.raises(RuntimeError,match='proxy_configuration_invalid'):scraper.scrape(args(tmp_path))
    value=report(tmp_path)
    assert value['status']=='failed' and value['diagnostic']['kind']=='route_configuration_error'
    assert value['diagnostic']['phase']=='preflight' and 'private configuration detail' not in json.dumps(value)
