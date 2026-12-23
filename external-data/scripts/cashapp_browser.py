"""Provider-specific read-only state and native fulfillment controls."""
import json
import re
from urllib.parse import urlsplit
from cashapp_contract import CashAppError, canonical_url
from menu_browser_interactions import poll_until, dismiss_blockers, owned_dialog, close_dialog

STATE = r'''(()=>{
 const visible=e=>!!e&&e.getBoundingClientRect().height>0&&getComputedStyle(e).visibility!=='hidden';
 let profile=null;for(const s of document.scripts){const m=/var\s+profile\s*=\s*(\{[^;]+\})\s*;/.exec(s.textContent);if(m){try{const p=JSON.parse(m[1]);profile={cashtag:p.cashtag,brand_token:p.brand_token,brand_name:p.brand_name};}catch(_){}break;}}
 const dialogs=[...document.querySelectorAll('[role="dialog"],dialog[open]')].filter(visible);
 const bar=document.querySelector('[data-testid="profile-bottom-action-bar-fulfillment"]');
 return {url:location.href,observed_at:new Date().toISOString(),title:document.title,profile,
  language:document.documentElement.lang,browser_language:navigator.language,
  browser_timezone:Intl.DateTimeFormat().resolvedOptions().timeZone,
  text:document.body.innerText.slice(0,25000),bar:bar?.innerText||'',bar_label:bar?.getAttribute('aria-label'),
  dialogs:dialogs.map(d=>({text:d.innerText.slice(0,8000),controls:[...d.querySelectorAll('button,input,[role="radio"],[role="tab"]')].filter(visible).map(e=>({tag:e.tagName,type:e.type,name:e.name,text:e.innerText,label:e.getAttribute('aria-label'),selected:e.getAttribute('aria-selected'),pressed:e.getAttribute('aria-pressed'),checked:e.checked??e.getAttribute('aria-checked'),value:e.value,testid:e.getAttribute('data-testid')}))})),
  cards:document.querySelectorAll('article:has(h3),[data-testid^="item-tile-container-"],div[role="button"][data-item-modal-trigger-for]').length,
  empty_menu_declared:/\bNo order items available\b/i.test(document.body.innerText),
  challenge:/verify you are human|access denied|checking your browser/i.test(document.title+' '+document.body.innerText.slice(0,1000))};
})()'''


def selection_from_state(settings, after):
    controls = [c for d in settings.get('dialogs', []) for c in d['controls']]
    def selected(c): return c.get('checked') in (True, 'true') or c.get('selected') == 'true' or c.get('pressed') == 'true'
    def label(c): return (c.get('text') or c.get('label') or '').strip().lower()
    pickup = any(selected(c) and label(c) == 'pickup' for c in controls)
    asap = any(selected(c) and label(c) in ('asap','as soon as possible') for c in controls)
    bar = after.get('bar','') + ' ' + (after.get('bar_label') or '')
    pickup_basis='native_pressed_control' if pickup else None
    if not pickup and settings.get('confirmation',{}).get('dialog_closed') is True and not any(label(c) in ('pickup','delivery') for c in controls) and re.search(r'\bpickup\b',bar,re.I):
        pickup=True;pickup_basis='confirmed_native_single_mode'
    basis='explicit_asap_control' if asap else None
    # Newer pickers show one schedule row reading "Prepared now / Pickup in N minutes /
    # Schedule" instead of an ASAP radio. Confirming it keeps the current ASAP choice.
    if not asap and pickup and settings.get('confirmation',{}).get('dialog_closed') is True and any(
            c.get('testid')=='fulfillment-picker-schedule-row' and re.match(r'prepared now\s+pickup in \d+ minutes?\b',label(c)) for c in controls
            ) and re.search(r'pickup in \d+ minutes?',bar,re.I):
        asap=True;basis='confirmed_native_prepared_now'
    # Scheduling-disabled storefronts have no time picker. A confirmed native
    # pickup with a current relative ETA is only an ASAP candidate; source open
    # hours and equal ASAP/within-hours wait must still corroborate it.
    if not asap and pickup and settings.get('confirmation',{}).get('dialog_closed') is True and re.search(r'pickup in \d+ minutes?',bar,re.I):
        asap=True;basis='confirmed_native_relative_eta'
    closed='closed' in bar.lower()
    if after.get('language') and not after['language'].lower().startswith('en'):
        closed=None  # Unimplemented translated fulfillment controls stay unknown.
    return {'pickup_selected':pickup,'pickup_basis':pickup_basis,'asap_selected':asap,'settings_open':bool(after['dialogs']),
        'closed':closed,'bar':after.get('bar'),'observed_at':after['observed_at'],
        'location_token':next((c.get('value') for c in controls if c.get('name')=='fulfillment-picker-location' and selected(c)),None),
        'asap_basis':basis,'confirmation':settings.get('confirmation'),'settings':settings,'after':after}


