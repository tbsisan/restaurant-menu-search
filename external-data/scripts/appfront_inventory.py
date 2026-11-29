"""Frontend-compatible, scope-specific inventory gates for observed Gatsby family.

Unknowns block affected coverage. Offer list predictions are keyed by source ID;
matching native title multisets only validates rendering, never merges identities.
"""
from collections import Counter
from copy import deepcopy
from datetime import datetime,timezone
from zoneinfo import ZoneInfo

from appfront_contract import AppFrontError,digest,instant
from appfront_data import decode_source,rows


def hours_match(hours,context,at,*,offer=False):
    if not hours:return True,[]
    candidates=[]
    for row in rows(hours):
        branches=row.get('relevantBranchesIds')
        if branches and context['branch_id']not in branches:continue
        serving=row.get('servingOptionIds')
        if serving:
            # The observed frontend hour selector does not prove the richer
            # serving-specific declaration's semantics on other deployments.
            return False,['unsupported_serving_specific_hours']
        candidates.append(row)
    if not candidates:return (False if offer else True),[]
    unresolved=[];matched=False
    when=instant(at).astimezone(ZoneInfo(context['timezone']))
    for row in candidates:
        if row.get('overnight')is True:unresolved.append('unsupported_overnight_hours');continue
        try:
            ranges=row.get('relevantDateRanges')or[]
            if ranges and not any(r['startDate']<when.timestamp()*1000<r['endDate']for r in ranges):continue
            if row['day']!=(when.weekday()+1)%7:continue
            start=datetime.strptime(row['openHour'],'%H:%M:%S'if row['openHour'].count(':')==2 else'%H:%M').time()
            end=datetime.strptime(row['closeHour'],'%H:%M:%S'if row['closeHour'].count(':')==2 else'%H:%M').time()
            if start==end or start<=when.time().replace(tzinfo=None)<end:matched=True
        except (TypeError,ValueError,KeyError):unresolved.append('unresolved_hours_rule')
    return matched,sorted(set(unresolved))


def effective_time(catalog,observed_at):
    flag=catalog['inventory_time_rules']['filter_by_selected_pickup_time']
    schedule=catalog['context']['schedule']
    if flag is True and schedule['kind']=='scheduled':return schedule['requested_for'],'requested_pickup_time'
    if flag in (None,False):return observed_at,'actual_observation_time'
    if flag is True and schedule['kind']=='asap':return observed_at,'actual_observation_time'
    raise AppFrontError('unresolved_inventory_time_basis')


def parse_popularity(payload,catalog,ordinary_ids):
    """Observed module67803 ranking, with source-ID resolution only.

    The frontend's optional name fallback/name dedup is deliberately unsupported;
    ambiguous names remain independent products and make this surface partial.
    """
    data=decode_source(payload);context=catalog['context'];style=catalog['business'].get('appStyles')or{}
    if data.get('businessId')!=context['business_id']:raise AppFrontError('popularity_business_mismatch')
    if style.get('showBestSellers')is not True:return {'item_ids':[],'supported':True,'unresolved':[],'basis':'source_disabled'}
    ranking=data.get('bestSellers')
    if not isinstance(ranking,dict):return {'item_ids':[],'supported':False,'unresolved':['unsupported_popularity_fallback'],'basis':'unresolved'}
    global_rows=ranking.get('global')or{};branch_rows=(ranking.get('branches')or{}).get(context['branch_id'])or{}
    ids=list(dict.fromkeys([*(global_rows.get('itemIds')or[]),*(branch_rows.get('itemIds')or[])]))
    counts={**(global_rows.get('soldCounts')or{}),**(branch_rows.get('soldCounts')or{})};basis='global_plus_branch'
    categories={catalog['products'][i]['category_id']for i in ordinary_ids}
    active_menus=list(dict.fromkeys(c.get('menuId')for c in catalog['categories']if c['id']in categories))
    menu_scopes=[ranking['menus'][m]for m in active_menus if m in(ranking.get('menus')or{})]
    if menu_scopes:
        menu_ids=[];menu_counts={}
        for scope in menu_scopes:
            menu_ids.extend(scope.get('itemIds')or[]);menu_counts.update(scope.get('soldCounts')or{})
        if menu_ids:ids=list(dict.fromkeys(menu_ids));counts=menu_counts;basis='active_menu_ids'
    excluded=set(style.get('bestSellerExcludedItemIds')or[])
    excluded_categories=set(style.get('bestSellerExcludedCategoryIds')or[])
    scores={};ordered=[];unresolved=[];ordinary=set(ordinary_ids)
    for source_id in ids:
        if source_id=='0':continue
        resolved=source_id if source_id in catalog['products']else(data.get('posIdToObjectId')or{}).get(source_id)
        if resolved not in catalog['products']:
            unresolved.append('unresolved_popularity_source_id:'+str(source_id));continue
        product=catalog['products'][resolved]
        if resolved not in ordinary or resolved in excluded or product['category_id']in excluded_categories:continue
        amount=counts.get(source_id,0)
        if isinstance(amount,bool)or not isinstance(amount,(int,float))or amount<0:unresolved.append('unsupported_popularity_count');continue
        scores[resolved]=scores.get(resolved,0)+amount
        if resolved not in ordered:ordered.append(resolved)
    ordered.sort(key=lambda ident:-scores[ident])
    names=[catalog['products'][i]['name']for i in ordered]
    if len(names)!=len(set(names)):unresolved.append('unsupported_frontend_popularity_name_dedup')
    return {'item_ids':ordered[:5],'supported':not unresolved,'unresolved':unresolved,'basis':basis,
            'source_resource_business_id':data['businessId'],'source_period':{k:ranking.get(k)for k in ('periodStart','periodEnd','periodDays')},
            'active_menu_ids':active_menus,'identity_basis':'source_product_ids_and_pos_to_object_id','name_fallback_used':False}


