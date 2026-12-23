"""Mode identity is bound to source/UI/address evidence, never inferred from a flag."""
import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from clover_catalog import prepare_capture
from clover_capture_storage import capture_complete,validate_inventory_proof
from clover_fulfillment import FulfillmentError,autocomplete_choice,nearby_address,verify
from menu_capture_storage import atomic_json
from menu_capture_control import Pacing
import orchestrate_clover_harvests as fleet
from scrape_clover_menu import wait_for_catalog
from test_clover_camoufox_client import tiny_snapshot
from test_clover_catalog import ROOT,SOURCE


def test_real_accepted_nearby_address_is_rebuilt_from_same_browser_observation():
    snap=json.loads((ROOT/'artifacts/clover-mode-integration-20261110/verified-delivery-snapshot.json').read_text())
    capture=prepare_capture(snap,snap['url'])
    assert capture['fulfillment']['verified'] is True and capture['fulfillment']['mode']=='delivery'
    assert capture['fulfillment']['delivery_address']['address1']=='15300 Dix Toledo Rd'
    assert capture['coverage']['unique_items']==173


@pytest.mark.parametrize('change',[
    lambda s:s['scheduled'].update(orderType='PICKUP'),
    lambda s:s.update(labels=['Order type In-store pickup']),
    lambda s:s.update(labels=['Order type Delivery','Order type Delivery']),
    lambda s:s.update(rejected=True),
    lambda s:s.update(blocking_dialogs=['Edit your delivery info']),
    lambda s:s.update(delivery_address=None),
    lambda s:s.update(delivery_address={'address1':'unvalidated text'}),
    lambda s:s.update(cart_open=False),
    lambda s:s.update(url='https://another.cloveronline.com/menu/all'),
])
def test_storage_mode_cannot_certify_pending_rejected_or_conflicting_delivery(change):
    snap=tiny_snapshot(mode='delivery');change(snap['fulfillment_state'])
    assert verify(snap,'merchant1')=={'mode':'unknown','verified':False}


def test_disabled_service_cannot_be_certified_by_ui_and_storage_agreement():
    snap=tiny_snapshot(mode='delivery',merchant_change=lambda m:m['services'][1].update(enabled=False))
    assert prepare_capture(snap,SOURCE)['fulfillment']['verified'] is False


def test_autocomplete_rejects_unrelated_or_ambiguous_addresses():
    query='15300 Dix-Toledo Highway, Southgate, MI 48195'
    assert autocomplete_choice(query,['15300 Dix Toledo RoadSouthgate, MI 48195, USA'])==0
    for values in [['15301 Dix Toledo Road, Southgate, MI 48195'],
                   ['15300 Dix Toledo Road, Detroit, MI 48201'],
                   ['15300 Dix Toledo Road Southgate MI 48195']*2]:
        with pytest.raises(FulfillmentError):autocomplete_choice(query,values)


def test_mode_change_during_discovery_stops_and_preserves_evidence(tmp_path):
    client=Mock();client.evaluate.side_effect=[tiny_snapshot(),tiny_snapshot(mode='delivery')]
    with pytest.raises(FulfillmentError,match='changed'):
        wait_for_catalog(client,'tab',SOURCE,output=tmp_path/'raw.json',mode='pickup',pacing=Pacing({'static_discovery':0}))
    progress=json.loads((tmp_path/'raw.json.discovery.json').read_text())
    assert len(progress['observations'])==2 and not progress['complete']
    assert not (tmp_path/'raw.json').exists()


def test_same_catalog_has_separate_mode_proofs_and_cannot_be_relabelled(tmp_path):
    documents={}
    for mode in ('pickup','delivery'):
        client=Mock();client.evaluate.return_value=tiny_snapshot(mode=mode)
        document,_=wait_for_catalog(client,'tab',SOURCE,output=tmp_path/mode/'raw.json',mode=mode,
            pacing=Pacing({'static_discovery':0}))
        assert capture_complete(document,mode=mode)
        documents[mode]=document
    assert documents['pickup']['catalog_sha256']==documents['delivery']['catalog_sha256']
    assert documents['pickup']['completion']['artifact']!=documents['delivery']['completion']['artifact']
    assert not capture_complete(documents['pickup'],mode='delivery')
    documents['pickup']['fulfillment']=copy.deepcopy(documents['delivery']['fulfillment'])
    with pytest.raises(ValueError):validate_inventory_proof(documents['pickup'])


