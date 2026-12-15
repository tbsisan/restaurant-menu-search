"""Read-only item/size postbacks in the verified browser's existing session.

Form state remains private/in memory. Deltas update this copy; they are never
applied to the live DOM and returned server scripts are never executed.
"""
import copy
from decimal import Decimal
import json
from pathlib import Path
import time
import random
import uuid

from urllib.parse import urlsplit

from beyondmenu_catalog import clean, restaurant_id
from beyondmenu_fulfillment import FulfillmentError, guarded_expression, verify_context
from beyondmenu_options import OptionsError, PANEL, PREFIX, controls, decode_delta, parse_details, stable_id
from menu_capture_control import Pacing
from menu_detail_queue import capture_progress, plan_batch, resume_batch, sample_categories, sample_overlap_keys
from menu_capture_storage import capture_lock
from beyondmenu_capture_control import BrowserRequestError, MAX_DETAIL_ATTEMPTS, OPTIONS_REQUEST_DELAY, execute
from beyondmenu_capture_storage import (archive, context_key, dated_context, item_identity, lock_path,
    read_requests, read_work, reusable, save_work, task_key, detail_time)
from menu_capture_storage import atomic_json
from scrape_network_policy import require_capture_proxy

METHOD='beyondmenu_aspnet_item_and_size_v1'
ROOT_ITEM='ctl00$cph$hvMenuItemID'
TRIGGER='ctl00$cph$btnTriggerMenuItemDetails'
SIZE_TRIGGER=PREFIX+'btnSizeSelected'

CONTEXT_JS=r'''(() => {
 const form=document.querySelector('form#form1');if(!form)return {error:'form_missing'};
 const fields=[...new FormData(form)].map(([name,value])=>[name,typeof value==='string'?value:null]);
 const panels={};
 for(const id of ['cph_ctl00','cph_menuItemDetailsCtrl_updatePanel',
   'cph_onlineOrderingDisabledPopupCtrl_updatePanelHelper','cph_onlineOrderingClosedNowPopupCtrl_updatePanelHelper'])
   panels[id]=[...(document.getElementById(id)?.querySelectorAll('[name]')||[])].map(e=>e.name);
 return {url:location.href,form_url:form.action,fields,panels};
})()'''


def replace(pairs,name,values):
    return [(key,value) for key,value in pairs if key!=name]+[(name,value) for value in values]


