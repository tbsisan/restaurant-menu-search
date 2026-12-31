"""Capture Grubhub's full returned option tree through its official-browser context."""
import hashlib
import json
import time
from pathlib import Path

import requests
from grubhub_order_mode import close_owned_item, ITEM_DIALOG_OPEN_JS
from menu_capture_storage import atomic_write
from menu_browser_interactions import poll_until, scroll_into_view, owned_dialog, InteractionError


class ApiCaptureError(RuntimeError):
    def __init__(self, message, artifact=None, *, kind='menu_item_api_error', retryable=False, recovery_required=False, http_status=None):
        super().__init__(message)
        self.artifact = artifact
        self.kind = kind
        self.retryable = retryable
        self.recovery_required = recovery_required
        self.http_status = http_status


def _money(value, path):
    if not isinstance(value, dict) or type(value.get('amount')) is not int or not value.get('currency'):
        raise ValueError(f'Unsupported money at {path}')
    return value['amount']


def normalize_api_options(data, item_id, restaurant_id):
    """Flatten groups with ancestry, preserving raw pricing/rules without computing totals."""
    if not isinstance(data, dict):
        raise ValueError('Menu-item response is not an object')
    if str(data.get('id')) != str(item_id) or str(data.get('restaurant_id')) != str(restaurant_id):
        raise ValueError('Menu-item response identity mismatch')
    if not isinstance(data.get('name'), str):
        raise ValueError('Menu-item name is missing')
    blank_item_name = not data['name'].strip()
    _money(data.get('price'), 'item.price')
    groups = []
    option_count = 0

    def visit(raw_groups, context=(), parent_key=None, parent_id=None, parent_option=None, parent_option_index=None):
        nonlocal option_count
        if not isinstance(raw_groups, list):
            raise ValueError('Missing or invalid choice_category_list')
        if len(context) > 32:
            raise ValueError('Option tree exceeds maximum depth')
        child_keys = []
        for index, raw in enumerate(raw_groups):
            if len(groups) >= 20000:
                raise ValueError('Option tree exceeds maximum group count')
            if not isinstance(raw, dict) or not raw.get('id') or not isinstance(raw.get('name'), str):
                raise ValueError('Malformed choice group')
            if not isinstance(raw.get('choice_option_list'), list):
                raise ValueError('Choice group has no option list')
            minimum, maximum = raw.get('min_choice_options'), raw.get('max_choice_options')
            empty_zero_max = (not raw['choice_option_list'] and minimum == 0 and maximum == 0)
            if not raw['choice_option_list'] and not empty_zero_max:
                raise ValueError('Choice group has no option list')
            gid = str(raw['id'])
            key = f'{parent_key or "item"}/option:{parent_option or "root"}:{parent_option_index if parent_option_index is not None else "root"}/group:{gid}:{index}'
            child_keys.append(key)
            for value in (minimum, maximum):
                if value is not None and (type(value) is not int or value < 0):
                    raise ValueError('Invalid group selection limit')
            if minimum is not None and maximum is not None and minimum > maximum:
                raise ValueError('Inverted group selection limits')
            qty = raw.get('quantity_settings') or {}
            display = raw.get('display_settings') or {}
            if not isinstance(qty,dict) or not isinstance(display,dict):
                raise ValueError('Invalid group settings')
            group = {
                'platform_group_id': gid, 'group_key': key, 'group': raw['name'],
                'parent_group_id': parent_id, 'parent_group_key': parent_key,
                'parent_option_id': parent_option, 'context_path': list(context),
                'kind': 'choices', 'required': minimum > 0 if minimum is not None else None,
                'min_selections': minimum, 'max_selections': maximum,
                'included_choice_options': raw.get('included_choice_options'),
                'free_settings': raw.get('free_settings'),
                'quantity_settings': raw.get('quantity_settings'),
                'display_settings': raw.get('display_settings'),
                'selection': 'quantity' if display.get('display_type') == 'CHOOSE_QUANTITY' else 'single_select' if maximum == 1 else 'multi_select' if maximum is not None else None,
                'total_quantity': qty.get('maximum_units') if qty.get('maximum_units') == qty.get('minimum_units') and (qty.get('maximum_units') or 0) > 0 else None,
                'options': [],
            }
            if empty_zero_max:
                group['empty_zero_max_group'] = True
            groups.append(group)
            for option_index, raw_option in enumerate(raw['choice_option_list']):
                option_count += 1
                if option_count > 100000:
                    raise ValueError('Option tree exceeds maximum option count')
                if not isinstance(raw_option, dict) or not raw_option.get('id') or not isinstance(raw_option.get('description'), str):
                    raise ValueError('Malformed option')
                oid = str(raw_option['id'])
                amount = _money(raw_option.get('price'), 'option.price')
                pricing = {k: raw_option[k] for k in ('price','delivery_price','pickup_price','price_changes') if k in raw_option}
                for field in ('delivery_price','pickup_price'):
                    if field in pricing:
                        _money(pricing[field], 'option.' + field)
                option = {
                    'platform_option_id': oid, 'name': raw_option['description'],
                    'price_cents': amount, 'price_text': (raw_option['price'].get('styled_text') or {}).get('text'),
                    'currency': raw_option['price']['currency'], 'pricing': pricing,
                    'price_basis': 'api_price_component', 'control': 'structured_choice',
                    'defaulted': raw_option.get('defaulted'), 'selected': raw_option.get('defaulted'),
                    'available': raw_option.get('available'),
                    'quantity_settings': raw_option.get('quantity_settings'),
                }
                group['options'].append(option)
                option['child_group_keys'] = visit(
                    raw_option.get('choice_category_list'),
                    context + ({'platform_group_id': gid, 'platform_option_id': oid},),
                    key, gid, oid, option_index,
                )
        return child_keys

    visit(data.get('choice_category_list'))
    pricing = {k: data[k] for k in (
        'price','delivery_price','pickup_price','minimum_price_variation',
        'delivery_minimum_price_variation','pickup_minimum_price_variation',
        'maximum_price_variation','delivery_maximum_price_variation','pickup_maximum_price_variation'
    ) if k in data}
    result = {
        'status': 'captured' if groups else 'confirmed_optionless',
        'method': 'menu_item_api', 'scope': 'all_returned_configurations',
        'option_tree_complete': True, 'conditional_options_captured': True,
        'conditional_choices_explored': False, 'option_groups': groups,
        'api_item_name': data['name'], 'item_pricing': pricing,
        'option_count': option_count, 'captured_at': time.time(),
    }
    review_flags = []
    if blank_item_name:
        review_flags.append('blank_item_name')
    if any(g.get('empty_zero_max_group') for g in groups):
        review_flags.append('empty_zero_max_choice_group')
    if review_flags:
        result['review_flags'] = review_flags
    return result


