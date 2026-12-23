"""Clover shared observations and current publication, without network calls."""
import copy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

import clover_observation_history as observations
import clover_capture_storage as storage
import clover_discovery as discovery
import scrape_clover_menu as clover
import orchestrate_clover_harvests as fleet
from clover_catalog import CatalogNotReady
from clover_fulfillment import FulfillmentError
from menu_capture_control import Pacing
from menu_capture_storage import atomic_json,CheckpointError
from menu_observation_history import read_history,inventory_for,item_presence
from test_clover_camoufox_client import args,mocked_capture,tiny_snapshot,offline_environment
from test_clover_catalog import SOURCE


def collect(output,snapshots,*,mode='pickup',check_mode='pickup',label='fixture'):
    observations.prepare_history(output,SOURCE,mode)
    client=Mock();client.evaluate.side_effect=snapshots
    return clover.wait_for_catalog(client,'owned',SOURCE,output=output,pacing=Pacing({'static_discovery':0}),
        policy={'max_observations':3},mode=check_mode,label=label,
        on_observation=observations.observer(output,SOURCE,mode,'America/Detroit',run_id=label,label=label))


def test_repeated_worker_reuses_inventory_and_raw_snapshot_across_run_ids(tmp_path,monkeypatch):
    client=mocked_capture(monkeypatch)
    clover.scrape(args(tmp_path,run_id='first'));clover.scrape(args(tmp_path,run_id='second'))
    output=tmp_path/'capture.json';history=read_history(observations.history_path(output))
    assert len(history['snapshots'])==2 and len(history['inventories'])==1
    assert all(row['complete'] and row['absence_supported'] for row in history['snapshots'])
    assert len(list((tmp_path/'capture-raw/clover').glob('catalog-snapshot-*.json')))==1
    assert client.evaluate.call_count==6
    doc=json.loads(output.read_text())
    assert doc['observation']['observation_id']==history['snapshots'][-1]['observation_id']
    assert storage.capture_complete(doc,mode='pickup')
    target=fleet.CloverTarget('Fixture','Detroit',SOURCE)
    assert fleet.harvest_metrics(output,target,mode='pickup')['artifact_complete']


def test_paid_option_change_updates_source_but_not_listing_inventory(tmp_path,monkeypatch):
    client=mocked_capture(monkeypatch);clover.scrape(args(tmp_path))
    client.evaluate.return_value=tiny_snapshot(catalog_change=lambda c:c['modifiers'][0].update(price=499))
    clover.scrape(args(tmp_path))
    history=read_history(observations.history_path(tmp_path/'capture.json'))
    assert len(history['inventories'])==1
    assert len(list((tmp_path/'capture-raw/clover').glob('catalog-snapshot-*.json')))==2
    capture=json.loads((tmp_path/'capture.json').read_text())
    assert capture['items'][0]['option_groups'][0]['options'][0]['price_cents']==499


def two_items(menu):
    item=copy.deepcopy(menu['items'][0]);item.update(id='item2',name='Salad',itemUrl='fixture.cloveronline.com/menu/salad-item2')
    menu['items'].append(item);menu['categories']['main']['items'].append('item2')


def full_two():
    snapshot=tiny_snapshot(catalog_change=two_items)
    snapshot['cards'].append({'href':'/menu/salad-item2','name':'Salad','price':'$0.00'})
    return snapshot


def test_disappearance_return_and_unavailable_are_distinct_listings(tmp_path,monkeypatch):
    client=mocked_capture(monkeypatch);client.evaluate.return_value=full_two();clover.scrape(args(tmp_path))
    client.evaluate.return_value=tiny_snapshot();clover.scrape(args(tmp_path))
    # Changing item1 availability changes a listing field, not its presence.
    unavailable=tiny_snapshot(catalog_change=lambda c:(two_items(c),c['items'][0].update(available=False)))
    unavailable['cards'].append({'href':'/menu/salad-item2','name':'Salad','price':'$0.00'})
    client.evaluate.return_value=unavailable;clover.scrape(args(tmp_path))
    history=read_history(observations.history_path(tmp_path/'capture.json'))
    assert [item_presence(history,row,'item2') for row in history['snapshots']]==['present','absent','present']
    assert not inventory_for(history,history['snapshots'][-1])['items']['item1']['fields']['available']
    assert item_presence(history,history['snapshots'][-1],'item1')=='present'


