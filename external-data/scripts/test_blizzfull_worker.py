from pathlib import Path
import copy,json
import pytest
from blizzfull_contract import *
from blizzfull_data import *
from scrape_blizzfull_menu import scrape,parser,classify
import blizzfull_lifecycle as life
from test_blizzfull_contract import C,native_proof
D=Path(__file__).with_name('fixtures')/'blizzfull';URL=C['source_url']
class Client:
    proxy={'host':'fixture'};route_verified=True;egress_evidence={'verified':True}
    def health(self):return True
    def open_tab(self,*a):return 'fixture-tab'
    def close_tab(self,*a,**k):pass
    def close_session(self,**k):pass
    def screenshot(self,*a):return b'labelled-fixture-image'
class Browser:
    calls=[];interrupt_id=None
    def __init__(self,client,tab,url,**kw):self.context={**copy.deepcopy(C),'custom_domain_verified':False};self.save=kw['save'];self.requests=0
    def prepare(self):return parse_catalog(json.loads((D/'catalog.json').read_text()),URL,'869','1')
    def observation(self):
        stamp=now();return {'context':self.context,'observed_at':stamp,'accepted':True,'basis':'labelled_fixture','native':native_proof(stamp)}
    def state(self):return {'fixture':True}
    def close_owned_dialog(self):pass
    def get(self,kind,pid=None):
        type(self).calls.append((kind,pid));self.requests+=1
        if pid==self.interrupt_id and kind=='detail':raise KeyboardInterrupt()
        name='initial.html' if kind=='catalog' else 'pad-thai.json' if pid=='543638' else 'crab-tray.json'
        url=URL+'?orderType=take-out' if kind=='catalog' else detail_url(self.context,pid)
        p={'requested_url':url,'url':url,'status':200,'content_type':'text/html' if kind=='catalog' else 'application/json','body':(D/name).read_text(),'started_at':now(),'finished_at':now()};self.last_reference=self.save('source',p);return p

def args(tmp_path,ids=('543638',)):
    return parser().parse_args([URL,str(tmp_path/'capture.json'),'--user','fixture','--item-ids',*ids,'--detail-limit','2','--request-delay','0','0'])

def test_capture_reuse_and_content_history_dedup(tmp_path):
    Browser.calls=[];a=args(tmp_path);c=scrape(a,Client(),browser_class=Browser);assert c['completion']['successful']==1 and c['completion']['batch_complete'] and not c['complete']
    ref=c['receipts']['543638'];time=life.read(ref)['acquisition'];n=len(list((tmp_path/'capture-raw/bodies').glob('*')));d=scrape(a,Client(),browser_class=Browser)
    assert d['new_successful']==0 and d['receipts']['543638']==ref and life.read(ref)['acquisition']==time
    assert Browser.calls.count(('detail','543638'))==1 and len(list((tmp_path/'capture-raw/bodies').glob('*')))==n
    h=json.loads(Path(str(a.output)+'.discovery-history.json').read_text());assert len(h['inventories'])==1 and len(h['snapshots'])==4

def test_interrupted_committed_batch_resumes_success_without_refetch(tmp_path):
    Browser.calls=[];a=args(tmp_path,('543638','599066'));Browser.interrupt_id='599066'
    try:
        with pytest.raises(KeyboardInterrupt):scrape(a,Client(),browser_class=Browser)
        w=json.loads(Path(str(a.output)+'.checkpoint.json').read_text());ref=w['entries']['543638']['receipt'];batch=w['selection']['batch_id'];assert w['last_attempt']['status']=='interrupted'
    finally:Browser.interrupt_id=None
    c=scrape(a,Client(),browser_class=Browser);assert c['selection']['batch_id']==batch and c['receipts']['543638']==ref and c['completion']['successful']==2 and Browser.calls.count(('detail','543638'))==1

def test_corrupt_hash_expired_evidence_and_incompatible_context(tmp_path):
    a=args(tmp_path);c=scrape(a,Client(),browser_class=Browser);ref=c['receipts']['543638'];r=life.read(ref)
    with pytest.raises(BlizzfullError,match='expired'):life.validate_publication(c,clock=instant(now())+timedelta(days=2))
    Path(ref['path']).write_text(Path(ref['path']).read_text()+' ')
    with pytest.raises(BlizzfullError,match='damaged'):life.validate_publication(c)
    newer=scrape(a,Client(),browser_class=Browser);assert newer['new_successful']==1

