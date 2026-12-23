"""Offline source extraction and adversarial mutations; no live capture claims."""
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
from urllib.parse import urlencode

import pytest

import spoton_data as data
import spoton_contract as contract

F=Path(__file__).parent/'fixtures/spoton-v1'


def load(name):return json.loads((F/name).read_text())
def context():return load('contract-cases.json')['context']
def setup():
    source=load('identity-source.json')
    return data.parse_location_settings(source['merchantData'],source['digital_location'],source['jsonld'],source_url=source['source_url'])
def catalog(source=None,**changes):
    ctx=changes.pop('context',context());rec=changes.pop('recommendations',load('identity-source.json')['recommendations'])
    return data.parse_catalog(load('catalog.json') if source is None else source,setup(),ctx,
        request_url=changes.pop('request_url',load('contract-cases.json')['catalog_receipt']['request_url']),recommendations=rec,**changes)
def url_for(ident,ctx=None):
    # Synthetic request descriptors for schema-only mutations. Actual acquisition
    # URLs/timestamps remain in fixtures; no authenticated receipts are claimed.
    ctx=ctx or context()
    return 'https://order.spoton.com/api/merchants/'+ctx['merchant_id']+'/menu-items/'+ident+'?'+urlencode(
        {'orderDateTime':ctx['order_at'],'orderTypeId':ctx['order_type_id']})
def detail(source=None,menu=None,ident=None):
    menu=menu or catalog();ident=ident or load('expected.json')['item']['item_location_id']
    return data.parse_item_detail(load('garlic-butter.json')if source is None else source,menu,ident,request_url=url_for(ident,menu['context']))
def valid_tree():
    # Synthetic finite cap for legacy interpretation-1 tests. Revision 2's
    # observed zero-as-uncapped semantics are tested in test_spoton_coverage.py.
    source=load('garlic-butter.json');source['modifiers'][1]['max']=8;return source


def test_contextual_catalog_matches_saved_native_and_contract_oracles():
    value=catalog();expected=load('expected.json');native=load('native-catalog.json')
    assert value['schema_version']==1 and value['platform']=='spoton' and value['source_schema']==contract.SOURCE_SCHEMA
    assert value['restaurant']==expected['identity']
    assert len(value['result'])==value['inventory']['unique_items']==90
    assert len(value['sections'])==11 and value['hidden_sections']==[]
    assert value['inventory']['item_occurrences']==90 and value['coverage']['inventory_complete']
    assert value['inventory']['inventory_validated'] is False and not value['complete'] and not value['order_mode_verified']
    normalized={(row['name'],' '.join(row['description'].split()),row['price_cents'])for row in value['result']}
    displayed={(row['name'],' '.join(row['description'].split()),int(Decimal(row['price'].replace('$',''))*100))for row in native['cards']}
    assert normalized==displayed
    empty=next(s for s in value['sections']if s['section_id']==expected['catalog']['empty_category_ids'][0])
    assert empty['item_location_ids']==[] and empty['declared_hours'] is None
    for row in value['result']:
        assert row['is_sub_item'] is False and row['price_kind']=='absolute'
        assert row['option_capture_status']=='pending' and not row['options_captured']
        assert row['option_groups'] is row['sub_item_groups'] is None
        assert row['source_catalog_relations']=={'modifiers':None,'defaultModifiers':None,'subItems':None}
        assert contract.detail_task(row,value['context'])
    receipt=load('contract-cases.json')['catalog_receipt'];receipt['coverage']=value['coverage']
    contract.validate_receipt_descriptor(receipt,contract.catalog_task(value['context']),value['context'])


