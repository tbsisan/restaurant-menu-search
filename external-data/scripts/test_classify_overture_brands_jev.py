import importlib.util,json,copy
from pathlib import Path
import pytest
spec=importlib.util.spec_from_file_location('brand_scope',Path(__file__).with_name('classify_overture_brands_jev.py'))
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)

def group(label='Example',count=1):
 return {'brand_id':label,'brand_label':label,'local_record_count':count,'distinct_local_addresses':count,'name_variants':[label],
         'localities':['Detroit'],'website_domains':[],'brand_wikidata':[],'examples':[],
         'locations':[{'source_id':label+str(i),'name':label,'city':'Detroit','street':str(i)+' Main St'} for i in range(count)]}

def response(payload,label='unknown'):
 return {'model':m.MODEL,'answers':{k:{'type':'choice','choice':label,'confidence':1.,'probabilities':{c:float(c==label) for c in q['criteria']}} for k,q in payload['questions'].items()},'usage':{'input_tokens':100,'output_tokens':20}}

def test_grouping_retains_every_native_location_and_filters_by_exact_exclusion_reason(tmp_path):
 source=tmp_path/'source';decisions=tmp_path/'decisions'
 def feature(i,brand):
  return {'id':str(i),'properties':{'brand':{'names':{'primary':brand}},'names':{'primary':'Store '+str(i)},'addresses':[{'locality':'Detroit','freeform':'10 Main St'}],'websites':['https://example.com/location/'+str(i)]}}
 source.write_text('\n'.join(json.dumps(feature(i,b)) for i,b in [(1,'Local'),(2,'Local'),(3,'Other'),(4,'Skip')]))
 decisions.write_text('\n'.join(json.dumps({'source_id':str(i),'reason':'branded_entry_not_in_this_trial' if i<4 else 'not_marked_open'}) for i in range(1,5)))
 groups=m.prepare_groups(source,decisions)
 assert len(groups)==2 and sum(len(g['locations']) for g in groups)==3
 local=next(g for g in groups if g['brand_label']=='Local')
 assert local['local_record_count']==2 and local['distinct_local_addresses']==1
 assert local['website_domains']==['example.com']
 assert {r['source_id'] for g in groups for r in g['locations']}=={'1','2','3'}

def test_batch_questions_reference_their_own_records_and_option_order_is_cache_sensitive():
 payload=m.payload_for([group('A'),group('B')]);assert 'brands[1]' in payload['questions']['brand_1']['instructions']
 assert m.digest(payload)!=m.digest(m.payload_for([group('A'),group('B')],reverse_options=True))
 changed=copy.deepcopy(payload);changed['state']['brands'][0]['website_domains']=['new.example']
 assert m.digest(payload)!=m.digest(changed)

@pytest.mark.parametrize('corruption',['missing','nan','bad_sum','wrong_model','wrong_winner'])
def test_malformed_api_answers_are_rejected(corruption):
 p=m.payload_for([group()]);r=response(p);a=r['answers']['brand_0']
 if corruption=='missing':r['answers']={}
 elif corruption=='nan':a['probabilities']['unknown']=float('nan')
 elif corruption=='bad_sum':a['probabilities']['unknown']=.2
 elif corruption=='wrong_model':r['model']='other'
 elif corruption=='wrong_winner':a['choice']='local_group'
 with pytest.raises(ValueError):m.validate(p,r)

def test_cache_replays_exact_payload_without_network_and_budget_prevents_call(tmp_path,monkeypatch):
 p=m.payload_for([group()]);receipt={'request':p,'response':response(p),'request_sha256':m.digest(p),'elapsed_s':.1}
 folder=tmp_path/'requests';folder.mkdir();(folder/(m.digest(p)+'.json')).write_text(json.dumps(receipt))
 def no_network(*args,**kwargs):raise AssertionError('Unexpected network request')
 monkeypatch.setattr(m.urllib.request,'urlopen',no_network)
 client=m.Client(tmp_path,live=True,max_requests=0);assert client.ask(p)['response']==receipt['response'];assert client.cache_hits==1
 with pytest.raises(RuntimeError,match='budget'):client.ask(m.payload_for([group('Other')]))
 assert client.attempts==0

