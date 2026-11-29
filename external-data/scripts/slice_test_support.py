"""Synthetic small menus derived from the real Cheese Pizza parser/native fixtures.

Cloned products/IDs are test data, not additional observed Slice restaurants.
"""
import copy
import json
from functools import lru_cache
from urllib.parse import parse_qs, urlsplit
from bs4 import BeautifulSoup

from test_slice_worker import Browser, HTML, FIX, URL, SLUG
from slice_data import assignment

IDS = ['1000310047', '9990001', '9990002']


@lru_cache(maxsize=8)
def small_document(ids=tuple(IDS[:2])):
    soup = BeautifulSoup(HTML, 'html.parser')
    state = assignment(soup.select_one('script#state'), '__SLICE_REDUX_STATE__')
    raw = next(c for c in state['menus']['menus'][SLUG]['value']['categories'] if any(str(p['id']) == IDS[0] for p in c['groupedProducts']))
    product = copy.deepcopy(next(p for p in raw['groupedProducts'] if str(p['id']) == IDS[0]))
    mounted = next(c for c in state['menus']['menuStates'][SLUG]['categories'] if str(c['id']) == str(raw['id']))
    normalized = copy.deepcopy(next(p for p in mounted['items'] if str(p['id']) == IDS[0]))
    raw['groupedProducts'], mounted['items'] = [], []
    for ident in ids:
        mapping = id_mapping(ident)
        raw['groupedProducts'].append(remap(product, mapping)); mounted['items'].append(remap(normalized, mapping))
    state['menus']['menus'][SLUG]['value']['categories'] = [raw]
    state['menus']['menuStates'][SLUG]['categories'] = [mounted]
    soup.select_one('#state').string = 'window.__SLICE_REDUX_STATE__=' + json.dumps(state) + ';'
    category = next(n for n in soup.select('[data-name="menu-page-category"]') if n.select_one('#productItem'+IDS[0]))
    original = copy.deepcopy(category.select_one('#productItem'+IDS[0]))
    for node in soup.select('[data-name="menu-page-category"]'):
        if node is not category: node.decompose()
    for card in category.select('[data-type="menu-product-card"]'): card.decompose()
    for ident in ids:
        card = copy.deepcopy(original); card['id'] = 'productItem'+ident; category.append(card)
    for card in soup.select('[data-type="featured-product-card"]'): card.decompose()
    ld_node = soup.select_one('script[type="application/ld+json"]'); ld = json.loads(ld_node.string)
    section = next(c for c in ld['hasMenu']['hasMenuSection'] if c['name'] == raw['name'])
    item = next(p for p in section['hasMenuItem'] if p['name'] == product['name'] and p['offers']['price'] == product['basePrice'])
    section['hasMenuItem'] = [copy.deepcopy(item) for _ in ids]
    ld['hasMenu']['hasMenuSection'] = [section]; ld_node.string = json.dumps(ld)
    return str(soup)


def id_mapping(ident):
    if ident == IDS[0]: return {}
    payload = json.loads((FIX/'cheese-options.json').read_text())
    index = IDS.index(ident)
    return {int(IDS[0]): int(ident), **{v['id']: 9990100+index*10+i for i, v in enumerate(payload['productTypes'])}}


def remap(value, mapping):
    if isinstance(value, dict): return {k: remap(v, mapping) for k, v in value.items()}
    if isinstance(value, list): return [remap(v, mapping) for v in value]
    if isinstance(value, str) and value.isdigit() and int(value) in mapping: return str(mapping[int(value)])
    return mapping.get(value, value) if type(value) is int else value


class SmallBrowser(Browser):
    def __init__(self, *, ids=tuple(IDS[:2]), **kwargs):
        super().__init__(**kwargs)
        self.ids = ids; self.html = small_document(tuple(ids))

    def evaluate(self, tab, expression, **kwargs):
        if expression == 'document.documentElement.outerHTML': return self.html
        packet = super().evaluate(tab, expression, **kwargs)
        if expression.startswith('(async args =>') and isinstance(packet, dict) and packet.get('status') == 200:
            params = self.requests[-1]
            if params['api']:
                variants = parse_qs(urlsplit(params['url']).query)['id']
                ident = next(i for i in self.ids if variants[0] in {str(v['id']) for v in remap(json.loads((FIX/'cheese-options.json').read_text()), id_mapping(i))['productTypes']})
                packet['body'] = json.dumps(remap(json.loads((FIX/'cheese-options.json').read_text()), id_mapping(ident)))
            else: packet['body'] = self.html
        return packet
