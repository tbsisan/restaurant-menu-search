"""Verified committed BeyondMenu cart context and native order-settings input."""
from datetime import date, datetime, timedelta
import hashlib
import json
from pathlib import Path
import re
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
import requests

from menu_browser_interactions import InteractionError, poll_until
from menu_capture_storage import atomic_json

MODES=('pickup','delivery')
MODE_IDS={'pickup':'1','delivery':'2'}
SUFFIXES={'pickup':'Takeout','delivery':'Delivery'}


class FulfillmentError(InteractionError):
    pass


class OrderingUnavailable(FulfillmentError):
    """An explicit provider notice, independent of the restaurant's business hours."""


def clean(value):return ' '.join(str(value or '').split())


def mode_path(output,mode):
    if mode not in MODES:raise FulfillmentError('BeyondMenu requires pickup or delivery')
    output=Path(output)
    if output.parent.name in MODES:
        if output.parent.name!=mode:raise FulfillmentError('Output directory belongs to a different order mode')
        return output
    return output.parent/mode/output.name


ORDERING_NOTICE_JS=r'''(() => {
 const selectors = '.sh-online-ordering-disabled-message, #cph_cartCtrl_divCartRoot .bm-error-label-text, ' +
   '[role="dialog"], [role="alertdialog"], [role="alert"], [aria-modal="true"], dialog[open], .modal, .oocnp-root';
 for (const node of document.querySelectorAll(selectors)) {
   if (!visible(node)) continue;
   const text = (node.innerText||'').replace(/\s+/g,' ').trim();
   const notice = text.match(/^(?:this restaurant is )?not accepting (?:online )?orders\.?$/i) ||
     text.match(/\b(?:sorry[,\s]+)?this restaurant is no longer accepting (?:online )?orders\b/i);
   if (notice) return notice[0];
 }
 // Some popups have no dialog role. Match the exact apology only when
 // mode controls are absent, including during replay of the stable menu.
 if (![...document.querySelectorAll('[id^="cph_cartCtrl_orderTypePickerCtrl_hl"]')].some(visible)) {
   const apology=document.body?.innerText.match(/\bsorry[,\s]+this restaurant is no longer accepting (?:online )?orders\b/i);
   if (apology) return apology[0];
 }
 return null;
})()'''


PUBLIC_STATE_JS=r'''(() => {
 const visible=e=>{if(!e)return false;const r=e.getBoundingClientRect();return r.width>0&&r.height>0&&getComputedStyle(e).visibility!=='hidden'};
 const clean=s=>String(s||'').replace(/\s+/g,' ').trim();
 const read=selector=>{const n=document.querySelector(selector+' [data-empty]');return {value:clean(n?.textContent),empty:n?.getAttribute('data-empty')!=='false'};};
 return {url:location.href,selected_modes:['pickup','delivery'].filter(mode=>
   document.querySelector('#cph_cartCtrl_orderTypePickerCtrl_hl'+(mode==='pickup'?'Takeout':'Delivery'))?.dataset.selected==='true'),
   time:read('.cart-ordersettings-ordertime-value'),address:read('.cart-ordersettings-deliveryaddress-value'),
   dialog_open:visible(document.querySelector('#cph_orderSettingsCtrl_updatePanel')),
   ordering_notice:__NOTICE__,blocked:visible(document.querySelector('.oocnp-root'))};
})()'''.replace('__NOTICE__',ORDERING_NOTICE_JS)

