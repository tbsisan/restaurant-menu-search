"""Toast shared observations, existing source proofs and completion lineage."""
import copy
import hashlib
import json
from pathlib import Path

import pytest
import requests

import toast_observation_history as observations
import toast_discovery as discovery
from menu_capture_storage import atomic_json,read_artifact,CheckpointError
from menu_observation_history import read_history,inventory_for,item_presence
from toast_test_support import inventory_snapshot
from test_toast_graphql_integration import setup_run,toast,URL
from test_toast_shared_discovery import Snapshots,POLICY,document
import orchestrate_toast_harvests as fleet


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(toast.time,'sleep',lambda *_:None)


def collect(output,snapshots,*,phase='inventory'):
    observations.prepare_history(output,URL)
    return discovery.discover_menu(Snapshots(snapshots),'tab','snapshot',output,URL,URL,
        policy=POLICY,on_observation=observations.observer(output,URL,'America/Detroit',phase=phase))


def cards():
    return [{'item_id':'one','name':'Soup','section':'Lunch','price':'$5'},
            {'item_id':'two','name':'Steak','section':'Dinner','price':'$20'}]


def test_repeated_workers_share_inventory_and_existing_content_addressed_proofs(tmp_path,monkeypatch):
    args,items,clients,_=setup_run(tmp_path,monkeypatch)
    toast.scrape(args);toast.scrape(args)
    history=read_history(observations.history_path(args.output))
    assert len(history['snapshots'])==4 and len(history['inventories'])==1
    assert all(row['complete'] and row['absence_supported'] for row in history['snapshots'])
    item=inventory_for(history,history['snapshots'][0])['items'][items[0]['item_id']]
    assert items[0]['section_id'] in item['category_ids'] and 'shelf:featured-items' in item['category_ids']
    assert len(list((tmp_path/'toast-raw/toast-discovery').glob('*.json')))==1
    assert clients[1].api_items==[]
    doc=json.loads(args.output.read_text());proof=doc['harvest']['discovery']
    assert proof['observation']['inventory_id']==proof['final_observation']['inventory_id']
    assert proof['observation']['observation_id']!=proof['final_observation']['observation_id']
    assert proof['final_observation']['observation_id']==history['snapshots'][-1]['observation_id']
    assert fleet.harvest_metrics(args.output)['artifact_complete']


def test_worker_disappearance_and_return_preserve_history_and_detail_receipts(tmp_path,monkeypatch):
    args,items,clients,_=setup_run(tmp_path,monkeypatch)
    original=copy.deepcopy(items);gone=items[-1]['item_id']
    toast.scrape(args)
    items[:]=items[:1];toast.scrape(args)
    partial_menu=json.loads(args.output.read_text())
    assert gone in {row['item_id'] for row in partial_menu['harvest']['historical_entries']}
    items[:]=original;toast.scrape(args)
    history=read_history(observations.history_path(args.output))
    assert len(history['snapshots'])==6 and len(history['inventories'])==2
    assert [item_presence(history,row,gone) for row in history['snapshots']]==['present','present','absent','absent','present','present']
    assert clients[2].api_items==[]


def test_inventory_only_capture_has_history_without_certifying_modifier_completion(tmp_path,monkeypatch):
    args,_,clients,_=setup_run(tmp_path,monkeypatch);args.no_options=True
    toast.scrape(args)
    history=read_history(observations.history_path(args.output))
    assert len(history['snapshots'])==2 and history['snapshots'][-1]['absence_supported']
    assert clients[0].api_items==[]
    metrics=fleet.harvest_metrics(args.output)
    assert metrics['inventory_complete'] and metrics['inventory_rechecked'] and not metrics['artifact_complete']