def fetch_expression(item_id, templates=None, expected_mode=None, since=0, *, include_unavailable=False, rest_template=None):
    if not str(item_id).isdigit():
        raise ApiCaptureError('Non-numeric Grubhub item ID')
    return r'''(async()=>{
      const match=location.hostname.match(/(^|\.)grubhub\.com$/)&&location.pathname.match(/\/restaurant\/[^/]+\/(\d+)/);
      if(!match)return {error:'Not on a Grubhub restaurant page'};
      const restaurant=match[1],item=ITEM_ID,cached=TEMPLATES,wanted=EXPECTED_MODE,since=SINCE,includeUnavail=INCLUDE_UNAVAIL,cachedRest=REST_TEMPLATE;
      const entries=performance.getEntriesByType('resource').filter(e=>!since||e.startTime>=since).map(e=>e.name);
      const observed=entries.filter(s=>{
        try{const u=new URL(s);return u.hostname==='api-gtm.grubhub.com'&&new RegExp('^/restaurants/'+restaurant+'/menu_items/\\d+$').test(u.pathname)&&u.searchParams.has('version')&&(!wanted||(u.searchParams.get('locationMode')||'').toLowerCase()===wanted);}catch{return false;}
      });
      const old=cached[restaurant];
      const validOld=old&&(!wanted||(new URL(old).searchParams.get('locationMode')||'').toLowerCase()===wanted)?old:null;
      let template=observed.at(-1)||validOld;
      let derivedFromRest=false;
      if(!template&&includeUnavail){
        const matchRest=s=>{
          try{const u=new URL(s);return u.hostname==='api-gtm.grubhub.com'&&u.pathname==='/restaurants/'+restaurant&&u.searchParams.has('version')&&(!wanted||(u.searchParams.get('locationMode')||'').toLowerCase()===wanted);}catch{return false;}
        };
        let restObs=entries.filter(matchRest);
        if(!restObs.length&&since){
          restObs=performance.getEntriesByType('resource').map(e=>e.name).filter(matchRest);
        }
        if(restObs.length){template=restObs.at(-1);derivedFromRest=true;}
        else if(cachedRest&&matchRest(cachedRest)){template=cachedRest;derivedFromRest=true;}
      }
      if(!template)return {error:'No observed menu-item request template',needs_template:true};
      const url=new URL(template);
      const validPath=new RegExp('^/restaurants/'+restaurant+'/menu_items/\\d+$').test(url.pathname)||(derivedFromRest&&url.pathname==='/restaurants/'+restaurant);
      if(url.hostname!=='api-gtm.grubhub.com'||!validPath)return {error:'Invalid request template'};
      url.pathname='/restaurants/'+restaurant+'/menu_items/'+item;
      if(derivedFromRest){
        url.searchParams.delete('hideChoiceCategories');
        url.searchParams.delete('hideMenuItems');
        url.searchParams.delete('variationId');
        url.searchParams.delete('isFutureOrder');
        url.searchParams.delete('time');
      }
      if(includeUnavail){
        url.searchParams.set('hideUnavailableMenuItems','false');
        url.searchParams.delete('isFutureOrder');
        url.searchParams.delete('time');
      }
      const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),15000);
      try {
        const r=await fetch(url.href,{credentials:'include',signal:controller.signal});
        if(!r.ok)return {status:r.status,error:'Menu-item endpoint returned HTTP '+r.status};
        const context={};
        for(const key of ['time','hideUnavailableMenuItems','orderType','locationMode','version','includeWeightedItemsData','location'])
          if(url.searchParams.has(key))context[key]=url.searchParams.get(key);
        return {status:r.status,restaurant_id:restaurant,body:await r.text(),template:url.href,request_context:context};
      } catch(e){return {error:e.name==='AbortError'?'Menu-item request timed out':'Menu-item browser request failed',error_kind:'menu_item_network_error',retryable:true};}
      finally{clearTimeout(timer);}
    })()'''.replace('ITEM_ID', json.dumps(str(item_id))).replace('TEMPLATES', json.dumps(templates or {})).replace('EXPECTED_MODE',json.dumps(expected_mode)).replace('SINCE',json.dumps(since)).replace('INCLUDE_UNAVAIL',json.dumps(bool(include_unavailable))).replace('REST_TEMPLATE',json.dumps(rest_template))