STATE_JS=r'''(() => {
 const public_state=__PUBLIC__;
 const visible=e=>{if(!e)return false;const r=e.getBoundingClientRect();return r.width>0&&r.height>0&&getComputedStyle(e).visibility!=='hidden'};
 const value=id=>document.getElementById('cph_orderSettingsCtrl_'+id)?.value ?? null;
 const choices=selector=>[...document.querySelectorAll(selector)].filter(visible);
 const times=document.querySelector('#cph_orderSettingsCtrl_ddLaterTime_dropDownList');
 const editor=document.querySelector('#cph_orderSettingsCtrl_updatePanel');
 const address={street:value('addressCtrl_tbStreetAddress'),city:value('addressCtrl_tbCity'),
   state:value('addressCtrl_ddState_dropDownList'),zip:value('addressCtrl_tbZipcode')};
 return {public_state,draft:{mode_id:value('hvOrderTypeID'),is_asap:value('hvIsAsap'),date:value('hvLaterDate'),
   minute:value('hvLaterMinute'),checkout_intent:value('hvIsIntentGoToCheckout'),address},
  cart_modes:choices('[id^="cph_cartCtrl_orderTypePickerCtrl_hl"]').map(e=>e.id),
  cart_time:choices('#cph_cartCtrl_hlOrderTime').length===1,
  dialog_modes:choices('[id^="cph_orderSettingsCtrl_orderTypePickerCtrl_hl"]').map(e=>e.id),
  asap:choices('#cph_orderSettingsCtrl_asapLaterPickerCtrl_hlAsap').some(e=>e.dataset.disabled!=='true'),
  later:choices('#cph_orderSettingsCtrl_asapLaterPickerCtrl_hlLater').some(e=>e.dataset.disabled!=='true'),
  fixed_asap:visible(editor) && /\bASAP\s+Future orders not allowed\b/i.test(editor.innerText) &&
    !choices('[id^="cph_orderSettingsCtrl_asapLaterPickerCtrl_hl"]').length,
  dates:choices('.os-later-datelistitem-link').map(e=>({id:e.id,date:e.dataset.laterDate,disabled:e.dataset.disabled!=='false'})),
  time_selector:visible(times),times:times?[...times.options].map(o=>({value:o.value,text:o.text,disabled:o.disabled})):[],
  suggestions:choices('#cph_orderSettingsCtrl_addressCtrl_divACDropDown .ac-result').map(e=>({id:e.dataset.pid,text:e.querySelector('.address')?.textContent.trim()})),
  save_ready:visible(document.querySelector('#cph_orderSettingsCtrl_btnSave'))&&!document.querySelector('#cph_orderSettingsCtrl_btnSave')?.disabled,
  errors:choices('#cph_orderSettingsCtrl_updatePanel .bm-validator-error').map(e=>e.textContent.trim())};
})()'''.replace('__PUBLIC__',PUBLIC_STATE_JS)


def html_state(soup,url):
    if isinstance(soup,str):soup=BeautifulSoup(soup,'html.parser')
    def read(selector):
        nodes=soup.select(selector+' [data-empty]')
        return {'value':clean(nodes[0].get_text()) if len(nodes)==1 else '',
                'empty':len(nodes)!=1 or nodes[0].get('data-empty')!='false'}
    return {'url':url,'selected_modes':[mode for mode in MODES if
        (node:=soup.select_one('#cph_cartCtrl_orderTypePickerCtrl_hl'+SUFFIXES[mode])) is not None
        and node.get('data-selected')=='true'],
        'time':read('.cart-ordersettings-ordertime-value'),'address':read('.cart-ordersettings-deliveryaddress-value')}


def signature(state,mode,*,require_closed=True):
    from beyondmenu_catalog import restaurant_id
    if isinstance(state,dict) and state.get('ordering_notice'):
        raise OrderingUnavailable(state['ordering_notice'])
    if not isinstance(state,dict) or mode not in MODES or state.get('selected_modes')!=[mode]:
        raise FulfillmentError('BeyondMenu committed mode is not verified as '+str(mode))
    if require_closed and (state.get('dialog_open') is not False or state.get('blocked') is not False):
        raise FulfillmentError('BeyondMenu ordering context is still blocked or being edited')
    time_value=state.get('time');address=state.get('address')
    if not isinstance(time_value,dict) or time_value.get('empty') is not False or not clean(time_value.get('value')):
        raise FulfillmentError('BeyondMenu has no accepted order time')
    address_value=None
    if mode=='delivery':
        if not isinstance(address,dict) or address.get('empty') is not False or not clean(address.get('value')):
            raise FulfillmentError('BeyondMenu has no accepted delivery address')
        address_value=clean(address['value'])
    return {'restaurant_id':restaurant_id(state.get('url')),'mode':mode,
            'order_time':clean(time_value['value']),'delivery_address':address_value}


def fingerprint(value):return hashlib.sha256(json.dumps(value,sort_keys=True).encode()).hexdigest()


def verify_context(state,receipt,*,source=False):
    if not isinstance(receipt,dict) or receipt.get('verified') is not True:
        raise FulfillmentError('A verified BeyondMenu order context is required')
    actual=signature(state,receipt['mode'],require_closed=not source)
    if actual!=receipt.get('signature') or fingerprint(actual)!=receipt.get('fingerprint'):
        raise FulfillmentError('BeyondMenu mode, schedule or delivery address changed during capture')
    return actual


