#!/usr/bin/env python3
"""Conservative local candidate screening, not proof of absence from live OSM."""
import collections
import difflib
import hashlib
import html
import json
import math
from pathlib import Path
import re
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET

from extract_osm_restaurants import tags_for, is_restaurant, build_way_record
from restaurant_discovery_eligibility import overture_eligibility_reason

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'artifacts/overture-discovery-screen-current'
SOURCE_QUALITY_FILE = ROOT / 'external-data/menu-scraping/overture-source-quality-review.json'
OVERTURE = ROOT / 'external-data/derived/downriver-overture-restaurants.jsonl'
OSM = ROOT / 'external-data/derived/downriver-restaurants.jsonl'
RAW_OSM = ROOT / 'external-data/raw-untracked/downriver.xml'
ALIASES = {'road':'rd','street':'st','avenue':'ave','drive':'dr','boulevard':'blvd',
           'highway':'hwy','lane':'ln','court':'ct','parkway':'pkwy','north':'n',
           'south':'s','east':'e','west':'w'}


def normalized(value):
    value = html.unescape(value or '').replace('\u2019', "'").replace('\u2018', "'").replace("'", '').replace('&', ' and ')
    value = unicodedata.normalize('NFKD', value or '').encode('ascii', 'ignore').decode().casefold()
    return ' '.join(re.findall(r'[a-z0-9]+', value))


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


def street(value):
    result = []
    for token in normalized(value).split():
        if token in {'ste', 'suite', 'unit', 'apt'}:
            break
        result.append(ALIASES.get(token, token))
    return ' '.join(result)


def street_number(value):
    """Require an explicit leading house number; missing numbers never match."""
    tokens=street(value).split()
    if not tokens or not re.fullmatch(r'\d+[a-z]?',tokens[0]):
        return None
    # Do not silently collapse an already-tokenized numeric address range.
    if len(tokens)>1 and tokens[1].isdigit():
        return None
    return tokens[0]


def name_address_match_details(entry, other, metres):
    """All four user-selected conditions must hold for this local match."""
    target_name=name_fingerprint(entry['name'])
    target_street=street(entry['street'])
    other_street=street(other['street'])
    candidates=[name_fingerprint(n) for n in other['names']]
    name_similarity=max((difflib.SequenceMatcher(None,target_name,n).ratio()
                         for n in candidates if target_name and n),default=0)
    address_similarity=(difflib.SequenceMatcher(None,target_street,other_street).ratio()
                        if target_street and other_street else 0)
    number=street_number(target_street)
    same_number=number is not None and number==street_number(other_street)
    return {'matches':metres<500 and name_similarity>.75 and same_number and address_similarity>.90,
            'name_similarity':name_similarity,'address_similarity':address_similarity,
            'same_street_number':same_number,'street_number':number}


def distance(a, b):
    lat1, lon1, lat2, lon2 = map(math.radians, (a['lat'], a['lon'], b['lat'], b['lon']))
    return 6371000 * 2 * math.asin(min(1, math.sqrt(math.sin((lat2-lat1)/2)**2
        + math.cos(lat1)*math.cos(lat2)*math.sin((lon2-lon1)/2)**2)))


def osm_point(row):
    t = row['tags']; point = row.get('centroid') or row
    if point.get('lat') is None or point.get('lon') is None:
        return None
    names = [v for k in ('name','alt_name','old_name','official_name','short_name','brand')
             for v in t.get(k, '').split(';') if v]
    phones = [phone(t[k]) for k in ('phone','contact:phone') if t.get(k)]
    return {'id':str(row['id']), 'type':row['type'], 'name':t.get('name',''),
            'names':names, 'lat':point['lat'], 'lon':point['lon'],
            'food':bool(is_restaurant(t)), 'phones':phones,
            'street':street(' '.join(t.get(k,'') for k in ('addr:housenumber','addr:street'))),
            'websites':[t[k] for k in ('website','contact:website') if t.get(k)]}


def load_osm_index():
    inputs = {str(p.relative_to(ROOT)):hashlib.sha256(p.read_bytes()).hexdigest() for p in (OSM,RAW_OSM)}
    cache = OUT / 'osm-comparison-pois.jsonl'; receipt = OUT / 'osm-index.json'
    if cache.exists() and receipt.exists() and json.loads(receipt.read_text())['inputs'] == inputs:
        return [json.loads(l) for l in cache.read_text().splitlines()], inputs
    result = {}
    def retain(row):
        p = osm_point(row)
        if p is not None:
            result[(p['type'],p['id'])] = p
    coords = {}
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
            if is_restaurant(t) or (t.get('name') and any(k in t for k in
                ('amenity','shop','office','craft','tourism','leisure','healthcare','building'))):
                row,_=build_way_record(e,coords,t);retain(row)
            e.clear()
        elif e.tag in {'relation','bounds','meta','note'}:
            e.clear()
    # Curated names, geometry and manual-only entries take precedence.
    for row in map(json.loads,OSM.read_text().splitlines()):
        retain(row)
    rows=list(result.values());cache.write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in rows))
    receipt.write_text(json.dumps({'inputs':inputs,'poi_count':len(rows),'food_count':sum(r['food'] for r in rows)},indent=2)+'\n')
    return rows,inputs


