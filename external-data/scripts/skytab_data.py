"""SkyTab/Shift4 catalog and recursive modifier semantics; no network or I/O."""
from decimal import Decimal
from datetime import datetime,timedelta,timezone
from zoneinfo import ZoneInfo
import copy
import re
from urllib.parse import urlsplit


class SkyTabError(RuntimeError):
    """Stable local reasons only; response bodies remain private artifacts."""
    def __init__(self,reason,*,reference=None):
        super().__init__(reason)
        self.reference=reference


def clean(value):return ' '.join(str(value or '').split())


def text(value,label,*,nullable=False):
    if value is None and nullable:return None
    if not isinstance(value,str) or (not nullable and not clean(value)):raise SkyTabError('invalid_'+label)
    return clean(value)


def ref(value,label='reference'):
    if not isinstance(value,str) or not re.fullmatch(r'[A-Za-z0-9_,.-]{1,2048}',value):
        raise SkyTabError('invalid_'+label)
    return value


def store_id(url):
    p=urlsplit(url)
    if p.scheme!='https' or p.hostname not in ('online.skytab.com','olo.shift4.com') or p.username or p.password or p.port:
        raise SkyTabError('invalid_store_url')
    ident=p.path.strip('/').split('/')[0]
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',ident):raise SkyTabError('invalid_store_id')
    return ident


def amount(value,*,absolute=False):
    if type(value) is not int or absolute and value<0:raise SkyTabError('invalid_price_cents')
    return format(Decimal(value)/100,'.2f')


def index(rows,label):
    if not isinstance(rows,list):raise SkyTabError('invalid_'+label)
    result={}
    for row in rows:
        if not isinstance(row,dict):raise SkyTabError('invalid_'+label)
        key=ref(row.get('ref'))
        if key in result:raise SkyTabError('duplicate_'+label+'_ref')
        result[key]=row
    return result


def instant(value):
    try:
        result=datetime.fromisoformat(value.replace('Z','+00:00'))
        if result.tzinfo is None:raise ValueError()
        return result.astimezone(timezone.utc)
    except (ValueError,TypeError,AttributeError):raise SkyTabError('invalid_pickup_timestamp') from None


def ui_schedule(label,state):
    """Resolve observed English cart labels in the browser's explicit timezone.

    Ambiguous/nonexistent DST wall times and unobserved labels fail closed.
    The selected native ISO slot is additionally checked before submission.
    """
    if isinstance(label,str) and label.startswith('ASAP'):return {'schedule_kind':'asap'}
    try:
        zone=ZoneInfo(state['timezone']);now=instant(state['observed_at']);today=now.astimezone(zone).date()
        match=re.fullmatch(r'(Today|Tomorrow|[A-Za-z]+,\s*\d{1,2}/\d{1,2}(?:/\d{4})?) at (\d{1,2}):(\d{2}) (AM|PM)',clean(label))
        if not match:raise ValueError()
        day,hour,minute,ampm=match.groups();hour=int(hour);minute=int(minute)
        if not 1<=hour<=12 or not 0<=minute<60:raise ValueError()
        if day in ('Today','Tomorrow'):date=today+timedelta(days=day=='Tomorrow')
        else:
            weekday,md=day.split(',',1);parts=[int(p) for p in md.strip().split('/')]
            date=today.replace(year=parts[2] if len(parts)==3 else today.year,month=parts[0],day=parts[1])
            if len(parts)==2 and date<today:date=date.replace(year=date.year+1)
            if date.strftime('%A').casefold()!=weekday.casefold():raise ValueError()
        wall=datetime(date.year,date.month,date.day,hour%12+(12 if ampm=='PM' else 0),minute)
        candidates={wall.replace(tzinfo=zone,fold=fold).astimezone(timezone.utc) for fold in (0,1)
                    if wall.replace(tzinfo=zone,fold=fold).astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)==wall}
        if len(candidates)!=1:raise ValueError()
        scheduled=candidates.pop()
        if scheduled<now:raise ValueError()
        return {'schedule_kind':'scheduled','scheduled_for':scheduled.isoformat(),'timezone':state['timezone']}
    except (KeyError,ValueError,TypeError):raise SkyTabError('scheduled_pickup_unverified') from None


