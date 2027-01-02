"""Saved real catalogs plus adversarial structured-data and price fixtures."""
import copy
import json
from pathlib import Path

from bs4 import BeautifulSoup
import pytest

from clover_catalog import (CatalogError, CatalogNotReady, UnsupportedCatalogError, decode_records, money,
                           prepare_capture, scripts_from_html)
from parse_clover_menu import parse_structured_capture

ROOT = Path(__file__).resolve().parents[2]
SOURCE = 'https://fixture.cloveronline.com/menu/all'


def tiny_snapshot(*, catalog_change=None, merchant_change=None):
    menu = {'items':[{'id':'item1','name':'Soup','description':'Original description',
        'price':0,'priceType':'FIXED','itemType':'REGULAR','available':True,
        'itemUrl':'fixture.cloveronline.com/menu/soup-item1','categoryIds':['main'],
        'modifierGroupIds':['size'],'options':[]}],
        'categories':{'main':{'id':'main','name':'Main','sortOrder':0,'items':['item1'],'itemSortOrder':None}},
        'modifierGroups':{'size':{'id':'size','name':'Size','minRequired':1,'maxAllowed':1,'modifiers':[]}},
        'modifiers':[{'id':'cup','name':'Cup','price':449,'groupId':'size','sortOrder':0,'available':True},
                     {'id':'bowl','name':'Bowl','price':549,'groupId':'size','sortOrder':1,'available':True}]}
    merchant={'id':'merchant1','slug':'fixture','name':'Fixture','defaultCurrency':'USD'}
    if catalog_change:catalog_change(menu)
    if merchant_change:merchant_change(merchant)
    payload = 'af:'+json.dumps({'menu':menu,'merchant':merchant,'merchantId':merchant['id']},ensure_ascii=False)+'\n'
    return {'url':SOURCE,'flight_scripts':['self.__next_f.push('+json.dumps([1,payload])+');'],
        'cards':[{'href':'/menu/soup-item1','name':'Soup','price':money(menu['items'][0]['price'])}]
                if menu['items'] else []}


def test_item_links_may_carry_the_active_menu():
    snapshot=tiny_snapshot()
    snapshot['cards'][0]['href']+='?menu=lunch'
    assert prepare_capture(snapshot,SOURCE)['coverage']['unique_items']==1


def saved_snapshot(site):
    folder=ROOT/'artifacts/clover-structured-investigation-20261110'/site
    if not folder.parent.exists():
        pytest.skip('Local Clover catalog snapshots are unavailable')
    html=(folder/'initial.html').read_text()
    soup=BeautifulSoup(html,'html.parser')
    cards=[]
    for card in soup.select('[data-testid="single-product"]'):
        price=card.select_one('[data-testid="product-price"]')
        cards.append({'href':card.find_parent('a')['href'],
                      'name':card.select_one('[data-testid="item-name"]').get_text(strip=True),
                      'price':price.get_text(strip=True) if price else None})
    return {'url':json.loads((folder/'initial-state.json').read_text())['url'],
            'flight_scripts':scripts_from_html(html),'cards':cards}


@pytest.fixture(scope='module',params=['alex','el-nacimiento'])
def real_snapshot(request):return request.param,saved_snapshot(request.param)


def test_real_catalog_inventory_prices_categories_and_options(real_snapshot):
    site,snapshot=real_snapshot
    capture=prepare_capture(snapshot,snapshot['url'])
    expected=(119,119,38,106) if site=='alex' else (332,334,77,466)
    c=capture['coverage']
    assert (c['unique_items'],c['card_occurrences'],c['groups'],c['choices'])==expected
    assert all('option_groups' in item for item in capture['items'])
    assert capture['inventory_complete'] and capture['fulfillment']=={'mode':'unknown','verified':False}
    assert capture['catalog_sha256'] and capture['merchant']['defaultCurrency']=='USD'
    parsed=parse_structured_capture(capture)
    assert sum(len(s['items']) for s in parsed['menu_sections'])==expected[1]
    assert all('options' in item for s in parsed['menu_sections'] for item in s['items'])