def reason_for_nearby(entry, other, metres):
    if name_address_match_details(entry,other,metres)['matches']:
        return 'near_name_number_address_match'
    hosts=lambda urls:{(urllib.parse.urlsplit(u).hostname or '').removeprefix('www.') for u in urls}
    if metres <= 500 and (hosts(entry.get('websites',[])) & hosts(other['websites'])) - {'facebook.com','instagram.com',''}:
        return 'near_same_website_review'
    return None


def main():
    OUT.mkdir(parents=True,exist_ok=True)
    osm,inputs=load_osm_index();names=collections.defaultdict(list);fingerprints=collections.defaultdict(list);phones=collections.defaultdict(list);grid=collections.defaultdict(list)
    review_path=SOURCE_QUALITY_FILE
    reviews={r['id']:r for r in json.loads(review_path.read_text())} if review_path.exists() else {}
    for row in osm:
        for n in row['names']:
            names[normalized(n)].append(row)
            if name_fingerprint(n):fingerprints[name_fingerprint(n)].append(row)
        for p in row['phones']:
            if len(p)==10:phones[p].append(row)
        grid[(math.floor(row['lat']/.01),math.floor(row['lon']/.01))].append(row)
    candidates=[];screened=[]
    for f in map(json.loads,OVERTURE.read_text().splitlines()):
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
        why=None;matched=[]
        why=overture_eligibility_reason({**p,'id':f['id']}, reviews)
        if why is None and entry['brand']:why='branded_entry_not_in_this_trial'
        if why is None:
            matched=names.get(normalized(name),[])
            if matched:why='same_name_in_osm_conservative_exclusion'
        if why is None and name_fingerprint(name):
            matched=fingerprints.get(name_fingerprint(name),[])
            if matched:why='same_name_fingerprint_in_osm_review'
        if why is None:
            matched=[r for number in entry['phones'] for r in phones.get(phone(number),[])]
            if matched:why='same_phone_in_osm'
        nearby=[];cell=(math.floor(entry['lat']/.01),math.floor(entry['lon']/.01));comparison={**entry,'street':street(entry['street'])}
        if why is None:
            for x in range(cell[0]-2,cell[0]+3):
                for y in range(cell[1]-2,cell[1]+3):
                    for other in grid.get((x,y),[]):
                        metres=distance(entry,other)
                        if metres<=1500:nearby.append((metres,other))
            for metres,other in sorted(nearby,key=lambda r:r[0]):
                why=reason_for_nearby(comparison,other,metres)
                if why:matched=[other];break
        evidence={'source_id':entry['id'],'name':name,'reason':why or 'unmatched_candidate',
                  'osm_candidates':[{'id':r['id'],'type':r['type'],'name':r['name'],'distance_m':round(distance(entry,r),1)} for r in matched[:5]],
                  'nearest_osm_pois':[{'name':r['name'],'distance_m':round(m,1),'food':r['food']} for m,r in sorted(nearby,key=lambda r:r[0])[:3]]}
        if why=='near_name_number_address_match':
            evidence['match_details']=name_address_match_details(comparison,matched[0],distance(entry,matched[0]))
        screened.append(evidence)
        if why is None:candidates.append(entry)
    (OUT/'candidates.jsonl').write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in candidates))
    (OUT/'matching-decisions.jsonl').write_text(''.join(json.dumps(r,ensure_ascii=False)+'\n' for r in screened))
    summary={'status':'complete','inputs':{**inputs,str(OVERTURE.relative_to(ROOT)):hashlib.sha256(OVERTURE.read_bytes()).hexdigest()},
             'osm_pois_screened':len(osm),'overture_restaurant_records':len(screened),'unmatched_candidates':len(candidates),
             'decision_counts':dict(collections.Counter(r['reason'] for r in screened)),
             'interpretation':'Candidates surviving saved OSM identity screening, not proof of absence from live OSM. Proximity alone does not exclude a record.',
             'matcher_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
             'source_quality_review_sha256':hashlib.sha256(review_path.read_bytes()).hexdigest() if review_path.exists() else None,
             'policy':{'local_identity_rule':'all conditions required',
                       'distance_m_strictly_below':500,'name_similarity_strictly_above':.75,
                       'name_normalization':'generic ending words removed',
                       'same_explicit_street_number_required':True,
                       'address_similarity_strictly_above':.90,'website_radius_m':500,
                       'global_exact_name_fingerprint_and_phone_exclusions':True,
                       'unspecified_status':'potentially_operational; verify during discovery',
                       'country_scope':'US/Michigan; explicitly exclude Canadian metadata',
                       'source_quality_file':str(SOURCE_QUALITY_FILE.relative_to(ROOT))}}
    (OUT/'matching-summary.json').write_text(json.dumps(summary,indent=2)+'\n');print(json.dumps(summary),flush=True)


if __name__=='__main__':main()