def test_ineligible_and_disappeared_are_not_replaced():
    cat=Browser(None,None,URL,save=lambda *a:None).prepare();w={};life.select(w,cat,C,{},requested=['543638','599066']);batch=w['selection']['batch_id'];cat['eligible_ids'].remove('599066');p=life.select(w,cat,C,{},requested=['543638','599066']);assert p['deferred_keys']==['599066'] and w['selection']['batch_id']==batch
    with pytest.raises(BlizzfullError):life.select({},cat,C,{},requested=['543588'])

def test_missing_proxy_and_semantic_failure_classification(tmp_path):
    c=Client();c.proxy=None
    with pytest.raises(BlizzfullError):scrape(args(tmp_path),c,browser_class=Browser)
    assert classify(BlizzfullError('source_application_error'),'detail_get')['kind']=='unsupported_source'
    e=BlizzfullError('source_http_error');e.http_status=503;assert classify(e,'detail_get')['retryable']

def test_labelled_pre_get_retry_records_attempt_before_real_source(tmp_path):
    control=tmp_path/'control.json';control.write_text(json.dumps({'schema_version':1,'scope':'blizzfull_bounded_lifecycle','fail_before_detail':1}));a=args(tmp_path);a.validation_control=control;a.retry_delay=(0,0);Browser.calls=[]
    cap=scrape(a,Client(),browser_class=Browser);assert cap['completion']['successful']==1 and Browser.calls.count(('detail','543638'))==1
    work=json.loads(Path(str(a.output)+'.checkpoint.json').read_text());stages=[s for s in work['stages'] if s['phase']=='detail_get'];assert any(len(s['attempts'])==2 and s['attempts'][0]['injected'] for s in stages)
    assert json.loads(control.read_text())['events'][0]['kind']=='labelled_pre_get_transport_fault'

def test_labelled_application_clone_retains_real_response_and_historical_progress(tmp_path):
    from orchestrate_blizzfull_harvests import harvest_metrics,BlizzfullTarget
    a=args(tmp_path);scrape(a,Client(),browser_class=Browser);control=tmp_path/'clone.json';control.write_text(json.dumps({'schema_version':1,'scope':'blizzfull_bounded_lifecycle','application_error_once':True}));a=args(tmp_path,('543638','599066'));a.validation_control=control
    with pytest.raises(BlizzfullError,match='application'):scrape(a,Client(),browser_class=Browser)
    m=harvest_metrics(a.output,BlizzfullTarget('Sukho Thai','Dearborn Heights',URL,'869','1'));assert m['successful']==1 and not m['accepted'] and not m['unproductive'] and m['target_failure']
    event=json.loads(control.read_text())['events'][0];real=life.read(event['original']);assert json.loads(real['body'])['response']['success'] is True

def test_source_context_and_proxy_failure_domains_stay_separate():
    from scrape_blizzfull_menu import classify
    from orchestrate_blizzfull_harvests import failure_effect
    from camoufox_rest_client import ProxyVerificationError
    for code in ('source_application_error','status_map_conflict','restaurant_identity_mismatch','unsupported_contextual_option_price'):
        d=classify(BlizzfullError(code),'detail_get');assert not d['retryable'] and failure_effect(d['kind'])=='target'
    d=classify(BlizzfullError('fulfillment_unverified'),'native_prepare');assert failure_effect(d['kind'])=='neutral'
    d=classify(ProxyVerificationError('test'),'browser_open');assert failure_effect(d['kind'])=='profile'

@pytest.mark.parametrize('fault,expected',[('identity','target'),('status','target'),('rules','target'),('context','neutral')])
def test_rejected_source_and_context_never_publish_success(tmp_path,fault,expected):
    from orchestrate_blizzfull_harvests import harvest_metrics,BlizzfullTarget
    class MutatedBrowser(Browser):
        def observation(self):
            o=super().observation();o['accepted']=fault!='context';return o
        def get(self,kind,pid=None):
            p=super().get(kind,pid)
            if kind=='catalog' and fault in ('identity','status'):
                body=parse_document(p['body'])
                if fault=='identity':body['restaurant']['id']='999'
                else:body['inactives']['543588']['type']='86'
                p['body']='<script>window.BLIZZFULL='+json.dumps(body)+'</script>'
            if kind=='detail' and fault=='rules':
                body=json.loads(p['body']);body['response']['data']['fooditems'][0]['options'][0]['extraProps']={'unverified_limit':2};p['body']=json.dumps(body)
            self.last_reference=self.save('labelled-fixture-fault-'+fault,p);return p
    a=args(tmp_path)
    with pytest.raises(BlizzfullError):scrape(a,Client(),browser_class=MutatedBrowser)
    m=harvest_metrics(a.output,BlizzfullTarget('Sukho Thai','Dearborn Heights',URL,'869','1'))
    assert not m['accepted'] and not m['unproductive'] and m['failure_effect']==expected
    assert not a.output.exists()
    if fault=='rules':
        w=json.loads(Path(str(a.output)+'.checkpoint.json').read_text());entry=w['entries']['543638'];assert entry['status']=='unsupported' and life.read(entry['rejected'])['normalized']['unsupported_reasons']