def test_all_17_previously_verified_dialog_choices_survive_new_extractor_and_parser():
    folder=ROOT/'artifacts/clover-structured-investigation-20261110'
    if not folder.exists():
        pytest.skip('Local Clover catalog snapshots are unavailable')
    evidence=json.loads((folder/'verification.json').read_text())
    checked=0
    for site in evidence['sites']:
        snapshot=saved_snapshot(site['site'])
        parsed=parse_structured_capture(prepare_capture(snapshot,snapshot['url']))
        items={i['item_id']:i for s in parsed['menu_sections'] for i in s['items']}
        for sample in site['samples']:
            groups={g['group_id']:g for g in items[sample['item_id']]['options']}
            for gid,choices in sample['choices'].items():
                assert groups[gid]['min_selections']==groups[gid]['max_selections']==1
                found={o['option_id']:o for o in groups[gid]['options']}
                for choice in choices:
                    assert found[choice['id']]['price_cents']==choice['structured_price_cents']
                    checked+=1
    assert checked==17


def test_sold_out_prices_and_repeated_category_memberships_are_preserved():
    snap=saved_snapshot('el-nacimiento');capture=prepare_capture(snap,snap['url'])
    unavailable={i['name']:i for i in capture['items'] if not i['available']}
    assert unavailable['Tortitas De Camaron']['price_cents']==1875
    assert unavailable['Capirotada Small']['price_cents']==499
    flan=[i for i in capture['items'] if i['item_id']=='0Z0Y5AFF0AYH8']
    assert len(flan)==2 and flan[0]['section_id']!=flan[1]['section_id']


@pytest.mark.parametrize('price', ['$5.99Sold Out', '$5.99 Sold Out'])
def test_image_card_sold_out_badge_preserves_price_and_availability(price):
    snap=tiny_snapshot(catalog_change=lambda m:m['items'][0].update(price=599,available=False))
    snap['cards'][0]['price']=price
    item=prepare_capture(snap,SOURCE)['items'][0]
    assert item['price_cents']==599 and item['available'] is False


@pytest.mark.parametrize('price,available', [
    ('$5.99Sold Out', True), ('$6.99Sold Out', False), ('Sold Out', False),
    ('$5.99Sold Out extra', False),
])
def test_sold_out_badge_cannot_hide_price_or_availability_conflicts(price,available):
    snap=tiny_snapshot(catalog_change=lambda m:m['items'][0].update(price=599,available=available))
    snap['cards'][0]['price']=price
    with pytest.raises(CatalogNotReady,match='price differs'):
        prepare_capture(snap,SOURCE)


def test_price_floor_adds_two_equal_required_choices_and_keeps_base_and_description():
    def change(m):
        m['items'][0]['price']=100
        m['modifierGroups']['size'].update(minRequired=2,maxAllowed=2)
        for option in m['modifiers']:option['price']=300
    snap=tiny_snapshot(catalog_change=change)
    item=parse_structured_capture(prepare_capture(snap,SOURCE))['menu_sections'][0]['items'][0]
    assert item['base_price']=='$1.00' and item['price']=='$7.00'
    assert item['minimum_price_cents']==700 and item['ingredients_or_description']=='Original description'
    assert item['price_basis']=='minimum_required_configuration'


def test_optional_choices_do_not_raise_price_floor_and_unavailable_choices_are_ignored():
    def change(m):m['modifierGroups']['size']['minRequired']=0
    snap=tiny_snapshot(catalog_change=change)
    item=parse_structured_capture(prepare_capture(snap,SOURCE))['menu_sections'][0]['items'][0]
    assert item['minimum_price_cents']==0 and item['options'][0]['min_selections']==0
    def unavailable(m):m['modifiers'][0]['available']=False
    snap=tiny_snapshot(catalog_change=unavailable)
    item=parse_structured_capture(prepare_capture(snap,SOURCE))['menu_sections'][0]['items'][0]
    assert item['minimum_price_cents']==549
    assert item['options'][0]['options'][0]['available'] is False


