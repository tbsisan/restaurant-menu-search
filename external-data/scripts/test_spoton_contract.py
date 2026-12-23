"""Saved SpotOn/native comparisons and capture boundaries; entirely offline."""
from copy import deepcopy
from decimal import Decimal
import hashlib
import html
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

import pytest

from menu_capture_storage import read_artifact
import spoton_contract as c

FIXTURES = Path(__file__).parent/'fixtures/spoton-v1'


def load(name):return json.loads((FIXTURES/name).read_text())
def cases():return load('contract-cases.json')
def check_fulfillment(value):return c.verify_fulfillment(value['context'],value['before'],value['after'],**value['request_window'])
def summary(inventory=('a','b'),selected=('a',),success=('a',),deferred=(),**flags):
    return c.completion_summary(inventory,selected,success,deferred,**dict(
        {'inventory_validated':True,'context_verified':True,'latest_attempt_valid':True},**flags))


def test_portable_hashes_raw_bytes_deduplication_and_research_labels():
    p=load('provenance.json')
    assert p['fulfillment_verified_capture'] is False and p['rules_fully_verified'] is False
    assert p['network_during_curation'] is False
    assert len(p['fixtures'])==12
    for row in p['fixtures']:
        data=read_artifact({'path':row['path'],'sha256':row['sha256']},root=FIXTURES)
        assert len(data)==row['bytes']
        assert not re.search(rb'"(?:paymentTokenizationKey|proxyPassword|cookies|authorization)"\s*:',data,re.I)
    rows=load('responses.json')['responses']
    assert len(rows)==p['source_response_count']==6
    assert len({r['body']['path']for r in rows})==p['unique_source_bodies']==4
    assert len([r for r in rows if r['body']['path']=='garlic-butter.json'])==3
    for row in rows:
        body=read_artifact(row['body'],root=FIXTURES)
        assert isinstance(json.loads(body),(dict,list)) and row['status']==200 and row['method']=='GET'
    assert cases()['fixture_kind']=='synthetic_contract_examples_not_live_receipts'
    assert load('expected.json')['fixture_kind']=='research_source_native_expectations_not_verified_complete_capture'


def test_all_catalog_rows_match_independent_native_names_descriptions_and_prices():
    source=load('catalog.json');native=load('native-catalog.json')['cards'];e=load('expected.json')['catalog']
    clean=lambda value:' '.join(html.unescape(value).split())
    source_rows=[i for s in source for i in(s['menuItems']or[])]
    assert len(source)==e['categories']==11
    assert sum(bool(s['menuItems'])for s in source)==e['nonempty_categories']==10
    assert len(source_rows)==len({r['menuItemLocationId']for r in source_rows})==e['unique_item_location_ids']==90
    assert len(native)==e['native_cards']==96
    expected={(clean(i['name']),clean(i['description']),Decimal(i['price'])*100)for i in source_rows}
    observed={(clean(i['name']),clean(i['description']),Decimal(i['price'].replace('$','').replace(',',''))*100)for i in native}
    assert len(observed)==e['native_unique_rows']==90 and expected==observed
    assert [s['id']for s in source if not s['menuItems']]==e['empty_category_ids']
    assert all(r['modifiers'] is None and r['subItems'] is None for r in source_rows)
    # Null catalog relations are unexpanded, even on products with required options.
    assert load('garlic-butter.json')['modifiers'] and load('garlic-butter.json')['subItems']
    assert load('bread-basket.json')['modifiers']==load('bread-basket.json')['subItems']==[]


