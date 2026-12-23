"""Resumption and completion using the real Square worker with saved API data."""
from copy import deepcopy
from datetime import datetime,timedelta,timezone
import gzip
import json
from pathlib import Path

import pytest

import scrape_square_menu as worker
import square_lifecycle as life
from square_capture_storage import validate_capture,read,artifact
from square_harvest_metrics import harvest_metrics,assess_attempt
from square_harvest_targets import SquareTarget
from square_test_support import Client,load
from square_catalog_details import merge_detail
from menu_capture_storage import load_checkpoint,atomic_json
from menu_observation_history import read_history

URL='https://motzs-burgers-southgate.square.site/'
TARGET=SquareTarget('Motz','Southgate',URL)
START=datetime(2026,11,16,12,tzinfo=timezone.utc)


def args(tmp_path,**changes):
    a=worker.parser().parse_args([URL,str(tmp_path/'pickup/menu.json'),'--proxy-kind','static','--page-size','5',
        '--availability-batch-size','5','--request-delay','0','0','--retry-delay','0','0'])
    for k,v in changes.items():setattr(a,k,v)
    return a


def run(a,monkeypatch,client=None,*,at=START):
    client=client or Client();client.clock=at;monkeypatch.setattr(worker,'now',client.now)
    return worker.scrape(a,client),client


def test_all_pages_and_batches_complete_only_verified_scope(tmp_path,monkeypatch):
    a=args(tmp_path);v,c=run(a,monkeypatch)
    assert c.requests.count('products')==6 and c.requests.count('availability')==3
    assert c.requests.count('detail')==c.requests.count('skus')==0
    assert v['inventory']['captured_pages']==[1,2,3] and len(v['result'])==15
    assert v['complete'] and v['completion']['menu_complete'] and v['completion']['batch_complete']
    assert not v['completion']['restaurant_complete'] and v['coverage']['scope']=='pickup_catalog_at_verified_time'
    assert validate_capture(v,output=a.output)==v
    m=harvest_metrics(a.output,TARGET,clock=c.clock)
    assert m['menu_complete'] and m['runtime_verified'] and m['successful']==15 and not m['restaurant_complete']


def test_limited_batch_resumes_across_profiles_and_does_not_repeat_success(tmp_path,monkeypatch):
    a=args(tmp_path,max_availability_batches=1,user='first-profile')
    first,c=run(a,monkeypatch);assert not first['complete'] and first['completion']['availability_checked']==5
    work=load_checkpoint(str(a.output)+'.checkpoint.json');selected=deepcopy(work['selection'])
    old_receipts={k:v for k,v in work['bulk_entries'].items() if read(v['receipt'],life.run_for(v['receipt']))['task']['kind']=='availability_batch'}
    a.max_availability_batches=0;a.user='different-profile'
    class OtherRoute(Client):
        def open_tab(self,*args):
            tab=super().open_tab(*args);self.egress_evidence['browser_sha256']='c'*64;return tab
    other=OtherRoute();other.proxy['host']='second-datacenter.invalid'
    second,c=run(a,monkeypatch,other,at=c.clock+timedelta(minutes=1))
    assert second['complete'] and c.requests.count('availability')==2
    assert second['completion']['reused_successful']==15 and second['completion']['new_successful']==0
    assert second['detail_batch']['batch_id']==selected['batch_id']
    assert all(second['bulk_receipts'][k]==entry for k,entry in old_receipts.items())
    h=read_history(str(a.output)+'.discovery-history.json')
    assert len(h['inventories'])==1 and len(h['snapshots'])==4


def test_interruption_after_one_availability_batch_preserves_progress(tmp_path,monkeypatch):
    a=args(tmp_path);c=Client();c.clock=START;c.interrupt=('availability',2);monkeypatch.setattr(worker,'now',c.now)
    with pytest.raises(KeyboardInterrupt):worker.scrape(a,c)
    m=harvest_metrics(a.output,TARGET,clock=c.clock)
    assert m['state']=='interrupted' and m['successful']==15 and m['availability_checked']==5
    assert not m['menu_complete'] and not m['runtime_verified']
    selected=load_checkpoint(str(a.output)+'.checkpoint.json')['selection']['batch_id']
    second,c=run(a,monkeypatch,at=c.clock+timedelta(minutes=1))
    assert second['complete'] and c.requests.count('availability')==2 and second['detail_batch']['batch_id']==selected