def fetch_full_catalog_expression(restaurant_id, expected_mode=None):
    """Fetch Grubhub's full restaurant menu with hideUnavailableMenuItems=false inside the verified tab."""
    if not str(restaurant_id).isdigit():
        raise ApiCaptureError('Non-numeric Grubhub restaurant ID')
    return r'''(async()=>{
      const restaurant=REST_ID, wanted=EXPECTED_MODE;
      const entries=performance.getEntriesByType('resource').map(e=>e.name);
      const hits=entries.filter(s=>{
        try{
          const u=new URL(s);
          return u.hostname==='api-gtm.grubhub.com'&&u.pathname==='/restaurants/'+restaurant
            &&u.searchParams.has('version')
            &&(!wanted||(u.searchParams.get('locationMode')||'').toLowerCase()===wanted);
        }catch{return false;}
      });
      if(!hits.length)return {available:false,reason:'no_restaurant_api_template'};
      const u=new URL(hits.at(-1));
      u.searchParams.delete('isFutureOrder');
      u.searchParams.delete('time');
      u.searchParams.set('hideUnavailableMenuItems','false');
      u.searchParams.set('hideMenuItems','false');
      const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),20000);
      try{
        const r=await fetch(u.href,{credentials:'include',signal:controller.signal});
        if(!r.ok)return {available:false,status:r.status,reason:'http_'+r.status};
        return {available:true,status:r.status,url:u.href,body:await r.text()};
      }catch(e){return {available:false,reason:e.name==='AbortError'?'timeout':'fetch_error'};}
      finally{clearTimeout(timer);}
    })()'''.replace('REST_ID', json.dumps(str(restaurant_id))).replace('EXPECTED_MODE', json.dumps(expected_mode))


