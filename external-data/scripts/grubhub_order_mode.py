"""Select and verify Grubhub fulfillment through native browser input."""
import time
from pathlib import Path
import requests
from menu_browser_interactions import poll_until, close_dialog, click_with_timeout

ITEM_DIALOG_OPEN_JS = '!!document.querySelector(\'[data-testid="emi-container"]\')'
CONTROL_READY_TIMEOUT_S = 90
PICKUP_ONLY_SWITCH = '[data-testid="modal-backdrop"][role="dialog"] button:has-text("Switch to pickup")'
SCHEDULE_APPLY_SELECTOR = '[data-testid="apply-when-for"]'
SCHEDULE_BUTTON_SELECTOR = '[data-testid="schedule-order-button"]'
SETTINGS_WHENFOR_SELECTOR = '[data-testid="whenfor-launcher"]'
SETTINGS_UPDATE_SELECTOR = '[data-testid="update-cart-edit-modal"]'
CLOSE_MODAL_SELECTOR = '[data-testid="close-cart-edit-modal"]'
SETTINGS_TOGGLE_SELECTORS = {
    'PICKUP': '[data-testid="togglePickup"]',
    'DELIVERY': '[data-testid="toggleDelivery"]',
}


class PickupUnavailable(RuntimeError):
    """The restaurant explicitly offers delivery only."""


