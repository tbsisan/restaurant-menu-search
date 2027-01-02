"""Native, bounded Clover mode selection with ownership of one temporary item."""
from contextlib import contextmanager
import json

from clover_browser_interactions import dismiss_known_blockers
from clover_capture_storage import archive
from clover_fulfillment import FulfillmentError, MODES, STATE_JS, autocomplete_choice, nearby_address, source_merchant, verify
from menu_browser_interactions import InteractionError, poll_until, scroll_into_view


def select_mode_state(client,tab):
    value=client.evaluate(tab,STATE_JS)
    if not isinstance(value,dict):raise FulfillmentError('Cannot inspect Clover fulfillment UI')
    return value


def wait(read,ready=bool,message='Clover UI did not become ready',timeout_s=10):
    result=poll_until(read,ready=ready,timeout_s=timeout_s,poll_s=.25)
    if not result.ready:raise FulfillmentError(message)
    return result.value


def _schedule(client,tab):
    dismiss_known_blockers(client,tab)
    state=select_mode_state(client,tab)
    if state.get('schedule_ready'):
        client.click(tab,'[role="dialog"]:has(#scheduled_date_input) button:has-text("Schedule an order")')
        wait(lambda:select_mode_state(client,tab),lambda s:not s.get('blocking_dialogs'),
             'Clover scheduling dialog did not close')
    elif state.get('blocking_dialogs'):
        raise FulfillmentError('Unknown or unavailable scheduling dialog; fulfillment not verified')


