"""Saved live Toast trees, source binding, receipts and failure-safe API capture."""
import copy
import json
from pathlib import Path
import subprocess
from unittest.mock import Mock

import pytest
import requests

import toast_options_api as api
from menu_capture_storage import atomic_json
from test_toast_menu_harvest import toast

FIXTURES=Path(__file__).parent/'fixtures/toast-options-api'
URL='https://malekalkabob.com/order/malek-al-kabob-taylor-22371-goddard-rd?diningOption=takeout'
RESTAURANT='d06ca961-92ba-4e3a-bfee-838d209f22ad'
SLUG='malek-al-kabob-taylor-22371-goddard-rd'


def fixture(name='shawarma-plate'):
    if not FIXTURES.exists():
        pytest.skip('Local Toast option captures are unavailable')
    return json.loads((FIXTURES/(name+'.json')).read_text())


def target(response=None):
    details=(response or fixture())['body'][0]['data']['menuItemDetails']
    return {'source_url':URL,'restaurant_guid':RESTAURANT,
            'item_id':details['guid'],'group_id':details['itemGroupGuid']}


def snapshot(response=None):
    details=(response or fixture())['body'][0]['data']['menuItemDetails']
    return {'source_url':URL,'session_id':'fixture-visitor',
        'locations':[{'short_url':'other-store','restaurant_guid':'219deea1-f90c-4f29-8cef-ef0a3f3a465b'},
                     {'short_url':SLUG,'restaurant_guid':RESTAURANT}],
        'jsonld':[json.dumps({'@type':'Restaurant','@id':URL,'hasMenu':{'@type':'Menu',
            'hasMenuSection':[{'@type':'MenuSection','@id':URL.split('?')[0]+'#'+details['itemGroupGuid'],
                              'name':'Main','hasMenuItem':[{'@type':'MenuItem','url':URL.split('?')[0]+'/item-dish_'+details['guid']}]}]}})]}


def client(response=None):
    response=response or fixture()
    c=Mock();c._toast_options_context=None
    c.evaluate.side_effect=lambda tab,js,**kw: snapshot(response) if js==api.CONTEXT_JS else copy.deepcopy(response)
    return c


def captured(tmp_path,response=None):
    response=response or fixture();c=client(response)
    t=target(response);entry={'item_id':t['item_id'],'section':'Main'}
    result=toast.capture_item_options(c,'tab',entry,tmp_path)
    return c,entry,result


def walk_groups(groups):
    for group in groups:
        yield group
        for option in group['options']:
            yield from walk_groups(option['option_groups'])


def test_hot_bread_size_prices_replace_base_and_are_not_flat_surcharges():
    response=fixture('hot-bread');result=api.normalize_options(response,target(response))
    group=result['option_groups'][0]
    assert group['required'] and group['min_selections']==group['max_selections']==1
    assert group['selection']=='single_select' and group['pricing_mode']=='REPLACES_PRICE'
    assert [(o['name'],o['price']) for o in group['options']]==[('1/2 Dozen',5.95),('Dozen',7.95)]
    assert group['toast_reference']['defaultOptionsChargePrice']=='YES'


def test_butter_chicken_preserves_optional_limits_paid_substitutions_and_included_mode():
    response=fixture('butter-chicken');result=api.normalize_options(response,target(response))
    by_name={g['group']:g for g in result['option_groups']}
    assert len(by_name)==4
    spice=by_name['Spice Level Main']
    assert spice['required'] is False and spice['min_selections']==0 and spice['max_selections']==1
    assert spice['pricing_mode']=='INCLUDED'
    assert all(o['price']==0 for o in spice['options'])
    extras=by_name['Add/Extra Main Options']
    assert extras['max_selections'] is None and extras['pricing_mode']=='ADJUSTS_PRICE'
    assert extras['options'][0]['name']=='add POTATO' and extras['options'][0]['price']==1.95


def test_null_modifier_price_is_kept_only_for_included_groups():
    response=fixture('butter-chicken')
    groups=response['body'][0]['data']['menuItemDetails']['modifierGroups']
    included=next(g for g in groups if g['pricingMode']=='INCLUDED')
    for modifier in included['modifiers']:modifier['price']=None
    result=api.normalize_options(response,target(response))
    spice=next(g for g in result['option_groups'] if g['pricing_mode']=='INCLUDED' and g['group_id']==included['guid'])
    assert spice['options'] and all(o['price'] is None for o in spice['options'])
    del included['modifiers'][0]['price']
    with pytest.raises(ValueError,match='modifier_identity_or_price_invalid'):api.normalize_options(response,target(response))
    response=fixture('butter-chicken')
    paid=next(g for g in response['body'][0]['data']['menuItemDetails']['modifierGroups'] if g['pricingMode']!='INCLUDED')
    paid['modifiers'][0]['price']=None
    with pytest.raises(ValueError,match='modifier_identity_or_price_invalid'):api.normalize_options(response,target(response))


