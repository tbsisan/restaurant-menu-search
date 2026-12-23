"""Observed step-6 source formats and native comparisons; no browser/network."""
import copy
from decimal import Decimal
import json
from pathlib import Path
import re

from bs4 import BeautifulSoup
import pytest

from menu_capture_storage import read_artifact
from slice_contract import SliceContractError, canonical_url
from slice_data import parse_catalog, parse_options, rendered_snapshot, assignment
from slice_browser import validate_native_dialog, native_initial_selections, observation, context_from_state

FIX=Path(__file__).parent/'fixtures/slice-coverage-20261114'
IGGY='https://slicelife.com/restaurants/mi/woodhaven/48183/iggy-s-pizza-woodhaven/menu'


def load(name):return json.loads((FIX/name).read_text())
def html(name):return (FIX/name).read_text()


@pytest.fixture(scope='module')
def iggys():return parse_catalog(html('iggys-catalog.html'),IGGY)


def item(catalog,ident):return next(p for p in catalog['result'] if p['item_id']==ident)
def detail(catalog,ident,label):return parse_options(load(label),item(catalog,ident),catalog['restaurant']['shop_id'])


def test_observed_fixture_hashes_and_portable_documents():
    provenance=load('provenance.json')
    assert provenance['fulfillment_receipts'] is False
    assert len(provenance['fixtures']) >= 16
    for row in provenance['fixtures']:
        assert read_artifact({'path':row['file'],'sha256':row['sha256']},root=FIX)
    soup=BeautifulSoup(html('iggys-catalog.html'),'html.parser')
    assert not soup.select('script[src],iframe') and 'AUTH0_CONSUMER' not in str(soup)


def test_weekly_daypart_schedules_and_hidden_products_are_preserved(iggys):
    assert {k:iggys['inventory'][k] for k in ('products','variants','categories','hidden_categories','hidden_products')} == {
        'products':83,'variants':182,'categories':16,'hidden_categories':1,'hidden_products':1}
    special=next(s for s in iggys['sections'] if s['section']=='Sunday-Thursday Specials')
    assert [r['dayOfWeek'] for r in special['source_normalized_schedules']] == ['Sunday','Monday','Tuesday','Wednesday','Thursday']
    assert special['source_normalized_schedules']==[{k:v for k,v in r.items() if k!='id'} for r in special['availabilities']]
    slices=next(s for s in iggys['sections'] if s['section']=='Slices (Daily 11am-3pm)')
    assert all(r['startTime']=='00:15' and r['endTime']=='15:00' for r in slices['source_normalized_schedules'])
    assert iggys['inventory']['daypart_rules_present'] and not iggys['inventory']['restaurant_complete']
    assert iggys['hidden_sections'][0]['section']=='Non Display Products'


def test_optionless_server_omits_both_empty_tables_and_all_links(iggys):
    raw=load('iggys-ranch-options.json')
    assert set(raw['relationships'])=={'categories','products'} and all('addonIds' not in v for v in raw['productTypes'])
    d=detail(iggys,'1000835863','iggys-ranch-options.json')
    assert d['empty_options_encoding']=='omitted_tables_and_links' and d['option_capture_status']=='confirmed_optionless'
    assert d['variants'][0]['option_groups']==[]
    assert validate_native_dialog(html('iggys-ranch-native.html'),d)=={'variant_id':'1001279085','choices_checked':0}


@pytest.mark.parametrize('damage',['one_table','dangling_link','null_table'])
def test_partial_omission_is_not_optionless(iggys,damage):
    raw=load('iggys-ranch-options.json')
    if damage=='one_table':raw['relationships']['addons']=[]
    if damage=='dangling_link':raw['productTypes'][0]['addonIds']=[1234]
    if damage=='null_table':raw['relationships'].update(addons=None,selections=None)
    with pytest.raises(SliceContractError):parse_options(raw,item(iggys,'1000835863'),'45116')


def test_truncated_option_graph_cannot_pass_native_confirmation(iggys):
    raw=load('iggys-round-options.json')
    raw['relationships'].pop('addons');raw['relationships'].pop('selections')
    for v in raw['productTypes']:v.pop('addonIds')
    d=parse_options(raw,item(iggys,'1000835793'),'45116')
    with pytest.raises(SliceContractError,match='native_option_mismatch'):
        validate_native_dialog(html('iggys-round-native-small.html'),d)