def test_all_native_category_memberships_are_preserved(tmp_path):
    def change(menu):
        menu['categories']['other']={'id':'other','name':'Other','sortOrder':2,'items':['item1']}
        menu['items'][0]['categoryIds'].append('other')
    snapshot=tiny_snapshot(catalog_change=change);snapshot['cards']*=2
    output=tmp_path/'capture.json';collect(output,[snapshot]*3)
    history=read_history(observations.history_path(output));item=inventory_for(history,history['snapshots'][0])['items']['item1']
    assert item['category_ids']==['main','other']


def test_partial_dom_keeps_verified_embedded_catalog_without_absence(tmp_path):
    snapshot={**tiny_snapshot(),'cards':[]};output=tmp_path/'capture.json'
    with pytest.raises(CatalogNotReady):collect(output,[snapshot]*3)
    history=read_history(observations.history_path(output));row=history['snapshots'][0]
    assert item_presence(history,row,'item1')=='present' and item_presence(history,row,'missing')=='unknown'
    assert not row['complete'] and row['context']['fulfillment_verified']


@pytest.mark.parametrize('failure',[KeyboardInterrupt(),requests.ConnectionError('lost')])
def test_interruption_and_browser_loss_preserve_prior_source_facts(tmp_path,failure):
    output=tmp_path/'capture.json'
    with pytest.raises(type(failure)):collect(output,[tiny_snapshot(),failure])
    history=read_history(observations.history_path(output));row=history['snapshots'][-1]
    assert not row['complete'] and item_presence(history,row,'item1')=='present'


def test_interrupt_inside_progress_publication_still_records_durable_sighting(tmp_path,monkeypatch):
    client=mocked_capture(monkeypatch);write=discovery.atomic_json
    def interrupted(path,value):
        reference=write(path,value)
        if (value.get('traversal') or {}).get('phase')=='observed':raise KeyboardInterrupt()
        return reference
    monkeypatch.setattr(discovery,'atomic_json',interrupted)
    with pytest.raises(KeyboardInterrupt):clover.scrape(args(tmp_path))
    history=read_history(observations.history_path(tmp_path/'capture.json'));row=history['snapshots'][-1]
    assert not row['complete'] and item_presence(history,row,'item1')=='present'
    assert row['stop_reason']=='interrupted'


def test_bootstrap_context_is_not_certified_as_requested_mode(tmp_path):
    snapshot=tiny_snapshot();snapshot['fulfillment_state']['cart_open']=False
    output=tmp_path/'capture.json';collect(output,[snapshot]*3,check_mode=None,label='bootstrap')
    history=read_history(observations.history_path(output));row=history['snapshots'][0]
    assert not row['complete'] and not row['absence_supported']
    assert not row['context']['fulfillment_verified'] and row['context']['observed_mode']=='unknown'


def test_verified_other_mode_is_not_recorded_as_requested_price_context(tmp_path):
    output=tmp_path/'capture.json'
    with pytest.raises(FulfillmentError):collect(output,[tiny_snapshot(mode='delivery')])
    history=read_history(observations.history_path(output));row=history['snapshots'][0]
    assert not inventory_for(history,row)['items']
    assert row['context']['observed_mode']=='delivery' and row['context']['merchant_id']=='merchant1'


def test_modes_have_separate_histories_and_address_context(tmp_path,monkeypatch):
    client=mocked_capture(monkeypatch)
    clover.scrape(args(tmp_path,output=tmp_path/'pickup.json'))
    client.evaluate.return_value=tiny_snapshot(mode='delivery')
    clover.scrape(args(tmp_path,output=tmp_path/'delivery.json',order_mode='delivery'))
    pickup=read_history(observations.history_path(tmp_path/'pickup.json'))
    delivery=read_history(observations.history_path(tmp_path/'delivery.json'))
    assert pickup['scope']['order_mode']=='pickup' and delivery['scope']['order_mode']=='delivery'
    context=delivery['snapshots'][0]['context']
    assert context['delivery_address_sha256'] and context['scheduled']=={'orderType':'DELIVERY','date':None,'time':None}


