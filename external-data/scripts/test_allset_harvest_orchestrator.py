import json
from pathlib import Path
import pytest
from orchestrate_allset_harvests import *
from test_allset_worker import args,Client,Browser
from scrape_allset_menu import scrape,classify
from test_allset_contract import URL

def target():return AllsetTarget('Señor Lopez','Detroit',URL,'59697105','11809')
def test_saved_menu_target_identity_and_output_namespaces(tmp_path):
    p=tmp_path/'targets.json';p.write_text(json.dumps({'schema_version':1,'targets':[{'name':'Señor Lopez','city':'Detroit','ordering_url':URL+'?guest=true','menu_id':'59697105','expected_restaurant_id':'11809'}]}));ts=discover_targets([p]);assert len(ts)==1 and ts[0].key==target().key
    assert batch_path(tmp_path,target())!=batch_path(tmp_path,AllsetTarget('Señor Lopez','Detroit',URL,'59696490','11809'))
    assert not discover_targets([p],menu_id=None)[0].expected_restaurant_id=='11820'

def test_metrics_interrupted_progress_and_old_publication_not_current(tmp_path):
    a=args(tmp_path);capture=scrape(a,Client(),browser_class=Browser);m=harvest_metrics(a.output,target());assert m['accepted'] and m['successful']==1 and not m['menu_complete']
    r={'platform':'allset','source_url':URL,'run_id':'new-failure','status':'interrupted','started_at':now(),'diagnostic':{'kind':'interrupted'}};Path(str(a.output)+'.attempts.json').write_text(json.dumps(r))
    m=harvest_metrics(a.output,target(),run_id='new-failure');assert m['successful']==1 and not m['accepted'] and not m['menu_complete'] and m['failure_effect']=='neutral'
    assert not harvest_metrics(a.output,target(),run_id='nonexistent')['accepted']

def test_wrong_target_and_damaged_artifact_are_not_proxy_failures(tmp_path):
    a=args(tmp_path);scrape(a,Client(),browser_class=Browser);m=harvest_metrics(a.output,AllsetTarget('Other','Detroit',URL,'59697105','999'));assert m['state']=='damaged' and m['target_failure'] and not m['unproductive']

def test_graphql_semantic_vs_transport_classification():
    assert failure_effect(classify(AllsetError('source_graphql_error'),'detail_query')['kind'])=='target'
    e=AllsetError('source_http_error');e.http_status=503;d=classify(e,'detail_query');assert d['retryable'] and failure_effect(d['kind'])=='neutral'
    assert failure_effect('interrupted')=='neutral'

def test_shared_scheduler_recognizes_opt_in_only():
    from orchestrate_menu_harvests import parser
    p=parser();a=p.parse_args(['--providers','allset','--allset-menu-id','59697105']);assert a.providers==['allset']
    assert 'allset' not in p.parse_args([]).providers

def test_proven_numeric_alias_retains_canonical_identity(tmp_path):
    p=tmp_path/'targets.json';p.write_text(json.dumps({'schema_version':1,'targets':[{'name':'Salad House','city':'Montclair','ordering_url':'https://allsetnow.com/restaurant/salad-house-montclair-10655','menu_id':'57178265','expected_restaurant_id':10647,'verified_aliases':['https://allsetnow.com/restaurant/10647']}]}))
    t=discover_targets([p])[0];assert t.expected_restaurant_id=='10647' and t.ordering_url.endswith('10655')

def test_new_unsupported_detail_cannot_hide_behind_prior_valid_progress(tmp_path):
    from allset_contract import response_body
    from allset_lifecycle import read
    a=args(tmp_path);old=scrape(a,Client(),browser_class=Browser)
    class Unsupported(Browser):
        def query(self,op,ident):
            p=super().query(op,ident)
            if op=='GetProductById':
                b=json.loads(p['body']);b['data']['products']['data'][0]['modifierSets'][0]['validators'][0]['type']='LABELLED_UNKNOWN_RULE_FIXTURE';p['body']=json.dumps(b);self.last_reference=self.save('labelled-unsupported-rule',p)
            return p
    a.item_ids=['59697901']
    with pytest.raises(AllsetError,match='unsupported_detail_rules'):scrape(a,Client(),browser_class=Unsupported)
    m=harvest_metrics(a.output,target());assert m['successful']==1 and not m['accepted'] and m['failure_effect']=='target' and not m['unproductive']
    assert json.loads(a.output.read_text())==old