def evaluate_inventory(catalog,availability,*,observed_at):
    context=catalog['context'];at,basis=effective_time(catalog,observed_at);unresolved=[]
    values=decode_source(availability)
    matches=[v for v in rows(values)if v.get('branchId')==context['branch_id']]
    if len(matches)!=1:raise AppFrontError('availability_branch_mismatch')
    branch=matches[0]
    if branch.get('detailedOpenHours',{}).get('timeZone')!=context['timezone']:raise AppFrontError('availability_timezone_mismatch')
    raw_unavailable=branch.get('temporarilyUnavailablePosItems')
    unavailable=[]if raw_unavailable is None else raw_unavailable
    if not isinstance(unavailable,list)or any(not isinstance(x,str)for x in unavailable):raise AppFrontError('unsupported_temporary_unavailability')
    ordinary=[];hidden=[];excluded=[];categories={c['id']:c for c in catalog['categories']}
    for ident,product in catalog['products'].items():
        if not product['branch_candidate']:continue
        ca=categories[product['category_id']];source=product['source'];why=[]
        platforms=ca.get('unavailableForPlatforms')or[]
        if platforms:
            if any(p not in ('Web','App','InStoreSignup')for p in platforms):unresolved.append('unsupported_platform_restrictions:'+ca['id'])
            if 'Web'in platforms:why.append('excluded_web_platform')
        visible=source.get('visibility','all')or'all'
        if source.get('unavailableForPlatforms'):unresolved.append('unsupported_item_platform_restrictions:'+ident)
        if visible not in ('all','ordering_only','website_only','hidden'):unresolved.append('unsupported_item_visibility:'+ident)
        if visible in ('website_only','hidden')or source.get('isHidden')is True:why.append('item_hidden_from_ordering')
        if ca.get('hideWhenUnavailable'):
            applicable,gaps=hours_match(ca.get('availableHours'),context,at)
            unresolved.extend(gaps)
            if not applicable:why.append('outside_category_hours')
        offered=[s for s in product['serving_sizes']if not s['excluded']and s['pos_item_id']not in unavailable]
        if not offered:why.append('no_available_serving_size')
        if source.get('items')or source.get('sizeOptionsIds'):unresolved.append('unsupported_nested_size_inventory:'+ident)
        if why:excluded.append({'item_id':ident,'reasons':why});continue
        (hidden if product['visibility']=='hidden'else ordinary).append(ident)
    offers=[]
    for offer in catalog['offers']:
        row=deepcopy(offer);rule=row['raw_rules'];reasons=[];gaps=[]
        if not row['branch_candidate']:reasons.append('other_branch')
        if rule.get('enabled')is not True or rule.get('disabled')is True:reasons.append('disabled')
        if rule.get('displayAsCoupon')is not True:reasons.append('not_coupon_surface')
        serving=rule.get('servingOptionIds')or[]
        if serving and context['serving_option_id']not in serving:reasons.append('other_serving_option')
        if rule.get('platforms'):
            platforms=rule['platforms']
            if any(p not in ('Web','App','InStoreSignup')for p in platforms):gaps.append('unsupported_offer_platform_rule')
            if 'Web'not in platforms:reasons.append('other_platform')
        if rule.get('isLocked')is True and rule.get('displayWhenLocked')is not True:reasons.append('locked_not_displayed')
        matches,unknown=hours_match(rule.get('availableHours'),context,at,offer=True);gaps.extend(unknown)
        if not matches:reasons.append('outside_declared_hours')
        # Preserve all query/benefit semantics. These checks only establish source listing.
        row.update(predicted_listed=not reasons and not gaps,listing_reasons=reasons,listing_unresolved=gaps)
        offers.append(row)
    return {'ordinary_item_ids':ordinary,'hidden_item_ids':hidden,'excluded_items':excluded,'offers':offers,
            'effective_at':at,'time_basis':basis,'actual_observed_at':observed_at,'requested_schedule':context['schedule'],
            'availability_current':branch,'ordinary_unresolved':sorted(set(unresolved)),
            'ordinary_rule_fingerprint':digest({'ordinary':ordinary,'hidden':hidden,'excluded':excluded}),
            'offer_listing_fingerprint':digest([{k:o[k]for k in ('offer_id','predicted_listed','listing_reasons','listing_unresolved')}for o in offers])}