def test_interrupted_details_keep_complete_discovery_and_successful_receipt(tmp_path,monkeypatch):
    args,_,_,_=setup_run(tmp_path,monkeypatch);original=toast.capture_item_options;calls=[]
    def capture(*a,**kw):
        calls.append(1)
        if len(calls)==2:raise KeyboardInterrupt()
        return original(*a,**kw)
    monkeypatch.setattr(toast,'capture_item_options',capture)
    with pytest.raises(KeyboardInterrupt):toast.scrape(args)
    history=read_history(observations.history_path(args.output))
    assert len(history['snapshots'])==1 and history['snapshots'][0]['complete']
    metrics=fleet.harvest_metrics(args.output)
    assert metrics['successful']==1 and metrics['inventory_complete'] and not metrics['artifact_complete']
    assert json.loads(observations.journal_path(args.output).read_text())['status']=='interrupted'


def test_partial_refresh_preserves_old_checkpoint_but_invalidates_current_completion(tmp_path,monkeypatch):
    args,items,clients,_=setup_run(tmp_path,monkeypatch);toast.scrape(args)
    before=args.output.read_bytes();missing=items[-1]['item_id'];factory=toast.CamoufoxRestClient
    def browser(*a):
        client=factory(*a);base=client.evaluate.side_effect
        def read(tab,expression,**kw):
            value=base(tab,expression,**kw)
            if expression==toast.DISCOVERY_SNAPSHOT_JS:
                value['cards']=[card for card in value['cards'] if card['item_id']!=missing]
            return value
        client.evaluate.side_effect=read
        return client
    monkeypatch.setattr(toast,'CamoufoxRestClient',browser);args.discovery_policy=POLICY
    with pytest.raises(toast.InteractionError):toast.scrape(args)
    assert args.output.read_bytes()==before
    history=read_history(observations.history_path(args.output));row=history['snapshots'][-1]
    assert not row['complete'] and item_presence(history,row,missing)=='unknown'
    assert not fleet.harvest_metrics(args.output)['artifact_complete']


@pytest.mark.parametrize('failure',[KeyboardInterrupt(),requests.ConnectionError('browser lost')])
def test_failed_static_discovery_preserves_bound_sightings(tmp_path,failure):
    output=tmp_path/'toast.json';snapshot=inventory_snapshot(cards(),URL)
    with pytest.raises(type(failure)):
        collect(output,[snapshot,failure])
    history=read_history(observations.history_path(output));row=history['snapshots'][-1]
    assert set(inventory_for(history,row)['items'])=={'one','two'}
    assert not row['complete'] and not row['absence_supported']
    assert row['stop_reason']==('interrupted' if isinstance(failure,KeyboardInterrupt) else 'browser_error')


def test_foreign_source_cards_are_not_attributed_to_requested_restaurant(tmp_path):
    output=tmp_path/'toast.json';snapshot=inventory_snapshot(cards(),'https://foreign.example/order?diningOption=takeout')
    with pytest.raises(toast.InteractionError,match='source_changed'):collect(output,[snapshot])
    history=read_history(observations.history_path(output));row=history['snapshots'][-1]
    assert not inventory_for(history,row)['items'] and not row['absence_supported']


def test_final_inventory_change_records_new_version_without_certifying_old_menu(tmp_path,monkeypatch):
    args,items,_,_=setup_run(tmp_path,monkeypatch);original=toast.capture_item_options
    def changed(*a,**kw):
        value=original(*a,**kw);items[0]['price']='$999';return value
    monkeypatch.setattr(toast,'capture_item_options',changed)
    with pytest.raises(RuntimeError,match='inventory changed'):toast.scrape(args)
    history=read_history(observations.history_path(args.output))
    assert len(history['snapshots'])==2 and len(history['inventories'])==2
    assert history['snapshots'][-1]['diagnostics']['phase']=='inventory_end'
    metrics=fleet.harvest_metrics(args.output)
    assert metrics['successful']==2 and not metrics['inventory_rechecked'] and not metrics['artifact_complete']


