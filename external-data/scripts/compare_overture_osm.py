#!/usr/bin/env python3
"""Conservative local candidate screening, not proof of absence from live OSM."""
import collections
import hashlib
import json
import math
from pathlib import Path
import re
import urllib.parse
import xml.etree.ElementTree as ET

from extract_osm_restaurants import tags_for, is_restaurant, build_way_record
from restaurant_discovery_eligibility import overture_eligibility_reason
import restaurant_name_matching as name_matching
import restaurant_address_matching as address_matching
import osm_route_aliases

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'artifacts/overture-discovery-screen-current'
SOURCE_QUALITY_FILE = ROOT / 'external-data/menu-scraping/overture-source-quality-review.json'
OVERTURE = ROOT / 'external-data/derived/downriver-overture-restaurants.jsonl'
OSM = ROOT / 'external-data/derived/downriver-restaurants.jsonl'
RAW_OSM = ROOT / 'external-data/raw-untracked/downriver.xml'
# Includes numbered-road evidence from ways close to each addressed POI.
INDEX_VERSION = 3
CLOSE_PIN_METRES = 25
MAX_RARE_WORD_LISTINGS = 5
SUFFIX_NAME_THRESHOLD = .90


def normalized(value):
    return ' '.join(name_matching.name_words(value))


def name_fingerprint(value):
    """Remove generic ending words, preserving words inside the actual name."""
    generic = {'the','and','restaurant','restaurants','pizza','pizzeria','cafe','bar',
               'grill','grille','llc','inc','company','corp','corporation'}
    tokens=normalized(value).split()
    while tokens and tokens[-1] in generic:
        tokens.pop()
    return ' '.join(tokens)


def phone(value):
    digits = re.sub(r'\D', '', value or '')
    return digits[1:] if len(digits) == 11 and digits.startswith('1') else digits


def valid_phones(values):
    return {p for p in map(phone, values) if len(p) == 10}


def repeated_phones(rows):
    counts = collections.Counter(n for row in rows for n in valid_phones(row))
    return {n for n, count in counts.items() if count > 1}


def website_pages(urls):
    """Compare full pages, preserving branch paths, query strings and fragments."""
    pages = set()
    for url in urls:
        page = urllib.parse.urlsplit(url or '')
        if page.scheme in {'http', 'https'} and page.hostname:
            host = page.netloc.lower().removeprefix('www.')
            if host in {'facebook.com', 'instagram.com', 'google.com'} and not page.path.strip('/'):
                continue
            pages.add(urllib.parse.urlunsplit(('', host, page.path.rstrip('/'), page.query, page.fragment)))
    return pages


def corroborated_current_name(entry, other, metres):
    """Look for continuity of the current business after its address and branch phone agree."""
    left, right = entry['name'], other.get('name', '')
    comparison = name_matching.compare_names(left, right, entry.get('city', ''))
    a, b = name_matching.name_words(left), name_matching.name_words(right)
    pages = sorted(website_pages(entry.get('websites', [])) & website_pages(other.get('websites', [])))
    signals = {}
    if comparison.exact:
        signals['equivalent_current_names'] = True
    elif comparison.typo and len(a) == len(b) and [(x, y) for x, y in zip(a, b) if x != y] == [comparison.typo]:
        signals['single_spelling_difference'] = comparison.typo
    elif comparison.anchor and (metres <= CLOSE_PIN_METRES or comparison.matches or pages):
        signals['shared_distinctive_word'] = comparison.anchor
    if signals and pages:
        signals['same_website_page'] = pages[0]
    return signals