def test_new_availability_progress_counts_for_profile_health_on_resume(tmp_path,monkeypatch):
    a=args(tmp_path,max_availability_batches=1);_,c=run(a,monkeypatch)
    a.max_availability_batches=0;broken=Client();broken.clock=c.clock+timedelta(minutes=1)
    broken.failures.update({('availability',2):503,('availability',3):503});monkeypatch.setattr(worker,'now',broken.now)
    with pytest.raises(ValueError):worker.scrape(a,broken)
    run_id=load_checkpoint(str(a.output)+'.attempts.json')['run_id']
    m=assess_attempt(a.output,TARGET,run_id,1,clock=broken.clock)
    assert m['new_successful']==0 and m['new_availability_batches']==1 and not m['unproductive']
    assert not m['accepted'] and not m['menu_complete'] and m['availability_checked']==10


def test_interrupted_pagination_retains_only_observed_products(tmp_path,monkeypatch):
    a=args(tmp_path);c=Client();c.clock=START;c.interrupt=('products',2);monkeypatch.setattr(worker,'now',c.now)
    with pytest.raises(KeyboardInterrupt):worker.scrape(a,c)
    m=harvest_metrics(a.output,TARGET,clock=c.clock)
    assert m['successful']==5 and m['inventory_items']==15 and not m['menu_complete']
    v,c=run(a,monkeypatch,at=c.clock+timedelta(minutes=1))
    assert v['complete'] and len(v['result'])==15


def test_expired_evidence_becomes_pending_without_damaging_history(tmp_path,monkeypatch):
    a=args(tmp_path,max_age_hours=.25);first,c=run(a,monkeypatch)
    clock=c.clock+timedelta(minutes=20)
    m=harvest_metrics(a.output,TARGET,clock=clock,max_age_hours=.25)
    assert m['state']=='stale' and not m['menu_complete'] and m['successful']==0 and m['pending_items']==15
    assert not m['evidence_issues'] and m['reuse_rejections']
    second,c=run(a,monkeypatch,at=clock)
    assert second['complete'] and c.requests.count('availability')==3 and second['completion']['new_successful']==15
    assert first['capture_run']['run_id']!=second['capture_run']['run_id']
    assert validate_capture(first)  # historical validity remains independent of current expiry


def test_passed_pickup_time_expires_partial_work_but_not_a_finished_menu(tmp_path,monkeypatch):
    a=args(tmp_path/'partial',max_availability_batches=1);v,c=run(a,monkeypatch)
    clock=datetime.fromisoformat(v['context']['schedule']['requested_for'])+timedelta(seconds=1)
    m=harvest_metrics(a.output,TARGET,clock=clock)
    assert m['state']=='stale' and not m['menu_complete'] and m['pending_items']==15
    a=args(tmp_path/'finished');v,c=run(a,monkeypatch)
    clock=c.clock+timedelta(hours=23)  # Past the slot and into the next day, within the 24-hour age.
    assert clock>datetime.fromisoformat(v['context']['schedule']['requested_for'])
    m=harvest_metrics(a.output,TARGET,clock=clock)
    assert m['state']=='complete' and m['menu_complete'] and m['pending_items']==0
    assert harvest_metrics(a.output,TARGET,clock=clock+timedelta(days=30))['state']=='stale'


def test_parser_projection_upgrade_preserves_history_but_requires_current_coverage(tmp_path,monkeypatch):
    class PrepClient(Client):
        def evaluate(self,tab,expression,timeout=90):
            packet=super().evaluate(tab,expression,timeout)
            if isinstance(packet,dict) and '/products?' in packet.get('requested_url',''):
                value=json.loads(packet['body']);value['data'][0].update(min_prep_time=20,min_prep_time_duration_iso8601='PT20M');packet['body']=json.dumps(value)
            return packet
    original_parser=worker.parse_catalog_unit;original_artifact=worker.artifact
    def old_parser(unit,*a,**kw):return original_parser({**unit,'parser_revision':1},*a,**kw)
    def old_artifact(output,label,value,run):
        if isinstance(value,dict) and value.get('task',{}).get('kind')=='catalog_page':value={**value,'parser_revision':1}
        return original_artifact(output,label,value,run)
    a=args(tmp_path)
    with monkeypatch.context() as legacy:
        legacy.setattr(worker,'parse_catalog_unit',old_parser);legacy.setattr(worker,'artifact',old_artifact)
        before,c=run(a,legacy,PrepClient())
    assert before['complete'] and validate_capture(before)
    m=harvest_metrics(a.output,TARGET,clock=c.clock)
    assert m['state']=='stale' and not m['menu_complete'] and not m['evidence_issues']
    assert any(r['reason']=='parser_evidence_stale' for r in m['reuse_rejections'])
    after,c=run(a,monkeypatch,PrepClient(),at=c.clock+timedelta(minutes=1))
    assert after['complete'] and after['result'][0]['source_preparation']['minimum_minutes']==20