def test_optional_limits_required_groups_and_observed_defaults(iggys):
    d=detail(iggys,'1000835827','iggys-sports-options.json')
    assert d['source_deals_exempt'] is True
    assert validate_native_dialog(html('iggys-sports-native.html'),d)=={'variant_id':'1001418900','choices_checked':33}
    groups=d['variants'][0]['option_groups']
    assert groups[0]['min_selections']==0 and groups[0]['max_selections']==1
    assert groups[2]['required'] and groups[2]['max_selections']==1
    assert groups[3]['min_selections']==0 and groups[3]['max_selections'] is None
    observed=native_initial_selections({'html':html('iggys-sports-native.html')},d)
    assert observed['scope']=='initially_opened_variant' and not observed['merchant_default_configuration_verified']
    assert all(g['state']=='observed' for g in observed['groups'])
    assert observed['groups'][2]['selected_option_ids']==['28769369']
    assert observed['groups'][0]['selected_option_ids']==[]


def test_required_does_not_imply_a_default_and_prices_depend_on_size(iggys):
    d=detail(iggys,'1000835793','iggys-round-options.json')
    assert validate_native_dialog(html('iggys-round-native-small.html'),d)=={'variant_id':'1001278938','choices_checked':24}
    assert validate_native_dialog(html('iggys-round-native-slarge.html'),d)=={'variant_id':'1001278937','choices_checked':24}
    small,large=d['variants'][0],d['variants'][-1]
    assert (small['price_cents'],large['price_cents'])==(700,1400)
    assert (small['option_groups'][0]['options'][1]['price_cents'],large['option_groups'][0]['options'][1]['price_cents'])==(75,225)
    observed=native_initial_selections({'html':html('iggys-round-native-small.html')},d)
    assert small['option_groups'][0]['required'] and observed['groups'][0]['selected_option_ids']==[]
    assert all(o['selected'] is None for g in small['option_groups'] for o in g['options'])


@pytest.mark.parametrize('label,coverage',[('placement','whole'),('left','left'),('right','right')])
def test_actual_placement_totals_agree_with_explicit_api_charges(iggys,label,coverage):
    d=detail(iggys,'1000835793','iggys-round-options.json');v=d['variants'][-1]
    pepperoni=v['option_groups'][1]['options'][0]
    assert next(p['price_cents'] for p in pepperoni['price_records'] if p['coverage']==coverage)==300
    soup=BeautifulSoup(html('iggys-round-pepperoni-'+label+'.html'),'html.parser')
    footer=next(b for b in soup.select('button') if 'Add to Order' in b.get_text())
    assert footer.get_text(' ',strip=True)=='Add to Order $17.00'
    assert v['price_cents']+300==1700


def test_observed_quantity_total_is_linear_for_this_configuration():
    soup=BeautifulSoup(html('iggys-round-quantity-two.html'),'html.parser')
    footer=next(b for b in soup.select('button') if 'Add to Order' in b.get_text())
    assert footer.get_text(' ',strip=True)=='Add to Order $34.00'
    assert soup.select_one('[data-name="productModal.quantity.increment"]') is not None


def test_scheduled_native_context_remains_explicitly_unverified_for_production():
    state=load('iggys-scheduled-committed-state.json')
    assert 'Sat, Nov 14, 11:30 AM' in state['committed_text'] and state['preferences_open'] is False
    with pytest.raises(SliceContractError,match='pickup_context_unverified'):
        observation(context_from_state(state),state)
    soup=BeautifulSoup(html('iggys-time-picker.html'),'html.parser')
    first=soup.select_one('select[data-name="pickupDeliveryModal.timeInfo.timePicker"] option')
    assert first['value']=='2026-11-14T16:30:00.000Z' and first.get_text()=='11:30 AM'


@pytest.mark.parametrize('query',['preview_v2','preview_v2=1','preview_v2=0','preview%5fv2=true'])
def test_preview_mode_is_not_silently_normalized_to_legacy(query):
    with pytest.raises(SliceContractError,match='unsupported_source_schema'):canonical_url(IGGY+'?'+query)


def test_preview_banner_rejects_even_when_url_flags_were_lost():
    with pytest.raises(SliceContractError,match='unsupported_source_schema'):parse_catalog(html('iggys-v2-catalog.html'),IGGY)
    with pytest.raises(SliceContractError,match='unsupported_source_schema'):rendered_snapshot(html('iggys-v2-catalog.html'),IGGY)
    preview=load('iggys-v2-preview-catalog.json')
    assert len(preview['relationships']['products'])==86  # Preserve preview evidence separately from live visible inventory.


