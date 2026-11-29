"""Read public menu state already loaded by the native Olo Serve storefront."""
from datetime import datetime, timezone
import json
import re
from urllib.parse import urlsplit

from menu_browser_interactions import InteractionError, poll_until
from olo_data import GROUP_QUERY, HANDOFF, OloError, VENDOR_QUERY, parse_catalog, parse_detail

DEFAULT_SLUG = 'logans-roadhouse-372'
DEFAULT_HOST = 'orders.logansroadhouse.com'
DEFAULT_VENDOR = '73003'
NATIVE_WAIT_SECONDS = 22
NATIVE_POLL_SECONDS = .65

# Only menu fields proven by the fixtures are exported out of the browser.
FIELDS = {
    'categories': 'id name description vendor products isSingleUse',
    'products': ('id chainProductId name description shortDescription baseCost minimumQuantity maximumQuantity '
                 'quantityIncrement minimumTotalQuantity maximumTotalQuantity category vendor optionGroups '
                 'unavailableHandoffModes availabilityDescription availability isDisabled isFeatured displayStyle'),
    'optionGroups': ('id description choiceQuantityIncrement helpText product choices quantityChoiceView '
                     'explanationText viewStyle parentChoice isMandatory maxSelects hasNestedGroups'),
    'choices': 'id optionGroupChoiceId name displayName isDisabled priceDifference optionGroups isDefault',
}
NATIVE_STATE = r"""args => {
  const visible = el => el.getClientRects().length && getComputedStyle(el).visibility !== 'hidden';
  const text = el => el?.innerText?.trim() || '';
  const buttons = [...document.querySelectorAll('button')].filter(visible);
  const asap = buttons.find(b => text(b) === 'ASAP');
  const type = [...document.querySelectorAll('[role="combobox"]')].filter(visible).find(el =>
    el.getAttribute('aria-label') === 'Type' || /^(Pickup|Delivery|Curbside)$/.test(text(el)));
  const details = [...document.querySelectorAll('[role="dialog"],dialog[open]')].filter(visible);
  const addItem = buttons.find(b => /^Add Item(?:\s|$)/i.test(text(b)));
  const footerText = details.map(text).join('\n').match(/(?:^|\n)Add Item(?:[ \t]*\n[ \t]*|[ \t]+)\$[0-9,.]+/m)?.[0].trim() || '';
  const main = document.querySelector('main');
  const heading = main?.querySelector('h1');
  const store = buttons.find(b => b.getAttribute('aria-label')?.includes('Click to change store location'));
  const open = buttons.find(b => /^Open (?:til|until)\b/i.test(text(b)));
  const path = location.pathname;
  const runtime = document.querySelector('#__next')?.wrappedJSObject;
  const container = runtime && runtime[Object.keys(runtime).find(k => k.startsWith('__reactContainer'))];
  const queue = [container?.stateNode?.current], seen = new Set();
  const result = {
    origin: location.origin, path, product: path.match(/\/products\/(\d+)\/?$/)?.[1] || null,
    brand: [...document.scripts].some(s => {try {return new URL(s.src).hostname === 'serve-next.olo.com'} catch {return false}}) ||
      [...document.querySelectorAll('footer a')].some(a => /ordering by olo\.com/i.test(text(a))),
    heading: text(heading), location: text(store), open: text(open), pickup: text(type),
    asap: asap?.getAttribute('aria-pressed') === 'true', add_item: text(addItem) || footerText,
    overlays: details.map(el => text(el).slice(0, 120)), time_origin_ms: performance.timeOrigin,
    now_ms: Date.now(), packets: [], failures: [],
  };
  const pick = (obj, fields) => Object.fromEntries(fields.split(' ').filter(k => k in obj).map(k => [k, obj[k]]));
  try {
  const nativeResources = performance.getEntriesByType('resource').map(r => {
    const u = new URL(r.name);
    return {path: u.pathname, origin:u.origin, search:u.searchParams, status:r.responseStatus, when:performance.timeOrigin + r.responseEnd};
  }).filter(r => r.origin === location.origin && r.search.get('handoffMode') === 'CounterPickup');
  for (const r of nativeResources) if (r.status >= 400 && r.path.startsWith('/api/vendors/')) result.failures.push({path:r.path,status:r.status});
  while (queue.length && seen.size < 50000) {
    const n = queue.pop();
    if (!n || seen.has(n)) continue;
    seen.add(n);
    const client = n.memoizedProps?.client;
    if (!client || typeof client.getQueryCache !== 'function') {
      queue.push(n.sibling, n.child);
      continue;
    }
    for (const q of client.getQueryCache().getAll()) {
      const key = JSON.parse(JSON.stringify(q.queryKey));
      const params = key[2]?.queryParams;
      const source = q.state.data;
      if (q.state.status !== 'success' || q.state.fetchStatus !== 'idle' || !source || params?.handoffMode !== 'CounterPickup') continue;
      let getResource, body;
      if (key[0] === 'vendors/{slug}' && key[1] === args.slug && source.vendor) {
        const data = JSON.parse(JSON.stringify({vendor: source.vendor, categories: source.categories,
          products: source.products, localFavorites: source.localFavorites}));
        getResource = r => r.path === '/api/vendors/' + args.slug && r.search.get('modelVariant') === params.modelVariant;
        const vendor = pick(data.vendor, 'id name slug timeZoneId');
        vendor.address = pick(data.vendor.address || {}, 'streetAddress city state postalCode country');
        body = {vendor, categories: data.categories.map(x => pick(x,args.fields.categories)),
          products: data.products.map(x => pick(x,args.fields.products)), localFavorites: data.localFavorites
            ? pick(data.localFavorites, 'name vendor products') : null};
      } else if (args.options && key[0] === 'vendors/{1}/optiongroups' && String(key[1]) === args.vendor &&
                   Array.isArray(params['ids[]'])) {
        const data = JSON.parse(JSON.stringify({optionGroups: source.optionGroups, choices: source.choices}));
        if (!data.optionGroups?.some(g => String(g.product) === result.product)) continue;
        const wanted = params['ids[]'].map(String).sort().join(',');
        getResource = r => r.path === '/api/vendors/' + args.vendor + '/optiongroups' &&
          r.search.getAll('ids[]').map(String).sort().join(',') === wanted;
        body = {optionGroups: data.optionGroups.map(x => pick(x,args.fields.optionGroups)), choices: data.choices.map(x => pick(x,args.fields.choices))};
      } else continue;
      const resource = nativeResources.filter(getResource).pop();
      if (!resource || resource.status !== 200) continue;
      result.packets.push({key, data: body, source_path: resource.path,
        updated_ms: q.state.dataUpdatedAt, response_ms: resource.when, response_status: resource.status});
    }
    break;
  }
  } catch (error) { result.state_error = String(error).slice(0, 160); }
  return JSON.parse(JSON.stringify(result));
}"""


