"""Safe offline initial-document and fooditem graph extraction."""
from copy import deepcopy
from bs4 import BeautifulSoup
from blizzfull_contract import *

def _pairs(rows):
    out={}
    for k,v in rows:
        if k in out:raise BlizzfullError('duplicate_literal_key')
        out[k]=v
    return out
DECODER=json.JSONDecoder(object_pairs_hook=_pairs,parse_constant=lambda _:(_ for _ in ()).throw(ValueError()))

def _members(source):
    """Read JS object property boundaries without evaluating any source code."""
    i=source.index('{')+1;size=len(source)
    while i<size:
        while i<size and source[i].isspace():i+=1
        if i==size or source[i]=='}':return
        if source[i]=='"':key,end=DECODER.raw_decode(source,i);i=end
        else:
            match=re.match(r'[A-Za-z_$][\w$]*',source[i:])
            if not match:raise BlizzfullError('unsupported_literal_key')
            key=match[0];i+=len(key)
        while i<size and source[i].isspace():i+=1
        if i==size or source[i]!=':':raise BlizzfullError('unsupported_literal_assignment')
        i+=1;start=i;depth=0;quote=None;escaped=False
        while i<size:
            char=source[i]
            if quote:
                if escaped:escaped=False
                elif char=='\\':escaped=True
                elif char==quote:quote=None
            elif char in ('"',"'",'`'):quote=char
            elif char in '[{(':depth+=1
            elif char in ']})':
                if depth==0:break
                depth-=1
            elif char==',' and depth==0:break
            i+=1
        if quote or depth:raise BlizzfullError('unterminated_literal')
        yield key,source[start:i].strip()
        if i==size:raise BlizzfullError('unterminated_literal')
        if source[i]=='}':return
        i+=1
    raise BlizzfullError('unterminated_literal')

def parse_document(html):
    soup=BeautifulSoup(html,'html.parser');scripts=[s.get_text() for s in soup.select('script:not([src])') if re.search(r'window\.BLIZZFULL\s*=',s.get_text())]
    if len(scripts)!=1:raise BlizzfullError('unsupported_initial_document')
    match=re.search(r'window\.BLIZZFULL\s*=\s*\{',scripts[0]);fields={};seen=set()
    for key,literal in _members(scripts[0][match.end()-1:]):
        if key in seen:raise BlizzfullError('duplicate_literal_key')
        seen.add(key)
        if key not in ('restaurant','menu','inactives','popular','order','hours'):continue
        try:
            if key=='hours':value={name:DECODER.decode(raw) for name,raw in _members(literal)}
            else:value=DECODER.decode(literal)
        except (ValueError,TypeError):raise BlizzfullError('unsupported_source_literal') from None
        fields[key]=value
    if set(fields)!=set(('restaurant','menu','inactives','popular','order','hours')):raise BlizzfullError('missing_catalog_source_field')
    return fields

def arr(v,name):
    if not isinstance(v,list):raise BlizzfullError('invalid_'+name)
    return v

def text(v):
    if not isinstance(v,str) or not v.strip():raise BlizzfullError('invalid_title')
    return v.strip()

def inactive(v):
    if v in ('nonexistent','86'):return True
    return boolean(v)

def category_id(v):
    if str(v)=='0' and not isinstance(v,bool):return '0'
    return identifier(v)

def item_base(v):
    if not isinstance(v,dict):raise BlizzfullError('invalid_item')
    iid=identifier(v.get('id'));rid=identifier(v.get('restaurantID'));lid=identifier(v.get('locationID'))
    sizes=[]
    for s in arr(v.get('sizes') or [],'sizes'):
        if not isinstance(s,dict) or not {'id','name','cost'}<=s.keys():raise BlizzfullError('invalid_size')
        sizes.append({'id':identifier(s['id']),'name':text(s['name']),'absolute_price_cents':cents(s['cost'])})
    if len({s['id'] for s in sizes})!=len(sizes):raise BlizzfullError('duplicate_size_id')
    if v.get('description') is not None and not isinstance(v['description'],str):raise BlizzfullError('invalid_description')
    sizeable=boolean(v.get('sizeable',False))
    if sizeable!=bool(sizes):raise BlizzfullError('unsupported_size_definition')
    return {'id':iid,'restaurant_id':rid,'location_id':lid,'name':text(v.get('name')),'description':v.get('description') or '',
        'price_cents':cents(v.get('price')),'currency':'USD','sizes':sizes,'sizeable':sizeable,
        'flags':{k:deepcopy(v.get(k)) for k in ('inactive','stock','appliesToWebApp','orderTypeRestriction','disableQuantity','alcoholic','hasOptions','inactiveEnds')},
        'source_category_id':category_id(v.get('category'))}

