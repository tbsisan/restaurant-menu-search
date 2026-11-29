"""Native SkyTab/Shift4 pickup preparation for modern and legacy storefronts."""
from urllib.parse import urlsplit
import requests

from menu_browser_interactions import InteractionError,poll_until
from skytab_data import SkyTabError,context_signature,ui_schedule,instant


class StorefrontError(SkyTabError):
    def __init__(self,reason,state):
        super().__init__(reason)
        self.state=state


DIALOG='[role="dialog"][aria-labelledby="order-settings-modal-title"]'
LEGACY_DIALOG='[role="dialog"][aria-labelledby="order-type-modal-title"]'
STATE_JS=r'''(() => {
 const visible=e=>{if(!e)return false;const r=e.getBoundingClientRect();return r.width>0&&r.height>0&&getComputedStyle(e).visibility!=='hidden'};
 const clean=s=>(s||'').replace(/\s+/g,' ').trim();
 const legacy=!!document.querySelector('h1.location,[aria-labelledby="order-type-modal-title"]');
 const selector=legacy?'__LEGACY__':'__DIALOG__';
 const dialog=[...document.querySelectorAll(selector)].find(visible);
 const cart=legacy?document.querySelector('.order-settings'):[...document.querySelectorAll('[data-testid^="cart-sidebar-"]')].find(visible);
 const lines=(cart?.innerText||'').split('\n').map(clean).filter(Boolean);
 const mode=legacy?clean(cart?.querySelector('.order-time a')?.textContent):null;
 const modes=legacy?(['Takeout','Delivery'].includes(mode)?[mode]:[]):lines.filter(s=>['Takeout','Delivery'].includes(s));
 const time=legacy?clean(cart?.querySelector('.order-type a')?.textContent):lines[lines.findIndex(s=>['Takeout','Delivery'].includes(s))+1]||null;
 const takeout=legacy?[...(dialog?.querySelectorAll('button.order-button')||[])].find(e=>clean(e.textContent)==='Takeout'):dialog?.querySelector('button[aria-label="Takeout"]');
 const control=label=>dialog?.querySelector('[role="radio"][aria-label^="'+label+'"],input[aria-label^="'+label+'"]');
 const selected=e=>!!e&&(e.checked===true||e.getAttribute('aria-checked')==='true');
 const asap=control('ASAP'),later=control('Later');
 const date=dialog?.querySelector('select[aria-label="Date"]'),slot=dialog?.querySelector('select[aria-label="Time"]');
 const option=e=>e?.selectedOptions?.length===1&&!e.disabled&&!e.selectedOptions[0].disabled?{value:e.value,label:clean(e.selectedOptions[0].textContent)}:null;
 const start=[...(dialog?.querySelectorAll('button')||[])].filter(e=>visible(e)&&/^(START ORDER|UPDATE ORDER)$/i.test(clean(e.textContent)));
 const unavailable=!![...document.querySelectorAll('.store-closure-message h4,p')].find(e=>visible(e)&&
  /^(Ordering has been temporarily disabled\. We apologize for the inconvenience|We apologize for the inconvenience, at this time online ordering is not available)$/.test(clean(e.textContent)));
 const gateway=document.querySelector('main[aria-labelledby="v2-not-enabled-title"] a');
 const now=new Date();
 return {url:location.href,template:legacy?'legacy':gateway?'gateway':'modern',gateway_url:gateway?.href||null,
  timezone:Intl.DateTimeFormat().resolvedOptions().timeZone,observed_at:now.toISOString(),
  local_date:[now.getFullYear(),String(now.getMonth()+1).padStart(2,'0'),String(now.getDate()).padStart(2,'0')].join('-'),
  storefront_status:unavailable?'ordering_unavailable':null,
  dialog_open:!!dialog,takeout_available:visible(takeout)&&!takeout.disabled&&takeout.getAttribute('aria-disabled')!=='true',
  selected_takeout:legacy?!!takeout?.classList.contains('selected'):takeout?.getAttribute('aria-pressed')==='true',
  asap_available:!!asap&&!asap.disabled&&asap.getAttribute('aria-disabled')!=='true'&&visible(legacy?asap.parentElement:asap),
  asap_selected:selected(asap),later_selected:selected(later),selected_date:option(date),selected_slot:option(slot),
  start_ready:start.length===1&&!start[0].disabled&&start[0].getAttribute('aria-disabled')!=='true',
  commit_text:start.length===1?clean(start[0].textContent).toUpperCase():null,
  committed_modes:modes,committed_time:time,cart_visible:visible(cart),
  edit_ready:visible(cart)&&(legacy?!!cart.querySelector('a[aria-label^="Change order time:"]'):
    [...cart.querySelectorAll('button[aria-label="Edit order settings"]')].filter(visible).length===1)};
})()'''.replace('__DIALOG__',DIALOG).replace('__LEGACY__',LEGACY_DIALOG)


