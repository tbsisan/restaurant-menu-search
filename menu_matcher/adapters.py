"""Adapters retain source IDs; row IDs are snapshot-local when source IDs are absent."""
import hashlib
import json
import re
from pathlib import Path
from .engine import Item, norm


def cents(value):
    if value is None: return None
    from decimal import Decimal
    match=re.fullmatch(r'\s*\$?\s*(\d+(?:\.\d{1,2})?)\s*\+?\s*',str(value))
    return int(Decimal(match[1])*100) if match else None


def clean_options(value):
    if isinstance(value,list):
        return [clean_options(x) for x in value if not (isinstance(x,dict) and x.get('type')=='item')]
    if isinstance(value,dict):return {k:clean_options(v) for k,v in value.items()}
    return value


def load_menu(path, restaurant_id, source, mode='unknown'):
    path=Path(path);raw=path.read_bytes();digest=hashlib.sha256(raw).hexdigest()
    data=json.loads(raw)
    if isinstance(data,dict) and 'modes' in data:
        if mode not in data['modes']:raise ValueError('Page-price input requires --left-mode/--right-mode pickup or delivery')
        data=data['modes'][mode]
    if isinstance(data,dict): rows=data.get('items',data.get('result'))
    else: rows=data
    if not isinstance(rows,list):raise ValueError('Expected canonical items, DoorDash items, or Toast result array')
    items={}
    popularity=[]
    for i,row in enumerate(rows):
        header=(row.get('item_page') or {}).get('itemHeader') or {}
        name=row.get('name',row.get('title',header.get('name','')))
        if not name:continue
        source_id=row.get('id',row.get('item_id',header.get('id')))
        ident=str(source_id) if source_id is not None else f'{digest[:16]}:row:{i}'
        category=row.get('category',row.get('section','')) or ''
        is_popularity=norm(category)=='most ordered'
        if ident in items and not is_popularity:
            # Only repeated source IDs can be deduplicated. Different names/prices are ambiguous.
            old=items[ident]
            candidate_price=row.get('price_cents',header.get('unitAmount'))
            if candidate_price is None:candidate_price=cents(row.get('price',row.get('card_price')))
            if old.name != name or old.price_cents != candidate_price:raise ValueError(f'Conflicting duplicate ID {ident}')
            continue
        price=row.get('price_cents',header.get('unitAmount'))
        if price is None:price=cents(row.get('price',row.get('card_price')))
        if price is not None and (not isinstance(price,int) or isinstance(price,bool) or price<0):raise ValueError('price_cents must be a nonnegative integer')
        item=Item(id=ident,restaurant_id=restaurant_id,source=source,name=name,
                         category=category,
                         description=row.get('description',header.get('description','')) or '',
                         options=clean_options(row.get('options', (row.get('item_page') or {}).get('optionLists',[])) or []),
                         price_cents=price,currency=row.get('currency',header.get('currency','USD')),
                         price_basis=row.get('price_basis','base'),fulfillment=row.get('fulfillment',mode),
                         promotion=bool(row.get('promotion',row.get('on_promotion',False))),
                         attributes=row.get('attributes',{}),
                         provenance=dict(path=str(path),sha256=digest,row=i,id_scope='source' if source_id is not None else 'snapshot'))
        if is_popularity:popularity.append(item)
        else:items[ident]=item
    return list(items.values())+popularity
