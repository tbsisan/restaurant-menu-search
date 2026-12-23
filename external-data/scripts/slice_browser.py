"""Slice-specific native pickup controls and bounded same-session GETs."""
from datetime import datetime
from decimal import Decimal
import json
import re
from urllib.parse import urlencode, urlsplit, parse_qsl
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from menu_browser_interactions import dismiss_blockers, poll_until, owned_dialog, InteractionError
import requests
from slice_contract import SOURCE_SCHEMA, SliceContractError, canonical_url, verify_fulfillment
from slice_data import clean

PREFERENCES = '[role="dialog"][aria-label="Delivery Preferences"]'
PICKUP = PREFERENCES + ' [data-name="select_Pickup"]'
SAVE = PREFERENCES + ' button:text-is("Save")'
OPEN = 'button:has-text("Delivery or Pickup available")'
EDIT = 'button[aria-label="Edit delivery/pickup information"]'
API_ROOT = 'https://consumer.prod.slicelife.com/services/core/api/v3/menus/'
# Seconds. One item window opened just after the shared 10 s wait had ended.
ITEM_WINDOW_WAIT = 30

# Read DOM/embedded identity only. Never access React internals or mutate state.
STATE_JS = r'''(() => {
 const visible=e=>!!e&&e.getBoundingClientRect().height>0&&getComputedStyle(e).visibility!=='hidden';
 const source=document.querySelector('script#state')?.textContent||'';
 let data=null;
 try{
  const prefix=/^\s*window\.__SLICE_REDUX_STATE__\s*=\s*/.exec(source);
  const raw=prefix?source.slice(prefix[0].length):'';
  let depth=0,quoted=false,escaped=false,end=-1;
  if(raw[0]==='{')for(let i=0;i<raw.length;i++){
   const c=raw[i];
   if(quoted){if(escaped)escaped=false;else if(c==='\\')escaped=true;else if(c==='"')quoted=false;}
   else if(c==='"')quoted=true;else if(c==='{')depth++;else if(c==='}'&&--depth===0){end=i+1;break;}
  }
  if(end>0)data=JSON.parse(raw.slice(0,end));
 }catch(_){}
 const slug=location.pathname.replace(/^\/restaurants\//,'').replace(/\/menu\/?$/,'');
 const shop=data?.shop?.shops?.[slug]?.value;
 const modal=document.querySelector('[role="dialog"][aria-label="Delivery Preferences"]');
 const edit=document.querySelector('button[aria-label="Edit delivery/pickup information"]');
 const prompt=[...document.querySelectorAll('button')].find(e=>e.innerText.trim()==='Delivery or Pickup available'&&visible(e));
 const selected=modal?.querySelector('[data-name="select_Pickup"]')?.getAttribute('aria-checked')==='true';
 const when=modal?.querySelector('[data-name="when-info"]')?.innerText||'';
 const save=[...modal?.querySelectorAll('button')||[]].find(e=>e.textContent.trim().toLowerCase()==='save'&&visible(e));
 const cookies=document.querySelector('#onetrust-accept-btn-handler');
 const committed=edit?.closest('[data-name="cart.deliveryInfo.address.pickup"]');
 const editText=committed?.innerText||'';
 const dialogLabels=[...document.querySelectorAll('[role="dialog"]')].filter(visible).map(e=>e.getAttribute('aria-label'));
 const body=document.body.innerText;
 return {url:location.href,observed_at:new Date().toISOString(),shop_id:shop?.identifiers?.shopId?.toString()||null,
  web_slug:shop?.identifiers?.webSlug||null,timezone:shop?.timezoneIdentifier||null,
  restaurant_name:document.querySelector('[data-name="shop-name"]')?.textContent?.trim()||null,
  address:document.querySelector('address[data-name="shop-address"]')?.innerText||null,
  shop_open_for_pickup:shop?.isOpenForPickup??null,dialog_labels:dialogLabels,
  preferences_open:visible(modal),pickup_selected:selected,when_text:when,
  save_ready:!!save&&!save.disabled&&save.getAttribute('aria-disabled')!=='true',
  initial_prompt:!!prompt,edit_visible:visible(edit),committed_text:editText.slice(0,1000),
  cookie_accept:visible(cookies),challenge:/verify you are human|checking your browser|access denied|proxy server is refusing/i.test(body.slice(0,2000))};
})()'''


class SliceBrowserError(SliceContractError):
    def __init__(self, code, *, reference=None):
        self.reference = reference
        super().__init__(code)


class BrowserRequestError(RuntimeError):
    def __init__(self, status=None, *, reference=None, retry_after=None):
        self.status, self.reference, self.retry_after = status, reference, retry_after
        super().__init__('Slice browser GET failed')


