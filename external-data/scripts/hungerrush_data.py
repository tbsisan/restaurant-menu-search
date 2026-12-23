"""Offline extraction of source-backed HungerRush catalog and complete form fragments."""
from copy import deepcopy
from decimal import Decimal
import json
import re
from urllib.parse import urljoin, urlsplit,parse_qs,quote
from bs4 import BeautifulSoup
from hungerrush_contract import *

def _pairs(rows):
    d={}
    for k,v in rows:
        if k in d: raise HungerRushError('duplicate_json_key')
        d[k]=v
    return d

def decode_source(value):
    try:
        return json.loads(value,object_pairs_hook=_pairs,parse_constant=lambda _: (_ for _ in ()).throw(ValueError())) if isinstance(value,(str,bytes)) else deepcopy(value)
    except (ValueError,TypeError,UnicodeError): raise HungerRushError('malformed_json') from None

def validate_packet(packet, identity, *, kind, item_id=None):
    if (not isinstance(packet,dict) or packet.get('status')!=200 or type(packet.get('status'))is not int
            or packet.get('method','GET')!='GET' or packet.get('credentials_mode','same-origin')!='same-origin'
            or not isinstance(packet.get('body'),str) or packet.get('requested_url')!=packet.get('url',packet.get('response_url'))):
        raise HungerRushError('rejected_response')
    mime=(packet.get('content_type')or '').split(';')[0].strip().lower()
    if mime!=('text/html'if kind=='category'else'application/json'): raise HungerRushError('unexpected_content_type')
    validate_request(packet['requested_url'],identity,kind=kind,item_id=item_id)
    return packet['body']

def parse_shell(html, url):
    # The current native shell uses #groups/category hashes for client navigation.
    # They are UI state, not HTTP source identity or a request route.
    parsed_url=urlsplit(url);url=parsed_url._replace(fragment='').geturl()
    s=BeautifulSoup(html,'html.parser')
    config=[e.get_text()for e in s.select('script')if 'hrush.config ='in e.get_text()]
    if len(config)!=1:raise HungerRushError('unsupported_shell_generation')
    t=config[0];identity={'source_schema':SOURCE_SCHEMA,'source_url':canonical_url(url)}
    for key,source in [('site_id','siteId'),('business_id','businessId'),('store_id','storeId'),('source_version','version')]:
        m=re.search(r'\b'+source+r'\s*:\s*(?:"([^"]+)"|(\d+))',t)
        if not m:raise HungerRushError('missing_identity_field',source)
        identity[key]=m.group(1)or m.group(2)
    bundles=[urljoin(url,e['src'])for e in s.select('script[src]')if '/bundles/jsapplibs' in e['src']]
    if len(bundles)!=1:raise HungerRushError('unsupported_source_bundle')
    identity['bundle_url']=bundles[0]
    location=s.select_one('.OTAddressWrapper')
    if location is None:raise HungerRushError('missing_native_location')
    identity['native_location']={}
    for key,selector in [('name','h4'),('street_address','.address1'),('city_state_postal','.citystate'),('phone','.phone')]:
        node=location.select_one(selector)
        if node is None or not node.get_text(' ',strip=True):raise HungerRushError('missing_native_location_field',key)
        identity['native_location'][key]=node.get_text(' ',strip=True)
    validate_identity(identity,url)
    endpoints=[];endpoint_elements=[];excluded=[]
    for e in s.select('[data-endpoint]'):
        endpoint=quote(urljoin(url,e['data-endpoint']),safe=':/?&=%');row={'url':endpoint,'label':e.get_text(' ',strip=True),'raw_attributes':dict(e.attrs)}
        try:validate_request(endpoint,identity,kind='category')
        except HungerRushError:excluded.append(row);continue
        if endpoint not in [r['url']for r in endpoints]:
            endpoints.append(row);endpoint_elements.append((e,row))
    if not endpoints:raise HungerRushError('missing_category_endpoints')
    mode_match=re.search(r'orderType\s*:\s*"([^"]*)"',t);raw_mode=mode_match.group(1)if mode_match else None
    native_carryout=any("changeOrderType('Carryout')"in e.get('onclick','')and e.get_text(' ',strip=True).startswith('Carryout')for e in s.select('button.storefront'))
    from hungerrush_daypart import extract_shell_daypart_metadata
    shell_meta=extract_shell_daypart_metadata(s,endpoint_elements)
    return {'identity':identity,'categories':endpoints,'excluded_navigation':excluded,'source_order_type':raw_mode,
            'mode_selected':'pickup'if raw_mode in ('Web-Pickup','Web Pickup')and native_carryout else None,
            'orderable_verified':False,'store_status':shell_meta['store_status'],
            'featured_deals':shell_meta['featured_deals'],'category_schedule_hints':shell_meta['category_schedule_hints']}

