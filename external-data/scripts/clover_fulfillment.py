"""Clover mode evidence and nearby public test addresses. No synthetic UI state."""
import json
import math
from pathlib import Path
import re

from menu_browser_interactions import InteractionError

MODES=('pickup','delivery')
CATALOG_ONLY_MODE='catalog_only'
ALL_MODES=(*MODES,CATALOG_ONLY_MODE)
ROOT=Path(__file__).resolve().parents[2]
ADDRESS_DATA=ROOT/'external-data/derived/downriver-restaurants.jsonl'


class FulfillmentError(InteractionError):
    """A requested service/address cannot be verified; changing proxies won't fix it."""


class OrderingUnavailable(FulfillmentError):
    """Clover explicitly reports that the merchant isn't taking online orders."""

    def __init__(self, banner, snapshot=None):
        super().__init__(banner)
        self.snapshot = snapshot


def listed_service_hours(snapshot, mode):
    """Use the requested service's weekly schedule even when ordering is disabled."""
    if snapshot is None:
        return []
    try:
        services = source_merchant(snapshot).get('services') or []
    except FulfillmentError:
        return []
    matching = [s.get('hours') for s in services if isinstance(s, dict) and s.get('type') == mode.upper()]
    if len(matching) != 1 or not isinstance(matching[0], dict):
        return []
    def clock(value):
        if isinstance(value, str) and re.fullmatch(r'\d{3,4}', value):
            padded = value.zfill(4)
            return padded[:2] + ':' + padded[2:]
        return None
    return [{'dayOfWeek':day.title(), 'opens':clock(span.get('start')), 'closes':clock(span.get('end'))}
            for day, spans in matching[0].items() if isinstance(spans, list)
            for span in spans if isinstance(span, dict)]


STATE_JS=r'''(() => {
 const visible=e=>{const r=e.getBoundingClientRect();return r.width>0&&r.height>0&&getComputedStyle(e).visibility!=='hidden'};
 const read=k=>{try{return JSON.parse(sessionStorage.getItem(k))}catch{return null}};
 const local=k=>{try{return JSON.parse(localStorage.getItem(k))}catch{return null}};
 const dialogs=[...document.querySelectorAll('[role="dialog"]')].filter(visible);
 const buttons=[...document.querySelectorAll('[data-testid="order-type-dropdown"]')].filter(visible);
 const cart=local('restaurantCart');
 const banner=[...document.querySelectorAll('[data-testid="not-accepting-order-banner"]')]
   .find(e=>visible(e)&&e.innerText.trim());
 return {url:location.href,labels:buttons.map(e=>e.getAttribute('aria-label')),
   ordering_banner:banner?.innerText.replace(/\s+/g,' ').trim().slice(0,600) || null,
   scheduled:read('scheduledTime'),delivery_address:local('deliveryAddress'),
   cart_items:Array.isArray(cart)?cart.map(e=>({key:e.key,id:e.value?.id,name:e.value?.name,quantity:e.value?.quantity})):[],
   cart_open:dialogs.some(d=>d.querySelector('button[aria-label="Close cart"]')),
   blocking_dialogs:dialogs.filter(d=>!d.querySelector('button[aria-label="Close cart"]')).map(d=>d.innerText.slice(0,600)),
   item_title:document.querySelector('[data-testid="item-modal-name"]')?.textContent.trim()||null,
   schedule_ready:dialogs.some(d=>!d.querySelector('[data-testid="item-modal-name"]')&&
      [...d.querySelectorAll('button')].some(b=>visible(b)&&!b.disabled&&b.innerText.trim()==='Schedule an order')&&
      d.querySelector('#scheduled_date_input')?.value&&d.querySelector('#scheduled_time_drop')?.value),
   address_open:!!document.querySelector('#delivery_address1_input'),
   rejected:!!document.querySelector('[data-testid="delivery-error-address-modal"]')||
      dialogs.some(d=>/delivery cannot be made|delivery is not available|unable to deliver/i.test(d.innerText))};
})()'''


def source_merchant(snapshot, merchant_id=None):
    from clover_catalog import decode_records, _walk, _resolve
    records=decode_records(snapshot['flight_scripts'])
    merchants=[_resolve(n['merchant'],records) for n in _walk(records)
        if isinstance(n.get('merchant'),dict) and n['merchant'].get('slug')]
    if merchant_id is not None:merchants=[m for m in merchants if m.get('id')==merchant_id]
    relevant=lambda m:{k:m.get(k) for k in ('id','services','address','name')}
    unique={json.dumps(relevant(m),sort_keys=True):m for m in merchants}
    if len(unique)!=1:raise FulfillmentError('Cannot identify Clover service configuration')
    return next(iter(unique.values()))


def ordering_banner(snapshot):
    state = snapshot.get('fulfillment_state')
    if isinstance(state, dict) and state.get('url') == snapshot.get('url'):
        text = state.get('ordering_banner')
        if isinstance(text, str) and text.strip():
            return text.strip()
    return None


