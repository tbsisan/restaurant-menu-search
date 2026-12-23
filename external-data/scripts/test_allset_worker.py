import copy,json
from pathlib import Path
import pytest
from allset_contract import *
from allset_data import parse_catalog
from allset_browser import AllsetBrowser
import allset_lifecycle as life
from scrape_allset_menu import parser,scrape
from test_allset_contract import C,URL

D=Path(__file__).with_name('fixtures')/'allset'
class Client:
    proxy={'host':'fixture'};route_verified=True;egress_evidence={'verified':True};closed=False
    def health(self):return True
    def open_tab(self,*a):return 'fixture-tab'
    def close_tab(self,*a,**k):self.closed=True
    def close_session(self,**k):self.closed=True
    def screenshot(self,*a):return b'fixture-only-image'
class Browser:
    calls=[];interrupt_id=None
    def __init__(self,client,tab,url,**kw):self.context=copy.deepcopy(C);self.save=kw['save'];self.requests=0
    def prepare(self):self.catalog=parse_catalog(json.loads((D/'menus.json').read_text())['data'],'11809','59697105');return self.catalog
    def observation(self):return {'context':self.context,'observed_at':now(),'accepted':True,'basis':'labelled_fixture','native':{'url':URL,'restaurant':{'id':'11809','slug':URL.rsplit('/',1)[1],'type':['pickup'],'isPaused':False},'checkout':{'orderType':'pickup','visitAt':{'type':'regular'}},'ready':True,'closed':False,'dialogs':[],'menu_buttons':[self.catalog['menu']['name']+'\nAvailable until 11:00 PM'],'cards':[{'name':i['name'],'text':i['name']+' $'+str(i['price_cents']/100)} for i in self.catalog['items']]}}
    def query(self,op,ident):
        type(self).calls.append((op,ident));self.requests+=1
        if ident==self.interrupt_id:raise KeyboardInterrupt()
        name='menus.json' if op=='GetMenusByRestaurantId' else 'milanesa.json' if ident=='59697108' else 'soda.json'
        p={'requested_url':ENDPOINT,'url':ENDPOINT,'method':'POST','operation':op,'variables':request_payload(op,ident)['variables'],'status':200,'content_type':'application/json','body':(D/name).read_text(),'started_at':now(),'finished_at':now()};self.last_reference=self.save('response',p);return p
    def state(self):return {'fixture':True}

def args(tmp_path,ids=('59697108',)):
    return parser().parse_args([URL,str(tmp_path/'capture.json'),'--user','fixture','--menu-id','59697105','--item-ids',*ids,'--detail-limit','2','--request-delay','0','0'])

def test_worker_receipts_resume_and_deduplicate(tmp_path):
    Browser.calls=[];a=args(tmp_path);c=scrape(a,Client(),browser_class=Browser)
    assert not c['complete'] and c['completion']['successful']==1 and c['completion']['batch_complete']
    ref=c['receipts']['59697108'];source_time=life.read(ref)['acquisition'];body_count=len(list((tmp_path/'capture-raw/bodies').glob('*')))
    c2=scrape(a,Client(),browser_class=Browser)
    assert c2['receipts']['59697108']==ref and c2['new_successful']==0
    assert len([x for x in Browser.calls if x[0]=='GetProductById'])==1
    assert len(list((tmp_path/'capture-raw/bodies').glob('*')))==body_count
    assert life.read(ref)['acquisition']==source_time
    h=json.loads(Path(str(a.output)+'.discovery-history.json').read_text());assert len(h['inventories'])==1 and len(h['snapshots'])==4

def test_interrupted_committed_batch_survives_and_resumes(tmp_path):
    Browser.calls=[];Browser.interrupt_id='59697901';a=args(tmp_path,('59697108','59697901'))
    try:
        with pytest.raises(KeyboardInterrupt):scrape(a,Client(),browser_class=Browser)
        work=json.loads(Path(str(a.output)+'.checkpoint.json').read_text());ref=work['entries']['59697108']['receipt'];batch=work['selection']['batch_id'];assert work['last_attempt']['status']=='interrupted'
    finally:Browser.interrupt_id=None
    c=scrape(a,Client(),browser_class=Browser);assert c['receipts']['59697108']==ref and c['selection']['batch_id']==batch
    assert c['completion']['successful']==2 and c['completion']['batch_complete']
    assert [x for x in Browser.calls if x==('GetProductById','59697108')]==[('GetProductById','59697108')]

def test_wrong_context_prevents_old_receipt_reuse_and_hash_damage_rejected(tmp_path):
    c=scrape(args(tmp_path),Client(),browser_class=Browser);r=c['receipts']['59697108'];p=Path(r['path']);p.write_text(p.read_text()+' ')
    with pytest.raises(AllsetError,match='damaged'):life.validate_publication(c)
    newer=scrape(args(tmp_path),Client(),browser_class=Browser);assert newer['new_successful']==1