@pytest.fixture(scope='module')
def dexters():
    return parse_catalog(html('dexters-catalog.html'),'https://slicelife.com/restaurants/mi/southgate/48195/dexters-grill/menu')


def test_additional_restaurant_category_descriptions_and_paid_optional_choices(dexters):
    assert dexters['inventory']['products']==31 and dexters['inventory']['variants']==64
    d=detail(dexters,'17274613','dexters-burger-options.json')
    assert d['source_category_descriptions']['26796864']==next(s['description'] for s in dexters['sections'] if s['section']=='Burger & Combo')
    assert validate_native_dialog(html('dexters-burger-native.html'),d)=={'variant_id':'20294686','choices_checked':9}
    assert validate_native_dialog(html('dexters-burger-native-combo.html'),d)=={'variant_id':'20294687','choices_checked':9}
    assert [v['price_cents'] for v in d['variants']]==[575,925]
    assert all(o['price_cents']==100 for o in d['variants'][1]['option_groups'][0]['options'])
    assert all(o['price_cents']==0 for o in d['variants'][1]['option_groups'][1]['options'])
    soup=BeautifulSoup(html('dexters-burger-cheese-selected.html'),'html.parser')
    total=next(b.get_text(' ',strip=True) for b in soup.select('button') if 'Add to Order' in b.get_text())
    assert total=='Add to Order $10.25'


def test_optionless_encoding_also_covers_ten_variant_drinks_at_another_shop(dexters):
    d=detail(dexters,'17274379','dexters-drinks-options.json')
    assert len(d['variants'])==10 and all(v['option_groups']==[] for v in d['variants'])
    assert d['empty_options_encoding']=='omitted_tables_and_links'
    assert validate_native_dialog(html('dexters-drinks-native.html'),d)=={'variant_id':'21414175','choices_checked':0}


def test_unknown_rules_are_still_rejected_in_observed_source_graphs(iggys):
    for field in ('childGroupIds','quantityPrices','conditionalGroups'):
        raw=load('iggys-round-options.json');raw['relationships']['addons'][0][field]=[]
        with pytest.raises(SliceContractError,match='unsupported_source_fields'):
            parse_options(raw,item(iggys,'1000835793'),'45116')


@pytest.fixture(scope='module')
def bubbies():
    return parse_catalog(html('bubbies-catalog.html'),'https://slicelife.com/restaurants/mi/romulus/48174/bubbies-pizza/menu')


def test_variant_changes_replace_whole_modifier_groups_not_only_prices(bubbies):
    assert bubbies['inventory']['products']==100 and bubbies['inventory']['variants']==258
    d=detail(bubbies,'1000588219','bubbies-salad-options.json')
    assert validate_native_dialog(html('bubbies-salad-native-half.html'),d)=={'variant_id':'1000878142','choices_checked':53}
    assert validate_native_dialog(html('bubbies-salad-native-family.html'),d)=={'variant_id':'1000878144','choices_checked':25}
    half,family=d['variants'][0],d['variants'][-1]
    assert [v['price_cents'] for v in d['variants']]==[800,1400,4000]
    assert 'Add Toppings' in [g['group'] for g in half['option_groups']]
    assert 'Add Toppings' not in [g['group'] for g in family['option_groups']]
    assert [g['group'] for g in family['option_groups']][:2]==['Choose First Dressing','Choose Second Dressing']
    assert half['option_groups'][1]['options'][0]['price_cents']==100
    assert family['option_groups'][2]['options'][0]['price_cents']==600


def test_observed_make_it_choice_does_not_add_a_conditional_group():
    before=BeautifulSoup(html('bubbies-salad-native-family.html'),'html.parser')
    after=BeautifulSoup(html('bubbies-salad-pasta-selected.html'),'html.parser')
    # This specific optional conversion was inspected; not a claim about all Slice choices.
    assert len(before.select('[role=radio],[role=checkbox]'))==len(after.select('[role=radio],[role=checkbox]'))==28
    pasta=next(n for n in after.select('[role=checkbox]') if n.get_text(' ',strip=True)=='Pasta Salad')
    assert pasta['aria-checked']=='true'


