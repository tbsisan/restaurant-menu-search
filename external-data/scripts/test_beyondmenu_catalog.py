"""Served-document parsing and independent inventory checks, offline."""
import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from beyondmenu_catalog import CatalogError, CatalogNotReady, parse_catalog, validate_rendered
from beyondmenu_discovery import DOCUMENT_JS, RENDERED_CATALOG_JS, discover_catalog

ROOT = Path(__file__).resolve().parents[2]
URL = 'https://www.beyondmenu.com/33250/wyandotte/fixture.aspx'
HTML = '''<!doctype html><html><head><link rel="canonical" href="__URL__"></head><body>
<h1 class="sh-restaurantname">Lucky Dragon</h1><div class="sh-address"><span class="sh-address-text">430 Eureka Rd, Wyandotte, MI 48192</span></div>
<form id="form1" action="__URL__"><a id="cph_cartCtrl_hlRestaurantName" href="__URL__">Lucky Dragon</a>
<nav><a class="menu-group-link" data-group-id="4880871">Main</a><a class="menu-group-link" data-group-id="4880872">Lunch</a></nav>
<div class="menu-groupitem-wrapper" data-group-id="4880871">
  <div class="menu-groupheader-name">Main<a data-group-id="4880871"><i class="material-icons">list</i></a></div>
  <div class="menu-item-link-wrapper"><a class="menu-item-link" data-item-id="50898980">
    <div class="menu-item-link-itemname">Fixture item<i class="material-icons">whatshot</i></div>
    <div class="menu-item-link-itemdesc">Each &amp; fresh</div><div class="menu-item-link-price-variant">$7.49+</div>
    <span class="menu-item-link-spicy"></span></a></div>
</div>
<div class="menu-groupitem-wrapper" data-group-id="4880872" style="display:none">
  <div class="menu-groupheader-name">Lunch<a data-group-id="4880872"><i class="material-icons">list</i></a></div>
  <div class="menu-item-link-wrapper"><a class="menu-item-link" data-item-id="50898981">
    <div class="menu-item-link-itemname">Lunch dish</div><div class="menu-item-link-price-variant">$9.20</div></a></div>
</div></form></body></html>'''.replace('__URL__', URL)


def document(html=HTML, url=URL):
    return {'method': 'browser_session_document_get', 'requested_url': url, 'response_url': url,
            'status': 200, 'content_type': 'text/html; charset=utf-8', 'html': html}


def snapshot():
    return {'restaurant': {'url': URL, 'canonical_url': URL, 'form_url': URL, 'restaurant_url': URL,
        'name': 'Lucky Dragon', 'cart_name': 'Lucky Dragon', 'address': '430 Eureka Rd, Wyandotte, MI 48192'},
        'closed_now_visible': False,
        'navigation': [{'section_id': '4880871', 'name': 'Main'}, {'section_id': '4880872', 'name': 'Lunch'}],
        'sections': [{'section_id': '4880871', 'name': 'Main', 'is_displayed': True},
                     {'section_id': '4880872', 'name': 'Lunch', 'is_displayed': False}],
        'items': [{'item_id': '50898980', 'section_id': '4880871', 'section': 'Main', 'name': 'Fixture item',
                   'description': 'Each & fresh', 'price': '$7.49+', 'is_spicy': True, 'is_displayed': True},
                  {'item_id': '50898981', 'section_id': '4880872', 'section': 'Lunch', 'name': 'Lunch dish',
                   'description': '', 'price': '$9.20', 'is_spicy': False, 'is_displayed': False}]}


def test_html_items_keep_ids_descriptions_price_semantics_and_hidden_sections():
    catalog = parse_catalog(HTML, URL, URL)
    assert catalog['items'][0] == {'item_id': '50898980', 'section_id': '4880871', 'section': 'Main',
        'name': 'Fixture item', 'description': 'Each & fresh', 'price': '$7.49+', 'price_amount': '7.49',
        'price_is_starting': True, 'is_spicy': True}
    assert len(catalog['sections']) == len(catalog['items']) == 2
    capture = validate_rendered(catalog, snapshot(), URL)
    assert [i['is_displayed'] for i in capture['result']] == [True, False]
    assert capture['sections'][1] == {'section_id': '4880872', 'name': 'Lunch', 'item_ids': ['50898981'], 'is_displayed': False}
    assert capture['inventory']['scope'] == 'served_document'


