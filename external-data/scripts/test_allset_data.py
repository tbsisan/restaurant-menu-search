from copy import deepcopy
from pathlib import Path
import json,pytest
from allset_contract import *
from allset_data import *
D=Path(__file__).with_name('fixtures')/'allset'
def load(n):return json.loads((D/n).read_text())['data']
def catalog():return parse_catalog(load('menus.json'),'11809','59697105')
def item():return next(i for i in catalog()['items'] if i['id']=='59697108')

def test_native_catalog_and_detail_fixtures():
    c=catalog();assert len(c['items'])==175;assert len(c['categories'])==17
    assert len(parse_catalog(load('menus.json'),'11809','59696490')['items'])==139
    d=parse_detail(load('milanesa.json'),item());assert d['supported'];g=d['option_groups'][0]
    assert g['name']=='Style Choice' and len(g['choices'])==2
    assert {r['type'] for r in g['validators']}=={'MinMaxSelection','MinMaxChoiceQuantity'}
    assert all(x['price_delta_cents']==0 for x in g['choices'])
    soda=next(i for i in c['items'] if i['id']=='59697901');assert len(parse_detail(load('soda.json'),soda)['option_groups'][0]['choices'])==6

def test_optionless_is_confirmed_not_missing():
    b=load('optionless.json');p=product(b['products']['data'][0]);p['category_ids']=[]
    assert parse_detail(b,p)['option_groups']==[]
    del b['products']['data'][0]['modifierSets']
    with pytest.raises(AllsetError):parse_detail(b,p)

@pytest.mark.parametrize('change',[lambda b:b['menus'].update(total=3),lambda b:b['menus']['data'].append(b['menus']['data'][0]),lambda b:b['menus']['data'][1]['categories'][0]['products'][0].update(price=1.5),lambda b:b.update(errors=[{'message':'partial'}])])
def test_catalog_rejects_invalid_and_partial(change):
    b=load('menus.json');change(b)
    with pytest.raises(AllsetError):parse_catalog(b,'11809','59697105')

@pytest.mark.parametrize('change',[lambda r:r.update(id=1),lambda r:r.update(price=2000),lambda r:r['modifierSets'][0]['modifiers'][0].pop('nestedSets')])
def test_detail_identity_drift_and_missing_rejected(change):
    b=load('milanesa.json');change(b['products']['data'][0])
    with pytest.raises(AllsetError):parse_detail(b,item())

def test_unknown_rules_and_quantity_do_not_claim_success():
    b=load('milanesa.json');g=b['products']['data'][0]['modifierSets'][0];g['validators'][0]['type']='OtherRule'
    d=parse_detail(b,item());assert not d['supported']
    b=load('milanesa.json');b['products']['data'][0]['modifierSets'][0]['validators'][0]['max']=3
    assert not parse_detail(b,item())['supported']

def test_depth_boundary_not_silent_terminal_and_cycles():
    b=load('milanesa.json');r=b['products']['data'][0];g=r['modifierSets'][0];template=deepcopy(g);cur=g
    for depth in range(2,8):
        n=deepcopy(template);n['id']=90000000+depth;cur['modifiers'][0]['nestedSets']=[n];cur=n
    cur['modifiers'][0].pop('nestedSets')
    assert 'depth_bound_unverified' in parse_detail(b,item())['unsupported_reasons']
    b=load('milanesa.json');g=b['products']['data'][0]['modifierSets'][0];g['modifiers'][0]['nestedSets']=[deepcopy(g)]
    with pytest.raises(AllsetError):parse_detail(b,item())

def test_http200_graphql_errors_and_wrong_request_scope():
    from test_allset_contract import URL
    p={'url':ENDPOINT,'requested_url':ENDPOINT,'operation':'GetProductById','method':'POST','variables':{'productId':'59697108'},'status':200,'content_type':'application/json','started_at':now(),'finished_at':now(),'body':json.dumps({'data':load('milanesa.json'),'errors':[{'message':'partial'}]})}
    with pytest.raises(AllsetError,match='source_graphql_error'):response_body(p,'GetProductById','59697108')
    p['body']=json.dumps({'data':load('milanesa.json')});p['variables']={'productId':'1'}
    with pytest.raises(AllsetError,match='scope'):response_body(p,'GetProductById','59697108')

def test_second_restaurant_paid_size_and_multiple_optional_groups():
    cat=parse_catalog(load('salad-menus.json'),'10647','57178265');assert len(cat['items'])==36
    soup=next(i for i in cat['items'] if i['id']=='57178267');d=parse_detail(load('soup-response.json'),soup);assert d['supported']
    assert d['price_cents']+next(c['price_delta_cents'] for c in d['option_groups'][0]['choices'] if c['name']=='Bowl')==815
    wrap=next(i for i in cat['items'] if i['id']=='57178612');d=parse_detail(load('wrap-response.json'),wrap);assert d['supported'] and len(d['option_groups'])==4
    assert d['price_cents']+next(c['price_delta_cents'] for g in d['option_groups'] for c in g['choices'] if c['name']=='Avocado')==1469
    assert 'Add to order\n$8.15' in json.loads((D/'soup-bowl-after.json').read_text())['text_tail']
    assert 'Add to order\n$14.69' in json.loads((D/'wrap-avocado-after.json').read_text())['text_tail']

def test_declared_item_schedules_fit_shared_scalar_history_without_losing_source():
    from menu_observation_history import normalize_inventory
    cat=catalog();p=cat['items'][0];p['declared_schedule']=deepcopy(cat['menu']['declared_schedule']);original=deepcopy(p['declared_schedule'])
    inv=normalize_inventory(observation_items(cat),{c['id']:c['name'] for c in cat['categories']})
    assert inv['items'][p['id']]['fields']['declared_schedule_hash']==digest(original)
    assert p['declared_schedule']==original

def test_wrong_menu_scope_is_not_an_empty_success():
    with pytest.raises(AllsetError,match='requested_menu_missing'):parse_catalog(load('menus.json'),'11809','999')