CARD_TARGET = r"""selector => {
  const anchor = [...document.querySelectorAll(selector)].find(el => el.getClientRects().length);
  if (!anchor) return null;
  const path = el => {
    const parts = [];
    for (; el && el !== document.body; el = el.parentElement) {
      const index = [...el.parentElement.children].indexOf(el) + 1;
      parts.unshift(el.localName + ':nth-child(' + index + ')');
    }
    return 'body > ' + parts.join(' > ');
  };
  if (anchor.getClientRects().length === 1) return path(anchor);
  for (let el = anchor.parentElement; el && el !== document.body; el = el.parentElement) {
    const links = [...el.querySelectorAll('a[href]')];
    if (links.some(link => !link.matches(selector))) break;
    const wrapped = el.wrappedJSObject;
    const prop = wrapped && Object.keys(wrapped).find(k => k.startsWith('__reactProps$'));
    if (!prop || typeof wrapped[prop]?.onClick !== 'function') continue;
    // Native card body click uses its center. Refuse interactive controls there.
    const rect = el.getBoundingClientRect();
    const unsafe = [...el.querySelectorAll('button,input,select,[role="button"]')].some(child => {
      const r = child.getBoundingClientRect();
      return r.width && r.height && r.right >= rect.left + .35 * rect.width && r.left <= rect.left + .65 * rect.width &&
        r.bottom >= rect.top + .35 * rect.height && r.top <= rect.top + .65 * rect.height;
    });
    if (!unsafe) return path(el);
  }
  return null;
}"""


def canonical_url(url, allowed_host=DEFAULT_HOST):
    parsed = urlsplit(url)
    if parsed.scheme != 'https' or parsed.netloc != parsed.hostname or parsed.hostname != allowed_host or not re.fullmatch(r'/menu/[a-z0-9-]+/?', parsed.path):
        raise OloError('unsupported_storefront')
    return f'https://{parsed.netloc}{parsed.path.rstrip("/")}?handoff=counterpickup'


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def verify_native(native, context, vendor, product_id=None):
    if (native['origin'] + native['path'] != context['source_url'].split('?')[0]
            + (f'/products/{product_id}' if product_id else '')):
        raise OloError('native_wrong_location')
    if not native['brand'] or native['heading'] != vendor['name']:
        raise OloError('native_wrong_vendor')
    address = vendor['address']
    if any(not str(address.get(field, '')).strip() or str(address[field]).casefold() not in native['location'].casefold()
           for field in ('streetAddress', 'city', 'postalCode')):
        raise OloError('native_wrong_vendor_address')
    if native['pickup'] != 'Pickup' or not native['asap'] or not native['open']:
        raise OloError('native_pickup_asap_unverified')
    if (product_id and (native['product'] != product_id or not native['add_item'])) or (
            not product_id and (native['add_item'] or native['overlays'])):
        raise OloError('native_product_unsettled')


