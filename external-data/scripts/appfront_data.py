"""Pure parsing for observed AppFront Gatsby sources; no I/O or success flags."""
from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, InvalidOperation
import json
from collections import Counter

from appfront_contract import (AppFrontError, SOURCE_SCHEMA, digest, native_id,
                               validate_context, validate_request, origin)

INTERPRETATION_VERSION=4


def decode_source(value):
    def pairs(rows):
        result = {}
        for key, val in rows:
            if key in result: raise AppFrontError('duplicate_json_key')
            result[key] = val
        return result
    try:
        result = json.loads(value, object_pairs_hook=pairs, parse_constant=lambda _: (_ for _ in ()).throw(ValueError())) if isinstance(value, (str, bytes)) else deepcopy(value)
        json.dumps(result, allow_nan=False)
        return result
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise AppFrontError('malformed_json') from None


def rows(value):
    if not isinstance(value, list): raise AppFrontError('invalid_source_list')
    return value


def unique(value, key='id'):
    result = {}
    for row in rows(value):
        if not isinstance(row, dict): raise AppFrontError('invalid_source_row')
        ident = native_id(row.get(key))
        if ident in result: raise AppFrontError('duplicate_source_id')
        result[ident] = row
    return result


def page_context(payload):
    value = decode_source(payload)
    try:
        result = value['result']['pageContext']
        if not isinstance(result, dict) or not isinstance(result['business']['id'], str): raise KeyError()
        return result
    except (KeyError, TypeError):
        raise AppFrontError('unsupported_source_schema') from None


def cents(value):
    if isinstance(value, bool) or value is None: raise AppFrontError('invalid_price')
    try:
        number = Decimal(str(value)) * 100
        if not number.is_finite() or number < 0 or number != number.to_integral_value(): raise ValueError()
        return int(number)
    except (InvalidOperation, ValueError): raise AppFrontError('invalid_price') from None


def price(row, pos_id):
    matches = [x for x in (row.get('posInnerMenuSpecificPrices') or []) if x.get('posInnerMenuId') == pos_id]
    if len(matches) > 1: raise AppFrontError('ambiguous_pos_price')
    return {'amount_cents': cents(matches[0]['price'] if matches else row.get('price')),
            'basis': 'exact_pos_inner_menu' if matches else 'serving_or_choice_generic',
            'pos_inner_menu_id': pos_id, 'raw_generic_price': row.get('price')}


def excluded(row, pos_id):
    rule = row.get('posInnerMenuAvailability')
    return bool(rule and rule.get('availabilityType') == 'EXCLUDED' and pos_id in (rule.get('posInnerMenuIds') or []))


def parse_directory(payload, *, source_url, branch_id, expected_name=None, expected_address=None):
    data = decode_source(payload)
    try:
        branches = unique(data['branches']); serving = unique(data['servingOptions'])
        branch = branches[native_id(branch_id)]
    except (KeyError, TypeError): raise AppFrontError('branch_not_in_directory') from None
    if expected_name and branch.get('name') != expected_name or expected_address and branch.get('address') != expected_address:
        raise AppFrontError('branch_identity_mismatch')
    if branch.get('status') != 'LIVE' or branch.get('isDisplayed') is not True or branch.get('isTemporarilyClosed') is True:
        raise AppFrontError('nonrunnable_branch')
    pickup = [s for s in serving.values() if s.get('type') == 'pickup' and s.get('isHidden') is not True
              and branch_id not in (s.get('unavailableInBranches') or []) and s.get('businessId') == branch.get('businessId')]
    if len(pickup) != 1: raise AppFrontError('ambiguous_pickup_serving_option')
    return {'source_origin': origin(source_url), 'business_id': native_id(branch['businessId']),
            'branch_id': branch_id, 'name': branch['name'], 'address': branch['address'],
            'pos_inner_menu_id': native_id(branch['innerPosMenuId']), 'timezone': branch['timeZoneStr'],
            'serving_option_id': pickup[0]['id'], 'branch': branch, 'serving_option': pickup[0]}


def serving_sizes(item, context, *, detail=False):
    source = item.get('menuItemServingOptions', {}).get('servingOptions') if detail else item.get('servingOptions')
    matches = [s for s in rows(source) if s.get('servingOptionId') == context['serving_option_id']]
    if len(matches) != 1: raise AppFrontError('serving_option_mismatch')
    sizes = unique(matches[0].get('sizeOptions'), 'menuSizeId')
    return [{'menu_size_id': k, 'name': v.get('menuSizeRef', {}).get('name'), 'pos_item_id': native_id(v.get('posItemId')),
             'base_price': price(v, context['pos_inner_menu_id']), 'excluded': excluded(v, context['pos_inner_menu_id']),
             'raw': v} for k, v in sizes.items()]