def context_signature(state,ident):
    if (not isinstance(state,dict) or store_id(state.get('url',''))!=ident or
            state.get('storefront_status') is not None or
            '/order-settings' in urlsplit(state['url']).path or state.get('dialog_open') is not False or
            state.get('cart_visible') is not True or state.get('committed_modes')!=['Takeout'] or
            not isinstance(state.get('committed_time'),str)):
        raise SkyTabError('pickup_context_unverified')
    return {'store_id':ident,'order_mode':'pickup',**ui_schedule(state['committed_time'],state)}


def verify_context(state,ident,menu_id=None,expected=None):
    signature=context_signature(state,ident)
    if state.get('unsupported_menu_query'):raise SkyTabError('unsupported_menu_request_query')
    if menu_id is not None and state.get('active_menu_id')!=menu_id:raise SkyTabError('active_menu_changed')
    if expected is not None and signature!=expected:raise SkyTabError('fulfillment_context_changed')
    return signature


def signature_from_context(context):
    keys=['store_id','order_mode','schedule_kind']
    if context.get('schedule_kind')=='scheduled':keys+=['scheduled_for','timezone']
    return {k:context[k] for k in keys}


def menu_schedules(store):
    schedules=store['location'].get('menuSchedules')
    if not isinstance(schedules,list) or not schedules:raise SkyTabError('unsupported_menu_schedules')
    index(schedules,'menu_schedules')
    result=[]
    for s in schedules:
        hours=s.get('hours')
        if not isinstance(hours,list) or any(not isinstance(h,dict) for h in hours):raise SkyTabError('unsupported_menu_hours')
        # Upcoming dates have response-generated fractional seconds. Preserve
        # their full values in raw store receipts; compare weekly rules here.
        result.append({'menu_id':s['ref'],'name':text(s.get('name'),'menu_name'),
            'weekly_hours':[{k:copy.deepcopy(v) for k,v in h.items() if k not in ('startDateTime','endDateTime')} for h in hours],
            'during_off_hours':copy.deepcopy(s.get('duringOffHours'))})
    return result


def parse_catalog(store,categories,items,ident,menu_id):
    if not isinstance(store,dict) or not isinstance(store.get('location'),dict):raise SkyTabError('unsupported_store_payload')
    location=store['location']
    if location.get('locationRef')!=ident:raise SkyTabError('store_response_identity_mismatch')
    if location.get('currency')!='USD':raise SkyTabError('unsupported_currency')
    schedules=location.get('menuSchedules')
    if not isinstance(schedules,list):raise SkyTabError('unsupported_menu_schedules')
    active=[m for m in schedules if isinstance(m,dict) and m.get('ref')==menu_id]
    if len(active)!=1:raise SkyTabError('active_menu_not_in_store_schedules')
    if not isinstance(items,dict) or not isinstance(categories,dict):raise SkyTabError('unsupported_catalog_payload')
    by_id=index(items.get('items'),'items');sections=index(categories.get('categories'),'categories')
    if not by_id or not sections:raise SkyTabError('empty_catalog')
    restaurant={'id':ident,'pos_location_id':location.get('id'),'name':text(location.get('name'),'restaurant_name'),
        'address_line1':text(location.get('addressLine1'),'address'),'address_line2':text(location.get('addressLine2'),'address_line2',nullable=True),
        'city':text(location.get('city'),'city'),'state':text(location.get('state'),'state'),'zip':text(location.get('zip'),'zip'),
        'currency':'USD'}
    normalized={}
    allowed={'ref','name','description','price','imageUrl800x800','stockStatus'}
    for key,row in by_id.items():
        if set(row)-allowed:raise SkyTabError('unsupported_catalog_item_fields')
        cents=row.get('price');price=amount(cents,absolute=True)
        normalized[key]={'item_id':key,'name':text(row.get('name'),'item_name'),
            'description':text(row.get('description'),'description',nullable=True) or '',
            'price_cents':cents,'price_amount':price,'price':'$'+price,'currency':'USD',
            'stock_status':copy.deepcopy(row.get('stockStatus')),'availability_verified':False,
            'image_url':row.get('imageUrl800x800')}
    result=[];groups=[];seen=set()
    for key,section in sections.items():
        name=text(section.get('name'),'category_name');members=section.get('items')
        if not isinstance(members,list):raise SkyTabError('invalid_category_membership')
        members=[ref(member,'category_item') for member in members]
        if len(set(members))!=len(members):raise SkyTabError('invalid_category_membership')
        for member in members:
            if member not in normalized:raise SkyTabError('unknown_category_item')
            result.append({**normalized[member],'section_id':key,'section':name});seen.add(member)
        groups.append({'section_id':key,'section':name,'description':text(section.get('description'),'category_description',nullable=True),
                       'item_ids':list(members)})
    if seen!=set(by_id):raise SkyTabError('unreferenced_catalog_items')
    return {'restaurant':restaurant,'active_menu':{'menu_id':menu_id,'name':text(active[0].get('name'),'menu_name')},
            'known_menus':menu_schedules(store),'sections':groups,'result':result,'inventory':{'item_count':len(by_id),'item_occurrence_count':len(result),'category_count':len(groups)}}