def test_location_projection_keeps_all_ids_and_remains_provisional(tmp_path):
 class Fake(m.Client):
  def ask(self,payload):
   key=m.digest(payload);self.request_keys.append(key)
   return {'request_sha256':key,'request':payload,'response':response(payload,'local_group'),'elapsed_s':.01}
 client=Fake(tmp_path)
 summary=m.classify([group('A',2),group('B',1)],client,1)
 projected=json.loads((tmp_path/'location-classifications.json').read_text())
 assert summary['location_count']==3 and summary['location_counts']=={'local_group':3}
 assert len({r['source_id'] for r in projected})==3
 assert all(r['provisional'] and r['classification']=='local_group' for r in projected)
 assert not (tmp_path/'provider-discovery-state.jsonl').exists()

def test_evidence_changes_cache_identity_and_is_not_mislabeled_as_web_verified():
 g=group();e={g['brand_id']:{'identity_matches_native_location':False,'facts':['Domain redirected to a parked page.']}}
 plain=m.payload_for([g]);with_e=m.payload_for([g],evidence=e)
 assert m.digest(plain)!=m.digest(with_e)
 receipt={'request':with_e,'response':response(with_e),'request_sha256':m.digest(with_e)}
 assert m.extract([g],receipt)[0]['evidence_tier']=='retrieval_unavailable_or_identity_unverified'
 e[g['brand_id']]['identity_matches_native_location']=True
 supported=m.payload_for([g],evidence=e);receipt={'request':supported,'response':response(supported),'request_sha256':m.digest(supported)}
 assert m.extract([g],receipt)[0]['evidence_tier']=='official_scope_evidence_identity_matched'

def test_user_definition_is_distinct_from_legacy_cache_and_includes_local_groups():
 config=json.loads(m.POLICY_FILE.read_text())
 p=m.payload_for([group('Local')],policy_config=config)
 assert set(p['questions']['brand_0']['criteria'])=={'independent_local','chain','needs_evidence'}
 assert 'multi-location' in config['criteria']['independent_local']
 assert 'recognition' in config['context']['user_definition']
 if config['version'] in {'user_corporatized_recognizable_brand_v4','user_corporatized_recognizable_brand_size100_v5'}:
  examples={r['restaurant']:r['user_classification'] for r in config['context']['user_definition']['calibration_examples']}
  assert examples=={"Ford's Garage":'independent_local','Ichiban':'chain'}
 assert m.digest(p)!=m.digest(m.payload_for([group('Local')]))
 m.validate(p,response(p,'independent_local'))
 # Historical five-way receipts are still checked against their own criteria.
 legacy=m.payload_for([group('Local')]);m.validate(legacy,response(legacy,'local_group'))

def test_current_definition_projects_local_group_locations_as_independent(tmp_path):
 config=json.loads(m.POLICY_FILE.read_text())
 class Fake(m.Client):
  def ask(self,payload):
   key=m.digest(payload);self.request_keys.append(key)
   return {'request_sha256':key,'request':payload,'response':response(payload,'independent_local'),'elapsed_s':.01}
 result=m.classify([group('Local',3)],Fake(tmp_path),12,policy_config=config)
 assert result['location_counts']=={'independent_local':3}
 assert result['classification_policy']['version']==config['version']

def test_custom_question_template_invalidates_strict_prompt_cache():
 config=json.loads(m.POLICY_FILE.read_text())
 original=m.payload_for([group('Local')],policy_config=config)
 changed=copy.deepcopy(config)
 changed['question_template']='Give your best estimate for `brands[{index}]`; express ordinary uncertainty in probabilities.'
 new=m.payload_for([group('Local')],policy_config=changed)
 assert new['questions']['brand_0']['instructions']==changed['question_template'].format(index=0)
 assert m.digest(new)!=m.digest(original)
