"""Select and verify Grubhub fulfillment through native browser input."""
import time
from pathlib import Path
from menu_browser_interactions import poll_until, close_dialog

ITEM_DIALOG_OPEN_JS = '!!document.querySelector(\'[data-testid="emi-container"]\')'
CONTROL_READY_TIMEOUT_S = 90
PICKUP_ONLY_SWITCH = '[data-testid="modal-backdrop"][role="dialog"] button:has-text("Switch to pickup")'


class PickupUnavailable(RuntimeError):
    """The restaurant explicitly offers delivery only."""


class OrderControlsTimeout(RuntimeError):
    """No actionable mode control appeared. Keep bounded page evidence for diagnosis."""
    def __init__(self, controls):
        state = controls.value
        self.diagnostics = {
            'polls': controls.attempts,
            'elapsed_s': round(controls.elapsed_s, 2),
            'document_state': state.get('document_state'),
            'restaurant_id': state.get('restaurant_id'),
            'restaurant_requests': state.get('restaurant_requests'),
            'last_request_mode': state.get('last_request_mode'),
            'menu_cards': state.get('menu_cards'),
            'category_tabs': state.get('category_tabs'),
            'dialog_visible': state.get('dialog_visible'),
        }
        super().__init__(f'Grubhub order controls did not load before the readiness timeout {self.diagnostics}')