def verify_packet(packet, native):
    kind, scope, _ = packet['key']
    if kind == VENDOR_QUERY:
        expected_path = '/api/vendors/' + scope
    elif kind == GROUP_QUERY:
        expected_path = '/api/vendors/' + str(scope) + '/optiongroups'
    else:
        raise OloError('unsupported_query_type')
    # Early validation artifacts predate the explicit status field.
    if packet.get('source_path') != expected_path or packet.get('response_status', 200) != 200:
        raise OloError('invalid_native_source_response')
    updated, response = packet['updated_ms'], packet['response_ms']
    if not native['time_origin_ms'] <= response <= native['now_ms'] + 10 or not response - 50 <= updated <= native['now_ms'] + 10:
        raise OloError('stale_cache_entry')


def native_summary(state):
    return {key: value for key, value in state.items() if key != 'packets'}


class OloBrowser:
    def __init__(self, client, tab, url, vendor_id):
        self.client, self.tab = client, tab
        self.context = {'source_url': url, 'slug': urlsplit(url).path.split('/')[-1],
                        'vendor_id': vendor_id, 'order_mode': 'pickup', 'handoff_mode': HANDOFF,
                        'effective_time': 'asap'}
        self.catalog = None

    def state(self, options=False):
        args = {'slug': self.context['slug'], 'vendor': self.context['vendor_id'], 'options': options, 'fields': FIELDS}
        return self.client.evaluate(self.tab, f'({NATIVE_STATE})({json.dumps(args)})', timeout=7)

    def poll(self, parse, *, options=False):
        latest = {}
        error = None

        def read():
            nonlocal latest, error
            latest = self.state(options)
            try:
                return parse(latest)
            except (OloError, KeyError, TypeError) as exc:
                error = exc
                return None

        result = poll_until(read, timeout_s=NATIVE_WAIT_SECONDS, poll_s=NATIVE_POLL_SECONDS)
        if result.ready:
            return result.value
        self.last_native = native_summary(latest)
        auth = next((row for row in latest.get('failures', []) if row['status'] in (401, 403)), None)
        if auth:
            raise OloError('source_access_rejected')
        if error:
            raise error
        raise OloError('native_state_timeout')

    def inventory(self):
        def parse(state):
            packets = [p for p in state['packets'] if p['key'][0] == VENDOR_QUERY]
            if len(packets) != 1:
                raise OloError('missing_or_ambiguous_native_catalog')
            packet = packets[0]
            verify_packet(packet, state)
            catalog = parse_catalog(packet, slug=self.context['slug'], vendor_id=self.context['vendor_id'])
            verify_native(state, self.context, catalog['vendor'])
            return catalog, packet, native_summary(state)

        self.catalog, packet, native = self.poll(parse)
        return self.catalog, packet, native

    def detail(self, product):
        target = f'/menu/{self.context["slug"]}/products/{product["id"]}'
        selector = f'a[href="{target}"], a[href^="{target}?"]'
        # Prefer the visible card link. A shelf and category can repeat the link.
        target_selector = self.client.evaluate(self.tab, f'({CARD_TARGET})({json.dumps(selector)})', timeout=7)
        if not target_selector:
            raise InteractionError('No safe visible Olo product-card target')
        self.client.click(self.tab, target_selector)

        def parse(state):
            verify_native(state, self.context, self.catalog['vendor'], product['id'])
            packets = [p for p in state['packets'] if p['key'][0] == GROUP_QUERY]
            for packet in packets:
                verify_packet(packet, state)
            detail = parse_detail(product, packets, self.context['vendor_id'])
            expected = product['price_cents']
            price = re.search(r'\$([0-9,]+\.\d{2})', state['add_item'])
            if expected is not None and not price:
                raise OloError('native_product_price_missing')
            return detail, packets, native_summary(state)

        return self.poll(parse, options=True)

    def close_detail(self):
        self.client.click(self.tab, 'button[aria-label="Close"]:visible')
        settled = poll_until(lambda: self.state(), ready=lambda v: v['product'] is None,
                             timeout_s=6, poll_s=NATIVE_POLL_SECONDS)
        if not settled.ready:
            raise InteractionError('Olo item route did not close')