def test_full_nested_side_tree_is_retained_in_each_selection_context():
    response=fixture();result=api.normalize_options(response,target(response))
    groups=list(walk_groups(result['option_groups']))
    assert len(result['option_groups'])==3 and len(groups)==55
    assert len({g['group_id'] for g in groups})==9
    assert sum(len(g['options']) for g in groups)==936
    rice=next(o for o in result['option_groups'][0]['options'] if o['name']=='Rice')
    assert [g['group'] for g in rice['option_groups']]==['No','Extra']
    assert result['option_tree_complete'] and result['options_scope']=='returned_tree_nesting_level_10'
    assert len(result['toast_modifier_references']['modifierOptionReferences'])==114
    assert result['api_item_metadata']['prices']==[23.95]


def test_explicit_empty_tree_requires_both_valid_operations_and_no_group_references():
    response=fixture('caesar-wrap');details=response['body'][0]['data']['menuItemDetails']
    details['modifierGroups']=[]
    refs=response['body'][1]['data']['doMenus_findMenuItem']['menuResponse']
    refs['modifierGroupReferences']=[];refs['modifierOptionReferences']=[]
    result=api.normalize_options(response,target(response))
    assert result['option_groups']==[] and result['option_tree_complete']


def test_option_references_alone_prevent_an_optionless_claim():
    response=fixture('caesar-wrap');response['body'][0]['data']['menuItemDetails']['modifierGroups']=[]
    response['body'][1]['data']['doMenus_findMenuItem']['menuResponse']['modifierGroupReferences']=[]
    with pytest.raises(ValueError,match='empty_tree'):api.normalize_options(response,target(response))


@pytest.mark.parametrize('damage',[
    'http','graphql','null_details','wrong_item','wrong_group','missing_groups','missing_price',
    'boolean_price','nan_price','missing_children','missing_flag','missing_references','unknown_reference',
    'empty_with_references','empty_choices','reversed_limits','bad_limit','missing_mode','partial_companion',
])
def test_bad_or_partial_response_never_becomes_successful_or_optionless(damage):
    response=fixture('caesar-wrap');expected=target(response)
    details=response['body'][0]['data']['menuItemDetails'];group=details['modifierGroups'][0];option=group['modifiers'][0]
    if damage=='http':response['http_status']=503
    elif damage=='graphql':response['body'][1]['errors']=[{'message':'partial backend response'}]
    elif damage=='null_details':response['body'][0]['data']['menuItemDetails']=None
    elif damage=='wrong_item':details['guid']='00000000-0000-0000-0000-000000000001'
    elif damage=='wrong_group':details['itemGroupGuid']='00000000-0000-0000-0000-000000000001'
    elif damage=='missing_groups':del details['modifierGroups']
    elif damage=='missing_price':del option['price']
    elif damage=='boolean_price':option['price']=True
    elif damage=='nan_price':option['price']=float('nan')
    elif damage=='missing_children':del option['modifierGroups']
    elif damage=='missing_flag':del option['allowsDuplicates']
    elif damage=='missing_references':response['body'][1]['data']['doMenus_findMenuItem']['menuResponse']=None
    elif damage=='unknown_reference':group['guid']='00000000-0000-0000-0000-000000000001'
    elif damage=='empty_with_references':details['modifierGroups']=[]
    elif damage=='empty_choices':group['modifiers']=[]
    elif damage=='reversed_limits':group.update(minSelections=2,maxSelections=1)
    elif damage=='bad_limit':group['maxSelections']=True
    elif damage=='missing_mode':del group['pricingMode']
    else:response['body'][1]['data']['doMenus_findMenuItem']['menuItem']=None
    with pytest.raises(ValueError):api.normalize_options(response,expected)


def test_nesting_limit_is_incomplete_rather_than_silently_truncating():
    response=fixture('caesar-wrap');group=response['body'][0]['data']['menuItemDetails']['modifierGroups'][0]
    for _ in range(api.NESTING_LEVEL):
        child=copy.deepcopy(group);child['modifiers']=child['modifiers'][:1]
        group['modifiers'][0]['modifierGroups']=[child];group=child
    with pytest.raises(ValueError,match='nesting_limit'):api.normalize_options(response,target(response))