def name_address_match_details(entry, other, metres, shared_numbers=frozenset(), *, ambiguous_primary=False):
    target = name_fingerprint(entry['name'])
    city = entry.get('city', '')
    current_names = other.get('current_names', other['names'])
    comparison = max((name_matching.compare_names(target, name_fingerprint(n), city)
                      for n in current_names if target and n), key=lambda match: match.agreement,
                     default=name_matching.NameComparison(0))
    # These rule thresholds were chosen on text agreement.
    similarity = comparison.agreement
    address = address_matching.compare_streets(entry['street'], other['street'], city=city)
    target_phones = valid_phones([*entry.get('phones', []), entry.get('phone', '')])
    other_phones = valid_phones(other.get('phones', []))
    common_phones = target_phones & other_phones
    same_phone = bool(common_phones - shared_numbers)
    other_city = other.get('city', '')
    city_conflict = bool(city and other_city and not re.fullmatch(
        address_matching.locality_pattern(city), other_city, re.I))
    conflicts = address.conflicting + (('city',) if city_conflict else ())
    reason = None
    rare_word, rare_count = '', 0
    primary_score = None
    route_evidence = None
    corroboration = {}
    numbered_street = {'number', 'name'}.issubset(address.agreed)
    if metres < 500 and not conflicts:
        if similarity > .75:
            if address.supports_branch(same_phone=same_phone):
                reason = 'near_name_number_address_match'
            elif same_phone:
                reason = 'near_name_phone_match'
        if reason is None and same_phone and numbered_street and not address.missing and other.get('food'):
            corroboration = corroborated_current_name(entry, other, metres)
            if corroboration:
                reason = 'near_corroborated_branch_match'
    if metres <= CLOSE_PIN_METRES and reason is None:
        primary = other.get('name', '')
        primary_key = normalized(primary)
        exact_primary = bool(primary_key) and primary_key == normalized(entry['name'])
        phone_conflict = bool(target_phones and other_phones and not common_phones)
        identical_food_listing = exact_primary and other.get('food') and not ambiguous_primary and not phone_conflict
        if (conflicts == ('city',) and numbered_street and not address.missing
                and exact_primary and same_phone):
            reason = 'near_phone_city_variant_match'
        elif (conflicts == ('street_type',) and not address.missing and numbered_street
              and (same_phone or identical_food_listing)):
            primary_score = name_matching.compare_names(entry['name'], primary, city).agreement
            if same_phone and primary_score >= SUFFIX_NAME_THRESHOLD:
                reason = 'near_phone_street_type_variant_match'
            elif identical_food_listing:
                reason = 'near_exact_name_street_type_variant_match'
        elif (conflicts == ('name',) and 'number' in address.agreed and 'unit' not in address.missing
              and identical_food_listing and other.get('route_aliases')):
            route_evidence = osm_route_aliases.matching_route_evidence(
                address_matching.parse_street(entry['street'], city),
                address_matching.parse_street(other['street'], other_city), other['route_aliases'])
            if route_evidence:
                reason = 'near_numbered_route_match'
        elif not conflicts and not numbered_street and identical_food_listing:
            rare_word, rare_count = name_matching.rare_local_name_word(target, city, MAX_RARE_WORD_LISTINGS)
            if rare_word:
                reason = 'near_rare_primary_name_match'
    evidence = {
        'matches': reason is not None, 'match_reason': reason,
        'name_similarity': similarity, 'same_branch_phone': same_phone,
        'shared_phone_only': bool(common_phones) and not same_phone,
        'same_street_number': 'number' in address.agreed,
        'street_number': address_matching.parse_street(entry['street'], city).number or None,
        'address_agreed': address.agreed, 'address_missing': address.missing,
        'address_conflicting': conflicts, 'source_street': entry['street'], 'osm_street': other['street'],
        'source_city': city, 'osm_city': other_city,
    }
    if primary_score is not None:
        evidence['primary_name_similarity'] = primary_score
    if comparison.typo:
        evidence['spelling_variant'] = comparison.typo
    if rare_word:
        evidence.update(rare_word=rare_word, rare_word_listings=rare_count, close_primary_name_competitor=False)
    if ambiguous_primary:
        evidence['close_primary_name_competitor'] = True
    if address.letter_as_unit:
        evidence['house_letter_matches_explicit_unit'] = True
    if route_evidence:
        evidence['route_evidence'] = route_evidence
    if corroboration:
        evidence['current_name_corroboration'] = corroboration
    return evidence


def distance(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (a['lat'], a['lon'], b['lat'], b['lon']))
    return 6371000 * 2 * math.asin(min(1, math.sqrt(math.sin((lat2-lat1)/2)**2
        + math.cos(lat1)*math.cos(lat2)*math.sin((lon2-lon1)/2)**2)))


