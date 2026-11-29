"""Parse source-bound Olo Serve vendor and recursive option queries."""
from decimal import Decimal, InvalidOperation
import hashlib
import json
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

HANDOFF = 'CounterPickup'
VENDOR_QUERY = 'vendors/{slug}'
GROUP_QUERY = 'vendors/{1}/optiongroups'


class OloError(ValueError):
    """A menu source or fulfillment contract violation."""


def identifier(value):
    value = str(value)
    if not value.isascii() or not value.isdigit() or value.startswith('0'):
        raise OloError('invalid_id')
    return value


def amount(value):
    try:
        cents = Decimal(str(value)) * 100
    except InvalidOperation:
        raise OloError('invalid_price') from None
    if not cents.is_finite() or cents != cents.to_integral_value():
        raise OloError('invalid_price')
    return int(cents)


def signature(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False, allow_nan=False).encode()).hexdigest()


def ids(values):
    if not isinstance(values, list):
        raise OloError('missing_reference_list')
    resolved = [identifier(value) for value in values]
    if len(resolved) != len(set(resolved)):
        raise OloError('duplicate_reference')
    return resolved


def index_rows(rows):
    if not isinstance(rows, list):
        raise OloError('invalid_rows')
    result = {}
    for row in rows:
        if not isinstance(row, dict):
            raise OloError('invalid_row')
        row_id = identifier(row.get('id'))
        if row_id in result and result[row_id] != row:
            raise OloError('conflicting_duplicate_row')
        result[row_id] = row
    return result


def query(packet, kind, scope):
    if not isinstance(packet, dict):
        raise OloError('invalid_query')
    key = packet.get('key')
    if not isinstance(key, list) or len(key) != 3 or key[0] != kind or str(key[1]) != scope:
        raise OloError('wrong_query_scope')
    params = key[2].get('queryParams') if isinstance(key[2], dict) else None
    if not isinstance(params, dict) or params.get('handoffMode') != HANDOFF:
        raise OloError('unsupported_handoff')
    if set(params) != ({'handoffMode', 'modelVariant'} if kind == VENDOR_QUERY else {'handoffMode', 'ids[]'}):
        raise OloError('unsupported_query_parameters')
    if not isinstance(packet.get('data'), dict):
        raise OloError('invalid_query_data')
    return params, packet['data']


def parse_catalog(packet, *, slug, vendor_id):
    params, body = query(packet, VENDOR_QUERY, slug)
    if params.get('modelVariant') != 'v19':
        raise OloError('unsupported_catalog_variant')
    vendor = body.get('vendor')
    if not isinstance(vendor, dict) or vendor.get('slug') != slug or identifier(vendor.get('id')) != identifier(vendor_id):
        raise OloError('wrong_vendor')
    vendor_id = identifier(vendor_id)
    try:
        ZoneInfo(vendor['timeZoneId'])
    except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
        raise OloError('unknown_vendor_timezone') from None
    products = index_rows(body.get('products'))
    categories = []
    memberships = set()
    for category_id, row in index_rows(body.get('categories')).items():
        members = ids(row.get('products'))
        if identifier(row.get('vendor')) != vendor_id or not set(members) <= products.keys():
            raise OloError('invalid_category_membership')
        categories.append({'id': category_id, 'name': row['name'], 'description': row.get('description'), 'item_ids': members})
        memberships.update(members)
    if not products or memberships != products.keys():
        raise OloError('incomplete_catalog_memberships')
    by_category = {c['id']: set(c['item_ids']) for c in categories}
    items = []
    for pid, row in products.items():
        category = identifier(row.get('category'))
        if identifier(row.get('vendor')) != vendor_id or pid not in by_category.get(category, ()):
            raise OloError('wrong_product_scope')
        price = amount(row['baseCost']) if row.get('baseCost') is not None else None
        if price is not None and price < 0:
            raise OloError('invalid_base_price')
        modes = row.get('unavailableHandoffModes')
        if not isinstance(modes, list) or not all(isinstance(mode, str) for mode in modes) or type(row.get('isDisabled')) is not bool:
            raise OloError('unknown_product_availability')
        items.append({
            'id': pid, 'category_id': category, 'name': row['name'],
            'description': row.get('description'), 'price_cents': price,
            'disabled': row['isDisabled'], 'unavailable_handoff_modes': modes,
            'declared_availability': row.get('availability'),
            'availability_description': row.get('availabilityDescription'),
            'minimum_quantity': row.get('minimumQuantity'),
            'maximum_quantity': row.get('maximumQuantity'), 'quantity_increment': row.get('quantityIncrement'),
            'minimum_total_quantity': row.get('minimumTotalQuantity'),
            'maximum_total_quantity': row.get('maximumTotalQuantity'),
            'chain_product_id': row.get('chainProductId'), 'display_style': row.get('displayStyle'),
            'group_ids': ids(row['optionGroups']) if 'optionGroups' in row else None,
        })
    shelf = body.get('localFavorites')
    favorites = ids(shelf.get('products')) if shelf else []
    if not set(favorites) <= products.keys() or shelf and identifier(shelf.get('vendor')) != vendor_id:
        raise OloError('invalid_favorites')
    result = {'vendor': vendor, 'categories': categories, 'items': items, 'most_ordered': favorites}
    result['inventory_signature'] = signature(result)
    return result