def test_conflicting_category_copies_keep_exact_source_and_all_memberships(tmp_path):
    rows=[cards()[0],dict(cards()[0],section='Sides',price='$6')]
    output=tmp_path/'toast.json';_,proof=collect(output,[inventory_snapshot(rows,URL)])
    history=read_history(observations.history_path(output));row=history['snapshots'][-1]
    item=inventory_for(history,row)['items']['one']
    assert len(item['category_ids'])==2 and row['complete'] and not row['absence_supported']
    assert row['diagnostics']['conflicting_item_ids']==['one']
    assert json.loads(read_artifact(proof['artifact']))['snapshot']['cards']==inventory_snapshot(rows,URL)['cards']


def test_unpriced_item_is_a_listing_and_does_not_invalidate_visibility(tmp_path):
    rows=cards();rows[0]['price']=None;output=tmp_path/'toast.json'
    collect(output,[inventory_snapshot(rows,URL)])
    history=read_history(observations.history_path(output));row=history['snapshots'][-1]
    assert row['absence_supported'] and inventory_for(history,row)['items']['one']['fields']['price_text'] is None


def test_legacy_inventory_proof_is_undated_and_readable_without_rewriting(tmp_path):
    output=tmp_path/'toast.json'
    rows,proof=discovery.discover_menu(Snapshots([inventory_snapshot(cards(),URL)]),'tab','snapshot',output,URL,URL,policy=POLICY)
    original=Path(proof['artifact']['path']).read_bytes()
    history=observations.prepare_history(output,URL)
    assert not history['snapshots'] and len(history['undated_legacy_artifacts'])==1
    assert Path(proof['artifact']['path']).read_bytes()==original
    assert discovery.verified_discovery(document(rows,proof))


def test_legacy_checkpoint_archived_once_and_unknown_mode_is_explicit(tmp_path):
    output=tmp_path/'legacy.json';url='https://fixture.example/order'
    old={'source_url':url,'result':cards(),'complete':True};atomic_json(output,old);before=output.read_bytes()
    history=observations.prepare_history(output,url,old)
    ref=history['undated_legacy_artifacts'][0]
    assert Path(ref['path']).read_bytes()==before and ref['sha256']==hashlib.sha256(before).hexdigest()
    assert not history['snapshots'] and history['scope']['order_mode']=='unspecified'
    assert observations.prepare_history(output,url,old)==history


def test_missing_or_corrupt_history_stops_before_backend(tmp_path,monkeypatch):
    args,_,clients,_=setup_run(tmp_path,monkeypatch);toast.scrape(args)
    history=observations.history_path(args.output);history.unlink()
    with pytest.raises(CheckpointError,match='history_missing'):toast.scrape(args)
    clients[1].health.assert_not_called()
    history.write_text('{bad')
    with pytest.raises(CheckpointError):toast.scrape(args)
    assert history.read_text()=='{bad';clients[2].health.assert_not_called()


def test_backend_failure_leaves_old_output_inspectable_but_not_current(tmp_path,monkeypatch):
    args,_,_,_=setup_run(tmp_path,monkeypatch);toast.scrape(args);before=args.output.read_bytes()
    factory=toast.CamoufoxRestClient
    def unavailable(*a):
        client=factory(*a);client.health.return_value=False;return client
    monkeypatch.setattr(toast,'CamoufoxRestClient',unavailable)
    with pytest.raises(SystemExit):toast.scrape(args)
    assert args.output.read_bytes()==before and not fleet.harvest_metrics(args.output)['artifact_complete']


@pytest.mark.parametrize('field',['history_path','observation_id','inventory_id'])
def test_tampered_pointer_cannot_qualify_completion(tmp_path,monkeypatch,field):
    args,_,_,_=setup_run(tmp_path,monkeypatch);toast.scrape(args)
    saved=json.loads(args.output.read_text());saved['harvest']['discovery']['final_observation'][field]='missing'
    atomic_json(args.output,saved)
    assert not fleet.harvest_metrics(args.output)['artifact_complete']