def context_from_state(state):
    try:
        instant = datetime.fromisoformat(state['observed_at'])
        if instant.utcoffset() is None:
            raise ValueError('missing offset')
        local_date = instant.astimezone(ZoneInfo(state['timezone'])).date().isoformat()
        return {'source_schema': SOURCE_SCHEMA, 'shop_id': state['shop_id'], 'web_slug': state['web_slug'],
                'order_mode': 'pickup', 'menu_key': 'active', 'timezone': state['timezone'],
                'capture_date': local_date, 'schedule': {'kind': 'asap'}}
    except (ValueError, KeyError, TypeError):
        raise SliceBrowserError('fulfillment_identity_unverified') from None


def observation(context, state):
    """Derive commitment from native controls, never SSR's initial delivery flag."""
    if not isinstance(state, dict) or context_from_state(state) != context:
        raise SliceBrowserError('fulfillment_context_changed')
    if canonical_url(state.get('url')) != 'https://slicelife.com/restaurants/' + context['web_slug'] + '/menu':
        raise SliceBrowserError('fulfillment_context_changed')
    if state.get('challenge'):
        raise SliceBrowserError('browser_access_blocked')
    label = state.get('committed_text', '')
    if (state.get('preferences_open') is not False or state.get('initial_prompt') is not False
            or state.get('edit_visible') is not True or not re.search(r'\bPickup\b', label, re.I)
            or not re.search(r'\bASAP\b|as soon as possible', label, re.I)):
        raise SliceBrowserError('pickup_context_unverified')
    result = {'context': context, 'selected_mode': 'pickup', 'confirmed': True,
              'initial_state': False, 'observed_at': state['observed_at'],
              'verification_method': 'native_committed_order_controls'}
    verify_fulfillment(context, result, result)
    return result


def options_url(context, product):
    return API_ROOT + context['web_slug'] + '/product-types?' + urlencode([
        ('id', v['variant_id']) for v in product['variants']])