def test_identity_oracle_handles_empty_name_fields_and_source_proven_alias():
    expected=load('expected.json')['identity'];source=load('identity-source.json');m=source['merchantData'];digital=source['digital_location']
    assert m['id']==expected['location_id'] and m['merchantId']==m['businessLocation']['id']==digital['blid']==expected['merchant_id']
    assert m['businessLocation']['alias']==expected['business_alias']
    assert m['name']=='' and m['orgName'].strip() and digital['name']
    address=source['jsonld']['address']
    assert [address[k]for k in ('streetAddress','addressLocality','addressRegion','postalCode','addressCountry')]==[
        expected[k]for k in ('street_address','city','state','postal_code','country_code')]
    assert c.validate_identity(expected,source['source_url'])==expected
    assert c.validate_identity(expected,'https://order.spoton.com/'+expected['business_alias']+'/pickup')==expected
    assert source['embedded_menu_value_equal_to_contextual_catalog']
    assert not any('hasMenuItem'in section for section in source['jsonld']['hasMenu']['hasMenuSection'])


def test_declared_business_ordering_hours_and_observed_times_remain_separate():
    source=load('identity-source.json');m=source['merchantData'];digital=source['digital_location'];e=load('expected.json')['schedules']
    monday=next(d for d in m['hoursOfOperation']if d['dayOfWeekFull']=='Monday')
    assert [monday['openTime'],monday['closeTime']]==e['business_monday']==['11:00 AM','9:00 PM']
    weekly={d['dayIndex']:d for d in digital['schedule']['weekly']}
    assert weekly['monday']['isClosed'] is e['digital_monday_closed'] is True
    assert weekly['monday']['hours']==[]
    assert [weekly['tuesday']['hours'][0][k]for k in ('startTime','endTime')]==e['digital_tuesday']==['16:00','20:30']
    assert m['locationTimezone']==e['merchant_timezone']=='America/New_York'
    assert digital['timezone']==e['digital_ordering_timezone']=='America/Detroit'
    assert digital['firstAvailableReadyAt']=='2026-11-17T21:30:00.000Z'
    assert m['pickupOrderType']['asapOrderDateTime']==e['earliest_pickup']=='2026-11-17T16:30:00-05:00'
    assert source['embedded_menu_query_key'][-1]==e['initial_embedded_menu_query']=='2026-11-17T21:00:00.000Z'
    assert e['actual_daypart_transition_observed'] is False
    assert digital['isScheduledOrderingAvailable'] is False  # Retain source flag, not a guessed UI meaning.
    assert load('native-evidence.json')['accepted_final']['time']['text']=='Tomorrow at 5:00 PM'


def test_recursive_detail_oracles_preserve_parent_pricing_rules_and_native_matches():
    d=load('garlic-butter.json');e=load('expected.json');native=load('native-evidence.json')
    assert d['id']==e['item']['item_id'] and d['menuItemLocationId']==e['item']['item_location_id']
    assert Decimal(d['price'])*100==e['detail']['base_price_cents']==1600
    for group,oracle in zip(d['modifiers'],e['detail']['groups'],strict=True):
        assert group['name']==oracle['name'] and group['min']==oracle['minimum']
        assert len(group['modifiers'])==oracle['choices'] and group['isChoiceList'] is oracle['is_choice_list']
        assert group['name']in native['item_views']['garlic']['dialogs'][0]['text']
    adds=d['modifiers'][1]
    assert adds['max']==e['detail']['groups'][1]['source_maximum']==0
    assert e['detail']['groups'][1]['maximum'] is None and not e['detail']['rules_fully_verified']
    grilled=next(m for m in adds['modifiers']if m['name']=='Grilled Chicken')
    assert grilled['choiceListPrice']=='0' and grilled['options'][0]['price']=='6'
    child_group=d['subItems'][0]
    assert (child_group['min'],child_group['max'],child_group['pricingKind'])==(1,1,2)
    assert [Decimal(i['price'])*100 for i in child_group['items']]==[0,300,200]
    salad=child_group['items'][0]
    standalone=next(i for g in load('catalog.json')for i in(g['menuItems']or[])if i['id']==salad['id'])
    assert standalone['menuItemLocationId']==salad['menuItemLocationId']
    assert Decimal(standalone['price'])*100==500 and Decimal(salad['price'])*100==0
    for group,oracle in zip(salad['modifiers'],e['detail']['nested_native_groups'],strict=True):
        assert group['name']==oracle['name'] and (group['min'],group['max'])==(oracle['minimum'],oracle['maximum'])
        assert len(group['modifiers'])==oracle['choices']
        assert group['name']in native['item_views']['nested_salad']['dialogs'][0]['text']
    protein=salad['modifiers'][1]
    chicken=next(row for row in protein['modifiers']if row['name']=='Grilled Chicken')
    assert protein['isChoiceList'] is True and chicken['choiceListPrice']==chicken['options'][0]['price']=='6'
    # These two source amounts represent one $6 charge, not two additive $6 fees.
    assert native['preview_total']['base_cents']+native['preview_total']['nested_increment_cents']==native['preview_total']['displayed_total_cents']==2200
    assert (FIXTURES/native['preview_total']['screenshot']).read_bytes().startswith(b'\x89PNG\r\n\x1a\n')
    assert d['defaultModifiers'] and all(g['modifiers']==[]for g in d['defaultModifiers'])
    bread=load('bread-basket.json')
    assert bread['id']==e['optionless']['item_id'] and Decimal(bread['price'])*100==700
    assert bread['modifiers']==bread['subItems']==[]