def parse_catalog(payload, context, *, request_url=None, interpretation_version=INTERPRETATION_VERSION):
    if interpretation_version not in (1,2,3,4):raise AppFrontError('unsupported_interpretation_version')
    validate_context(context)
    if request_url: validate_request(request_url, context)
    source = page_context(payload)
    if source['business']['id'] != context['business_id']: raise AppFrontError('business_identity_mismatch')
    if source['business'].get('currency')!='USD':raise AppFrontError('unsupported_currency')
    categories = unique(source.get('menuData')); products = {}; ordinary = []; hidden = []
    for cid, category in categories.items():
        for ident, item in unique(category.get('items')).items():
            if ident in products: raise AppFrontError('duplicate_source_id')
            if item.get('businessId') != context['business_id'] or item.get('categoryId') != cid:
                raise AppFrontError('item_identity_mismatch')
            branch_candidate = context['branch_id'] not in (item.get('unavailableInBranches') or [])
            visibility = 'hidden' if category.get('isHidden') is True else 'ordinary'
            try:
                sizes = serving_sizes(item, context)
            except AppFrontError:
                if branch_candidate: raise
                sizes = []
            parsed = {'item_id': ident, 'name': item.get('name'), 'description': item.get('description') or '',
                      'category_id': cid, 'category_name': category.get('name'), 'visibility': visibility,
                      'linkable_when_hidden': category.get('linkableWhenHidden'), 'branch_candidate': branch_candidate,
                      'serving_sizes': sizes, 'options_status': 'unexpanded',
                      'availability_declarations': {k: deepcopy(item.get(k)) for k in ('unavailableInBranches', 'visibility', 'availableHours', 'unavailableForPlatforms')},
                      'catalog_price_evidence': item.get('price'), 'source': item}
            products[ident] = parsed
            if branch_candidate: (hidden if visibility == 'hidden' else ordinary).append(ident)
    offers = parse_offers(source.get('deals'), products, context,interpretation_version=interpretation_version)
    return {'schema_version': 1, 'platform': 'appfront', 'source_schema': SOURCE_SCHEMA, 'context': deepcopy(context),
            'interpretation_version':interpretation_version,
            'business': source['business'], 'categories': [{k: deepcopy(v) for k, v in ca.items() if k != 'items'} for ca in categories.values()],
            'inventory_time_rules': {'filter_by_selected_pickup_time': source.get('businessAppConfiguration',{}).get('filterMenuItemsAccordingToSelectedPickupTime')},
            'products': products, 'result': [products[x] for x in ordinary], 'ordinary_item_ids': ordinary,
            'hidden_item_ids': hidden, 'offers': offers, 'popularity': deepcopy(source.get('bestSellers')),
            'coverage': {'discovery_complete': False, 'ordinary_inventory_validated': False,
                         'promotional_inventory_validated': False, 'unresolved': ['native_inventory_and_context_not_validated']},
            'inventory_version': digest({'ordinary': ordinary, 'hidden': hidden, 'products': products, 'offers': offers})}


