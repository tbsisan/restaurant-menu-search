import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from cashapp_harvest_targets import CashAppTarget,discover_targets,batch_path
import orchestrate_cashapp_harvests as adapter
from menu_harvest_orchestrator_core import HarvestProvider
from test_cashapp_worker import FakeClient,FakeBrowser,URL
from cashapp_worker import capture,parser as worker_parser


class CashAppOrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.targets=self.root/'targets.json';self.targets.write_text(json.dumps({'targets':[
            {'name':'Bangin burger & more','city':'Southgate','cashapp_url':URL}]}))
    def tearDown(self):self.temp.cleanup()
    def args(self):return adapter.parser().parse_args(['--restaurants',str(self.targets),'--output-dir',str(self.root/'out'),
        '--cashapp-cohort-only','--once'])
    def test_adapter_is_actual_harvest_provider(self):
        p=adapter.provider_adapter(self.args());self.assertIsInstance(p,HarvestProvider)
        target=p.load_targets()[0];self.assertEqual(target.expected_location_id,'CALL_CAESDUxSWDg2TTNDVjdLQzQ')
        self.assertEqual(p.completed([target]),set());self.assertTrue(str(p.output_path(target,'pickup')).endswith('-cashapp-pickup.json'))
    def test_url_identity_casing_and_location_hints(self):
        a=CashAppTarget('Bangin','Southgate',URL);b=CashAppTarget('Bangin','Southgate',URL.replace('$banginburgermore','$BanginBurgerMore'))
        self.assertEqual(a.key,b.key)
        with self.assertRaises(ValueError):CashAppTarget('Bangin','Southgate',URL,'CALL_wrong')
    def test_provider_mention_not_target(self):
        self.targets.write_text(json.dumps({'targets':[{'name':'X','city':'Y','pos':'cashapp'}]}))
        self.assertEqual(discover_targets([self.targets]),[])
    def test_root_alias_requires_source_binding(self):
        self.targets.write_text(json.dumps({'targets':[{'name':'X','city':'Southgate','cashapp_url':URL},
            {'name':'X','city':'Southgate','cashapp_url':'https://cash.app/$banginburgermore'}]}))
        with self.assertRaises(ValueError):discover_targets([self.targets])
    def test_known_mislabeled_discovery_reconciled_only_with_fixture_proof(self):
        self.targets.write_text(json.dumps({'targets':[{'name':'One Burger','city':'Trenton','cashapp_url':URL}]}))
        supplement=Path(__file__).resolve().parents[1]/'menu-scraping/cashapp-target-supplements.json'
        values=discover_targets([self.targets,supplement]);self.assertEqual(values[0].city,'Southgate')
        self.assertEqual(values[0].name,'Bangin burger & more');self.assertIn('One Burger',values[0].aliases)
    def test_done_acceptance_is_run_specific(self):
        target=discover_targets([self.targets])[0];out=batch_path(self.root,target)
        args=worker_parser().parse_args([URL,str(out),'--user','synthetic','--proxy-kind','static','--request-delay','0','0'])
        result=capture(args,client_class=FakeClient,browser_class=FakeBrowser)
        self.assertTrue(adapter.assess_attempt(out,target,result['run_id'],0)['accepted'])
        self.assertFalse(adapter.assess_attempt(out,target,'different-run',0)['accepted'])
        wrong=CashAppTarget(target.name,target.city,target.ordering_url,'CALL_wrong')
        self.assertFalse(adapter.assess_attempt(out,wrong,result['run_id'],0)['accepted'])
    def test_sampling_is_not_forwarded_to_bulk_scraper(self):
        args=self.args();target=discover_targets([self.targets])[0];args.log_dir=self.root/'logs';state={'jobs':{}}
        with patch.object(adapter.subprocess,'Popen') as process:
            process.return_value.pid=12345
            job=adapter.launch_worker(profile_id='test',target=target,mode='pickup',mean_per_section=.1,args=args,state=state)
        self.assertFalse(job['sampling_applied']);self.assertNotIn('--mean-per-section',process.call_args.args[0])
    def test_later_wrapper_failure_invalidates_old_success(self):
        target=discover_targets([self.targets])[0];out=batch_path(self.root,target)
        args=worker_parser().parse_args([URL,str(out),'--user','synthetic','--proxy-kind','static','--request-delay','0','0'])
        capture(args,client_class=FakeClient,browser_class=FakeBrowser)
        adapter.record_failure(out,target,'new-failure',adapter.now(),'route_configuration_error')
        self.assertFalse(adapter.metrics(out,URL)['menu_complete'])
    def test_same_run_wrapper_interrupt_preserves_child_evidence(self):
        target=discover_targets([self.targets])[0];out=batch_path(self.root,target)
        args=worker_parser().parse_args([URL,str(out),'--user','synthetic','--proxy-kind','static','--request-delay','0','0'])
        result=capture(args,client_class=FakeClient,browser_class=FakeBrowser)
        attempt_path=Path(str(out)+'.attempts.json');checkpoint_path=Path(str(out)+'.checkpoint.json')
        original=json.loads(attempt_path.read_text())
        original.update(source={'catalog_packet':result['catalog_packet']},progress={'items':51,'saved_units':1},
            diagnostic={'kind':'child_source_diagnostic','phase':'publication','artifact':result['catalog_packet']})
        work=json.loads(checkpoint_path.read_text());work['last_attempt']=original
        adapter.atomic_json(attempt_path,original);adapter.atomic_json(checkpoint_path,work)
        adapter.record_failure(out,target,result['run_id'],'2026-11-17T00:00:00Z','interrupted')
        report=json.loads(attempt_path.read_text());saved_work=json.loads(checkpoint_path.read_text())
        for key in ('started_at','cleanup_verified','source','progress','diagnostic','capture','successful','saved_units'):
            self.assertEqual(report[key],original[key])
        self.assertEqual(report['status'],'interrupted');self.assertFalse(report['complete'])
        self.assertEqual(report['worker_diagnostic'],{'kind':'interrupted','phase':'fleet_worker'})
        self.assertEqual(saved_work['last_attempt'],report);self.assertEqual(saved_work['status'],'interrupted')
        check=adapter.assess_attempt(out,target,result['run_id'],130)
        self.assertFalse(check['accepted']);self.assertFalse(check['menu_complete'])
        self.assertEqual(check['successful'],51);self.assertEqual(check['failure_kind'],'interrupted')
        self.assertFalse(check['unproductive']);self.assertIsNone(check['failure_effect'])
    def test_older_different_run_wrapper_does_not_replace_newer_child_report(self):
        target=discover_targets([self.targets])[0];out=batch_path(self.root,target)
        args=worker_parser().parse_args([URL,str(out),'--user','synthetic','--proxy-kind','static','--request-delay','0','0'])
        capture(args,client_class=FakeClient,browser_class=FakeBrowser)
        paths=[Path(str(out)+suffix) for suffix in ('.attempts.json','.checkpoint.json')]
        before=[p.read_bytes() for p in paths]
        adapter.record_failure(out,target,'older-different-run','2026-11-17T00:00:00Z','interrupted')
        self.assertEqual([p.read_bytes() for p in paths],before)
    def test_source_failure_and_deliberate_interrupt_are_profile_neutral(self):
        target=discover_targets([self.targets])[0];out=batch_path(self.root,target)
        for kind in ('invalid_envelope','unsupported_content_type','unverified_fulfillment','interrupted'):
            adapter.record_failure(out,target,'synthetic-'+kind,adapter.now(),kind)
            check=adapter.assess_attempt(out,target,'synthetic-'+kind,2)
            self.assertFalse(check['unproductive']);self.assertEqual(check['profile_health_effect'],'neutral')
        self.assertIsNone(adapter.failure_effect('interrupted'))
    def test_continuous_fleet_dispatch_without_once_allowed(self):
        args=adapter.parser().parse_args(['--restaurants',str(self.targets),'--output-dir',str(self.root/'out'),
            '--cashapp-cohort-only','--run'])
        p=adapter.provider_adapter(args);self.assertIsInstance(p,HarvestProvider)
    def test_require_headed_forwarded_and_backend_errors_affect_profile(self):
        args=adapter.parser().parse_args(['--restaurants',str(self.targets),'--output-dir',str(self.root/'out'),
            '--cashapp-cohort-only','--cashapp-require-headed'])
        self.assertIn('--require-headed',adapter.forward(args))
        self.assertIn('--cashapp-require-headed',adapter.forward(args,'cashapp-'))
        self.assertEqual(adapter.failure_effect('official_backend_required'),'profile')
        self.assertEqual(adapter.failure_effect('official_headed_backend_required'),'profile')
    def test_markdown_pipe_adjacent_url_parsed_cleanly(self):
        md=self.root/'cohort.md'
        md.write_text(f'| 1 | Bangin Burger & More | Southgate |{URL}|\n')
        targets=discover_targets([md])
        self.assertEqual(len(targets),1)
        self.assertEqual(targets[0].expected_location_id,'CALL_CAESDUxSWDg2TTNDVjdLQzQ')


if __name__=='__main__':unittest.main()
