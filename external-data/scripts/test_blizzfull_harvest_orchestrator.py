from pathlib import Path
import json
import pytest
from orchestrate_blizzfull_harvests import *
from scrape_blizzfull_menu import scrape,classify
from test_blizzfull_worker import args,Client,Browser,URL

def target():return BlizzfullTarget('Sukho Thai','Dearborn Heights',URL,'869','1')
def test_discovery_canonical_alias_and_location_namespaces(tmp_path):
    p=tmp_path/'targets.json';p.write_text(json.dumps({'schema_version':1,'targets':[{'name':'Sukho Thai','city':'Dearborn Heights','ordering_url':URL+'?orderType=take-out','expected_restaurant_id':'869','expected_location_id':'1'}]}));ts=discover_targets([p]);assert ts[0].key==target().key
    assert batch_path(tmp_path,target())!=batch_path(tmp_path,BlizzfullTarget('Sukho Thai','Dearborn Heights',URL,'869','2'))
    with pytest.raises(BlizzfullError):BlizzfullTarget('Foreign','Detroit','https://example.com/',custom_domain_verified=True)
def test_current_failure_cannot_be_masked_by_old_publication(tmp_path):
    a=args(tmp_path);c=scrape(a,Client(),browser_class=Browser);m=harvest_metrics(a.output,target());assert m['accepted'] and m['successful']==1 and not m['menu_complete']
    Path(str(a.output)+'.attempts.json').write_text(json.dumps({'platform':'blizzfull','source_url':URL,'run_id':'new-interruption','status':'interrupted','started_at':now(),'diagnostic':{'kind':'interrupted'}}));m=harvest_metrics(a.output,target(),run_id='new-interruption');assert m['successful']==1 and not m['accepted'] and m['failure_effect']=='neutral'
    assert not harvest_metrics(a.output,target(),run_id='not-the-current-run')['accepted']
def test_wrong_identity_is_target_failure_not_profile(tmp_path):
    a=args(tmp_path);scrape(a,Client(),browser_class=Browser);m=harvest_metrics(a.output,BlizzfullTarget('Foreign','Detroit',URL,'999','1'));assert m['state']=='damaged' and m['target_failure'] and not m['unproductive']
def test_failure_domains():
    assert failure_effect(classify(BlizzfullError('source_application_error'),'detail_get')['kind'])=='target'
    e=BlizzfullError('source_http_error');e.http_status=503;d=classify(e,'detail_get');assert d['retryable'] and failure_effect(d['kind'])=='neutral'