def validate_rendered(catalog,snapshot,ident,menu_id):
    verify_context(snapshot.get('context'),ident,menu_id)
    return validate_catalog_display(catalog,snapshot)


def validate_catalog_display(catalog,snapshot):
    """Compare source identity/inventory only; this does NOT certify fulfillment.

    Legacy cards expose item refs/descriptions in links; compare those whenever
    supplied. Older modern receipts lack these fields and remain replayable.
    """
    restaurant=catalog['restaurant']
    if clean(snapshot.get('restaurant_name'))!=restaurant['name']:raise SkyTabError('rendered_restaurant_mismatch')
    address=', '.join(v for v in (restaurant['address_line1'],restaurant['address_line2'],restaurant['city'],restaurant['state']+' '+restaurant['zip']) if v)
    # Legacy joins addressLine2 with a space; modern uses a comma. Preserve
    # every address token, including street/suite numbers, while ignoring commas.
    def address_key(value):return clean(str(value or '').replace(',',' ')).casefold()
    if address_key(snapshot.get('address'))!=address_key(address):raise SkyTabError('rendered_address_mismatch')
    if snapshot.get('categories')!=[{k:s[k] for k in ('section_id','section')} for s in catalog['sections']]:raise SkyTabError('rendered_category_mismatch')
    cards=snapshot.get('cards')
    if not isinstance(cards,list) or len(cards)!=len(catalog['result']):raise SkyTabError('rendered_inventory_mismatch')
    for card,item in zip(cards,catalog['result']):
        if not isinstance(card,dict) or card.get('section_id')!=item['section_id'] or clean(card.get('name'))!=item['name'] or card.get('price')!=item['price']:
            raise SkyTabError('rendered_item_or_price_mismatch')
        if 'item_id' in card and card['item_id']!=item['item_id']:raise SkyTabError('rendered_item_id_mismatch')
        if 'description' in card and clean(card['description'])!=item['description']:raise SkyTabError('rendered_description_mismatch')
    return catalog


