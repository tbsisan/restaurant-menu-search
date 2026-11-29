"""Read the public place fields carried by browser-loaded Maps search results."""
from __future__ import annotations

from datetime import date
import json
import re
from urllib.parse import urlsplit

MAX_SEARCH_PAYLOAD = 8 * 1024 * 1024
LISTING_KEY = re.compile(r'0x[0-9a-f]+:0x[0-9a-f]+', re.I)
RATING_LABEL = re.compile(r'^([1-5](?:\.\d+)?) stars?\s+([0-9,]+) reviews?$', re.I)
RATING_TEXT = re.compile(r'^([1-5](?:\.\d+)?)\s*\(([0-9,]+)\)$')
HOURS_STATUS = re.compile(
    r'^(?:Open(?: 24 hours)?|Closed|Closes soon|Opens soon|Temporarily closed|Permanently closed)'
    r'(?:\s*·.*)?$', re.I,
)
ORDER_ACTIONS = {'order online','order pickup','order delivery'}


def at(value, *indices):
    for index in indices:
        if not isinstance(value, list) or len(value) <= index:
            return None
        value = value[index]
    return value


def text(value):
    return (value.strip() or None) if isinstance(value, str) else None


def text_items(values):
    return [item for value in values if (item := text(value))] if isinstance(values,list) else []


def opening_hours(rows):
    """Keep Google's dates and display intervals, including holidays and overnight text."""
    hours = []
    for row in rows if isinstance(rows,list) else ():
        day, parts = text(at(row,0)), at(row,2)
        if not day or not isinstance(parts,list) or len(parts) != 3 or any(type(x) is not int for x in parts):
            continue
        try:
            day_date = date(*parts).isoformat()
        except ValueError:
            continue
        raw_intervals = at(row,3)
        intervals = [label for interval in raw_intervals if (label := text(at(interval,0)))] if isinstance(raw_intervals,list) else []
        if intervals:
            hours.append({'date':day_date,'day':day,'intervals':intervals})
    return hours or None


def public_website(value):
    url = text(value)
    if not url:
        return None
    try:
        parsed = urlsplit(url)
        if parsed.scheme in ('http','https') and parsed.hostname and parsed.username is None:
            return url
    except ValueError:
        pass
    return None


def has_order_action(values):
    for value in values if isinstance(values,list) else ():
        if isinstance(value,str) and value.strip().casefold() in ORDER_ACTIONS:
            return True
        if isinstance(value,list) and has_order_action(value):
            return True
    return False


def projected_place(row):
    score = at(row,4,7)
    count = at(row,4,8)
    place_id = text(at(row,78)) or text(at(row,227,0,4))
    return {
        'rating':score if type(score) in (float,int) and 1 <= score <= 5 else None,
        'review_count':count if type(count) is int and count >= 0 else None,
        'hours_status':text(at(row,203,1,4,0)),
        'opening_hours':opening_hours(at(row,203,0)),
        'timezone':text(at(row,30)),
        'address':text(at(row,39)),
        'categories':text_items(at(row,13)) or None,
        'phone':text(at(row,178,0,3)) or text(at(row,178,0,0)),
        'website':public_website(at(row,7,0)),
        'google_place_id':place_id if place_id and re.fullmatch(r'ChI[\w-]+',place_id) else None,
        'has_ordering_action':has_order_action(at(row,75)) or None,
    }


def maps_json(body):
    if len(body) > MAX_SEARCH_PAYLOAD:
        return None
    if body.startswith(b")]}'"):
        body = body.partition(b'\n')[2]
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        return None


def place_from_preview(body, expected_key):
    """Validate the exact pin identity before recording a hover as successful."""
    row = at(maps_json(body),6)
    key, name = text(at(row,10)), text(at(row,11))
    lat, lon = at(row,9,2), at(row,9,3)
    if (not key or not LISTING_KEY.fullmatch(key) or key.lower() != expected_key or not name
            or type(lat) not in (float,int) or not -90 <= lat <= 90
            or type(lon) not in (float,int) or not -180 <= lon <= 180):
        return None
    return {'key':key.lower(), 'name':name, 'point':[lat,lon], **projected_place(row),
            'description':text(at(row,154,0,0))}


def places_from_search(body):
    """Project the observed results block. Unknown shapes fall back to the cards."""
    results = at(maps_json(body),64)
    if not isinstance(results,list):
        return {}
    places = {}
    pending = [results]
    while pending:
        row = pending.pop()
        key, name, lat, lon = at(row,10), at(row,11), at(row,9,2), at(row,9,3)
        if (isinstance(key,str) and LISTING_KEY.fullmatch(key) and text(name)
                and type(lat) in (float,int) and -90 <= lat <= 90
                and type(lon) in (float,int) and -180 <= lon <= 180):
            place = places.setdefault(key.lower(),{})
            for field,value in projected_place(row).items():
                if value is not None:
                    place.setdefault(field,value)
        else:
            pending.extend(value for value in reversed(row) if isinstance(value,list))
    return places


def card_rating(lines, label):
    if label and (match := RATING_LABEL.fullmatch(label)):
        return float(match[1]), int(match[2].replace(',',''))
    for line in lines:
        if line.casefold() == 'no reviews':
            return None, 0
        if match := RATING_TEXT.fullmatch(line):
            return float(match[1]), int(match[2].replace(',',''))
    return None, None


def enrich_card(card, places):
    output = card.copy()
    label = output.pop('rating_label',None)
    lines = output.get('text',[])
    key = (output.get('key') or '').lower()
    place = places.get(key,{})
    rating, count = card_rating(lines,label)
    hours = next((line for line in lines if HOURS_STATUS.fullmatch(line)),None)
    output.update({field:place.get(field) for field in (
        'opening_hours','timezone','address','categories','phone','website','google_place_id',
    )})
    output.update(
        rating=(rating if rating is not None or count == 0 else place.get('rating')),
        review_count=count if count is not None else place.get('review_count'),
        hours_status=hours or place.get('hours_status'),
        has_ordering_action=bool(place.get('has_ordering_action') or has_order_action(lines)),
    )
    return output