def test_another_pizza_shop_keeps_five_absolute_sizes_and_per_size_toppings(bubbies):
    d=detail(bubbies,'1000588028','bubbies-cheese-options.json')
    assert len(d['variants'])==5 and [v['price_cents'] for v in d['variants']]==[1000,1000,1200,1400,1400]
    assert validate_native_dialog(html('bubbies-cheese-native-small.html'),d)=={'variant_id':'1000877693','choices_checked':51}
    assert validate_native_dialog(html('bubbies-cheese-native-large.html'),d)=={'variant_id':'1000877696','choices_checked':51}
    small,large=d['variants'][0],d['variants'][3]
    assert (small['option_groups'][0]['options'][0]['price_cents'],large['option_groups'][0]['options'][0]['price_cents'])==(150,200)
    assert {p['coverage'] for p in large['option_groups'][0]['options'][0]['price_records']}=={'left','right','whole'}


def test_promotional_pricing_is_explicitly_unsupported_and_catalog_minimum_can_be_unavailable():
    source=html('cafe58-catalog.html')
    with pytest.raises(SliceContractError,match='unsupported_promotional_pricing'):
        parse_catalog(source,'https://slicelife.com/restaurants/ny/brooklyn/11220/cafe-58/menu')
    soup=BeautifulSoup(source,'html.parser');state=assignment(soup.select_one('#state'),'__SLICE_REDUX_STATE__')
    shop=next(iter(state['shop']['shops'].values()))['value'];assert shop['discountPercent']==10
    full=load('cafe58-live-catalog-api.json')
    soda=[v for v in full['relationships']['productTypes'] if v['productId']==16648510]
    assert next(v for v in soda if v['id']==20384176)=={'id':20384176,'name':'Can','unavailable':True,'price':200,'productId':16648510}
    assert load('cafe58-soda-options.json')['relationships']['products'][0]['price']==275
    # Both the original menu snapshot and native dialog already show the available price.
    card=soup.select_one('#productItem16648510').get_text(' ',strip=True)
    assert re.search(r'\$\s*2\.75',card) and '$2.48' in card


def test_observed_discount_rounding_is_per_line_not_per_unit():
    def footer(name):
        soup=BeautifulSoup(html(name),'html.parser')
        return next(b.get_text(' ',strip=True) for b in soup.select('button') if 'Add to Order' in b.get_text())
    assert footer('cafe58-soda-native-small.html')=='Add to Order Original price was $2.75 Discounted price is $2.48'
    assert footer('cafe58-soda-quantity-two.html')=='Add to Order Original price was $5.50 Discounted price is $4.95'
    assert Decimal('2.48')*2 != Decimal('4.95')


def test_category_serving_hours_repeated_in_item_detail_are_kept_and_validated(dexters):
    raw=load('dexters-burger-options.json')
    product,shop=item(dexters,'17274613'),dexters['restaurant']['shop_id']
    rules=[{'dayOfWeek':'Monday','startTime':'11:00','endTime':'16:00'}]
    raw['relationships']['categories'][0]['availabilities']=rules
    result=parse_options(raw,product,shop)
    assert result['source_category_availabilities']=={str(raw['relationships']['categories'][0]['id']):rules}
    rules[0]['startTime']='late'
    with pytest.raises(SliceContractError,match='unsupported_category_schedule'):
        parse_options(raw,product,shop)


def test_hidden_coupon_flow_is_preserved_as_an_unsupported_detail_format():
    raw=load('cafe58-special-options.json');p=raw['relationships']['products'][0]
    expected={'item_id':str(p['id']),'name':p['name'],'description':p['description'],'price_cents':p['price'],
        'section_ids':[str(p['categoryId'])], 'variants':[{'variant_id':str(v['id']),'name':v['name'],'price_cents':v['price']} for v in raw['productTypes']]}
    assert raw['relationships']['categories'][0]['hidden'] is True
    with pytest.raises(SliceContractError,match='unsupported_hidden_category_detail'):
        parse_options(raw,expected,'106758')
    soup=BeautifulSoup(html('cafe58-special-native.html'),'html.parser')
    assert next(b.get_text(' ',strip=True) for b in soup.select('button') if 'Add to Order' in b.get_text())=='Add to Order $35.00'
    assert soup.select_one('[data-name="productModal.quantity.increment"]') is None


def test_optionless_format_from_actual_verified_pickup_worker():
    product=load('bagelpoint-water-product.json')
    d=parse_options(load('bagelpoint-water-options.json'),product,'104547')
    assert d['empty_options_encoding']=='omitted_tables_and_links' and len(d['variants'])==4
    assert all(v['option_capture_status']=='confirmed_optionless' for v in d['variants'])
    assert validate_native_dialog(html('bagelpoint-water-native.html'),d)=={'variant_id':'18683872','choices_checked':0}
