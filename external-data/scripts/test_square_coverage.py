"""Saved live menus/native controls, with separate synthetic rejection cases."""
from datetime import datetime
import gzip,hashlib,json
from pathlib import Path

import pytest

from square_data import parse_categories,parse_products,parse_item_availability,assemble_catalog,parse_location_settings,SquareDataError
from square_browser import SquareBrowser,SquareBrowserError
from square_harvest_targets import SquareTarget,batch_path
from square_test_support import Client
from scrape_square_menu import parser,scrape

ROOT=Path(__file__).parent/'fixtures/square-coverage-v1'
MANIFEST=json.loads((ROOT/'manifest.json').read_text())


def body(ref):
    raw=gzip.decompress((ROOT/ref['path']).read_bytes());assert hashlib.sha256(raw).hexdigest()==ref['sha256'];return json.loads(raw)


def native(key):return body(MANIFEST['native'][key])


def catalog(key,revision=2):
    case=MANIFEST['cases'][key];categories=None;pages=[];batches=[]
    for request in case['requests']:
        task=request['task'];source=body(request['body'])
        if task['kind']=='categories':categories=parse_categories(source,case['context'],effective_ready_at=case['effective_ready_at'])
        elif task['kind']=='catalog_page':pages.append(parse_products(source,case['identity'],categories,parser_revision=revision))
        else:batches.append(parse_item_availability(source,case['context'],effective_ready_at=case['effective_ready_at'],product_ids=task['product_ids']))
    return assemble_catalog(pages,case['identity'],categories,availability_batches=batches,location_settings=case['location'])


def product(value,name):return next(row for row in value['result'] if row['name']==name)


@pytest.mark.parametrize('key,count,variants,pages',[('kgs',71,116,2),('tony',83,133,3),('wharf-morning',111,158,3),('wharf-noon',111,158,3),('castro',108,175,3)])
def test_actual_paginated_source_coverage_and_context_classification(key,count,variants,pages):
    value=catalog(key);case=MANIFEST['cases'][key]
    assert value['inventory']['products']==count and value['inventory']['variants']==variants
    assert value['inventory']['captured_pages']==list(range(1,pages+1)) and value['inventory']['source_pagination_complete']
    assert value['inventory']['availability_complete'] and not value['complete'] and not value['order_mode_verified']
    assert case['evidence_class']=='requested_time'
    assert datetime.fromisoformat(case['context']['schedule']['requested_for'])>datetime.fromisoformat(case['observed_at'].replace('Z','+00:00'))


def test_kg_variant_additive_prices_and_line_item_quantity_match_native():
    row=product(catalog('kgs'),'Egusi');selected=native('kgs/egusi-customized')
    variant=next(s for s in row['variants'] if s['variant_id']==selected['selects'][0]['value'])
    choices={c['platform_choice_id']:c for g in row['option_groups'] for c in g['choices']}
    total=variant['price_cents']+sum(choices[i['value']]['price_cents'] for i in selected['inputs'] if i['checked'])+choices[selected['selects'][1]['value']]['price_cents']
    assert total==3045 and selected['text'].endswith('$30.45')
    assert native('kgs/egusi-quantity-two')['text'].endswith('$60.90')
    assert not any(c['selected_by_default'] for c in choices.values())


def test_shared_group_id_retains_product_specific_limits_and_native_caps():
    value=catalog('kgs');a=next(g for g in product(value,'Egusi')['option_groups'] if g['name']=='Extras')
    b=next(g for g in product(value,'Jerk Chicken')['option_groups'] if g['name']=='Extras')
    assert a['platform_group_id']==b['platform_group_id'] and a['group_key']!=b['group_key']
    assert a['max_choices'] is None and b['max_choices']==1
    assert sum(i['checked'] for i in native('kgs/egusi-customized')['inputs'])==2
    states={i['value']:i for i in native('kgs/jerk-one-extra')['inputs']}
    assert all(states[c['platform_choice_id']]['disabled'] for c in b['choices'] if not states[c['platform_choice_id']]['checked'])


