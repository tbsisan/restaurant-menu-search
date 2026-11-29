"""Shared restaurant address normalization and saved discovery lookup."""
import json
import re


def normalized_address(value):
    words = re.findall(r'[a-z0-9]+', value.casefold())
    aliases = {'road': 'rd', 'street': 'st', 'avenue': 'ave', 'highway': 'hwy',
               'boulevard': 'blvd', 'drive': 'dr', 'michigan': 'mi'}
    return ' '.join(aliases.get(word, word) for word in words)


def address_index(rows, data_dir):
    osm_ids = {str(row['osm_id']) for row in rows if row.get('osm_id')}
    overture_ids = {row['source_id'] for row in rows if row.get('source') == 'overture' and row.get('source_id')}
    addresses = {}
    for filename, wanted in (('downriver-restaurants.jsonl', osm_ids),
                             ('downriver-overture-restaurants.jsonl', overture_ids)):
        if not wanted:
            continue
        with (data_dir / 'derived' / filename).open() as handle:
            for line in handle:
                row = json.loads(line)
                key = str(row.get('id', ''))
                if key not in wanted or key in addresses:
                    continue
                tags = row.get('tags') or {}
                if tags.get('addr:housenumber') and tags.get('addr:street'):
                    addresses[key] = tags['addr:housenumber'] + ' ' + tags['addr:street']
                    continue
                choices = [item['freeform'] for item in (row.get('properties') or {}).get('addresses', [])
                           if item.get('freeform')]
                if len(choices) == 1:
                    addresses[key] = choices[0]
    return addresses