def prepare_pickup(client,tab,store_id,*,timezone_id='America/Detroit'):
    """Choose Takeout and ASAP when offered, else verify the selected future slot.

    Native actions happen once each; polling retries reads only. A gateway link
    may be followed once. The committed cart must match the observed draft ISO
    slot, absolute date/time and browser timezone before any capture requests.
    """
    if not isinstance(store_id,str) or not store_id:raise ValueError('SkyTab store ID is required')
    actions=[]
    def read():
        state=client.evaluate(tab,STATE_JS)
        parts=urlsplit(state.get('url','')) if isinstance(state,dict) else None
        if (parts is None or parts.scheme!='https' or parts.hostname not in ('online.skytab.com','olo.shift4.com') or
                parts.path.strip('/').split('/')[0]!=store_id):
            raise InteractionError('SkyTab restaurant changed while preparing pickup')
        if state.get('storefront_status')=='ordering_unavailable':raise StorefrontError('source_ordering_unavailable',state)
        if state.get('storefront_status')=='legacy_unsupported':raise StorefrontError('unsupported_legacy_storefront',state)
        # Old observations remain replayable, but new live state always supplies
        # the explicit timezone. Never override a contradictory browser context.
        if state.get('timezone') is not None and state['timezone']!=timezone_id:raise SkyTabError('pickup_timezone_changed')
        return state
    def committed(s):
        if not s or s.get('gateway_url'):return False
        try:context_signature(s,store_id);return True
        except SkyTabError:return False
    def readiness_read():
        try:return read()
        except requests.HTTPError as error:
            if error.response is not None and error.response.status_code==502:return None
            raise
    dialog_ready=lambda s:s['dialog_open'] and s['takeout_available']
    ready=lambda s:s is not None and (s.get('gateway_url') or dialog_ready(s) or committed(s))
    result=poll_until(readiness_read,ready=ready);state=result.value
    if state and state.get('gateway_url'):
        expected='https://online.skytab.com/'+store_id
        if state['gateway_url']!=expected:raise StorefrontError('unsupported_storefront_gateway',state)
        client.click(tab,'main[aria-labelledby="v2-not-enabled-title"] a[href="'+expected+'"]')
        actions.append('follow_legacy_gateway')
        result=poll_until(readiness_read,ready=lambda s:s is not None and not s.get('gateway_url') and (dialog_ready(s) or committed(s)))
        state=result.value
        if not result.ready:raise InteractionError('SkyTab legacy gateway did not reach ordering settings')
    if not result.ready:
        if state is None or state['dialog_open'] or not state.get('edit_ready'):
            raise InteractionError('SkyTab order context did not become ready')
        selector='.order-settings a[aria-label^="Change order time:"]' if state.get('template')=='legacy' else '[data-testid^="cart-sidebar-"]:visible button[aria-label="Edit order settings"]'
        client.click(tab,selector);actions.append('open_order_settings')
        result=poll_until(read,ready=lambda s:s['dialog_open'])
        if not result.ready:raise InteractionError('SkyTab order-settings editor did not open')
        state=result.value
    draft=None
    if state['dialog_open']:
        legacy=state.get('template')=='legacy';dialog=LEGACY_DIALOG if legacy else DIALOG
        if not state['takeout_available']:raise InteractionError('SkyTab Takeout control is unavailable')
        if not state['selected_takeout']:
            client.click(tab,dialog+(' button.order-button:text-is("Takeout")' if legacy else ' button[aria-label="Takeout"]'))
            actions.append('select_takeout')
            result=poll_until(read,ready=lambda s:s['dialog_open'] and s['selected_takeout'])
            if not result.ready:raise InteractionError('SkyTab Takeout selection was not confirmed')
            state=result.value
        timing_ready=lambda s:s.get('asap_selected') or s.get('asap_available') or (s.get('later_selected') and s.get('selected_date') and s.get('selected_slot'))
        if not timing_ready(state) or not state['start_ready']:
            result=poll_until(read,ready=lambda s:s['dialog_open'] and s['selected_takeout'] and timing_ready(s) and s['start_ready'])
            if not result.ready:raise InteractionError('SkyTab pickup timing controls did not become ready')
            state=result.value
        if state.get('asap_available') and not state['asap_selected']:
            client.click(tab,dialog+(' .checkbox:has(input[aria-label^="ASAP"]) label' if legacy else ' [role="radio"][aria-label^="ASAP"]'))
            actions.append('select_asap')
            result=poll_until(read,ready=lambda s:s['dialog_open'] and s['asap_selected'])
            if not result.ready:raise InteractionError('SkyTab ASAP selection was not confirmed')
            state=result.value
        if state['asap_selected']:draft={'store_id':store_id,'order_mode':'pickup','schedule_kind':'asap'}
        else:
            date,slot=state.get('selected_date'),state.get('selected_slot')
            if not state.get('later_selected') or not date or not slot:raise InteractionError('SkyTab scheduling requires a valid native date/time slot')
            schedule=ui_schedule(date['label']+' at '+slot['label'],state)
            if schedule.get('scheduled_for')!=instant(slot['value']).isoformat():raise SkyTabError('native_pickup_slot_mismatch')
            draft={'store_id':store_id,'order_mode':'pickup',**schedule}
        if not state['start_ready']:raise InteractionError('SkyTab Start Order control is unavailable')
        label=state['commit_text']
        if label not in ('START ORDER','UPDATE ORDER'):raise InteractionError('Unknown SkyTab order-settings submit control')
        client.click(tab,dialog+' button:has-text("'+label+'")');actions.append('start_order' if label=='START ORDER' else 'update_order')
        result=poll_until(read,ready=committed)
        if not result.ready:raise InteractionError('SkyTab order settings did not commit verified pickup')
        state=result.value
    if not committed(state):raise InteractionError('SkyTab has no verified committed pickup UI context')
    signature=context_signature(state,store_id)
    if draft is not None and signature!=draft:raise SkyTabError('committed_pickup_slot_changed')
    return {'mode':'pickup','ui_verified':True,'method':'skytab-native-order-settings-and-visible-cart',
            'store_id':store_id,'schedule_label':state['committed_time'],'signature':signature,
            'schedule_kind':signature['schedule_kind'],'scheduled_for':signature.get('scheduled_for'),
            'timezone':state.get('timezone',timezone_id),'actions':actions,'state':state,'draft_signature':draft,
            'catalog_context_verified':False}