def test_sold_out_sku_and_modifier_remain_distinct_from_untracked_zero_inventory():
    value=catalog('kgs');rice=product(value,'Veg Fried Rice');assert rice['variants'][0]['source_availability']['sold_out']
    assert 'Out of stock' in native('kgs/veg-rice-soldout')['text']
    egusi=product(value,'Egusi');assert not egusi['variants'][0]['source_availability']['sold_out']
    assert egusi['variants'][0]['source_availability']['inventory']==0
    options={o['value']:o for select in native('kgs/egusi-default-ready')['selects'] for o in select['options'] if o['value']}
    side=next(g for g in egusi['option_groups'] if g['name']=='Sides')
    for choice in side['choices']:assert options[choice['platform_choice_id']]['disabled']==choice['sold_out']


def test_quantity_group_counts_units_instead_of_distinct_choices():
    row=product(catalog('tony'),'Subs by the Box');group=row['option_groups'][0]
    assert group['quantity_rules']=={'model':'option_quantities','minimum_total':1,'maximum_total':4,'maximum_per_option':4,'pricing':'zero_charge_choices'}
    same=native('tony/subs-box-four-same');split=native('tony/subs-box-three-plus-one')
    assert [int(q['value']) for q in same['quantities'] if q['label']]==[4]
    assert [int(q['value']) for q in split['quantities'] if q['label']]==[3,1]
    assert sum(i['checked'] for i in same['inputs'] if i['type']=='checkbox')==1
    assert sum(i['checked'] for i in split['inputs'] if i['type']=='checkbox')==2
    assert all(i['disabled'] for i in split['inputs'] if i['label'] in ('Stackhouse','Hammy'))
    assert same['text'].endswith('$78.00') and split['text'].endswith('$78.00')
    assert row['source_preparation']=={'minimum_minutes':1440,'duration_iso8601':'P1D','advanced_notice_duration':''}
    assert '1 business day' in same['text']


def test_pizza_paid_options_and_equal_price_variants_match_native():
    value=catalog('tony');pizza=product(value,'16-inch Whole Pizza');v=native('tony/pizza-two-toppings')
    choices={c['platform_choice_id']:c for g in pizza['option_groups'] for c in g['choices']}
    assert pizza['price_cents']+sum(choices[i['value']]['price_cents'] for i in v['inputs'] if i['checked'])==2385
    assert v['text'].endswith('$23.85')
    cannoli=product(value,'Cannoli');options=native('tony/cannoli-default')['selects'][0]['options']
    assert {o['value'] for o in options if o['value']}=={s['variant_id'] for s in cannoli['variants']}
    assert {s['price_cents'] for s in cannoli['variants']}=={295}


def test_cafe_default_and_two_choice_limit_match_native():
    value=catalog('wharf-morning');breakfast=product(value,'Breakfast');state=native('casa-wharf/breakfast-default-ready')
    defaults={c['platform_choice_id'] for g in breakfast['option_groups'] for c in g['choices'] if c['selected_by_default']}
    assert defaults=={i['value'] for i in state['inputs'] if i['checked']}
    pasteis=product(value,'Pasteis');side=next(g for g in pasteis['option_groups'] if g['name']=='Side')
    assert (side['min_choices'],side['max_choices'])==(1,2)
    assert next(i for i in native('casa-wharf/pasteis-two-sides')['inputs'] if i['label']=='No side')['disabled']
    assert native('casa-wharf/pasteis-paid-extra')['text'].endswith('$27.85')