def _distinct_delivery_price(item):
    # Only the two explicit amounts establish a difference between methods.
    # A generic price can itself depend on the selected method.
    pickup, delivery = item.get('pickup_price'), item.get('delivery_price')
    if all(isinstance(p, dict) and p.get('currency', 'USD') == 'USD'
           and type(p.get('amount')) is int and p['amount'] >= 0 for p in (pickup, delivery)):
        if pickup['amount'] != delivery['amount']:
            return delivery['amount']


def normalize_full_catalog_payload(payload, restaurant_id, expected_mode=None):
    """Project Grubhub's /restaurants/<id>?hideUnavailableMenuItems=false response into card items + categories."""
    if not isinstance(payload, dict):
        raise ValueError('Full-catalog payload is not a JSON object')
    rest = payload.get('restaurant') if isinstance(payload.get('restaurant'), dict) else payload
    branch = rest.get('restaurant_id') or rest.get('id')
    if branch is not None and str(branch) != str(restaurant_id):
        raise ValueError('Full-catalog payload does not match the requested restaurant')
    raw_cats = rest.get('menu_category_list')
    if not isinstance(raw_cats, list):
        raise ValueError('Full-catalog payload missing menu_category_list')
    categories = []
    items = []
    for cat in raw_cats:
        if not isinstance(cat, dict):
            continue
        cat_id = str(cat.get('id') or cat.get('menu_category_id') or '').strip()
        cat_name = str(cat.get('name') or '').strip()
        cat_avail = cat.get('available')
        raw_items = cat.get('menu_item_list') or []
        categories.append({
            'id': cat_id,
            'name': cat_name,
            'available': cat_avail,
            'item_count': len(raw_items),
        })
        for raw_item in raw_items:
            if not isinstance(raw_item, dict) or raw_item.get('id') is None:
                continue
            if expected_mode == 'pickup':
                price_obj = raw_item.get('pickup_price') or raw_item.get('price') or {}
            elif expected_mode == 'delivery':
                price_obj = raw_item.get('delivery_price') or raw_item.get('price') or {}
            else:
                price_obj = raw_item.get('price') or raw_item.get('pickup_price') or {}
            price_text = ''
            if isinstance(price_obj, dict):
                styled = price_obj.get('styled_text')
                if isinstance(styled, dict) and styled.get('text'):
                    price_text = str(styled['text']).strip()
                elif isinstance(price_obj.get('amount'), int):
                    price_text = f"${price_obj['amount'] / 100:.2f}"
            delivery_cents = _distinct_delivery_price(raw_item) if expected_mode == 'pickup' else None
            items.append({
                'id': str(raw_item['id']),
                'name': str(raw_item.get('name') or '').strip(),
                'description': str(raw_item.get('description') or '').strip(),
                'price': price_text,
                **({'explicit_pickup_price': True} if expected_mode == 'pickup'
                   and raw_item.get('pickup_price') and price_text else {}),
                **({'distinct_delivery_cents': delivery_cents} if delivery_cents is not None else {}),
                'category_id': cat_id or cat_name,
                'category_name': cat_name or cat_id,
                'button_text': '',
                'is_popular': raw_item.get('popular') is True,
                'available': raw_item.get('available'),
                'category_available': cat_avail,
            })
    return {'restaurant_id': str(restaurant_id), 'categories': categories, 'items': items}


