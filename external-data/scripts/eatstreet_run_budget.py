"""Durable bounded-run ledger; reservations precede every explicit source read."""
from __future__ import annotations
from datetime import datetime,timezone
from pathlib import Path
import uuid
from menu_capture_storage import atomic_json,capture_lock,load_checkpoint
from eatstreet_contract import EatStreetError,canonical_url,native_id

TARGET='https://eatstreet.com/detroit-mi/restaurants/fish-station-south-fort-st'

def now():return datetime.now(timezone.utc).isoformat()

class EatStreetRunBudget:
    def __init__(self,path):self.path=Path(path)

    def _load(self):
        value=load_checkpoint(self.path,schema_version=1,fields={'jobs':list,'source_reads':list})
        if value is None:raise EatStreetError('missing_run_budget')
        if value.get('target')!=TARGET or value.get('max_jobs')!=8 or value.get('max_source_reads')!=60 or value.get('max_details_per_job')!=2:
            raise EatStreetError('invalid_run_budget')
        return value

    def job(self,run_id,target,products,profile,route):
        products=list(dict.fromkeys(native_id(p) for p in products))
        if canonical_url(target)!=TARGET or not 1<=len(products)<=2:raise EatStreetError('run_scope_exceeded')
        if route not in ('webshare-static-08','webshare-static-06','webshare-static-07'):raise EatStreetError('run_route_exceeded')
        if not profile.startswith('eatstreet-remaining-'):raise EatStreetError('run_owned_profile_required')
        with capture_lock(str(self.path)+'.lock'):
            value=self._load()
            if len(value['jobs'])>=8 or any(j['run_id']==run_id or j['profile']==profile for j in value['jobs']):raise EatStreetError('job_budget_exhausted')
            value['jobs'].append({'run_id':run_id,'products':products,'profile':profile,'route':route,'reserved_at':now()})
            atomic_json(self.path,value)

    def source(self,run_id,url,kind,product_id=None):
        allowed=(kind=='restaurant' and url=='https://eatstreet.com/api/v2/restaurants/fish-station-south-fort-st?yelp_site=') or (
            kind=='menu' and url=='https://eatstreet.com/api/v2/restaurants/fish-station-south-fort-st/menu?isWhiteLabelContext=false') or (
            kind=='options' and url=='https://eatstreet.com/api/v2/products/'+native_id(product_id)+'/options')
        if not allowed:raise EatStreetError('run_source_scope_exceeded')
        with capture_lock(str(self.path)+'.lock'):
            value=self._load()
            job=next((j for j in value['jobs'] if j['run_id']==run_id),None)
            if job is None and run_id!='entry-probe':raise EatStreetError('unreserved_source_run')
            if job and kind=='options' and native_id(product_id) not in job['products']+['36056938']:
                raise EatStreetError('run_detail_scope_exceeded')
            if len(value['source_reads'])>=60:raise EatStreetError('source_budget_exhausted')
            token=uuid.uuid4().hex
            value['source_reads'].append({'id':token,'run_id':run_id,'url':url,'kind':kind,'product_id':product_id,
                                         'reserved_at':now(),'status':'reserved_before_browser_fetch'})
            atomic_json(self.path,value)
            return token

    def result(self,token,packet=None,error=None):
        with capture_lock(str(self.path)+'.lock'):
            value=self._load();row=next(r for r in value['source_reads'] if r['id']==token)
            if packet:
                row.update(status='response_received',http_status=packet.get('status'),started_at=packet.get('started_at'),finished_at=packet.get('finished_at'))
            else:row.update(status='ambiguous_browser_failure',error_type=type(error).__name__)
            atomic_json(self.path,value)
