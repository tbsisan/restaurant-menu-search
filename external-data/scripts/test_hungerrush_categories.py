from copy import deepcopy
from datetime import datetime,timezone,timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import json,unittest
from hungerrush_contract import context,HungerRushError
from hungerrush_data import parse_shell
import hungerrush_capture_storage as storage
import hungerrush_category_acquisition as categories
import menu_observation_history as history
F=Path(__file__).with_name('fixtures')/'hungerrush-v1'
class CategoryTests(unittest.TestCase):
 def test_overlaps_keep_distinct_request_contexts(self):
  packet=json.loads((F/'beverages-source.json').read_text());other=deepcopy(packet);other['url']=other['requested_url']='https://bcpizza.hungerrush.com/order/items/1?Name=Pizza';from bs4 import BeautifulSoup
  soup=BeautifulSoup(other['body'],'html.parser');soup.select_one('[data-item-id=i36]')['data-item-size']='alternate';other['body']=str(soup)
  identity=parse_shell((F/'carryout.html').read_text(),'https://bcpizza.hungerrush.com/Order/Menu/1')['identity'];rows=storage.inventory({packet['requested_url']:packet,other['requested_url']:other},identity)
  self.assertEqual(sum(i['item_id']=='i36'for i in rows),2);self.assertTrue(any(len(i['memberships'])==2 for i in rows if i['item_id']!='i36'))
 def test_changed_explicit_scope_cannot_resume_unrequested_items(self):
  scope=categories.selection_scope(['category-a'],'i36');self.assertEqual(categories.compatible_selection({'selected_keys':['unrequested']},scope,['water-key']),{})
  self.assertEqual(categories.compatible_selection({'selected_keys':['water-key']},scope,['water-key'])['selected_keys'],['water-key'])
 def test_fragment_reuse_preserves_clock_and_history(self):
  with TemporaryDirectory()as d:
   out=Path(d)/'menu.json';setup=parse_shell((F/'carryout.html').read_text(),'https://bcpizza.hungerrush.com/Order/Menu/1');ctx=context(setup['identity']);packet=json.loads((F/'beverages-source.json').read_text());packet.update(method='GET',credentials_mode='same-origin');url=packet['requested_url']
   ref=storage.artifact(out,'category',packet,'synthetic-category');oid=categories.record_fragment(out,setup['identity'],ctx,url,packet,'synthetic-category','initial');row=categories.receipt(source=ref,url=url,ctx=ctx,run_id='synthetic-category',phase='initial',roster_signature='roster',max_age_hours=24,observation_id=oid)
   before=Path(str(out)+'.discovery-history.json').read_bytes();replayed,parsed=categories.validate(row,url=url,ctx=ctx,roster_signature='roster',max_age_hours=24,clock=storage.instant(packet['finished_at'])+timedelta(seconds=1));self.assertEqual(replayed['started_at'],packet['started_at']);self.assertEqual(before,Path(str(out)+'.discovery-history.json').read_bytes());categories.observation_binding(history.read_history(str(out)+'.discovery-history.json'),row,packet,parsed)
   for patch in [{'context':{**ctx,'requested_time':'asap'}},{'parser_version':99},{'roster_signature':'changed'},{'max_age_hours':.000001}]:
    changed={**row,**patch}
    with self.assertRaises(HungerRushError):categories.validate(changed,url=url,ctx=ctx,roster_signature='roster',max_age_hours=24,clock=storage.instant(packet['finished_at'])+timedelta(seconds=1))
if __name__=='__main__':unittest.main()
