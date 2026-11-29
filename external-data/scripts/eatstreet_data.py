"""Offline EatStreet v2 extraction; raw source fields remain available verbatim."""
from __future__ import annotations
import copy
from decimal import Decimal, InvalidOperation
from eatstreet_contract import EatStreetError, native_id, canonical_url, digest

RULE_PROVENANCE = {'source': 'eatstreet-v1/app-source-slices.json',
                   'rules': ['getParsedOptions', 'isRequiredOption', 'isRequiredCheckbox', 'selectDefaultOptions'],
                   'basis': 'observed application code plus native Fish Station comparisons'}

def cents(value):
    if type(value) not in (int, float): raise EatStreetError('invalid_price')
    try:
        v = Decimal(str(value)) * 100
        if not v.is_finite() or v < 0 or v != v.to_integral_value(): raise ValueError()
        return int(v)
    except (InvalidOperation, ValueError): raise EatStreetError('invalid_price') from None


def fields(row, required):
    if not isinstance(row, dict) or not set(required) <= row.keys(): raise EatStreetError('missing_source_fields')


def text(value):
    if not isinstance(value, str) or not value.strip(): raise EatStreetError('invalid_source_text')
    return value


def flag(value):
    if type(value) is not bool: raise EatStreetError('invalid_source_flag')
    return value


def integer(value):
    if type(value) is not int or value < 0: raise EatStreetError('invalid_source_integer')
    return value


def unique(rows, *, negative=False):
    if not isinstance(rows, list): raise EatStreetError('missing_source_array')
    out = {}
    for r in rows:
        fields(r, ['id']); key = native_id(r['id'], negative=negative)
        if key in out:
            if out[key] != r: raise EatStreetError('conflicting_duplicate_id')
            continue
        out[key] = r
    return out


def parse_restaurant(row, source_url, expected_id=None):
    fields(row, ['id','name','vanityUrl','timezone','address','city','state','zip','pickup','hours','pickupHours'])
    ident = native_id(row['id']); url = canonical_url(source_url)
    if expected_id is not None and ident != native_id(expected_id): raise EatStreetError('restaurant_identity_mismatch')
    if row['vanityUrl'] != '/' + url.rsplit('/',1)[1]: raise EatStreetError('restaurant_identity_mismatch')
    for k in ('name','address','city','state','zip','timezone'): text(row[k])
    flag(row['pickup'])
    # Keep the source's legacy alias, but canonicalize only the known IANA alias.
    timezone = 'America/New_York' if row['timezone'] == 'US/Eastern' else row['timezone']
    return {'restaurant_id': ident, 'name': row['name'], 'source_url': url,
            'slug': url.rsplit('/',1)[1], 'timezone': timezone, 'source_timezone': row['timezone'],
            'declared_hours': {k:copy.deepcopy(row[k]) for k in ('hours','pickupHours','specialHoursList','closedDates') if k in row},
            'availability_observation': {k:copy.deepcopy(row[k]) for k in ('currentlyOpen','isWithinPickupHours','isWithinDeliveryHours','paused','manuallyClosed','futureOrdering','allowsPickupTimes','pickup','delivery','hidden','visible','isOpenFor','isOrderingRestaurant') if k in row},
            'raw': copy.deepcopy(row)}