def test_real_probe_summary_cannot_be_passed_off_as_a_bracketed_verified_capture():
    v=cases();observed=load('observed-fulfillment.json')
    assert observed['native_pickup_and_future_time_observed'] and not observed['before_after_request_brackets_recorded']
    with pytest.raises(c.SpotOnContractError,match='unverified_fulfillment'):
        c.verify_fulfillment(v['context'],observed,observed,**v['request_window'])
    assert check_fulfillment(v)==v['context']  # Explicitly labeled synthetic positive case.


@pytest.mark.parametrize('changes,code',[
    ({'order_mode':'delivery'},'unsupported_order_mode'),({'order_mode':'dinein'},'unsupported_order_mode'),
    ({'source_schema':'spoton-unknown'},'unsupported_source_schema'),({'schema_version':2},'unsupported_capture_schema'),
    ({'schema_version':True},'unsupported_capture_schema'),({'currency':'CAD'},'unsupported_currency')])
def test_rejects_unimplemented_modes_schemas_and_currency(changes,code):
    with pytest.raises(c.SpotOnContractError,match=code):c.require_supported(**changes)


@pytest.mark.parametrize('url',[
    'https://o.spoton.com/BL-CFED-9C78-6BFB','https://order.spoton.com/BL-CFED-9C78-6BFB/pickup',
    'https://order.spoton.com/gregorios-212/wyandotte-mi/BL-CFED-9C78-6BFB/pickup/?utm_source=google#menu',
    'https://ORDER.SPOTON.COM:443/BL-CFED-9C78-6BFB'])
def test_entry_urls_normalize_by_native_merchant_not_name(url):
    assert c.canonical_url(url)=='https://order.spoton.com/BL-CFED-9C78-6BFB'


@pytest.mark.parametrize('url',[
    None,'https://order.spoton.com/','http://order.spoton.com/BL-CFED-9C78-6BFB',
    'https://order.spoton.com.evil.invalid/BL-CFED-9C78-6BFB','https://user:secret@order.spoton.com/BL-CFED-9C78-6BFB',
    'https://order.spoton.com:9443/BL-CFED-9C78-6BFB','https://order.spoton.com/BL-CFED-9C78-6BFB/delivery',
    'https://order.spoton.com/api/merchants/BL-CFED-9C78-6BFB/menu-groups','https://order.spoton.com//BL-CFED-9C78-6BFB',
    ' https://order.spoton.com/BL-CFED-9C78-6BFB','https://o.spoton.com/other/path/BL-CFED-9C78-6BFB'])
