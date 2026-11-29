"""Verified browser-session GETs and shared static-inventory discovery."""
import json
import hashlib
import time
from pathlib import Path
from urllib.parse import quote,urlsplit

from menu_browser_interactions import poll_until
from menu_capture_storage import atomic_write
from menu_virtualized_discovery import Observation,discover_static
from scrape_network_policy import require_capture_proxy
from skytab_browser_interactions import STATE_JS
from skytab_data import SkyTabError,parse_catalog,validate_rendered,verify_context

PUBLIC='https://oloapi.shift4payments.com/api/v2/public/'
STORE='https://apps-api.shift4payments.com/online-ordering/mars/api/v2/stores/'
MENU_JS=r'''(() => {
 const state=__STATE__,last={};
 for(const entry of performance.getEntriesByType('resource')){
  const u=new URL(entry.name),m=u.pathname.match(/^\/api\/v2\/public\/([^/]+)\/menu\/([^/]+)\/(categories|items)$/);
  if(u.origin==='https://oloapi.shift4payments.com'&&m&&m[1]===location.pathname.split('/')[1])
    last[m[3]]={id:decodeURIComponent(m[2]),query:u.search};
 }
 state.active_menu_id=last.categories?.id===last.items?.id?last.items?.id??null:null;
 state.unsupported_menu_query=!!(last.categories?.query||last.items?.query);
 return state;
})()'''.replace('__STATE__',STATE_JS)
DISPLAY_JS=r'''(() => {
 const header=document.querySelector('[data-testid="menu-header"]'),legacy=document.querySelector('h1.location');
 const directText=e=>[...(e?.childNodes||[])].filter(n=>n.nodeType===Node.TEXT_NODE).map(n=>n.textContent).join(' ').trim();
 if(!header&&legacy)return {template:'legacy',restaurant_name:directText(legacy),
  address:(legacy.querySelector('.sub.header')?.textContent||'').split('|')[0].trim(),
  categories:[...document.querySelectorAll('section[role="tabpanel"] h2.department-header')].map(e=>({section_id:e.id,section:e.textContent.trim()})),
  cards:[...document.querySelectorAll('section[role="tabpanel"] article.menu-item')].map(e=>{
   const section=e.closest('section'),title=e.querySelector('h4'),a=e.closest('a');
   return {section_id:section?.querySelector('h2.department-header')?.id||null,
    item_id:a?new URL(a.href,location.href).pathname.split('/')[2]:null,name:directText(title),
    description:title?.querySelector('p.sub.header')?.textContent.trim()||'',
    price:e.querySelector('.price')?.textContent.trim().replaceAll(',','')||null};
  })};
 return {template:header?'modern':'unknown',restaurant_name:header?.querySelector('p')?.textContent.trim()||'',
  address:(document.querySelector('[data-testid="location-address"]')?.textContent||'').split('|')[0].trim(),
  categories:[...document.querySelectorAll('section[id^="category-"]')].map(e=>({section_id:e.id.slice(9),section:e.querySelector('h2')?.textContent.trim()||''})),
  cards:[...document.querySelectorAll('[data-testid="menu-item"]')].map(e=>{
   const prices=e.innerText.match(/\$[\d,]+\.\d{2}/g)||[];
   return {section_id:e.closest('section[id^="category-"]')?.id.slice(9)||null,name:e.querySelector('h3')?.textContent.trim()||'',price:prices.length===1?prices[0].replaceAll(',',''):null};
  })};
})()'''
SNAPSHOT_JS='(() => ({context:'+MENU_JS+',...'+DISPLAY_JS+'}))()'


def artifact(output,label,value):
    output=Path(output)
    directory=output.parent/(output.stem+'-raw')/'skytab'
    def write(label,content,extension):
        checksum=hashlib.sha256(content).hexdigest();path=directory/(label+'-'+checksum+extension)
        if path.exists():
            prior=path.read_bytes()
            if prior==content:return {'path':str(path.resolve()),'sha256':checksum}
            atomic_write(path.with_name(path.name+'.damaged-'+hashlib.sha256(prior).hexdigest()),prior)
        return atomic_write(path,content)
    if label in ('store','categories','items') and isinstance(value,dict) and isinstance(value.get('body'),str):
        body=write('catalog-body',value['body'].encode(),'.txt')
        value={k:v for k,v in value.items() if k!='body'}
        value.update(storage_format='skytab-response-body-v1',body_artifact=body)
    return write(label,(json.dumps(value,indent=2,ensure_ascii=False,allow_nan=False)+'\n').encode(),'.json')