def test_default_duplicate_flags_and_negative_price_are_not_reinterpreted():
    response=fixture('caesar-wrap');option=response['body'][0]['data']['menuItemDetails']['modifierGroups'][0]['modifiers'][0]
    option.update(isDefault=True,selected=True,allowsDuplicates=True,price=-1)
    o=api.normalize_options(response,target(response))['option_groups'][0]['options'][0]
    assert o['is_default'] and o['selected'] and o['allows_duplicates'] and o['price']==-1


def test_missing_limit_is_distinct_from_explicit_unbounded_null():
    response=fixture('caesar-wrap');del response['body'][0]['data']['menuItemDetails']['modifierGroups'][0]['maxSelections']
    with pytest.raises(ValueError,match='limits_missing'):api.normalize_options(response,target(response))


def test_conflicting_references_do_not_silently_pick_one_price_policy():
    response=fixture('caesar-wrap');refs=response['body'][1]['data']['doMenus_findMenuItem']['menuResponse']['modifierGroupReferences']
    refs.append({**refs[0],'pricingStrategy':'different-policy'})
    with pytest.raises(ValueError,match='reference_ambiguous'):api.normalize_options(response,target(response))


def test_duplicate_references_differing_only_by_reference_id_are_accepted():
    response=fixture('caesar-wrap');refs=response['body'][1]['data']['doMenus_findMenuItem']['menuResponse']['modifierGroupReferences']
    refs.append({**refs[0],'referenceId':int(refs[0].get('referenceId') or 0)+999})
    result=api.normalize_options(response,target(response))
    assert result['option_tree_complete'] and result['option_groups']


def test_empty_tree_with_optionless_stub_group_references_is_accepted():
    response=fixture('caesar-wrap')
    response['body'][0]['data']['menuItemDetails']['modifierGroups']=[]
    refs=response['body'][1]['data']['doMenus_findMenuItem']['menuResponse']
    refs['modifierOptionReferences']=[];refs['preModifierGroupReferences']=[]
    assert refs['modifierGroupReferences']
    result=api.normalize_options(response,target(response))
    assert result['option_groups']==[] and result['option_tree_complete']


def test_context_binds_ordering_slug_and_does_not_print_session():
    value=api.parse_context(snapshot())
    assert value.restaurant_guid==RESTAURANT and len(value.item_groups)==1
    assert 'fixture-visitor' not in repr(value)


def test_slugless_branded_order_page_needs_exactly_one_store_in_its_ordering_state():
    root='https://malekalkabob.com/order'
    snap=snapshot();snap['source_url']=root+'?diningOption=takeout'
    snap['jsonld']=[t.replace(URL,root).replace(URL.split('?')[0],root) for t in snap['jsonld']]
    with pytest.raises(api.OptionsCaptureError):api.parse_context(snap)  # marketing locations alone
    store={'__typename':'Restaurant','shortUrl':SLUG,'guid':RESTAURANT}
    snap['ordering_state']=json.dumps({'ROOT_QUERY':{'restaurantV2':store}})
    context=api.parse_context(snap)
    assert context.restaurant_guid==RESTAURANT and len(context.item_groups)==1
    expression=api.fetch_expression(context,{'restaurant_guid':RESTAURANT,'item_id':'i','group_id':'g'})
    harness=r'''
      const vm=require('vm'),fs=require('fs'),input=JSON.parse(fs.readFileSync(0,'utf8'));
      Promise.all(input.paths.map(pathname=>vm.runInNewContext(input.expression,{location:{protocol:'https:',host:'malekalkabob.com',pathname},
        AbortController,setTimeout,clearTimeout,fetch:async()=>({status:200,json:async()=>[]})}))).then(r=>process.stdout.write(JSON.stringify(r.map(x=>x.error||'ok'))));
    '''
    output=subprocess.run(['node','-e',harness],text=True,capture_output=True,check=True,timeout=10,
        input=json.dumps({'expression':expression,'paths':['/order','/order/','/order/item-soup_1','/order/other-store','/']}))
    assert json.loads(output.stdout)==['ok','ok','ok','source_changed','source_changed']
    snap['ordering_state']=json.dumps({'ROOT_QUERY':{'a':store,'b':{**store,'guid':'219deea1-f90c-4f29-8cef-ef0a3f3a465b'}}})
    with pytest.raises(api.OptionsCaptureError):api.parse_context(snap)