class FormState:
    def __init__(self,context,source_url):
        if not isinstance(context,dict): raise OptionsError('form_context_missing')
        try:
            expected=restaurant_id(source_url)
            if any(restaurant_id(context.get(k))!=expected for k in ('url','form_url')):
                raise OptionsError('form_context_source_mismatch')
        except ValueError: raise OptionsError('form_context_source_mismatch') from None
        if urlsplit(context['url']).netloc!=urlsplit(context['form_url']).netloc:
            raise OptionsError('form_context_origin_mismatch')
        fields=context.get('fields');panels=context.get('panels')
        if (not isinstance(fields,list) or any(not isinstance(p,(list,tuple)) or len(p)!=2 or
                any(not isinstance(v,str) for v in p) for p in fields) or not isinstance(panels,dict)
                or any(not isinstance(k,str) or not isinstance(v,list) or any(not isinstance(n,str) for n in v)
                       for k,v in panels.items())):
            raise OptionsError('invalid_form_context')
        required={'__VIEWSTATE',ROOT_ITEM,PREFIX+'hvMenuItemID',PREFIX+'hvMenuItemSizeID'}
        if not required<={k for k,_ in fields} or not dict(fields).get('__VIEWSTATE'):
            raise OptionsError('form_tokens_missing')
        self.url=context['form_url'];self.restaurant_id=expected
        self.pairs=[tuple(pair) for pair in fields]
        self.panels={key:set(names) for key,names in panels.items()}

    def request(self,item_id,*,size=None):
        pairs=list(self.pairs)
        for name in (TRIGGER,SIZE_TRIGGER): pairs=replace(pairs,name,[])
        for name,value in [(ROOT_ITEM,item_id),('__EVENTTARGET',''),('__EVENTARGUMENT',''),('__ASYNCPOST','true')]:
            pairs=replace(pairs,name,[value])
        trigger=TRIGGER
        panel='ctl00$cph$ctl00'
        if size is not None:
            trigger=SIZE_TRIGGER;panel='ctl00$cph$menuItemDetailsCtrl$updatePanel'
            for name,value in [(PREFIX+'hvMenuItemID',item_id),(PREFIX+'hvMenuItemSizeID',size['size_id']),
                               (PANEL+'_size',size['_control_value'])]:
                pairs=replace(pairs,name,[value])
        pairs=replace(pairs,'ctl00$ScriptManager1',[panel+'|'+trigger])
        return replace(pairs,trigger,[''])

    def apply(self,frames):
        panels=[f for f in frames if f.kind=='updatePanel']
        hidden=[f for f in frames if f.kind=='hiddenField']
        if (len({f.id for f in panels})!=len(panels) or len({f.id for f in hidden})!=len(hidden)):
            raise OptionsError('duplicate_delta_state_fields')
        if not any(f.id=='__VIEWSTATE' for f in hidden): raise OptionsError('delta_form_tokens_missing')
        pairs=list(self.pairs);names=copy.deepcopy(self.panels)
        for panel in panels:
            values,current_names=controls(panel.content)
            removed=names.get(panel.id,set())|current_names
            pairs=[p for p in pairs if p[0] not in removed]+values
            names[panel.id]=current_names
        if any(f.id.startswith('__VIEWSTATE') for f in hidden):
            pairs=[p for p in pairs if not (p[0]=='__VIEWSTATEFIELDCOUNT' or
                p[0]=='__VIEWSTATE' or (p[0].startswith('__VIEWSTATE') and p[0][11:].isdigit()))]
        for entry in hidden: pairs=replace(pairs,entry.id,[entry.content])
        self.pairs,self.panels=pairs,names


def fetch_expression(state,pairs):
    args={'url':state.url,'restaurant_id':state.restaurant_id,'fields':pairs}
    return r'''(async args => {
      const target=new URL(args.url),match=location.pathname.match(/^\/(\d+)\/[^/]+\/[^/]+\.aspx$/i);
      if(location.origin!==target.origin || !match || match[1]!==args.restaurant_id)
        return {error:'source_changed'};
      const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),15000);
      try {
        const response=await fetch(target.href,{method:'POST',credentials:'same-origin',redirect:'error',
          signal:controller.signal,headers:{'Content-Type':'application/x-www-form-urlencoded; charset=UTF-8',
            'X-MicrosoftAjax':'Delta=true','X-Requested-With':'XMLHttpRequest'},body:new URLSearchParams(args.fields).toString()});
        return {status:response.status,response_url:response.url,content_type:response.headers.get('content-type'),
          retry_after:response.headers.get('retry-after'),body:await response.text()};
      } catch (_) {return {error:'browser_postback_failed'};}
      finally {clearTimeout(timer);}
    })(%s)''' % json.dumps(args,ensure_ascii=False)


