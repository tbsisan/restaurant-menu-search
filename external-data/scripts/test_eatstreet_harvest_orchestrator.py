import argparse
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch,Mock,call
from menu_capture_storage import atomic_json
from menu_harvest_orchestrator_core import default_state,reap_jobs
from orchestrate_eatstreet_harvests import *
from test_eatstreet_contract import CONTEXT
from test_eatstreet_worker import Browser,Client
from scrape_eatstreet_menu import scrape,parser as scraper_parser

class CompleteContextBrowser(Browser):
    """Injected one-product inventory; scheduled acceptance is test evidence only."""
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.context['schedule']=requested_schedule(kwargs.get('pickup_at'))
    def get(self,kind,pid=None):
        packet=super().get(kind,pid)
        if kind=='menu':
            menu=json.loads(packet['body']);menu['products']=[p for p in menu['products'] if str(p['id'])=='36056938']
            for category in menu['categories']:
                if 'productIds' in category:category['productIds']=[p for p in category['productIds'] if str(p)=='36056938']
            packet['body']=json.dumps(menu)
        return packet

class AdapterTests(unittest.TestCase):
    def target(self):return EatStreetTarget('Fish Station','Detroit',CONTEXT['source_url'],'87133')
    def test_direct_provenance_and_mentions(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'targets.json';atomic_json(p,{'schema_version':1,'targets':[{'name':'Mention','city':'Detroit','provider':'eatstreet'},
                {'name':'Fish Station','city':'Detroit','ordering_url':CONTEXT['source_url']+'?tracking=x','expected_restaurant_id':'87133'}]})
            values=discover_targets([p]);self.assertEqual(len(values),1);self.assertEqual(values[0].key,CONTEXT['source_url'])
            self.assertEqual(values[0].provenance[0]['record'],2)

    def test_output_ambiguity_and_delivery_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            t=self.target();root=Path(d)/'pickup'
            for n in ('a','b'):atomic_json(root/(n+'.json'),{'platform':'eatstreet','order_mode':'pickup','source_url':t.key})
            with self.assertRaises(ValueError):batch_path(d,t)
            with self.assertRaises(ValueError):batch_path(d,t,'delivery')

    def test_shared_markdown_cohort_and_closed_state(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'cohort.md';p.write_text('| Restaurant | City | Providers |\n| Fish Station | Detroit | [EatStreet]('+CONTEXT['source_url']+') |\n| Old mention | Detroit | EatStreet |\n')
            self.assertEqual(len(discover_targets([p])),1)
            closed=Path(d)/'closed.jsonl';closed.write_text(json.dumps({'name':'Fish Station','city':'Detroit','result':'permanently_closed'})+'\n')
            self.assertEqual(discover_targets([p,closed]),[])

    def test_launch_forwards_configured_request_pacing(self):
        with tempfile.TemporaryDirectory() as d:
            a=parser().parse_args(['--mean-per-section','1','--average-concurrency','1','--eatstreet-item-ids','36056938',
                '--eatstreet-request-delay','.2','.4','--log-dir',d,'--output-dir',d])
            with patch('orchestrate_eatstreet_harvests.subprocess.Popen') as popen:
                popen.return_value.pid=99999
                launch_worker(profile_id='injected',target=self.target(),mode='pickup',mean_per_section=1,args=a,state=default_state())
            command=popen.call_args.args[0];i=command.index('--eatstreet-request-delay')
            self.assertEqual(command[i+1:i+3],['0.2','0.4'])

    def test_current_failure_does_not_hide_under_success(self):
        Browser.accepted=True;Browser.failure=False
        with tempfile.TemporaryDirectory() as d:
            args=scraper_parser().parse_args([CONTEXT['source_url'],str(Path(d)/'pickup/out.json'),'--user','injected','--item-ids','36056938'])
            capture=scrape(args,Client(),browser_class=Browser)
            m=harvest_metrics(args.output,self.target());self.assertTrue(m['runtime_verified']);self.assertEqual(m['successful'],1)
            attempt=load_checkpoint(str(args.output)+'.attempts.json');attempt.update(status='failed',diagnostic={'kind':'fulfillment_unverified'})
            atomic_json(str(args.output)+'.attempts.json',attempt)
            m=harvest_metrics(args.output,self.target());self.assertFalse(m['runtime_verified']);self.assertEqual(m['state'],'failed');self.assertEqual(m['successful'],1)
            self.assertFalse(m['unproductive']);self.assertIsNone(m['target_failure'])

    def complete_capture(self,d,pickup_at=None):
        CompleteContextBrowser.accepted=True;CompleteContextBrowser.failure=False
        output=batch_path(d,self.target())
        flags=[CONTEXT['source_url'],str(output),'--user','injected','--item-ids','36056938']
        if pickup_at:flags+=['--pickup-at',pickup_at]
        result=scrape(scraper_parser().parse_args(flags),Client(),browser_class=CompleteContextBrowser)
        self.assertTrue(result['complete'])
        return output

    def test_requested_schedule_gates_completion_progress_and_receipt_lookup(self):
        from datetime import timedelta,time as wall_time
        day=datetime.now(timezone.utc).astimezone(ZoneInfo('America/New_York')).date()+timedelta(days=1)
        requested=datetime.combine(day,wall_time(12),ZoneInfo('America/New_York')).isoformat()
        other=datetime.combine(day,wall_time(11),ZoneInfo('America/New_York')).isoformat()
        for old in (None,other):
            with self.subTest(previous=old),tempfile.TemporaryDirectory() as d:
                output=self.complete_capture(d,old)
                self.assertTrue(harvest_metrics(output,self.target(),pickup_at=old)['menu_complete'])
                with patch('orchestrate_eatstreet_harvests.lifecycle.scan',wraps=lifecycle.scan) as scan:
                    m=harvest_metrics(output,self.target(),pickup_at=requested)
                scan.assert_not_called()
                self.assertEqual(m['state'],'incompatible_context');self.assertEqual(m['successful'],0)
                self.assertFalse(m['runtime_verified']);self.assertFalse(m['menu_complete']);self.assertFalse(m['accepted'])
                a=parser().parse_args(['--mean-per-section','1','--average-concurrency','1','--output-dir',d,'--eatstreet-pickup-at',requested])
                self.assertEqual(provider_adapter(a).completed([self.target()]),set())
                a.eatstreet_pickup_at=old
                self.assertEqual(provider_adapter(a).completed([self.target()]),{(self.target().key,'pickup')})

    def worker_args(self,d,output,run_id):
        root=Path(d);(root/'empty.json').write_text('{}');(root/'secrets.env').write_text('')
        return parser().parse_args(['--mean-per-section','1','--average-concurrency','1','--profile-id','injected',
            '--target-json',json.dumps(self.target().__dict__),'--output',str(output),'--done-file',str(root/'done.json'),
            '--run-id',run_id,'--pool',str(root/'empty.json'),'--profile-map',str(root/'empty.json'),'--secrets',str(root/'secrets.env')])

    def test_worker_interrupt_uses_bounded_terminate_kill_and_cannot_credit_old_complete(self):
        with tempfile.TemporaryDirectory() as d:
            output=self.complete_capture(d);a=self.worker_args(d,output,'injected-interrupted-run')
            process=Mock();process.wait.side_effect=[KeyboardInterrupt(),subprocess.TimeoutExpired('injected',30),-9]
            with patch('orchestrate_eatstreet_harvests.resolve_profile',return_value={'CAMOFOX_PROXY_KIND':'static'}), \
                 patch('orchestrate_eatstreet_harvests.require_resolved_route'), \
                 patch('orchestrate_eatstreet_harvests.subprocess.Popen',return_value=process):
                self.assertEqual(worker(a),130)
            process.terminate.assert_called_once();process.kill.assert_called_once()
            self.assertEqual(process.wait.call_args_list,[call(),call(timeout=30),call(timeout=5)])
            done=json.loads(Path(a.done_file).read_text());m=done['metrics']
            self.assertEqual(m['state'],'interrupted');self.assertEqual(m['successful'],1)
            self.assertFalse(m['accepted']);self.assertFalse(m['runtime_verified']);self.assertFalse(m['menu_complete'])
            self.assertFalse(done['unproductive']);self.assertIsNone(done['target_failure'])
            self.assertEqual(m['latest_attempt']['run_id'],a.run_id)

    def test_worker_exception_records_new_failure_without_masking_it_with_old_complete(self):
        with tempfile.TemporaryDirectory() as d:
            output=self.complete_capture(d);a=self.worker_args(d,output,'injected-exception-run')
            with patch('orchestrate_eatstreet_harvests.resolve_profile',return_value={'CAMOFOX_PROXY_KIND':'static'}), \
                 patch('orchestrate_eatstreet_harvests.require_resolved_route'), \
                 patch('orchestrate_eatstreet_harvests.subprocess.Popen',side_effect=RuntimeError('injected launch failure')):
                self.assertEqual(worker(a),2)
            done=json.loads(Path(a.done_file).read_text());m=done['metrics']
            self.assertEqual(m['state'],'failed');self.assertEqual(m['latest_attempt']['run_id'],a.run_id)
            self.assertEqual(m['successful'],1);self.assertFalse(m['accepted']);self.assertFalse(m['menu_complete'])

    def test_wrapper_failure_preserves_only_same_run_child_facts_and_original_start(self):
        from datetime import timedelta
        with tempfile.TemporaryDirectory() as d:
            output=self.complete_capture(d);path=Path(str(output)+'.attempts.json');previous=json.loads(path.read_text())
            previous.update(cleanup_verified=True,source_scope='injected_catalog_scope',accepted=True,
                diagnostic={'kind':'injected_child_error','phase':'options_get','reason':'test_only'})
            atomic_json(path,previous)
            started=(instant(previous['started_at'])-timedelta(seconds=1)).isoformat()
            record_failure(output,self.target(),previous['run_id'],started,'interrupted',cleanup_error_type=None)
            report=json.loads(path.read_text())
            for field in ('cleanup_verified','progress','source_scope','capture','started_at'):
                self.assertEqual(report[field],previous[field])
            self.assertEqual(report['child_diagnostic'],previous['diagnostic'])
            self.assertEqual(report['diagnostic'],{'kind':'interrupted','phase':'fleet_worker','cleanup_error_type':None})
            self.assertEqual(report['status'],'interrupted');self.assertFalse(report['complete']);self.assertFalse(report['accepted'])
            m=harvest_metrics(output,self.target());self.assertFalse(m['accepted']);self.assertFalse(m['runtime_verified']);self.assertFalse(m['menu_complete'])
            # A later wrapper failure retains the actual child diagnostic.
            record_failure(output,self.target(),previous['run_id'],started,'worker_process_failed')
            again=json.loads(path.read_text());self.assertEqual(again['child_diagnostic'],previous['diagnostic'])
            self.assertEqual(again['started_at'],previous['started_at']);self.assertEqual(again['status'],'failed')

    def test_wrapper_failure_never_merges_another_run_and_preserves_newer_run_guard(self):
        from datetime import timedelta
        with tempfile.TemporaryDirectory() as d:
            output=self.complete_capture(d);path=Path(str(output)+'.attempts.json');previous=json.loads(path.read_text())
            previous.update(cleanup_verified=True,source_scope='old_run_scope',diagnostic={'kind':'old_child','phase':'options_get'})
            atomic_json(path,previous)
            # An older wrapper must leave a newer different run untouched.
            contents=path.read_bytes();older=(instant(previous['started_at'])-timedelta(seconds=1)).isoformat()
            record_failure(output,self.target(),'older-wrapper',older,'interrupted')
            self.assertEqual(path.read_bytes(),contents)
            # A genuinely newer run gets no previous run's cleanup/progress facts.
            record_failure(output,self.target(),'new-wrapper',lifecycle.now(),'interrupted')
            report=json.loads(path.read_text())
            for field in ('cleanup_verified','progress','source_scope','capture','child_diagnostic'):
                self.assertNotIn(field,report)
            self.assertEqual(report['run_id'],'new-wrapper');self.assertEqual(report['status'],'interrupted');self.assertFalse(report['complete'])

    def test_reaping_source_and_route_health_separately(self):
        with tempfile.TemporaryDirectory() as d:
            for kind,effect in [('source_data_rejected','target'),('source_auth_error','target'),('fulfillment_unverified','neutral'),('browser_transport_error','profile')]:
                state=default_state();done=Path(d)/(kind+'.json');profile='injected-'+kind
                atomic_json(done,{'exit_code':2,'finished_at':iso(),'metrics':{'failure_kind':kind,'failure_effect':failure_effect(kind)},'unproductive':effect=='profile',
                                 'target_failure':{'reason':kind} if effect=='target' else None})
                state['jobs']['test']={'job_id':'test','pid':99999999,'profile_id':profile,'target_key':self.target().key,'target_name':'Fish Station','mode':'pickup','started_at':iso(),'done_file':str(done)}
                reap_jobs(state,ema_alpha=.25,max_unproductive_attempts=2)
                self.assertEqual(profile in state['paused_profiles'],effect=='profile')
                self.assertEqual(bool(state['blocked_work']),effect in ('target',))
                self.assertEqual(failure_effect(kind),effect)

if __name__=='__main__':unittest.main()