def test_slugless_page_items_may_name_their_store_but_only_one():
    root='https://malekalkabob.com/order'
    snap=snapshot();snap['source_url']=root+'?diningOption=takeout'
    data=json.loads(snap['jsonld'][0]);data['@id']=root
    section=data['hasMenu']['hasMenuSection'][0];section['@id']=root+'#'+section['@id'].split('#')[1]
    assert SLUG in section['hasMenuItem'][0]['url']
    snap['jsonld']=[json.dumps(data)]
    assert api.menu_structure(snap['source_url'],snap['jsonld'],allow_root_order=True)['item_store']==SLUG
    assert api.parse_context(snap).restaurant_guid==RESTAURANT
    # Item links naming a store the page does not know, or two stores, stay rejected.
    other=copy.deepcopy(snap);other['locations']=other['locations'][:1]
    with pytest.raises(api.OptionsCaptureError):api.parse_context(other)
    item=section['hasMenuItem'][0]
    section['hasMenuItem'].append({**item,'url':item['url'].replace(SLUG,'other-store')})
    with pytest.raises(ValueError,match='menu_item_source_mismatch'):
        api.menu_structure(snap['source_url'],[json.dumps(data)],allow_root_order=True)


def test_ordering_state_is_authoritative_over_marketing_location_metadata():
    snap=snapshot();snap['locations'][1]['restaurant_guid']='00000000-0000-0000-0000-000000000001'
    snap['ordering_state']=json.dumps({'ROOT_QUERY':{'restaurantV2':{
        '__typename':'Restaurant','shortUrl':SLUG,'guid':RESTAURANT}}})+';window.__FLAGS_STATE__={};'
    assert api.parse_context(snap).restaurant_guid==RESTAURANT


def test_apollo_fallback_decodes_only_first_json_value_without_executing_trailing_code():
    snap=snapshot();snap['apollo_state']=json.dumps({'Location':{'__typename':'RestaurantLocation',
        'shortUrl':SLUG,'externalId':RESTAURANT}})+';throw new Error("must not execute");'
    assert api.parse_context(snap).restaurant_guid==RESTAURANT


def test_context_js_handles_multiple_embedded_assignments_and_isolated_globals():
    snap=snapshot();location=snap['locations'][1]
    ordering={'ROOT_QUERY':{'restaurantV2':{'__typename':'Restaurant','guid':location['restaurant_guid'],'shortUrl':SLUG}}}
    scripts=['window.__APOLLO_STATE__ = {};\n window.__OO_STATE__ = '+json.dumps(ordering)+';\n window.__FLAGS_STATE__ = {};',
             "var _session_id = 'fixture-visitor';"]
    harness=r'''
      const vm=require('vm'),fs=require('fs'),input=JSON.parse(fs.readFileSync(0,'utf8'));
      const context={location:{href:input.url},document:{scripts:input.scripts.map(textContent=>({textContent})),
        querySelectorAll:()=>input.jsonld.map(textContent=>({textContent}))}};
      process.stdout.write(JSON.stringify(vm.runInNewContext(input.expression,context)));
    '''
    output=subprocess.run(['node','-e',harness],text=True,capture_output=True,check=True,timeout=10,
        input=json.dumps({'url':URL,'scripts':scripts,'jsonld':snap['jsonld'],'expression':api.CONTEXT_JS}))
    result=api.parse_context(json.loads(output.stdout))
    assert result.restaurant_guid==RESTAURANT and result.session_id=='fixture-visitor'


@pytest.mark.parametrize('damage',['wrong_slug','missing_session','foreign_jsonld','ambiguous_restaurant','invalid_jsonld'])
def test_unbound_or_missing_context_stops_before_any_api_request(damage):
    snap=snapshot()
    if damage=='wrong_slug':snap['source_url']=URL.replace(SLUG,'different-store')
    elif damage=='missing_session':snap['session_id']=None
    elif damage=='foreign_jsonld':snap['jsonld']=[t.replace('malekalkabob.com','other.example') for t in snap['jsonld']]
    elif damage=='ambiguous_restaurant':snap['locations'][0]['short_url']=SLUG
    else:snap['jsonld']=['not json']
    with pytest.raises(api.OptionsCaptureError) as error:api.parse_context(snap)
    assert error.value.fatal


