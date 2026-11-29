"""Offline Allset menu and recursive modifier extraction; no browser or I/O."""
from copy import deepcopy
from zoneinfo import ZoneInfo
import re
from allset_contract import *

def array(v,name):
    if not isinstance(v,list):raise AllsetError('invalid_'+name)
    return v

def text(v):
    if not isinstance(v,str) or not v.strip():raise AllsetError('invalid_title')
    return v.strip()

def cents(v):
    if type(v) is not int or v<0:raise AllsetError('unsupported_price')
    return v

def schedule(v):
    if v is None:return None
    if not isinstance(v,dict) or not isinstance(v.get('week'),dict):raise AllsetError('unsupported_schedule')
    try:ZoneInfo(v['timeZone'])
    except (KeyError,ValueError):raise AllsetError('unsupported_schedule_timezone') from None
    for day,intervals in v['week'].items():
        if day not in ('monday','tuesday','wednesday','thursday','friday','saturday','sunday'):raise AllsetError('unsupported_schedule_day')
        for interval in array(intervals,'time_intervals'):
            if not isinstance(interval,dict) or any(not re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]',str(interval.get(k))) for k in ('start','end')):raise AllsetError('unsupported_schedule_time')
    return deepcopy(v)

def product(v):
    if not isinstance(v,dict) or type(v.get('isSoldOut')) is not bool:raise AllsetError('invalid_product')
    return {'id':identifier(v.get('id')),'name':text(v.get('title')),'description':v.get('description'),
            'price_cents':cents(v.get('price')),'currency':'USD','sold_out':v['isSoldOut'],
            'declared_schedule':schedule(v.get('schedule')),'marks':deepcopy(array(v.get('marks'),'marks')),
            'image':v.get('image')}

def page(body,key):
    if not isinstance(body,dict) or body.get('errors'):raise AllsetError('source_graphql_error')
    p=body.get(key)
    if not isinstance(p,dict) or type(p.get('total')) is not int or p['total']!=len(array(p.get('data'),'result_data')):raise AllsetError('incomplete_result_total')
    return p['data']

def parse_catalog(body,restaurant_id,menu_id):
    restaurant_id=identifier(restaurant_id);menu_id=identifier(menu_id);menus=page(body,'menus');seen={};declared=[]
    for m in menus:
        if not isinstance(m,dict):raise AllsetError('unsupported_menu_schema')
        mid=identifier(m.get('id'))
        if mid in seen:raise AllsetError('duplicate_menu_id')
        seen[mid]=m;declared.append({'id':mid,'name':text(m.get('title')),'declared_schedule':schedule(m.get('schedule'))})
    if menu_id not in seen:raise AllsetError('requested_menu_missing')
    menu=seen[menu_id];items={};categories=[];cat_ids=set()
    for cat in array(menu.get('categories'),'categories'):
        if not isinstance(cat,dict):raise AllsetError('invalid_category')
        cid=identifier(cat.get('id'))
        if cid in cat_ids:raise AllsetError('duplicate_category_id')
        cat_ids.add(cid);ids=[]
        for raw in array(cat.get('products'),'products'):
            p=product(raw);pid=p['id'];ids.append(pid)
            if pid in items:
                old={k:v for k,v in items[pid].items() if k!='category_ids'}
                if old!=p:raise AllsetError('conflicting_product_id')
            else:items[pid]={**p,'category_ids':[]}
            if cid not in items[pid]['category_ids']:items[pid]['category_ids'].append(cid)
        categories.append({'id':cid,'name':text(cat.get('title')),'description':cat.get('description'),'item_ids':list(dict.fromkeys(ids))})
    if not items:raise AllsetError('empty_inventory')
    parsed={'restaurant_id':restaurant_id,'menu_id':menu_id,'declared_menus':declared,'menu':next(m for m in declared if m['id']==menu_id),'categories':categories,'items':list(items.values())}
    parsed['inventory_signature']=digest(parsed)
    return parsed

def binding(p):return digest({k:v for k,v in p.items() if k!='image'})