def guarded_expression(expression,receipt):
    if receipt is None:return expression
    expected=json.dumps(receipt['signature'])
    return r'''(async () => {
      const expected=__EXPECTED__,read=()=>__READ__;
      const valid=s=>{const id=s.url.match(/\/(\d+)\/[^/]+\/[^/]+\.aspx(?:[?#]|$)/i)?.[1];
        return id===expected.restaurant_id && !s.dialog_open && !s.blocked && !s.ordering_notice &&
          s.selected_modes.length===1 && s.selected_modes[0]===expected.mode && !s.time.empty &&
          s.time.value===expected.order_time && (expected.mode!=='delivery'||(!s.address.empty&&s.address.value===expected.delivery_address));};
      const before=read();if(!valid(before))return {error:'fulfillment_changed',fulfillment_before:before};
      const result=await (__EXPRESSION__),after=read();
      return {...result,fulfillment_before:before,fulfillment_after:after,...(!valid(after)?{error:'fulfillment_changed'}:{})};
    })()'''.replace('__EXPECTED__',expected).replace('__READ__',PUBLIC_STATE_JS).replace('__EXPRESSION__',expression)


def parse_address(address):
    match=re.fullmatch(r'\s*(.+?),\s*(.+?),\s*([A-Za-z]{2})\s+(\d{5})(?:-\d{4})?\s*',address or '')
    if not match:raise FulfillmentError('Delivery address must include street, city, state and ZIP')
    return dict(zip(('street','city','state','zip'),[match[1],match[2],match[3].upper(),match[4]]))


def normalized(value):
    value=clean(value).casefold()
    for full,short in [('road','rd'),('street','st'),('avenue','ave'),('highway','hwy'),('drive','dr'),('boulevard','blvd')]:
        value=re.sub(r'\b'+full+r'\b',short,value)
    return re.sub('[^a-z0-9]','',value)


def address_matches(parts,value):
    if isinstance(value,str):
        try:value=parse_address(re.sub(r',\s*(?:USA|United States)\s*$','',value,flags=re.I))
        except FulfillmentError:return False
    return isinstance(value,dict) and all(normalized(value.get(k))==normalized(v) for k,v in parts.items())


def suggestion_matches(parts,text):
    """Google suggestions can omit ZIP; populated and saved addresses cannot."""
    if not isinstance(text,str):return False
    candidate=re.sub(r',\s*(?:USA|United States)\s*$','',text,flags=re.I)
    match=re.fullmatch(r'\s*(.+?),\s*(.+?),\s*([A-Za-z]{2})(?:\s+(\d{5})(?:-\d{4})?)?\s*',candidate)
    if not match:return False
    values=dict(zip(('street','city','state','zip'),match.groups()))
    return all(normalized(values[k])==normalized(parts[k]) for k in ('street','city','state')) and (
        values['zip'] is None or values['zip']==parts['zip'])


def verify_schedule(draft,cart_value,timezone='America/Detroit'):
    """A closed editor alone does not prove the server saved its draft time."""
    if draft['is_asap']=='True':
        if not re.search(r'\bASAP\b|as soon as possible',cart_value,re.I):
            raise FulfillmentError('Committed order time does not confirm ASAP')
        return
    if draft['is_asap']!='False':raise FulfillmentError('Unknown scheduling context')
    day=date.fromisoformat(draft['date']);minute=int(draft['minute'])
    shown_date=re.search(r'\b(\d{1,2})/(\d{1,2})(?:/(\d{4}))?\b',cart_value)
    today=datetime.now(ZoneInfo(timezone)).date()
    relative_day=today if re.search(r'\bToday\b',cart_value,re.I) else (
        today+timedelta(days=1) if re.search(r'\bTomorrow\b',cart_value,re.I) else None)
    shown_time=re.search(r'\b(\d{1,2}):(\d{2})\s*(AM|PM)\b',cart_value,re.I)
    date_matches=(relative_day==day if not shown_date else
        (int(shown_date[1]),int(shown_date[2]))==(day.month,day.day) and
        (not shown_date[3] or int(shown_date[3])==day.year))
    if (not date_matches or not shown_time or
            not 1<=int(shown_time[1])<=12 or not 0<=int(shown_time[2])<60 or
            (int(shown_time[1])%12+(12 if shown_time[3].upper()=='PM' else 0))*60+int(shown_time[2])!=minute):
        raise FulfillmentError('Committed order time differs from the selected schedule')


def choose_address(restaurant,explicit=None):
    if explicit:return {'address':explicit,'method':'explicit','parts':parse_address(explicit)}
    # Reuse the established pure nearby-public-address policy rather than
    # choosing a second distance/ranking policy for this provider.
    from clover_fulfillment import nearby_address
    parts=parse_address(restaurant['address'])
    try:chosen=nearby_address({'name':restaurant['name'],'address':{'address1':parts['street'],'city':parts['city']}})
    except InteractionError:raise FulfillmentError('No suitable nearby public address; supply --delivery-address') from None
    return {**chosen,'parts':parse_address(chosen['address'])}


