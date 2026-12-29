"""Parse BeyondMenu's served HTML; independently validate mounted inventory.

The browser supplies computed visibility, not catalog data. Completeness means
agreement with this restaurant's served document, including hidden categories;
it does not certify options, fulfillment or items absent from the source.
"""
import copy
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from beyondmenu_fulfillment import PUBLIC_STATE_JS, html_state
from menu_ratings import beyondmenu_restaurant_rating


class CatalogError(ValueError):
    """An invalid source, identity or unsupported catalog cannot be accepted."""


class CatalogNotReady(CatalogError):
    """The rendered inventory does not yet agree with the document."""


def clean(value):
    return ' '.join(str(value or '').split())


def restaurant_id(url):
    if not isinstance(url, str):
        raise CatalogError('Missing BeyondMenu restaurant URL')
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise CatalogError('Invalid BeyondMenu restaurant URL') from None
    match = re.fullmatch(r'/(\d+)/[^/]+/[^/]+\.aspx', parts.path, re.I)
    if (parts.scheme not in ('https', 'http') or parts.hostname not in ('www.beyondmenu.com', 'beyondmenu.com')
            or parts.username or parts.password or port not in (None, 80, 443) or not match):
        raise CatalogError('Unsupported BeyondMenu restaurant URL')
    return match[1]


def text(node):
    if node is None:
        return ''
    node = copy.copy(node)
    for icon in node.select('.material-icons, [class*="material-icons"], [class*="-spicy"]'):
        icon.decompose()
    return clean(node.get_text())


def stable_id(value, label):
    if not isinstance(value, str) or not re.fullmatch(r'[1-9]\d*', value):
        raise CatalogError('Missing or unsupported BeyondMenu ' + label + ' ID')
    return value


def price_fields(value):
    match = re.fullmatch(r'\$\s*((?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2})\s*(\+)?', value or '')
    return {'price_amount': match[1].replace(',', '') if match else None,
            'price_is_starting': bool(match and match[2])}


def _identity(values, requested_url):
    expected = restaurant_id(requested_url)
    for name in ('url', 'canonical_url', 'form_url', 'restaurant_url'):
        if not isinstance(values.get(name), str) or restaurant_id(values[name]) != expected:
            raise CatalogError('BeyondMenu restaurant identity mismatch: ' + name)
    name, cart_name, address = (clean(values.get(k)) for k in ('name', 'cart_name', 'address'))
    if not name or name != cart_name or not address:
        raise CatalogError('BeyondMenu restaurant name/address evidence is missing or inconsistent')
    return {'restaurant_id': expected, 'name': name, 'address': address,
            'canonical_url': values['canonical_url']}


def restaurant_identity(restaurant):
    """Only stable identity fields participate in source and rendered inventory checks."""
    return {key: restaurant[key] for key in ('restaurant_id', 'name', 'address', 'canonical_url')}