def test_rejects_unsupported_entry_shapes(url):
    with pytest.raises(c.SpotOnContractError,match='unsupported_restaurant_url'):c.canonical_url(url)


@pytest.mark.parametrize('value',[None,True,1,1.2,'','space here','id/path','%20'])
def test_rejects_non_native_id_values(value):
    with pytest.raises(c.SpotOnContractError,match='invalid_id'):c.native_id(value)


def test_identity_mismatches_and_unproven_aliases_reject():
    i=load('expected.json')['identity'];other=deepcopy(i);other['location_id']='AnotherLocation'
    with pytest.raises(c.SpotOnContractError,match='identity_mismatch'):c.validate_identity(i,i['source_url'],expected_identity=other)
    with pytest.raises(c.SpotOnContractError,match='identity_mismatch'):c.validate_identity(i,'https://order.spoton.com/BL-0000-0000-0000')
    missing=deepcopy(i);missing.pop('business_alias')
    with pytest.raises(c.SpotOnContractError,match='identity_mismatch'):c.validate_identity(missing,'https://order.spoton.com/'+i['business_alias'])
    renamed=deepcopy(i);renamed['name']='New restaurant label'
    assert c.validate_identity(renamed,i['source_url'],expected_identity=i)==renamed


@pytest.mark.parametrize('field,value',[
    ('order_mode','delivery'),('source_schema','unknown'),('order_type_id',''),('timezone','Unknown/Zone'),
    ('capture_date','2026-1-1'),('order_at','2026-11-17T17:00:00'),('order_at','2026-11-17T22:00:00+00:00'),
    ('schedule',{'kind':'scheduled','requested_for':'2026-11-17T17:30:00-05:00'}),('menu_key','all_restaurant_menus')])
def test_invalid_contexts_reject(field,value):
    ctx=cases()['context'];ctx[field]=value
    with pytest.raises(c.SpotOnContractError):c.validate_context(ctx)


@pytest.mark.parametrize('field,value',[
    ('confirmed',False),('basis','url_only'),('fulfillment_blocked',True),('selected_mode','delivery'),
    ('merchant_id','BL-0000-0000-0000'),('location_id','Other'),('order_type_id','Other'),
    ('native_schedule_kind','asap'),('accepted_order_at','2026-11-17T17:15:00-05:00'),('observed_at','2026-11-16T11:00:00')])
def test_fulfillment_requires_every_native_api_binding(field,value):
    v=cases();v['after'][field]=value
    with pytest.raises(c.SpotOnContractError):check_fulfillment(v)


def test_request_brackets_and_expired_pickup_are_not_successful_fulfillment():
    v=cases();v['before']['observed_at']='2026-11-16T16:00:02+00:00'
    with pytest.raises(c.SpotOnContractError,match='fulfillment_context_changed'):check_fulfillment(v)
    v=cases();v['after']['observed_at']='2026-11-17T23:00:00+00:00'
    with pytest.raises(c.SpotOnContractError,match='fulfillment_context_changed'):check_fulfillment(v)


def test_asap_requires_native_asap_and_still_binds_effective_request_time():
    v=cases();v['context']['schedule']={'kind':'asap'}
    # Tomorrow's API asapOrderDateTime cannot override the native scheduled label.
    for key in ('before','after'):v[key]['context']=deepcopy(v['context'])
    with pytest.raises(c.SpotOnContractError,match='unverified_fulfillment'):check_fulfillment(v)
    v=cases();v['context'].update(schedule={'kind':'asap'},order_at='2026-11-16T11:30:00-05:00')
    for key in ('before','after'):
        v[key].update(context=deepcopy(v['context']),native_schedule_kind='asap',accepted_order_at=v['context']['order_at'])
    assert check_fulfillment(v)==v['context']  # Synthetic, no live ASAP claim.


