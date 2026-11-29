"""Allset GraphQL identity and pickup capture contract."""
from datetime import datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
import hashlib,json,math,re

SCHEMA='allset_graphql_v1'
ENDPOINT='https://graphql.allsetnow.com/graphql'
QUERY_DIR=Path(__file__).with_name('allset_queries')

class AllsetError(ValueError):
    def __init__(self,code):self.code=code;super().__init__(code)

def now():return datetime.now(timezone.utc).isoformat()
def digest(value):return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()).hexdigest()
def identifier(value):
    if isinstance(value,bool) or not re.fullmatch(r'[1-9][0-9]*',str(value)):raise AllsetError('unsupported_identifier')
    return str(value)
def canonical_url(value):
    p=urlsplit(value)
    if p.scheme!='https' or p.hostname not in ('allsetnow.com','www.allsetnow.com') or p.username or p.password or p.port or not re.fullmatch(r'/restaurant/[A-Za-z0-9_-]+/?',p.path):raise AllsetError('unsupported_restaurant_url')
    return 'https://allsetnow.com'+p.path.rstrip('/')
def instant(value):
    try:
        dt=datetime.fromisoformat(value)
        if dt.utcoffset() is None:raise ValueError()
        return dt
    except (TypeError,ValueError):raise AllsetError('invalid_timestamp') from None

def require_supported(mode='pickup',schema=SCHEMA,pickup_at=None):
    if mode!='pickup':raise AllsetError('unsupported_order_mode')
    if schema!=SCHEMA:raise AllsetError('unsupported_source_schema')
    if pickup_at not in (None,'asap'):raise AllsetError('unsupported_scheduled_pickup')
def validate_context(c):
    if not isinstance(c,dict):raise AllsetError('invalid_context')
    require_supported(c.get('order_mode'),c.get('source_schema'),c.get('pickup_at'))
    if c.get('source_url')!=canonical_url(c['source_url']) or c.get('schedule')!={'kind':'asap'} or c.get('currency')!='USD':raise AllsetError('invalid_context')
    identifier(c.get('restaurant_id'));identifier(c.get('menu_id'))
    try:ZoneInfo(c['timezone'])
    except (KeyError,ValueError):raise AllsetError('invalid_timezone') from None
    return c

def fresh(stamp,hours=24,clock=None):
    if type(hours) not in (int,float) or not math.isfinite(hours) or hours<=0:raise AllsetError('invalid_freshness_policy')
    return timedelta(0)<=(clock or datetime.now(timezone.utc))-instant(stamp)<=timedelta(hours=hours)

def request_payload(operation,ident):
    if operation=='GetMenusByRestaurantId':name='menu';variables={'restId':identifier(ident)}
    elif operation=='GetProductById':name='product';variables={'productId':identifier(ident)}
    else:raise AllsetError('unsupported_graphql_operation')
    return {'operationName':operation,'variables':variables,'query':(QUERY_DIR/(name+'.graphql')).read_text()}

def response_body(packet,operation,ident):
    if packet.get('requested_url')!=ENDPOINT or packet.get('url')!=ENDPOINT or packet.get('method')!='POST':raise AllsetError('response_destination_mismatch')
    if packet.get('operation')!=operation or packet.get('variables')!=request_payload(operation,ident)['variables']:raise AllsetError('response_request_scope_mismatch')
    if packet.get('status')!=200:raise AllsetError('source_http_error')
    if packet.get('content_type','').split(';')[0].lower()!='application/json':raise AllsetError('source_content_type')
    if instant(packet['finished_at'])<instant(packet['started_at']):raise AllsetError('invalid_acquisition_window')
    try:
        def pairs(rows):
            out={}
            for k,v in rows:
                if k in out:raise ValueError()
                out[k]=v
            return out
        data=json.loads(packet['body'],object_pairs_hook=pairs,parse_constant=lambda _:(_ for _ in ()).throw(ValueError()))
    except (TypeError,ValueError,KeyError):raise AllsetError('malformed_source_json') from None
    if not isinstance(data,dict) or data.get('errors') or 'data' not in data:raise AllsetError('source_graphql_error')
    return data['data']

def native_mode_matches(c,n):
    if not isinstance(n,dict):return False
    r=n.get('restaurant') or {};checkout=n.get('checkout') or {}
    try:same_url=canonical_url(n.get('url',''))==c['source_url']
    except (ValueError,TypeError):return False
    return bool(same_url and str(r.get('id'))==c['restaurant_id'] and r.get('slug')==c['source_url'].rsplit('/',1)[1]
                and r.get('type')==['pickup'] and r.get('isPaused') is False and checkout.get('orderType')=='pickup'
                and checkout.get('visitAt',{}).get('type')=='regular' and n.get('ready') is True
                and n.get('closed') is False and n.get('dialogs')==[])

def verify_fulfillment(c,before,after,*,started_at,finished_at):
    validate_context(c)
    if instant(before['observed_at'])>instant(started_at) or instant(after['observed_at'])<instant(finished_at):raise AllsetError('unbracketed_fulfillment')
    for o in (before,after):
        if o.get('context')!=c or o.get('accepted') is not True or not native_mode_matches(c,o.get('native')):raise AllsetError('fulfillment_unverified')
    return True
