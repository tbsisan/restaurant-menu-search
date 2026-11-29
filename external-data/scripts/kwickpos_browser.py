"""Native KwickMenu pickup and same-document menu observations."""
from urllib.parse import urlsplit
import re

from kwickpos_data import KwickError, POOL_KEYS, canonical_url, signature, strict_json
from menu_browser_interactions import dismiss_blockers, poll_until

STATE = r"""() => {
  const visible = element => element && element.getClientRects().length &&
    getComputedStyle(element).visibility !== 'hidden';
  const header = document.querySelector('#siteinfo #fname');
  const address = document.querySelector('#siteinfo #address');
  const headerAddress = address && [...address.childNodes]
    .filter(node => node.nodeType === Node.TEXT_NODE).map(node => node.textContent).join(' ');
  const pickup = [...document.querySelectorAll('[role=button][aria-label^="Pick up"]')]
    .find(visible);
  const openDialogs = [...document.querySelectorAll('[role=dialog], dialog, .modal')]
    .filter(visible).map(node => ({
      dialog: node.getAttribute('aria-label') || '',
      text: node.innerText.slice(0, 350),
      close: !!node.querySelector('[aria-label="Close"]'),
    }));
  return {
    observed_at: new Date().toISOString(), navigation: performance.timeOrigin,
    url: location.href, name: header?.innerText || '',
    address: (headerAddress || '').replace(/^location_on\s+/, '').trim(),
    attributed: !!document.querySelector('a[href*="kwickpos.com"]'),
    pickup_label: pickup?.getAttribute('aria-label') || '',
    dialogs: openDialogs.filter(dialog => /currently closed|order ahead|schedule for later/i
      .test(dialog.dialog + dialog.text)),
    has_catalog: !!document.querySelector('script#kmdata[type="application/json"]'),
  };
}"""

GRAPH = r"""() => {
  const source = document.querySelector('script#kmdata[type="application/json"]');
  if (!source) return {missing: 'catalog'};
  let data;
  try { data = JSON.parse(source.textContent); }
  catch (_) { return {source_error: 'malformed_catalog_json'}; }
  if (!data || typeof data !== 'object' || Array.isArray(data)) {
    return {source_error: 'invalid_catalog_payload'};
  }
  const inline = Object.hasOwn(data, 'Cos') || Object.hasOwn(data, 'CosPool');
  const candidates = [...new Set(performance.getEntriesByType('resource').filter(entry => {
    const url = new URL(entry.name);
    return url.origin === location.origin && url.pathname === '/kmcos.php'
      && url.searchParams.has('h') && ['fetch', 'xmlhttprequest'].includes(entry.initiatorType)
      && (entry.responseStatus === 200 || entry.responseStatus === 0);
  }).map(entry => entry.name))];
  const global = window.wrappedJSObject;
  const pools = !inline && global.Cos && global.CosPool
    ? JSON.stringify({Cos: global.Cos, CosPool: global.CosPool}) : null;
  const inventory = global.originalInv && typeof global.originalInv === 'object'
    ? Object.fromEntries(Object.entries(global.originalInv)
      .filter(([key, value]) => /^(?:co)?[0-9]+$/.test(key) &&
        /^\d+(?:\.0+)?$/.test(String(value).trim())).map(([key, value]) => [key, Number(value)]))
    : null;
  return {catalog: source.textContent, pools, resources: candidates,
    inventory, url: location.href, navigation: performance.timeOrigin, observed_at: new Date().toISOString()};
}"""

INVENTORY = r"""(async () => {
  const observed = performance.getEntriesByType('resource').find(entry => {
    const url = new URL(entry.name);
    return url.origin === location.origin && url.pathname === '/ajaxInv.php'
      && url.search === '' && ['fetch', 'xmlhttprequest'].includes(entry.initiatorType);
  });
  if (!observed) return {inventory: null};
  try {
    const response = await fetch(observed.name, {signal: AbortSignal.timeout(8000)});
    if (!response.ok || response.url !== observed.name) return {inventory: null};
    const data = await response.json();
    if (!data || typeof data !== 'object' || Array.isArray(data)) return {inventory: null};
    return {inventory: Object.fromEntries(Object.entries(data)
      .filter(([key, value]) => /^(?:co)?[0-9]+$/.test(key) && /^\d+(?:\.0+)?$/.test(String(value).trim()))
      .map(([key, value]) => [key, Number(value)])),
      navigation: performance.timeOrigin, observed_at: new Date().toISOString()};
  } catch (_) {
    return {inventory: null};
  }
})()"""