def test_negative_price_or_impossible_required_selection_is_not_guessed():
    for change in (lambda m:m['modifiers'][0].update(price=-100),
                   lambda m:m['modifierGroups']['size'].update(minRequired=3,maxAllowed=3)):
        snap=tiny_snapshot(catalog_change=change)
        item=parse_structured_capture(prepare_capture(snap,SOURCE))['menu_sections'][0]['items'][0]
        assert item['minimum_price'] is None and item['price_basis']=='base_price' and item['review_flags']


def test_no_options_flag_does_not_claim_optionless_and_retains_raw_catalog():
    snap=tiny_snapshot();cap=prepare_capture(snap,SOURCE,include_options=False)
    assert 'option_groups' not in cap['items'][0] and cap['catalog']['modifiers']
    item=parse_structured_capture(cap)['menu_sections'][0]['items'][0]
    assert 'options' not in item and item['minimum_price'] is None and item['review_flags']


def test_split_flight_frames_record_ids_references_and_literal_dollar_names():
    snap=tiny_snapshot()
    records=decode_records(snap['flight_scripts']);model=records['af']
    model['menu']['items'][0]['name']='$$5 Café'
    items=model['menu']['items'];model['menu']['items']='$bb'
    payload='af:'+json.dumps(model,ensure_ascii=False)+'\nbb:'+json.dumps(items,ensure_ascii=False)+'\n'
    middle=len(payload)//2
    snap['flight_scripts']=['self.__next_f.push('+json.dumps([1,payload[:middle]])+');',
                            'self.__next_f.push('+json.dumps([1,payload[middle:]])+');']
    snap['cards'][0]['name']='$5 Café'
    assert prepare_capture(snap,SOURCE)['items'][0]['name']=='$5 Café'


def test_multiple_pushes_in_one_script_and_whitespace_are_decoded():
    snap=tiny_snapshot();payload=decode_records(snap['flight_scripts'])['af']
    text='af:'+json.dumps(payload)+'\n';middle=len(text)//2
    snap['flight_scripts']=['self.__next_f.push( '+json.dumps([1,text[:middle]])+'); '
                           'self.__next_f.push(\n'+json.dumps([1,text[middle:]])+');']
    assert prepare_capture(snap,SOURCE)['coverage']['unique_items']==1


def test_grouped_display_price_compares_as_integer_cents():
    snap=tiny_snapshot(catalog_change=lambda m:m['items'][0].update(price=123400))
    snap['cards'][0]['price']='$1,234.00'
    assert prepare_capture(snap,SOURCE)['items'][0]['price_cents']==123400


def test_display_trimming_does_not_reject_a_catalog_name_with_outer_whitespace():
    snap=tiny_snapshot(catalog_change=lambda m:m['items'][0].update(name=' Soup '))
    assert prepare_capture(snap,SOURCE)['items'][0]['name']==' Soup '


def test_empty_modifier_heading_keeps_distinct_group_ids_rules_and_choices():
    # Clover's Hamoudi Eats and Basha Grill catalogs use empty headings.
    def change(menu):
        menu['modifierGroups']['size'].update(name='',minRequired=0,maxAllowed=2147483647)
        menu['modifierGroups']['side']=dict(menu['modifierGroups']['size'],id='side')
        menu['items'][0]['modifierGroupIds'].append('side')
        menu['modifiers'][1]['groupId']='side'
    snap=tiny_snapshot(catalog_change=change)
    capture=prepare_capture(snap,SOURCE)
    item=parse_structured_capture(capture)['menu_sections'][0]['items'][0]
    size,side=item['options']
    assert [(g['group_id'],g['group_name']) for g in (size,side)]==[('size',''),('side','')]
    assert size['min_selections']==0 and size['max_selections']==2147483647
    assert [(g['options'][0]['option_id'],g['options'][0]['price_cents']) for g in (size,side)]==[
        ('cup',449),('bowl',549)]
    snap['cards'].clear()
    with pytest.raises(CatalogNotReady,match='not covered'):
        prepare_capture(snap,SOURCE)