def fetch_full_catalog(client, tab, restaurant_id, expected_mode=None):
    """Best-effort read of Grubhub's full catalog (all dayparts) inside the verified tab."""
    if not restaurant_id or not str(restaurant_id).isdigit():
        return {'available': False, 'reason': 'invalid_restaurant_id'}
    try:
        res = client.evaluate(tab, fetch_full_catalog_expression(restaurant_id, expected_mode))
    except requests.RequestException:
        return {'available': False, 'reason': 'browser_transport_error'}
    if not isinstance(res, dict) or not res.get('available') or not isinstance(res.get('body'), str):
        return {'available': False, 'reason': (res.get('reason') if isinstance(res, dict) else 'invalid_response')}
    try:
        parsed = json.loads(res['body'])
        normalized = normalize_full_catalog_payload(parsed, restaurant_id, expected_mode=expected_mode)
    except (ValueError, TypeError) as exc:
        return {'available': False, 'reason': f'malformed_full_catalog:{exc}'}
    return {
        'available': True,
        'url': res.get('url'),
        'restaurant_id': normalized['restaurant_id'],
        'categories': normalized['categories'],
        'items': normalized['items'],
    }


def _ensure_seed_visible(client, tab, selector):
    # Category jumps can briefly mount a clickable card, then replace it or
    # move it behind the sticky header while the native pointer is in flight.
    expression = """(() => { /* grubhub-seed-target */
      const e=document.querySelector(SELECTOR);
      if(!e)return {found:false,geometry:null};
      const r=e.getBoundingClientRect(),h=innerHeight;
      const center=r.y+r.height/2,delta=center-h/2;
      // The center alone can be exposed while the upper part of the card
      // sits under navigation. Browser auto-scroll can then unmount the card.
      const clear=[.1,.5,.9].every(f=>e.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height*f)));
      return {found:r.width>0&&r.height>0,geometry:[scrollY,r.x,r.y,r.width,r.height],
        visible:clear&&r.top>=60&&r.bottom<=h-20&&(scrollY===0||center>=h/3),
        blocked:e.disabled||e.getAttribute('aria-disabled')==='true'||(!clear&&Math.abs(delta)<60),
        // At the end of the virtual list a small upward nudge can leave
        // the page in Reviews with zero cards. Move back half a viewport.
        direction:delta<0?'up':'down',amount:Math.max(delta<0?h*.5:120,Math.min(h*.7,Math.abs(delta)))};
    })()""".replace('SELECTOR',json.dumps(selector))

    def settled_target():
        previous = None
        stable = 0
        def inspect():
            nonlocal previous, stable
            state = client.evaluate(tab, expression)
            if not isinstance(state, dict):
                raise InteractionError('Cannot inspect warm-up item')
            geometry = state.get('geometry')
            stable = stable + 1 if state.get('found') and not state.get('blocked') and geometry and geometry == previous else 0
            previous = geometry
            return state if stable >= 4 else None

        result = poll_until(inspect, timeout_s=5, poll_s=.25,
                            before_poll=lambda: client.dismiss_modal(tab))
        if not result.ready:
            raise InteractionError('Warm-up item did not settle or was obstructed')
        return result.value

    try:
        scroll_into_view(client, tab, settled_target)
    except InteractionError as exc:
        raise ApiCaptureError(str(exc), kind='menu_item_not_actionable',
                              retryable=True, recovery_required=True) from exc