def test_reject_unproxied_injected_client(tmp_path):
    client=Client();client.proxy=None
    with pytest.raises(AllsetError):scrape(args(tmp_path),client,browser_class=Browser)

def test_disappeared_committed_item_deferred_not_silently_replaced():
    cat=Browser(Client(),None,URL,save=lambda *a:None).prepare();w={};life.select(w,cat,C,{},requested=['59697108','59697901']);batch=w['selection']['batch_id'];cat['items']=[i for i in cat['items'] if i['id']!='59697901'];p=life.select(w,cat,C,{},requested=['59697108','59697901']);assert p['deferred_keys']==['59697901'] and w['selection']['batch_id']==batch

def test_browser_native_matching_requires_entire_selected_inventory():
    cat=parse_catalog(json.loads((D/'menus.json').read_text())['data'],'11809','59697105');s={'cards':[{'name':i['name'],'text':i['name']+' $'+str(i['price_cents']/100)} for i in cat['items']]}
    assert AllsetBrowser.cards_match(s,cat)
    s['cards'].pop();assert not AllsetBrowser.cards_match(s,cat)

def test_expired_details_are_pending_under_current_reader_policy(tmp_path):
    from datetime import timedelta
    a=args(tmp_path);c=scrape(a,Client(),browser_class=Browser);cat=catalog=parse_catalog(json.loads((D/'menus.json').read_text())['data'],'11809','59697105');work=json.loads(Path(str(a.output)+'.checkpoint.json').read_text())
    results,rejected=life.scan(work,cat,C,age=1/3600,clock=instant(c['run']['finished_at'])+timedelta(seconds=5));assert not results and any(x['reason']=='expired_receipt' for x in rejected)
    p=life.select(work,cat,C,results,requested=['59697108']);assert p['pending_keys']==['59697108']

def test_changed_context_and_pricing_prevent_reuse(tmp_path):
    a=args(tmp_path);c=scrape(a,Client(),browser_class=Browser);cat=parse_catalog(json.loads((D/'menus.json').read_text())['data'],'11809','59697105');r=c['receipts']['59697108']
    with pytest.raises(AllsetError,match='context'):life.receipt(r,cat,{**C,'menu_id':'59696490'})
    next(i for i in cat['items'] if i['id']=='59697108')['price_cents']+=10
    with pytest.raises(AllsetError,match='binding'):life.receipt(r,cat,C)

def test_future_menu_preview_is_not_current_asap_availability():
    cat=parse_catalog(json.loads((D/'menus.json').read_text())['data'],'11809','59697105')
    assert not AllsetBrowser.menu_available({'menu_buttons':[cat['menu']['name']+'\nAvailable later']},cat)
    assert AllsetBrowser.menu_available({'menu_buttons':[cat['menu']['name']+'\nAvailable until 11:00 PM']},cat)

def test_bounded_retry_and_labelled_partial_graphql_preserve_real_source(tmp_path):
    control=tmp_path/'control.json';control.write_text(json.dumps({'schema_version':1,'scope':'allset_bounded_lifecycle','fail_before_detail':1}))
    a=args(tmp_path);a.validation_control=control;a.retry_delay=(0,0);Browser.calls=[]
    c=scrape(a,Client(),browser_class=Browser);assert c['new_successful']==1
    w=json.loads(Path(str(a.output)+'.checkpoint.json').read_text());assert any(len(s['attempts'])==2 and s['attempts'][0]['injected'] for s in w['stages'])
    assert len([x for x in Browser.calls if x[0]=='GetProductById'])==1
    control.write_text(json.dumps({'schema_version':1,'scope':'allset_bounded_lifecycle','graphql_error_once':True}))
    a.item_ids=['59697901']
    with pytest.raises(AllsetError,match='source_graphql_error'):scrape(a,Client(),browser_class=Browser)
    assert json.loads(a.output.read_text())==c
    assert json.loads(Path(str(a.output)+'.attempts.json').read_text())['diagnostic']['injected']
    originals=list((tmp_path/'capture-raw').glob('*/labelled-injected-response-*.json'));assert len(originals)==1
    clone=life.read({'path':str(originals[0]),'sha256':__import__('hashlib').sha256(originals[0].read_bytes()).hexdigest()});real=life.read(clone['source_original']);assert 'errors' not in json.loads(real['body']) and 'errors' in json.loads(clone['body'])

def test_immutable_publications_and_receipts_do_not_repeat_modifier_trees(tmp_path):
    a=args(tmp_path);capture=scrape(a,Client(),browser_class=Browser);attempt=json.loads(Path(str(a.output)+'.attempts.json').read_text());raw=json.loads(Path(attempt['capture']['path']).read_text())
    assert raw['kind']=='allset_publication_manifest' and 'items' not in raw and 'categories' not in raw
    receipt=json.loads(Path(capture['receipts']['59697108']['path']).read_text());assert 'normalized' not in receipt and 'normalized_signature' in receipt
    assert life.read(attempt['capture'])==capture
    assert len(life.validate_publication(capture))==1