@pytest.mark.parametrize('file,url,items,groups', [
    ('artifacts/beyondmenu-data-path-probe-20261111/network/0002.body',
     'https://www.beyondmenu.com/33250/wyandotte/lucky-dragon-wyandotte-48192.aspx', 233, 26),
    ('artifacts/provider-discovery-until-tier3-20261111/mandarin-southgate-beyondmenu/page.html',
     'https://www.beyondmenu.com/39833/southgate/mandarin-kitchen-southgate-48195.aspx', 179, 16),
])
def test_observed_saved_catalogs(file, url, items, groups):
    path = ROOT/file
    if not path.exists(): pytest.skip('Local research fixture not installed')
    catalog = parse_catalog(path.read_bytes().decode(), url, url)
    assert len(catalog['items']) == items and len(catalog['sections']) == groups
    assert all(item['item_id'] and item['section_id'] and item['name'] for item in catalog['items'])


@pytest.mark.parametrize('old,new', [
    ('</html>', ''), ('data-item-id="50898980"', ''),
    ('data-item-id="50898980"', 'data-item-id=""'),
    ('data-group-id="4880872" style="display:none"', 'data-group-id="4880871" style="display:none"'),
    ('data-group-id="4880872">Lunch</a></nav>', 'data-group-id="9999999">Lunch</a></nav>'),
    ('data-group-id="4880871"><i', 'data-group-id="9999999"><i'),
    ('<h1 class="sh-restaurantname">Lucky Dragon</h1>', '<h1 class="sh-restaurantname">Wrong name</h1>'),
    ('<link rel="canonical" href="'+URL+'">', '<link rel="canonical" href="'+URL.replace('33250','39833')+'">'),
    ('<form id="form1" action="'+URL+'">', '<form id="form1" action="'+URL.replace('33250','39833')+'">'),
])
def test_incomplete_or_ambiguous_source_is_rejected(old, new):
    assert old in HTML
    with pytest.raises(CatalogError): parse_catalog(HTML.replace(old, new), URL, URL)


def test_wrong_response_identity_is_rejected_even_with_expected_canonical():
    with pytest.raises(CatalogError): parse_catalog(HTML, URL.replace('33250','39833'), URL)


def test_delivery_tooltip_is_not_part_of_the_restaurant_address():
    html=HTML.replace('MI 48192</span>', 'MI 48192</span><div>Delivery Info Fee $6.98</div>')
    catalog=parse_catalog(html,URL,URL)
    assert catalog['restaurant']['address']=='430 Eureka Rd, Wyandotte, MI 48192'
    assert validate_rendered(catalog,snapshot(),URL)['restaurant']['address']=='430 Eureka Rd, Wyandotte, MI 48192'


@pytest.mark.parametrize('price,amount', [('', None), ('Market price', None), ('$1,000.00+', '1000.00')])
def test_unpriced_or_unparsed_values_are_preserved_without_inventing_amounts(price, amount):
    catalog = parse_catalog(HTML.replace('$7.49+', price), URL, URL)
    assert catalog['items'][0]['price'] == (price or None)
    assert catalog['items'][0]['price_amount'] == amount


def test_repeated_item_in_other_category_is_preserved_but_same_pair_is_rejected():
    other = HTML.replace('data-item-id="50898981"','data-item-id="50898980"')
    assert len(parse_catalog(other, URL, URL)['items']) == 2
    marker = '<div class="menu-item-link-wrapper"><a class="menu-item-link" data-item-id="50898980">'
    duplicate = '<div class="menu-item-link-wrapper"><a class="menu-item-link" data-item-id="50898980"><div class="menu-item-link-itemname">Duplicate</div></a></div>'
    with pytest.raises(CatalogError, match='Duplicate'):
        parse_catalog(HTML.replace(marker,duplicate+marker),URL,URL)


