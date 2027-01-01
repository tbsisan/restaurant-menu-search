"""Select a reproducible public location for a restaurant harvest, without changing its proxy."""
from functools import lru_cache
import json
import math
from pathlib import Path
import sys

DATA = Path(__file__).resolve().parents[1]
QUEUES = DATA / 'derived-untracked/harvest-queues'
PLACES = DATA / 'derived/downriver-restaurants.jsonl'
MILE_M = 1609.344


def valid_point(lat, lon):
    return all(type(v) in (int, float) and abs(v) <= limit for v, limit in ((lat, 90), (lon, 180)))


def distance_m(a, b):
    lat, lon, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2-lat)/2)**2 + math.cos(lat)*math.cos(lat2)*math.sin((lon2-lon)/2)**2
    return 12_742_000 * math.asin(min(1, math.sqrt(h)))


@lru_cache(maxsize=2)
def _public_addresses(path):
    if not path.exists():
        return {}
    places = {}
    with path.open(encoding='utf-8') as rows:
        for line in rows:
            row = json.loads(line)
            tags = row.get('tags') or {}
            if tags.get('amenity') not in ('restaurant', 'cafe', 'food_court', 'fast_food'):
                continue
            if not all(tags.get(k) for k in ('name', 'addr:housenumber', 'addr:street', 'addr:city')):
                continue
            point = row.get('lat'), row.get('lon')
            if valid_point(*point):
                street = f"{tags['addr:housenumber']} {tags['addr:street']}"
                places.setdefault(point, (street, tags['addr:city']))
    return places


@lru_cache(maxsize=2)
def _public_places(path):
    return tuple(_public_addresses(path))


def public_address(point):
    """Resolve only a known public restaurant pin, never a saved shopper address."""
    addresses = _public_addresses(PLACES)
    return addresses.get(point) or addresses.get(nearby_point(point, addresses))


def nearby_point(origin, places):
    # Skip co-located businesses. Use the public restaurant pin itself if sparse.
    ranked = ((distance_m(origin, p), p) for p in places)
    return min((pair for pair in ranked if 50 <= pair[0] <= MILE_M), default=(0, origin))[1]


@lru_cache(maxsize=2)
def _index(root):
    """The queue manifest retains coordinates omitted from the Markdown cohort."""
    index = {}
    for path in root.glob('*/queue-manifest.jsonl'):
        with path.open(encoding='utf-8') as rows:
            for line in rows:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    print(f'Ignoring unreadable queue row in {path.name} ({path.parent.name})',
                          file=sys.stderr)
                    continue
                point = row.get('latitude'), row.get('longitude')
                if not valid_point(*point):
                    continue
                # The queue writer replaces literal pipes in Markdown cells.
                name = (row.get('canonical_name') or '').replace('|', '-').casefold()
                city = (row.get('city') or '').casefold()
                for channel in (row.get('big3_channels') or []) + (row.get('direct_channels') or []):
                    if channel.get('channel') and channel.get('url') and name and city:
                        key = channel['channel'], name, city, channel['url']
                        index.setdefault(key, set()).add(point)
    return index


def restaurant_point(provider, target):
    if provider in ('grubhub', 'ubereats'):
        if not valid_point(target.latitude, target.longitude):
            raise ValueError('Invalid restaurant coordinates')
        return target.latitude, target.longitude
    url = target.doordash_url if provider == 'doordash' else target.ordering_url
    key = provider, (target.name or '').casefold(), (target.city or '').casefold(), url
    points = _index(QUEUES).get(key, set())
    return next(iter(points)) if len(points) == 1 else None


def location_flags(env, provider, target):
    """Set only the child worker's location policy and return its scraper arguments."""
    datacenter = env.get('CAMOUFOX_PROXY_KIND') in ('static', 'datacenter')
    if not datacenter and provider not in ('grubhub', 'ubereats'):
        return []
    point = restaurant_point(provider, target)
    if point is None:
        print(f'{provider}: no unique restaurant coordinates for {target.name}, {target.city}. '
              'Keeping configured proxy location.', file=sys.stderr)
        return []
    zone = getattr(target, 'timezone', None) or 'America/Detroit'
    if datacenter:
        point = nearby_point(point, _public_places(PLACES))
        env['CAMOUFOX_PROXY_GEO_MODE'] = env['CAMOFOX_PROXY_GEO_MODE'] = 'session-location'
    return ['--latitude', str(point[0]), '--longitude', str(point[1]), '--timezone', zone]