def decode_response(document,url,ident,menu_id,expected_context=None,expected_timezone=None):
    if not isinstance(document,dict) or document.get('status')!=200 or document.get('url')!=url:
        raise SkyTabError('invalid_saved_api_response')
    protocol=document.get('context_version',1)
    if type(protocol) is not int or protocol not in (1,2):raise SkyTabError('unsupported_context_protocol')
    before=verify_context(document.get('context_before'),ident,menu_id,expected_context)
    verify_context(document.get('context_after'),ident,menu_id,before)
    zones=[document[k].get('timezone') for k in ('context_before','context_after')]
    if (zones[0]!=zones[1] or any(z is not None and expected_timezone is not None and z!=expected_timezone for z in zones)
            or document.get('context_version')==2 and any(not isinstance(z,str) or not z for z in zones)):
        raise SkyTabError('pickup_timezone_changed')
    if 'application/json' not in str(document.get('content_type','')).lower():raise SkyTabError('non_json_api_response')
    try:
        return json.loads(document['body'],parse_constant=lambda _:(_ for _ in ()).throw(ValueError()))
    except (ValueError,KeyError,TypeError):raise SkyTabError('invalid_api_json') from None


class RequestError(RuntimeError):
    def __init__(self,status=None,*,reference=None,retry_after=None):
        super().__init__('SkyTab browser API request failed')
        self.status,self.reference=status,reference
        self.retry_after=retry_after if isinstance(retry_after,str) and len(retry_after)<=128 else None