def test_category_membership_disambiguates_same_item_in_multiple_groups():
    snap=snapshot();ld=json.loads(snap['jsonld'][0]);group=ld['hasMenu']['hasMenuSection'][0]
    other=copy.deepcopy(group);other['name']='Different';other['@id']=URL.split('?')[0]+'#00000000-0000-0000-0000-000000000001'
    ld['hasMenu']['hasMenuSection'].append(other);snap['jsonld']=[json.dumps(ld)]
    context=api.parse_context(snap);item={'item_id':target()['item_id'],'section':'Main'}
    assert api.item_target(context,item)['group_id']==target()['group_id']
    with pytest.raises(api.OptionsCaptureError):api.item_target(context,{**item,'section':'Unknown'})


def test_success_persists_raw_receipt_and_resumes_without_downgrading_nested_data(tmp_path):
    c,item,result=captured(tmp_path)
    assert result['modal_capture_status']=='captured' and result['option_capture_method']==api.METHOD
    entry={**item,**result}
    assert api.reusable_capture(entry)
    receipt=Path(result['option_raw_artifact']['path']).read_text()
    assert 'fixture-visitor' not in receipt and 'proxy-authorization' not in receipt.lower()
    doc=tmp_path/'capture.json';toast.write_checkpoint(doc,URL,URL,[entry],False)
    previous,reason=toast.load_previous_options(doc,URL)
    assert reason is None and previous[item['item_id']]==toast.compact_modal_outcome(entry)
    assert len(list(walk_groups(previous[item['item_id']]['option_groups'])))==55
    assert c.click.call_count==0 and c._post.call_count==0


@pytest.mark.parametrize('damage',['missing_artifact','changed_bytes','changed_groups','changed_receipt_request'])
def test_damaged_api_checkpoint_is_recaptured_instead_of_reused(tmp_path,damage):
    _,item,result=captured(tmp_path,fixture('caesar-wrap'));entry={**item,**result}
    path=Path(result['option_raw_artifact']['path'])
    if damage=='missing_artifact':path.unlink()
    elif damage=='changed_bytes':path.write_text('{}')
    elif damage=='changed_groups':entry['option_groups'][0]['options'][0]['price']=999
    else:
        receipt=json.loads(path.read_text());receipt['request_body'][0]['variables']['input']['restaurantGuid']='wrong'
        entry['option_raw_artifact']=atomic_json(path,receipt)
    assert not api.reusable_capture(entry)


def test_failure_receipt_is_retained_and_cannot_become_optionless(tmp_path):
    response=fixture('caesar-wrap');response['body'][0]['errors']=[{'message':'backend failed'}]
    _,_,result=captured(tmp_path,response)
    assert result['modal_capture_status']=='failed' and not result['option_tree_complete']
    assert Path(result['option_raw_artifact']['path']).exists()


def test_recipe_rejection_is_global_not_a_terminal_failure_of_each_item(tmp_path):
    response=fixture('caesar-wrap');response['body'][0]['errors']=[{'message':'PersistedQueryNotFound'}]
    with pytest.raises(RuntimeError,match='checkpoint saved'):captured(tmp_path,response)


@pytest.mark.parametrize('status',[401,403,408,429,500,503])
def test_global_http_failure_stops_batch_instead_of_failing_every_menu_item(tmp_path,status):
    response=fixture('caesar-wrap');response['http_status']=status
    with pytest.raises(RuntimeError,match='checkpoint saved'):captured(tmp_path,response)


def test_browser_loss_invalidates_cached_context_before_worker_recovery(tmp_path):
    c=client();c.evaluate.side_effect=[snapshot(),requests.ConnectionError('lost')]
    with pytest.raises(requests.ConnectionError):api.capture_options(c,'tab',{'item_id':target()['item_id'],'section':'Main'},tmp_path)
    assert c._toast_options_context is None


def test_failed_artifact_write_prevents_accepting_a_capture(tmp_path,monkeypatch):
    monkeypatch.setattr(api,'atomic_write',Mock(side_effect=OSError('disk full')))
    with pytest.raises(OSError,match='disk full'):captured(tmp_path)


def test_explicit_dom_fallback_does_not_claim_complete_recursive_api_data(monkeypatch):
    monkeypatch.setattr(toast,'capture_item_modal',Mock(return_value={'option_groups':[],'modal_capture_status':'confirmed_optionless'}))
    result=toast.capture_item_options(Mock(),'tab',{'item_id':'one','section':'Main'},Path('/unused'),'dom')
    assert result['option_capture_method']=='toast_dom' and result['option_tree_complete'] is False