def normalized(value):
    return ' '.join(re.findall(r'[a-z0-9]+', value.lower()))


def verify_merchant(state, url, name, address=None):
    if (canonical_url(state['url']) != url or not state.get('attributed')
            or not state.get('name') or not state.get('address')
            or normalized(state['name']) != normalized(name)
            or (address and normalized(state['address']) != normalized(address))):
        raise KwickError('merchant_identity_unverified')


def estimate_minutes(state):
    match = re.fullmatch(r'Pick up, scheduled ([1-9][0-9]*) mins?\.', state['pickup_label'])
    return int(match[1]) if match and not state['dialogs'] else None


def graph_maps(packet, url):
    if packet.get('source_error'):
        raise KwickError(packet['source_error'])
    if packet.get('missing') or canonical_url(packet.get('url', '')) != url:
        raise KwickError('missing_catalog_or_wrong_merchant')
    catalog = strict_json(packet['catalog'])
    if POOL_KEYS & catalog.keys():
        if packet['pools'] is not None:
            raise KwickError('mixed_inline_and_split_pools')
        return catalog, None
    if not packet.get('pools') or len(packet['resources']) != 1:
        raise KwickError('missing_or_ambiguous_live_pool_resource')
    resource = urlsplit(packet['resources'][0])
    if resource.scheme != 'https' or resource.netloc != urlsplit(url).netloc or resource.path != '/kmcos.php':
        raise KwickError('foreign_modifier_pool')
    return catalog, strict_json(packet['pools'])


def graph_signature(packet, url):
    catalog, pools = graph_maps(packet, url)
    sources = [catalog, pools, packet['resources'] if pools is not None else []]
    if 'inventory' in packet:
        sources.append(packet['inventory'])
    return signature(sources)


class KwickBrowser:
    def __init__(self, client, tab, url, name, address):
        self.client = client
        self.tab = tab
        self.url = url
        self.name = name
        self.address = address

    def read(self):
        return self.client.evaluate(self.tab, STATE, timeout=20)

    def state(self):
        state = self.read()
        verify_merchant(state, self.url, self.name, self.address)
        return state

    def blocker(self):
        state = self.state()
        for dialog in state['dialogs']:
            if 'currently closed' in (dialog['dialog'] + dialog['text']).lower():
                return {'kind': 'closed', 'selector': 'role=dialog[name="We are currently closed"] >> role=button[name="Close"]'}
            if 'schedule for later' in dialog['text'].lower() and dialog['close']:
                return {'kind': 'order_ahead', 'selector': '[role=dialog]:has-text("Schedule for later") [aria-label="Close"]'}
        return None

    def prepare(self):
        initial = poll_until(self.read, ready=lambda s: s['has_catalog'] and s['pickup_label'],
                             timeout_s=8, poll_s=.4)
        if not initial.ready:
            raise KwickError('native_storefront_unready')
        verify_merchant(initial.value, self.url, self.name, self.address)
        dismissed = dismiss_blockers(self.client, self.tab, self.blocker)
        state = self.state()
        if estimate_minutes(state):
            return state
        if any(x['kind'] == 'closed' for x in dismissed):
            return state
        if state['pickup_label'] != 'Pick up' or state['dialogs']:
            return state
        self.client.click(self.tab, '[role="button"][aria-label="Pick up"]')
        accepted = poll_until(self.state, ready=lambda s: estimate_minutes(s) or s['dialogs'],
                              timeout_s=5, poll_s=.3)
        if accepted.value['dialogs']:
            dismiss_blockers(self.client, self.tab, self.blocker)
        return self.state()

    def graph(self):
        def ready(value):
            if value.get('source_error'):
                return True
            if value.get('missing'):
                return False
            catalog = strict_json(value['catalog'])
            return bool(POOL_KEYS & catalog.keys()) or bool(value.get('pools') and value.get('resources'))

        result = poll_until(lambda: self.client.evaluate(self.tab, GRAPH, timeout=20),
                            ready=ready, timeout_s=8, poll_s=.4, max_attempts=4)
        graph_maps(result.value, self.url)
        packet = result.value
        if not packet.get('inventory'):
            stock = self.client.evaluate(self.tab, INVENTORY, timeout=10)
            if stock.get('inventory') is not None:
                if stock['navigation'] != packet['navigation']:
                    raise KwickError('navigation_changed_during_inventory')
                packet.update(inventory=stock['inventory'], observed_at=stock['observed_at'])
            else:
                # An unpopulated runtime object is not stock evidence.
                packet['inventory'] = None
        return packet