def parse_catalog(menu, restaurant):
    fields(menu, ['categories','products'])
    cats = unique(menu['categories'],negative=True); products = unique(menu['products'])
    rid = restaurant['restaurant_id']; memberships = {pid:[] for pid in products}; categories=[]; items=[]
    for cid, c in cats.items():
        if int(cid)<0 and c.get('name')=='Popular Items' and str(c.get('restaurantId'))==rid:
            source_ids=c.get('productIds',[])
            if not isinstance(source_ids,list):raise EatStreetError('missing_source_array')
            shelf=list(dict.fromkeys(native_id(i) for i in source_ids))
            if any(i not in products for i in shelf):raise EatStreetError('missing_category_product')
            categories.append({'id':cid,'name':c['name'],'item_ids':shelf, 'metadata_only':True,
                               'role':'popular_items_shelf','raw':copy.deepcopy(c)})
            continue
        fields(c,['name','productIds','restaurantId','sortOrder','deleted','invisible'])
        if native_id(c['restaurantId']) != rid: raise EatStreetError('category_restaurant_mismatch')
        if not isinstance(c['productIds'],list): raise EatStreetError('missing_source_array')
        ids = list(dict.fromkeys(native_id(i) for i in c['productIds']))
        if any(i not in products for i in ids): raise EatStreetError('missing_category_product')
        for pid in ids: memberships[pid].append(cid)
        categories.append({'id':cid,'name':text(c['name']),'description':c.get('descriptionText',c.get('description','')),
                           'item_ids':ids,'sort_order':integer(c['sortOrder']),'declared_hours':c.get('hours'),
                           'declared_hours_present':'hours' in c,
                           'deleted':flag(c['deleted']),'invisible':flag(c['invisible']), 'metadata_only':int(cid)<0 and not ids,
                           'raw':copy.deepcopy(c)})
    for pid, p in products.items():
        fields(p,['restaurantId','name','price','categories','categoryId','sortOrder','type','assemblyOptions','stipulations',
                  'invisible','temporarilyInvisible','deleted','pickupOnly','deliveryOnly','canAddProduct'])
        if native_id(p['restaurantId']) != rid: raise EatStreetError('product_restaurant_mismatch')
        if not isinstance(p['categories'],list) or set(map(str,p['categories'])) != set(memberships[pid]):
            raise EatStreetError('product_category_mismatch')
        if str(p['categoryId']) not in memberships[pid]: raise EatStreetError('product_category_mismatch')
        if not isinstance(p['assemblyOptions'],dict) or p['assemblyOptions'].get('addOptionGroups') is not False:
            raise EatStreetError('unsupported_bulk_assembly')
        if not isinstance(p['stipulations'],list): raise EatStreetError('missing_source_array')
        flags={k:flag(p[k]) for k in ('invisible','temporarilyInvisible','deleted','pickupOnly','deliveryOnly','canAddProduct')}
        items.append({'id':pid,'restaurant_id':rid,'name':text(p['name']),'description':p.get('descriptionText',p.get('description','')),
                      'category_ids':memberships[pid],'price':p['price'],'price_cents':cents(p['price']),
                      'sort_order':integer(p['sortOrder']),'source_product_type':p['type'],'flags':flags,
                      'assembly_options':copy.deepcopy(p['assemblyOptions']),'stipulations':copy.deepcopy(p['stipulations']),
                      'number_allowed_per_order':p.get('numberAllowedPerOrder'), 'detail_status':'unexpanded',
                      'raw':copy.deepcopy(p)})
    return {'schema_version':1,'platform':'eatstreet','restaurant':copy.deepcopy(restaurant),'categories':categories,'items':items,
            'inventory_signature':digest({'categories':categories,'items':items}),
            'scope':'served_bulk_catalog','all_dayparts_verified':False}


def _numeric(value):
    try: return str(value).strip() != '' and Decimal(str(value)).is_finite()
    except InvalidOperation: return False


def parse_options(rows, product):
    groups=[]; unsupported=[]
    seen_options={}; seen_values={}
    for gid, g in unique(rows).items():
        if g.keys()-{'name','id','productId','minPermitted','maxCount','options','type','created','deleted','sortOrder'}:
            unsupported.append('unverified_group_fields')
        fields(g,['productId','name','minPermitted','maxCount','options','type','deleted','sortOrder'])
        if native_id(g['productId']) != product['id']: raise EatStreetError('wrong_product_options')
        minimum=integer(g['minPermitted']); maximum=integer(g['maxCount']); options=[]
        for oid, o in unique(g['options']).items():
            if o.keys()-{'name','id','optionGroupId','type','values','created','deleted','sortOrder'}:
                unsupported.append('unverified_option_fields')
            fields(o,['optionGroupId','type','values','deleted','sortOrder'])
            if native_id(o['optionGroupId']) != gid: raise EatStreetError('wrong_option_group')
            if oid in seen_options and seen_options[oid] != o: raise EatStreetError('conflicting_duplicate_id')
            seen_options[oid]=o; values=[]
            for vid,v in unique(o['values']).items():
                if v.keys()-{'name','displayName','id','optionId','price','originalPrice','isOutOfStock','isDefault','type','count','sortOrder',
                             'provider_id','created','deleted','temporaryId','estimatedPrice'}:
                    unsupported.append('unverified_value_fields')
                if v.get('estimatedPrice') is not None:unsupported.append('unverified_estimated_option_price')
                fields(v,['optionId','name','displayName','type','price','count','isDefault','isOutOfStock','deleted','sortOrder'])
                if native_id(v['optionId']) != oid: raise EatStreetError('wrong_value_option')
                if v.get('notAnOption') or v['name']=='Select One': raise EatStreetError('synthetic_source_choice')
                if vid in seen_values and seen_values[vid] != v: raise EatStreetError('conflicting_duplicate_id')
                seen_values[vid]=v
                if v['type'] != o['type']: unsupported.append('mixed_option_value_types')
                values.append({'id':vid,'option_id':oid,'name':text(v['name']),'display_name':v['displayName'],
                               'price':v['price'],'price_cents':cents(v['price']),'count':integer(v['count']),
                               'is_default':flag(v['isDefault']),'is_out_of_stock':flag(v['isOutOfStock']),
                               'deleted':flag(v['deleted']),'sort_order':integer(v['sortOrder']),'source_type':v['type'],'raw':copy.deepcopy(v)})
            if not values: raise EatStreetError('empty_option_values')
            typ=o['type']; required=None; defaults=[]
            if typ=='OTHER':
                # Native app prepends a non-source placeholder for nonnumeric last values.
                # Required follows the observed placeholder path, even with minPermitted=0.
                required=not _numeric(values[-1]['name'])
                defaults=[] if required else [v['id'] for v in values if v['is_default']] or [values[0]['id']]
                if any(v['count'] not in (0,1) for v in values): unsupported.append('unverified_other_weighted_count')
            elif typ in ('PICK_X','CHECKBOX'):
                required=False # Required applies to the group's selection count.
                app_values=list(reversed(values)) if typ=='CHECKBOX' and values[0]['name']=='Yes' else values
                defaults=[v['id'] for v in values if v['is_default']] or [app_values[0]['id']]
                if len(values)!=2 or {v['name'] for v in values}!={'Yes','No'} or any(v['count']!=int(v['name']=='Yes') for v in values):
                    unsupported.append('unverified_binary_value_semantics')
            else: unsupported.append('unsupported_option_type:'+str(typ))
            if sum(v['is_default'] for v in values)>1:unsupported.append('unverified_multiple_defaults')
            rule_provenance=copy.deepcopy(RULE_PROVENANCE)
            if typ=='CHECKBOX':rule_provenance['native_comparison']='eatstreet-coverage-v2/amar-broccoli-selected.json: $13.99+$2.25=$16.24, cart empty; closed preview'
            options.append({'id':oid,'group_id':gid,'name':o.get('name'),'source_type':typ,'values':values,
                            'interpretation':{'required':required,'default_value_ids':defaults,'provenance':rule_provenance},
                            'deleted':flag(o['deleted']),'sort_order':integer(o['sortOrder']),'raw':copy.deepcopy(o)})
        if not options: unsupported.append('empty_group_options')
        types={o['source_type'] for o in options}
        if len(types)>1:unsupported.append('unverified_mixed_group_option_types')
        if maximum and minimum>maximum:unsupported.append('unverified_group_bounds')
        group_required=(minimum!=0) if types in ({'PICK_X'},{'CHECKBOX'}) else any(o['interpretation']['required'] is True for o in options)
        if g['type'] not in (None,'OTHER','PICK_X','CHECKBOX'): unsupported.append('unsupported_group_type:'+str(g['type']))
        groups.append({'id':gid,'product_id':product['id'],'name':text(g['name']),'source_type':g['type'],
                       'min_permitted':minimum,'max_count':maximum,'options':options,
                       'interpretation':{'required':group_required,'derived_option_type':next(iter(types)) if len(types)==1 else None,
                                         'provenance':copy.deepcopy(RULE_PROVENANCE)},'raw':copy.deepcopy(g)})
    if product.get('source_product_type') != 0:
        unsupported.append('unsupported_product_type')
        if product.get('source_product_type')==3:unsupported.append('bundle_children_unexpanded')
    return {'product_id':product['id'],'restaurant_id':product['restaurant_id'],'groups':groups,
            'detail_status':'unsupported' if unsupported else 'source_confirmed_optionless' if not rows else 'supported',
            'supported':not unsupported,'unsupported_rules':sorted(set(unsupported)),
            'raw':copy.deepcopy(rows),'pricing_model':'base_plus_selected_value_charges'}


