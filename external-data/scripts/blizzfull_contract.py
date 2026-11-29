"""Blizzfull pickup identity, fulfillment and source receipt contract."""
from datetime import datetime,timezone,timedelta
from decimal import Decimal,InvalidOperation
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
import hashlib,json,math,re
SCHEMA='blizzfull_initial_v1'
class BlizzfullError(ValueError):
    def __init__(self,code):self.code=code;super().__init__(code)
def now():return datetime.now(timezone.utc).isoformat()
def digest(v):return hashlib.sha256(json.dumps(v,sort_keys=True,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode()).hexdigest()
def identifier(v):
    if isinstance(v,bool) or not re.fullmatch('[1-9][0-9]*',str(v)):raise BlizzfullError('unsupported_identifier')
    return str(v)
def boolean(v):
    if type(v) is bool:return v
    if v in (0,'0'):return False
    if v in (1,'1'):return True
    raise BlizzfullError('unsupported_boolean')
def cents(v):
    if isinstance(v,bool):raise BlizzfullError('unsupported_price')
    try:n=Decimal(str(v))*100
    except (InvalidOperation,ValueError):raise BlizzfullError('unsupported_price') from None
    if not n.is_finite() or n<0 or n!=n.to_integral_value():raise BlizzfullError('unsupported_price')
    return int(n)
def canonical_url(v,*,allow_custom=False):
    try:p=urlsplit(v)
    except ValueError:raise BlizzfullError('unsupported_restaurant_url') from None
    if p.scheme!='https' or not p.hostname or p.username or p.password or p.port or (p.path not in ('','/') and not (allow_custom and re.fullmatch(r'/menu-order/[A-Za-z0-9_-]+/?',p.path))) or (not p.hostname.endswith('.blizzfull.com') and not allow_custom):raise BlizzfullError('unsupported_restaurant_url')
    return 'https://'+p.hostname+(p.path.rstrip('/')+'/' if p.path.rstrip('/') else '/')
def require_supported(mode='pickup',schema=SCHEMA,pickup_at=None):
    if mode!='pickup':raise BlizzfullError('unsupported_order_mode')
    if schema!=SCHEMA:raise BlizzfullError('unsupported_source_schema')
    if pickup_at not in (None,'asap'):raise BlizzfullError('unsupported_scheduled_pickup')
def instant(v):
    try:
        x=datetime.fromisoformat(v)
        if x.utcoffset() is None:raise ValueError()
        return x
    except (ValueError,TypeError):raise BlizzfullError('invalid_timestamp') from None
def fresh(stamp,hours=24,clock=None):
    if type(hours) not in (int,float) or not math.isfinite(hours) or hours<=0:raise BlizzfullError('invalid_freshness_policy')
    return timedelta(0)<=(clock or datetime.now(timezone.utc))-instant(stamp)<=timedelta(hours=hours)
def validate_context(c):
    if not isinstance(c,dict):raise BlizzfullError('invalid_context')
    require_supported(c.get('order_mode'),c.get('source_schema'),c.get('pickup_at'))
    if c.get('source_url')!=canonical_url(c['source_url'],allow_custom=c.get('custom_domain_verified',False)) or c.get('schedule')!={'kind':'asap'} or c.get('currency')!='USD':raise BlizzfullError('invalid_context')
    identifier(c.get('restaurant_id'));identifier(c.get('location_id'))
    try:ZoneInfo(c['timezone'])
    except (KeyError,ValueError):raise BlizzfullError('invalid_timezone') from None
    return c
def detail_url(context,pid):
    validate_context(context)
    return context['source_url']+context['restaurant_id']+'/'+context['location_id']+'/items/'+identifier(pid)+'/withCompleteFoodItemData/?rewire=api'
def response_json(packet,url):
    if packet.get('url')!=url or packet.get('requested_url')!=url:raise BlizzfullError('response_destination_mismatch')
    if packet.get('status')!=200:raise BlizzfullError('source_http_error')
    if str(packet.get('content_type')or'').split(';')[0].lower()!='application/json':raise BlizzfullError('source_content_type')
    if instant(packet['finished_at'])<instant(packet['started_at']):raise BlizzfullError('invalid_acquisition_window')
    try:
        def pairs(rows):
            out={}
            for k,v in rows:
                if k in out:raise ValueError()
                out[k]=v
            return out
        return json.loads(packet['body'],object_pairs_hook=pairs,parse_constant=lambda _:(_ for _ in ()).throw(ValueError()))
    except (ValueError,TypeError,KeyError):raise BlizzfullError('malformed_source_json') from None
def native_accepted(s,c,url=None,custom=None):
    """Replay the same saved facts used to verify live pickup/ASAP context."""
    if not isinstance(s,dict) or not isinstance(c,dict):return False
    r=s.get('restaurant');o=s.get('order')
    if not isinstance(r,dict) or not isinstance(o,dict):return False
    if url is None:url=c.get('source_url')
    if custom is None:custom=c.get('custom_domain_verified',False)
    try:
        return (canonical_url(s.get('url'),allow_custom=custom)==url
            and s.get('runtime_verified') is True and s.get('is_open') is True
            and str(r.get('id'))==c['restaurant_id'] and str(r.get('location_id'))==c['location_id']
            and str(o.get('restaurant_id'))==c['restaurant_id'] and str(o.get('location_id'))==c['location_id']
            and o.get('type')=='take-out' and o.get('bridge_type')=='pickup'
            and type(o.get('delayedTime')) in (int,str) and o['delayedTime'] in (0,'0')
            and boolean(r.get('takingOrders')) and r.get('hardClose') is False
            and boolean(r.get('pickupFutureOnly')) is False
            and s.get('pickup_label') is True and s.get('asap_label') is True
            and s.get('dialogs')==[])
    except (BlizzfullError,KeyError,TypeError,ValueError,AttributeError):return False

def verify_fulfillment(c,b,a,*,started_at,finished_at):
    validate_context(c)
    if instant(b['observed_at'])>instant(started_at) or instant(a['observed_at'])<instant(finished_at):raise BlizzfullError('unbracketed_fulfillment')
    for o in (b,a):
        if o.get('context')!=c or o.get('accepted') is not True:raise BlizzfullError('fulfillment_unverified')
        native=o.get('native')
        if not native_accepted(native,c) or native.get('observed_at')!=o['observed_at']:raise BlizzfullError('fulfillment_native_proof_unverified')
    return True