def ordering_availability(snapshot, merchant_id=None):
    """Structured availability snapshot from one Clover observation, for flux tracking."""
    banner = ordering_banner(snapshot)
    merchant = source_merchant(snapshot, merchant_id)
    services = {
        service['type']: bool(service.get('enabled'))
        for service in (merchant.get('services') or [])
        if isinstance(service, dict) and isinstance(service.get('type'), str)
    }
    return {
        'status': 'not_accepting_orders' if banner else 'accepting_orders',
        'banner': banner,
        'services': services,
        'any_service_enabled': any(services.values()),
        'listed_pickup_hours': listed_service_hours(snapshot, 'pickup'),
    }


def verify(snapshot, merchant_id):
    """Rebuildable evidence from one browser observation; storage alone is insufficient."""
    state=snapshot.get('fulfillment_state')
    unknown={'mode':'unknown','verified':False}
    if not isinstance(state,dict):return unknown
    if state.get('url')!=snapshot.get('url') or ordering_banner(snapshot):return unknown
    if not state.get('cart_open') or state.get('blocking_dialogs') or state.get('rejected'):return unknown
    labels={'Order type In-store pickup':'pickup','Order type Delivery':'delivery'}
    values=state.get('labels')
    mode=labels.get(values[0]) if isinstance(values,list) and len(values)==1 else None
    scheduled=state.get('scheduled')
    if mode not in MODES or not isinstance(scheduled,dict) or scheduled.get('orderType')!=mode.upper():return unknown
    merchant=source_merchant(snapshot,merchant_id)
    services=[s for s in merchant.get('services',[]) if s.get('type')==mode.upper() and s.get('enabled') is True]
    if len(services)!=1 or not services[0].get('id') or not services[0].get('orderType',{}).get('id'):return unknown
    address=state.get('delivery_address') if mode=='delivery' else None
    if mode=='delivery' and (not isinstance(address,dict) or
        not all(isinstance(address.get(k),str) and address[k].strip() for k in ('address1','city','state','zip'))):return unknown
    return {'mode':mode,'verified':True,'method':'clover-visible-selector-and-service',
        'service_id':services[0]['id'],'order_type_id':services[0]['orderType']['id'],
        'ui_label':values[0],'scheduled':scheduled,'delivery_address':address}


def nearby_address(merchant, dataset=ADDRESS_DATA):
    """Pick a distinct, nearby restaurant's public address from the local OSM data."""
    address=merchant.get('address') or {}
    norm=lambda s:re.sub(r'[^a-z0-9]','',str(s).casefold())
    number=(address.get('address1') or '').split(' ',1)[0]
    rows=[json.loads(line) for line in Path(dataset).read_text().splitlines() if line.strip()]
    rows=[r for r in rows if all(isinstance(r.get(k),(int,float)) for k in ('lat','lon'))]
    origins=[r for r in rows if norm(r.get('tags',{}).get('addr:city'))==norm(address.get('city')) and
        norm(r.get('tags',{}).get('addr:housenumber'))==norm(number)]
    if len(origins)>1:
        origins=[r for r in origins if norm(r['tags'].get('name'))==norm(merchant.get('name'))]
    if len(origins)!=1:raise FulfillmentError('No unambiguous location for nearby delivery address; supply --delivery-address')
    origin=origins[0]
    def distance(row):
        lat1,lat2=map(math.radians,[origin['lat'],row['lat']]);dl=math.radians(row['lon']-origin['lon'])
        return 6371*2*math.asin(min(1,math.sqrt(math.sin((lat2-lat1)/2)**2+math.cos(lat1)*math.cos(lat2)*math.sin(dl/2)**2)))
    candidates=[]
    for row in rows:
        t=row.get('tags',{})
        if not all(t.get(k) for k in ('name','addr:housenumber','addr:street','addr:city')):continue
        if t.get('amenity') not in ('restaurant','fast_food','cafe','food_court'):continue
        if norm(t['addr:housenumber'])==norm(number) and norm(t['addr:city'])==norm(address.get('city')):continue
        km=distance(row)
        if .05<=km<=2:candidates.append((km,row))
    if not candidates:raise FulfillmentError('No nearby public address in local data; supply --delivery-address')
    km,row=min(candidates,key=lambda value:(value[0],str(value[1]['id'])))
    t=row['tags'];text=f"{t['addr:housenumber']} {t['addr:street']}, {t['addr:city']}, {t.get('addr:state','MI')} {t.get('addr:postcode','')}"
    return {'address':text.strip(),'method':'nearby-public-osm-restaurant','osm_id':row['id'],
            'name':t['name'],'distance_km':round(km,3)}


def autocomplete_choice(address,suggestions):
    """Require a unique house-number/city/postcode match, allowing road synonyms."""
    parts=address.split(',');house=re.match(r'\s*(\d+[A-Za-z-]*)\b',parts[0])
    postal=re.search(r'\b\d{5}\b',address)
    if not house or len(parts)<2 or not parts[1].strip():
        raise FulfillmentError('Delivery address must include a street number and city')
    number=house[1];city=parts[1].strip().casefold()
    matches=[i for i,text in enumerate(suggestions) if isinstance(text,str) and
        re.search(r'(?<!\w)'+re.escape(number)+r'(?!\d)',text,re.I) and city in text.casefold() and
        (postal is None or postal[0] in text)]
    if len(matches)!=1:raise FulfillmentError('No unique matching delivery address; refusing an unrelated autocomplete result')
    return matches[0]
