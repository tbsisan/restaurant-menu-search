"""Official REST browser adapter; native controls and read-only structured GETs."""
import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo
import requests
from urllib.parse import urlencode

from appfront_contract import AppFrontError, origin, instant
from menu_browser_interactions import poll_until, dismiss_blockers


class AppFrontRequestError(AppFrontError):
    def __init__(self,status,reference):
        self.status=status;self.reference=reference
        super().__init__('source_request_failed')

STATE = r'''(() => { /* APPFRONT_NATIVE_V1 */
 const visible=e=>e.getBoundingClientRect().height>0&&getComputedStyle(e).visibility!=='hidden';
 const text=document.body.innerText, q=new URL(location.href).searchParams;
 const times=[...document.querySelectorAll('[role="button"][aria-haspopup="listbox"],[role="combobox"]')].filter(visible);
 const cards=[...document.querySelectorAll('[role="button"][aria-label]')].filter(e=>e.closest('section')||e.className.includes('CategoryItem')).map((e,index)=>({occurrence_id:'dom:'+index,
   sectionId:e.closest('[id]')?.id||null,name:e.getAttribute('aria-label'),text:e.innerText}));
 return {url:location.href,observed_at:new Date().toISOString(),branch_id:q.get('branchId'),
   selected_mode:document.querySelector('[class*="ServingOption"]')?.innerText.trim()||null,
   text:text.slice(0,18000),pickup_date:text.match(/Pickup Date:\s*([A-Z][a-z]{2} \d{1,2}, \d{4})/)?.[1]||null,
   times:times.map(e=>({text:e.innerText,value:e.parentElement.querySelector('input')?.value||null})),
   options:[...document.querySelectorAll('[role="option"]')].filter(visible).map(e=>({text:e.innerText,value:e.getAttribute('data-value'),disabled:e.getAttribute('aria-disabled')==='true'})),
   cards,proven_appfront:[...document.querySelectorAll('meta')].some(e=>(e.content||'').includes('.appfront.app'))||!!document.querySelector('a[href*="appfront.ai"]'),
   scripts:[...document.scripts].map(e=>e.src).filter(Boolean),
   challenge:/verify you are human|checking your browser|access denied|proxy server is refusing/i.test(document.title+' '+text.slice(0,1500))};
})()'''


def native_observation(state, identity, schedule):
    selected = (state.get('selected_mode') or '').lower()
    times = state.get('times') or []
    time = times[-1] if times else {}
    accepted = bool(selected == 'pickup' and state.get('branch_id') == identity['branch_id']
                    and identity['name'] in state.get('text','') and identity['address'] in state.get('text','')
                    and time.get('value') and time.get('text') and 'Please Select' not in time['text'])
    current_now=bool(re.match(r'^Now(?:\s*\(|$)',time.get('value')or'',re.I))
    native_asap='asap' in time.get('text','').lower() or 'as soon as possible' in time.get('text','').lower() or current_now
    if native_asap:
        try:selected_date=datetime.strptime(state.get('pickup_date')or'','%b %d, %Y').date()
        except ValueError:selected_date=None
        if selected_date!=instant(state['observed_at']).astimezone(ZoneInfo(identity['timezone'])).date():accepted=False
    kind = 'asap' if native_asap else 'scheduled' if accepted else 'preview'
    if schedule.get('kind') == 'asap' and kind != 'asap': accepted = False
    accepted_for=None
    if schedule.get('kind')=='scheduled':
        target=instant(schedule['requested_for']).astimezone(ZoneInfo(identity['timezone']))
        label=target.strftime('%I:%M %p').lower()
        try:date=datetime.strptime(state.get('pickup_date')or'','%b %d, %Y').date()
        except ValueError:date=None
        accepted=bool(accepted and date==target.date() and (time.get('value')or'').lower()==label)
        if accepted:accepted_for=target.isoformat()
    return {'observed_at': state['observed_at'], 'branch_id': state.get('branch_id'), 'selected_mode': selected,
            'accepted': accepted, 'accepted_time': time.get('text'), 'accepted_value': time.get('value'),
            'schedule_kind': kind, 'accepted_for':accepted_for,'raw_state': state}


