"""DoorDash adapter/migration boundaries over shared observation storage."""
import copy
import hashlib
import json

import pytest

from test_doordash_harvest import spike as dd
from menu_capture_storage import CheckpointError
from menu_observation_history import inventory_for, item_presence, category_presence, summarize_history


URL = 'https://www.doordash.com/store/test-42/?pickup=true'
ITEMS = [{'item_id':'1','name':'Taco','card_price':'$5','section':'Lunch','sections':['Lunch']},
         {'item_id':'2','name':'Steak','card_price':'$20','section':'Dinner','sections':['Dinner']}]


def record(path, **changes):
    options = dict(store_url=URL, store_id='42', items=ITEMS,
        discovery={'status':'complete','stop_reason':'bottom_stable'},
        started_at='2026-11-14T16:00:00Z', observed_at='2026-11-14T16:01:00Z', timezone='America/Detroit')
    options.update(changes)
    return dd.update_discovery_history(path, **options)


def legacy():
    snapshots = [dd.discovery_snapshot(ITEMS, {'status':'complete','stop_reason':'bottom_stable'}, '2026-09-14T16:00:00Z'),
                 dd.discovery_snapshot(ITEMS[1:], {'status':'complete','stop_reason':'bottom_stable'}, '2026-09-14T17:00:00Z')]
    return {'schema_version':1,'source_url':URL,'store_id':'42','snapshots':snapshots,
        'items':{'1':{'first_seen_at':'2026-09-14T16:00:00Z','name':'Taco','card_price':'$5'}},
        'categories':{'Lunch':{'first_seen_at':'2026-09-14T16:00:00Z'}}}


def test_legacy_reader_does_not_rewrite_and_upgrade_preserves_exact_original(tmp_path):
    path = tmp_path/'capture.discovery-history.json'
    original = (json.dumps(legacy(),indent=3)+'\n').encode()
    path.write_bytes(original)
    projected = dd.read_discovery_history(path)
    assert path.read_bytes() == original and not list(tmp_path.glob('*.legacy-*'))
    assert len(projected['snapshots']) == 2
    assert projected['snapshots'][0]['timezone'] is None
    assert projected['snapshots'][0]['local_started_at'] is None
    assert item_presence(projected,projected['snapshots'][0],'1') == 'present'
    assert item_presence(projected,projected['snapshots'][1],'1') == 'unknown'

    updated = record(path)
    assert len(updated['snapshots']) == 3 and updated['schema_version'] == 2
    archive = updated['legacy_artifact']
    from pathlib import Path
    assert Path(archive['path']).read_bytes() == original
    assert archive['sha256'] == hashlib.sha256(original).hexdigest()
    assert inventory_for(updated,updated['snapshots'][0])['items']['1']['fields'] == {}
    # The v1 summary's last known price cannot become a fabricated old price.
    assert inventory_for(updated,updated['snapshots'][-1])['items']['1']['fields']['card_price'] == '$5'
    assert summarize_history(updated)['items']['1']['first_seen_at'] == '2026-09-14T16:00:00Z'
    record(path)
    assert len(list(tmp_path.glob('*.legacy-*'))) == 1
    assert dd.read_discovery_history(path)['legacy_artifact'] == archive


@pytest.mark.parametrize('damage',['scope','graph','timestamp','version'])
def test_bad_legacy_history_is_not_overwritten_or_archived(tmp_path, damage):
    document = legacy()
    if damage=='scope': document['source_url'] = URL.replace('pickup=true','pickup=false')
    elif damage=='graph': document['snapshots'][0]['categories']['Lunch'] = ['missing']
    elif damage=='timestamp': document['snapshots'][0]['observed_at'] = 'unknown'
    else: document['schema_version'] = 99
    path = tmp_path/'history.json';path.write_text(json.dumps(document))
    original = path.read_bytes()
    with pytest.raises(CheckpointError): record(path)
    assert path.read_bytes() == original and not list(tmp_path.glob('*.legacy-*'))


def test_doordash_warnings_keep_sightings_without_claiming_absence(tmp_path):
    path = tmp_path/'history.json'
    result = record(path, discovery={'status':'complete','stop_reason':'bottom_stable',
        'traversal':{'overlap_review_required':True,'overlap_gaps':[{'reason':'no_overlap_bridge'}]}})
    row = result['snapshots'][-1]
    assert row['complete'] and not row['absence_supported']
    assert row['diagnostics']['overlap_gaps'] == [{'reason':'no_overlap_bridge'}]
    assert item_presence(result,row,'1') == 'present' and item_presence(result,row,'missing') == 'unknown'
    assert row['context']['schedule_kind'] == 'unverified'
    assert row['context']['timezone_evidence'] == 'configured'
    assert row['local_finished_at'] == '2026-11-14T11:01:00-05:00'
    result = record(path,items=ITEMS[1:])
    row = result['snapshots'][-1]
    assert item_presence(result,row,'1') == 'absent'
    assert category_presence(result,row,'Lunch') == 'absent'


def test_unknown_category_and_mismatched_collection_mode(tmp_path):
    path = tmp_path/'history.json'
    result = record(path,items=[{'item_id':'1','name':'Uncategorized'}])
    assert result['snapshots'][-1]['warnings'] == ['unknown_category_membership']
    original = path.read_bytes()
    with pytest.raises(ValueError,match='collection URL'):
        record(path,discovery={'status':'complete','collection_state':{'url':URL.replace('pickup=true','pickup=false')}})
    assert path.read_bytes() == original


def test_transient_rating_or_item_receipt_changes_do_not_duplicate_inventory(tmp_path):
    path = tmp_path/'history.json'
    record(path)
    items = copy.deepcopy(ITEMS)
    items[0].update(first_seen_at='old',last_seen_at='new',like_review_count=123,item_page={'large':'tree'})
    result = record(path,items=items)
    assert len(result['inventories']) == 1 and len(result['snapshots']) == 2