def test_one_root_detail_task_is_stable_and_keeps_category_membership():
    v=cases();task=c.detail_task(v['item'],v['context'])
    assert task==v['detail_task'] and task['item_location_id']!=task['item_id']
    assert c.catalog_task(v['context'])==v['catalog_task']
    assert not any(k in task for k in ('run_id','profile','proxy'))
    item=deepcopy(v['item']);item['section_ids']+=['AnotherSection'];a=c.detail_task(item,v['context'])
    item['section_ids'].reverse();assert c.detail_task(item,v['context'])==a
    item['price_cents']+=1;assert c.detail_task(item,v['context'])['key']!=a['key']
    nested=deepcopy(v['item']);nested['is_sub_item']=True
    with pytest.raises(c.SpotOnContractError,match='invalid_root_item'):c.detail_task(nested,v['context'])
    changed=deepcopy(v['context']);changed['schedule']['requested_for']=changed['order_at']='2026-11-17T17:15:00-05:00'
    assert c.detail_task(v['item'],changed)['key']!=task['key']
    assert c.detail_task(v['item'],v['context'])['key']==task['key']  # Untracked quantity zero is not sold out.


@pytest.mark.parametrize('how',['price_bool','missing_stock','quantity_number','duplicate_category','nested_root'])
def test_invalid_or_incomplete_root_facts_cannot_define_detail_work(how):
    v=cases();item=v['item']
    if how=='price_bool':item['price_cents']=True
    elif how=='missing_stock':item['source_availability'].pop('in_stock')
    elif how=='quantity_number':item['source_availability']['quantity_on_hand']=0
    elif how=='duplicate_category':item['section_ids']*=2
    else:item['is_sub_item']=True
    with pytest.raises(c.SpotOnContractError):c.detail_task(item,v['context'])


def test_task_tampering_or_receipt_time_drift_rejects():
    v=cases();task=v['detail_task'];task['item_location_id']='different-native-id'
    with pytest.raises(c.SpotOnContractError,match='invalid_task'):
        c.validate_request(task,v['context'],v['detail_receipt']['request_url'])
    v=cases();receipt=v['detail_receipt'];receipt['request_finished_at']='2026-11-18T16:00:00+00:00'
    with pytest.raises(c.SpotOnContractError,match='invalid_capture_window'):
        c.validate_receipt_descriptor(receipt,v['detail_task'],v['context'])


@pytest.mark.parametrize('kind',['catalog','detail'])
def test_synthetic_receipts_bind_observed_requests_and_coverage(kind):
    v=cases();task=v[kind+'_task'];receipt=v[kind+'_receipt']
    assert c.validate_request(task,v['context'],receipt['request_url'])==receipt['request_url']
    assert c.validate_receipt_descriptor(receipt,task,v['context'])==receipt
    # Descriptor validation deliberately does not authenticate raw source semantics.
    assert v['fixture_kind']=='synthetic_contract_examples_not_live_receipts'


@pytest.mark.parametrize('change',['time','type','merchant','host','duplicate','item_id_for_location','omit_time','extra','include_false'])
def test_request_rejects_context_or_endpoint_drift(change):
    v=cases();task=v['detail_task'];url=v['detail_receipt']['request_url'];p=urlsplit(url);q=parse_qs(p.query)
    if change=='time':q['orderDateTime']=['2026-11-17T22:15:00Z']
    elif change=='type':q['orderTypeId']=['delivery-type']
    elif change=='merchant':p=p._replace(path=p.path.replace(v['context']['merchant_id'],'BL-0000-0000-0000'))
    elif change=='host':p=p._replace(netloc='o.spoton.com')
    elif change=='duplicate':q['orderTypeId']*=2
    elif change=='item_id_for_location':p=p._replace(path=p.path.replace(task['item_location_id'],task['item_id']))
    elif change=='omit_time':q.pop('orderDateTime')
    elif change=='extra':q['anything']=['true']
    else:
        task=v['catalog_task'];p=urlsplit(v['catalog_receipt']['request_url']);q=parse_qs(p.query);q['includeMenuItems']=['false']
    changed=urlunsplit(p._replace(query=urlencode(q,doseq=True)))
    with pytest.raises(c.SpotOnContractError,match='request_context_mismatch'):c.validate_request(task,v['context'],changed)