def parse_detail(product, packets, vendor_id):
    roots = product['group_ids']
    if roots is None:
        raise OloError('missing_option_evidence')
    groups = {}
    choices = {}
    for packet in packets:
        params, data = query(packet, GROUP_QUERY, identifier(vendor_id))
        new_groups = index_rows(data.get('optionGroups'))
        if set(ids(params.get('ids[]'))) != new_groups.keys():
            raise OloError('partial_option_response')
        for current, new in ((groups, new_groups), (choices, index_rows(data.get('choices')))):
            if any(key in current and current[key] != row for key, row in new.items()):
                raise OloError('conflicting_duplicate_row')
            current.update(new)
    used_groups = {}
    used_choices = {}

    def visit(group_id, parent, ancestors):
        if group_id in ancestors or len(ancestors) >= 64:
            raise OloError('option_graph_cycle_or_depth')
        group = groups.get(group_id)
        if group is None:
            raise OloError('unresolved_option_group')
        if identifier(group.get('product')) != product['id']:
            raise OloError('wrong_option_product')
        expected_parent = identifier(group['parentChoice']) if 'parentChoice' in group else None
        if parent != expected_parent:
            raise OloError('wrong_option_parent')
        if group_id in used_groups:
            return
        required = group.get('isMandatory', False)
        maximum = group.get('maxSelects')
        if type(required) is not bool or maximum is not None and (type(maximum) is not int or maximum < 0):
            raise OloError('unsupported_group_bounds')
        used_groups[group_id] = {
            'id': group_id, 'parent_choice_id': parent, 'name': group['description'],
            'required': required, 'max_selects': maximum,
            'quantity_increment': group['choiceQuantityIncrement'], 'view_style': group['viewStyle'],
            'quantity_choice_view': group['quantityChoiceView'], 'help_text': group['helpText'],
            'explanation_text': group['explanationText'], 'choice_ids': ids(group.get('choices')),
        }
        nested = False
        for cid in used_groups[group_id]['choice_ids']:
            choice = choices.get(cid)
            if choice is None:
                raise OloError('unresolved_option_choice')
            if cid in used_choices and used_choices[cid]['group_id'] != group_id:
                raise OloError('ambiguous_choice_owner')
            child_ids = ids(choice.get('optionGroups', []))
            nested = nested or bool(child_ids)
            if type(choice.get('isDisabled')) is not bool or type(choice.get('isDefault', False)) is not bool:
                raise OloError('unsupported_choice_flags')
            used_choices[cid] = {
                'id': cid, 'group_id': group_id, 'name': choice['name'], 'display_name': choice.get('displayName'),
                'provider_choice_id': choice.get('optionGroupChoiceId'),
                'price_delta_cents': amount(choice.get('priceDifference', 0)),
                'disabled': choice['isDisabled'], 'default': choice.get('isDefault', False),
                'child_group_ids': child_ids,
            }
            for child in child_ids:
                visit(child, cid, {*ancestors, group_id})
        if group.get('hasNestedGroups') is True and not nested:
            raise OloError('declared_nested_groups_missing')
    for gid in roots:
        visit(gid, None, set())
    return {'product_id': product['id'], 'root_group_ids': roots, 'groups': list(used_groups.values()), 'choices': list(used_choices.values())}
