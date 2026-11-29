"""Strict offline decoder for Cash App Local's recursive bulk catalog graph."""
from __future__ import annotations
from copy import deepcopy
import json
from cashapp_contract import CashAppError, token, digest


def _pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out: raise CashAppError('duplicate_json_key')
        out[key] = value
    return out


def decode_source(value, key='catalog'):
    if isinstance(value, str):
        try: value = json.loads(value, object_pairs_hook=_pairs, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        except (ValueError, TypeError) as error:
            if isinstance(error, CashAppError): raise
            raise CashAppError('invalid_json') from None
    if not isinstance(value, dict) or not isinstance(value.get(key), dict):
        raise CashAppError('invalid_envelope')
    return value[key]


def decode_packet(packet, key='catalog'):
    if packet.get('status') != 200: raise CashAppError('http_response_rejected')
    if str(packet.get('content_type', '')).split(';')[0].lower() != 'application/json':
        raise CashAppError('unsupported_content_type')
    return decode_source(packet.get('body'), key)


def money(value):
    if (not isinstance(value, dict) or type(value.get('amount')) is not int
            or value['amount'] < 0 or value.get('currency_code') != 'USD'):
        raise CashAppError('invalid_money')
    return deepcopy(value)


def _list(value, code='missing_options'):
    if not isinstance(value, list): raise CashAppError(code)
    return value


def _name(value):
    if not isinstance(value, str) or not value.strip(): raise CashAppError('missing_name')
    return value


def extract_catalog(source):
    cat = decode_source(source)
    for field in ('entries', 'modifier_lists', 'option_values', 'combo_categories', 'discount_summaries'):
        if not isinstance(cat.get(field), dict): raise CashAppError('missing_graph_dictionary', field)
    page = cat.get('page_info')
    if not isinstance(page, dict) or type(page.get('has_more')) is not bool:
        raise CashAppError('invalid_page_info')
    # Cursor field semantics were never observed. Preserve it without guessing.
    warnings = []
    if page['has_more']: warnings.append('unsupported_pagination_cursor')
    if cat['combo_categories']: warnings.append('unsupported_combo_categories')
    if cat['discount_summaries']: warnings.append('unsupported_discount_semantics')
    lists, values = cat['modifier_lists'], cat['option_values']
    for key, val in lists.items():
        if token(key, 'CALIL_') != val.get('token'): raise CashAppError('conflicting_reference')
    for key, val in values.items():
        if token(key, 'CALIOV_') != val.get('token'): raise CashAppError('conflicting_reference')

    def availability(value):
        if value != 'LOCAL_CATALOG_AVAILABILITY_NORMAL': warnings.append('unverified_availability:' + str(value))
        return value

    def hours(value):
        if not isinstance(value, dict): raise CashAppError('missing_catalog_hours')
        if value.get('state') != 'LOCAL_CATALOG_HOURS_STATE_ALWAYS_AVAILABLE': warnings.append('unverified_catalog_hours')
        return deepcopy(value)

    def group(definition, config, ancestors=()):
        key = token(definition.get('token'), 'CALIL_')
        if key in ancestors: raise CashAppError('modifier_cycle')
        for name in ('min_selections', 'max_selections'):
            if type(config.get(name)) is not int or config[name] < 0: raise CashAppError('invalid_selection_limits')
        if config['max_selections'] < config['min_selections'] or type(config.get('allow_quantities')) is not bool:
            raise CashAppError('invalid_selection_limits')
        if 'select_from_list' in definition:
            if set(definition) - {'token', 'name', 'select_from_list'}: raise CashAppError('unsupported_group_type')
            mods = _list(definition['select_from_list'].get('modifiers'))
        elif 'modifiers' in definition:
            if set(definition)-{'token','name','min_selections','max_selections','allow_quantities','modifiers'}:
                raise CashAppError('unsupported_group_type')
            mods = _list(definition['modifiers'])
        else: raise CashAppError('unsupported_group_type')
        choices = []; seen = set()
        for mod in mods:
            mid = token(mod.get('token'), 'CALIM_')
            if mid in seen: raise CashAppError('conflicting_reference')
            seen.add(mid)
            if type(mod.get('selected_by_default')) is not bool: raise CashAppError('missing_default_semantics')
            nested = [group(g, g, ancestors + (key,)) for g in _list(mod.get('nested_modifier_lists'))]
            choices.append({'id': mid, 'name': _name(mod.get('name')),
                'price_money': money(mod.get('price')), 'price_kind': 'additive',
                'selected_by_default': mod['selected_by_default'],
                'availability': availability(mod.get('availability')), 'nested_groups': nested})
        return {'id': key, 'name': _name(definition.get('name')), 'type': 'select_from_list',
            'min_selections': config['min_selections'], 'max_selections': config['max_selections'],
            'allow_quantities': config['allow_quantities'], 'quantity_enforcement': 'unverified',
            'choices': choices}

    categories = {}; items = {}; item_raw = {}; entries = []
    for key, entry in cat['entries'].items():
        if not isinstance(entry, dict) or type(entry.get('ordinal')) is not int: raise CashAppError('invalid_entry')
        if 'profile_category' in entry:
            row = entry['profile_category']; cid = token(row.get('token'), 'CALC_')
            if key != cid: raise CashAppError('conflicting_reference')
            categories[cid] = {'id': cid, 'name': _name(row.get('name')), 'ordinal': entry['ordinal'], 'catalog_hours': hours(row.get('catalog_hours'))}
        elif 'food_item' not in entry: raise CashAppError('unsupported_entry_type')
    for key, entry in cat['entries'].items():
        if 'food_item' not in entry: continue
        raw = entry['food_item']; iid = token(raw.get('token'), 'CALI_')
        parts = key.split('/')
        if len(parts) != 2 or parts[1] != iid or parts[0] not in categories: raise CashAppError('missing_category_reference')
        cid = parts[0]; detail = raw.get('detail')
        if not isinstance(detail, dict): raise CashAppError('missing_item_detail')
        if iid in item_raw and item_raw[iid] != raw: raise CashAppError('conflicting_item_reference')
        if iid in items:
            items[iid]['category_ids'].append(cid)
            entries.append({'entry_key': key, 'item_id': iid, 'category_id': cid, 'ordinal': entry['ordinal']});continue
        item_raw[iid] = raw
        configs = _list(detail.get('item_options_configs')); options = []; allowed = set()
        for config in configs:
            if config.get('renderer') != 'OPTION_SET_RENDERER_RADIO': raise CashAppError('unsupported_option_renderer')
            option_values = []
            for ref in _list(config.get('value_tokens')):
                if ref not in values: raise CashAppError('missing_option_reference')
                val = values[ref]
                if val.get('option_name') != config.get('name') or ref in allowed: raise CashAppError('conflicting_option_reference')
                allowed.add(ref);option_values.append({'id': ref, 'name': _name(val.get('option_value_name'))})
            options.append({'name': _name(config.get('name')), 'renderer': config['renderer'], 'choices': option_values})
        variants = []; vids = set()
        for variation in _list(raw.get('variations'), 'missing_variations'):
            vid = token(variation.get('token'), 'CALIV_')
            if vid in vids: raise CashAppError('conflicting_variation_reference')
            vids.add(vid);refs = _list(variation.get('option_set_choice_tokens'))
            if len(set(refs)) != len(refs) or not set(refs) <= allowed: raise CashAppError('missing_option_reference')
            if any(len(set(refs) & {v['id'] for v in opt['choices']}) != 1 for opt in options): raise CashAppError('incomplete_variant_options')
            variants.append({'id': vid, 'price_money': money(variation.get('price')), 'price_kind': 'complete',
                'option_value_ids': refs, 'name': ' / '.join(values[r]['option_value_name'] for r in refs),
                'availability': availability(variation.get('availability')), 'default': None,
                'cannot_be_discounted': variation.get('cannot_be_discounted')})
        if not variants: raise CashAppError('empty_variations')
        groups = []
        for config in _list(raw.get('modifier_list_configs')):
            if set(config)-{'modifier_list_token','min_selections','max_selections','allow_quantities'}:
                raise CashAppError('unsupported_modifier_configuration')
            ref = config.get('modifier_list_token')
            if ref not in lists: raise CashAppError('missing_modifier_reference')
            groups.append(group(lists[ref], config))
        if _list(raw.get('combo_slots')): warnings.append('unsupported_combo_slots')
        if _list(detail.get('discount_tokens')): warnings.append('unsupported_discount_semantics')
        item = {'id': iid, 'title': _name(detail.get('name')), 'ingredients_or_description': detail.get('description'),
            'category_ids': [cid], 'variants': variants, 'variant_options': options, 'modifier_groups': groups,
            'price': min(v['price_money']['amount'] for v in variants) / 100,
            'price_money': variants[0]['price_money'] if len(variants) == 1 else None,
            'availability': availability(raw.get('availability')), 'catalog_hours': hours(raw.get('catalog_hours')),
            'fulfillment_configs': deepcopy(detail.get('item_fulfillment_configs')), 'images': deepcopy(detail.get('images')),
            'options_state': 'present' if options or groups else 'empty', 'variant_default': 'not_explicit_in_source'}
        items[iid] = item
        entries.append({'entry_key': key, 'item_id': iid, 'category_id': cid, 'ordinal': entry['ordinal']})
    sections = [{'section': category['name'], 'id': cid, 'ordinal': category['ordinal'],
        'items': [deepcopy(items[e['item_id']]) for e in sorted(entries, key=lambda x: x['ordinal']) if e['category_id'] == cid]}
        for cid, category in sorted(categories.items(), key=lambda x: x[1]['ordinal'])]
    return {'source_schema': 'cashapp-local-catalog-v1', 'categories': categories, 'items': items,
        'entries': entries, 'menu_sections': sections, 'page_info': deepcopy(page),
        'changes_at_opaque': cat.get('changes_at'), 'warnings': sorted(set(warnings)),
        'graph_signature': digest({k:v for k,v in cat.items() if k != 'changes_at'}),
        'graph_valid': True, 'terminal': page['has_more'] is False,
        'counts': {'categories': len(categories), 'items': len(items), 'entries': len(entries),
                   'variations': sum(len(i['variants']) for i in items.values())}}