def _mount_seed_item(client,tab,item,css):
    mounted='!!document.querySelector('+json.dumps(css)+')'
    if client.evaluate(tab,mounted):return
    category=item.get('category_name')
    tabs=client.evaluate(tab,"[...document.querySelectorAll('li[role=tab]')].map(e=>e.innerText.trim())")
    if not category or category not in tabs:
        raise ApiCaptureError('Saved batch item is unmounted and its category is unavailable')
    # Reuse the verified category navigation and native wheel workflow. Item
    # detail URLs did not reliably restore a modal on a cold Grubhub load.
    client.click(tab,'li[role="tab"]:has-text('+json.dumps(category,ensure_ascii=False)+') >> nth=0')
    # Inkster passed through a blank Reviews viewport before mounting Desserts.
    # Let the category jump finish before sending any additional wheel input.
    if poll_until(lambda: client.evaluate(tab,mounted), timeout_s=3, poll_s=.25,
                  before_poll=lambda: client.dismiss_modal(tab)).ready:
        return
    stable_bottom=0
    def inspect():
        nonlocal stable_bottom
        client.dismiss_modal(tab)
        if client.evaluate(tab,mounted):return 'mounted'
        viewport=client.evaluate(tab,'({y:scrollY,height:innerHeight,total:document.documentElement.scrollHeight})')
        if viewport['y']+viewport['height']>=viewport['total']-8:
            stable_bottom+=1
            return 'bottom' if stable_bottom>=3 else None
        stable_bottom=0
        client.scroll(tab,round(viewport['height']*.65))
        return None
    result = poll_until(inspect, timeout_s=30, poll_s=.5, max_attempts=60)
    if result.value == 'mounted':return
    raise ApiCaptureError('Saved batch item did not mount after category navigation')