def osm_point(row):
    t = row['tags']; point = row.get('centroid') or row
    if point.get('lat') is None or point.get('lon') is None:
        return None
    current_names = [v for k in ('name','alt_name','official_name','short_name')
                     for v in t.get(k, '').split(';') if v]
    # Retain former names and brands for inspection. They can be a predecessor
    # at this address or the brand of a counter inside a larger business.
    names = current_names + [v for k in ('old_name','brand') for v in t.get(k, '').split(';') if v]
    phones = [phone(t[k]) for k in ('phone','contact:phone') if t.get(k)]
    poi = {'id':str(row['id']), 'type':row['type'], 'name':t.get('name',''),
            'names':names, 'lat':point['lat'], 'lon':point['lon'],
            'food':bool(is_restaurant(t)), 'phones':phones,
            'city': t.get('addr:city', ''),
            'street': (' '.join(t.get(k,'') for k in ('addr:housenumber','addr:street')).strip()
                       + (' Unit ' + t['addr:unit'] if t.get('addr:unit') else '')),
            'websites':[t[k] for k in ('website','contact:website') if t.get(k)]}
    if set(names) != set(current_names):
        poi['current_names'] = current_names
    return poi


def load_osm_index():
    inputs = {str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in (OSM,RAW_OSM)}
    cache = OUT / 'osm-comparison-pois.jsonl'; receipt = OUT / 'osm-index.json'
    metadata = json.loads(receipt.read_text()) if receipt.exists() else {}
    if cache.exists() and metadata.get('version') == INDEX_VERSION and metadata.get('inputs') == inputs:
        return [json.loads(l) for l in cache.read_text().splitlines()], inputs
    result = {}
    def retain(row):
        p = osm_point(row)
        if p is not None:
            result[(p['type'],p['id'])] = p
    coords = {}
    roads = collections.defaultdict(list)
    for _, e in ET.iterparse(RAW_OSM, events=('end',)):
        if e.tag == 'node':
            t = tags_for(e); i=e.get('id');lat=e.get('lat');lon=e.get('lon')
            if lat is not None and lon is not None:
                coords[i] = (float(lat),float(lon))
                if is_restaurant(t) or (t.get('name') and any(k in t for k in
                    ('amenity','shop','office','craft','tourism','leisure','healthcare','building'))):
                    retain({'id':i,'type':'node','lat':float(lat),'lon':float(lon),'tags':t})
            e.clear()
        elif e.tag == 'way':
            t=tags_for(e)
            osm_route_aliases.collect_way(roads, e, t, coords)
            if is_restaurant(t) or (t.get('name') and any(k in t for k in
                ('amenity','shop','office','craft','tourism','leisure','healthcare','building'))):
                row,_=build_way_record(e,coords,t);retain(row)
            e.clear()
        elif e.tag in {'relation','bounds','meta','note'}:
            e.clear()
    # Curated names, geometry and manual-only entries take precedence.
    for row in map(json.loads,OSM.read_text().splitlines()):
        retain(row)
    rows=list(result.values())
    osm_route_aliases.attach_route_evidence(rows, roads)
    cache.write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in rows))
    receipt.write_text(json.dumps({'version':INDEX_VERSION,'inputs':inputs,'poi_count':len(rows),'food_count':sum(r['food'] for r in rows)},indent=2)+'\n')
    return rows,inputs


def reason_for_nearby(entry, other, metres, details=None):
    if metres > 500:
        return None
    if details is None:
        details = name_address_match_details(entry, other, metres)
    if details['matches']:
        return details['match_reason']
    if details['same_branch_phone'] and details['name_similarity'] > .75 and details['address_conflicting']:
        return 'near_phone_address_conflict_review'
    if (metres <= CLOSE_PIN_METRES and details['same_branch_phone'] and not details['address_conflicting']
            and {'number', 'name'}.issubset(details['address_agreed'])
            and details['name_similarity'] >= name_matching.NAME_THRESHOLD):
        return 'near_phone_name_variant_review'
    hosts = lambda urls: {(urllib.parse.urlsplit(u).hostname or '').removeprefix('www.') for u in urls}
    if (hosts(entry.get('websites', [])) & hosts(other['websites'])) - {'facebook.com', 'instagram.com', ''}:
        return 'near_same_website_review'
    if metres < 500 and details['name_similarity'] == 1:
        return ('near_name_address_conflict_review' if details['address_conflicting']
                else 'near_name_incomplete_address_review')
    return None