class SkyTabAPI:
    def __init__(self,client,tab,ident,output,*,pacing,expected_context=None,timezone_id=None):
        require_capture_proxy(client.proxy,'SkyTab capture')
        if client.route_verified is not True:raise SkyTabError('browser_proxy_egress_unverified')
        self.client,self.tab,self.ident,self.output,self.pacing=client,tab,ident,Path(output),pacing
        self.requests=[];self.menu_id=None;self.request=self.get
        self.bound_context=expected_context
        self.timezone=timezone_id

    def context(self):return self.client.evaluate(self.tab,MENU_JS)

    def get(self,label,url):
        if self.menu_id is None:raise SkyTabError('active_menu_unverified')
        allowed=(STORE+self.ident, PUBLIC+self.ident+'/menu/'+quote(self.menu_id,safe='')+'/categories',
                 PUBLIC+self.ident+'/menu/'+quote(self.menu_id,safe='')+'/items')
        prefix=PUBLIC+self.ident+'/menu/item/'
        parts=urlsplit(url)
        if url not in allowed and not (url.startswith(prefix) and parts.path.count('/')==7 and not parts.query and not parts.fragment):
            raise SkyTabError('request_url_not_allowed')
        state=self.context()
        signature=verify_context(state,self.ident,self.menu_id,self.bound_context)
        if self.timezone is not None and state.get('timezone')!=self.timezone:raise SkyTabError('pickup_timezone_changed')
        if self.bound_context is None:self.bound_context=signature
        self.pacing.pause('request')
        expression=r'''(async args => {
         const read=()=>__CONTEXT__,before=read();
         const scheduleOK=args.signature.schedule_kind==='asap'?before.committed_time?.startsWith('ASAP'):
           before.committed_time===args.ui_time&&before.timezone===args.signature.timezone&&before.local_date===args.ui_date;
         if(!['https://online.skytab.com','https://olo.shift4.com'].includes(location.origin) || before.active_menu_id!==args.menu || before.unsupported_menu_query || before.dialog_open || before.storefront_status ||
           before.committed_modes?.length!==1 || before.committed_modes[0]!=='Takeout' ||
           !scheduleOK || before.timezone!==args.timezone || location.pathname.split('/')[1]!==args.store || location.pathname.includes('/order-settings'))
           return {error:'context_unverified',context_before:before};
         const abort=new AbortController(),timer=setTimeout(()=>abort.abort(),15000);
         try{
          const r=await fetch(args.url,{method:'GET',cache:'no-store',credentials:'same-origin',redirect:'error',signal:abort.signal});
          return {url:r.url,status:r.status,content_type:r.headers.get('content-type'),retry_after:r.headers.get('retry-after'),
            body:await r.text(),context_before:before,context_after:read()};
         }catch(_){return {error:'browser_get_failed',context_before:before,context_after:read()}}
         finally{clearTimeout(timer)}
        })(__ARGS__)'''.replace('__CONTEXT__',MENU_JS).replace('__ARGS__',json.dumps({'url':url,'store':self.ident,'menu':self.menu_id,
            'signature':signature,'timezone':self.timezone or state.get('timezone'),'ui_time':state.get('committed_time'),'ui_date':state.get('local_date')}))
        document=self.client.evaluate(self.tab,expression,timeout=45)
        if not isinstance(document,dict):raise SkyTabError('invalid_browser_response')
        document.update(requested_url=url,captured_at=time.time(),context_version=2)
        reference=artifact(self.output,label,document)
        self.requests.append({'kind':label,'artifact':reference,'status':document.get('status')})
        if document.get('error')=='context_unverified':raise SkyTabError('pickup_context_unverified',reference=reference)
        if document.get('error')=='browser_get_failed' or isinstance(document.get('status'),int) and document['status']!=200:
            raise RequestError(document.get('status'),reference=reference,retry_after=document.get('retry_after'))
        try:return decode_response(document,url,self.ident,self.menu_id,self.bound_context,self.timezone),reference
        except SkyTabError as error:
            error.reference=reference
            raise

    def catalog(self,*,on_observation=None):
        state={'catalog':None,'menu_id':self.menu_id,'observed_context':None,'sources':{'snapshots':[]},'progress':{},'recorded':False}
        def record(complete):
            if on_observation is None or state['recorded']:return None
            state['recorded']=True
            return on_observation(state['catalog'],state['sources'],state['observed_context'],state['progress'],
                complete,state['menu_id'],self.bound_context)
        try:return self._catalog(state,record)
        except BaseException as error:
            state['progress']={**state['progress'],'stop_reason':'interrupted' if isinstance(error,KeyboardInterrupt)
                else state['progress'].get('stop_reason') or 'discovery_failed'}
            record(False)
            raise

    def _catalog(self,evidence,record):
        def ready():
            state=self.context()
            evidence['observed_context']=state
            if evidence['menu_id'] is None:evidence['menu_id']=state.get('active_menu_id')
            signature=verify_context(state,self.ident,expected=self.bound_context)
            if self.bound_context is None:self.bound_context=signature
            if state.get('unsupported_menu_query'):raise SkyTabError('unsupported_menu_request_query')
            return state
        result=poll_until(ready,ready=lambda s:bool(s.get('active_menu_id')))
        if not result.ready:raise SkyTabError('unsupported_catalog_routes')
        menu_id=result.value['active_menu_id']
        if self.menu_id is not None and menu_id!=self.menu_id:raise SkyTabError('active_menu_changed')
        self.menu_id=menu_id
        evidence['menu_id']=menu_id
        base=PUBLIC+self.ident+'/menu/'+quote(menu_id,safe='')
        store,store_ref=self.request('store',STORE+self.ident)
        evidence['sources']['store']=store_ref
        cats,cats_ref=self.request('categories',base+'/categories')
        evidence['sources']['categories']=cats_ref
        items,items_ref=self.request('items',base+'/items')
        evidence['sources']['items']=items_ref
        try:catalog=parse_catalog(store,cats,items,self.ident,menu_id)
        except SkyTabError as error:
            error.reference=artifact(self.output,'rejected-catalog',{'store':store_ref,'categories':cats_ref,'items':items_ref})
            raise
        evidence['catalog']=catalog
        snapshots=evidence['sources']['snapshots']
        def read():
            snapshot=self.client.evaluate(self.tab,SNAPSHOT_JS)
            snapshots.append(artifact(self.output,'inventory-dom',snapshot))
            evidence['observed_context']=snapshot.get('context')
            verify_context(snapshot.get('context'),self.ident,menu_id,self.bound_context)
            try:validate_rendered(catalog,snapshot,self.ident,menu_id)
            except SkyTabError as error:
                return Observation([],{'ready':False,'reason':str(error)})
            return Observation(catalog['result'],{'ready':True,'menu_id':menu_id,'sections':catalog['sections']})
        def progress(items,value):evidence['progress']=value
        discovery=discover_static(read,lambda i:(i['section_id'],i['item_id']),ready=lambda o:o.info['ready'],settle=lambda:time.sleep(.25),on_progress=progress)
        if discovery.error is not None:raise discovery.error
        proof={'schema_version':1,'store_id':self.ident,'menu_id':menu_id,'store':store_ref,'categories':cats_ref,'items':items_ref,
               'snapshots':snapshots,'traversal':discovery.progress,'fulfillment_context':self.bound_context}
        if discovery.progress['stop_reason']=='inventory_stable':
            pointer=record(True)
            if pointer is not None:proof.update(observation=pointer,observation_system=True)
        proof_ref=artifact(self.output,'inventory-proof',proof)
        if discovery.progress['stop_reason']!='inventory_stable':raise SkyTabError('inventory_not_stable',reference=proof_ref)
        return catalog,proof_ref

    def options(self,item):
        return self.request('item-'+item['item_id'],PUBLIC+self.ident+'/menu/item/'+quote(item['item_id'],safe=''))
