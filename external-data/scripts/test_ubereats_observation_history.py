"""Uber Eats observational history and compact receipt integration, offline."""
import copy
import json
import uuid
from pathlib import Path

import pytest
import requests

import scrape_ubereats_menu as uber
import ubereats_capture as capture
import ubereats_harvest_state as checkpoints
import ubereats_observation_history as observations
from menu_capture_storage import atomic_json, read_artifact, CheckpointError
from menu_observation_history import read_history, inventory_for, item_presence
from test_ubereats_capture import URL, tiny_store, run_capture


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(uber.time,'sleep',lambda *_:None)


def record(directory,*,query=None,complete=True,warnings=(),stamp='2026-11-14T16:00:00Z'):
    query=copy.deepcopy(query or tiny_store())
    context=capture.bootstrap_context([query],query['data']['uuid'],'pickup')
    sections,_=capture.inventory(query['data'],'pickup')
    folder=directory/'raw'/uuid.uuid4().hex
    source={'endpoint':'getStoreV1','request_body':context['request_body'],
            'response':{'http_status':200,'body':{'status':'success','data':query['data']}}}
    reference=atomic_json(folder/'store-start.json',source)
    pointer=observations.record_discovery(directory,URL,context,sections,started_at=stamp,
        finished_at=stamp,timezone='America/Detroit',complete=complete,stop_reason='test',warnings=warnings,
        observation_id=uuid.uuid4().hex)
    document={'schema_version':2,'source_url':URL,'context':context,'complete':complete,
        'observation':pointer,'observed_at':stamp,'store_start':reference,'store_end':reference}
    return atomic_json(folder/'discovery.json',document),sections,context


def test_repeated_workers_share_inventory_without_duplicating_sections_in_receipts(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch)
    uber.scrape(args)
    args,_=run_capture(tmp_path,monkeypatch)
    uber.scrape(args)
    directory=tmp_path/'pickup';history=read_history(observations.history_path(directory))
    assert len(history['snapshots'])==2 and len(history['inventories'])==1
    state=json.loads((directory/'ubereats-harvest-state.json').read_text())
    compact=json.loads(read_artifact(state['accepted_discovery']))
    assert compact['schema_version']==2 and 'sections' not in compact
    restored=observations.read_discovery(state['accepted_discovery'],require_latest=True)
    assert sum(len(s['items']) for s in restored['sections'])==2
    row=history['snapshots'][-1]
    assert row['absence_supported']
    assert row['context']['order_time']==restored['context']['request_body']['time']
    assert row['context']['timezone_evidence']=='configured'
    menu=json.loads((directory/'menu.json').read_text())
    assert menu['extraction_notes']['observation']==compact['observation']
    assert checkpoints.harvest_metrics(directory/'ubereats-harvest-state.json',mode='pickup')['artifact_complete']


def test_disappearance_return_and_availability_are_distinct_source_observations(tmp_path):
    record(tmp_path)
    query=tiny_store()
    data=next(iter(query['data']['catalogSectionsMap'].values()))[0]['payload']['standardItemsPayload']
    absent=data['catalogItems'].pop()
    record(tmp_path,query=query)
    query=tiny_store()
    item=next(iter(query['data']['catalogSectionsMap'].values()))[0]['payload']['standardItemsPayload']['catalogItems'][-1]
    item.update(isAvailable=False,isSoldOut=True)
    record(tmp_path,query=query)
    record(tmp_path)
    history=read_history(observations.history_path(tmp_path))
    assert len(history['inventories'])==3
    assert [item_presence(history,row,absent['uuid']) for row in history['snapshots']]==['present','absent','present','present']
    returned=inventory_for(history,history['snapshots'][2])['items'][absent['uuid']]
    assert returned['fields']['is_available'] is False and returned['fields']['is_sold_out'] is True
    assert history['snapshots'][0]['inventory_id']==history['snapshots'][3]['inventory_id']


def test_native_item_memberships_preserve_menu_and_subsection_identity(tmp_path):
    query=tiny_store();sections,_=capture.inventory(query['data'],'pickup')
    other=copy.deepcopy(sections[0]);other['menu_uuid']='other-menu'
    for item in other['items']:item['section_uuid']='other-menu'
    items,categories,conflicts=observations.project_inventory(sections+[other])
    assert len(items)==2 and len(categories)==2 and not conflicts
    assert all(len(item['category_ids'])==2 for item in items)
    assert {tuple(json.loads(key)) for key in categories}=={
        (sections[0]['menu_uuid'],sections[0]['platform_section_id']),('other-menu',other['platform_section_id'])}
    other['items'][0]['price_minor_units']+=100
    _,_,conflicts=observations.project_inventory(sections+[other])
    assert conflicts==[other['items'][0]['platform_item_id']]