def selection_total(product, detail, selected_value_ids):
    wanted=set(selected_value_ids); found={}; total=product['price_cents']
    for g in detail['groups']:
        for o in g['options']:
            for v in o['values']:
                if v['id'] in wanted: found[v['id']]=v['price_cents']
    if set(found)!=wanted: raise EatStreetError('unknown_selected_value')
    return total+sum(found.values())


def raw_menu(catalog,details,*,fulfillment_verified=False):
    """Project provider trees into the project's standard sections/result shape.

    One result row per native product retains all category IDs. Popular shelves
    remain section metadata and never create another result/detail task.
    """
    names={c['id']:c['name'] for c in catalog['categories']}
    sections=[{'section_id':c['id'],'name':c['name'],'description':c.get('description',''),
               'item_ids':c['item_ids'],'metadata_only':c.get('metadata_only',False),
               'declared_hours':c.get('declared_hours'),'source_metadata':copy.deepcopy(c['raw'])}
              for c in catalog['categories']]
    rows=[]
    for p in catalog['items']:
        d=details.get(p['id']);status=d['detail_status'] if d else 'unexpanded'
        if d and not fulfillment_verified:status='preview_'+status
        rows.append({'item_id':p['id'],'restaurant_id':p['restaurant_id'],'section_id':str(p['raw']['categoryId']),
                     'section':names[str(p['raw']['categoryId'])],'section_ids':p['category_ids'],
                     'name':p['name'],'description':p['description'],'price':p['price'],'price_cents':p['price_cents'],
                     'source_availability':p['flags'],'source_metadata':{'assembly_options':p['assembly_options'],
                     'stipulations':p['stipulations'],'number_allowed_per_order':p['number_allowed_per_order'],'raw':copy.deepcopy(p['raw'])},
                     'option_capture_status':status,'option_groups':copy.deepcopy(d['groups']) if d else None,
                     'unsupported_rules':d['unsupported_rules'] if d else [],'upsell_groups':None})
    return {'restaurant':copy.deepcopy(catalog['restaurant']),'sections':sections,'result':rows,
            'inventory':{'scope':catalog['scope'],'categories':len(sections),'unique_items':len(rows),'inventory_validated':True,
                         'fulfillment_verified':fulfillment_verified,'all_dayparts_verified':False},
            'currency':'USD','order_mode_verified':fulfillment_verified}