def parse_category(packet, identity, category):
    s=BeautifulSoup(validate_packet(packet,identity,kind='category'),'html.parser');rows=[];placeholders=[]
    expected='.ItemsPlaceholder'if 'Name'in parse_qs(urlsplit(packet['requested_url']).query)else'.GroupsPlaceholder'
    if len(s.select(expected))!=1:raise HungerRushError('unsupported_category_fragment')
    for e in s.select('[data-item-id]'):
        attrs=dict(e.attrs);ident=e.get('data-item-id')
        if not ident:placeholders.append({'name':e.get('data-item-display'),'raw_attributes':attrs});continue
        if not re.fullmatch(r'i\d+',ident):raise HungerRushError('unsupported_item_id')
        flag=e.get('data-item-hasoptions')
        if flag not in ('True','False'):raise HungerRushError('unknown_hasoptions_flag')
        price=e.select_one('.itemPrice');description=e.select_one('p')
        row={'item_id':ident,'name':e.get('data-item-display'),'description':description.get_text(' ',strip=True)if description else None,
             'displayed_price_text':price.get_text(' ',strip=True)if price else None,'memberships':[category],
             'has_options':flag=='True','request_context':{'style':e.get('data-item-style',''),'size':e.get('data-item-size','')},
             'raw_attributes':attrs}
        if not row['name']:raise HungerRushError('missing_item_name')
        rows.append(row)
    if not rows and not placeholders:raise HungerRushError('empty_category_unverified')
    return {'items':rows,'category':category,'placeholders':placeholders,'catalog_acquired':True}

def _choice(e):
    return {'id':e.get('id'),'value':e.get('value'),'label':e.get_text(' ',strip=True),
            'selected':e.has_attr('selected'),'raw_attributes':dict(e.attrs),'additive_price_cents':None}

def _nested_parent(s, preference):
    """Modifiers can belong to the item linked by a required choice (a dinner's salad).
    The form only renders the selected choice's list, so no other choice may link an item."""
    select=s.find('select',id=preference)
    linked=[o for o in select.select('option')if o.get('data-itm')]if select else []
    if len(linked)!=1 or not linked[0].has_attr('selected'):raise HungerRushError('nested_choice_modifiers_incomplete')
    return {'preference':preference,'value':linked[0].get('value')}

def _listed_price_supported(text, preferences):
    """Without a size selector, accept one listed price, or a base-to-maximum range that
    the add-on prices printed in required choices ("BBQ Sauce- $0.99") explain exactly."""
    text=(text or '').strip()
    if re.fullmatch(r'\$\d+\.\d{2}',text):return True
    if not re.fullmatch(r'\$\d+\.\d{2} - \$\d+\.\d{2}',text):return False
    low,high=[Decimal(x)for x in re.findall(r'\d+\.\d{2}',text)]
    most=sum(max([Decimal(m[1])for c in p['choices']if (m:=re.search(r'-\s*\$(\d+\.\d{2})$',c['label']))],default=Decimal(0))
             for p in preferences if 'data-val-required'in p['raw_attributes'])
    return most>0 and low+most==high

