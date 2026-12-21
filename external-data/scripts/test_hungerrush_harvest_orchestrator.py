from pathlib import Path
from tempfile import TemporaryDirectory
import json
import unittest
from hungerrush_harvest_targets import *
from hungerrush_harvest_metrics import *
from orchestrate_hungerrush_harvests import parser,provider_adapter,forward_options
from test_hungerrush_worker import Client,Browser,F
from scrape_hungerrush_menu import scrape,parser as worker_parser
class AdapterTests(unittest.TestCase):
 def test_lookup_discovery_and_modes(self):
  with TemporaryDirectory()as d:
   p=Path(d)/'targets.json';p.write_text(json.dumps({'targets':[{'name':'BC Pizza','city':'Lincoln Park','ordering_url':'https://bcpizza.hungerrush.com/Order/Menu/1'},{'name':'Mention Only','city':'X','providers':['HungerRush']}]}))
   ts=discover_targets([p]);self.assertEqual(len(ts),1);self.assertEqual(batch_path(Path(d),ts[0]).parent.name,'pickup')
   with self.assertRaises(ValueError):batch_path(d,ts[0],'delivery')
   args=parser().parse_args(['--restaurants',str(p),'--hungerrush-cohort-only','--hungerrush-category','Beverages','--hungerrush-item-id','i36','--output-dir',d])
   adapter=provider_adapter(args);self.assertEqual(len(adapter.load_targets()),1);self.assertEqual(adapter.name,'hungerrush');self.assertIn('--category',forward_options(args))
 def test_current_attempt_and_exact_scope(self):
  with TemporaryDirectory()as d:
   t=HungerRushTarget('BC Pizza','Lincoln Park','https://bcpizza.hungerrush.com/Order/Menu/1');p=batch_path(d,t)
   args=worker_parser().parse_args([t.ordering_url,str(p),'--category','Beverages','--item-id','i36','--proxy-kind','static','--request-delay','0','0'])
   v=scrape(args,Client(),browser_class=Browser)
   m=harvest_metrics(p,t,requested_categories=['Beverages'],requested_item_id='i36');self.assertTrue(m['runtime_verified']);self.assertTrue(m['batch_complete']);self.assertFalse(m['menu_complete']);self.assertEqual(m['successful'],1)
   self.assertFalse(harvest_metrics(p,t,requested_categories=['Pizza'],requested_item_id='i1')['runtime_verified'])
   self.assertFalse(harvest_metrics(p,t,requested_time='asap')['runtime_verified'])
   self.assertTrue(assess_attempt(p,t,v['capture_run']['run_id'],0)['accepted']);self.assertFalse(assess_attempt(p,t,'wrong',0)['accepted'])
 def test_same_host_store_urls_keep_distinct_outputs(self):
  a=HungerRushTarget('Sammy Pizza','Lincoln Park','https://sammyspizza.hungerrush.com/Order/Menu/7');b=HungerRushTarget('Sammy Pizza','Dearborn','https://sammyspizza.hungerrush.com/Order/Menu/6')
  self.assertNotEqual(a.key,b.key);self.assertNotEqual(batch_path('synthetic',a),batch_path('synthetic',b))
 def test_fleet_interruption_preserves_child_cleanup_and_progress(self):
  from orchestrate_hungerrush_harvests import record_worker_failure
  from menu_capture_storage import atomic_json
  from hungerrush_capture_storage import now
  with TemporaryDirectory()as d:
   p=Path(d)/'m.json';t=HungerRushTarget('BC Pizza','Lincoln Park','https://bcpizza.hungerrush.com/');stamp=now();child={'schema_version':1,'platform':'hungerrush','source_url':t.ordering_url,'order_mode':'pickup','run_id':'synthetic-child','started_at':stamp,'finished_at':stamp,'status':'interrupted','cleanup_verified':True,'saved_details':1,'diagnostic':{'kind':'KeyboardInterrupt','phase':'detail_get'}};atomic_json(str(p)+'.attempts.json',child);atomic_json(str(p)+'.checkpoint.json',{'last_attempt':child})
   self.assertIsNone(record_worker_failure(p,t,'synthetic-child',stamp,'interrupted'));after=json.loads(Path(str(p)+'.attempts.json').read_text());self.assertTrue(after['cleanup_verified']);self.assertEqual(after['saved_details'],1);self.assertEqual(after['diagnostic'],child['diagnostic']);self.assertEqual(after['worker_diagnostic']['kind'],'interrupted')
 def test_shared_reaper_health_effects(self):
  from menu_harvest_orchestrator_core import default_state,reap_jobs,iso
  with TemporaryDirectory()as d:
   for unproductive,reason in [(False,'application_error'),(True,None)]:
    kind=reason or 'ProxyVerificationError'
    path=Path(d)/('done-'+str(unproductive)+'.json');path.write_text(json.dumps({'finished_at':iso(),'exit_code':1,'unproductive':unproductive,'metrics':{'failure_kind':kind,'failure_effect':failure_effect(kind)},'target_failure':{'reason':reason}if reason else None}))
    state=default_state();state['jobs']['job']={'profile_id':'synthetic-profile','target_key':'hungerrush:test','mode':'pickup','started_at':iso(),'done_file':str(path),'pid':0}
    reap_jobs(state,ema_alpha=.25,max_unproductive_attempts=2)
    self.assertEqual(bool(state['paused_profiles']),unproductive);self.assertEqual(len(state['history']),1)
    if reason:self.assertIn('hungerrush:test|pickup',state['blocked_work'])
 def test_capability_error_neutral_to_profile(self):
  self.assertEqual(failure_effect('unsupported_capability'),'target');self.assertEqual(failure_effect('application_error'),'target');self.assertEqual(failure_effect('source_http_error'),'target');self.assertEqual(failure_effect('ProxyVerificationError'),'profile');self.assertEqual(failure_effect('BrowserProfileError'),'profile');self.assertEqual(failure_effect('official_backend_required'),'profile');self.assertEqual(failure_effect('headed_official_backend_required'),'profile');self.assertEqual(failure_effect('HTTPError'),'profile');self.assertEqual(failure_effect('interrupted'),'neutral')

 def test_continuous_fleet_mode_sampling_flags_and_worker_forwarding(self):
  from unittest.mock import patch
  from menu_harvest_orchestrator_core import default_state
  import orchestrate_hungerrush_harvests as orch
  with TemporaryDirectory()as d:
   targets_file=Path(d)/'targets.json'
   targets_file.write_text(json.dumps({'targets':[{'name':'BC Pizza','city':'Lincoln Park','ordering_url':'https://bcpizza.hungerrush.com/Order/Menu/1'}]}))
   # Continuous --run works WITHOUT --once AND without --hungerrush-category (fleet mode!).
   args=parser().parse_args([
    '--restaurants',str(targets_file),'--hungerrush-cohort-only',
    '--output-dir',d,'--log-dir',str(Path(d)/'logs'),
    '--target-fraction','0.38','--max-per-section','20','--overlap-rate','0.12',
    '--average-concurrency','2','--run',
   ])
   self.assertFalse(args.once)
   adapter=provider_adapter(args)
   self.assertEqual(len(adapter.load_targets()),1)
   launched=[]
   class DummyProc:
    pid=4242
    def __init__(self,cmd,**kw):launched.append(cmd)
   state=default_state()
   state['_launch_sampling']={'target_fraction':0.35,'max_per_section':20,'overlap_rate':0.12}
   with patch.object(orch.subprocess,'Popen',DummyProc):
    job=adapter.launch('profile-1',adapter.load_targets()[0],'pickup',3.5,state)
   self.assertEqual(job['worker_scope'],'multi_pass_proportional_batch')
   cmd=launched[0]
   self.assertIn('--target-fraction',cmd);self.assertEqual(cmd[cmd.index('--target-fraction')+1],'0.35')
   self.assertIn('--max-per-section',cmd);self.assertEqual(cmd[cmd.index('--max-per-section')+1],'20')
   self.assertIn('--overlap-rate',cmd);self.assertEqual(cmd[cmd.index('--overlap-rate')+1],'0.12')
   self.assertNotIn('--mean-per-section',cmd)
   # Legacy mean_per_section + --hungerrush-require-headed still forwards cleanly.
   args_legacy=parser().parse_args([
    '--restaurants',str(targets_file),'--hungerrush-cohort-only',
    '--hungerrush-category','Beverages','--hungerrush-category-limit','1','--hungerrush-detail-limit','1',
    '--hungerrush-require-headed','--output-dir',d,'--log-dir',str(Path(d)/'logs'),
    '--mean-per-section','2.0','--average-concurrency','1',
   ])
   self.assertIn('--require-headed',forward_options(args_legacy))
   self.assertIn('--hungerrush-require-headed',forward_options(args_legacy,'hungerrush-'))
   launched.clear()
   state2=default_state()
   with patch.object(orch.subprocess,'Popen',DummyProc):
    orch.provider_adapter(args_legacy).launch('profile-1',adapter.load_targets()[0],'pickup',1.8,state2)
   cmd2=launched[0]
   self.assertIn('--mean-per-section',cmd2);self.assertEqual(cmd2[cmd2.index('--mean-per-section')+1],'1.8')
   self.assertIn('--hungerrush-require-headed',cmd2)

 def test_worker_forwards_proportional_sampling_and_require_headed_to_scraper(self):
  from unittest.mock import patch
  import orchestrate_hungerrush_harvests as orch
  with TemporaryDirectory()as d:
   pool=Path(d)/'pool.json';pmap=Path(d)/'profiles.json';sec=Path(d)/'secrets.env'
   pool.write_text(json.dumps({'providers':{'p':{'kind':'static','auth':{'username_env':'U','password_env':'P'},'endpoints':[{'id':'r1','host':'proxy.test','port':8080}]}}}))
   pmap.write_text(json.dumps({'profiles':[{'profile_id':'prof1','route_id':'r1'}]}))
   sec.write_text('U=u\nP=p\n')
   target=HungerRushTarget('BC Pizza','Lincoln Park','https://bcpizza.hungerrush.com/Order/Menu/1')
   out=Path(d)/'pickup'/'bc.json';done=Path(d)/'job.done.json'
   wargs=parser().parse_args([
    '--_worker','--profile-id','prof1','--target-json',json.dumps(target.__dict__),
    '--output',str(out),'--done-file',str(done),'--mode','pickup','--run-id','run123',
    '--pool',str(pool),'--profile-map',str(pmap),'--secrets',str(sec),
    '--target-fraction','0.38','--max-per-section','20','--overlap-rate','0.12',
    '--hungerrush-require-headed',
   ])
   seen=[]
   class FakeChild:
    def __init__(self,cmd,env=None):seen.append(cmd)
    def wait(self,timeout=None):return 0
   with patch.object(orch.subprocess,'Popen',FakeChild):
    orch.worker(wargs)
   cmd=seen[0]
   self.assertIn('--target-fraction',cmd);self.assertEqual(cmd[cmd.index('--target-fraction')+1],'0.38')
   self.assertIn('--max-per-section',cmd);self.assertEqual(cmd[cmd.index('--max-per-section')+1],'20')
   self.assertIn('--overlap-rate',cmd);self.assertEqual(cmd[cmd.index('--overlap-rate')+1],'0.12')
   self.assertIn('--require-headed',cmd)
   self.assertNotIn('--mean-per-category',cmd)

 def test_target_discovery_merges_cohort_with_supplements_and_normalizes_case(self):
  with TemporaryDirectory()as d:
   md=Path(d)/'cohort.md'
   md.write_text(
    "| 1 | Sammy's Pizza | Lincoln Park | https://doordash.test | HungerRush | https://sammyspizza.hungerrush.com/order/menu/7 |\n"
    "| 2 | Hungry Howie's Pizza | Southgate | https://doordash.test | HungerRush | https://hungryhowies.hungerrush.com/order/menu/7 |\n"
   )
   root=Path(__file__).resolve().parents[2]
   ts=discover_targets([md,root/'external-data/menu-scraping/hungerrush-target-supplements.json'])
   by_url={t.ordering_url:t for t in ts}
   self.assertIn('https://sammyspizza.hungerrush.com/Order/Menu/7',by_url)
   self.assertEqual(by_url['https://sammyspizza.hungerrush.com/Order/Menu/7'].expected_store_id,'198010')
   self.assertIn('https://hungryhowies.hungerrush.com/Order/Menu/7',by_url)
   # Genuine city conflict still raises ValueError.
   bad=Path(d)/'conflict.json'
   bad.write_text(json.dumps({'targets':[{'name':"Sammy's Pizza",'city':'Wrong City','ordering_url':'https://sammyspizza.hungerrush.com/Order/Menu/7'}]}))
   with self.assertRaises(ValueError):
    discover_targets([md,bad])
if __name__=='__main__':unittest.main()