def parse_offers(deals, products, context,*,interpretation_version=INTERPRETATION_VERSION):
    result = []
    scoped_pos={}
    for product in products.values():
        if product['branch_candidate']:
            for size in product['serving_sizes']:
                scoped_pos.setdefault(size['pos_item_id'],set()).add(product['item_id'])
    for ident, deal in unique(deals).items():
        if deal.get('businessId') != context['business_id']: raise AppFrontError('offer_business_mismatch')
        branch_match = (deal.get('branchId') in (None, '', context['branch_id'])
                        and (not deal.get('branches') or context['branch_id'] in deal['branches']))
        unresolved = []; mapping = deal.get('posItemIdToMenuItemId')
        try:
            mapping = decode_source(mapping) if isinstance(mapping, str) else mapping or {}
            if not isinstance(mapping, dict): raise AppFrontError('invalid_offer_mapping')
        except AppFrontError:
            mapping = {}; unresolved.append('malformed_offer_mapping')
        links = []
        for pos, ids in mapping.items():
            if not isinstance(ids, list): unresolved.append('malformed_offer_reference'); continue
            valid = []
            for item_id in set(x for x in ids if isinstance(x, str)):
                item = products.get(item_id)
                if item is None:
                    unresolved.append('unresolved_offer_product:' + digest(item_id)); continue
                if not item['branch_candidate']: continue
                if not any(s['pos_item_id'] == pos for s in item['serving_sizes']):
                    unresolved.append('offer_pos_item_mismatch:' + item_id); continue
                valid.append(item_id)
            if valid: links.append({'pos_item_id': pos, 'item_ids': sorted(valid)})
        rule = deal.get('discountRuleType')
        if rule not in ('percentage', 'fixed', 'fixedDiscount', 'group', 'itemCombination', None):
            unresolved.append('unsupported_offer_rule:' + str(rule))
        # The observed frontend rebuilds this mapping from branch products (Yt).
        # Preserve stale business-wide mapping diagnostics separately from links
        # required by this branch's rule alternatives.
        queries=deepcopy(deal.get('itemsCombinationQuery')or[])
        if rule=='percentage' and deal.get('percentageParams',{}):
            discount=(deal.get('percentageParams')or{}).get('discountItems')
            if discount:queries=[discount]
        scoped_links=[];query_gaps=[]
        if not isinstance(queries,list):query_gaps.append('malformed_items_combination_query');queries=[]
        for index,query in enumerate(queries):
            if not isinstance(query,dict)or not isinstance(query.get('posItemIds'),list):query_gaps.append('malformed_query_group');continue
            alternatives=[]
            for pos in query['posItemIds']:
                if pos in scoped_pos:
                    alternatives.append({'pos_item_id':pos,'item_ids':sorted(scoped_pos[pos])})
            if not alternatives:query_gaps.append('no_branch_products_for_query_group:'+str(index))
            scoped_links.extend(alternatives)
        if scoped_links and interpretation_version>=2:links=list({r['pos_item_id']:r for r in scoped_links}.values())
        record={'offer_id': ident, 'title': deal.get('header'), 'description': deal.get('description'),
                       'branch_candidate': branch_match, 'listing_state': 'unobserved', 'lock': {
                           'is_locked': deal.get('isLocked'), 'message': deal.get('lockMessage'),
                           'requires_promo_code': True if deal.get('isLocked') is True and deal.get('lockMessage') == 'Enter Promo Code' else None,
                           'promo_codes': deepcopy(deal.get('promoCodes')), 'must_be_logged_in': deal.get('mustBeLoggedIn')},
                       'product_links': links, 'unresolved': sorted(set(unresolved)), 'raw_rules': deepcopy(deal),
                       'rule_fingerprint': digest(deal), 'redemption_pricing_supported': False}
        if interpretation_version>=2:record.update(scoped_rule_unresolved=query_gaps,mapping_basis='branch_serving_pos_index'if scoped_links else'declared_source_mapping')
        result.append(record)
    return result


