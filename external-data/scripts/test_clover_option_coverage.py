"""Observed unit prices and repeatable modifier quantities, plus version compatibility."""
import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from clover_catalog import UnsupportedCatalogError, prepare_capture
from clover_capture_storage import capture_complete, read_clover_capture
from menu_capture_storage import atomic_json
from parse_clover_menu import parse_structured_capture
from test_clover_catalog import ROOT, SOURCE, tiny_snapshot

EVIDENCE=ROOT/'artifacts/clover-option-coverage-step5-20261110'


def observed(site):return json.loads((EVIDENCE/site/'initial-snapshot.json').read_text())


def test_kome_per_piece_price_no_longer_rejects_the_entire_catalog():
    snap=observed('kome');capture=prepare_capture(snap,snap['url'])
    assert capture['schema_version']==3
    assert capture['coverage']['unique_items']==167 and capture['coverage']['card_occurrences']==178
    entry=next(i for i in capture['items'] if i['item_id']=='8VS5BCVKF4DJ8')
    assert entry['price_type']=='PER_UNIT' and entry['unit_name']=='PC' and entry['unit_price_cents']==159
    parsed=parse_structured_capture(capture)
    item=next(i for s in parsed['menu_sections'] for i in s['items'] if i['item_id']==entry['item_id'])
    assert item['price']=='$1.59' and item['price_basis']=='per_unit' and item['unit_name']=='PC'
    assert item['minimum_price'] is None and item['minimum_price_cents'] is None and item['review_flags']


@pytest.mark.parametrize('site,items,groups,choices',[('kome',167,9,17),('coriander',133,2,8),('zaks',116,2,3)])
def test_additional_real_catalogs_preserve_inventory_and_flat_choices(site,items,groups,choices):
    snap=observed(site);capture=prepare_capture(snap,snap['url'])
    assert capture['coverage']['unique_items']==items
    assert capture['coverage']['groups']==groups and capture['coverage']['choices']==choices
    assert capture['merchant']['is_essential'] is False
    assert all('quantity_rules' in group for item in capture['items'] for group in item['option_groups'])
    assert sum(len(s['items']) for s in parse_structured_capture(capture)['menu_sections'])==capture['coverage']['card_occurrences']


def test_observed_coriander_required_spice_group_counts_quantities_and_retains_sold_out_choice():
    snap=observed('coriander');cap=prepare_capture(snap,snap['url'])
    item=next(i for i in cap['items'] if i['name']=='Butter Chicken')
    groups={g['group_name']:g for g in item['option_groups']}
    assert groups['Spice Level']['quantity_rules']=={'minimum_total':1,'maximum_total':2147483647,
        'maximum_per_option':99,'model':'option_quantities'}
    naan=next(o for o in groups['Rice']['options'] if o['name']=='Naan')
    assert naan['available'] is False
    displayed=json.loads((EVIDENCE/'coriander/butter-chicken-ready.json').read_text())
    assert {i['id'] for i in displayed['inputs'] if i['type']!='text'}=={o['option_id'] for g in item['option_groups'] for o in g['options']}


def test_repeatable_required_options_use_cheapest_units_instead_of_distinct_choices():
    def change(menu):menu['modifierGroups']['size'].update(minRequired=2,maxAllowed=2)
    snap=tiny_snapshot(catalog_change=change,merchant_change=lambda m:m.update(isEssentialMerchant=False))
    parsed=parse_structured_capture(prepare_capture(snap,SOURCE))['menu_sections'][0]['items'][0]
    assert parsed['minimum_price_cents']==898  # two $4.49 cups, not cup + $5.49 bowl
    rules=parsed['options'][0]['quantity_rules']
    assert rules['maximum_per_option']==2 and rules['model']=='option_quantities'


def test_essentials_and_unknown_capabilities_do_not_gain_unobserved_repeat_support():
    def change(menu):menu['modifierGroups']['size'].update(minRequired=2,maxAllowed=2)
    snap=tiny_snapshot(catalog_change=change,merchant_change=lambda m:m.update(isEssentialMerchant=True))
    item=parse_structured_capture(prepare_capture(snap,SOURCE))['menu_sections'][0]['items'][0]
    assert item['minimum_price_cents']==998
    assert item['options'][0]['quantity_rules']['maximum_per_option']==1
    snap=tiny_snapshot(catalog_change=change)
    item=parse_structured_capture(prepare_capture(snap,SOURCE))['menu_sections'][0]['items'][0]
    assert item['minimum_price_cents'] is None and 'not established' in item['review_flags'][0]


def test_minimum_accounts_for_per_option_capacity_and_rejects_impossible_totals():
    def change(menu):menu['modifierGroups']['size'].update(minRequired=100,maxAllowed=100)
    snap=tiny_snapshot(catalog_change=change,merchant_change=lambda m:m.update(isEssentialMerchant=False))
    item=parse_structured_capture(prepare_capture(snap,SOURCE))['menu_sections'][0]['items'][0]
    assert item['minimum_price_cents']==99*449+549
    assert item['options'][0]['quantity_rules']['maximum_per_option']==99
    def impossible(menu):menu['modifierGroups']['size'].update(minRequired=199,maxAllowed=199)
    snap=tiny_snapshot(catalog_change=impossible,merchant_change=lambda m:m.update(isEssentialMerchant=False))
    item=parse_structured_capture(prepare_capture(snap,SOURCE))['menu_sections'][0]['items'][0]
    assert item['minimum_price_cents'] is None