def parse_detail(packet, identity, item):
    body=validate_packet(packet,identity,kind='detail',item_id=item['item_id'])
    query=parse_qs(urlsplit(packet['requested_url']).query,keep_blank_values=True)
    if any(query.get(k,[v])!=[v]for k,v in item['request_context'].items()):raise HungerRushError('request_style_size_mismatch')
    d=decode_source(body)
    if not isinstance(d,dict)or d.get('Success')is not True:raise HungerRushError('application_error')
    if set(d)!={'Success','htmlType','title','html','ConsumerId','FailureCategory'}:raise HungerRushError('unsupported_envelope_fields')
    if d.get('title')!='Customize '+item['name']:raise HungerRushError('envelope_item_name_mismatch')
    if type(d.get('htmlType'))is not int or d['htmlType']!=1:raise HungerRushError('unsupported_html_type')
    if d.get('FailureCategory'):raise HungerRushError('application_failure_category')
    if d.get('ConsumerId')not in ('',None):raise HungerRushError('unsupported_authenticated_context')
    if not isinstance(d.get('html'),str)or not d['html'].strip():raise HungerRushError('missing_form')
    s=BeautifulSoup(d['html'],'html.parser');ident=item['item_id'];prefix=s.select('input[name=prefix]')
    if len(prefix)!=1 or prefix[0].get('value')!=ident or prefix[0].get('id')!=ident:raise HungerRushError('form_item_mismatch')
    wrappers=s.select('.sizesWrapper')
    if len(wrappers)>1 or wrappers and wrappers[0].get('id')!=ident+'_sizes':raise HungerRushError('missing_form')
    # A fixed-size item omits the size selector entirely; its only base price is the listed one.
    if not wrappers and not s.find('input',attrs={'name':ident+'_qty'}):raise HungerRushError('missing_form')
    init=re.findall(r'hrush\.menuitem\.init\(([^;]*)\)',d['html'])
    if len(init)!=1:raise HungerRushError('unsupported_form_generation')
    args=re.findall(r"'([^']*)'",init[0])
    if len(args)!=8 or args[0]!=ident:raise HungerRushError('unsupported_form_generation')
    if args[6]not in ('False','True'):raise HungerRushError('unknown_price_display_flag')
    all_ids=[e['id']for e in s.select('[id]')]
    if len(all_ids)!=len(set(all_ids)):raise HungerRushError('duplicate_control_id')
    controls=[];sizes=[];mods=[];preferences=[];halves=[];unresolved=[]
    for e in s.select('input,select,textarea'):
        attrs=dict(e.attrs);cid=e.get('id');name=e.get('name','');kind=e.get('type','text')if e.name=='input'else e.name
        label=s.find('label',attrs={'for':cid})if cid else None
        row={'id':cid,'name':name,'control_type':kind,'value':e.get('value'), 'label':label.get_text(' ',strip=True)if label else None,
             'selected':e.has_attr('checked'),'raw_attributes':attrs,'additive_price_cents':None}
        if e.name=='select':row['choices']=[_choice(o)for o in e.select('option')]
        controls.append(row)
        if kind=='radio'and name==ident+'_size':
            price=label.select_one('.SzPrice')if label else None
            if not price or not re.fullmatch(r'\$\d+\.\d{2}',price.get_text(strip=True)):raise HungerRushError('invalid_size_price')
            row['absolute_price_cents']=int(Decimal(price.get_text(strip=True)[1:])*100)
            row['required_source_attributes']={k:v for k,v in attrs.items()if k.startswith('data-val-required')}
            sizes.append(row)
        elif kind=='checkbox':
            nested=re.fullmatch('('+re.escape(ident)+r'_pref_p\d+)_mod_\w+_c',cid or '')
            if nested:row['parent_choice']=_nested_parent(s,nested[1])
            elif not cid or not cid.startswith(ident+'_mod_')or not cid.endswith('_c'):raise HungerRushError('unsupported_checkbox')
            select=s.find('select',id=cid[:-2]+'_s');row['quantity_choices']=[_choice(o)for o in select.select('option')]if select else []
            mods.append(row)
        elif kind=='radio'and cid and re.fullmatch(re.escape(ident)+r'_mod_m\d+_[123]',cid):
            base=cid.rsplit('_',1)[0]
            if not s.find('input',id=base+'_c'):raise HungerRushError('broken_placement_reference')
            row['placement_reference']=base
        elif e.name=='select'and'prefmods'in e.get('class',[]):preferences.append(row)
        elif e.name=='select'and cid==ident+'_h2':halves.append(row)
        elif e.name=='select'and cid and cid.endswith('_s')and s.find('input',id=cid[:-2]+'_c'):pass
        elif kind=='hidden':pass
        elif kind=='text'and name in (ident+'_qty','ItmNotes'):pass
        else:unresolved.append({'code':'unsupported_control','id':cid,'type':kind})
    if wrappers and not sizes or sizes and not wrappers:raise HungerRushError('unsupported_no_size_form')
    if not sizes and not _listed_price_supported(item.get('displayed_price_text'),preferences):raise HungerRushError('unsupported_no_size_form')
    refs=set()
    for e in s.select('[data-nomods],[data-mods]'):
        for attr in ('data-nomods','data-mods'):refs.update(x for x in e.get(attr,'').split(',')if x)
    if not refs<={m['name']for m in mods}:raise HungerRushError('broken_modifier_reference')
    return {'item_id':ident,'name':item['name'],'memberships':deepcopy(item['memberships']),'request_context':deepcopy(item['request_context']),
            'envelope':{k:v for k,v in d.items()if k!='html'},'sizes':sizes,'modifiers':mods,'preferences':preferences,'half_controls':halves,
            'controls':controls,'sizes_wrapper_attributes':dict(wrappers[0].attrs)if wrappers else None,'initialization_args':args,
            'coverage':{'size_base_prices':bool(sizes),'observed_controls':not unresolved,'numeric_additive_charges':False,'interpreted_broader_rules':False},
            'unresolved':unresolved+[{'code':'numeric_additive_charges_unavailable'},{'code':'broader_cardinality_and_pricing_rules_uninterpreted'}],
            'show_modifier_prices':args[6]=='True'}