class SliceBrowser:
    def __init__(self, client, tab, save, pacing):
        self.client, self.tab, self.save, self.pacing = client, tab, save, pacing
        self.context = None

    def state(self):
        state = self.client.evaluate(self.tab, STATE_JS)
        if not isinstance(state, dict):
            raise SliceBrowserError('invalid_browser_state')
        return state

    def click(self, selector):
        try:
            self.client.click(self.tab, selector)
        except requests.HTTPError as error:
            if error.response is not None and error.response.status_code == 504:
                raise InteractionError('Native input could not be verified') from error
            raise

    def blockers(self):
        def probe():
            state = self.state()
            if state.get('challenge'):
                raise SliceBrowserError('browser_access_blocked')
            return {'kind': 'cookie_consent', 'selector': '#onetrust-accept-btn-handler'} if state.get('cookie_accept') else None
        return dismiss_blockers(self.client, self.tab, probe)

    def _close_preferences(self):
        def probe():
            state = self.state()
            if not state.get('preferences_open'):
                return None
            return {'kind': 'owned_preferences', 'selector': PREFERENCES + ' button[aria-label="Close dialog"]'}
        dismiss_blockers(self.client, self.tab, probe, max_actions=1)

    def prepare_pickup(self):
        self.blockers()
        ready = poll_until(self.state, ready=lambda s: bool(s.get('shop_id')), timeout_s=30, poll_s=.5)
        if not ready.ready:
            raise SliceBrowserError('restaurant_not_ready')
        state = ready.value
        self.save('initial-browser-state', state)
        if state.get('shop_open_for_pickup') is not True:
            raise SliceBrowserError('unsupported_schedule')
        context = context_from_state(state)
        try:
            observation(context, state)
            self.context = context
            return state
        except SliceBrowserError as error:
            if error.code != 'pickup_context_unverified':
                raise
        if state.get('dialog_labels'):
            raise SliceBrowserError('unexpected_existing_dialog')
        def open_dialog():
            self.click(OPEN if state.get('initial_prompt') else EDIT)
            result = poll_until(self.state, ready=lambda s: s.get('preferences_open'))
            if not result.ready:
                raise SliceBrowserError('preferences_did_not_open')
        with owned_dialog(is_open=lambda: bool(self.state().get('preferences_open')),
                          open_dialog=open_dialog, cleanup=self._close_preferences):
            draft = self.state()
            if not draft.get('pickup_selected'):
                self.click(PICKUP)
            checked = poll_until(self.state, ready=lambda s: s.get('pickup_selected'))
            if not checked.ready:
                raise SliceBrowserError('pickup_draft_unverified')
            self.save('pickup-draft', checked.value)
            if not re.search(r'\bASAP\b|as soon as possible', checked.value.get('when_text', ''), re.I):
                raise SliceBrowserError('unsupported_schedule')
            if not checked.value.get('save_ready'):
                raise SliceBrowserError('pickup_commit_unavailable')
            self.click(SAVE)
            committed = poll_until(self.state, ready=lambda s: not s.get('preferences_open'))
            if not committed.ready:
                raise SliceBrowserError('pickup_commit_unverified')
            observation(context, committed.value)
            self.context = context
            self.save('pickup-committed', committed.value)
            return committed.value

    def checked_state(self):
        self.blockers()
        state = self.state()
        observation(self.context, state)
        return state

    def get(self, label, url, *, api=False):
        """Only a catalog document or that product's explicit variant URL."""
        if api:
            parts = urlsplit(url)
            expected = API_ROOT + self.context['web_slug'] + '/product-types'
            query = parse_qsl(parts.query, keep_blank_values=True)
            if (url.split('?', 1)[0] != expected or parts.fragment or not query
                    or any(k != 'id' or not re.fullmatch(r'[1-9][0-9]*', v) for k, v in query)
                    or len(query) != len(set(query))):
                raise SliceBrowserError('request_url_not_allowed')
        elif url != 'https://slicelife.com/restaurants/' + self.context['web_slug'] + '/menu':
            raise SliceBrowserError('request_url_not_allowed')
        self.checked_state()
        self.pacing.pause('request')
        expression = r'''(async args => {
         const read=()=>__STATE__,before=read();
         const valid=s=>s.shop_id===args.shop&&s.web_slug===args.slug&&!s.preferences_open&&!s.initial_prompt&&s.edit_visible&&
           /\bPickup\b/i.test(s.committed_text)&&/\bASAP\b|as soon as possible/i.test(s.committed_text)&&!s.challenge;
         if(!valid(before))return {error:'context_unverified',context_before:before};
         const abort=new AbortController(),timer=setTimeout(()=>abort.abort(),15000);
         try{
          let headers={};
          if(args.api){const script=[...document.scripts].find(s=>/^\s*window\.env\s*=/.test(s.textContent));
           const env=JSON.parse(script.textContent.replace(/^\s*window\.env\s*=\s*/,'').replace(/;\s*$/,''));
           if(!env.AUTH0_CONSUMER_API_GATEWAY_KEY)return {error:'missing_public_api_key',context_before:before,context_after:read()};
           headers={'x-api-key':env.AUTH0_CONSUMER_API_GATEWAY_KEY,'Content-Type':'application/json','Authorization':''};}
          const response=await fetch(args.url,{method:'GET',credentials:args.api?'include':'same-origin',
           cache:'no-store',redirect:'error',headers,signal:abort.signal});
          return {requested_url:args.url,url:response.url,status:response.status,content_type:response.headers.get('content-type'),
           retry_after:response.headers.get('retry-after'),body:await response.text(),context_before:before,context_after:read()};
         }catch(_){return {error:'browser_get_failed',context_before:before,context_after:read()}}
         finally{clearTimeout(timer)}
        })(__ARGS__)'''.replace('__STATE__', STATE_JS).replace('__ARGS__', json.dumps({
            'url': url, 'api': api, 'shop': self.context['shop_id'], 'slug': self.context['web_slug']}))
        packet = self.client.evaluate(self.tab, expression, timeout=45)
        reference = self.save(label, packet)
        if not isinstance(packet, dict):
            raise SliceBrowserError('invalid_browser_response', reference=reference)
        if packet.get('error') == 'context_unverified':
            raise SliceBrowserError('pickup_context_unverified', reference=reference)
        if packet.get('error') == 'missing_public_api_key':
            raise SliceBrowserError('unsupported_public_api_configuration', reference=reference)
        if packet.get('error') or packet.get('status') != 200:
            raise BrowserRequestError(packet.get('status'), reference=reference, retry_after=packet.get('retry_after'))
        validate_packet(packet, self.context, url, api=api)
        return packet, reference

    def inventory(self):
        before = self.checked_state()
        html = self.client.evaluate(self.tab, 'document.documentElement.outerHTML')
        after = self.checked_state()
        packet = {'html': html, 'url': after['url'], 'context_before': before, 'context_after': after}
        return packet, self.save('native-inventory', packet)

    def native_item(self, product):
        selector = '[role="dialog"][aria-label=' + json.dumps(product['name']) + ']'
        def present():
            return self.client.evaluate(self.tab, '!!document.querySelector(' + json.dumps(selector) + ')')
        def cleanup():
            dismiss_blockers(self.client, self.tab, lambda: {'kind': 'owned_item', 'selector': selector + ' button[aria-label="Close dialog"]'} if present() else None,
                             max_actions=1)
        def open_dialog():
            self.checked_state()
            self.click('[data-type="menu-product-card"]#productItem' + product['item_id'])
            if not poll_until(present, timeout_s=ITEM_WINDOW_WAIT).ready:
                raise SliceBrowserError('native_item_did_not_open')
        with owned_dialog(is_open=present, open_dialog=open_dialog, cleanup=cleanup):
            before = self.checked_state()
            def ready(html):
                try:
                    validate_native_dialog(html, product)
                    return True
                except SliceBrowserError:
                    return False
            loaded = poll_until(lambda: self.client.evaluate(self.tab,
                'document.querySelector(' + json.dumps(selector) + ')?.outerHTML||""'), ready=ready, timeout_s=ITEM_WINDOW_WAIT)
            html = loaded.value
            after = self.checked_state()
            packet = {'html': html, 'product_id': product['item_id'], 'context_before': before, 'context_after': after}
            reference = self.save('native-item', packet)
            if not loaded.ready:
                raise SliceBrowserError('native_item_not_ready_or_mismatched', reference=reference)
            return packet, reference


