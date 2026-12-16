"""Select and verify Grubhub fulfillment through native browser input."""
import time
from pathlib import Path
from menu_browser_interactions import poll_until, close_dialog

ITEM_DIALOG_OPEN_JS = '!!document.querySelector(\'[data-testid="emi-container"]\')'


ORDER_MODE_STATE_JS = r'''(() => {
 const inputs=[...document.querySelectorAll('input[name="orderMethod"]')];
 const requests=performance.getEntriesByType('resource').filter(e=>{try{const u=new URL(e.name);return u.hostname==='api-gtm.grubhub.com'&&/^\/restaurants\/\d+$/.test(u.pathname)&&u.searchParams.has('locationMode');}catch{return false;}});
 const last=requests.at(-1);
 const acknowledged=last?(new URL(last.name).searchParams.get('locationMode')||'').toUpperCase():null;
 const rangeButton=document.querySelector('[data-testid="out-of-delivery-switch-pickup"]');
 const dialogs=[...document.querySelectorAll('[data-testid="modal-backdrop"],[role="dialog"]')]
   .filter(n=>n.getClientRects().length);
 const outOfRange=!!rangeButton&&(()=>{
   const r=rangeButton.getBoundingClientRect();
   if(!r.width||!r.height)return false;
   const hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
   return !!hit&&(hit===rangeButton||rangeButton.contains(hit));
 })();
 // Grubhub mounts the radios behind the scheduling dialog before its
 // close control becomes actionable. Test the actual label we would click.
 const actionable=inputs.filter(input=>{
   if(input.disabled)return false;
   const labels=document.querySelectorAll('[data-testid="order-method-radio-option-'+CSS.escape(input.value)+'"]');
   if(labels.length!==1)return false;
   const label=labels[0], r=label.getBoundingClientRect();
   if(!r.width||!r.height||label.getAttribute('aria-disabled')==='true')return false;
   const hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
   return !!hit && label.contains(hit);
 }).map(input=>input.value);
 return {selected:inputs.find(e=>e.checked)?.value||null,last_request_mode:acknowledged,
   offered:inputs.map(e=>e.value),actionable,
   out_of_range:outOfRange,
   blocked:outOfRange||dialogs.length>0||!!document.querySelector('[data-testid="close-cart-edit-modal"]')&&(()=>{
     const e=document.querySelector('[data-testid="close-cart-edit-modal"]'),r=e.getBoundingClientRect();
     const hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
     return !!hit&&(hit===e||e.contains(hit));
   })()};
})()'''


def output_directory(base,mode):
    """Retain delivery's legacy location; isolate pickup artifacts and queues."""
    if mode not in (None,'delivery','pickup'):
        raise ValueError('Unsupported Grubhub order mode')
    return Path(base)/'pickup' if mode=='pickup' else Path(base)


def select_order_mode(client,tab,mode):
    if mode not in ('delivery','pickup'):raise ValueError('Unsupported Grubhub order mode')
    wanted=mode.upper();clicked=False;range_clicked=False;selected_at=None;settled_at=None
    radio_ready_at=None
    def inspect():
        nonlocal clicked, range_clicked, selected_at, settled_at
        nonlocal radio_ready_at
        if client.dismiss_modal(tab):
            settled_at=radio_ready_at=None
        state=client.evaluate(tab,ORDER_MODE_STATE_JS)
        if not isinstance(state,dict):raise RuntimeError('Cannot inspect Grubhub order mode')
        radio_ready = (not clicked and not state.get('blocked')
                       and state.get('selected') != wanted and wanted in state.get('offered', [])
                       and wanted in state.get('actionable', []))
        if not radio_ready:
            radio_ready_at=None
        if state.get('out_of_range'):
            if mode!='pickup':
                raise RuntimeError('Grubhub delivery is outside the selected address range; refusing to capture pickup as delivery')
            if not range_clicked:
                client.click(tab,'[data-testid="out-of-delivery-switch-pickup"]')
                range_clicked=True
            selected_at=None;settled_at=None
            return state, False
        now=time.monotonic()
        if state.get('selected')==wanted:
            if selected_at is None:selected_at=now
            if state.get('blocked'):
                settled_at=None
            else:
                if settled_at is None:settled_at=now
                # The closed-store scheduler can appear after the mode radio
                # changes. Wait for that delayed transition and a settled page.
                if now-selected_at>=2.5 and now-settled_at>=1.0:
                    return state, True
        else:
            selected_at=None;settled_at=None
            # Use the same clear interval as the post-selection check. A
            # native click waiting behind an overlay cannot dismiss it.
            if radio_ready and radio_ready_at is None:
                radio_ready_at=now
            elif radio_ready and now-radio_ready_at>=1.0:
                client.click(tab,'[data-testid="order-method-radio-option-'+wanted+'"]')
                clicked=True
        return state, False
    result = poll_until(inspect, ready=lambda value: value[1], timeout_s=16, poll_s=.25, max_attempts=64)
    state, verified = result.value
    if verified:
        client._grubhub_order_mode=mode
        client._grubhub_api_templates={}
        client._grubhub_request_since=client.evaluate(tab,'performance.now()')
        return {'selected_mode':mode,'ui_verified':True,'last_restaurant_request_mode':state.get('last_request_mode')}
    if state.get('out_of_range'):
        raise RuntimeError('Grubhub out-of-range popup did not close after switching to pickup')
    raise RuntimeError(f"Grubhub order mode did not settle to {mode} "
                       f"(selected={state.get('selected')}, actionable={state.get('actionable')}, "
                       f"blocked={state.get('blocked')}, clicked={clicked})")


def close_owned_item(client,tab):
    """Close an owned item even if a delayed scheduling overlay consumed Escape."""
    close_dialog(client, tab, lambda: client.evaluate(tab, ITEM_DIALOG_OPEN_JS),
                 before_press=lambda: client.dismiss_modal(tab))
