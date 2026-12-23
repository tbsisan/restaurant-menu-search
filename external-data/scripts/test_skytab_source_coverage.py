"""Additional real menus, native modifier dialogs and source-state failures."""
import copy
import hashlib
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

import scrape_skytab_menu as scraper
from skytab_browser_interactions import prepare_pickup,STATE_JS
from skytab_capture_storage import document
from skytab_data import SkyTabError,parse_catalog,parse_options,validate_catalog_display,validate_rendered

FIX=Path(__file__).parent/'fixtures/skytab-api/coverage'

def load(target,name):return json.loads((FIX/target/(name+'.json')).read_text())

def catalog(target):
    store,cats,items=(load(target,name) for name in ('store','categories','items'))
    location=store['location']
    return parse_catalog(store,cats,items,location['locationRef'],location['menuSchedules'][0]['ref'])

def detail(target,label):
    payload=load(target,label)
    item=next(i for i in catalog(target)['result'] if i['item_id']==payload['item']['ref'])
    return parse_options(payload,item)


@pytest.mark.parametrize('target,count,sections,descriptions',[
    ('shish',295,17,0),('zorba',264,23,131),
])
def test_all_native_catalog_ids_categories_names_descriptions_and_prices(target,count,sections,descriptions):
    result=catalog(target)
    assert result['inventory']=={'item_count':count,'item_occurrence_count':count,'category_count':sections}
    assert sum(bool(i['description']) for i in result['result'])==descriptions
    assert validate_catalog_display(result,load(target,'rendered')) is result


@pytest.mark.parametrize('field,value,reason',[
    ('item_id','different','item_id_mismatch'),('description','different description','description_mismatch'),
    ('name','Different item','item_or_price_mismatch'),('price','$0.00','item_or_price_mismatch'),
])
def test_native_identity_description_and_price_drift_are_rejected(field,value,reason):
    snapshot=load('zorba','rendered');snapshot['cards'][0][field]=value
    with pytest.raises(SkyTabError,match=reason):validate_catalog_display(catalog('zorba'),snapshot)


def test_address_line_two_comma_difference_is_allowed_but_numbers_remain_binding():
    result=catalog('shish');snapshot=load('shish','rendered')
    assert 'RD SUITE 100' in snapshot['address']
    validate_catalog_display(result,snapshot)
    for a,b in [('22673','22674'),('SUITE 100','SUITE 101')]:
        wrong=copy.deepcopy(snapshot);wrong['address']=wrong['address'].replace(a,b)
        with pytest.raises(SkyTabError,match='address_mismatch'):validate_catalog_display(result,wrong)


@pytest.mark.parametrize('target',['shish','zorba'])
def test_source_comparison_is_not_fulfillment_verification(target):
    result=catalog(target);snapshot=load(target,'rendered')
    validate_catalog_display(result,snapshot)
    snapshot['context']={'url':'https://online.skytab.com/'+result['restaurant']['id'],
        'dialog_open':False,'storefront_status':'legacy_unsupported'}
    with pytest.raises(SkyTabError,match='pickup_context_unverified'):
        validate_rendered(result,snapshot,result['restaurant']['id'],result['active_menu']['menu_id'])


def test_known_unsupported_state_cannot_be_replayed_as_a_verified_modern_context():
    old=FIX.parent
    snapshot=json.loads((old/'rendered.json').read_text())
    store,cats,items=(json.loads((old/(name+'.json')).read_text()) for name in ('store-api','menu-categories-api','menu-items-api'))
    ident=store['location']['locationRef'];menu=store['location']['menuSchedules'][0]['ref']
    result=parse_catalog(store,cats,items,ident,menu)
    validate_rendered(result,snapshot,ident,menu)
    snapshot['context']['storefront_status']='legacy_unsupported'
    with pytest.raises(SkyTabError,match='pickup_context_unverified'):validate_rendered(result,snapshot,ident,menu)