def test_source_ambiguities_are_preserved_without_claiming_complete_options():
    value=catalog('wharf-morning');fruit=product(value,'Fruit Bowl');pasteis=product(value,'Pasteis')
    assert not fruit['options_captured'] and len(fruit['unresolved_variant_option_refs'])==2
    assert not pasteis['options_captured'] and len(pasteis['variant_selection_ambiguities'])==6
    assert all(len(a['variant_ids'])==3 and len(a['prices_cents'])==2 for a in pasteis['variant_selection_ambiguities'])
    assert len(fruit['variants'])==4 and len(pasteis['variants'])==18
    assert native('casa-wharf/fruit-bowl-12oz')['text'].endswith('$10.15')
    assert native('casa-wharf/fruit-bowl-16oz')['text'].endswith('$13.50')
    # Historical receipts without a parser revision retain their old projection.
    assert product(catalog('wharf-morning',revision=1),'Pasteis')['options_captured']
    assert 'source_preparation' not in product(catalog('wharf-morning',revision=1),'Pour Over Coffee')


def test_locations_keep_their_own_inventory_prices_and_work_keys(tmp_path):
    wharf=catalog('wharf-morning');castro=catalog('castro')
    assert wharf['restaurant']['source_url']==castro['restaurant']['source_url'] and wharf['restaurant']['location_id']!=castro['restaurant']['location_id']
    assert product(wharf,'Pineapple and Mint')['price_cents']==1025
    assert product(castro,'Pineapple and Mint')['price_cents']==965
    assert '$9.65' in native('casa-castro/pineapple-mint-default')['text']
    targets=[SquareTarget(v['restaurant']['name'],'San Francisco',v['source_url'],v['restaurant']['location_id']) for v in (wharf,castro)]
    assert batch_path(tmp_path,targets[0])!=batch_path(tmp_path,targets[1])


def test_requested_dayparts_are_not_recorded_as_actual_time_transitions():
    a=catalog('wharf-morning');b=catalog('wharf-noon');item='Escondidinho de Camarão (Shrimp)'
    assert {r['item_id'] for r in a['result']}=={r['item_id'] for r in b['result']}
    assert product(a,item)['price_cents']==product(b,item)['price_cents']==2815
    assert product(a,item)['contextual_availability']['available'] is False
    assert product(b,item)['contextual_availability']['available'] is True
    morning=native('casa-wharf/morning-menu-state');noon=native('casa-wharf/noon-menu-ready-state')
    assert morning['header'][1]=='Today at 8:20 AM' and noon['header'][1]=='Today at 12:05 PM'
    assert 'Available later' in native('casa-wharf/shrimp-am-card')['text']
    assert 'Available later' not in native('casa-wharf/shrimp-noon-card')['text']
    assert MANIFEST['cases']['wharf-morning']['evidence_class']==MANIFEST['cases']['wharf-noon']['evidence_class']=='requested_time'


@pytest.mark.parametrize('mutation',['paid','unbounded','per_choice_override','conversational','nested'])
def test_unobserved_quantity_formats_still_reject(mutation):
    case=MANIFEST['cases']['tony'];req=next(r for r in case['requests'] if r['task']['kind']=='catalog_page' and any(p['name']=='Subs by the Box' for p in body(r['body'])['data']))
    source=body(req['body']);row=next(r for r in source['data'] if r['name']=='Subs by the Box');group=row['modifiers']['data'][0]
    if mutation=='paid':group['choices'][0]['price']=.25
    elif mutation=='unbounded':group['max_selected']=0
    elif mutation=='per_choice_override':group['max_quantity']=2
    elif mutation=='conversational':group['is_conversational']=True
    else:group['children']=[]
    cats=next(r for r in case['requests'] if r['task']['kind']=='categories');categories=parse_categories(body(cats['body']),case['context'],effective_ready_at=case['effective_ready_at'])
    with pytest.raises(SquareDataError):parse_products(source,case['identity'],categories)