def parse_catalog(source,source_url,expected_restaurant_id=None,expected_location_id=None):
    r=source.get('restaurant')
    if not isinstance(r,dict):raise BlizzfullError('invalid_restaurant')
    rid=identifier(r.get('restaurantID',r.get('id')));lid=identifier(r.get('locationID'))
    if r.get('id') is not None and identifier(r['id'])!=rid:raise BlizzfullError('restaurant_identity_conflict')
    if expected_restaurant_id and rid!=expected_restaurant_id or expected_location_id and lid!=expected_location_id:raise BlizzfullError('restaurant_identity_mismatch')
    try:ZoneInfo(r['timeZone'])
    except (KeyError,ValueError):raise BlizzfullError('unsupported_timezone') from None
    if source.get('inactives')==[]:source={**source,'inactives':{}}
    if not isinstance(source.get('inactives'),dict) or not isinstance(source.get('hours'),dict):raise BlizzfullError('invalid_catalog_status_or_hours')
    for pid,status in source['inactives'].items():
        identifier(pid)
        if not isinstance(status,dict) or status.get('type') not in ('nonexistent','86') or type(status.get('ends')) is not int or status['ends']<0:raise BlizzfullError('unsupported_status_map')
    categories=[];items={};cat_seen=set();warnings=[]
    def walk(c,parent=None,inherited_active=True,ancestors=()):
        if not isinstance(c,dict):raise BlizzfullError('invalid_category')
        cid=category_id(c.get('id'))
        if cid in cat_seen or cid in ancestors:raise BlizzfullError('category_cycle_or_duplicate')
        cat_seen.add(cid)
        if identifier(c.get('restaurantID',rid))!=rid or identifier(c.get('locationID',lid))!=lid:raise BlizzfullError('foreign_category')
        active=boolean(c.get('active',inherited_active)) and inherited_active;secret=boolean(c.get('secret',False));display=boolean(c.get('displayOnly',False))
        hours={k:deepcopy(c.get(k)) for k in ('availableTimeData','availableFrom','availableUntil','minimumNoticeMinutes')}
        if any(hours.get(k) for k in ('availableTimeData','availableFrom','availableUntil')):warnings.append('unverified_category_hours:'+cid)
        ids=[]
        for raw in arr(c.get('items',[]),'category_items'):
            p=item_base(raw);pid=p['id']
            if p['restaurant_id']!=rid or p['location_id']!=lid or p['source_category_id']!=cid:raise BlizzfullError('foreign_or_broken_item_reference')
            override=source['inactives'].get(pid)
            if override and raw.get('inactive') in ('nonexistent','86') and override['type']!=raw['inactive']:raise BlizzfullError('status_map_conflict')
            p.update(category_ids=[cid],category_path=list(ancestors)+[cid],category_active=active,category_secret=secret,category_display_only=display,inactive_override=deepcopy(source['inactives'].get(pid)))
            eligible=active and not secret and not display and not inactive(raw.get('inactive',False)) and boolean(raw.get('appliesToWebApp',True)) and not p['inactive_override']
            restriction=raw.get('orderTypeRestriction','')
            if restriction not in ('','take-out'):eligible=False;warnings.append('unverified_order_type_restriction:'+pid)
            p['capture_eligible']=eligible
            if pid in items:raise BlizzfullError('duplicate_item_id')
            items[pid]=p;ids.append(pid)
        categories.append({'id':cid,'name':text(c.get('name')),'parent_id':parent,'active':active,'secret':secret,'display_only':display,'declared_hours':hours,'item_ids':ids})
        for child in c.get('children') or []:walk(child,cid,active,ancestors+(cid,))
    for c in arr(source.get('menu'),'menu'):walk(c)
    if not items:raise BlizzfullError('empty_catalog')
    for missing in set(source['inactives'])-set(items):warnings.append('unresolved_status_map_reference:'+missing)
    popular_ids=[]
    for p in arr(source.get('popular'),'popular'):
        pid=identifier(p.get('id'));popular_ids.append(pid)
        if pid not in items:warnings.append('popularity_only_id:'+pid)
    result={'restaurant':{'id':rid,'location_id':lid,'name':text(r.get('name')),'timezone':r['timeZone'],'source_url':source_url,'address':r.get('locationStreetAddress') or r.get('streetAddress'),'city':r.get('locationCity') or r.get('city')},
        'categories':categories,'items':list(items.values()),'eligible_ids':sorted(i['id'] for i in items.values() if i['capture_eligible']),
        'popular_ids':list(dict.fromkeys(popular_ids)),'inactives':deepcopy(source['inactives']),'declared_hours':deepcopy(source['hours']),
        'source_fulfillment':{k:deepcopy(r.get(k)) for k in ('supportedOrderTypes','takingOrders','hardClose','closedUntil','pickupFutureOnly','disableFutureOrders')},'warnings':sorted(set(warnings))}
    result['inventory_signature']=digest({k:v for k,v in result.items() if k!='popular_ids'})
    return result

def binding(item):return digest({k:v for k,v in item.items() if k not in ('category_path',)})