@contextmanager
def select_order_mode(client,tab,mode,source_url,output,*,label,pacing,delivery_address=None,on_observation=None):
    """Keep the verified cart open during capture; remove only our item afterward.

    Clover exposes its service selector only in a nonempty cart. No checkout
    controls are used. Existing carts are preserved and cause an explicit stop.
    """
    from scrape_clover_menu import wait_for_catalog
    if mode not in MODES:raise ValueError('Clover requires pickup or delivery')
    initial,snapshot=wait_for_catalog(client,tab,source_url,output=output,pacing=pacing,label=label+'-bootstrap',
                                      on_observation=on_observation)
    merchant=source_merchant(snapshot,initial['merchant']['id'])
    if not any(s.get('type')==mode.upper() and s.get('enabled') is True for s in merchant.get('services',[])):
        raise FulfillmentError('Requested Clover '+mode+' service is not enabled')
    state=select_mode_state(client,tab)
    if state.get('cart_items'):raise FulfillmentError('Existing Clover cart preserved; use an empty scraper profile')
    _schedule(client,tab)
    candidates=[i for i in initial['items'] if i['available'] and not i.get('price_type') and i['price_cents']>0 and
        all(not g['available'] or g['min_selections']==0 for g in i['option_groups'])]
    if not candidates:raise FulfillmentError('No available item without required choices to expose Clover mode selector')
    # Prefer a plain item for the temporary cart when the first card is a size variant.
    item=next((i for i in candidates if 'variant' not in i), candidates[0])
    selector='#'+f"item-card-{item['item_id']}-{item['section_id']}" if item['section_id'] else 'a[href="'+item['href']+'"]'
    ownership=False

    def cleanup():
        state=select_mode_state(client,tab)
        # Close only dialog types this workflow opened. Unknown modals remain.
        if state.get('address_open') or state.get('rejected') or state.get('item_title')==item['name'].strip():
            client.click(tab,'[role="dialog"] button[aria-label="Close modal"]')
            wait(lambda:select_mode_state(client,tab),lambda s:not s.get('address_open') and not s.get('rejected') and not s.get('item_title'),
                 'Owned Clover dialog did not close')
            state=select_mode_state(client,tab)
        if ownership and state.get('cart_items'):
            saved=state['cart_items']
            if len(saved)!=1 or saved[0].get('id')!=item['item_id'] or saved[0].get('quantity')!=1:
                raise FulfillmentError('Clover draft cart changed; refusing to remove an unowned item')
            if not state.get('cart_open'):
                client.click(tab,'[data-testid="cart-icon"]')
                wait(lambda:select_mode_state(client,tab),lambda s:s.get('cart_open'))
            client.click(tab,'button[aria-label='+json.dumps('Remove '+item['name'].strip()+' from order',ensure_ascii=False)+']')
            wait(lambda:select_mode_state(client,tab),lambda s:not s.get('cart_items'),
                 'Temporary Clover item was not removed')
        state=select_mode_state(client,tab)
        if state.get('cart_open'):
            client.click(tab,'button[aria-label="Close cart"]')
            wait(lambda:select_mode_state(client,tab),lambda s:not s.get('cart_open'))

    def cleanup_verified():
        try:
            cleanup()
            archive(output,label+'-mode-cleanup',select_mode_state(client,tab))
        except Exception as error:
            raise InteractionError('Temporary Clover cart cleanup could not be verified') from error

    try:
        def geometry():
            return client.evaluate(tab,r'''(() => {
              const e=document.querySelector(__SELECTOR__);if(!e)return {found:false};
              const r=e.getBoundingClientRect();
              const main=e.closest('main')?.getBoundingClientRect();
              const topBound=Math.max(160,main?Math.ceil(main.top)+20:0);
              const bottomBound=Math.min(innerHeight-30,main?Math.floor(main.bottom)-20:innerHeight-30);
              const targetY=topBound+Math.max(0,(bottomBound-topBound-r.height)/2);
              return {found:true,visible:r.top>=topBound&&r.bottom<=bottomBound,
                direction:r.top<topBound?'up':'down',amount:Math.max(1,Math.abs(r.top-targetY))};
            })()'''.replace('__SELECTOR__',json.dumps(selector)))
        scroll_into_view(client,tab,geometry)
        client.click(tab,selector)
        wait(lambda:select_mode_state(client,tab),lambda s:s.get('item_title')==item['name'].strip())
        ownership=True  # Set before the action, whose result could be ambiguous on transport failure.
        client.click(tab,'[data-testid="restaurant-modal-add-to-cart-button"]')
        wait(lambda:select_mode_state(client,tab),lambda s:not s.get('item_title') and len(s.get('cart_items',[]))==1)
        client.click(tab,'[data-testid="cart-icon"]')
        state=wait(lambda:select_mode_state(client,tab),lambda s:s.get('cart_open') and len(s.get('labels',[]))==1)
        # A pickup-only cart may display the selected mode without an actionable dropdown.
        # Recheck after selection below, and always re-enter a delivery address.
        current=verify({**snapshot,'fulfillment_state':state},initial['merchant']['id'])
        if mode!='pickup' or current.get('mode')!='pickup' or current.get('verified') is not True:
            client.click(tab,'[data-testid="order-type-dropdown"]')
            client.click(tab,'[data-testid="order-type-option-'+mode.upper()+'"]')
        chosen=None
        if mode=='delivery':
            state=wait(lambda:select_mode_state(client,tab),lambda s:s.get('address_open'),
                'Clover delivery-address dialog did not open')
            # Always re-enter a delivery address; a previous session address
            # does not establish acceptance for this capture.
            chosen={'address':delivery_address,'method':'explicit'} if delivery_address else nearby_address(merchant)
            client._post(f'/tabs/{tab}/type',{'selector':'#delivery_address1_input','text':chosen['address']})
            suggestions=wait(lambda:client.evaluate(tab,
                '[...document.querySelectorAll(".pac-item")].filter(e=>e.getBoundingClientRect().height>0).map(e=>e.innerText)'),
                message='No Clover address autocomplete result; delivery remains unverified')
            # Use a native autocomplete selection, never a storage/DOM write.
            index=autocomplete_choice(chosen['address'],suggestions)
            client.click(tab,'.pac-item:visible >> nth='+str(index))
            client.click(tab,'[role="dialog"]:has(#delivery_address1_input) button[type="submit"]')
            state=wait(lambda:select_mode_state(client,tab),lambda s:s.get('rejected') or not s.get('address_open'))
            if state.get('rejected'):raise FulfillmentError('Clover rejected the nearby delivery address; delivery remains unverified')
        def verified_state():
            state=select_mode_state(client,tab)
            evidence={**snapshot,'url':state['url'],'fulfillment_state':state}
            return state,verify(evidence,initial['merchant']['id'])
        state,receipt=wait(verified_state,lambda result:result[1].get('mode')==mode and result[1].get('verified') is True)
        if mode=='delivery':
            accepted=receipt['delivery_address']
            autocomplete_choice(chosen['address'],[', '.join(accepted[k] for k in ('address1','city','state','zip'))])
        archive(output,label+'-mode-selection',{'requested_mode':mode,'delivery_address_choice':chosen,'state':state,'verified':receipt})
        yield receipt
    except BaseException:
        try:
            archive(output,label+'-mode-failure',{'requested_mode':mode,'state':select_mode_state(client,tab)})
        finally:cleanup_verified()
        raise
    else:cleanup_verified()