def bind_native(catalog,evaluation,cards,*,popularity_ids=(),traversal_complete=False,context_verified=False):
    norm=lambda x:' '.join((x or'').split())
    ordinary=evaluation['ordinary_item_ids'];source=Counter((catalog['products'][i]['category_id'],norm(catalog['products'][i]['name']))for i in ordinary)
    mounted=Counter((c['sectionId'],norm(c['name']))for c in cards if c['sectionId']not in ('deals','best-sellers'))
    ordinary_match=source==mounted and all(n==1 for n in source.values())
    predicted=[o for o in evaluation['offers']if o['predicted_listed']]
    source_offers=Counter((norm(o['title']),o['lock']['message']if o['lock']['is_locked']else None)for o in predicted)
    native_offers=Counter((norm(c['name']),'Enter Promo Code'if 'Enter Promo Code'in c.get('text','')else None)for c in cards if c['sectionId']=='deals')
    source_popularity=[catalog['products'].get(i)for i in popularity_ids]
    popularity_ok=bool(popularity_ids)and all(source_popularity)and all(i in ordinary for i in popularity_ids)
    if popularity_ok:
        popularity_ok=Counter(norm(p['name'])for p in source_popularity)==Counter(norm(c['name'])for c in cards if c['sectionId']=='best-sellers')
    complete=bool(ordinary)and ordinary_match and not evaluation['ordinary_unresolved']and traversal_complete and context_verified
    promo_listing=source_offers==native_offers and context_verified and traversal_complete
    promo_inventory=bool(predicted)and promo_listing and all(not o.get('scoped_rule_unresolved')and not o['listing_unresolved']
        and o['raw_rules'].get('discountRuleType')in ('fixed','percentage')for o in predicted)
    # Promotional IDs remain source IDs even when two native labels are identical.
    return {'ordinary_inventory_validated':complete,'discovery_complete':complete,
            'ordinary_native_match':ordinary_match,'ordinary_identity_method':'unique_category_id_and_normalized_name',
            'native_item_id_join':False,'promotional_listing_validated':promo_listing,
            'listed_offer_ids':[o['offer_id']for o in predicted],'best_seller_item_ids':list(popularity_ids),
            'popularity_identity_validated':popularity_ok,'promotional_inventory_validated':promo_inventory,
            'promotional_scope':'source_definitions_listing_and_linked_products','redemption_pricing_supported':False,
            'inventory_time_basis':evaluation['time_basis'],
            'requested_time_inventory_verified':evaluation['time_basis']=='requested_pickup_time'or catalog['context']['schedule']['kind']=='asap',
            'unresolved':evaluation['ordinary_unresolved']+(['native_mounting_not_validated']if not traversal_complete else[]) }