def validate_packet(packet, context, expected_url, *, api):
    if (not isinstance(packet, dict) or packet.get('url') != expected_url or packet.get('requested_url') != expected_url
            or packet.get('status') != 200 or not isinstance(packet.get('body'), str)
            or ('application/json' if api else 'text/html') not in str(packet.get('content_type', '')).lower()):
        raise SliceBrowserError('invalid_saved_browser_response')
    verify_fulfillment(context, observation(context, packet.get('context_before')),
                       observation(context, packet.get('context_after')))


def validate_native_item(packet, product, context):
    verify_fulfillment(context, observation(context, packet.get('context_before')),
                       observation(context, packet.get('context_after')))
    if packet.get('product_id') != product['item_id']:
        raise SliceBrowserError('native_item_identity_mismatch')
    return validate_native_dialog(packet['html'], product)


def validate_native_dialog(html, product):
    soup = BeautifulSoup(html, 'html.parser')
    dialog = soup.select_one('[role="dialog"]')
    if dialog is None or dialog.get('aria-label') != product['name']:
        raise SliceBrowserError('native_item_identity_mismatch')
    sizes, options, selected = [], [], []
    by_label = {clean(v['name']): v for v in product['variants']}
    if len(by_label) != len(product['variants']):
        raise SliceBrowserError('ambiguous_native_size')
    for node in dialog.select('[role="radio"],[role="checkbox"]'):
        label = clean(node.get_text(' ', strip=True))
        absolute = re.fullmatch(r'(.*?)\s+\$(\d+\.\d{2})', label)
        if absolute and absolute[1] in by_label:
            variant = by_label[absolute[1]]
            if int(Decimal(absolute[2]) * 100) != variant['price_cents']:
                raise SliceBrowserError('native_size_price_mismatch')
            sizes.append(variant['variant_id'])
            if node.get('aria-checked') == 'true':
                selected.append(variant)
        else:
            match = re.fullmatch(r'(.*?)\s+\+\$(\d+\.\d{2})', label)
            options.append((match[1], int(Decimal(match[2]) * 100)) if match else (label, 0))
    if len(selected) != 1 or sorted(sizes) != sorted(v['variant_id'] for v in product['variants']):
        raise SliceBrowserError('native_size_coverage_mismatch')
    expected = [(o['name'], o['price_cents']) for group in selected[0]['option_groups'] for o in group['options']]
    if options != expected:
        raise SliceBrowserError('native_option_mismatch')
    return {'variant_id': selected[0]['variant_id'], 'choices_checked': len(options)}


def native_initial_selections(packet, product):
    """Record observed initial selections for the opened size, not inferred defaults.

    Other sizes and merchant default configuration remain unknown. Group IDs
    come from native heading attributes; unbound groups are explicit unknowns.
    """
    check = validate_native_dialog(packet['html'], product)
    variant = next(v for v in product['variants'] if v['variant_id'] == check['variant_id'])
    dialog = BeautifulSoup(packet['html'], 'html.parser').select_one('[role="dialog"]')
    groups = []
    for group in variant['option_groups']:
        row = {'platform_group_id': group['platform_group_id'], 'state': 'unverified'}
        headings = dialog.find_all(id='selection-category-'+group['platform_group_id'])
        if len(headings) == 1:
            nodes = headings[0].parent.select('[role="radio"],[role="checkbox"]')
            expected = [(o['name'], o['price_cents']) for o in group['options']]
            actual = []
            for node in nodes:
                label = clean(node.get_text(' ', strip=True))
                match = re.fullmatch(r'(.*?)\s+\+\$(\d+\.\d{2})', label)
                actual.append((match[1], int(Decimal(match[2])*100)) if match else (label, 0))
            if actual == expected and all(n.get('aria-checked') in ('true', 'false') for n in nodes):
                row.update(state='observed', selected_option_ids=[o['platform_option_id'] for o, n in zip(group['options'], nodes)
                    if n.get('aria-checked') == 'true'])
        groups.append(row)
    return {'variant_id': variant['variant_id'], 'scope': 'initially_opened_variant',
            'merchant_default_configuration_verified': False, 'groups': groups}