def test_source_quantity_arithmetic_agrees_with_saved_native_ui_observations():
    snap=json.loads((ROOT/'artifacts/clover-fulfillment-investigation-20261110/taza-initial-snapshot.json').read_text())
    cap=prepare_capture(snap,snap['url'])
    salad=next(i for i in cap['items'] if i['item_id']=='GS1ZHCX5ZMHX4')
    groups={g['group_name']:g for g in salad['option_groups']}
    size=next(o['price_cents'] for o in groups['SALAD SIZE']['options'] if o['name']=='REGULAR')
    feta=next(o['price_cents'] for o in groups['Salads']['options'] if o['name']=='Extra Feta cheese')
    assert groups['Salads']['quantity_rules']['maximum_total']==4
    assert groups['Salads']['quantity_rules']['maximum_per_option']==4
    for name,item_count,feta_count in [('salad-one-feta.json',1,1),('salad-two-feta.json',1,2),
            ('salad-two-items-two-feta.json',2,2),('salad-group-cap-four.json',2,4)]:
        observed=json.loads((EVIDENCE/'taza-quantity'/name).read_text())
        expected=item_count*(salad['price_cents']+size+feta_count*feta)
        assert '$'+f'{expected/100:.2f}' in observed['total']
    maximum=json.loads((EVIDENCE/'taza-quantity/salad-group-cap-four.json').read_text())
    assert maximum['fetaPlusDisabled'] and maximum['otherChoiceDisabled']


@pytest.mark.parametrize('change',[
    lambda m:m['items'][0].update(priceType='VARIABLE'),
    lambda m:m['items'][0].update(options=[{'name':'Nested variant'}]),
    lambda m:m['modifierGroups']['size'].update(modifiers=[{'child':'nested'}]),
    lambda m:m['modifiers'][0].update(modifierGroupIds=['conditional']),
])
def test_unobserved_variant_nested_and_conditional_formats_stay_explicitly_unsupported(change):
    with pytest.raises(UnsupportedCatalogError):prepare_capture(tiny_snapshot(catalog_change=change),SOURCE)


def test_per_unit_requires_a_named_unit_and_v1_support_boundary_is_unchanged():
    snap=tiny_snapshot(catalog_change=lambda m:m['items'][0].update(priceType='PER_UNIT',unitName='PC'))
    assert prepare_capture(snap,SOURCE)['items'][0]['unit_name']=='PC'
    with pytest.raises(UnsupportedCatalogError):prepare_capture(snap,SOURCE,schema_version=1)
    snap=tiny_snapshot(catalog_change=lambda m:m['items'][0].update(priceType='PER_UNIT',unitName=''))
    with pytest.raises(ValueError,match='per-unit'):prepare_capture(snap,SOURCE)


@pytest.mark.parametrize('relative',[
    'clover-structured-upgrade-20261110/alex-structured-capture.json',
    'clover-shared-runtime-step2-20261110/el-nacimiento-replay-capture.json',
    'clover-fleet-live-step4-20261110/captures/clover/taza-fresh-grill-southgate-id-3E8FSXTMQ6ZP1-clover-catalog.json',
])
def test_saved_v1_captures_and_completion_proofs_remain_readable(relative):
    document=read_clover_capture(ROOT/'artifacts'/relative)
    assert document['schema_version']==1
    assert parse_structured_capture(document)['menu_sections']
    if document.get('completion'):assert capture_complete(document)


def test_version_relabeling_cannot_reinterpret_existing_normalization(tmp_path):
    import scrape_clover_menu as scraper
    snap=tiny_snapshot();document=prepare_capture(snap,SOURCE,schema_version=1)
    scraper.save_capture(tmp_path/'raw.json',document,snap)
    document['schema_version']=2;atomic_json(tmp_path/'raw.json',document)
    with pytest.raises(ValueError,match='differs'):read_clover_capture(tmp_path/'raw.json')


def test_parser_applies_current_quantity_rules_to_valid_v1_evidence_without_rewriting_it(tmp_path):
    import scrape_clover_menu as scraper
    snap=tiny_snapshot(catalog_change=lambda m:m['modifierGroups']['size'].update(minRequired=2,maxAllowed=2),
                       merchant_change=lambda m:m.update(isEssentialMerchant=False))
    old=prepare_capture(snap,SOURCE,schema_version=1)
    path=tmp_path/'v1.json';scraper.save_capture(path,old,snap);before=path.read_bytes()
    parsed=parse_structured_capture(read_clover_capture(path))
    assert parsed['menu_sections'][0]['items'][0]['minimum_price_cents']==898
    assert parsed['source']['capture_schema_version']==1 and parsed['source']['normalization_schema_version']==3
    assert path.read_bytes()==before