def test_location_identity_declarations_and_currency_basis_are_kept_separate():
    value=setup();source=load('identity-source.json')
    assert value['timezone']=='America/New_York' and value['declared_hours']['ordering']['timezone']=='America/Detroit'
    assert value['declared_hours']['business']['hours']==source['merchantData']['hoursOfOperation']
    assert value['declared_hours']['ordering']['weekly']==source['digital_location']['schedule']['weekly']
    assert value['declared_ordering']['pickup_type']['asapOrderDateTime']=='2026-11-17T16:30:00-05:00'
    assert value['declared_ordering']['digital_ordering']['isScheduledOrderingAvailable'] is False
    assert value['currency']=='USD' and value['currency_basis']=='supported_US_storefront_scope_and_native_dollar_prices'
    assert value['unresolved_declarations']==[]
    assert 'paymentTokenizationKey'not in json.dumps(value)
    source['digital_location']['schedule']['overrides']=[{'unverified':'holiday format'}]
    other=data.parse_location_settings(source['merchantData'],source['digital_location'],source['jsonld'],source_url=source['source_url'])
    assert other['declared_hours']['ordering']['overrides']==[{'unverified':'holiday format'}]
    assert other['unresolved_declarations']==['ordering_overrides_not_interpreted']


@pytest.mark.parametrize('change',['merchant','alias','address','pickup','zone','country'])
def test_foreign_or_malformed_setup_sources_reject(change):
    s=load('identity-source.json')
    if change=='merchant':s['digital_location']['blid']='BL-0000-0000-0000'
    elif change=='alias':s['merchantData']['businessLocation']['id']='BL-0000-0000-0000'
    elif change=='address':s['digital_location']['address']['address1']='Other street'
    elif change=='pickup':s['digital_location']['pickupMenuId']='other-mode'
    elif change=='zone':s['merchantData']['locationTimezone']='Unknown/Timezone'
    else:s['jsonld']['address']['addressCountry']='CA'
    with pytest.raises(contract.SpotOnContractError):
        data.parse_location_settings(s['merchantData'],s['digital_location'],s['jsonld'],source_url=s['source_url'])


def test_popularity_uses_item_location_ids_without_enlarging_menu_inventory():
    value=catalog();by_location={r['item_location_id']:r for r in value['result']}
    assert len(value['recommendations'])==12
    for rec in value['recommendations']:
        assert rec['source_reference_id']==rec['item_location_id'] and rec['reference_status']=='in_catalog'
        assert rec['item_id']==by_location[rec['item_location_id']]['item_id']
        assert rec['item_id']!=rec['source_reference_id']
    recs=load('identity-source.json')['recommendations']+[{'itemId':'not-in-current-menu','name':'Old recommendation'}]
    other=catalog(recommendations=recs)
    assert len(other['result'])==90 and other['recommendations'][-1]['reference_status']=='unresolved'
    assert other['recommendations'][-1]['item_location_id'] is None


@pytest.mark.parametrize('field,value',[('order_type_id','delivery-type'),('timezone','America/Detroit')])
def test_context_must_match_the_parsed_pickup_setup_not_only_the_request_label(field,value):
    ctx=context();ctx[field]=value
    url='https://order.spoton.com/api/merchants/'+ctx['merchant_id']+'/menu-groups?'+urlencode(
        {'orderTypeId':ctx['order_type_id'],'orderDateTime':ctx['order_at'],'includeMenuItems':'true'})
    with pytest.raises(data.SpotOnDataError,match='source_context_mismatch'):
        data.parse_catalog(load('catalog.json'),setup(),ctx,request_url=url)


def test_same_location_merges_memberships_but_same_name_does_not_merge_dishes():
    source=load('catalog.json');original=source[0]['menuItems'][0]
    duplicate=deepcopy(original);duplicate['position']=123;source[1]['menuItems'].append(duplicate)
    value=catalog(source);row=next(r for r in value['result']if r['item_location_id']==original['menuItemLocationId'])
    assert len(value['result'])==90 and len(row['section_ids'])==2 and value['inventory']['item_occurrences']==91
    assert row['section_positions'][source[1]['id']]==123
    clone=deepcopy(original);clone.update(id='another-item',menuItemLocationId='another-location')
    source[0]['menuItems'].append(clone);value=catalog(source)
    assert len(value['result'])==91 and sum(r['name']==original['name']for r in value['result'])==2


