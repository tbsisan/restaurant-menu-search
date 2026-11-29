import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import requests
from eatstreet_validation_control import ValidationControl
from eatstreet_run_budget import TARGET
from eatstreet_contract import EatStreetError

class ValidationTests(unittest.TestCase):
    def test_injection_requires_owned_bounded_scope_and_preserves_real_packet(self):
        with tempfile.TemporaryDirectory() as d:
            p=Path(d)/'control.json';p.write_text(json.dumps({'profile':'eatstreet-remaining-validation-test','target':TARGET,'retry_fault_once':True,'malformed_options_once':True}))
            args=SimpleNamespace(user='eatstreet-remaining-validation-test',budget_file=Path(d)/'budget')
            with patch.dict(os.environ,{'EATSTREET_VALIDATION_CONTROL':str(p)}):
                v=ValidationControl(args)
                with self.assertRaises(requests.ConnectionError):v.before_options()
                self.assertFalse(json.loads(Path(str(p)+'.retry-injected.json').read_text())['source_request_sent'])
                v.before_options() # One fault only; normal next attempt may proceed.
                packet={'body':'[]','started_at':'original-time'};saved=[]
                altered=v.options_packet(packet,lambda *a:saved.append(a) or {'path':'injected-test-only','sha256':'test'})
                self.assertEqual(packet,{'body':'[]','started_at':'original-time'})
                self.assertEqual(saved[0][1],packet);self.assertEqual(altered['body'],'{}')
                self.assertTrue(altered['test_injection']['injected']);self.assertEqual(altered['started_at'],'original-time')
                self.assertEqual(v.options_packet(packet,lambda *a:None),packet)
                args.user='unowned'
                with self.assertRaises(EatStreetError):ValidationControl(args)

if __name__=='__main__':unittest.main()