class CashAppBrowser:
    def __init__(self, client, tab, pacing):
        self.client, self.tab, self.pacing = client, tab, pacing

    def state(self):
        value = self.client.evaluate(self.tab, STATE)
        if not isinstance(value, dict): raise CashAppError('invalid_browser_state')
        if value.get('challenge'): raise CashAppError('browser_challenge')
        return value

    def ready(self):
        def blocker():
            return self.client.evaluate(self.tab, '''(()=>{const e=document.querySelector('#onetrust-reject-all-handler');
              return e&&e.getBoundingClientRect().height>0?{kind:'cookie_preferences',selector:'#onetrust-reject-all-handler'}:null})()''')
        dismiss_blockers(self.client,self.tab,blocker,max_actions=1,
            before_click=lambda _:self.pacing.pause('request'))
        value = poll_until(self.state, ready=lambda s: bool(s.get('profile') and (s.get('cards') or s.get('empty_menu_declared'))),
            timeout_s=15, poll_s=.5, max_attempts=31)
        if not value.ready: raise CashAppError('storefront_not_ready')
        return value.value

    def get(self, url):
        self.pacing.pause('request')
        value = self.client.evaluate(self.tab, r'''(async url=>{const started_at=new Date().toISOString();
          const r=await fetch(url,{credentials:'omit',headers:{Accept:'application/json'},signal:AbortSignal.timeout(30000)});
          const body=await r.text();return {requested_url:url,url:r.url,status:r.status,
           content_type:r.headers.get('content-type'),body,started_at,finished_at:new Date().toISOString(),
           method:'GET',credentials_mode:'omit',explicit_header_names:['Accept']};})(''' + json.dumps(url) + ')', timeout=40)
        if not isinstance(value, dict): raise CashAppError('invalid_source_packet')
        return value

    def pickup(self, save, expected_location=None):
        """Inspect only the owned settings dialog; no cart or checkout actions."""
        before = self.state(); save('native-before-settings', before)
        if before.get('dialogs'): raise CashAppError('unowned_dialog_present')
        dialog_state = None
        selector = '[data-testid="profile-bottom-action-bar-fulfillment"]'
        def opened(): return bool(self.state()['dialogs'])
        def open_dialog():
            self.pacing.pause('request'); self.client.click(self.tab, selector)
            if not poll_until(opened, timeout_s=5, poll_s=.25).ready: raise CashAppError('fulfillment_dialog_not_opened')
        with owned_dialog(is_open=opened, open_dialog=open_dialog,
                cleanup=lambda: close_dialog(self.client, self.tab, opened)):
            dialog_state = self.state(); save('native-settings', dialog_state)
            controls=[c for d in dialog_state['dialogs'] for c in d['controls']]
            pickup=[c for c in controls if c.get('text','').strip()=='Pickup' and c.get('tag')=='BUTTON']
            if len(pickup)>1 or not pickup and any(c.get('text','').strip()=='Delivery' for c in controls):raise CashAppError('unsupported_fulfillment_controls')
            if pickup and pickup[0].get('pressed')!='true':
                self.pacing.pause('request');self.client.click(self.tab,'[role="dialog"] [aria-label="Fulfillment method"] button:has-text("Pickup")')
                selected=poll_until(self.state,ready=lambda s:any(c.get('text','').strip()=='Pickup' and c.get('pressed')=='true' for d in s['dialogs'] for c in d['controls']),timeout_s=5,poll_s=.25)
                if not selected.ready:raise CashAppError('pickup_selection_not_accepted')
                dialog_state=selected.value
            if expected_location:
                controls=[c for d in dialog_state['dialogs'] for c in d['controls']]
                locations=[c for c in controls if c.get('name')=='fulfillment-picker-location' and c.get('checked') is True]
                if len(locations)!=1 or locations[0].get('value')!=expected_location:raise CashAppError('native_location_mismatch')
            # Confirm is a native fulfillment update, never a cart action.
            self.pacing.pause('request');self.client.click(self.tab,'[data-testid="fulfillment-picker-confirm"]')
            confirmed=poll_until(self.state,ready=lambda s:not s['dialogs'],timeout_s=10,poll_s=.5,max_attempts=21)
            if not confirmed.ready:raise CashAppError('pickup_confirmation_unverified')
            dialog_state['confirmation']={'selector':'[data-testid="fulfillment-picker-confirm"]',
                'observed_at':confirmed.value['observed_at'],'dialog_closed':True}
            save('native-confirmed-settings',dialog_state)
        after = self.state(); save('native-after-settings', after)
        return selection_from_state(dialog_state,after)