@pytest.mark.parametrize('change',['duplicate_category','duplicate_member','conflict_price','bad_root_role','missing_flags','unknown_field'])
def test_ambiguous_or_unsupported_catalog_structures_do_not_silently_succeed(change):
    source=load('catalog.json')
    if change=='duplicate_category':source.append(deepcopy(source[0]))
    elif change=='duplicate_member':source[0]['menuItems'].append(deepcopy(source[0]['menuItems'][0]))
    elif change=='conflict_price':
        row=deepcopy(source[0]['menuItems'][0]);row['price']='123';source[1]['menuItems'].append(row)
    elif change=='bad_root_role':source[0]['menuItems'][0]['isSubItem']=True
    elif change=='missing_flags':source[0]['menuItems'][0].pop('inStock')
    else:source[0]['menuItems'][0]['freeModifierQuantity']=1
    with pytest.raises(contract.SpotOnContractError):catalog(source)


def test_catalog_empty_arrays_still_require_item_details_and_stock_is_not_quantity_guesswork():
    source=load('catalog.json');row=source[0]['menuItems'][0]
    row.update(modifiers=[],defaultModifiers=[],subItems=[],inStock=False,isAvailable=False)
    value=catalog(source);parsed=value['result'][0]
    assert not parsed['options_captured'] and parsed['option_capture_status']=='pending'
    assert parsed['source_availability']=={'in_stock':False,'is_available':False,'use_quantity_on_hand':False,'quantity_on_hand':'0'}
    normal=catalog()['result'][0]
    assert normal['source_availability']['in_stock'] is True and normal['source_availability']['quantity_on_hand']=='0'


@pytest.mark.parametrize('payload',['',b'\xff','{','NaN','{"id":1,"id":2}',float('nan')])
def test_malformed_json_rejects_instead_of_becoming_an_empty_menu(payload):
    with pytest.raises(data.SpotOnDataError,match='malformed_json'):data.decode_source(payload)


@pytest.mark.parametrize('payload',[[],None,{},[{'id':'empty','name':'Empty','description':'','position':0,'menuItems':None}]])
def test_invalid_or_empty_catalogs_reject(payload):
    with pytest.raises(contract.SpotOnContractError):
        if payload is None:data.parse_catalog(payload,setup(),context(),request_url=load('contract-cases.json')['catalog_receipt']['request_url'])
        else:catalog(payload)


@pytest.mark.parametrize('amount,expected',[('0',0),('3.29',329),('6',600),('1.20',120),('0.000',0)])
def test_decimal_source_prices_are_exact_cents(amount,expected):assert data.cents(amount)==expected


@pytest.mark.parametrize('amount',[True,6,6.0,None,'$6','NaN','Infinity','1e2',' 6','+6','0.001','-1'])
def test_invalid_or_unimplemented_prices_are_never_rounded_or_coerced(amount):
    with pytest.raises(data.SpotOnDataError):data.cents(amount)


def test_recursive_tree_preserves_parent_child_prices_and_scoped_ids():
    value=detail();source=load('garlic-butter.json')
    assert value['price_cents']==1600 and value['price_kind']=='absolute'
    assert value['coverage']=={'item_id':source['id'],'item_location_id':source['menuItemLocationId'],
                               'tree_complete':True,'pricing_validated':True,'rules_validated':False}
    assert value['option_capture_status']=='partial' and not value['options_captured']
    assert len(value['unresolved'])==1 and value['unresolved'][0]['code']=='unresolved_zero_maximum'
    zero=value['option_groups'][1]
    assert zero['minimum']==0 and zero['maximum'] is None and zero['source_rules']['maximum']==0
    salad,bowl,cup=value['sub_item_groups'][0]['items']
    assert [i['price_adjustment_cents']for i in (salad,bowl,cup)]==[0,300,200]
    assert all(i['price_kind']=='additive' and 'price_cents'not in i for i in (salad,bowl,cup))
    standalone=next(r for r in catalog()['result']if r['item_location_id']==salad['item_location_id'])
    assert standalone['item_id']==salad['item_id'] and standalone['price_cents']==500
    assert len(salad['option_groups'])==2 and salad['source_defaults']==source['subItems'][0]['items'][0]['defaultModifiers']
    paths=[c['path']for g in value['option_groups']for c in g['choices']]+[c['path']for g in salad['option_groups']for c in g['choices']]
    assert len(paths)==len(set(paths))==21
    repeated=value['option_groups'][1]['choices'][0];same=salad['option_groups'][1]['choices'][0]
    assert repeated['choice_id']==same['choice_id'] and repeated['path']!=same['path']