def _read_response(client, tab, item):
    templates = getattr(client, '_grubhub_api_templates', {})
    expected_mode = getattr(client, '_grubhub_order_mode', None)
    request_since = getattr(client, '_grubhub_request_since', 0)
    rest_template = getattr(client, '_grubhub_restaurant_api_url', None)
    expression = fetch_expression(
        item['id'],
        templates,
        expected_mode,
        request_since,
        include_unavailable=bool(item.get('daypart_unavailable_now')),
        rest_template=rest_template,
    )
    response = client.evaluate(tab, expression)
    if isinstance(response, dict) and response.get('needs_template'):
        # Native humanized opening once seeds the site's actual request context.
        # Do not disturb a dialog that we did not open.
        present = client.evaluate(tab, ITEM_DIALOG_OPEN_JS)
        if not isinstance(present, bool):
            raise InteractionError('Cannot inspect Grubhub item dialog ownership')
        if present:
            raise ApiCaptureError('No request template available while an existing item dialog is open')
        try:
            client.dismiss_modal(tab)
            css='button.restaurant-menu-item__button[impressionid='+json.dumps(str(item['id']))+']'
            _mount_seed_item(client,tab,item,css)
            _ensure_seed_visible(client,tab,css)
            def open_item():
                client.dismiss_modal(tab)
                # Grubhub clears the resource history when the browser's default
                # 250 entries fill. Leave headroom for the request and lazy images.
                client.evaluate(tab, "performance.setResourceTimingBufferSize(performance.getEntriesByType('resource').length + 1000)")
                try:
                    client.click(tab, css+' >> nth=0')
                except requests.HTTPError as exc:
                    if exc.response is None or exc.response.status_code not in (409, 504):
                        raise
                    raise ApiCaptureError(f'Grubhub warm-up click failed (browser HTTP {exc.response.status_code})',
                                          kind='menu_item_click_failed', retryable=True, recovery_required=True) from exc
            with owned_dialog(is_open=lambda: client.evaluate(tab, ITEM_DIALOG_OPEN_JS),
                              open_dialog=open_item, cleanup=lambda: close_owned_item(client,tab)):
                # The item request can precede the dialog. Retain the response
                # immediately, then wait for the dialog so cleanup cannot miss it.
                # Never fetch the same item again just to check the UI.
                def seed_ready():
                    nonlocal response
                    if isinstance(response, dict) and response.get('needs_template'):
                        response = client.evaluate(tab, expression)
                        if isinstance(response, dict) and response.get('needs_template'):
                            return False
                    return client.evaluate(tab, ITEM_DIALOG_OPEN_JS) is True

                result = poll_until(seed_ready, timeout_s=10, poll_s=.25, max_attempts=40,
                                    before_poll=lambda: client.dismiss_modal(tab))
                if not result.ready:
                    if isinstance(response, dict) and response.get('needs_template'):
                        raise ApiCaptureError('Item opening did not expose a request template',
                                              kind='menu_item_template_timeout',retryable=True,recovery_required=True)
                    raise ApiCaptureError('Grubhub item dialog did not appear after opening',
                                          kind='menu_item_dialog_timeout',retryable=True,recovery_required=True)
        except (ApiCaptureError, requests.HTTPError) as exc:
            if isinstance(exc, requests.HTTPError) and (
                exc.response is None or exc.response.status_code not in (409, 504)
            ):
                raise
            if not rest_template:
                raise
            # Native warm-up click/mount failed (e.g. closed or virtualized page
            # returning HTTP 409/504), but we already have a verified mode-matched
            # /restaurants/<id> URL from fetch_full_catalog to derive /menu_items/<id>.
            fallback_expr = fetch_expression(
                item['id'],
                templates,
                expected_mode,
                request_since,
                include_unavailable=True,
                rest_template=rest_template,
            )
            response = client.evaluate(tab, fallback_expr)
    if isinstance(response, dict) and response.get('template') and response.get('restaurant_id'):
        client._grubhub_api_templates = {**templates, response['restaurant_id']: response['template']}
    return response


def capture_api_options(client, tab, item, raw_dir=None):
    try:
        response = _read_response(client, tab, item)
    except requests.RequestException as exc:
        raise ApiCaptureError('Camoufox REST API read failed: ' + type(exc).__name__,
                              kind='browser_transport_error',retryable=True,recovery_required=True) from exc
    if not isinstance(response, dict) or response.get('status') != 200 or not isinstance(response.get('body'), str):
        reason = response.get('error', 'Invalid browser response') if isinstance(response, dict) else 'Invalid browser response'
        if not isinstance(response,dict):
            raise ApiCaptureError(reason,kind='invalid_browser_response',retryable=True,recovery_required=True)
        status=response.get('status')
        transient=type(status) is int and (status in (408,429) or status>=500)
        raise ApiCaptureError(reason,kind=response.get('error_kind','menu_item_http_error' if status else 'menu_item_api_error'),
                              retryable=transient or response.get('retryable') is True,http_status=status)
    body = response['body']
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise ApiCaptureError('Menu-item endpoint did not return JSON') from exc
    artifact = None
    if raw_dir is not None:
        directory = Path(raw_dir) / 'grubhub-options-api'
        directory.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256(body.encode()).hexdigest()
        path = directory / f"{response['restaurant_id']}-{item['id']}-{digest[:16]}.json"
        artifact = atomic_write(path, body.encode('utf-8'))
    try:
        result = normalize_api_options(payload, item['id'], response.get('restaurant_id'))
    except (ValueError, TypeError) as exc:
        raise ApiCaptureError('Invalid menu-item tree: ' + str(exc), artifact) from exc
    result['configured_headline_price_text'] = item.get('price')
    result['request_context'] = response.get('request_context')
    if artifact:
        result['raw_artifact'] = artifact
    return result