ORDER_MODE_STATE_JS = r'''(() => {
 const inputs=[...document.querySelectorAll('input[name="orderMethod"]')];
 const requests=performance.getEntriesByType('resource').filter(e=>{try{const u=new URL(e.name);return u.hostname==='api-gtm.grubhub.com'&&/^\/restaurants\/\d+$/.test(u.pathname)&&u.searchParams.has('locationMode');}catch{return false;}});
 const last=requests.at(-1);
 const acknowledged=last?(new URL(last.name).searchParams.get('locationMode')||'').toUpperCase():null;
 const restaurantId=/(^|\.)grubhub\.com$/.test(location.hostname)
   ? location.pathname.match(/^\/restaurant\/[^/]+\/(\d+)(?:\/|$)/)?.[1] || null : null;
 const sameRestaurant=!!restaurantId && !!last && new URL(last.name).pathname==='/restaurants/'+restaurantId;
 const rangeButton=document.querySelector('[data-testid="out-of-delivery-switch-pickup"]');
 const dialogs=[...document.querySelectorAll('[data-testid="modal-backdrop"],[role="dialog"]')]
   .filter(n=>n.getClientRects().length);
 const deliveryOnly=dialogs.some(n=>/^This location is delivery[- ]only\b/i.test(n.innerText.trim()));
 const pickupPrompt=dialogs.find(n=>/^This location is pickup[- ]only\b/i.test(n.innerText.trim()));
 const switches=pickupPrompt?.matches('[data-testid="modal-backdrop"][role="dialog"]')
   ? [...pickupPrompt.querySelectorAll('button')].filter(e=>e.innerText.trim()==='Switch to pickup' &&
       !e.disabled && e.getClientRects().length) : [];
 const singleHeader=document.querySelector('[data-testid="single-order-method-available-header"]');
 const singleHeaderText=singleHeader?.getClientRects().length ? singleHeader.innerText.trim() : '';
 const pickupHeader=/^Pickup only\b/i.test(singleHeaderText);
 const deliveryHeader=/^Delivery only\b/i.test(singleHeaderText);
 const outOfRange=!!rangeButton&&(()=>{
   const r=rangeButton.getBoundingClientRect();
   if(!r.width||!r.height)return false;
   const hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
   return !!hit&&(hit===rangeButton||rangeButton.contains(hit));
 })();
 // A timeout can mean a loading shell, an unexpected destination, or a rendered
 // menu without the expected controls. Never log raw page text or request URLs.
 const diagnostics = {
   document_state:document.readyState,
   restaurant_id:restaurantId,
   restaurant_requests:requests.length,
   menu_cards:document.querySelectorAll('article.restaurant-menu-item').length,
   category_tabs:document.querySelectorAll('li[role="tab"]').length,
   dialog_visible:dialogs.length>0
 };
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
 return {...diagnostics,selected:inputs.find(e=>e.checked)?.value||null,last_request_mode:acknowledged,
   offered:inputs.map(e=>e.value),actionable,
   pickup_prompt:!!pickupPrompt,pickup_switch:switches.length===1,pickup_header:pickupHeader,
   delivery_header:deliveryHeader,
   request_matches_restaurant:sameRestaurant,
   out_of_range:outOfRange, delivery_only:deliveryOnly,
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
    switched_after=None
    radio_ready_at=None

    def verified_pickup_only(state):
        # AlTayeb renders the pickup-only header even before the delivery
        # request is replaced. Require acknowledgement from this restaurant.
        return (mode=='pickup' and state.get('pickup_header') and not state.get('offered')
                and not state.get('pickup_prompt') and not state.get('dialog_visible')
                and state.get('request_matches_restaurant') and state.get('last_request_mode')=='PICKUP'
                and (switched_after is None or state.get('restaurant_requests', 0)>switched_after))

    def verified_delivery_only(state):
        # Grubhub also renders single-order-method-available-header="Delivery only"
        # without an interactive modal (e.g. Oyaki Sushi). Require restaurant-matched
        # DELIVERY acknowledgement when inferring from the header alone.
        return bool(state.get('delivery_only')) or (
            bool(state.get('delivery_header')) and not state.get('offered')
            and not state.get('pickup_prompt') and not state.get('pickup_header')
            and bool(state.get('request_matches_restaurant'))
            and state.get('last_request_mode')=='DELIVERY'
        )

    def read_state():
        state=client.evaluate(tab,ORDER_MODE_STATE_JS)
        if not isinstance(state,dict):raise RuntimeError('Cannot inspect Grubhub order mode')
        if mode=='pickup' and verified_delivery_only(state):
            raise PickupUnavailable('Grubhub pickup unavailable: this location is delivery-only')
        return state

    # The splash page can be fully loaded long before the restaurant request.
    # Keep that read-only wait separate from the shorter transition budget.
    controls=poll_until(read_state, ready=lambda state: bool(
        state.get('offered') or state.get('out_of_range') or state.get('blocked') or verified_delivery_only(state)
        or state.get('pickup_switch') or verified_pickup_only(state)),
        timeout_s=CONTROL_READY_TIMEOUT_S, poll_s=1)
    if not controls.ready:
        raise OrderControlsTimeout(controls)

    def inspect():
        nonlocal clicked, range_clicked, selected_at, settled_at, switched_after
        nonlocal radio_ready_at
        if client.dismiss_modal(tab):
            settled_at=radio_ready_at=None
        state=read_state()
        radio_ready = (not clicked and not state.get('blocked') and not state.get('pickup_prompt')
                       and state.get('selected') != wanted and wanted in state.get('offered', [])
                       and wanted in state.get('actionable', []))
        if not radio_ready:
            radio_ready_at=None
        if state.get('pickup_prompt'):
            if mode!='pickup':
                raise RuntimeError('Grubhub location is pickup-only, refusing a delivery capture')
            if state.get('pickup_switch') and switched_after is None:
                switched_after=state.get('restaurant_requests', 0)
                client.click(tab, PICKUP_ONLY_SWITCH)
            selected_at=None;settled_at=None
            return state, False
        if state.get('out_of_range'):
            if mode!='pickup':
                raise RuntimeError('Grubhub delivery is outside the selected address range; refusing to capture pickup as delivery')
            if not range_clicked:
                client.click(tab,'[data-testid="out-of-delivery-switch-pickup"]')
                range_clicked=True
            selected_at=None;settled_at=None
            return state, False
        now=time.monotonic()
        verified_single = verified_pickup_only(state) or (
            mode=='delivery' and verified_delivery_only(state) and not state.get('dialog_visible')
        )
        if state.get('selected')==wanted or verified_single:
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
        if verified_pickup_only(state):
            mode_evidence='pickup_only_header_and_request'
        elif mode=='delivery' and verified_delivery_only(state):
            mode_evidence='delivery_only_header_and_request'
        else:
            mode_evidence='native_radio'
        return {'selected_mode':mode,'ui_verified':True,'last_restaurant_request_mode':state.get('last_request_mode'),
                'mode_evidence':mode_evidence}
    if state.get('out_of_range'):
        raise RuntimeError('Grubhub out-of-range popup did not close after switching to pickup')
    raise RuntimeError(f"Grubhub order mode did not settle to {mode} "
                       f"(selected={state.get('selected')}, offered={state.get('offered')}, "
                       f"actionable={state.get('actionable')}, pickup_header={state.get('pickup_header')}, "
                       f"delivery_header={state.get('delivery_header')}, "
                       f"last_request_mode={state.get('last_request_mode')}, "
                       f"blocked={state.get('blocked')}, clicked={clicked})")


def close_owned_item(client,tab):
    """Close an owned item even if a delayed scheduling overlay consumed Escape."""
    close_dialog(client, tab, lambda: client.evaluate(tab, ITEM_DIALOG_OPEN_JS),
                 before_press=lambda: client.dismiss_modal(tab))