def test_repeated_child_identity_keeps_different_parent_prices_and_unavailable_choices():
    source=valid_tree();second=deepcopy(source['subItems'][0]);second['id']='another-parent-group'
    second['items'][0]['price']='2';source['subItems'].append(second)
    source['modifiers'][1]['modifiers'][0].update(inStock=False,isAvailable=False)
    value=detail(source);first=value['sub_item_groups'][0]['items'][0];other=value['sub_item_groups'][1]['items'][0]
    assert first['item_location_id']==other['item_location_id'] and first['path']!=other['path']
    assert first['price_adjustment_cents']==0 and other['price_adjustment_cents']==200
    unavailable=value['option_groups'][1]['choices'][0]
    assert unavailable['source_availability']=={'in_stock':False,'is_available':False}
    assert len(value['option_groups'][1]['choices'])==8 and value['options_captured']


def test_limits_that_might_imply_unobserved_quantities_remain_unresolved():
    source=valid_tree();source['modifiers'][0].update(min=4,max=8)
    value=detail(source);group=value['option_groups'][0]
    assert group['minimum']==4 and group['maximum'] is None
    assert group['source_rules']=={'minimum':4,'maximum':8}
    assert not value['coverage']['rules_validated']
    assert {i['code']for i in value['unresolved']}=={'selection_minimum_exceeds_choices','selection_maximum_exceeds_choices'}


def test_ordinary_and_choice_list_prices_each_contribute_one_charge():
    value=detail();grilled=next(c for c in value['option_groups'][1]['choices']if c['name']=='Grilled Chicken')
    assert grilled['price_cents']==600 and grilled['price_basis']=='single_option_price'
    assert grilled['source_pricing']['choice_list_price']=='0'
    assert grilled['options']==[] and grilled['source_options'][0]['price']=='6'
    protein=value['sub_item_groups'][0]['items'][0]['option_groups'][1]
    child=next(c for c in protein['choices']if c['name']=='Grilled Chicken')
    assert protein['is_choice_list'] and child['price_cents']==600 and child['price_basis']=='choice_list_price'
    assert child['options']==[] and child['source_options'][0]['price']=='6'
    assert value['price_cents']+value['sub_item_groups'][0]['items'][0]['price_adjustment_cents']+child['price_cents']==2200
    pasta=value['option_groups'][0]['choices'][0]
    assert pasta['price_cents'] is None and pasta['price_basis']=='option_specific_price'
    assert [o['name']for o in pasta['options']]==['W/ ','Onside']
    assert [o['price_cents']for o in pasta['options']]==[0,0]


def test_option_specific_prices_are_alternatives_without_an_invented_default():
    source=load('garlic-butter.json');source['modifiers'][0]['modifiers'][0]['options'][1]['price']='1.50'
    value=detail(source);pasta=value['option_groups'][0]['choices'][0]
    assert pasta['price_cents'] is None and [o['price_cents']for o in pasta['options']]==[0,150]
    assert pasta['initially_selected'] is False and value['coverage']['pricing_validated']


def test_zero_prices_and_choice_option_ids_do_not_create_default_selections():
    value=detail()
    for item in (value,*value['sub_item_groups'][0]['items']):
        for group in item['option_groups']:
            assert group['default_status']=='explicit_none'
            assert all(c['initially_selected'] is False for c in group['choices'])
    source=valid_tree();source['defaultModifiers'][0]['modifiers']=[{'unverified_default_format':'keep me'}]
    value=detail(source);group=value['option_groups'][0]
    assert group['default_status']=='unresolved' and all(c['initially_selected'] is None for c in group['choices'])
    assert value['source_defaults'][0]['modifiers']==[{'unverified_default_format':'keep me'}]
    assert not value['coverage']['rules_validated']