def parse_detail(payload, catalog, item_id, *, request_url=None,interpretation_version=INTERPRETATION_VERSION):
    context = catalog['context']
    if request_url: validate_request(request_url, context, item_id)
    source = page_context(payload); item = source.get('itemData')
    if not isinstance(item, dict) or item.get('menuItemId') != item_id or item.get('businessId') != context['business_id']:
        raise AppFrontError('detail_identity_mismatch')
    if source['business']['id'] != context['business_id'] or item_id not in catalog['products']:
        raise AppFrontError('detail_identity_mismatch')
    groups = rows(item.get('orderItemComponents')); parsed = []; unresolved = []
    availability=catalog.get('branch_availability')if interpretation_version>=4 else None
    temporary=set((availability or{}).get('temporarilyUnavailablePosItems')or[])
    for index, group in enumerate(groups):
        definitions = unique(group.get('componentOptions')); prices = unique(group.get('orderItemComponentOptions'), 'orderItemComponentOptionId')
        if definitions.keys() != prices.keys(): raise AppFrontError('unresolved_option_join')
        defaults = group.get('chosenOrderItemComponentOptions') or []
        if not isinstance(defaults, list) or not set(defaults) <= definitions.keys(): raise AppFrontError('unresolved_default')
        parents = group.get('parentOptionIds') or []
        if parents:
            candidates = [i for i, p in enumerate(groups) if p.get('title') == group.get('parentComponentTitle')
                          and set(parents) <= {o['id'] for o in p.get('componentOptions', [])}]
            if len(candidates) != 1 or candidates[0] >= index: raise AppFrontError('unresolved_conditional_parent')
            parent_index = candidates[0]
        else: parent_index = None
        group_unresolved=[]
        if group.get('sequencePrices') or group.get('portion'):
            group_unresolved.append('unsupported_sequence_or_portion_pricing:' + str(index))
        for field in ('minNumOfMarkedComponentOptions','maxNumOfMarkedOptionsIncluded','maxNumOfMarkedOptions'):
            if type(group.get(field))is not int or group[field]<-1:
                group_unresolved.append('unsupported_selection_limit:'+str(index)+':'+field)
        if group.get('minNumOfMarkedComponentOptions')==-1:group_unresolved.append('unresolved_min_selection:'+str(index))
        if any(group.get(k)not in (None,0)for k in ('priceAdditional','priceAddional','price')):
            group_unresolved.append('unsupported_group_additional_pricing:'+str(index))
        from appfront_native_rules import resolved_limits
        resolved=resolved_limits(group)if interpretation_version>=3 else None
        if group.get('maxNumOfMarkedOptions') == -1 and resolved is None:
            group_unresolved.append('unresolved_max_selection:' + str(index))
        options = []
        for ident, definition in definitions.items():
            options.append({'option_id': ident, 'title': definition.get('title'), 'description': definition.get('description'),
                            'pos_item_id': definition.get('posItemId'), 'additive_price': price(prices[ident], context['pos_inner_menu_id']),
                            'excluded': excluded(definition, context['pos_inner_menu_id']) or excluded(prices[ident], context['pos_inner_menu_id']),
                            'default': ident in defaults, 'definition': definition, 'pricing': prices[ident]})
            if interpretation_version>=4:
                options[-1].update(temporarily_unavailable=definition.get('posItemId')in temporary,
                                   available_for_context=not options[-1]['excluded']and definition.get('posItemId')not in temporary)
        parsed.append({'occurrence_id': f'{item_id}:{index}', 'title': group.get('title'), 'options': options,
                       'parent_group_index': parent_index, 'parent_option_ids': parents, 'default_option_ids': defaults,
                       'raw_limits': {k: deepcopy(group.get(k)) for k in ('minNumOfMarkedComponentOptions','maxNumOfMarkedOptionsIncluded','maxNumOfMarkedOptions','enableMultiSelectOption')},
                       'raw': group})
        if resolved:parsed[-1]['resolved_selection_limit']=resolved
        if interpretation_version>=4:
            active=bool(options)and not excluded(group,context['pos_inner_menu_id'])and any(o['available_for_context']for o in options)
            if parent_index is not None:
                parent=parsed[parent_index]
                active=active and parent['available_for_context']and any(o['option_id']in parents and o['available_for_context']for o in parent['options'])
            parsed[-1].update(available_for_context=active,active_option_ids=[o['option_id']for o in options if o['available_for_context']],
                              inactive_rule_notes=group_unresolved if not active else[])
            if active:unresolved.extend(group_unresolved)
        else:unresolved.extend(group_unresolved)
    toppings = item.get('toppingsComponent')
    if toppings and toppings.get('toppingsComponentCategories'):
        unresolved.append('unsupported_toppings_component')
    sizes = serving_sizes(item, context, detail=True)
    if sizes != catalog['products'][item_id]['serving_sizes']:
        # Detail and catalog size records have different optional projections; compare operative identity/price.
        projection = lambda ss: [{k: s[k] for k in ('menu_size_id','pos_item_id','base_price','excluded')} for s in ss]
        if projection(sizes) != projection(catalog['products'][item_id]['serving_sizes']): raise AppFrontError('catalog_detail_price_changed')
    return {'item_id': item_id, 'name': item.get('itemName'), 'description': item.get('itemDescription'),
            'serving_sizes': sizes, 'selected_serving': deepcopy(item['menuItemServingOptions'].get('selectedServingOption')),
            'option_groups': parsed, 'options_status': 'expanded' if groups else 'verified_optionless',
            'source_complete': True, 'detail_supported': not unresolved, 'unresolved': unresolved}


def reconcile_native(catalog, cards, *, observed_at, page_before, page_after):
    """Reconcile mounted snapshot honestly; title join alone cannot certify promotion identity."""
    if page_before != page_after: raise AppFrontError('native_page_changed')
    normalize = lambda text: ' '.join((text or '').split())
    source = Counter((p['category_id'], normalize(p['name'])) for p in catalog['result'])
    native = Counter((c['sectionId'], normalize(c['name'])) for c in cards if c.get('sectionId') not in ('deals', 'best-sellers', 'bestSellers'))
    ambiguous = any(v != 1 for v in source.values())
    result = {'observed_at': observed_at, 'ordinary_matches': source == native and not ambiguous,
              'ordinary_match_method': 'category_id_and_unique_normalized_name',
              'native_item_id_join': False, 'ordinary_source_count': sum(source.values()),
              'ordinary_native_count': sum(native.values()), 'promotion_card_count': sum(c.get('sectionId') == 'deals' for c in cards),
              'discovery_complete': False, 'unresolved': ['verified_context_and_rule_applicability_required',
                                                        'promotion_and_popularity_source_id_binding_required']}
    return result