def parse_catalog(html, response_url, requested_url, *, observed_at=None, include_ratings=True):
    """Read IDs, fields and category membership from one complete document."""
    if not isinstance(html, str) or not re.search(r'</html\s*>', html, re.I):
        raise CatalogError('BeyondMenu source is not a complete HTML document')
    soup = BeautifulSoup(html, 'html.parser')
    canonical = soup.select('link[rel="canonical"]')
    forms, names = soup.select('form#form1'), soup.select('h1.sh-restaurantname')
    cart = soup.select('#cph_cartCtrl_hlRestaurantName')
    address = soup.select('.sh-address .sh-address-text')
    if any(len(nodes) != 1 for nodes in (canonical, forms, names, cart, address)):
        raise CatalogError('Unsupported BeyondMenu restaurant identity markup')
    identity = _identity({'url': response_url,
        'canonical_url': urljoin(response_url, canonical[0].get('href', '')),
        'form_url': urljoin(response_url, forms[0].get('action', '')),
        'restaurant_url': urljoin(response_url, cart[0].get('href', '')),
        'name': text(names[0]), 'cart_name': text(cart[0]), 'address': text(address[0])}, requested_url)
    if include_ratings:
        identity.update(beyondmenu_restaurant_rating(soup, observed_at))
    groups, items, seen = [], [], set()
    containers = soup.select('.menu-groupitem-wrapper')
    for group in containers:
        group_id = stable_id(group.get('data-group-id'), 'category')
        headings = group.select('.menu-groupheader-name')
        if len(headings) != 1 or not text(headings[0]) or any(g['section_id'] == group_id for g in groups):
            raise CatalogError('BeyondMenu category heading is missing or ambiguous')
        name = text(headings[0])
        header_ids = {node.get('data-group-id') for node in headings[0].select('[data-group-id]')}
        if header_ids != {group_id}:
            raise CatalogError('BeyondMenu category header ID disagrees with its container')
        members = []
        for card in group.select('.menu-item-link-wrapper'):
            anchors = card.select('a.menu-item-link[data-item-id]')
            if len(anchors) != 1:
                raise CatalogError('BeyondMenu card has no unique stable item ID')
            item_id = stable_id(anchors[0].get('data-item-id'), 'item')
            key = (group_id, item_id)
            if key in seen:
                raise CatalogError('Duplicate BeyondMenu item/category occurrence')
            seen.add(key)
            names = card.select('.menu-item-link-itemname')
            prices = card.select('[class*="menu-item-link-price"]')
            descriptions = card.select('.menu-item-link-itemdesc')
            if len(names) != 1 or not text(names[0]) or len(prices) > 1 or len(descriptions) > 1:
                raise CatalogError('Unsupported BeyondMenu item fields')
            price = (text(prices[0]) or None) if prices else None
            items.append({'item_id': item_id, 'section_id': group_id, 'section': name,
                'name': text(names[0]), 'description': text(descriptions[0]) if descriptions else '',
                'price': price, **price_fields(price),
                'is_spicy': bool(card.select_one('.menu-item-link-spicy'))})
            members.append(item_id)
        groups.append({'section_id': group_id, 'name': name, 'item_ids': members})
    if not items or len(items) != len(soup.select('.menu-item-link-wrapper')):
        raise CatalogError('BeyondMenu source inventory is empty or has orphaned menu cards')
    navigation = soup.select('.menu-group-link')
    index = [(stable_id(n.get('data-group-id'), 'navigation category'), text(n)) for n in navigation]
    expected = [(g['section_id'], g['name']) for g in groups]
    if not index or len(set(index)) != len(index) or set(index) != set(expected):
        raise CatalogError('BeyondMenu category navigation does not cover the source inventory')
    return {'restaurant': identity, 'sections': groups, 'items': items,'fulfillment_state':html_state(soup,response_url)}


def validate_rendered(catalog, snapshot, requested_url):
    """Cross-check every occurrence/field; attach actual browser visibility."""
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get('restaurant'), dict):
        raise CatalogError('Invalid BeyondMenu rendered snapshot')
    identity = _identity(snapshot['restaurant'], requested_url)
    if identity != restaurant_identity(catalog['restaurant']):
        raise CatalogError('BeyondMenu source/rendered restaurant identity disagrees')
    if type(snapshot.get('closed_now_visible')) is not bool:
        raise CatalogError('Cannot inspect BeyondMenu blocker state')
    if snapshot['closed_now_visible']:
        raise CatalogNotReady('BeyondMenu closed-now blocker is still visible')
    cards, headings, navigation = (snapshot.get(k) for k in ('items', 'sections', 'navigation'))
    if not all(isinstance(v, list) for v in (cards, headings, navigation)):
        raise CatalogError('Invalid BeyondMenu rendered inventory')
    rendered = {}
    for card in cards:
        if (not isinstance(card, dict) or type(card.get('is_displayed')) is not bool
                or type(card.get('is_spicy')) is not bool):
            raise CatalogError('Invalid BeyondMenu rendered card')
        key = (stable_id(card.get('section_id'), 'rendered category'), stable_id(card.get('item_id'), 'rendered item'))
        if key in rendered:
            raise CatalogNotReady('Duplicate rendered BeyondMenu item/category occurrence')
        rendered[key] = card
    expected = {(item['section_id'], item['item_id']) for item in catalog['items']}
    if set(rendered) != expected:
        raise CatalogNotReady('BeyondMenu source/rendered item membership differs '
                              f'(missing {len(expected-set(rendered))}, extra {len(set(rendered)-expected)})')
    groups = {}
    for group in headings:
        if not isinstance(group, dict) or type(group.get('is_displayed')) is not bool:
            raise CatalogError('Invalid BeyondMenu rendered category')
        key = stable_id(group.get('section_id'), 'rendered category')
        if key in groups:
            raise CatalogNotReady('Duplicate rendered BeyondMenu category')
        groups[key] = group
    if set(groups) != {g['section_id'] for g in catalog['sections']}:
        raise CatalogNotReady('BeyondMenu source/rendered categories differ')
    if (any(not isinstance(n, dict) or not isinstance(n.get('section_id'), str)
            or not isinstance(n.get('name'), str) for n in navigation)
            or len(navigation) != len(catalog['sections'])
            or {(n['section_id'], n['name']) for n in navigation} !=
               {(g['section_id'], g['name']) for g in catalog['sections']}):
        raise CatalogNotReady('BeyondMenu rendered category navigation differs')
    items = []
    for item in catalog['items']:
        actual = rendered[(item['section_id'], item['item_id'])]
        if any(actual.get(field) != item[field] for field in ('section', 'name', 'description', 'price', 'is_spicy')):
            raise CatalogNotReady('BeyondMenu source/rendered fields differ for item ' + item['item_id'])
        items.append({**item, 'is_displayed': actual['is_displayed']})
    sections = []
    for group in catalog['sections']:
        actual = groups[group['section_id']]
        if actual.get('name') != group['name']:
            raise CatalogNotReady('BeyondMenu source/rendered category names differ')
        sections.append({**group, 'is_displayed': actual['is_displayed']})
    return {'restaurant': dict(catalog['restaurant']), 'sections': sections, 'result': items,
        'inventory': {'scope': 'served_document', 'inventory_complete': True,
            'item_count': len({i['item_id'] for i in items}), 'item_occurrence_count': len(items),
            'category_count': len(sections), 'unpriced_item_ids': sorted({i['item_id'] for i in items if i['price'] is None}),
            'unparsed_price_item_ids': sorted({i['item_id'] for i in items if i['price'] and i['price_amount'] is None}),
            'validation': 'source_document_and_stable_rendered_inventory'}}