@pytest.mark.parametrize('change',['missing_default','disabled_options','implicit_default'])
def test_unverified_default_rules_are_preserved_and_block_complete_detail_coverage(change):
    source=valid_tree()
    if change=='missing_default':source['defaultModifiers'].pop(0)
    elif change=='disabled_options':source['defaultModifiers'][0]['disabledOptionIDs']=['some-source-id']
    else:source['modifiers'][0]['implicitDefaultModOptionText']='unverified text'
    value=detail(source)
    assert not value['options_captured'] and not value['coverage']['rules_validated']
    assert any(i['domain']=='rules'for i in value['unresolved'])


@pytest.mark.parametrize('change',['choice_option','default_group','default_link','duplicate_default','duplicate_choice','duplicate_choice_link','duplicate_child'])
def test_broken_references_and_duplicate_scoped_nodes_reject(change):
    source=load('garlic-butter.json');group=source['modifiers'][0]
    if change=='choice_option':group['modifiers'][0]['choiceOptionId']='nonexistent-option'
    elif change=='default_group':source['defaultModifiers'][0]['modInfoId']='foreign-group'
    elif change=='default_link':source['defaultModifiers'][0]['id']='different-underlying-group'
    elif change=='duplicate_default':source['defaultModifiers'].append(deepcopy(source['defaultModifiers'][0]))
    elif change=='duplicate_choice':group['modifiers'].append(deepcopy(group['modifiers'][0]))
    elif change=='duplicate_choice_link':group['modifiers'][1]['groupItemId']=group['modifiers'][0]['groupItemId']
    else:source['subItems'][0]['items'].append(deepcopy(source['subItems'][0]['items'][0]))
    with pytest.raises(contract.SpotOnContractError):detail(source)


@pytest.mark.parametrize('change',['summary','choice_list_option_price','choice_list_multiple_options','sub_pricing_kind','rollup'])
def test_unobserved_price_compositions_remain_explicitly_partial(change):
    source=valid_tree()
    if change=='summary':source['modifiers'][1]['modifiers'][0]['choiceListPrice']='99'
    elif change in ('choice_list_option_price','choice_list_multiple_options'):
        choice=source['subItems'][0]['items'][0]['modifiers'][1]['modifiers'][0]
        if change=='choice_list_option_price':choice['options'][0]['price']='99'
        else:choice['options'].append({'id':'other-option','name':'Other','price':'4'})
    elif change=='sub_pricing_kind':source['subItems'][0]['pricingKind']=77
    else:source['subItems'][0]['isRollup']=True
    value=detail(source)
    assert value['coverage']['tree_complete'] and not value['coverage']['pricing_validated']
    assert value['option_capture_status']=='partial' and not value['options_captured']
    if change in ('sub_pricing_kind','rollup'):
        assert all(i['price_adjustment_cents'] is None and i['source_price_cents'] in (0,200,300)for i in value['sub_item_groups'][0]['items'])


def test_synthetic_known_limits_can_complete_extraction_but_not_publish_a_capture():
    menu=catalog();parsed=detail(valid_tree(),menu)
    assert parsed['coverage']['tree_complete'] and parsed['coverage']['rules_validated'] and parsed['coverage']['pricing_validated']
    assert parsed['options_captured'] and parsed['option_capture_status']=='success'
    merged=data.attach_details(menu,[parsed])
    assert merged['extraction']=={'detail_responses':1,'supported_details':1,'partial_details':0,'pending_details':89}
    assert not merged['complete'] and not merged['order_mode_verified'] and not merged['completion']['menu_complete']