def wait(read,ready,message):
    result=poll_until(read,ready=ready)
    if not result.ready:raise FulfillmentError(message)
    return result.value


def select_order_mode(client,tab,mode,source_url,output,*,restaurant=None,delivery_address=None,timezone='America/Detroit'):
    if mode not in MODES:raise FulfillmentError('BeyondMenu requires pickup or delivery')
    def read():
        from beyondmenu_catalog import restaurant_id
        state=client.evaluate(tab,STATE_JS)
        public=state['public_state']
        if restaurant_id(public['url'])!=restaurant_id(source_url):
            raise FulfillmentError('BeyondMenu restaurant changed before selecting order mode')
        if public.get('ordering_notice'):
            raise OrderingUnavailable(public['ordering_notice'])
        return state
    record_path=Path(str(output)+'.fulfillment.json')
    def click(selector):client.click(tab,selector)
    try:
        initial=read()
        if not initial['public_state']['dialog_open']:
            selector='cph_cartCtrl_orderTypePickerCtrl_hl'+SUFFIXES[mode]
            if selector not in initial['cart_modes']:raise FulfillmentError('BeyondMenu '+mode+' is not available')
            if initial['public_state']['selected_modes']==[mode]:
                if not initial['cart_time']:raise FulfillmentError('BeyondMenu order-time editor is unavailable')
                selector='cph_cartCtrl_hlOrderTime'
            click('#'+selector)
            switching=selector!='cph_cartCtrl_hlOrderTime'
            state=wait(read,lambda s:s['public_state']['dialog_open'] or switching and
                s['public_state']['selected_modes']==[mode] and s['public_state']['time']['empty'] is False,
                'BeyondMenu order settings did not open or commit the requested mode')
            if not state['public_state']['dialog_open']:
                # Open-hours mode buttons can commit ASAP directly. Open the
                # separate editor once so its successful form fields are also
                # populated and verified; never repeat the mode click.
                if not state['cart_time']:raise FulfillmentError('BeyondMenu order-time editor is unavailable')
                click('#cph_cartCtrl_hlOrderTime')
                wait(read,lambda s:s['public_state']['dialog_open'],'BeyondMenu order settings did not open')
        state=read()
        if state['draft']['mode_id']!=MODE_IDS[mode]:
            selector='cph_orderSettingsCtrl_orderTypePickerCtrl_hl'+SUFFIXES[mode]
            if selector not in state['dialog_modes']:raise FulfillmentError('BeyondMenu requested mode is unavailable')
            click('#'+selector)
            state=wait(read,lambda s:s['draft']['mode_id']==MODE_IDS[mode],'BeyondMenu draft mode did not change')
        chosen=None
        if mode=='delivery':
            if restaurant is None:
                restaurant=client.evaluate(tab,"({name:document.querySelector('h1.sh-restaurantname')?.textContent.trim(),address:document.querySelector('.sh-address .sh-address-text')?.textContent.trim()})")
            chosen=choose_address(restaurant,delivery_address)
            client._post(f'/tabs/{tab}/type',{'selector':'#cph_orderSettingsCtrl_addressCtrl_tbStreetAddress','text':chosen['address']})
            def matches(state):return [s for s in state['suggestions'] if s.get('id') and suggestion_matches(chosen['parts'],s.get('text'))]
            state=wait(read,lambda s:len(matches(s))>0,'No matching full delivery-address suggestion')
            suggestions=matches(state)
            if len(suggestions)!=1:raise FulfillmentError('Ambiguous delivery-address suggestions')
            click('#cph_orderSettingsCtrl_addressCtrl_divACDropDown .ac-result[data-pid='+json.dumps(suggestions[0]['id'])+']')
            state=wait(read,lambda s:address_matches(chosen['parts'],s['draft']['address']) and not s['suggestions'],
                       'Autocomplete did not populate the requested full address')
        state=read()
        # Some stores explicitly allow ASAP only. There is no ASAP/Later
        # toggle. Require the cart and editor to agree before saving as usual.
        if state.get('fixed_asap') and mode=='pickup':
            cart=signature(state['public_state'],mode,require_closed=False)
            if (state['draft']['is_asap']!='True' or not state['save_ready'] or state['errors']
                    or not state['public_state']['dialog_open'] or state['public_state']['blocked']
                    or state['asap'] or state['later'] or state['time_selector']):
                raise FulfillmentError('Unverified fixed ASAP pickup settings')
            verify_schedule(state['draft'],cart['order_time'],timezone)
        elif state['asap']:
            if state['draft']['is_asap']!='True':
                click('#cph_orderSettingsCtrl_asapLaterPickerCtrl_hlAsap')
                state=wait(read,lambda s:s['draft']['is_asap']=='True','ASAP was not selected')
        else:
            if state['draft']['is_asap']!='False':
                if not state['later']:raise FulfillmentError('No supported BeyondMenu scheduling choice')
                click('#cph_orderSettingsCtrl_asapLaterPickerCtrl_hlLater')
                state=wait(read,lambda s:s['draft']['is_asap']=='False','Scheduled ordering was not selected')
            today=datetime.now(ZoneInfo(timezone)).date()
            if not state['draft']['date'] or date.fromisoformat(state['draft']['date'])<today:
                dates=[d for d in state['dates'] if not d['disabled'] and date.fromisoformat(d['date'])>=today]
                if not dates:raise FulfillmentError('No available future order date')
                click('#'+dates[0]['id'])
            state=wait(read,lambda s:s['time_selector'] and any(o['value'] and not o['disabled'] for o in s['times']),
                       'No available scheduled order time')
            enabled=[o for o in state['times'] if not o['disabled']]
            target=next(o for o in enabled if o['value'])
            click('#cph_orderSettingsCtrl_ddLaterTime_dropDownList')
            client.press(tab,'Home')
            for _ in range(enabled.index(target)):client.press(tab,'ArrowDown')
            client.press(tab,'Enter')
            state=wait(read,lambda s:s['draft']['minute']==target['value'],'Scheduled time was not selected')
        draft=state['draft']
        # The verified draft already exposes scheduled choices. They describe
        # one date's remaining pickup slots, never regular restaurant hours.
        pickup_slots = None
        if mode == 'pickup' and draft['is_asap'] == 'False' and state['time_selector']:
            pickup_slots = [o for o in state['times'] if o['value'] and not o['disabled']]
        if draft['is_asap']=='False' and date.fromisoformat(draft['date'])<datetime.now(ZoneInfo(timezone)).date():
            raise FulfillmentError('Scheduled order date is in the past')
        if draft['checkout_intent']!='False':raise FulfillmentError('Refusing settings with checkout intent')
        if draft['mode_id']!=MODE_IDS[mode] or (mode=='delivery' and not address_matches(chosen['parts'],draft['address'])):
            raise FulfillmentError('Draft order settings changed before Save')
        atomic_json(record_path,{'requested_mode':mode,'verified':False,'draft':draft,'address_choice':chosen})
        try:click('#cph_orderSettingsCtrl_btnSave')
        except requests.HTTPError as error:
            # The service reports this exact conflict BEFORE mouse down. A
            # fresh stable draft can be attempted once; timeouts never retry.
            response=error.response
            if response is None or response.status_code!=409 or response.json().get('error')!='Click target moved or became disabled; retry with a fresh target':raise
            wait(read,lambda s:s['draft']==draft and s['save_ready'],'Save target changed with its draft')
            click('#cph_orderSettingsCtrl_btnSave')
        state=wait(read,lambda s:not s['public_state']['dialog_open'] or bool(s['errors']),
                   'BeyondMenu did not accept order settings')
        if state['errors'] or state['public_state']['dialog_open']:raise FulfillmentError('BeyondMenu rejected order settings')
        context=signature(state['public_state'],mode)
        verify_schedule(draft,context['order_time'],timezone)
        if mode=='delivery' and not address_matches(chosen['parts'],context['delivery_address']):
            raise FulfillmentError('Committed delivery address does not match the requested address')
        receipt={'mode':mode,'verified':True,'method':'beyondmenu-native-settings-and-committed-cart',
            'signature':context,'fingerprint':fingerprint(context),
            'schedule':{'kind':'asap' if draft['is_asap']=='True' else 'scheduled',
                        'date':draft['date'] if draft['is_asap']=='False' else None,
                        'minute':draft['minute'] if draft['is_asap']=='False' else None,
                        'timezone':timezone,'cart_value':context['order_time']},
            'delivery_address':chosen if mode=='delivery' else None,'state':state['public_state']}
        if pickup_slots:
            receipt['pickup_slots'] = {'date': draft['date'], 'timezone': timezone,
                                       'choices': pickup_slots}
        atomic_json(record_path,receipt)
        return receipt
    except BaseException as error:
        try:failed_state=client.evaluate(tab,STATE_JS)
        except Exception as state_error:failed_state={'read_error_type':type(state_error).__name__}
        atomic_json(record_path,{'requested_mode':mode,'verified':False,'error_type':type(error).__name__,
            'state':failed_state})
        raise