class ChangedClient(Client):
    def evaluate(self,tab,expression,timeout=90):
        packet=super().evaluate(tab,expression,timeout)
        if isinstance(packet,dict) and '/products?' in packet.get('requested_url',''):
            value=json.loads(packet['body'])
            for row in value['data']:
                if row['id']=='C75ZN4TNSJMCWO2SDVHRPTIJ':row['short_description']+='<p>Changed recipe</p>'
            packet['body']=json.dumps(value)
        return packet


def test_changed_item_invalidates_only_matching_bulk_receipts(tmp_path,monkeypatch):
    a=args(tmp_path);first,c=run(a,monkeypatch)
    second,c=run(a,monkeypatch,ChangedClient(),at=c.clock+timedelta(minutes=1))
    assert second['complete'] and c.requests.count('availability')==1
    assert second['completion']['new_successful']==5 and second['completion']['reused_successful']==10
    work=load_checkpoint(str(a.output)+'.checkpoint.json')
    assert any(e['reason']=='receipt_inventory_changed' for e in work['reuse_rejections'])


def test_modifier_only_change_invalidates_reuse_even_without_product_revision(tmp_path,monkeypatch):
    class ModifierChange(Client):
        def evaluate(self,tab,expression,timeout=90):
            packet=super().evaluate(tab,expression,timeout)
            if isinstance(packet,dict) and '/products?' in packet.get('requested_url',''):
                body=json.loads(packet['body'])
                for row in body['data']:
                    if row['id']=='C75ZN4TNSJMCWO2SDVHRPTIJ':row['modifiers']['data'][0]['choices'][0]['price']=.25
                packet['body']=json.dumps(body)
            return packet
    a=args(tmp_path);_,c=run(a,monkeypatch)
    v,c=run(a,monkeypatch,ModifierChange(),at=c.clock+timedelta(minutes=1))
    assert v['complete'] and c.requests.count('availability')==1 and v['completion']['reused_successful']==10


def test_effective_time_changes_do_not_mix_availability_snapshots(tmp_path,monkeypatch):
    a=args(tmp_path);first,c=run(a,monkeypatch)
    other=Client();other.ready+=900;other.label='Today at 11:30 AM'
    second,c=run(a,monkeypatch,other,at=c.clock+timedelta(minutes=1))
    assert second['complete'] and c.requests.count('availability')==3
    assert second['completion']['reused_successful']==0 and first['context']!=second['context']


def test_changed_fulfillment_rules_invalidate_reuse(tmp_path,monkeypatch):
    class NewPrepTime(Client):
        def evaluate(self,tab,expression,timeout=90):
            packet=super().evaluate(tab,expression,timeout)
            if isinstance(packet,dict) and '/store-locations?' in packet.get('requested_url',''):
                body=json.loads(packet['body']);body['data'][0]['order_prep_time']+=5;packet['body']=json.dumps(body)
            return packet
    a=args(tmp_path);_,c=run(a,monkeypatch)
    v,c=run(a,monkeypatch,NewPrepTime(),at=c.clock+timedelta(minutes=1))
    assert v['complete'] and c.requests.count('availability')==3 and v['completion']['reused_successful']==0


def test_new_failed_attempt_cannot_reactivate_complete_old_output(tmp_path,monkeypatch):
    a=args(tmp_path);first,c=run(a,monkeypatch);old=a.output.read_bytes()
    broken=Client();broken.failures[('products',1)]=403;broken.clock=c.clock+timedelta(minutes=1);monkeypatch.setattr(worker,'now',broken.now)
    with pytest.raises(ValueError):worker.scrape(a,broken)
    assert a.output.read_bytes()==old
    latest=load_checkpoint(str(a.output)+'.attempts.json')['run_id']
    m=assess_attempt(a.output,TARGET,latest,1,clock=broken.clock)
    assert not m['accepted'] and not m['menu_complete'] and not m['runtime_verified'] and m['new_successful']==0
    assert m['successful']==15  # still validated historical progress, never current completion
    with pytest.raises(ValueError,match='newer_attempt'):validate_capture(first,output=a.output)


def test_catalog_drift_between_bookends_rejects_publication(tmp_path,monkeypatch):
    class DriftingClient(ChangedClient):
        def evaluate(self,tab,expression,timeout=90):
            if self.requests.count('products')<3:return Client.evaluate(self,tab,expression,timeout)
            return super().evaluate(tab,expression,timeout)
    a=args(tmp_path);c=DriftingClient();c.clock=START;monkeypatch.setattr(worker,'now',c.now)
    with pytest.raises(ValueError,match='inventory_changed'):worker.scrape(a,c)
    assert not a.output.exists()


