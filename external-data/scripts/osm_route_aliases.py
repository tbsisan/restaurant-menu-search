"""Local road names and signed routes carried by the same OSM road segment."""
from functools import lru_cache
import math
import re

from restaurant_address_matching import parse_street


ROAD_EVIDENCE_METRES = 100


@lru_cache(maxsize=8192)
def route_number(name):
    match = re.fullmatch(r'(mi?|u\.?\s*s\.?)[\s-]*(?:(?:route|highway|hwy)\s+)?(\d+)', name, re.I)
    if match:
        return ('M-' if match[1].lower().startswith('m') else 'US-') + match[2]
    return ''


def road_key(street):
    route = route_number(street.name)
    return route or (street.name, street.street_type)


def collect_way(ways, element, tags, coords):
    if not tags.get('name') or not tags.get('ref') or not tags.get('highway') or tags['highway'].endswith('_link'):
        return
    refs = {route_number(ref.strip()) for ref in tags['ref'].split(';')} - {''}
    if not refs:
        return
    street = tags['name']
    key = road_key(parse_street(street))
    if isinstance(key, str):
        return  # This way has no independent street name.
    points = [coords.get(node.get('ref')) for node in element.iterfind('nd')]
    for a, b in zip(points, points[1:]):
        if a is None or b is None or a == b:
            continue
        for ref in refs:
            segment = (ref, street, element.get('id'), a, b)
            ways[key].append(segment)
            ways[ref].append(segment)


def attach_route_evidence(pois, ways):
    """Store the nearest actual tagged segment for each applicable route/name pair."""
    for poi in pois:
        address = parse_street(poi['street'], poi['city'])
        if not address.number:
            continue
        segments = ways.get(road_key(address), ())
        lat, lon = poi['lat'], poi['lon']
        lat_scale, lon_scale = 111195, 111195 * math.cos(math.radians(lat))
        lat_pad, lon_pad = ROAD_EVIDENCE_METRES / lat_scale, ROAD_EVIDENCE_METRES / lon_scale
        nearest = {}
        for ref, street, way_id, a, b in segments:
            if (lat < min(a[0], b[0]) - lat_pad or lat > max(a[0], b[0]) + lat_pad
                    or lon < min(a[1], b[1]) - lon_pad or lon > max(a[1], b[1]) + lon_pad):
                continue
            x, y = (lon - a[1]) * lon_scale, (lat - a[0]) * lat_scale
            dx, dy = (b[1] - a[1]) * lon_scale, (b[0] - a[0]) * lat_scale
            fraction = max(0, min(1, (x * dx + y * dy) / (dx * dx + dy * dy)))
            distance = math.hypot(x - fraction * dx, y - fraction * dy)
            key = ref, street
            if distance <= ROAD_EVIDENCE_METRES and (key not in nearest or (distance, way_id) < nearest[key]):
                nearest[key] = distance, way_id
        if nearest:
            poi['route_aliases'] = [
                {'route':ref, 'street':street, 'osm_way':way, 'distance_m':round(distance, 1)}
                for (ref, street), (distance, way) in sorted(nearest.items())]


def matching_route_evidence(left, right, aliases):
    for numbered, named in ((left, right), (right, left)):
        route = route_number(numbered.name)
        if not route or numbered.street_type or route_number(named.name):
            continue
        for alias in aliases:
            street = parse_street(alias['street'])
            if (alias['route'] == route and road_key(named) == road_key(street)
                    and not (street.direction and named.direction and street.direction != named.direction)):
                return alias
    return None