@pytest.mark.parametrize('field,value', [('name','Wrong dish'),('description','Changed'),('price','$8.49+'),
    ('section','Wrong category'),('is_spicy',False)])
def test_source_and_rendered_fields_must_agree(field, value):
    rendered = snapshot(); rendered['items'][0][field] = value
    with pytest.raises(CatalogNotReady): validate_rendered(parse_catalog(HTML,URL,URL),rendered,URL)


def test_missing_hidden_items_and_equal_count_id_replacements_are_incomplete():
    catalog = parse_catalog(HTML,URL,URL)
    rendered = snapshot(); rendered['items'].pop()
    with pytest.raises(CatalogNotReady,match='membership'): validate_rendered(catalog,rendered,URL)
    rendered = snapshot(); rendered['items'][1]['item_id'] = '99999999'
    with pytest.raises(CatalogNotReady,match='membership'): validate_rendered(catalog,rendered,URL)


def test_wrong_rendered_store_stops_immediately():
    rendered = snapshot(); rendered['restaurant']['url'] = URL.replace('33250','39833')
    with pytest.raises(CatalogError,match='identity'): validate_rendered(parse_catalog(HTML,URL,URL),rendered,URL)


def test_missing_category_or_navigation_and_visible_blocker_are_not_ready():
    catalog = parse_catalog(HTML,URL,URL)
    for field in ['sections','navigation']:
        rendered = snapshot(); rendered[field].pop()
        with pytest.raises(CatalogNotReady): validate_rendered(catalog,rendered,URL)
    rendered = snapshot(); rendered['closed_now_visible'] = True
    with pytest.raises(CatalogNotReady,match='blocker'): validate_rendered(catalog,rendered,URL)


def test_one_document_request_waits_for_full_inventory_and_keeps_proof(tmp_path):
    client = Mock()
    partial = snapshot(); partial['items'].pop()
    client.evaluate.side_effect = [document(), partial, snapshot(), snapshot(), snapshot()]
    before = Mock(); output = tmp_path/'capture.json'
    capture = discover_catalog(client,'owned',URL,output,before_read=before,settle=lambda:None)
    assert len(capture['result']) == 2 and capture['catalog_complete'] is True and capture['complete'] is False
    assert capture['completion']['inventory_complete'] is True
    assert capture['completion']['options_complete'] is capture['completion']['fulfillment_complete'] is False
    assert [c.args[1] for c in client.evaluate.call_args_list].count(DOCUMENT_JS) == 1
    assert before.call_count == 4
    assert not output.exists()  # Caller publishes only after the full scrape succeeds.
    assert Path(capture['raw_artifact']['path']).read_text() == HTML
    proof=json.loads(Path(capture['completion']['artifact']['path']).read_text())
    assert proof['traversal']['stop_reason'] == 'inventory_stable'
    assert [o['status'] for o in proof['observations']] == ['not_ready','validated','validated','validated']
    client.scroll.assert_not_called(); client.click.assert_not_called()


def test_stable_partial_inventory_cannot_complete_or_overwrite_capture(tmp_path):
    client = Mock(); partial = snapshot(); partial['items'].pop()
    client.evaluate.side_effect = [document()] + [partial]*4
    output=tmp_path/'capture.json';output.write_text('existing capture')
    with pytest.raises(CatalogNotReady):
        discover_catalog(client,'owned',URL,output,settle=lambda:None,policy={'max_observations':4})
    assert output.read_text() == 'existing capture'
    progress=json.loads(Path(str(output)+'.catalog.json').read_text())
    assert progress['complete'] is False and len(progress['observations']) == 4
    assert Path(progress['source_artifact']['path']).exists()


def test_bad_source_response_is_saved_before_rejection(tmp_path):
    client=Mock();client.evaluate.return_value=document('<html>Blocked</html>')
    output=tmp_path/'capture.json'
    with pytest.raises(CatalogError): discover_catalog(client,'owned',URL,output)
    progress=json.loads(Path(str(output)+'.catalog.json').read_text())
    assert progress['status']=='source_rejected' and progress['complete'] is False
    assert Path(progress['source_artifact']['path']).read_text()=='<html>Blocked</html>'
    assert not output.exists() and client.evaluate.call_count==1