def test_model_props_paths_and_cycles_are_handled_without_guessing():
    snap=tiny_snapshot();model=decode_records(snap['flight_scripts'])['af']
    items=model['menu']['items'];model['menu']['items']='$be:props:items'
    payload='af:'+json.dumps(model)+'\nbe:'+json.dumps(['$', 'Component', None, {'items':items}])+'\n'
    snap['flight_scripts']=['self.__next_f.push('+json.dumps([1,payload])+');']
    assert prepare_capture(snap,SOURCE)['coverage']['unique_items']==1
    model['menu']['items']='$be'
    payload='af:'+json.dumps(model)+'\nbe:'+json.dumps({'cycle':'$be'})+'\n'
    snap['flight_scripts']=['self.__next_f.push('+json.dumps([1,payload])+');']
    with pytest.raises(CatalogError,match='Cyclic'):prepare_capture(snap,SOURCE)


def test_empty_catalog_is_never_a_success_and_raw_text_records_fail_explicitly():
    snap=tiny_snapshot(catalog_change=lambda m:m['items'].clear())
    with pytest.raises(CatalogNotReady,match='no items'):prepare_capture(snap,SOURCE)
    snap=tiny_snapshot();snap['flight_scripts'].append('self.__next_f.push([1,"be:T5,hello"]);')
    with pytest.raises(CatalogError,match='raw Flight text'):prepare_capture(snap,SOURCE)


@pytest.mark.parametrize('change',[
    lambda m:m['items'].append(copy.deepcopy(m['items'][0])),
    lambda m:m['items'][0].update(modifierGroupIds=['missing']),
    lambda m:m['modifiers'][0].update(groupId='missing'),
    lambda m:m['modifiers'][0].update(name=''),
    lambda m:m['modifierGroups']['size'].pop('name'),
    lambda m:m['modifierGroups']['size'].update(name=None),
    lambda m:m['modifierGroups']['size'].update(name=1),
    lambda m:m['modifiers'][0].update(price=None),
    lambda m:m['modifiers'][0].update(price=True),
    lambda m:m['items'][0].update(priceType='VARIABLE'),
    lambda m:m['items'][0].update(options=[{'unknown':'variant'}]),
    lambda m:m['modifierGroups']['size'].update(modifiers=[{'unknown':'nested'}]),
    lambda m:m['modifiers'][0].update(modifierGroupIds=['conditional']),
    lambda m:m['modifierGroups']['size'].update(defaultSelection='cup'),
    lambda m:m['modifierGroups']['size'].update(minRequired=2,maxAllowed=1),
    lambda m:m['categories']['main'].update(items=['unknown']),
    lambda m:m['items'][0].update(itemUrl='another.cloveronline.com/menu/soup-item1'),
])
def test_invalid_or_unsupported_catalog_cannot_become_success(change):
    with pytest.raises(CatalogError):prepare_capture(tiny_snapshot(catalog_change=change),SOURCE)


@pytest.mark.parametrize('options', [
    [{'id':'cup', 'name':'Cup', 'price':199}],
    [{'id':'cup', 'name':'Cup'}, {'id':'bowl', 'name':'Bowl'}],
    [{'id':'cup', 'name':'Bowl'}],
    [{'id':'cup', 'name':'up'}],
    [{'id':'', 'name':'Cup'}],
    [{'id':'cup', 'name':None}],
    {'id':'cup', 'name':'Cup'},
])
def test_ambiguous_variant_is_not_a_fixed_size(options):
    snap=tiny_snapshot(catalog_change=lambda m:m['items'][0].update(name='Soup Cup', options=options))
    snap['cards'][0]['name']='Soup Cup'
    with pytest.raises(UnsupportedCatalogError, match='variant'):
        prepare_capture(snap, SOURCE, include_options=False)