@pytest.mark.parametrize('warning',['dom_coverage_incomplete','overlap_review_required'])
def test_uncertain_observations_keep_api_sightings_without_absence(tmp_path,warning):
    record(tmp_path,warnings=[warning])
    history=read_history(observations.history_path(tmp_path));row=history['snapshots'][-1]
    assert not row['absence_supported'] and item_presence(history,row,'missing')=='unknown'
    assert len(inventory_for(history,row)['items'])==2


@pytest.mark.parametrize('options', [{'no_options':True},{'incremental_mean_per_section':100}])
def test_inventory_only_and_batch_paths_use_same_history(tmp_path,monkeypatch,options):
    args,_=run_capture(tmp_path,monkeypatch)
    for key,value in options.items():setattr(args,key,value)
    uber.scrape(args)
    history=read_history(observations.history_path(tmp_path/'pickup'))
    assert len(history['snapshots'])==1 and history['snapshots'][0]['complete']


@pytest.mark.parametrize('failure',[KeyboardInterrupt(),requests.ConnectionError('lost browser')])
def test_interrupted_dom_discovery_keeps_api_sightings_and_old_accepted_output(tmp_path,monkeypatch,failure):
    args,_=run_capture(tmp_path,monkeypatch);uber.scrape(args)
    directory=tmp_path/'pickup';path=directory/'ubereats-harvest-state.json'
    before=json.loads(path.read_text());menu=(directory/'menu.json').read_bytes()
    args,client=run_capture(tmp_path,monkeypatch);base=client.evaluate.side_effect;reads=[]
    def evaluate(tab,js):
        if js==uber.EXTRACT_RATINGS_JS:
            reads.append(1)
            if len(reads)==2:raise failure
        return base(tab,js)
    client.evaluate.side_effect=evaluate
    with pytest.raises(type(failure)):uber.scrape(args)
    history=read_history(observations.history_path(directory));row=history['snapshots'][-1]
    assert len(history['snapshots'])==2 and not row['complete'] and not row['absence_supported']
    assert len(inventory_for(history,row)['items'])==2  # API sightings, not a claim both cards were mounted.
    after=json.loads(path.read_text())
    assert after['accepted_discovery']==before['accepted_discovery'] and after['latest_discovery']!=before['accepted_discovery']
    assert (directory/'menu.json').read_bytes()==menu
    assert not checkpoints.harvest_metrics(path,mode='pickup')['artifact_complete']


def test_interrupted_details_keep_complete_discovery_and_successful_receipt(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch);base=capture.capture_options;calls=[]
    def options(*args):
        calls.append(1)
        if len(calls)==2:raise KeyboardInterrupt()
        return base(*args)
    monkeypatch.setattr(capture,'capture_options',options)
    with pytest.raises(KeyboardInterrupt):uber.scrape(args)
    directory=tmp_path/'pickup';history=read_history(observations.history_path(directory))
    assert history['snapshots'][-1]['complete'] and history['snapshots'][-1]['absence_supported']
    state=json.loads((directory/'ubereats-harvest-state.json').read_text())
    assert len(state['entries'])==1
    metrics=checkpoints.harvest_metrics(directory/'ubereats-harvest-state.json',mode='pickup')
    assert metrics['successful']==1 and not metrics['artifact_complete']


def test_final_catalog_change_is_another_uncertain_observation(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch,changing=True)
    with pytest.raises(RuntimeError,match='changed'):uber.scrape(args)
    directory=tmp_path/'pickup';history=read_history(observations.history_path(directory))
    assert len(history['snapshots'])==len(history['inventories'])==2
    assert history['snapshots'][0]['complete'] and not history['snapshots'][1]['complete']
    assert 'inventory_changed_after_discovery' in history['snapshots'][1]['warnings']
    metrics=checkpoints.harvest_metrics(directory/'ubereats-harvest-state.json',mode='pickup')
    assert metrics['successful']==1 and not metrics['artifact_complete']