RENDERED_CATALOG_JS = r'''(() => {
  const clean = value => String(value || '').replace(/\s+/g,' ').trim();
  const text = el => {if(!el)return '';const copy=el.cloneNode(true);
    copy.querySelectorAll('.material-icons,[class*="material-icons"],[class*="-spicy"]').forEach(e=>e.remove());
    return clean(copy.textContent);};
  const visible = el => {if(!el)return false;const r=el.getBoundingClientRect(),s=getComputedStyle(el);
    return r.width>0 && r.height>0 && s.display!=='none' && !['hidden','collapse'].includes(s.visibility);};
  const groupOf = card => card.closest('.menu-groupitem-wrapper');
  const restaurantLink=document.querySelector('#cph_cartCtrl_hlRestaurantName');
  return {
    fulfillment_state:__FULFILLMENT__,
    restaurant:{url:location.href,canonical_url:document.querySelector('link[rel="canonical"]')?.href ?? null,
      form_url:document.querySelector('form#form1')?.action ?? null,
      restaurant_url:restaurantLink?.href ?? null,name:text(document.querySelector('h1.sh-restaurantname')),
      cart_name:text(restaurantLink),address:text(document.querySelector('.sh-address .sh-address-text'))},
    closed_now_visible:visible(document.querySelector('.oocnp-root')),
    navigation:[...document.querySelectorAll('.menu-group-link')].map(g=>({section_id:g.dataset.groupId ?? null,name:text(g)})),
    sections:[...document.querySelectorAll('.menu-groupitem-wrapper')].map(g=>({
      section_id:g.dataset.groupId ?? null,name:text(g.querySelector('.menu-groupheader-name')),is_displayed:visible(g)})),
    items:[...document.querySelectorAll('.menu-item-link-wrapper')].map(card=>({
      item_id:card.querySelector('a.menu-item-link')?.dataset.itemId ?? null,
      section_id:groupOf(card)?.dataset.groupId ?? null,
      section:text(groupOf(card)?.querySelector('.menu-groupheader-name')),
      name:text(card.querySelector('.menu-item-link-itemname')),
      description:text(card.querySelector('.menu-item-link-itemdesc')),
      price:text(card.querySelector('[class*="menu-item-link-price"]')) || null,
      is_spicy:!!card.querySelector('.menu-item-link-spicy'),is_displayed:visible(card)}))
  };
})()'''.replace('__FULFILLMENT__',PUBLIC_STATE_JS)