def test_fixed_variant_requires_the_rendered_price_and_never_applies_to_unit_pricing():
    def change(menu):
        menu['items'][0].update(name='Soup Cup', price=400, options=[{'id':'cup','name':'Cup'}])
    snap=tiny_snapshot(catalog_change=change)
    snap['cards'][0].update(name='Soup Cup', price='$2.00')
    with pytest.raises(CatalogNotReady, match='price differs'):
        prepare_capture(snap, SOURCE, include_options=False)

    def per_unit(menu):
        change(menu)
        menu['items'][0].update(priceType='PER_UNIT', unitName='oz')
    with pytest.raises(UnsupportedCatalogError, match='variant'):
        prepare_capture(tiny_snapshot(catalog_change=per_unit), SOURCE)


@pytest.mark.parametrize('change',[
    lambda s:s.update(cards=[]),
    lambda s:s['cards'][0].update(name='Another item'),
    lambda s:s['cards'][0].update(price='$9.99'),
    lambda s:s['cards'].append(copy.deepcopy(s['cards'][0])),
    lambda s:s['cards'][0].update(price=None),
])
def test_partial_or_mismatched_rendering_is_not_ready(change):
    snap=tiny_snapshot();change(snap)
    with pytest.raises(CatalogNotReady):prepare_capture(snap,SOURCE)


def test_wrong_merchant_or_original_legacy_id_is_rejected():
    snap=tiny_snapshot()
    with pytest.raises(CatalogError,match='requested Clover ID'):
        prepare_capture(snap,'https://www.clover.com/online-ordering/another')
    assert prepare_capture(snap,'https://www.clover.com/online-ordering/merchant1')['merchant']['id']=='merchant1'
    with pytest.raises(CatalogError):prepare_capture(snap,'https://other.cloveronline.com/menu/all')


def test_legacy_merchant_slug_must_match_catalog_and_resolved_host():
    snap=tiny_snapshot()
    url='https://www.clover.com/online-ordering/fixture'
    for suffix in ('','?slug=true'):
        assert prepare_capture(snap,url+suffix)['merchant']['id']=='merchant1'
    for suffix in ('?slug=false','?slug=true&slug=false'):
        with pytest.raises(CatalogError,match='requested Clover ID'):
            prepare_capture(snap,url+suffix)
    with pytest.raises(CatalogError,match='resolved menu URL'):
        prepare_capture(dict(snap,url='https://other.cloveronline.com/menu/all'),url)


def test_truncated_ambiguous_and_non_json_payloads_do_not_execute_or_succeed():
    snap=tiny_snapshot()
    for scripts in ([],['self.__next_f.push(__import__("os"))'],['self.__next_f.push([1,"af:{"])']):
        snap['flight_scripts']=scripts
        with pytest.raises(CatalogError):prepare_capture(snap,SOURCE)
    snap=tiny_snapshot();model=decode_records(snap['flight_scripts'])['af']
    extra=copy.deepcopy(model['menu']);extra['items'][0]['name']='Other'
    payload='af:'+json.dumps(model)+'\nbe:'+json.dumps({'menu':extra})+'\n'
    snap['flight_scripts']=['self.__next_f.push('+json.dumps([1,payload])+')']
    with pytest.raises(CatalogError,match='Multiple different'):prepare_capture(snap,SOURCE)


def test_parser_rejects_changed_normalized_options_instead_of_dropping_them():
    cap=prepare_capture(tiny_snapshot(),SOURCE)
    cap['items'][0]['option_groups']=[]
    with pytest.raises(CatalogError,match='differ'):parse_structured_capture(cap)