def test_native_modes_have_separate_history_files(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch,mode='pickup');uber.scrape(args)
    args,_=run_capture(tmp_path,monkeypatch,mode='delivery');uber.scrape(args)
    for mode in ('pickup','delivery'):
        history=read_history(observations.history_path(tmp_path/mode))
        assert history['scope']['order_mode']==mode and len(history['snapshots'])==1


def test_damaged_history_and_backend_failure_cannot_hide_new_attempt(tmp_path,monkeypatch):
    args,_=run_capture(tmp_path,monkeypatch);uber.scrape(args)
    args,client=run_capture(tmp_path,monkeypatch);client.health.return_value=False
    with pytest.raises(RuntimeError,match='unavailable'):uber.scrape(args)
    path=tmp_path/'pickup/ubereats-harvest-state.json'
    assert not json.loads(path.read_text())['complete']
    assert not checkpoints.harvest_metrics(path,mode='pickup')['artifact_complete']
    client.health.reset_mock()
    history=observations.history_path(path.parent);history.write_text('{bad')
    with pytest.raises(CheckpointError):uber.scrape(args)
    client.health.assert_not_called();client.open_tab.assert_not_called()
    assert history.read_text()=='{bad'


@pytest.mark.parametrize('damage',['context','inventory','source','inline_sections'])
def test_compact_receipt_rejects_forged_context_inventory_or_source(tmp_path,damage):
    reference,_,_=record(tmp_path);document=json.loads(read_artifact(reference))
    if damage=='context':document['context']['query_key']=[]
    elif damage=='inventory':document['observation']['inventory_id']='0'*64
    elif damage=='inline_sections':document['sections']=[]
    else:
        source=json.loads(read_artifact(document['store_start']))
        data=source['response']['body']['data']
        next(iter(data['catalogSectionsMap'].values()))[0]['payload']['standardItemsPayload']['catalogItems'][0]['price']+=1
        document['store_start']=atomic_json(tmp_path/'forged-store.json',source)
    forged=atomic_json(tmp_path/'forged.json',document)
    with pytest.raises(ValueError):observations.read_discovery(forged)


def test_missing_history_with_compact_receipts_stops_instead_of_resetting(tmp_path):
    record(tmp_path);observations.history_path(tmp_path).unlink()
    with pytest.raises(CheckpointError,match='history_missing'):
        observations.prepare_history(tmp_path,URL,'pickup')
    assert not observations.history_path(tmp_path).exists()


@pytest.mark.parametrize('dated',[True,False])
def test_legacy_full_discoveries_preserve_originals_and_unknown_timing(tmp_path,dated):
    query=tiny_store();context=capture.bootstrap_context([query],query['data']['uuid'],'pickup')
    sections,_=capture.inventory(query['data'],'pickup')
    legacy={'complete':True,'context':context,'sections':sections}
    if dated:legacy['observed_at']='2026-11-09T16:41:40.652568Z'
    path=tmp_path/'raw/imported/accepted-discovery.json';reference=atomic_json(path,legacy)
    original=path.read_bytes()
    assert observations.read_discovery(reference)['sections']==sections
    history=observations.prepare_history(tmp_path,URL,'pickup')
    assert path.read_bytes()==original
    if dated:
        assert history['snapshots'][0]['timezone'] is None and not history['snapshots'][0]['absence_supported']
        assert history['snapshots'][0]['diagnostics']['timestamp_basis']=='saved_observation'
    else:
        assert not history['snapshots'] and history['undated_legacy_artifacts']==[reference]


def test_legacy_capture_start_is_provenance_not_an_invented_observation_time(tmp_path):
    query=tiny_store();context=capture.bootstrap_context([query],query['data']['uuid'],'pickup')
    sections,_=capture.inventory(query['data'],'pickup')
    legacy={'complete':True,'context':context,'sections':sections,'original_capture_id':'20261109T164140652568Z'}
    reference=atomic_json(tmp_path/'raw/imported/accepted-discovery.json',legacy)
    history=observations.prepare_history(tmp_path,URL,'pickup')
    assert not history['snapshots']
    provenance=history['undated_legacy_artifacts'][0]
    assert provenance['sha256']==reference['sha256']
    assert provenance['capture_started_at']=='2026-11-09T16:41:40.652568+00:00'
    assert provenance['timestamp_basis']=='capture_start_only'