def test_text_note_and_flat_conversational_modifiers_supported_in_revision_3():
    from copy import deepcopy
    case=MANIFEST['cases']['kgs']
    cats=parse_categories(body(next(r for r in case['requests'] if r['task']['kind']=='categories')['body']),
                          case['context'],effective_ready_at=case['effective_ready_at'])
    req=next(r for r in case['requests'] if r['task']['kind']=='catalog_page' and any(p['modifiers']['data'] for p in body(r['body'])['data']))
    source=body(req['body'])
    row=next(p for p in source['data'] if p['modifiers']['data'])
    choice_group=row['modifiers']['data'][0]
    choice_group['is_conversational']=True
    text_group=deepcopy(choice_group)
    text_group.update(id='NOTEGROUP1',square_id='NOTEGROUP1',site_product_modifier_id='NOTEGROUP1',
                      site_modifier_set_id='NOTEGROUP1',modifier_set_id='NOTEGROUP1',
                      name='Note:',type='text',choices=[],min_selected=0,max_selected=150,is_conversational=False)
    row['modifiers']['data'].append(text_group)
    with pytest.raises(SquareDataError):
        parse_products(source,case['identity'],cats,parser_revision=2)
    parsed=parse_products(source,case['identity'],cats,parser_revision=3)
    item=next(p for p in parsed['result'] if p['item_id']==row['id'])
    conv=next(g for g in item['option_groups'] if g['platform_group_id']==choice_group['id'])
    assert conv['source_conversational'] is True and conv['choices']
    note=next(g for g in item['option_groups'] if g['platform_group_id']=='NOTEGROUP1')
    assert note['type']=='text' and note['max_length']==150 and note['choices']==[] and not note['required']
    # Text modifier with unexpected choices or conversational flag still rejects.
    bad=deepcopy(source)
    bad_row=next(p for p in bad['data'] if p['id']==row['id'])
    bad_row['modifiers']['data'][-1]['choices']=[deepcopy(choice_group['choices'][0])]
    with pytest.raises(SquareDataError):
        parse_products(bad,case['identity'],cats,parser_revision=3)


def test_absent_business_hours_are_not_invented_as_closed():
    case=MANIFEST['unsupported']['los-dos'];location=parse_location_settings(body(case['locations']),case['identity'])
    assert location['declared_hours']['business'] is None and location['declared_hours']['pickup']['MON']
    assert case['evidence_class']=='unverified_timing' and case['reason']=='unsupported_unqualified_pickup_context'


@pytest.mark.parametrize('prep_time',[0,15])
def test_unqualified_immediate_pickup_has_an_explicit_unsupported_failure(tmp_path,prep_time):
    class ZeroLead(Client):
        def state(self):
            state=super().state()
            if not self.modal:
                state['header']=state['header'][:1];state['api_urls']=[self.base+'/store-locations/LJKY3TFS7ZK9G/categories?product_counts_fulfillments[]=pickup']
            return state
        def evaluate(self,tab,expression,timeout=90):
            value=super().evaluate(tab,expression,timeout)
            if isinstance(value,dict) and '/store-locations?' in value.get('requested_url',''):
                source=json.loads(value['body']);source['data'][0].update(schedule_pickup_enabled=False,order_prep_time=prep_time);value['body']=json.dumps(source)
            return value
    class ExpiredPoll(SquareBrowser):
        def wait(self,predicate,code):
            if code=='pickup_header_not_ready':raise SquareBrowserError(code)
            return super().wait(predicate,code)
    args=parser().parse_args(['https://motzs-burgers-southgate.square.site/',str(tmp_path/'menu.json'),'--proxy-kind','static','--request-delay','0','0'])
    with pytest.raises(SquareBrowserError,match='unsupported_unqualified_pickup_context'):scrape(args,ZeroLead(),browser_class=ExpiredPoll)
    report=json.loads((tmp_path/'pickup/menu.json.attempts.json').read_text())
    assert report['diagnostic']['kind']=='unsupported_menu_structure' and not (tmp_path/'pickup/menu.json').exists()