def parse_detail(body,expected):
    rows=page(body,'products')
    if len(rows)!=1:raise AllsetError('product_result_count')
    raw=rows[0];p=product(raw)
    if p['id']!=expected['id']:raise AllsetError('wrong_product_id')
    if any(p[k]!=expected[k] for k in ('name','description','price_cents','sold_out','declared_schedule','marks')):raise AllsetError('product_catalog_drift')
    reasons=[]
    def groups(values,depth=1,ancestors=frozenset()):
        out=[];seen=set()
        for g in array(values,'modifier_sets'):
            if not isinstance(g,dict):raise AllsetError('invalid_modifier_group')
            gid=identifier(g.get('id'))
            if gid in seen or gid in ancestors:raise AllsetError('modifier_reference_cycle_or_duplicate')
            seen.add(gid);rules=[];types=set()
            for rule in array(g.get('validators'),'validators'):
                if not isinstance(rule,dict):raise AllsetError('invalid_validator')
                kind=rule.get('type')
                if kind in types:raise AllsetError('conflicting_validator')
                types.add(kind);r={k:rule.get(k) for k in ('type','min','max','value')};r['id']=identifier(rule.get('id'));rules.append(r)
                if kind not in ('MinMaxSelection','MinMaxChoiceQuantity'):reasons.append('unsupported_validator:'+str(kind));continue
                if any(type(rule.get(k)) is not int or rule[k]<0 for k in ('min','max')) or rule['max']<rule['min'] or rule['max']==0:reasons.append('unresolved_validator_limits')
                if kind=='MinMaxSelection' and rule.get('value') is not None:reasons.append('unsupported_selection_value')
                if kind=='MinMaxChoiceQuantity' and (type(rule.get('value')) is not int or (rule.get('min'),rule.get('max'),rule.get('value'))!=(0,1,1)):reasons.append('unverified_choice_quantity_rule')
            if 'MinMaxSelection' not in types:reasons.append('missing_selection_validator')
            choices=[];choice_ids=set()
            for c in array(g.get('modifiers'),'modifiers'):
                if not isinstance(c,dict):raise AllsetError('invalid_modifier')
                cid=identifier(c.get('id'))
                if cid in choice_ids:raise AllsetError('duplicate_choice_id')
                choice_ids.add(cid)
                if type(c.get('isDefault')) is not bool:raise AllsetError('invalid_choice_default')
                if 'nestedSets' not in c:
                    if depth>=7:reasons.append('depth_bound_unverified');nested=[]
                    else:raise AllsetError('missing_nested_sets')
                else:
                    if depth>=7 and c['nestedSets']:reasons.append('depth_bound_unverified');nested=[]
                    else:nested=groups(c['nestedSets'],depth+1,ancestors|{gid})
                choices.append({'id':cid,'name':text(c.get('title')),'price_delta_cents':cents(c.get('price')),'is_default':c['isDefault'],'declared_schedule':schedule(c.get('schedule')),'option_groups':nested})
            if not choices:reasons.append('empty_modifier_group')
            selection=next((r for r in rules if r['type']=='MinMaxSelection'),None)
            if selection and isinstance(selection['max'],int) and selection['max']>len(choices):reasons.append('selection_exceeds_choices')
            out.append({'id':gid,'name':text(g.get('title')),'validators':rules,'declared_schedule':schedule(g.get('schedule')),'choices':choices})
        return out
    option_groups=groups(raw.get('modifierSets'))
    return {**p,'category_ids':expected['category_ids'],'option_groups':option_groups,'supported':not reasons,'unsupported_reasons':sorted(set(reasons))}

def raw_menu(catalog,details):
    return {'items':[{**p,**({'option_groups':details[p['id']]['option_groups'],'options_captured':True} if p['id'] in details else {'options_captured':False})} for p in catalog['items']],
            'categories':catalog['categories'],'declared_menus':catalog['declared_menus']}

def observation_items(catalog):
    """Shared history accepts scalar card fields; full schedules stay in source bodies."""
    out=[]
    for i in catalog['items']:
        fields={k:i[k] for k in ('name','price_cents','sold_out')}
        if i['declared_schedule'] is None:fields['declared_schedule']=None
        else:fields['declared_schedule_hash']=digest(i['declared_schedule'])
        out.append({'item_id':i['id'],'category_ids':i['category_ids'],'fields':fields})
    return out