class OptionsSession:
    def __init__(self,client,tab,source_url,output,*,pacing=None,fulfillment=None):
        require_capture_proxy(client.proxy,'BeyondMenu options capture')
        if client.route_verified is not True: raise OptionsError('browser_proxy_egress_unverified')
        if not isinstance(fulfillment,dict) or fulfillment.get('verified') is not True:
            raise FulfillmentError('Verified pickup/delivery context is required for BeyondMenu options')
        self.client,self.tab,self.source_url,self.output=client,tab,source_url,Path(output)
        self.fulfillment=fulfillment
        self.pacing=pacing if pacing is not None else Pacing({'options_request':OPTIONS_REQUEST_DELAY})
        context=client.evaluate(tab,guarded_expression(CONTEXT_JS,fulfillment))
        verify_context(context.get('fulfillment_before'),fulfillment)
        verify_context(context.get('fulfillment_after'),fulfillment)
        self.form=FormState(context,source_url)
        self._verify_form()
        self.receipts=read_requests(output)

    def _verify_form(self):
        values=dict(self.form.pairs);prefix='ctl00$cph$orderSettingsCtrl$'
        schedule=self.fulfillment['schedule']
        expected={'hvOrderTypeID':'1' if self.fulfillment['mode']=='pickup' else '2',
            'hvIsAsap':'True' if schedule['kind']=='asap' else 'False','hvIsIntentGoToCheckout':'False'}
        if schedule['kind']=='scheduled':expected.update(hvLaterDate=schedule['date'],hvLaterMinute=schedule['minute'])
        if any(values.get(prefix+key)!=value for key,value in expected.items()):
            raise FulfillmentError('Private option form state differs from verified fulfillment context')
        if self.fulfillment['mode']=='delivery':
            from beyondmenu_fulfillment import address_matches
            address={key:values.get(prefix+'addressCtrl$'+suffix) for key,suffix in
                [('street','tbStreetAddress'),('city','tbCity'),('state','ddState$dropDownList'),('zip','tbZipcode')]}
            if not address_matches(self.fulfillment['delivery_address']['parts'],address):
                raise FulfillmentError('Private option form address differs from the accepted delivery address')

    def _archive(self,label,content):
        return archive(self.output,'options',label,content,extension='.delta' if isinstance(content,str) else '.json')

    def _exchange(self,item_id,*,size=None):
        self._verify_form()
        self.pacing.pause('options_request')
        receipt={'item_id':item_id,'size_id':size['size_id'] if size else None,'captured_at':time.time(),
            'kind':'size' if size else 'item','status':'requesting','order_mode':self.fulfillment['mode'],
            'fulfillment_fingerprint':self.fulfillment['fingerprint']}
        self.receipts.append(receipt)
        log_path=Path(str(self.output)+'.option-requests.json')
        atomic_json(log_path,{'method':METHOD,'complete':False,'requests':self.receipts})
        try:
            response=self.client.evaluate(self.tab,guarded_expression(fetch_expression(self.form,self.form.request(item_id,size=size)),self.fulfillment),timeout=45)
        except BaseException as error:
            receipt.update(status='interrupted' if isinstance(error,KeyboardInterrupt) else 'transport_failed',error_type=type(error).__name__)
            atomic_json(log_path,{'method':METHOD,'complete':False,'requests':self.receipts})
            raise
        if isinstance(response,dict):
            receipt.update({k:response.get(k) for k in ('status','response_url','content_type','retry_after')})
            receipt['http_status']=receipt.pop('status');receipt['status']='received'
            receipt.update({k:response.get(k) for k in ('fulfillment_before','fulfillment_after')})
            if isinstance(response.get('body'),str):receipt['artifact']=self._archive(item_id+'-'+(receipt['size_id'] or 'initial'),response['body'])
        atomic_json(Path(str(self.output)+'.option-requests.json'),{'method':METHOD,'complete':False,'requests':self.receipts})
        try:
            # A failed response cannot establish fulfillment; preserve its
            # transport/rate-limit cause before interpreting page state.
            if isinstance(response,dict) and (response.get('error')=='browser_postback_failed' or
                    isinstance(response.get('status'),int) and response['status']!=200):
                raise BrowserRequestError(response.get('status'),artifact=receipt.get('artifact'),retry_after=response.get('retry_after'))
            verify_context(response.get('fulfillment_before') if isinstance(response,dict) else None,self.fulfillment)
            verify_context(response.get('fulfillment_after') if isinstance(response,dict) else None,self.fulfillment)
            if not isinstance(response,dict) or response.get('status')!=200 or not isinstance(response.get('body'),str):
                raise OptionsError('option_postback_failed')
            if restaurant_id(response.get('response_url'))!=restaurant_id(self.source_url):
                raise OptionsError('option_response_source_mismatch')
            frames=decode_delta(response['body'])
            parsed=parse_details(frames,item_id,size_id=size['size_id'] if size else None)
            self.form.apply(frames)
            self._verify_form()
        except (OptionsError,ValueError,FulfillmentError,BrowserRequestError) as error:
            if isinstance(error,(FulfillmentError,BrowserRequestError)):
                receipt.update(status='rejected',reason='fulfillment_context_changed' if isinstance(error,FulfillmentError) else 'browser_request_failed')
                atomic_json(Path(str(self.output)+'.option-requests.json'),{'method':METHOD,'complete':False,'requests':self.receipts})
                raise
            reason=str(error) if isinstance(error,OptionsError) else 'invalid_option_response_identity'
            receipt.update(status='rejected',reason=reason)
            atomic_json(Path(str(self.output)+'.option-requests.json'),{'method':METHOD,'complete':False,'requests':self.receipts})
            raise OptionsError(reason,artifact=receipt.get('artifact')) from error
        receipt.update(status='validated_state',returned_size_id=parsed['selected_size_id'])
        atomic_json(Path(str(self.output)+'.option-requests.json'),{'method':METHOD,'complete':False,'requests':self.receipts})
        return parsed

    def capture_item(self,item):
        item_id=stable_id(item.get('item_id'),'item')
        start=len(self.receipts)
        first=self._exchange(item_id);states={first['selected_size_id']:first}
        size_signature=lambda state:[(s['size_id'],s['name'],s['price_amount'],s['available']) for s in state['sizes']]
        for size in first['sizes']:
            if size['size_id'] not in states:
                state=self._exchange(item_id,size=size)
                if size_signature(state)!=size_signature(first): raise OptionsError('size_inventory_changed_between_requests')
                states[size['size_id']]=state
        return normalize_item(item,states,self.receipts[start:],self.fulfillment)


