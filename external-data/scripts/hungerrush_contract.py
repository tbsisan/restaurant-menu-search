"""Contract for the observed HungerRush HTML + item-envelope storefront family."""
from datetime import datetime
import hashlib
import json
import re
from urllib.parse import urlsplit, urlunsplit, parse_qs
from menu_detail_queue import capture_progress,resume_batch

SOURCE_SCHEMA = 'hungerrush-html-envelope-v1'
PARSER_VERSION = 1
PARTIAL_CAPABILITY = 'catalog_base_prices_observed_controls'

class HungerRushError(ValueError):
    def __init__(self, code, path=None):
        self.code, self.path = code, path
        super().__init__(code + (':' + path if path else ''))

def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()).hexdigest()

def canonical_url(value):
    try:
        p = urlsplit(value)
        if (p.scheme != 'https' or not re.fullmatch(r'[a-z0-9-]+\.hungerrush\.com', p.hostname or '')
                or p.username or p.password or p.port not in (None,443) or p.fragment
                or not re.fullmatch(r'/(?:Order/(?:Menu/\d+|OrderType))?/?', p.path or '/', re.I) or p.query):
            raise ValueError()
        path = p.path.rstrip('/') or '/'
        m_menu = re.fullmatch(r'/order/menu/(\d+)', path, re.I)
        if m_menu:
            path = f'/Order/Menu/{m_menu.group(1)}'
        elif path.lower() == '/order/ordertype':
            path = '/Order/OrderType'
        return urlunsplit(('https', p.hostname, path, '', ''))
    except (TypeError, ValueError):
        raise HungerRushError('unsupported_storefront_url') from None

def require_supported(*, mode='pickup', capability=PARTIAL_CAPABILITY, source_schema=SOURCE_SCHEMA):
    if mode != 'pickup': raise HungerRushError('unsupported_order_mode')
    if capability != PARTIAL_CAPABILITY: raise HungerRushError('unsupported_capability')
    if source_schema != SOURCE_SCHEMA: raise HungerRushError('unsupported_source_schema')

def validate_identity(identity, url):
    canonical_url(url)
    if (not isinstance(identity, dict) or any(not isinstance(identity.get(k),str) or not identity[k]
            for k in ('site_id','business_id','store_id','source_url','source_schema','source_version','bundle_url'))):
        raise HungerRushError('invalid_identity')
    require_supported(source_schema=identity['source_schema'])
    p=urlsplit(url)
    if (identity['site_id'] != p.hostname.split('.')[0] or urlsplit(identity['source_url']).hostname != p.hostname
            or not identity['business_id'].isdigit() or not identity['store_id'].isdigit()
            or p.path.lower().startswith('/order/menu/') and p.path.split('/')[-1] != identity['business_id']):
        raise HungerRushError('identity_mismatch')
    return identity

def context(identity, *, requested_time=None, accepted_time=None, timezone='America/Detroit', verified=False,source_order_type='Web-Pickup'):
    validate_identity(identity, identity['source_url'])
    if source_order_type not in ('Web-Pickup','Web Pickup'):raise HungerRushError('unsupported_pickup_type')
    if requested_time not in (None,'asap'):
        t=datetime.fromisoformat(requested_time)
        if t.utcoffset() is None: raise HungerRushError('invalid_requested_time')
    if verified and not accepted_time: raise HungerRushError('accepted_time_missing')
    if requested_time not in (None,'asap') and accepted_time != requested_time: raise HungerRushError('requested_time_mismatch')
    return {'identity':identity, 'mode':'pickup', 'requested_time':requested_time, 'accepted_time':accepted_time,
            'timezone':timezone,'timezone_basis':'configured_market_timezone_no_source_schedule_schema','orderable_verified':verified,'source_order_type':source_order_type}

def detail_task(item, ctx):
    require_supported(mode=ctx['mode'])
    if not item.get('item_id'): raise HungerRushError('invalid_item_id')
    value={'source_schema':SOURCE_SCHEMA,'identity':{k:ctx['identity'][k]for k in ('site_id','business_id','store_id')},
           'item_id':item['item_id'],'request_context':item.get('request_context',{}),'context_key':digest(ctx),
           'memberships':sorted(item.get('memberships',[]))}
    # Membership changes do not change source request identity.
    value['key']=digest({k:v for k,v in value.items()if k!='memberships'})
    return value

def validate_request(url, identity, *, kind, item_id=None):
    p=urlsplit(url); origin=urlsplit(identity['source_url']);q=parse_qs(p.query,keep_blank_values=True)
    if (p.scheme!='https' or p.hostname!=origin.hostname or p.port not in (None,443) or p.username or p.password or p.fragment
            or any(len(v)!=1 for v in q.values())): raise HungerRushError('unsafe_request')
    if kind=='category':
        valid=p.path.lower()=='/order/items/'+identity['business_id'] and set(q)<= {'Name'}
    elif kind=='detail':
        valid=(p.path.lower()=='/order/item' and {'Id','ItemId'}<=set(q)<= {'Id','ItemId','style','size'}
               and q['Id']==[identity['business_id']] and q['ItemId']==[item_id] and bool(item_id))
    else: valid=False
    if not valid: raise HungerRushError('unsupported_request_route')
    return url

def completion_summary(*, catalog_complete, inventory_keys, successful_keys, latest_attempt_valid,
                       context_verified, capability=PARTIAL_CAPABILITY, selected_keys=(),deferred_keys=()):
    require_supported(capability=capability)
    progress=capture_progress(inventory_keys,successful_keys)
    batch=resume_batch(selected_keys,inventory_keys,successful_keys,deferred_keys)
    complete=bool(catalog_complete and progress['complete']and latest_attempt_valid)
    return {'capability':capability,'catalog_acquired':bool(catalog_complete), 'successful_tasks':len(set(successful_keys)&set(inventory_keys)),
            'pending_tasks':len(set(inventory_keys)-set(successful_keys)), 'batch_complete':bool(batch['active_batch_items']and not batch['pending_keys']and latest_attempt_valid),'deferred_tasks':batch['deferred_items'],
            'scoped_partial_complete':complete,'complete':complete,'orderable_verified':bool(context_verified),
            'full_price_complete':False,'menu_complete':False,'restaurant_complete':False,
            'numeric_additive_charges':'unsupported','broader_rules':'unresolved'}
