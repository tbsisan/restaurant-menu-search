"""Explicit, labelled, bounded lifecycle fault controls; disabled by default."""
from pathlib import Path
import copy,json,time
import requests
from menu_capture_storage import load_checkpoint,atomic_json,capture_lock
from allset_contract import AllsetError,now

class ValidationControl:
    def __init__(self,path=None):
        self.path=Path(path) if path else None
        if self.path:
            v=load_checkpoint(self.path,schema_version=1)
            if v.get('scope')!='allset_bounded_lifecycle' or v.get('fail_before_detail',0) not in (0,1) or not 0<=v.get('barrier_seconds',0)<=30:raise AllsetError('invalid_validation_control')
    def before_detail(self,pid):
        if not self.path:return
        with capture_lock(str(self.path)+'.lock'):
            v=load_checkpoint(self.path)
            if v.get('fail_before_detail'):
                v['fail_before_detail']=0;v.setdefault('events',[]).append({'at':now(),'kind':'labelled_pre_get_transport_fault','product_id':pid});atomic_json(self.path,v)
                error=requests.ConnectionError('Labelled Allset validation fault BEFORE source request');error.injected=True;raise error
    def response(self,packet,original_ref,save):
        if not self.path:return packet
        with capture_lock(str(self.path)+'.lock'):
            v=load_checkpoint(self.path)
            if not v.get('graphql_error_once'):return packet
            v['graphql_error_once']=False;v.setdefault('events',[]).append({'at':now(),'kind':'labelled_graphql_error_clone','original':original_ref});atomic_json(self.path,v)
        clone=copy.deepcopy(packet);body=json.loads(clone['body']);body['errors']=[{'message':'LABELLED VALIDATION ONLY: partial GraphQL result'}];clone.update(body=json.dumps(body),validation_injected=True,source_original=original_ref)
        save('labelled-injected-response',clone)
        return clone
    def after_receipt(self,pid,ref):
        if not self.path:return
        v=load_checkpoint(self.path)
        if v.get('barrier_after_receipt')!=pid:return
        v['barrier_after_receipt']=None;v.setdefault('events',[]).append({'at':now(),'kind':'labelled_external_interrupt_barrier','product_id':pid,'receipt':ref});atomic_json(self.path,v)
        atomic_json(str(self.path)+'.ready.json',{'at':now(),'product_id':pid,'receipt':ref})
        deadline=time.monotonic()+v.get('barrier_seconds',30)
        while time.monotonic()<deadline and not Path(str(self.path)+'.release').exists():time.sleep(.2)
