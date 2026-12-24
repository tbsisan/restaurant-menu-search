"""Adapters retain source IDs; row IDs are snapshot-local when source IDs are absent."""
import hashlib
import json
import re
from dataclasses import replace
from pathlib import Path
from .engine import Item, norm


def cents(value):
    if value is None: return None
    from decimal import Decimal
    match=re.fullmatch(r'\s*\$?\s*(\d+(?:\.\d{1,2})?)\s*\+?\s*',str(value))
    return int(Decimal(match[1])*100) if match else None


def row_price(row, header):
    """Return (cents, basis). Grubhub shows "$14.19+" when a required choice sets the price."""
    price=row.get('price_cents',row.get('price_minor_units',header.get('unitAmount')))
    if price is None:price=cents(row.get('price',row.get('card_price')))
    basis=row.get('price_basis','base')
    if price is None and isinstance(row.get('price_text'),str):
        price=cents(row['price_text'])
        if row['price_text'].strip().endswith('+'):basis='required_minimum'
    return price,basis


def clean_options(value):
    if isinstance(value,list):
        return [clean_options(x) for x in value if not (isinstance(x,dict) and x.get('type')=='item')]
    if isinstance(value,dict):return {k:clean_options(v) for k,v in value.items()}
    return value


def _resolve_option_ref(value, table):
    if isinstance(value, str) and value in table:
        value = table[value]
    if isinstance(value, list):
        return [_resolve_option_ref(x, table) for x in value]
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k == 'nested_group_ids' and isinstance(v, list):
                out['nested'] = [_resolve_option_ref(x, table) for x in v]
            elif k in ('options', 'nested', 'nestedExtrasList', 'defaultOptionListsList', 'optionLists', 'option_groups', 'child_option_groups'):
                out[k] = _resolve_option_ref(v, table)
            else:
                out[k] = v
        return out
    return value


def load_menu(path, restaurant_id, source, mode='unknown'):
    path=Path(path);raw=path.read_bytes();digest=hashlib.sha256(raw).hexdigest()
    data=json.loads(raw)
    if isinstance(data,dict) and 'modes' in data:
        if mode not in data['modes']:raise ValueError('Page-price input requires --left-mode/--right-mode pickup or delivery')
        data=data['modes'][mode]
    option_table = data.get('option_groups_table') if isinstance(data, dict) and isinstance(data.get('option_groups_table'), dict) else None
    if isinstance(data,dict):
        rows=data.get('items',data.get('result'))
        if rows is None and isinstance(data.get('menu_sections'), list):
            rows=[{**item, 'category': item.get('category') or sec.get('section','')}
                  for sec in data['menu_sections'] if isinstance(sec, dict)
                  for item in (sec.get('items') or []) if isinstance(item, dict)]
        elif rows is None and isinstance((data.get('menu') or {}).get('sections'), list):
            rows=[{**item, 'category': item.get('category') or sec.get('name','')}
                  for sec in data['menu']['sections'] if isinstance(sec, dict)
                  for item in (sec.get('items') or []) if isinstance(item, dict)]
    else: rows=data
    if not isinstance(rows,list):raise ValueError('Expected canonical items, DoorDash items, or Toast result array')
    items={}
    popularity=[]
    for i,row in enumerate(rows):
        header=(row.get('item_page') or {}).get('itemHeader') or {}
        name=row.get('name',row.get('title',header.get('name','')))
        if not name:continue
        source_id=row.get('id',row.get('item_id',row.get('source_item_id',row.get('platform_item_id',header.get('id')))))
        ident=str(source_id) if source_id is not None else f'{digest[:16]}:row:{i}'
        category=row.get('category',row.get('section','')) or ''
        memberships = row.get('sections')
        sections = (
            [section for section in memberships if isinstance(section, str) and section.strip()]
            if isinstance(memberships, list) else []
        )
        shelf = next((section for section in [category, *sections] if norm(section) == 'most ordered'), None)
        if not category or norm(category) == 'most ordered':
            category = next(
                (section for section in sections if norm(section) != 'most ordered'),
                category or shelf or '',
            )
        shelf_only = norm(category) == 'most ordered'
        if ident in items and not shelf_only:
            # Only repeated source IDs can be deduplicated. Different names/prices are ambiguous.
            old=items[ident]
            if old.name != name or old.price_cents != row_price(row,header)[0]:raise ValueError(f'Conflicting duplicate ID {ident}')
            if shelf is None:
                continue
        price,price_basis=row_price(row,header)
        if price is not None and (not isinstance(price,int) or isinstance(price,bool) or price<0):raise ValueError('price_cents must be a nonnegative integer')
        raw_options = row.get('options')
        if raw_options is None:
            raw_options = row.get('option_group_ids')
        if raw_options is None:
            raw_options = row.get('option_groups')
        if raw_options is None:
            raw_options = (row.get('item_page') or {}).get('optionLists', [])
        if option_table is not None and raw_options:
            raw_options = _resolve_option_ref(raw_options, option_table)
        attrs = dict(row.get('attributes') or {})
        for dp_key in ('dayparts', 'observed_slices', 'daypart_variant', 'canonical_source_item_id'):
            if row.get(dp_key) is not None and dp_key not in attrs:
                attrs[dp_key] = row[dp_key]
        # DoorDash writes some descriptions itself; they are not the restaurant's words.
        if row.get('description_ai_generated') or 'using ai' in str(header.get('secondaryDescription') or '').lower():
            attrs['description_ai_generated'] = True
        item=Item(id=ident,restaurant_id=restaurant_id,source=source,name=name,
                         category=category,
                         description=row.get('description',row.get('ingredients_or_description',header.get('description',''))) or '',
                         options=clean_options(raw_options or []),
                         price_cents=price,currency=row.get('currency',header.get('currency','USD')),
                         price_basis=price_basis,fulfillment=row.get('fulfillment',mode),
                         promotion=bool(row.get('promotion',row.get('on_promotion',False))),
                         attributes=attrs,
                         provenance=dict(path=str(path),sha256=digest,row=i,id_scope='source' if source_id is not None else 'snapshot'))
        if shelf is not None:
            popularity.append(replace(item, category=shelf))
        if not shelf_only:
            items.setdefault(ident, item)
    return list(items.values())+popularity