def normalize_item(item,states,receipts,fulfillment,*,captured_at=None):
    item_id=stable_id(item.get('item_id'),'item')
    first=next(iter(states.values()))
    signature=lambda state:[(s['size_id'],s['name'],s['price_amount'],s['available']) for s in state['sizes']]
    if set(states)!={s['size_id'] for s in first['sizes']} or any(signature(state)!=signature(first) for state in states.values()):
        raise OptionsError('size_inventory_changed_between_requests')
    if any(clean(state['api_item_name'])!=clean(item['name']) for state in states.values()):
        raise OptionsError('card_and_detail_item_names_disagree')
    prices=[Decimal(s['price_amount']) for s in first['sizes']]
    if item.get('price_amount') is not None:
        card=Decimal(item['price_amount'])
        if (item.get('price_is_starting') and card!=min(prices)) or (not item.get('price_is_starting') and card not in prices):
            raise OptionsError('card_and_option_size_prices_disagree')
    root_key='item:'+item_id+'/sizes'
    root={'group_key':root_key,'platform_group_id':'sizes:'+item_id,'group':'Size / variant',
        'kind':'sizes','required':True,'min_selections':1,'max_selections':1,'selection':'single_select',
        'price_basis':'absolute_item_price','selector_hidden':first['size_selector_hidden'],'options':[]}
    groups=[root]
    for size in first['sizes']:
        sid=size['size_id'];state=states[sid];children=[]
        for raw in state['option_groups']:
            key='item:'+item_id+'/size:'+sid+'/group:'+raw['platform_group_id']
            children.append(key)
            groups.append({**raw,'kind':'choices','group_key':key,'parent_group_key':root_key,
                'parent_option_id':sid,'size_id':sid,'price_basis':'additive_modifier_charge'})
        root['options'].append({k:v for k,v in size.items() if not k.startswith('_')})
        root['options'][-1].update(platform_option_id=sid,price_cents=int(Decimal(size['price_amount'])*100),
            child_group_keys=children,is_add_to_order_enabled=state['is_add_to_order_enabled'])
    result={'option_capture_status':'captured' if len(states)>1 or len(groups)>1 else 'confirmed_optionless',
        'option_capture_method':METHOD,'options_captured':True,'option_tree_complete':True,
        'option_scope':'returned_groups_for_all_listed_sizes','conditional_choices_explored':False,
        'default_size_id':first['selected_size_id'],'option_groups':groups,
        'size_count':len(states),'captured_at':time.time() if captured_at is None else captured_at,'option_artifacts':copy.deepcopy(receipts),
        'order_mode':fulfillment['mode'],'order_mode_verified':True,
        'fulfillment_fingerprint':fulfillment['fingerprint']}
    return result


