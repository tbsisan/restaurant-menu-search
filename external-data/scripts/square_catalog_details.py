"""Repair incomplete embedded relations from observed native product/SKU routes."""
from copy import deepcopy
from urllib.parse import urlencode

from square_contract import SquareContractError,native_id,REQUIRED_RELATIONS
from square_data import decode_source,parse_products
from square_browser import api_base


def detail_url(proof,item_id,kind,page=1):
    root=api_base(proof['native'])+'/store-locations/'+proof['identity']['location_id']+'/products/'+native_id(item_id)
    if kind=='product':return root
    if kind!='skus' or type(page) is not int or page<1:raise SquareContractError('unsupported_detail_request')
    return root+'/skus'+('?' + urlencode({'page':page,'per_page':100}) if page>1 else '')


def needs_detail(row,identity,categories):
    """Only relation gaps trigger fallback; unsupported product schemas still reject."""
    for key in REQUIRED_RELATIONS:
        relation=row.get(key)
        if not isinstance(relation,dict) or not isinstance(relation.get('data'),list):return True
        pagination=relation.get('meta',{}).get('pagination')
        if pagination and (pagination.get('total_pages')!=1 or pagination.get('total')!=len(relation['data'])):return True
    if not row['skus']['data']:return True
    try:parsed=parse_products({'data':[row],'meta':{'pagination':{'current_page':1,'per_page':1,'count':1,'total':1,'total_pages':1}}},identity,categories)
    except SquareContractError as error:
        if error.code in ('incomplete_variant_price_range','missing_variants'):return True
        raise
    return not parsed['result'][0]['options_captured']


def merge_detail(original,product,sku_pages):
    source=decode_source(product);detail=source.get('data')
    if not isinstance(detail,dict) or detail.get('id')!=original['id']:raise SquareContractError('detail_identity_mismatch')
    related=set(REQUIRED_RELATIONS)|{'category'}
    if {k:v for k,v in original.items() if k not in related}!={k:v for k,v in detail.items() if k not in related}:
        raise SquareContractError('inventory_changed_during_detail')
    rows=[];plan=None;ids=set()
    for number,payload in enumerate(sku_pages,1):
        value=decode_source(payload);p=value['meta']['pagination'];data=value['data']
        if (not isinstance(data,list) or p['current_page']!=number or p['count']!=len(data)
                or any(type(p[k]) is not int or p[k]<1 for k in ('per_page','total','total_pages'))
                or p['total_pages']!=(p['total']+p['per_page']-1)//p['per_page']):
            raise SquareContractError('invalid_sku_pagination')
        if len(data)!=min(p['per_page'],p['total']-(number-1)*p['per_page']):raise SquareContractError('incomplete_sku_page')
        signature=(p['per_page'],p['total'],p['total_pages'])
        if plan is not None and plan!=signature:raise SquareContractError('inconsistent_sku_pagination')
        plan=signature
        for sku in data:
            if sku['id'] in ids:raise SquareContractError('duplicate_sku_id')
            ids.add(sku['id']);rows.append(sku)
    if not plan or len(sku_pages)!=plan[2] or len(rows)!=plan[1]:raise SquareContractError('incomplete_sku_pagination')
    result=deepcopy(original)
    for key in ('categories','options','modifiers'):
        if key not in detail:raise SquareContractError('incomplete_detail_relations')
        result[key]=deepcopy(detail[key])
    # Native detail's primary category is expanded; the list has its three-field projection.
    primary=detail.get('category',{}).get('data')
    projected={k:primary[k] for k in ('id','site_category_id','name')} if primary else None
    current=original.get('category',{}).get('data')
    if current is not None and {k:current[k] for k in ('id','site_category_id','name')}!=projected:
        raise SquareContractError('detail_category_mismatch')
    result['category']=deepcopy(original['category']) if current else {'data':projected}
    result['skus']={'data':rows}
    return result


def expanded_source(payload,details):
    value=decode_source(payload);mapping={d['item_id']:d for d in details}
    if len(mapping)!=len(details) or not set(mapping)<={r['id'] for r in value['data']}:raise SquareContractError('invalid_detail_bindings')
    for index,row in enumerate(value['data']):
        if row['id'] in mapping:
            d=mapping[row['id']];value['data'][index]=merge_detail(row,d['product'],d['skus'])
    return value