def test_equivalent_api_timestamp_offsets_are_not_different_pickup_times():
    v=cases();p=urlsplit(v['catalog_receipt']['request_url']);q=parse_qs(p.query);q['orderDateTime']=['2026-11-17T17:00:00-05:00']
    url=urlunsplit(p._replace(query=urlencode(q,doseq=True)))
    assert c.validate_request(v['catalog_task'],v['context'],url)==url


@pytest.mark.parametrize('field,value',[
    ('status',503),('status',True),('content_type',None),('content_type','text/html'),('method','POST'),
    ('task_key','wrong'),('context_key','wrong'),('response_url','https://example.invalid/')])
def test_rejected_receipts_cannot_be_successes(field,value):
    v=cases();r=v['detail_receipt'];r[field]=value
    with pytest.raises(c.SpotOnContractError):c.validate_receipt_descriptor(r,v['detail_task'],v['context'])


@pytest.mark.parametrize('flag',['tree_complete','pricing_validated','rules_validated'])
def test_incomplete_recursive_detail_or_semantics_cannot_complete(flag):
    v=cases();r=v['detail_receipt'];r['coverage'][flag]=False
    with pytest.raises(c.SpotOnContractError,match='incomplete_detail_coverage'):c.validate_receipt_descriptor(r,v['detail_task'],v['context'])


def test_wrong_root_empty_catalog_and_broken_category_coverage_reject():
    v=cases();r=v['detail_receipt'];r['coverage']['item_id']=load('expected.json')['detail']['sub_item_group']['children'][0]['item_id']
    with pytest.raises(c.SpotOnContractError,match='incomplete_detail_coverage'):c.validate_receipt_descriptor(r,v['detail_task'],v['context'])
    for how in ('empty','unvalidated','category'):
        v=cases();r=v['catalog_receipt']
        if how=='empty':r['coverage']['items']=[]
        elif how=='unvalidated':r['coverage']['inventory_complete']=False
        else:r['coverage']['items'][0]['section_ids']=['unreturned-category']
        with pytest.raises(c.SpotOnContractError):c.validate_receipt_descriptor(r,v['catalog_task'],v['context'])


def test_completion_distinguishes_batch_scope_restaurant_and_new_failure():
    batch=summary();assert batch['batch_complete'] and not batch['menu_complete'] and batch['successful_tasks']==1
    full=summary(selected=('a','b'),success=('a','b','foreign'))
    assert full['menu_complete'] and full['complete'] and not full['restaurant_complete'] and full['successful_tasks']==2
    failed=summary(selected=('a','b'),success=('a','b'),latest_attempt_valid=False)
    assert failed['successful_tasks']==2 and failed['pending_tasks']==0 and not failed['menu_complete'] and not failed['batch_complete']
    unverified=summary(success=('a','b'),context_verified=False)
    assert unverified['successful_tasks']==0 and unverified['pending_tasks']==2
    assert not summary(success=('a','b'),inventory_validated=False)['complete']
    assert not summary(inventory=(),selected=(),success=())['complete']
    absent=summary(inventory=('a',),selected=('gone',),success=('a',))
    assert absent['deferred_tasks']==1 and not absent['batch_complete'] and absent['menu_complete']


@pytest.mark.parametrize('how',['duplicate','bad_flag','bad_deferred'])
def test_invalid_completion_inputs_reject(how):
    with pytest.raises(c.SpotOnContractError):
        if how=='duplicate':summary(inventory=('a','a'))
        elif how=='bad_flag':summary(inventory_validated=1)
        else:summary(deferred=('not-selected',))