def capture_options(client,tab,capture,source_url,output,*,item_ids=None,limit=0,pacing=None,fulfillment=None,
                    work=None,max_attempts=MAX_DETAIL_ATTEMPTS,retry_delay=(1.,2.),per_category=None,sample_seed=0,
                    restore_context=None,mean_per_category=None,target_fraction=None,max_per_category=None,
                    overlap_rate=0.0,max_age_hours=None,observation_factory=None):
    """Persist selection and each validated receipt; never resume private tokens."""
    if item_ids is not None and not set(item_ids)<={i.get('item_id') for i in capture['result']}:
        raise OptionsError('requested_item_id_not_in_inventory')
    if not isinstance(fulfillment,dict) or fulfillment.get('verified') is not True:
        raise FulfillmentError('Verified pickup/delivery context is required for BeyondMenu options')
    if work is None:
        with capture_lock(lock_path(output)):
            work=read_work(output,source_url,fulfillment['mode'])
            return capture_options(client,tab,capture,source_url,output,item_ids=item_ids,limit=limit,pacing=pacing,
                fulfillment=fulfillment,work=work,max_attempts=max_attempts,retry_delay=retry_delay,
                per_category=per_category,sample_seed=sample_seed,restore_context=restore_context,
                mean_per_category=mean_per_category,target_fraction=target_fraction,max_per_category=max_per_category,
                overlap_rate=overlap_rate,max_age_hours=max_age_hours,observation_factory=observation_factory)
    require_capture_proxy(client.proxy,'BeyondMenu options capture')
    if client.route_verified is not True:raise OptionsError('browser_proxy_egress_unverified')
    if type(limit) is not int or limit<0:raise ValueError('BeyondMenu detail limit must be nonnegative')
    if type(max_attempts) is not int or not 1<=max_attempts<=5:raise ValueError('Detail attempts must be 1–5')
    if per_category is not None and (type(per_category) is not int or per_category<1):raise ValueError('Invalid per-category sample count')
    if sum(v is not None for v in (per_category, mean_per_category, target_fraction))>1:raise ValueError('Choose a category count, mean, or fraction')
    from math import isfinite
    if mean_per_category is not None and (not isfinite(mean_per_category) or mean_per_category<=0):raise ValueError('Invalid category mean')
    if target_fraction is not None and (not isfinite(target_fraction) or not (0<target_fraction<=1.0)):raise ValueError('Invalid target fraction')
    if max_per_category is not None and (type(max_per_category) is not int or max_per_category<1):raise ValueError('Invalid max per category')
    if not isfinite(overlap_rate) or not (0.0<=overlap_rate<=1.0):raise ValueError('Invalid overlap rate')
    if max_age_hours is not None and (not isfinite(max_age_hours) or max_age_hours<=0):raise ValueError('Invalid detail freshness')
    fulfillment=dated_context(fulfillment)
    inventory={}
    for item in capture['result']:
        if item.get('item_id') in inventory and item_identity(inventory[item['item_id']])!=item_identity(item):
            raise OptionsError('conflicting_item_occurrences')
        inventory[item['item_id']]=item
    if not inventory:raise OptionsError('empty_detail_inventory')
    wanted=set(item_ids) if item_ids is not None else set(inventory)
    if not wanted<=set(inventory):raise OptionsError('requested_item_id_not_in_inventory')
    tasks={task_key(item,fulfillment):item for item in inventory.values()}
    results={}
    for key,item in tasks.items():
        entry=work['entries'].get(key)
        if entry:
            value=reusable(entry,item,fulfillment)
            if value is not None and max_age_hours is not None and not all(
                    0<=time.time()-stamp<=max_age_hours*3600 for stamp in (detail_time(value),value['captured_at'])):
                value=None;entry['reuse_rejected']='receipt_stale'
            if value is not None:results[key]=value
            elif entry['status']=='success':
                entry['status']='invalidated';entry['reuse_rejected']='receipt_missing_changed_or_invalid'
    def sample():
        eligible={key:item for key,item in tasks.items() if item['item_id'] in wanted}
        if per_category is None and mean_per_category is None and target_fraction is None:keys=list(eligible)
        else:
            categories={}
            for item in capture['result']:
                key=task_key(item,fulfillment)
                if key in eligible:categories.setdefault(item.get('section_id') or item.get('section',''),[]).append(key)
            keys,_=sample_categories(categories,results,count=per_category,mean=mean_per_category,
                fraction=target_fraction,max_per_section=max_per_category,rng=random.Random(sample_seed))
        keys=[key for key in keys if key not in results]
        return keys[:limit] if limit else keys
    previous=work['selection']
    plan=plan_batch(tasks,results,sample,selected_keys=previous.get('selected_keys',()),deferred_keys=previous.get('deferred_keys',()))
    if not plan['resumed']:
        if previous:work['batch_history'].append(copy.deepcopy(previous))
        work['selection']={'batch_id':uuid.uuid4().hex,'selected_keys':plan['selected_keys'],
            'deferred_keys':plan['deferred_keys'],'context_key':context_key(fulfillment),
            'created_at':time.time(),'sample_seed':sample_seed,'per_category':per_category,'mean_per_category':mean_per_category}
        if target_fraction is not None:work['selection']['target_fraction']=target_fraction
        if max_per_category is not None:work['selection']['max_per_category']=max_per_category
        if previous:work['batch_history'][-1]['deferred_keys']=plan['previous_deferred_keys']
    else:work['selection']['deferred_keys']=plan['deferred_keys']
    pending=plan['pending_keys'][:limit] if limit else plan['pending_keys']
    revisit_keys=[]
    if not plan['resumed'] and overlap_rate and overlap_rate>0 and pending and results:
        named_cats={}
        for item in capture['result']:
            key=task_key(item,fulfillment)
            if key in tasks:named_cats.setdefault(item.get('section') or item.get('section_id') or '',[]).append(key)
        revisit_keys=sample_overlap_keys(named_cats,results,len(pending),overlap_rate=overlap_rate,
            rng=random.Random((sample_seed or 0)^0x5A5A5A))
    revisit_set=set(revisit_keys)
    visit_order=list(pending)+[k for k in revisit_keys if k not in set(pending)]
    if revisit_keys:random.Random((sample_seed or 0)^0x3C3C3C).shuffle(visit_order)
    selected=[tasks[k]['item_id'] for k in plan['selected_keys'] if k in tasks]
    current=None
    run_id=uuid.uuid4().hex
    def publish(status,**extra):
        work['status']=status
        live=resume_batch(plan['selected_keys'],tasks,results,plan['deferred_keys'])
        work['progress']={**capture_progress(tasks,results),
                          **{k:v for k,v in live.items() if k!='pending_keys'},'batch_pending_keys':live['pending_keys'],
                          'run_pending_keys':[k for k in pending if k not in results],
                          'current_key':current,'requested_detail_limit':limit}
        save_work(output,work)
        atomic_json(Path(str(output)+'.options.json'),{'schema_version':2,'method':METHOD,'status':status,
            'order_mode':fulfillment['mode'],'context_key':context_key(fulfillment),
            'scope':'returned_groups_for_all_listed_sizes','requested_item_ids':selected,
            'captured_item_ids':[tasks[k]['item_id'] for k in results],
            'pending_item_ids':[item['item_id'] for k,item in tasks.items() if k not in results],
            'current_item_id':tasks[current]['item_id'] if current else None,
            'complete':len(results)==len(tasks),'items':{tasks[k]['item_id']:v for k,v in results.items()},**extra})
    publish('starting')
    holder=[None]
    def new_session():return OptionsSession(client,tab,source_url,output,pacing=pacing,fulfillment=fulfillment)
    def restore(diagnostic):
        # Read-only navigation refreshes the live form, never replays settings
        # input or resurrects ViewState/EventValidation from a checkpoint.
        from beyondmenu_discovery import discover_catalog
        client._post(f'/tabs/{tab}/navigate',{'url':source_url})
        if restore_context is not None:restore_context()
        fresh=discover_catalog(client,tab,source_url,output,fulfillment=fulfillment,
            on_observation=observation_factory('recovery') if observation_factory else None)
        comparable=lambda menu:([{k:i.get(k) for k in ('item_id','section_id','section','name','description','price','is_spicy','is_displayed')} for i in menu['result']],menu.get('sections'))
        if comparable(fresh)!=comparable(capture):raise OptionsError('inventory_changed_during_recovery')
        if fresh.get('observation'):
            from beyondmenu_observation_history import archive_capture
            for key in ('observation','raw_artifact','completion'):capture[key]=fresh[key]
            work['current_inventory']=archive_capture(output,{**fresh,'source_url':source_url,'fulfillment':fulfillment})
            save_work(output,work)
        holder[0]=new_session()
        return True
    try:
        for current in visit_order:
            item=tasks[current]
            is_revisit=current in revisit_set
            entry=work['entries'].setdefault(current,{'item':item_identity(item),'fulfillment':fulfillment,'status':'capturing','attempts':[]})
            prior_status=entry.get('status')
            if not is_revisit:
                entry['status']='capturing'
            history=copy.deepcopy(entry['attempts'])
            publish('capturing')
            def operation():
                if holder[0] is None:holder[0]=new_session()
                return holder[0].capture_item(item)
            def checkpoint(packet,attempts):
                entry['attempts']=history+[{**a,'run_id':run_id} for a in attempts]
                if 'value' in packet:
                    receipt=archive(output,'options',item['item_id']+'-normalized',packet['value'])
                    if entry.get('receipt') and entry['receipt']!=receipt:
                        entry.setdefault('prior_receipts',[]).append(entry['receipt'])
                    entry.update(status='success',receipt=receipt)
                    results[current]={**packet['value'],'option_receipt':receipt}
                elif is_revisit:
                    entry['status']=prior_status or 'success'
                else:entry['status']='failed'
                publish('capturing')
            execute(operation,checkpoint,phase='detail',max_attempts=max_attempts,
                    pacing=Pacing({'retry':retry_delay}),recover=restore)
    except BaseException as error:
        if current and work['entries'][current]['status']=='capturing':
            work['entries'][current]['status']='interrupted' if isinstance(error,KeyboardInterrupt) else 'failed'
        publish('interrupted' if isinstance(error,KeyboardInterrupt) else 'failed',error_type=type(error).__name__)
        raise
    current=None
    publish('complete' if len(results)==len(tasks) else 'partial')
    atomic_json(Path(str(output)+'.option-requests.json'),{'method':METHOD,'complete':len(results)==len(tasks),'requests':read_requests(output)})
    output_capture=copy.deepcopy(capture)
    for item in output_capture['result']:
        key=task_key(item,fulfillment)
        if key in results:item.update(copy.deepcopy(results[key]))
        else:item.update(options_captured=False,option_capture_status='pending')
    all_done=len(results)==len(tasks)
    output_capture.update(options_captured=bool(results),options_complete=all_done,
        options_capture_status='complete' if all_done else 'partial',options_capture_method=METHOD,
        options_scope='returned_groups_for_all_listed_sizes')
    output_capture['completion']['options_complete']=all_done
    return output_capture