@pytest.mark.parametrize('target,label,group_count,choice_count',[
    ('shish','shawarma',2,36),('shish','lunch',16,206),('shish','flatbread',3,35),('shish','baklava',0,0),
    ('zorba','hungry',4,38),('zorba','omelette',3,26),('zorba','fish',3,25),('zorba','coffee',0,0),
])
def test_recursive_trees_match_native_root_and_observed_child_dialogs(target,label,group_count,choice_count):
    result=detail(target,label);groups=result['option_groups'];by_id={g['platform_group_id']:g for g in groups}
    assert len(groups)==group_count and sum(len(g['options']) for g in groups)==choice_count
    native=load(target,'native-options')
    assert [g['platform_group_id'] for g in groups if g['group_key'] in result['root_group_keys']]==[
        g['platform_group_id'] for g in native[label]['groups']]
    for which in (label,label+'-child'):
        if which not in native:continue
        for observed in native[which]['groups']:
            group=by_id[observed['platform_group_id']]
            assert (group['group'],group['required'])==(observed['name'],observed['required'])
            assert [(o['name'],o['price_cents']) for o in group['options']]==[
                (o['name'],o['price_cents']) for o in observed['options']]
            for a,b in zip(observed['options'],group['options']):
                if a['control_id'].startswith('ember'):
                    assert a['type']=='radio' and a['id_verification'].startswith('opaque_native_id;')
                else:assert a['control_id'].startswith(b['platform_option_id'])
            if which.endswith('-child'):assert group.get('parent_option_id')
            limits=observed['limit_text']
            if limits:
                assert int(limits.split()[-1])==group['max_selections']
                if 'up to' not in limits:assert group['min_selections']==group['max_selections']
    assert result['option_capture_status']==('captured' if groups else 'confirmed_optionless')


def test_free_and_paid_toppings_with_the_same_name_remain_separate_choices():
    result=detail('shish','flatbread');groups={g['group']:g for g in result['option_groups']}
    free,paid=groups['Flat Bread Toppings (4)'],groups['Flat Bread Toppings']
    a=next(o for o in free['options'] if o['name']=='Beef')
    b=next(o for o in paid['options'] if o['name']=='Beef')
    assert (free['max_selections'],paid['max_selections'])==(4,10)
    assert (a['price_cents'],b['price_cents'])==(0,200)
    assert a['platform_option_id']!=b['platform_option_id']


def test_required_nested_salad_is_bound_to_its_optional_parent():
    groups=detail('shish','lunch')['option_groups']
    required=next(g for g in groups if g['group']=='Salad/Side')
    assert (required['min_selections'],required['max_selections'])==(1,1)
    parent=next(o for g in groups for o in g['options'] if o['platform_option_id']==required['parent_option_id'])
    assert parent['name']=='Salad' and required['group_key'] in parent['child_group_keys']


@pytest.mark.parametrize('status,reason,kind',[
    ('legacy_unsupported','unsupported_legacy_storefront','unsupported_menu_structure'),
    ('ordering_unavailable','source_ordering_unavailable','source_unavailable'),
])
def test_known_source_states_fail_before_input_and_preserve_evidence(tmp_path,status,reason,kind):
    ident=catalog('zorba')['restaurant']['id'];url='https://olo.shift4.com/'+ident
    state={'url':url,'storefront_status':status}
    client=Mock(proxy={'host':'fixture','port':8000,'username':'fixture','password':'fixture'},route_verified=True)
    client.health.return_value=True;client.open_tab.return_value='owned';client.screenshot.return_value=b'fixture-png'
    def evaluate(tab,expression):
        if expression==STATE_JS:return state
        return {'location.href':url,'document.body.innerText':'Source limitation fixture',
                'document.documentElement.outerHTML':'<main>Source limitation fixture</main>'}[expression]
    client.evaluate.side_effect=evaluate
    with pytest.raises(SkyTabError,match=reason):prepare_pickup(client,'owned',ident)
    assert client.evaluate.call_count==1
    client.evaluate.reset_mock()
    output=tmp_path/'menu.json';args=scraper.parser().parse_args([url,str(output)])
    with pytest.raises(SkyTabError,match=reason):scraper.scrape(args,client)
    report=json.loads(Path(str(scraper.pickup_path(output))+'.attempts.json').read_text())
    assert report['status']=='failed' and report['diagnostic']['kind']==kind
    assert report['diagnostic']['retryable'] is False
    assert document(report['diagnostic']['artifact'])['state']==state
    assert sum(call.args[1]==STATE_JS for call in client.evaluate.call_args_list)==1
    assert not scraper.pickup_path(output).exists()
    client.click.assert_not_called();client.refresh.assert_not_called()
    client.close_tab.assert_called_once_with('owned');client.close_session.assert_called_once()


def test_fixture_hashes_match_export_provenance():
    root=Path(__file__).resolve().parents[2]
    provenance=json.loads((FIX/'provenance.json').read_text())
    for entry in provenance['files']:
        assert hashlib.sha256((root/entry['fixture']).read_bytes()).hexdigest()==entry['sha256']