@pytest.mark.parametrize('fault',['mode','restaurant_identity','order_identity','delayed_time','asap_label','closed','runtime','missing'])
@pytest.mark.parametrize('scope',['receipt','publication'])
def test_saved_accepted_flag_cannot_override_native_proof(tmp_path,fault,scope):
    a=args(tmp_path);cap=scrape(a,Client(),browser_class=Browser);catalog=Browser(None,None,URL,save=lambda *a:None).prepare()
    store=life.Store(a.output,'labelled-parent-review-fault');r=life.read(cap['receipts']['543638'])
    proof=life.read(r['before'] if scope=='receipt' else cap['evidence']['before']);assert proof['accepted'] is True
    if fault=='mode':proof['native']['order']['type']='delivery'
    elif fault=='restaurant_identity':proof['native']['restaurant']['id']='999'
    elif fault=='order_identity':proof['native']['order']['restaurant_id']='999'
    elif fault=='delayed_time':proof['native']['order']['delayedTime']=3600
    elif fault=='asap_label':proof['native']['asap_label']=False
    elif fault=='closed':proof['native']['is_open']=False
    elif fault=='runtime':proof['native']['runtime_verified']=False
    else:proof.pop('native')
    proof_ref=store.save('contradictory-native-proof',proof)
    if scope=='receipt':
        r['before']=proof_ref;ref=store.save('contradictory-receipt',r);cap['receipts']['543638']=ref
        with pytest.raises(BlizzfullError,match='native_proof'):life.receipt(ref,catalog,cap['context'])
    else:cap['evidence']['before']=proof_ref
    with pytest.raises(BlizzfullError,match='native_proof'):life.validate_publication(cap)

@pytest.mark.parametrize('status,message,kind,effect,retry',[
    (429,'All browser slots busy','browser_capacity_unavailable','neutral',False),
    (409,'Profile proxy binding mismatch','browser_configuration_error','neutral',False),
    (409,'Unknown or stale snapshot reference f1','interaction_unverified','neutral',False),
    (409,'Target is not visible and enabled','interaction_unverified','neutral',False),
    (409,'Click target moved before native input','interaction_unverified','neutral',False),
    (409,'Click target became obscured','interaction_unverified','neutral',False),
    (409,'Typing target is not editable','interaction_unverified','neutral',False),
    (502,'Browser process lost','browser_transport_error','profile',True),
])
def test_rest_capacity_and_configuration_do_not_penalize_profile(status,message,kind,effect,retry):
    import requests
    from orchestrate_blizzfull_harvests import failure_effect
    response=requests.Response();response.status_code=status;response._content=json.dumps({'error':message}).encode()
    d=classify(requests.HTTPError(response=response),'detail_get')
    assert (d['kind'],failure_effect(d['kind']),d['retryable'])==(kind,effect,retry)
@pytest.mark.parametrize('status,kind,effect,retry',[
    (429,'source_transport_error','neutral',True),(503,'source_transport_error','neutral',True),
    (401,'source_auth_error','target',False),(403,'source_auth_error','target',False),
    (400,'source_data_rejected','target',False),(404,'source_data_rejected','target',False),
    (409,'source_data_rejected','target',False),
])
def test_source_status_domains_are_separate_from_rest_service(status,kind,effect,retry):
    from orchestrate_blizzfull_harvests import failure_effect
    error=BlizzfullError('source_http_error');error.http_status=status;d=classify(error,'detail_get')
    assert (d['kind'],failure_effect(d['kind']),d['retryable'])==(kind,effect,retry)
    assert not classify(error,'native_prepare')['retryable']
