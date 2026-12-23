from datetime import timedelta
import hashlib
import json
from pathlib import Path
import tempfile
import unittest

from appfront_contract import AppFrontError
from appfront_harvest_targets import AppFrontTarget,discover_targets,batch_path
from appfront_harvest_metrics import harvest_metrics
from appfront_capture_storage import now
from orchestrate_appfront_harvests import record_failure
from test_appfront_contract import FIXTURES
from test_appfront_worker import Client,Browser,WorkerTests
from scrape_appfront_menu import scrape


class HarvestTests(unittest.TestCase):
    def target(self):
        return AppFrontTarget('Savvy Sliders','Riverview','https://savvysliders.appfront.app','62dff1df51e66238960ed48f','Riverview')

    def test_saved_targets_and_source_identity(self):
        reference={'path':str((FIXTURES/'shared-data.json').resolve()),'sha256':hashlib.sha256((FIXTURES/'shared-data.json').read_bytes()).hexdigest()}
        proven=AppFrontTarget('Savvy','Riverview','https://savvysliders.appfront.app','62dff1df51e66238960ed48f',identity_evidence={'directories':[reference]})
        self.assertEqual(proven.business_id,'5f611ded7aeba00e118fc03a')
        with self.assertRaisesRegex(AppFrontError,'unproven_custom_domain'):
            AppFrontTarget('Other','Riverview','https://order.example.org','branch')
        with self.assertRaisesRegex(AppFrontError,'unproven_custom_domain_alias'):
            AppFrontTarget('Savvy','Riverview','https://savvysliders.appfront.app','62dff1df51e66238960ed48f',identity_evidence={'directories':[reference]},entry_urls=('https://order.example.org',))
        with tempfile.TemporaryDirectory()as temp:
            path=Path(temp)/'targets.json';path.write_text(json.dumps({'schema_version':1,'targets':[{
                'name':'Savvy','city':'Riverview','provider':'appfront','ordering_url':'https://savvysliders.appfront.app','branch_id':'62dff1df51e66238960ed48f'}]}))
            self.assertEqual(len(discover_targets([path])),1)
            self.assertEqual(batch_path(temp,self.target()).parent.name,'pickup')

    def test_failure_over_existing_publication(self):
        with tempfile.TemporaryDirectory()as temp:
            output=Path(temp)/'capture.json';value=scrape(WorkerTests().args(output),Client(),browser_class=Browser)
            before=harvest_metrics(output,self.target(),run_id=value['capture_run']['run_id'])
            self.assertTrue(before['runtime_verified']);self.assertFalse(before['accepted'])
            record_failure(output,self.target(),'new-failure',now(),'worker_process_failed')
            after=harvest_metrics(output,self.target(),run_id='new-failure')
            self.assertEqual(after['state'],'failed');self.assertFalse(after['runtime_verified']);self.assertFalse(after['accepted'])
            self.assertEqual(after['historical_saved_details'],1)

    def test_wrapper_interruption_preserves_same_run_child_facts(self):
        with tempfile.TemporaryDirectory()as temp:
            output=Path(temp)/'capture.json';attempt=Path(str(output)+'.attempts.json');checkpoint=Path(str(output)+'.checkpoint.json')
            child={'schema_version':1,'platform':'appfront','workflow_version':2,'source_url':self.target().ordering_url,
                'branch_id':self.target().branch_id,'order_mode':'pickup','run_id':'same-run','started_at':'2026-11-17T10:00:01+00:00',
                'finished_at':'2026-11-17T10:01:00+00:00','status':'partial','complete':True,'cleanup_verified':True,
                'context_verified':True,'evidence':{'original_receipt':'unchanged'},'successful':1,'new_successful':1,
                'progress':{'successful_items':1,'saved_details':1,'batch_complete':True,'complete':True,
                    'latest_attempt_valid':True,'progress':{'successful':1,'complete':True}},
                'diagnostic':{'kind':'interrupted','phase':'detail_get'}}
            attempt.write_text(json.dumps(child));checkpoint.write_text(json.dumps({'schema_version':1,'units':{'saved':'original'},'last_attempt':child}))
            record_failure(output,self.target(),'same-run','2026-11-17T10:00:00+00:00','interrupted')
            report=json.loads(attempt.read_text());work=json.loads(checkpoint.read_text())
            self.assertEqual(report['started_at'],child['started_at']);self.assertEqual(report['child_finished_at'],child['finished_at'])
            self.assertTrue(report['cleanup_verified']);self.assertTrue(report['context_verified'])
            self.assertEqual(report['evidence'],child['evidence']);self.assertEqual(report['child_diagnostic'],child['diagnostic'])
            self.assertEqual(report['successful'],1);self.assertEqual(report['new_successful'],1)
            self.assertEqual(report['progress']['successful_items'],1);self.assertEqual(report['progress']['saved_details'],1)
            self.assertFalse(report['progress']['batch_complete']);self.assertFalse(report['progress']['complete'])
            self.assertFalse(report['progress']['latest_attempt_valid']);self.assertFalse(report['progress']['progress']['complete'])
            self.assertEqual(report['status'],'interrupted');self.assertFalse(report['complete'])
            self.assertEqual(report['diagnostic'],{'kind':'interrupted','phase':'fleet_worker'})
            self.assertEqual(work['last_attempt'],report);self.assertEqual(work['units'],{'saved':'original'})
            record_failure(output,self.target(),'same-run','2026-11-17T10:00:00+00:00','interrupted')
            self.assertEqual(json.loads(attempt.read_text())['child_finished_at'],child['finished_at'])

    def test_wrapper_failure_does_not_copy_foreign_identity_or_replace_newer_mirror(self):
        with tempfile.TemporaryDirectory()as temp:
            output=Path(temp)/'capture.json';attempt=Path(str(output)+'.attempts.json');checkpoint=Path(str(output)+'.checkpoint.json')
            foreign={'schema_version':1,'platform':'appfront','source_url':'https://other.appfront.app','branch_id':'other',
                'order_mode':'pickup','run_id':'same-run','started_at':'2026-11-17T10:00:00+00:00','status':'running','cleanup_verified':True}
            attempt.write_text(json.dumps(foreign))
            record_failure(output,self.target(),'same-run','2026-11-17T10:00:01+00:00','worker_process_failed')
            self.assertNotIn('cleanup_verified',json.loads(attempt.read_text()))
            original=attempt.read_bytes();newer={**foreign,'run_id':'newer-run','started_at':'2026-11-17T10:02:00+00:00'}
            checkpoint.write_text(json.dumps({'schema_version':1,'last_attempt':newer}));mirror=checkpoint.read_bytes()
            record_failure(output,self.target(),'same-run','2026-11-17T10:00:01+00:00','interrupted')
            self.assertEqual(attempt.read_bytes(),original);self.assertEqual(checkpoint.read_bytes(),mirror)

    def test_central_opt_in(self):
        import orchestrate_menu_harvests as mixed
        args=mixed.parser().parse_args([])
        self.assertNotIn('appfront',args.providers)
        args=mixed.parser().parse_args(['--providers','appfront','--order-mode','pickup'])
        self.assertEqual(args.providers,['appfront'])

    def test_actual_saved_defaults_and_incomplete_url_fallback(self):
        import orchestrate_appfront_harvests as appfront
        args=appfront.parser().parse_args([])
        targets=appfront.provider_adapter(args).load_targets()
        self.assertTrue(any(t.branch_id=='62dff1df51e66238960ed48f'and t.business_id=='5f611ded7aeba00e118fc03a'for t in targets))
        self.assertFalse(any('Lincoln' in t.name for t in targets))
        with tempfile.TemporaryDirectory()as temp:
            path=Path(temp)/'saved.jsonl'
            path.write_text('\n'.join(json.dumps(r)for r in [
                {'name':'Incomplete mention','city':'Riverview','providers':['appfront.app'],'pos_url':'https://savvysliders.appfront.app/serving-options'},
                {'name':'Savvy Sliders','city':'Riverview','providers':['appfront.app'],'pos_url':'https://savvysliders.appfront.app/order/?branchId=62dff1df51e66238960ed48f&branchName=Riverview&servingOptionType=pickup'}])+'\n')
            values=discover_targets([path,appfront.DEFAULT_SUPPLEMENTS])
            found=[t for t in values if t.branch_id=='62dff1df51e66238960ed48f']
            self.assertEqual(len(found),1);self.assertEqual(found[0].business_id,'5f611ded7aeba00e118fc03a')
            self.assertGreaterEqual(len(found[0].provenance),2)


if __name__=='__main__':unittest.main()