CLOSE_PIN_MATCHES = {'near_rare_primary_name_match', 'near_phone_street_type_variant_match',
                     'near_exact_name_street_type_variant_match', 'near_phone_city_variant_match',
                     'near_numbered_route_match'}
CONFIRMED = {'near_name_number_address_match', 'near_name_phone_match', 'near_corroborated_branch_match'} | CLOSE_PIN_MATCHES


def screen_branch(entry, nearby, shared_numbers=frozenset(), same_name_sources=()):
    """Prefer confirmed branch evidence. Keep ambiguous neighbors available for discovery."""
    review = None
    best_match = None
    best_rank = None
    nearby = sorted(nearby, key=lambda pair: pair[0])
    primary = normalized(entry['name'])
    close_names = [row for metres, row in nearby if metres <= CLOSE_PIN_METRES and normalized(row.get('name')) == primary]
    ambiguous = (len(close_names) > 1 or (len(close_names) == 1 and
                 sum(distance(source, close_names[0]) <= CLOSE_PIN_METRES for source in same_name_sources) > 1))
    for metres, other in nearby:
        if metres > 500:
            break
        details = name_address_match_details(entry, other, metres, shared_numbers, ambiguous_primary=ambiguous)
        reason = reason_for_nearby(entry, other, metres, details)
        if reason in CONFIRMED:
            # An exact address and a branch-specific phone outweigh a closer name-only neighbor.
            full_address_and_phone = (details['same_branch_phone'] and not details['address_conflicting']
                                      and not details['address_missing']
                                      and {'number', 'name'}.issubset(details['address_agreed']))
            rank = (full_address_and_phone, reason not in CLOSE_PIN_MATCHES)
            if best_rank is None or rank > best_rank:
                best_rank, best_match = rank, (reason, [other], details)
        elif reason and review is None:
            review = (reason, [other], details)
    return best_match or review or (None, [], None)


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    osm,inputs=load_osm_index()
    grid=collections.defaultdict(list)
    review_path=SOURCE_QUALITY_FILE
    reviews={r['id']:r for r in json.loads(review_path.read_text())} if review_path.exists() else {}
    for row in osm:
        grid[(math.floor(row['lat']/.01),math.floor(row['lon']/.01))].append(row)
    candidates=[];screened=[]
    features = [json.loads(line) for line in OVERTURE.read_text().splitlines()]
    shared_numbers = repeated_phones(p['phones'] for p in osm) | repeated_phones(
        f['properties'].get('phones') or [] for f in features)
    source_locations = collections.defaultdict(list)
    for feature in features:
        primary = (feature['properties'].get('names') or {}).get('primary')
        lon, lat = feature['geometry']['coordinates'][:2]
        source_locations[normalized(primary)].append({'lat':lat, 'lon':lon})
    for f in features:
        p=f['properties'];a=(p.get('addresses') or [{}])[0];name=(p.get('names') or {}).get('primary') or ''
        entry={'id':f['id'],'name':name,'city':a.get('locality') or '', 'street':a.get('freeform') or '',
               'phone':next(iter(p.get('phones') or []),''),'phones':p.get('phones') or [],
               'brand':((p.get('brand') or {}).get('names') or {}).get('primary') or '',
               'lat':f['geometry']['coordinates'][1],'lon':f['geometry']['coordinates'][0],
               'websites':p.get('websites') or [],'source':'overture','source_id':f['id'],
               'source_release':'2026-10-21.0','confidence':p.get('confidence'),'chain':False}
        entry['source_operating_status'] = p.get('operating_status')
        entry['country'] = a.get('country')
        entry['region'] = a.get('region')
        entry['discovery_status_assumption'] = ('potentially_operational' if not p.get('operating_status')
                                                  else 'source_' + p['operating_status'])
        why=overture_eligibility_reason({**p,'id':f['id']}, reviews)
        if why is None and entry['brand']:why='branded_entry_not_in_this_trial'
        eligible = why is None
        nearby, matched, details = [], [], None
        cell=(math.floor(entry['lat']/.01), math.floor(entry['lon']/.01))
        if eligible:
            for x in range(cell[0]-2,cell[0]+3):
                for y in range(cell[1]-2,cell[1]+3):
                    for other in grid.get((x,y),[]):
                        metres=distance(entry,other)
                        if metres<=1500:nearby.append((metres,other))
            why, matched, details = screen_branch(entry, nearby, shared_numbers, source_locations[normalized(name)])
        evidence={'source_id':entry['id'],'name':name,'reason':why or 'unmatched_candidate',
                  'osm_candidates':[{'id':r['id'],'type':r['type'],'name':r['name'],'distance_m':round(distance(entry,r),1)} for r in matched[:5]],
                  'nearest_osm_pois':[{'name':r['name'],'distance_m':round(m,1),'food':r['food']} for m,r in sorted(nearby,key=lambda r:r[0])[:3]]}
        if details is not None:
            evidence['match_details'] = details
        screened.append(evidence)
        if eligible and why not in CONFIRMED:candidates.append(entry)
    (OUT/'candidates.jsonl').write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in candidates))
    (OUT/'matching-decisions.jsonl').write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in screened))
    summary={'status':'complete','inputs':{**inputs,str(OVERTURE.relative_to(ROOT)):hashlib.sha256(OVERTURE.read_bytes()).hexdigest()},
             'osm_pois_screened':len(osm),'overture_restaurant_records':len(screened),'unmatched_candidates':len(candidates),
             'decision_counts':dict(collections.Counter(r['reason'] for r in screened)),
             'interpretation':'Candidates surviving saved OSM identity screening, not proof of absence from live OSM. Proximity alone does not exclude a record.',
             'matcher_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
             'address_scorer_sha256':hashlib.sha256(Path(address_matching.__file__).read_bytes()).hexdigest(),
             'route_evidence_code_sha256':hashlib.sha256(Path(osm_route_aliases.__file__).read_bytes()).hexdigest(),
             'name_scorer_sha256':hashlib.sha256(Path(name_matching.__file__).read_bytes()).hexdigest(),
             'name_frequencies_sha256':hashlib.sha256(name_matching.FREQUENCIES.read_bytes()).hexdigest(),
             'source_quality_review_sha256':hashlib.sha256(review_path.read_bytes()).hexdigest() if review_path.exists() else None,
             'policy':{'local_identity_rule':'one of the documented branch evidence rules',
                       'distance_m_strictly_below':500,'name_similarity_strictly_above':.75,
                       'name_threshold_scope':'ordinary name-plus-address or name-plus-phone rule',
                       'name_normalization':'generic ending words removed, then weighted restaurant name comparison',
                       'branch_evidence':'compatible numbered street or matching phone unique in each catalog without an address conflict',
                       'corroborated_branch_rule':'matching numbered address without one-sided or conflicting components, unique shared phone, food POI and corroborating current business name; exact or single-spelling names qualify, or a shared distinctive word with close pins, ordinary name support or the same website page',
                       'omitted_direction_or_type':'requires matching phone',
                       'close_pin_max_m':CLOSE_PIN_METRES,
                       'rare_name_rule':'identical primary names with no competing same-name pin within the close radius in either catalog, food POI, incomplete street identity, no conflicting address or phone',
                       'rare_word_local_listings_max':MAX_RARE_WORD_LISTINGS,
                       'street_type_conflict_rule':'close pins and matching house and street name, plus a strong primary name and unique shared phone or an unambiguous identical food name with no conflicting phone',
                       'street_type_conflict_primary_name_min':SUFFIX_NAME_THRESHOLD,
                       'city_conflict_rule':'close pins, identical primary name, complete matching street and unique shared phone',
                       'numbered_route_rule':'close pins, unambiguous exact food name, agreeing house number, observed local OSM route and street name',
                       'max_road_evidence_distance_m':osm_route_aliases.ROAD_EVIDENCE_METRES,
                       'website_review_radius_m':500, 'review_cases_remain_candidates':True,
                       'unspecified_status':'potentially_operational; verify during discovery',
                       'country_scope':'US/Michigan; explicitly exclude Canadian metadata',
                       'source_quality_file':str(SOURCE_QUALITY_FILE.relative_to(ROOT))}}
    (OUT/'matching-summary.json').write_text(json.dumps(summary,indent=2)+'\n');print(json.dumps(summary),flush=True)


if __name__=='__main__':main()
