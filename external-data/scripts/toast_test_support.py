"""Small synthetic complete inventories for tests unrelated to coverage failures."""
import copy
import json
import uuid


def inventory_snapshot(cards, url):
    cards = copy.deepcopy(cards)
    groups = {}
    for card in cards:
        if not isinstance(card, dict) or not card.get('item_id'):
            continue
        name = card.get('section') or 'Uncategorized'
        if name == 'Featured Items':
            card['section_id'] = None
            continue
        group_id = card.get('section_id') or str(uuid.uuid5(uuid.NAMESPACE_URL, name))
        group = groups.setdefault(group_id, {'@type': 'MenuSection', '@id': url.split('?')[0]+'#'+group_id,
                                           'name': name, 'hasMenuItem': []})
        group['hasMenuItem'].append({'@type': 'MenuItem', 'url': url.split('?')[0]+'/item-fixture_'+str(card['item_id'])})
    return {'source_url': url, 'cards': cards,
            'headings': [{'name': group['name'], 'section_id': key} for key, group in groups.items()],
            'jsonld': [json.dumps({'@type': 'Restaurant', '@id': url.split('?')[0],
                                  'hasMenu': {'@type': 'Menu', 'hasMenuSection': list(groups.values())}})],
            'signature': {'hasItemCard': bool(cards), 'hasFulfillmentPanel': True, 'hasToastAsset': True}}
