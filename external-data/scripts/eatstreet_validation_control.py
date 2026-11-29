"""Explicit, audited lifecycle fault controls; inactive in ordinary capture.

Only a bounded owned validation run can opt in using an environment file. Real
source results and timestamps are preserved. A labelled malformed clone points
to its unchanged original; retry faults occur before any GET. The pause barrier
permits an external SIGTERM after durable receipt storage.
"""
import json
import copy
import os
from pathlib import Path
import time
import requests
from menu_capture_storage import atomic_json
from eatstreet_contract import EatStreetError
from eatstreet_run_budget import TARGET

class ValidationControl:
    def __init__(self,args):
        self.path=None;self.failed=False;self.paused=False;self.source_faulted=False
        path=os.environ.get('EATSTREET_VALIDATION_CONTROL')
        if not path:return
        self.path=Path(path);self.config=json.loads(self.path.read_text())
        if not args.budget_file or not args.user.startswith('eatstreet-remaining-') or self.config.get('profile')!=args.user or self.config.get('target')!=TARGET:
            raise EatStreetError('invalid_validation_control_scope')

    def before_options(self):
        if self.path and self.config.get('retry_fault_once') and not self.failed:
            self.failed=True
            atomic_json(str(self.path)+'.retry-injected.json',{'injected':True,'kind':'transport_before_get','pid':os.getpid(),'source_request_sent':False})
            raise requests.ConnectionError('explicit injected validation fault before source GET')

    def after_receipt(self,product_id):
        if self.path and self.config.get('pause_after_first_receipt') and not self.paused:
            self.paused=True
            atomic_json(str(self.path)+'.barrier.json',{'injected_barrier':True,'external_interrupt_expected':True,'pid':os.getpid(),'product_id':product_id,'max_wait_seconds':30})
            deadline=time.monotonic()+30
            while time.monotonic()<deadline and not Path(str(self.path)+'.release').exists():time.sleep(.2)

    def options_packet(self,packet,save):
        if not self.path or not self.config.get('malformed_options_once') or self.source_faulted:return packet
        self.source_faulted=True
        original=save('validation-real-options-before-injection',packet)
        altered=copy.deepcopy(packet);altered['body']='{}'
        altered['test_injection']={'kind':'malformed_options_array','real_source':original,'injected':True}
        save('validation-injected-options-envelope',altered)
        atomic_json(str(self.path)+'.source-injected.json',altered['test_injection'])
        return altered