def test_legacy_complete_catalog_does_not_complete_either_mode():
    from clover_capture_storage import read_clover_capture
    document=read_clover_capture(ROOT/'artifacts/clover-option-coverage-step5-20261110/live-validation/final/taza-capture.json')
    assert capture_complete(document)
    assert not capture_complete(document,mode='pickup') and not capture_complete(document,mode='delivery')


def test_new_unverified_catalog_cannot_gain_a_live_runtime_receipt(tmp_path):
    from clover_capture_storage import seal_runtime_capture
    snapshot=tiny_snapshot();snapshot.pop('fulfillment_state')
    client=Mock();client.evaluate.return_value=snapshot
    document,_=wait_for_catalog(client,'tab',SOURCE,output=tmp_path/'raw.json',pacing=Pacing({'static_discovery':0}))
    with pytest.raises(ValueError,match='requires verified pickup or delivery'):
        seal_runtime_capture(document,tmp_path/'raw.json','must-not-be-published')
    assert 'capture_run' not in document


def test_nearby_address_uses_distinct_public_business_and_bounded_distance(tmp_path):
    def row(i,lat,number,name='Public Cafe',amenity='cafe'):
        return {'id':i,'lat':lat,'lon':-83,'tags':{'name':name,'amenity':amenity,
            'addr:housenumber':number,'addr:street':'Main Street','addr:city':'Detroit','addr:state':'MI','addr:postcode':'48201'}}
    rows=[row('origin',42,'100'),row('house',42.0008,'102',amenity='house'),
          row('nearest',42.001,'110'),row('far',42.1,'200')]
    path=tmp_path/'addresses.jsonl';path.write_text('\n'.join(json.dumps(r) for r in rows))
    merchant={'name':'Origin','address':{'address1':'100 Main St','city':'Detroit'}}
    result=nearby_address(merchant,path)
    assert result['osm_id']=='nearest' and result['distance_km']<.2
    path.write_text(json.dumps(rows[0]))
    with pytest.raises(FulfillmentError,match='No nearby'):nearby_address(merchant,path)


def test_existing_cart_is_preserved_without_native_input(tmp_path,monkeypatch):
    import scrape_clover_menu as scraper
    from clover_order_mode import select_order_mode
    snap=tiny_snapshot();document=prepare_capture(snap,SOURCE)
    monkeypatch.setattr(scraper,'wait_for_catalog',lambda *a,**kw:(document,snap))
    client=Mock();client.evaluate.return_value={'cart_items':[{'id':'someone-elses-item','quantity':2}]}
    with pytest.raises(FulfillmentError,match='Existing Clover cart preserved'):
        with select_order_mode(client,'tab','pickup',SOURCE,tmp_path/'raw.json',label='owned',pacing=Pacing({})):
            pytest.fail('Existing cart must not be reused')
    client.click.assert_not_called()


def test_fleet_restart_reads_both_modes_but_one_mode_cannot_finish_the_other(tmp_path):
    from clover_capture_storage import seal_runtime_capture
    args=fleet.parser().parse_args(['--order-mode','both']);args.output_dir=tmp_path
    target=fleet.CloverTarget('Fixture','Detroit',SOURCE)
    adapter=fleet.provider_adapter(args)
    for mode in ('pickup','delivery'):
        path=adapter.output_path(target,mode)
        client=Mock();client.evaluate.return_value=tiny_snapshot(mode=mode)
        document,_=wait_for_catalog(client,'tab',SOURCE,output=path,mode=mode,pacing=Pacing({'static_discovery':0}))
        document.update(capture_backend='official-camoufox',proxy_verified=True)
        seal_runtime_capture(document,path,'run-'+mode);atomic_json(path,document)
        completed=fleet.provider_adapter(args).completed([target])
        assert (target.key,mode) in completed
        if mode=='pickup':assert (target.key,'delivery') not in completed
    assert len(completed)==2