def parse_options(payload,item,*,max_depth=16,max_nodes=10000):
    """Flatten returned trees with explicit parent/child keys, preserving full refs.

    Limits reject unsupported trees; they never silently truncate a successful
    capture. Quantity defaults are not menu prices or free-item allowances.
    """
    if not isinstance(payload,dict) or not isinstance(payload.get('item'),dict):raise SkyTabError('unsupported_item_payload')
    raw=payload['item']
    if raw.get('ref')!=item['item_id']:raise SkyTabError('item_response_identity_mismatch')
    amount(raw.get('price'),absolute=True)
    if clean(raw.get('name'))!=item['name'] or raw.get('price')!=item['price_cents']:raise SkyTabError('catalog_detail_identity_or_price_changed')
    root_keys={'ref','name','description','price','imageUrl800x800','modifierSets','stockStatus','lastOrderedDate',
               'quantity','instructions','totalPrice','lastOrderModifiers','pastOrderItemGuid'}
    if set(raw)-root_keys:raise SkyTabError('unsupported_item_fields')
    groups=[];seen=set();nodes=0
    def unique(value):
        nonlocal nodes
        value=ref(value);nodes+=1
        if value in seen:raise SkyTabError('duplicate_option_tree_ref')
        if nodes>max_nodes:raise SkyTabError('unsupported_option_tree_node_limit')
        seen.add(value);return value
    def walk(sets,depth=1,parent=None,parent_option=None):
        if not isinstance(sets,list):raise SkyTabError('invalid_modifier_sets')
        if sets and depth>max_depth:raise SkyTabError('unsupported_option_tree_depth')
        children=[]
        for group in sets:
            if not isinstance(group,dict) or set(group)-{'ref','name','description','minModifiersPerSet','maxModifiersPerSet','modifiers'}:
                raise SkyTabError('unsupported_modifier_group_fields')
            gid=unique(group.get('ref'));key='item:'+item['item_id']+'/group:'+gid
            if parent_option is not None and not gid.startswith(parent_option+','):raise SkyTabError('modifier_parent_path_mismatch')
            minimum,maximum=group.get('minModifiersPerSet'),group.get('maxModifiersPerSet');choices=group.get('modifiers')
            if (type(minimum) is not int or type(maximum) is not int or not isinstance(choices,list) or not choices or
                    not 0<=minimum<=maximum<=len(choices) or maximum==0 and choices):
                raise SkyTabError('unsupported_modifier_selection_rule')
            entry={'group_key':key,'platform_group_id':gid,'group':text(group.get('name'),'group_name'),
                'description':text(group.get('description'),'group_description',nullable=True),'kind':'choices',
                'required':minimum>0,'min_selections':minimum,'max_selections':maximum,
                'selection':'single_select' if maximum==1 else 'multi_select','price_basis':'additive_modifier_charge','options':[]}
            if parent is not None:entry.update(parent_group_key=parent,parent_option_id=parent_option)
            groups.append(entry);children.append(key)
            for choice in choices:
                if not isinstance(choice,dict) or set(choice)-{'ref','name','description','price','modifierSets','quantity'}:
                    raise SkyTabError('unsupported_modifier_choice_fields')
                cid=unique(choice.get('ref'))
                if not cid.startswith(gid+','):raise SkyTabError('modifier_parent_path_mismatch')
                quantity=choice.get('quantity')
                if type(quantity) is not int or quantity not in (0,1):raise SkyTabError('unsupported_modifier_quantity')
                price=amount(choice.get('price'))
                entry['options'].append({'platform_option_id':cid,'name':text(choice.get('name'),'choice_name'),
                    'description':text(choice.get('description'),'choice_description',nullable=True),
                    'price_cents':choice['price'],'price_amount':price,'price_basis':'additive_modifier_charge',
                    'default_quantity':quantity,'selected':quantity==1,
                    'child_group_keys':walk(choice.get('modifierSets'),depth+1,key,cid)})
        return children
    root_keys=walk(raw.get('modifierSets'))
    return {'option_groups':groups,'root_group_keys':root_keys,'detail_description':text(raw.get('description'),'detail_description',nullable=True),
            'options_captured':True,'option_tree_complete':True,'option_scope':'returned_recursive_modifier_tree',
            'option_capture_status':'captured' if groups else 'confirmed_optionless',
            'option_capture_method':'skytab_browser_session_item_api_v1','conditional_choices_explored':False}