def test_actual_unresolved_tree_cannot_supply_a_successful_receipt_descriptor():
    v=load('contract-cases.json');parsed=detail();receipt=v['detail_receipt'];receipt['coverage']=parsed['coverage']
    with pytest.raises(contract.SpotOnContractError,match='incomplete_detail_coverage'):
        contract.validate_receipt_descriptor(receipt,v['detail_task'],v['context'])


def test_optionless_item_detail_is_confirmed_not_inferred_from_catalog():
    # The Bread body is an actual 4:30 response. Rebinding its unchanged schema to
    # the test catalog's 5:00 context is synthetic, not evidence of that capture.
    body=load('bread-basket.json');menu=catalog();row=next(r for r in menu['result']if r['item_location_id']==body['menuItemLocationId'])
    assert row['option_capture_status']=='pending'
    parsed=detail(body,menu,body['menuItemLocationId'])
    assert parsed['options_captured'] and parsed['option_capture_status']=='confirmed_optionless'
    assert parsed['option_groups']==parsed['sub_item_groups']==[] and parsed['price_cents']==700


@pytest.mark.parametrize('change',['root_id','root_location','price','stock','alcohol','child_role','unexpanded_child','unknown_field','unknown_group_field','limits','empty_options'])
def test_mismatched_incomplete_and_unsupported_detail_payloads_reject(change):
    source=load('garlic-butter.json')
    if change=='root_id':source['id']='foreign-root'
    elif change=='root_location':source['menuItemLocationId']='foreign-location'
    elif change=='price':source['price']='17'
    elif change=='stock':source['inStock']=False
    elif change=='alcohol':source['isAlcohol']=True
    elif change=='child_role':source['subItems'][0]['items'][0]['isSubItem']=False
    elif change=='unexpanded_child':source['subItems'][0]['items'][0]['modifiers']=None
    elif change=='unknown_field':source['paidQuantityModel']={'unverified':1}
    elif change=='unknown_group_field':source['modifiers'][0]['quantityPricing']=True
    elif change=='limits':source['modifiers'][0].update(min=3,max=1)
    else:source['modifiers'][0]['modifiers'][0]['options']=[]
    with pytest.raises(contract.SpotOnContractError):detail(source)


def test_context_timestamp_schema_and_detail_attachment_must_still_match():
    v=load('contract-cases.json');ctx=context();ctx['order_at']=ctx['schedule']['requested_for']='2026-11-17T17:15:00-05:00'
    with pytest.raises(contract.SpotOnContractError,match='request_context_mismatch'):catalog(context=ctx)
    menu=catalog();bad=deepcopy(menu);bad['source_schema']='unknown'
    with pytest.raises(contract.SpotOnContractError,match='unsupported_source_schema'):detail(menu=bad)
    parsed=detail(menu=menu);bad_detail=deepcopy(parsed);bad_detail['price_cents']+=1
    with pytest.raises(data.SpotOnDataError,match='detail_attachment_scope_mismatch'):data.attach_details(menu,[bad_detail])
    with pytest.raises(data.SpotOnDataError,match='invalid_detail_attachment'):data.attach_details(menu,[parsed,parsed])
    attached=data.attach_details(menu,[parsed]);assert attached['extraction']['partial_details']==1 and attached['extraction']['pending_details']==89
    assert not attached['complete'] and not menu['result'][0]['options_captured']


def test_cyclic_python_source_rejects_without_silent_recursion_or_truncation():
    source=load('garlic-butter.json');source['subItems'][0]['items'].append(source)
    with pytest.raises(data.SpotOnDataError,match='malformed_json'):detail(source)


def test_plain_text_sizes_unicode_and_source_flags_are_not_stripped():
    source=load('catalog.json');source[0]['menuItems'][0].update(name='Pizza 12" — spéciale',description='Small/Large 2 pc\nSpicy & mild')
    value=catalog(source);row=value['result'][0]
    assert row['name']=='Pizza 12" — spéciale' and row['description']=='Small/Large 2 pc\nSpicy & mild'
    assert row['source_metadata']['is_alcohol'] is False