def parse_detail(body,expected):
    if not isinstance(body,dict) or not isinstance(body.get('response'),dict):raise BlizzfullError('unsupported_response_envelope')
    response=body['response'];rid=expected['restaurant_id'];lid=expected['location_id'];pid=expected['id']
    if response.get('success') is not True:raise BlizzfullError('source_application_error')
    if response.get('resource')!=f'{rid}/{lid}/items/{pid}' or response.get('api_method')!='items::withCompleteFoodItemData()':raise BlizzfullError('response_resource_mismatch')
    raw=response.get('data');base=item_base(raw)
    if (base['id'],base['restaurant_id'],base['location_id'])!=(pid,rid,lid):raise BlizzfullError('detail_identity_mismatch')
    if any(base[k]!=expected[k] for k in ('name','description','price_cents','sizes','sizeable','source_category_id')):raise BlizzfullError('detail_catalog_drift')
    reasons=[];fooditems=[];seen_food=set()
    def cost(value):
        if isinstance(value,dict) or isinstance(value,str) and '%' in value:
            reasons.append('unsupported_contextual_option_price');return None
        return cents(value)
    def groups(values,ancestors=frozenset()):
        out=[];seen=set()
        for g in arr(values,'option_groups'):
            if not isinstance(g,dict):raise BlizzfullError('invalid_option_group')
            gid=identifier(g.get('id'));link=identifier(g.get('linkageID')) if g.get('linkageID') is not None else None
            if gid in seen or gid in ancestors:raise BlizzfullError('option_cycle_or_duplicate')
            seen.add(gid);kind=g.get('type');required=boolean(g.get('required',False))
            if kind not in ('TYPE_SINGLE_SELECT','TYPE_MULTI_SELECT'):reasons.append('unsupported_group_type:'+str(kind))
            extra=g.get('extraProps');effects=g.get('sizeEffects')
            rules={k:deepcopy(g.get(k)) for k in ('minSelectable','maxSelectable','maxCombinedAmount','amountIncluded')}
            if any(v not in (None,0,'0') for v in rules.values()):reasons.append('unverified_direct_selection_rules')
            if extra not in ({},None):reasons.append('unverified_group_extra_props')
            if effects not in (None,{},[]):reasons.append('unverified_size_effects')
            choices=[];choice_seen=set()
            for choice in arr(g.get('items'),'choices'):
                if not isinstance(choice,dict):raise BlizzfullError('invalid_option_choice')
                cid=identifier(choice.get('id'))
                if cid in choice_seen:raise BlizzfullError('duplicate_choice_id')
                choice_seen.add(cid);sub=choice.get('subOptions');nested=[]
                if sub is not None and sub!=[]:
                    if isinstance(sub,list) and all(isinstance(x,dict) and 'items' in x for x in sub):nested=groups(sub,ancestors|{gid})
                    else:reasons.append('unsupported_suboptions_schema')
                defaults={k:choice.get(k) for k in ('default','configuredDefault')}
                if any(v not in (0,1,'0','1',False,True,None) for v in defaults.values()):reasons.append('unverified_default_quantity')
                choices.append({'id':cid,'name':text(choice.get('name')),'price_delta_cents':cost(choice.get('cost')),'source_cost':deepcopy(choice.get('cost')),'defaults':defaults,'unavailable_until':choice.get('unavailableUntil'),'option_groups':nested,'raw_suboptions':deepcopy(sub) if sub and not nested else None})
            if not choices:reasons.append('empty_group')
            out.append({'id':gid,'linkage_id':link,'name':text(g.get('title')),'type':kind,'required':required,'min_selections':1 if required else 0,'max_selections':1 if kind=='TYPE_SINGLE_SELECT' else None,'source_selection_rules':rules,'source_default_index':g.get('defaultIndex'),'extra_props':deepcopy(extra),'size_effects':deepcopy(effects),'choices':choices})
        return out
    for f in arr(raw.get('fooditems'),'fooditems'):
        if not isinstance(f,dict):raise BlizzfullError('invalid_fooditem')
        fid=identifier(f.get('id'))
        if fid in seen_food:raise BlizzfullError('duplicate_fooditem_id')
        seen_food.add(fid)
        if identifier(f.get('restaurantID'))!=rid or identifier(f.get('locationID'))!=lid:raise BlizzfullError('foreign_fooditem')
        if f.get('specialType') not in (None,''):reasons.append('unsupported_fooditem_special_type')
        fooditems.append({'id':fid,'name':text(f.get('name')),'inactive':f.get('inactive'),'option_groups':groups(f.get('options'))})
    if not fooditems:raise BlizzfullError('missing_fooditem_definition')
    return {**base,'category_ids':expected['category_ids'],'fooditems':fooditems,'supported':not reasons,'unsupported_reasons':sorted(set(reasons))}

def raw_menu(catalog,details):
    return {'restaurant':catalog['restaurant'],'categories':catalog['categories'],'items':[{**i,**({'fooditems':details[i['id']]['fooditems'],'options_captured':True} if i['id'] in details else {'options_captured':False})} for i in catalog['items']], 'popular_ids':catalog['popular_ids'],'declared_hours':catalog['declared_hours']}