class AppFrontBrowser:
    def __init__(self, client, tab, save, pacing, *, source_url):
        self.client,self.tab,self.save,self.pacing=client,tab,save,pacing
        self.source_url=source_url; self.actions=[]

    def state(self):
        value=self.client.evaluate(self.tab,STATE)
        if value.get('challenge'): raise AppFrontError('browser_access_blocked')
        return value

    def wait(self):
        result=poll_until(self.state,ready=lambda s:bool(s.get('cards')) or bool(s.get('times')),timeout_s=20,poll_s=.5,max_attempts=41)
        if not result.ready: raise AppFrontError('native_menu_not_ready')
        return result.value

    def click(self, selector):
        self.save('native-before-click',{'selector':selector,'state':self.state()})
        try:self.client.click(self.tab,selector)
        except requests.HTTPError as error:
            status=error.response.status_code if error.response is not None else None
            if status in (400,409,422,502,504):
                self.save('native-input-failed',{'selector':selector,'status':status})
                raise AppFrontError('native_interaction_unverified')from error
            raise
        self.actions.append({'kind':'native_click','selector':selector})

    def prepare(self, identity, *, requested='asap'):
        self.wait()
        # Recognized consent only. Unknown blockers remain an explicit failure.
        def probe():
            buttons=self.client.evaluate(self.tab,'''[...document.querySelectorAll('button')].filter(e=>e.getBoundingClientRect().height>0).map(e=>e.innerText.trim())''')
            if 'Accept all cookies' in buttons:return {'kind':'cookie_consent','selector':'button:has-text("Accept all cookies")'}
            return None
        dismiss_blockers(self.client,self.tab,probe,max_actions=1)
        state=self.state()
        if not state.get('proven_appfront'):raise AppFrontError('unproven_appfront_storefront')
        if (state.get('selected_mode')or'').lower()!='pickup':
            raise AppFrontError('native_pickup_not_selected')
        if identity['name'] not in state.get('text','') or identity['address'] not in state.get('text',''):
            raise AppFrontError('native_branch_identity_mismatch')
        requested_schedule={'kind':'asap'}
        if requested not in (None,'asap'):
            target=instant(requested).astimezone(ZoneInfo(identity['timezone']))
            try:selected_date=datetime.strptime(state.get('pickup_date')or'','%b %d, %Y').date()
            except ValueError:selected_date=None
            if target.date()!=selected_date or target<=instant(state['observed_at']):raise AppFrontError('unsupported_requested_schedule')
            requested_schedule={'kind':'scheduled','requested_for':target.isoformat()}
        if state.get('times') and not native_observation(state,identity,requested_schedule)['accepted']:
            self.click('[role="button"][aria-haspopup="listbox"]:visible')
            opened=self.state();self.save('schedule-options',opened)
            if requested_schedule['kind']=='scheduled':
                label=target.strftime('%I:%M %p').lower()
                choices=[o for o in opened.get('options',[])if not o['disabled']and(o['value']or'').lower()==label]
            else:
                choices=[o for o in opened.get('options',[]) if not o['disabled'] and ('asap'in o['text'].lower() or 'as soon as possible'in o['text'].lower())]
            if len(choices)==1:
                self.click('[role="option"][data-value='+json.dumps(choices[0]['value'])+']')
            else:self.client.press(self.tab,'Escape')
        state=self.state();observation=native_observation(state,identity,requested_schedule)
        schedule=requested_schedule if observation['accepted'] and observation['schedule_kind']==requested_schedule['kind'] else {'kind':'preview'}
        return schedule,observation

    def get(self, url, identity, schedule):
        self.pacing.pause('request');state=self.state()
        before=native_observation(state,identity,schedule) if identity else state
        packet=self.client.evaluate(self.tab,'''(async()=>{const url='''+json.dumps(url)+''';const started_at=new Date().toISOString();
          const r=await fetch(url,{credentials:'omit'});const body=await r.text();return {method:'GET',credentials_mode:'omit',requested_url:url,
          response_url:r.url,status:r.status,content_type:r.headers.get('content-type'),started_at,finished_at:new Date().toISOString(),body};})()''')
        packet['native_before']=before;state=self.state()
        packet['native_after']=native_observation(state,identity,schedule) if identity else state
        if packet.get('status')!=200:
            reference=self.save('source-request-failure',packet)
            raise AppFrontRequestError(packet.get('status'),reference)
        return packet

    def url(self, identity, item_id=None):
        return origin(self.source_url)+'/page-data/order/'+('items/'+item_id+'/' if item_id else '')+'page-data.json?'+urlencode({
            'branchId':identity['branch_id'],'branchName':identity['name'],'servingOptionType':'pickup'})
