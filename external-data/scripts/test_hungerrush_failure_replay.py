"""Controlled offline production-flow faults; never live restaurant findings."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
import json,unittest,requests
from scrape_hungerrush_menu import scrape,parser
from hungerrush_contract import HungerRushError
from hungerrush_capture_storage import validate_publication
from hungerrush_harvest_metrics import failure_effect
from test_hungerrush_transport_flow import ReplayTransport,STATE
class FaultTransport(ReplayTransport):
 def __init__(self,kind):super().__init__();self.kind=kind;self.injected=False;self.category_reads=0
 def evaluate(self,tab,expression,**kw):
  if self.kind=='browser503'and expression==STATE and not self.injected:
   self.injected=True;r=requests.Response();r.status_code=503;raise requests.HTTPError(response=r)
  value=super().evaluate(tab,expression,**kw)
  if 'fetch(url'in expression and isinstance(value,dict):
   value['synthetic_fault_case']=self.kind
   if '/Order/Item?'in expression and not self.injected and self.kind in ('application','schema','retry'):
    self.injected=True
    if self.kind=='retry':value['status']=503
    else:
     body=json.loads(value['body']);body.update({'Success':False,'FailureCategory':'SYNTHETIC_TEST'}if self.kind=='application'else{'htmlType':999});value['body']=json.dumps(body)
   if '/order/items/'in expression:
    self.category_reads+=1
    if self.kind=='context'and not self.injected:self.injected=True;value['url']+='&SYNTHETIC_CONTEXT=1'
    if self.kind=='drift'and self.category_reads==2:self.injected=True;value['body']=value['body'].replace('data-item-display="(16.9oz)Water"','data-item-display="SYNTHETIC Changed Water"')
  return value
class FailureReplayTests(unittest.TestCase):
 def args(self,p):return parser().parse_args(['https://bcpizza.hungerrush.com/',str(p),'--category','Beverages','--item-id','i36','--get-limit','6','--proxy-kind','static','--request-delay','0','0','--retry-delay','0','0'])
 def test_distinct_source_and_browser_failure_classes(self):
  for kind,code in [('application','application_error'),('schema','unsupported_html_type'),('context','rejected_response'),('drift','inventory_drift'),('browser503','HTTPError')]:
   with self.subTest(kind=kind),TemporaryDirectory()as d:
    p=Path(d)/'m.json';c=FaultTransport(kind)
    with self.assertRaises(Exception)as error:scrape(self.args(p),c)
    self.assertEqual(getattr(error.exception,'code',type(error.exception).__name__),code);self.assertTrue(c.injected);report=json.loads(Path(str(p)+'.attempts.json').read_text());self.assertEqual(failure_effect(report['diagnostic']['kind']),'profile'if kind=='browser503'else'target');self.assertTrue(report['cleanup_verified'])
 def test_safe_retry_and_newer_failure_preserve_success_without_old_acceptance(self):
  with TemporaryDirectory()as d:
   p=Path(d)/'m.json';c=FaultTransport('retry');v=scrape(self.args(p),c);self.assertEqual(len(c.source_reads),5);self.assertTrue(c.injected);validate_publication(v,output=p)
   c=FaultTransport('drift')
   with self.assertRaises(HungerRushError):scrape(self.args(p),c)
   work=json.loads(Path(str(p)+'.checkpoint.json').read_text());self.assertEqual(len(work['units']),1)
   with self.assertRaises(HungerRushError):validate_publication(v,output=p)
if __name__=='__main__':unittest.main()
