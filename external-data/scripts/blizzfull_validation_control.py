"""Explicit labelled and bounded lifecycle tests; disabled normally."""
from pathlib import Path
import copy,json,time
import requests
from menu_capture_storage import load_checkpoint,atomic_json,capture_lock
from blizzfull_contract import *
class ValidationControl:
    def __init__(self,path=None):
        self.path=Path(path) if path else None
        if self.path:
            v=load_checkpoint(self.path,schema_version=1)
            if v.get('scope')!='blizzfull_bounded_lifecycle' or v.get('fail_before_detail',0) not in (0,1) or not 0<=v.get('barrier_seconds',0)<=30:raise BlizzfullError('invalid_validation_control')
    def before(self,pid):
        if not self.path:return
        with capture_lock(str(self.path)+'.lock'):
            v=load_checkpoint(self.path)
            if not v.get('fail_before_detail'):return
            v['fail_before_detail']=0;v.setdefault('events',[]).append({'at':now(),'kind':'labelled_pre_get_transport_fault','id':pid});atomic_json(self.path,v)
        e=requests.ConnectionError('Labelled Blizzfull validation fault BEFORE source GET');e.injected=True;raise e
    def response(self,p,ref,save):
        if not self.path:return p
        with capture_lock(str(self.path)+'.lock'):
            v=load_checkpoint(self.path)
            if not v.get('application_error_once'):return p
            v['application_error_once']=False;v.setdefault('events',[]).append({'at':now(),'kind':'labelled_application_error_clone','original':ref});atomic_json(self.path,v)
        clone=copy.deepcopy(p);body=json.loads(clone['body']);body['response']['success']=False;clone.update(body=json.dumps(body),validation_injected=True,source_original=ref);save('labelled-injected-response',clone);return clone
    def after(self,pid,ref):
        if not self.path:return
        v=load_checkpoint(self.path)
        if v.get('barrier_after_receipt')!=pid:return
        v['barrier_after_receipt']=None;v.setdefault('events',[]).append({'at':now(),'kind':'labelled_external_interrupt_barrier','id':pid,'receipt':ref});atomic_json(self.path,v);atomic_json(str(self.path)+'.ready.json',{'id':pid,'receipt':ref,'at':now()})
        deadline=time.monotonic()+v.get('barrier_seconds',30)
        while time.monotonic()<deadline and not Path(str(self.path)+'.release').exists():time.sleep(.2)