def test_missing_embedded_skus_fetch_only_the_needed_product(tmp_path,monkeypatch):
    class MissingClient(Client):
        def evaluate(self,tab,expression,timeout=90):
            packet=super().evaluate(tab,expression,timeout)
            if isinstance(packet,dict) and '/products?' in packet.get('requested_url',''):
                body=json.loads(packet['body'])
                for row in body['data']:
                    if row['id']=='C75ZN4TNSJMCWO2SDVHRPTIJ':row.pop('skus')
                packet['body']=json.dumps(body)
            return packet
    a=args(tmp_path);v,c=run(a,monkeypatch,MissingClient())
    assert v['complete'] and c.requests.count('detail')==c.requests.count('skus')==2
    assert validate_capture(v)==v
    unit=read(v['evidence']['initial'][1],v['capture_run']['run_id'])
    assert len(unit['details'])==1


def test_native_sku_fallback_follows_all_declared_pages(tmp_path,monkeypatch):
    class ManySkus(Client):
        def evaluate(self,tab,expression,timeout=90):
            packet=super().evaluate(tab,expression,timeout)
            if not isinstance(packet,dict) or 'body' not in packet:return packet
            url=packet.get('requested_url','');body=json.loads(packet['body'])
            if '/products?' in url:
                for row in body['data']:
                    if row['id']=='C75ZN4TNSJMCWO2SDVHRPTIJ':row.pop('skus')
            elif '/products/C75ZN4TNSJMCWO2SDVHRPTIJ/skus' in url:
                template=next(r for r in load('square-probe-v1/pickup-catalog-with-options.json')['data'] if r['id']=='C75ZN4TNSJMCWO2SDVHRPTIJ')['skus']['data'][0];rows=[]
                for i in range(101):
                    row=deepcopy(template);row.update(id='SKU_'+str(i),square_id='SKU_'+str(i),site_product_sku_id='SKU_'+str(i));rows.append(row)
                page=2 if 'page=2' in url else 1;body['data']=rows[(page-1)*100:page*100]
                body['meta']['pagination'].update(current_page=page,total=101,total_pages=2,count=len(body['data']))
            packet['body']=json.dumps(body);return packet
    a=args(tmp_path);v,c=run(a,monkeypatch,ManySkus())
    assert v['complete'] and c.requests.count('skus')==4
    assert len(next(r for r in v['result'] if r['item_id']=='C75ZN4TNSJMCWO2SDVHRPTIJ')['variants'])==101


def test_saved_native_product_and_sku_responses_repair_a_bulk_gap():
    root=Path(__file__).parent/'fixtures/square-detail-v1'
    detail=json.loads(gzip.decompress((root/'cheeseburger-detail.json.gz').read_bytes()))
    skus=json.loads(gzip.decompress((root/'cheeseburger-skus.json.gz').read_bytes()))
    original=next(r for r in load('square-probe-v1/pickup-catalog-with-options.json')['data'] if r['id']==detail['data']['id'])
    expected=deepcopy(original);original.pop('skus')
    merged=merge_detail(original,detail,[skus])
    assert {k:v for k,v in merged.items() if k!='skus'}=={k:v for k,v in expected.items() if k!='skus'}
    assert [{k:v for k,v in r.items() if k!='subscriptions'} for r in merged['skus']['data']]==expected['skus']['data']
    bad=deepcopy(skus);bad['meta']['pagination'].update(total=2,total_pages=2,per_page=1)
    with pytest.raises(ValueError,match='incomplete_sku'):merge_detail(original,detail,[bad])
    with pytest.raises(ValueError,match='duplicate_sku'):merge_detail(original,detail,[bad,dict(bad,meta={'pagination':dict(bad['meta']['pagination'],current_page=2)})])


def test_corrupt_old_receipts_are_refetched_not_credited(tmp_path,monkeypatch):
    a=args(tmp_path);v,c=run(a,monkeypatch)
    entry=next(e for e in v['bulk_receipts'].values() if read(e['receipt'],life.run_for(e['receipt']))['task']['kind']=='availability_batch')
    Path(entry['receipt']['path']).write_text('{}')
    second,c=run(a,monkeypatch,at=c.clock+timedelta(minutes=1))
    assert second['complete'] and c.requests.count('availability')==1


@pytest.mark.parametrize('age',[0,-1,float('inf'),True])
def test_invalid_freshness_policy_rejects(age,tmp_path):
    with pytest.raises(ValueError):worker.scrape(args(tmp_path,max_age_hours=age),Client())
