from pathlib import Path
from copy import deepcopy
import json,pytest
from blizzfull_data import *
D=Path(__file__).with_name('fixtures')/'blizzfull';URL='https://sukhothai.blizzfull.com/'
def load(n):return json.loads((D/n).read_text())
def catalog():return parse_catalog(load('catalog.json'),URL,'869','1')
def item(pid='543638'):return next(i for i in catalog()['items'] if i['id']==pid)
def test_initial_document_and_ordinary_inventory():
    s=parse_document((D/'initial.html').read_text());c=parse_catalog(s,URL,'869','1');assert len(c['items'])==202 and len(c['categories'])==26
    assert len(c['popular_ids'])==12 and '543588' not in c['eligible_ids'] and item()['sizeable'] is False
    assert c['inactives']['543588']['type']=='nonexistent'
def test_native_prices_sizes_and_fooditem_identity():
    d=parse_detail(load('pad-thai.json'),item());assert d['supported'] and d['price_cents']==1795
    shrimp=next(c for c in d['fooditems'][0]['option_groups'][0]['choices'] if c['name']=='Shrimp');assert shrimp['price_delta_cents']==200
    t=parse_detail(load('crab-tray.json'),item('599066'));assert t['supported'] and [s['absolute_price_cents'] for s in t['sizes']]==[9500,16000] and t['fooditems'][0]['option_groups']==[]
    assert t['fooditems'][0]['id']!='599066'
@pytest.mark.parametrize('change',[lambda b:b['response'].update(success=False),lambda b:b['response'].update(resource='869/2/items/543638'),lambda b:b['response']['data'].update(id=1),lambda b:b['response']['data'].pop('fooditems'),lambda b:b['response']['data']['fooditems'][0].pop('options')])
def test_envelope_scope_and_missing_definitions_rejected(change):
    b=load('pad-thai.json');change(b)
    with pytest.raises(BlizzfullError):parse_detail(b,item())
def test_safe_literal_parser_rejects_execution_and_duplicate_fields():
    s=(D/'initial.html').read_text();assert parse_document(s)['restaurant']['id']=='869'
    with pytest.raises(BlizzfullError):parse_document(s.replace('restaurant: {','restaurant: call({',1))
    with pytest.raises(BlizzfullError):parse_document('<script>window.BLIZZFULL={menu:[],menu:[]}</script>')
def test_wrong_catalog_identity_duplicate_items_and_null_children():
    b=load('catalog.json');b['menu'][0]['children']=None;assert len(parse_catalog(b,URL)['items'])==202
    with pytest.raises(BlizzfullError):parse_catalog(b,URL,'999','1')
    c=next(c for c in b['menu'] if c.get('items'));c['items'].append(c['items'][0])
    with pytest.raises(BlizzfullError):parse_catalog(b,URL)
def test_unknown_group_rules_are_preserved_unsupported():
    b=load('pad-thai.json');g=b['response']['data']['fooditems'][0]['options'][0];g['extraProps']={'maxSelections':2};d=parse_detail(b,item());assert not d['supported'] and d['fooditems'][0]['option_groups'][0]['extra_props']=={'maxSelections':2}
    b=load('pad-thai.json');b['response']['data']['fooditems'][0]['options'][0]['type']='TYPE_UNOBSERVED';assert not parse_detail(b,item())['supported']
def test_cycle_and_unknown_suboption_not_silently_empty():
    b=load('pad-thai.json');g=b['response']['data']['fooditems'][0]['options'][0];g['items'][0]['subOptions']=[deepcopy(g)]
    with pytest.raises(BlizzfullError):parse_detail(b,item())
    b=load('pad-thai.json');b['response']['data']['fooditems'][0]['options'][0]['items'][0]['subOptions']={'mystery':[1]};d=parse_detail(b,item());assert not d['supported']
def test_popularity_changes_do_not_invalidate_inventory():
    a=load('catalog.json');b=deepcopy(a);b['popular']=list(reversed(b['popular']));assert parse_catalog(a,URL)['inventory_signature']==parse_catalog(b,URL)['inventory_signature']

def test_additional_catalog_formats_and_unavailable_native_items():
    joe=parse_catalog(load('joepeeps-catalog.json'),'https://joepeeps.com/menu-order/joepeeps/')
    assert len(joe['items'])==55 and len(joe['eligible_ids'])==55 and joe['inactives']=={}
    u=parse_catalog(load('ucrave-catalog.json'),'https://ucravecafeandgrill.com/menu-order/ucrave/')
    assert len(u['items'])==333 and len(u['eligible_ids'])==292
    cake=next(i for i in u['items'] if i['name']=='Coffee Cake');assert cake['flags']['inactive']=='86' and not cake['capture_eligible']
def test_observed_recursive_defaults_and_paid_child():
    c=parse_catalog(load('ucrave-catalog.json'),'https://ucravecafeandgrill.com/menu-order/ucrave/');i=next(i for i in c['items'] if i['id']=='33226')
    d=parse_detail(load('ucrave-platter.json'),i);assert d['supported'] and d['price_cents']==1870
    group=d['fooditems'][0]['option_groups'][0];assert group['choices'][0]['defaults']['default']==1
    child=group['choices'][0]['option_groups'][0];assert child['choices'][0]['price_delta_cents']==300 and child['linkage_id'] is None
    assert not child['required'] and child['max_selections'] is None
    assert next(g for g in d['fooditems'][0]['option_groups'] if g['name']=='Choice of Bread')['choices'][-1]['price_delta_cents']==200
def test_contextual_pizza_costs_preserved_without_inventing_flat_prices():
    c=parse_catalog(load('joepeeps-catalog.json'),'https://joepeeps.com/menu-order/joepeeps/');i=next(i for i in c['items'] if i['id']=='27569');d=parse_detail(load('joepeeps-pizza.json'),i)
    assert not d['supported'] and 'unsupported_contextual_option_price' in d['unsupported_reasons']
    g=d['fooditems'][0]['option_groups'][1];assert g['size_effects']['set']=={'2362':'1.99','2363':'2.2'}
    assert g['choices'][0]['price_delta_cents'] is None and g['choices'][0]['source_cost']['extra']=='200%'
    assert g['choices'][0]['option_groups'][0]['choices'][0]['defaults']['default']==1
    assert [x['absolute_price_cents'] for x in d['sizes']]==[2200,2300]
def test_unverified_direct_group_rules_cannot_become_complete():
    b=load('pad-thai.json');b['response']['data']['fooditems'][0]['options'][0]['maxSelectable']=2
    d=parse_detail(b,item());assert not d['supported'] and 'unverified_direct_selection_rules' in d['unsupported_reasons']

def test_status_map_conflicts_are_source_failures():
    b=load('catalog.json');b['inactives']['543588']['type']='86'
    with pytest.raises(BlizzfullError,match='status_map_conflict'):parse_catalog(b,URL)
    b=load('catalog.json');b['inactives']['999999999']={'type':'86','ends':2000000000}
    assert 'unresolved_status_map_reference:999999999' in parse_catalog(b,URL)['warnings']
    b=load('catalog.json');b['inactives']['543588']['type']='unknown'
    with pytest.raises(BlizzfullError,match='unsupported_status_map'):parse_catalog(b,URL)

@pytest.mark.parametrize('value',[None,42,[]])
def test_malformed_graph_nodes_are_explicit_source_rejections(value):
    b=load('pad-thai.json');b['response']['data']['fooditems'][0]['options'][0]['items'][0]=value
    with pytest.raises(BlizzfullError,match='invalid_option_choice'):parse_detail(b,item())