def test_inventory_only_retains_observation_without_option_completion(tmp_path,monkeypatch):
    mocked_capture(monkeypatch);clover.scrape(args(tmp_path,no_options=True))
    output=tmp_path/'capture.json';history=read_history(observations.history_path(output))
    assert history['snapshots'][0]['complete'] and history['snapshots'][0]['absence_supported']
    assert not storage.capture_complete(json.loads(output.read_text()),mode='pickup')


def test_per_unit_price_basis_survives_projection(tmp_path):
    snapshot=tiny_snapshot(catalog_change=lambda c:c['items'][0].update(priceType='PER_UNIT',unitName='lb'))
    output=tmp_path/'capture.json';collect(output,[snapshot]*3)
    history=read_history(observations.history_path(output));row=history['snapshots'][0]
    fields=inventory_for(history,row)['items']['item1']['fields']
    assert fields['price_type']=='PER_UNIT' and fields['unit_name']=='lb' and fields['unit_price_cents']==0


def test_failed_refresh_retains_old_capture_but_not_current_completion(tmp_path,monkeypatch):
    client=mocked_capture(monkeypatch);clover.scrape(args(tmp_path));output=tmp_path/'capture.json';before=output.read_bytes()
    client.health.return_value=False
    with pytest.raises(clover.BackendError):clover.scrape(args(tmp_path))
    assert output.read_bytes()==before
    target=fleet.CloverTarget('Fixture','Detroit',SOURCE)
    assert not fleet.harvest_metrics(output,target,mode='pickup')['artifact_complete']


def test_lost_or_corrupt_history_stops_before_backend(tmp_path,monkeypatch):
    client=mocked_capture(monkeypatch);clover.scrape(args(tmp_path));client.health.reset_mock()
    output=tmp_path/'capture.json';path=observations.history_path(output);path.unlink()
    with pytest.raises(CheckpointError,match='history_missing'):clover.scrape(args(tmp_path))
    client.health.assert_not_called();path.write_text('{bad')
    with pytest.raises(CheckpointError):clover.scrape(args(tmp_path))
    assert path.read_text()=='{bad';client.health.assert_not_called()


def test_legacy_structured_index_reuses_sources_without_copying_option_trees(tmp_path):
    snapshot=tiny_snapshot();client=Mock();client.evaluate.return_value=snapshot;output=tmp_path/'capture.json'
    capture,_=clover.wait_for_catalog(client,'owned',SOURCE,output=output,pacing=Pacing({'static_discovery':0}))
    capture.update(capture_backend='official-camoufox',proxy_verified=True)
    storage.seal_runtime_capture(capture,output,'legacy');atomic_json(output,capture);before=output.read_bytes()
    history=observations.prepare_history(output,SOURCE,'pickup',capture)
    assert not history['snapshots'] and output.read_bytes()==before
    index=storage.read_json_artifact(history['undated_legacy_artifacts'][0])
    assert 'items' not in index and 'catalog' not in index and index['capture_run']['run_id']=='legacy'
    rebuilt=storage.rebuild(storage.read_json_artifact(index['raw_artifact']),SOURCE,index['options_captured'],index['schema_version'])
    rebuilt.update({key:index[key] for key in ('raw_artifact','completion','capture_run','capture_backend','proxy_verified','complete')})
    assert storage.capture_complete(rebuilt,mode='pickup')


@pytest.mark.parametrize('field',['history_path','observation_id','inventory_id'])
def test_forged_pointer_cannot_qualify_completion(tmp_path,monkeypatch,field):
    mocked_capture(monkeypatch);clover.scrape(args(tmp_path));output=tmp_path/'capture.json'
    document=json.loads(output.read_text());document['observation'][field]='missing';atomic_json(output,document)
    target=fleet.CloverTarget('Fixture','Detroit',SOURCE)
    assert not fleet.harvest_metrics(output,target,mode='pickup')['artifact_complete']
