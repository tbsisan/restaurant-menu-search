"""Explicit, labelled, bounded lifecycle fault controls; disabled by default."""
from pathlib import Path
import copy,json,time
import requests
from menu_capture_storage import load_checkpoint,atomic_json,capture_lock
from dinevate_contract import DinevateError,now

class ValidationControl:
    def __init__(self,path=None):
        self.path=Path(path) if path else None
        if self.path:
            v=load_checkpoint(self.path,schema_version=1)
            if v.get('scope')!='dinevate_bounded_lifecycle' or v.get('fail_before_source',0) not in (0,1) or not 0<=v.get('barrier_seconds',0)<=30:raise DinevateError('invalid_validation_control')
    def before_source(self,kind):
        if not self.path:return
        with capture_lock(str(self.path)+'.lock'):
            v=load_checkpoint(self.path)
            if v.get('fail_before_source'):
                v['fail_before_source']=0;v.setdefault('events',[]).append({'at':now(),'kind':'labelled_pre_get_transport_fault','source_kind':kind});atomic_json(self.path,v)
                error=requests.ConnectionError('Labelled Dinevate validation fault BEFORE source request');error.injected=True;raise error
    def response(self,packet,original_ref,save):
        if not self.path:return packet
        with capture_lock(str(self.path)+'.lock'):
            v=load_checkpoint(self.path)
            if not v.get('maintenance_once'):return packet
            v['maintenance_once']=False;v.setdefault('events',[]).append({'at':now(),'kind':'labelled_maintenance_clone','original':original_ref});atomic_json(self.path,v)
        clone=copy.deepcopy(packet);clone.update(body='<html><body>Scheduled maintenance</body></html>',validation_injected=True,source_original=original_ref)
        save('labelled-injected-response',clone)
        return clone
    def after_receipt(self,ref):
        if not self.path:return
        v=load_checkpoint(self.path)
        if v.get('barrier_after_receipt') is not True:return
        v['barrier_after_receipt']=None;v.setdefault('events',[]).append({'at':now(),'kind':'labelled_external_interrupt_barrier','receipt':ref});atomic_json(self.path,v)
        atomic_json(str(self.path)+'.ready.json',{'at':now(),'receipt':ref})
        deadline=time.monotonic()+v.get('barrier_seconds',30)
        while time.monotonic()<deadline and not Path(str(self.path)+'.release').exists():time.sleep(.2)