class MenuUnavailable(RuntimeError):
    """An empty, branch-matched menu with an explicit storefront refusal."""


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
 // At pickup-only stores the heading changes to Closed after the switch.
 // Only the visible fulfillment subtext still identifies which mode it is.
 const subtext=singleHeader?.querySelector('[data-testid="order-method-subtext"]');
 const nextPickupHeader=/^Closed\b/i.test(singleHeaderText) && !!subtext?.getClientRects().length &&
   getComputedStyle(subtext).visibility==='visible' && /^Next pickup at\s+\d/i.test(subtext.innerText.trim());
 const deliveryHeader=/^Delivery only\b/i.test(singleHeaderText);
 const outOfRange=!!rangeButton&&(()=>{
   const r=rangeButton.getBoundingClientRect();
   if(!r.width||!r.height)return false;
   const hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
   return !!hit&&(hit===rangeButton||rangeButton.contains(hit));
 })();
 const hitTestable=el=>{
   if(!el||el.disabled||el.getAttribute('aria-disabled')==='true')return false;
   const r=el.getBoundingClientRect();
   if(!r.width||!r.height)return false;
   const hit=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
   return !!hit&&(hit===el||el.contains(hit));
 };
 const applyBtn=document.querySelector('[data-testid="apply-when-for"]');
 const scheduleApplyVisible=hitTestable(applyBtn);
 const applyRect=scheduleApplyVisible?applyBtn.getBoundingClientRect():null;
 const scheduleApplyText=scheduleApplyVisible?(applyBtn.innerText||'').replace(/\s+/g,' ').trim().slice(0,40).toLowerCase():null;
 const scheduleBtn=document.querySelector('[data-testid="schedule-order-button"]');
 const scheduleBtnVisible=hitTestable(scheduleBtn);
 const whenforLauncher=document.querySelector('[data-testid="whenfor-launcher"]');
 const settingsWhenforVisible=hitTestable(whenforLauncher);
 const updateModalBtn=document.querySelector('[data-testid="update-cart-edit-modal"]');
 const settingsUpdateVisible=hitTestable(updateModalBtn);
 const toggleMap={PICKUP:document.querySelector('[data-testid="togglePickup"]'),DELIVERY:document.querySelector('[data-testid="toggleDelivery"]')};
 const settingsToggles=Object.entries(toggleMap).filter(([,el])=>hitTestable(el)).map(([k])=>k);
 const settingsSelected=Object.entries(toggleMap).find(([,el])=>el&&(
   el.getAttribute('aria-pressed')==='true'||el.getAttribute('aria-checked')==='true'||
   el.classList.contains('active')||!!el.querySelector('input:checked')
 ))?.[0]||null;
 const orderModeClosed=inputs.filter(input=>{
   const lbl=document.querySelector('[data-testid="order-method-radio-option-'+CSS.escape(input.value)+'"]');
   return !!lbl && /\bclosed\b/i.test((lbl.innerText||'').trim());
 }).map(input=>input.value);
 const orderSettings=document.querySelector('[data-testid="restaurant-order-settings"]');
 const orderSettingsClosed=!!orderSettings&&!!orderSettings.getClientRects().length&&/^closed\b/i.test((orderSettings.innerText||'').trim());
 const menuUnavailableBanner=[...document.querySelectorAll('h1,h2,h3,h4,h5,h6,p,span,div')]
   .some(el=>!el.closest('article,[role="dialog"],[data-testid="modal-backdrop"]') && el.children.length===0 &&
     el.getClientRects().length && getComputedStyle(el).visibility==='visible' &&
     /^this menu isn['’]t available right now[.!]?$/i.test((el.textContent||'').trim()));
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
   next_pickup_header:nextPickupHeader, document_origin_ms:performance.timeOrigin,
   delivery_header:deliveryHeader,
   request_matches_restaurant:sameRestaurant,
   out_of_range:outOfRange, delivery_only:deliveryOnly,
   order_mode_closed:orderModeClosed, menu_unavailable_banner:menuUnavailableBanner,
   order_settings_closed:orderSettingsClosed,
   schedule_apply_visible:scheduleApplyVisible, schedule_apply_text:scheduleApplyText,
   schedule_apply_rect:applyRect?[Math.round(applyRect.x),Math.round(applyRect.y),Math.round(applyRect.width),Math.round(applyRect.height)]:null,
   schedule_button_visible:scheduleBtnVisible,
   settings_whenfor_visible:settingsWhenforVisible, settings_update_visible:settingsUpdateVisible,
   settings_toggles:settingsToggles, settings_selected:settingsSelected,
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


def select_order_mode(client,tab,mode,*,allow_closed_preorder=False,expected_restaurant_id=None):
    if mode not in ('delivery','pickup'):raise ValueError('Unsupported Grubhub order mode')
    wanted=mode.upper();opposite='DELIVERY' if wanted=='PICKUP' else 'PICKUP'
    clicked=False;range_clicked=False;selected_at=None;settled_at=None
    switched_after=None
    next_pickup_ack=None
    radio_ready_at=None
    preorder_applied=False
    preorder_opened=False
    preorder_requests_before=None
    apply_rect_prev=None
    settings_toggle_clicked=False
    settings_whenfor_clicked=False
    settings_update_clicked=False
    wrong_mode_schedule_closed=False

    def check_empty_menu(state):
        # Give a closed restaurant its usual opportunity to load a preorder
        # menu first. Missing radios or a Closed label alone are inconclusive.
        if (expected_restaurant_id and state.get('restaurant_id') == expected_restaurant_id
                and state.get('document_state') == 'complete' and state.get('menu_cards') == 0
                and state.get('menu_unavailable_banner') and not state.get('dialog_visible')
                and not state.get('out_of_range') and state.get('request_matches_restaurant')
                and state.get('last_request_mode') == wanted):
            raise MenuUnavailable("Grubhub menu unavailable: this menu isn't available right now")

    def verified_pickup_only(state):
        # AlTayeb renders the pickup-only header even before the delivery
        # request is replaced. Require acknowledgement from this restaurant.
        return (mode=='pickup' and state.get('pickup_header') and not state.get('offered')
                and not state.get('pickup_prompt') and not state.get('dialog_visible')
                and state.get('request_matches_restaurant') and state.get('last_request_mode')=='PICKUP'
                and (switched_after is None or state.get('restaurant_requests', 0)>switched_after))

    def verified_next_pickup(state):
        return (mode == 'pickup' and state.get('next_pickup_header')
                and not state.get('offered') and not state.get('pickup_prompt')
                and not state.get('dialog_visible') and not state.get('blocked')
                and not state.get('delivery_header') and not state.get('out_of_range')
                and next_pickup_ack is not None)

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

    def verified_closed_no_preorder(state):
        # Closed stores not taking preorders hide the order-method radios and
        # show "Closed" in restaurant-order-settings while still rendering the
        # menu. Accept only when restaurant-matched API mode matches wanted.
        return bool(
            allow_closed_preorder
            and state.get('order_settings_closed')
            and not state.get('next_pickup_header')
            and (switched_after is None or state.get('restaurant_requests', 0) > switched_after)
            and (not expected_restaurant_id or state.get('restaurant_id') == str(expected_restaurant_id))
            and not state.get('offered')
            and not state.get('pickup_prompt')
            and not state.get('dialog_visible')
            and not state.get('blocked')
            and state.get('request_matches_restaurant')
            and state.get('last_request_mode') == wanted
            and state.get('menu_cards')
        )

    def is_closed_for_wanted(state):
        return bool(
            wanted in (state.get('order_mode_closed') or [])
            or state.get('menu_unavailable_banner')
            or (state.get('schedule_apply_visible') and not state.get('menu_cards') and not state.get('category_tabs'))
        )

    def apply_matches_wanted(state):
        text=(state.get('schedule_apply_text') or '').strip().lower()
        opp_l=opposite.lower()
        if opp_l in text and mode not in text:
            return False
        if mode in text:
            return True
        if text in ('', 'save', 'apply', 'schedule', 'confirm', 'continue', 'done'):
            return (state.get('selected')==wanted
                    or state.get('settings_selected')==wanted
                    or (mode=='pickup' and bool(state.get('pickup_header'))))
        return False

    def read_state():
        nonlocal next_pickup_ack
        state=client.evaluate(tab,ORDER_MODE_STATE_JS)
        if not isinstance(state,dict):raise RuntimeError('Cannot inspect Grubhub order mode')
        if mode=='pickup' and verified_delivery_only(state):
            raise PickupUnavailable('Grubhub pickup unavailable: this location is delivery-only')
        # Grubhub can clear resource timing entries while its two scheduler
        # screens close. Retain a witnessed pickup request only for this
        # continuous next-pickup header, restaurant and document.
        if mode == 'pickup':
            store = state.get('restaurant_id')
            document = (store, state.get('document_origin_ms'))
            if (not state.get('next_pickup_header') or not store or not document[1]
                    or (expected_restaurant_id and store != str(expected_restaurant_id))
                    or (state.get('pickup_prompt') and switched_after is None)
                    or state.get('offered') or state.get('delivery_header')):
                next_pickup_ack = None
            elif state.get('restaurant_requests') or state.get('last_request_mode'):
                fresh = switched_after is None or state.get('restaurant_requests', 0) > switched_after
                matched = state.get('request_matches_restaurant') and state.get('last_request_mode') == 'PICKUP'
                next_pickup_ack = document if fresh and matched else None
            elif next_pickup_ack != document or state.get('restaurant_requests') != 0:
                next_pickup_ack = None
        return state

    # The splash page can be fully loaded long before the restaurant request.
    # Keep that read-only wait separate from the shorter transition budget.
    controls=poll_until(read_state, ready=lambda state: bool(
        state.get('offered') or state.get('out_of_range') or state.get('blocked') or verified_delivery_only(state)
        or state.get('pickup_switch') or verified_pickup_only(state) or verified_next_pickup(state)
        or verified_closed_no_preorder(state)
        or (allow_closed_preorder and (state.get('schedule_apply_visible') or state.get('schedule_button_visible')))),
        timeout_s=CONTROL_READY_TIMEOUT_S, poll_s=1)
    if not controls.ready:
        check_empty_menu(controls.value)
        raise OrderControlsTimeout(controls)

    def safe_modal_click(selector):
        """Native clicks on animating scheduler modals can return HTTP 409/504 if the target moves or is covered."""
        try:
            click_with_timeout(client, tab, selector, timeout_ms=6000)
            return True
        except requests.HTTPError as exc:
            if exc.response is not None and exc.response.status_code in (409, 504):
                return False
            raise

    def inspect():
        nonlocal clicked, range_clicked, selected_at, settled_at, switched_after
        nonlocal radio_ready_at, preorder_applied, preorder_opened, preorder_requests_before
        nonlocal apply_rect_prev, settings_toggle_clicked, settings_whenfor_clicked
        nonlocal settings_update_clicked, wrong_mode_schedule_closed
        # When closed-store preorder is allowed, inspect before blindly closing
        # "Schedule my order" so we can apply the next open slot in the requested mode.
        if allow_closed_preorder:
            pre_state=read_state()
            if (not pre_state.get('pickup_prompt') and not pre_state.get('out_of_range')
                    and is_closed_for_wanted(pre_state)):
                if pre_state.get('schedule_apply_visible') and not preorder_applied:
                    if apply_matches_wanted(pre_state):
                        rect=pre_state.get('schedule_apply_rect')
                        if rect is None or rect==apply_rect_prev:
                            preorder_requests_before=pre_state.get('restaurant_requests', 0)
                            if safe_modal_click(SCHEDULE_APPLY_SELECTOR):
                                preorder_applied=True
                            apply_rect_prev=None
                            selected_at=settled_at=radio_ready_at=None
                            return pre_state, False
                        apply_rect_prev=rect
                        return pre_state, False
                    apply_rect_prev=None
                    if not wrong_mode_schedule_closed:
                        if safe_modal_click(CLOSE_MODAL_SELECTOR):
                            wrong_mode_schedule_closed=True
                    selected_at=settled_at=radio_ready_at=None
                    return pre_state, False
                else:
                    apply_rect_prev=None
                if pre_state.get('settings_update_visible') and preorder_applied and not settings_update_clicked:
                    if safe_modal_click(SETTINGS_UPDATE_SELECTOR):
                        settings_update_clicked=True
                    selected_at=settled_at=radio_ready_at=None
                    return pre_state, False
                if (pre_state.get('settings_whenfor_visible') or pre_state.get('settings_toggles')) and not preorder_applied:
                    toggles=pre_state.get('settings_toggles') or []
                    if wanted in toggles and pre_state.get('settings_selected')!=wanted and not settings_toggle_clicked:
                        if safe_modal_click(SETTINGS_TOGGLE_SELECTORS[wanted]):
                            settings_toggle_clicked=True
                        selected_at=settled_at=radio_ready_at=None
                        return pre_state, False
                    if (pre_state.get('settings_whenfor_visible') and not settings_whenfor_clicked
                            and (pre_state.get('settings_selected')==wanted or settings_toggle_clicked or not toggles)):
                        if safe_modal_click(SETTINGS_WHENFOR_SELECTOR):
                            settings_whenfor_clicked=True
                            wrong_mode_schedule_closed=False
                        selected_at=settled_at=radio_ready_at=None
                        return pre_state, False
                if (not pre_state.get('blocked') and pre_state.get('schedule_button_visible')
                        and not preorder_applied and not preorder_opened
                        and not pre_state.get('menu_cards')
                        and (pre_state.get('selected')==wanted or wanted not in (pre_state.get('actionable') or []))):
                    if safe_modal_click(SCHEDULE_BUTTON_SELECTOR):
                        preorder_opened=True
                    selected_at=settled_at=radio_ready_at=None
                    return pre_state, False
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
                if safe_modal_click(PICKUP_ONLY_SWITCH):
                    switched_after=state.get('restaurant_requests', 0)
            selected_at=None;settled_at=None
            return state, False
        if state.get('out_of_range'):
            if mode!='pickup':
                raise RuntimeError('Grubhub delivery is outside the selected address range; refusing to capture pickup as delivery')
            if not range_clicked:
                if safe_modal_click('[data-testid="out-of-delivery-switch-pickup"]'):
                    range_clicked=True
            selected_at=None;settled_at=None
            return state, False
        now=time.monotonic()
        verified_single = (
            verified_pickup_only(state)
            or verified_next_pickup(state)
            or (mode=='delivery' and verified_delivery_only(state) and not state.get('dialog_visible'))
            or verified_closed_no_preorder(state)
        )
        preorder_request_refreshed = (
            preorder_requests_before is None
            or state.get('restaurant_requests', 0) > preorder_requests_before
            or bool(state.get('menu_cards'))
            or (state.get('last_request_mode') == wanted and not state.get('schedule_apply_visible'))
        )
        preorder_ack_ok = (
            not preorder_applied
            or (state.get('last_request_mode') in (wanted, None) and preorder_request_refreshed)
        )
        if (state.get('selected')==wanted or verified_single) and preorder_ack_ok:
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
                if safe_modal_click('[data-testid="order-method-radio-option-'+wanted+'"]'):
                    clicked=True
                else:
                    radio_ready_at=None
        return state, False
    settle_timeout_s = 24 if allow_closed_preorder else 16
    result = poll_until(inspect, ready=lambda value: value[1], timeout_s=settle_timeout_s,
                        poll_s=.25, max_attempts=int(settle_timeout_s * 4))
    state, verified = result.value
    if verified:
        client._grubhub_order_mode=mode
        client._grubhub_api_templates={}
        client._grubhub_request_since=client.evaluate(tab,'performance.now()')
        if preorder_applied:
            mode_evidence='closed_store_preorder'
        elif verified_next_pickup(state):
            mode_evidence='next_pickup_header_and_request'
        elif verified_closed_no_preorder(state):
            mode_evidence='closed_no_preorder_verified_request'
        elif verified_pickup_only(state):
            mode_evidence='pickup_only_header_and_request'
        elif mode=='delivery' and verified_delivery_only(state):
            mode_evidence='delivery_only_header_and_request'
        else:
            mode_evidence='native_radio'
        acknowledged = 'PICKUP' if verified_next_pickup(state) else state.get('last_request_mode')
        summary={'selected_mode':mode,'ui_verified':True,'last_restaurant_request_mode':acknowledged,
                 'mode_evidence':mode_evidence}
        if preorder_applied:
            summary['closed_store_preorder']=True
        return summary
    check_empty_menu(state)
    if state.get('out_of_range'):
        raise RuntimeError('Grubhub out-of-range popup did not close after switching to pickup')
    raise RuntimeError(f"Grubhub order mode did not settle to {mode} "
                       f"(selected={state.get('selected')}, offered={state.get('offered')}, "
                       f"actionable={state.get('actionable')}, pickup_header={state.get('pickup_header')}, "
                       f"delivery_header={state.get('delivery_header')}, "
                       f"last_request_mode={state.get('last_request_mode')}, "
                       f"blocked={state.get('blocked')}, clicked={clicked}, "
                       f"preorder_applied={preorder_applied}, pickup_switched={switched_after is not None}, "
                       f"next_pickup_header={state.get('next_pickup_header')}, "
                       f"request_matches_restaurant={state.get('request_matches_restaurant')}, "
                       f"menu_cards={state.get('menu_cards')}, dialog_visible={state.get('dialog_visible')})")


def close_owned_item(client,tab):
    """Close an owned item even if a delayed scheduling overlay consumed Escape."""
    close_dialog(client, tab, lambda: client.evaluate(tab, ITEM_DIALOG_OPEN_JS),
                 before_press=lambda: client.dismiss_modal(tab))
