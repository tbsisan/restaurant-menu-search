"""Both providers use safe storage without sharing platform receipt decisions."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

import menu_capture_storage as storage
import spike_doordash_network_capture as dd
import grubhub_harvest_batch as batches
import grubhub_options as options
import orchestrate_doordash_harvests as dd_fleet
import orchestrate_grubhub_harvests as gh_fleet

SCRIPT = Path(__file__).resolve().parents[2] / '.agents/skills/grubhub-menu-scraper-v2/scripts/scrape_grubhub_menu.py'
spec = importlib.util.spec_from_file_location('grubhub_storage_tests', SCRIPT)
gh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gh)
PROXY = {'host':'proxy.test','port':8000,'username':'fixture','password':'fixture'}
URL = 'https://www.grubhub.com/restaurant/test/1'


def grubhub_args(root, **changes):
    values = dict(server='http://fixture', user='test', url=URL, restaurant_slug='test',
                  latitude=42, longitude=-83, output_dir=root, order_mode='delivery')
    values.update(changes)
    return argparse.Namespace(**values)


@pytest.mark.parametrize('content', [b'{', b'\xff', b'[]', b'null',
    b'{"harvest":{"schema_version":2,"selection":[]},"items":[]}',
    b'{"harvest":{"schema_version":2,"selection":{}},"items":["bad"]}',
    b'{"harvest":{"schema_version":2,"selection":{}},"items":[{"item_page_capture":[]}]}'
])
def test_doordash_damaged_resume_is_preserved_before_browser_use(tmp_path, content):
    path = tmp_path / 'harvest.json';path.write_bytes(content)
    client = Mock();client.proxy = PROXY
    with pytest.raises(storage.CheckpointError):
        dd.cmd_harvest(client, argparse.Namespace(output=path))
    client.current_tab.assert_not_called();client.open_tab.assert_not_called()
    client.evaluate.assert_not_called()
    assert path.read_bytes() == content
    # The read-only resume reader reports a rejection, not a successful cache.
    result = dd.load_previous(path, store_url='https://www.doordash.com/store/test-1/',
                              store_id='1', selection={}, selected_items=[])
    assert result[0] == {} and result[1].startswith('checkpoint_')
    assert dd_fleet.harvest_metrics(path)['complete'] is False
    with storage.capture_lock(path.with_suffix('.json.lock')):
        pass


@pytest.mark.parametrize('no_resume', [False, True])
@pytest.mark.parametrize('content', [b'{', b'[]', b'null',
    b'{"schema_version":1,"source_url":"url","entries":[]}'
])
def test_grubhub_damaged_resume_is_preserved_before_browser_use(tmp_path, monkeypatch, content, no_resume):
    path = tmp_path / 'menus/raw/grubhub-options-checkpoint.json'
    path.parent.mkdir(parents=True);path.write_bytes(content)
    client = Mock();client.proxy = PROXY
    monkeypatch.setattr(gh, 'CamoufoxRestClient', lambda *a: client)
    with pytest.raises(storage.CheckpointError):
        gh.scrape(grubhub_args(tmp_path, no_resume=no_resume))
    client.health.assert_not_called();client.open_tab.assert_not_called()
    assert path.read_bytes() == content
    with storage.capture_lock(path.parent / 'grubhub-capture.lock'):
        pass


def test_concurrent_doordash_writer_cannot_reach_browser(tmp_path):
    path = tmp_path / 'harvest.json'
    client = Mock();client.proxy = PROXY
    with storage.capture_lock(path.with_suffix('.json.lock')):
        with pytest.raises(storage.CaptureLockedError):
            dd.cmd_harvest(client, argparse.Namespace(output=path))
        with pytest.raises(storage.CaptureLockedError):
            dd.cmd_items(client, argparse.Namespace(output=path))
    client.current_tab.assert_not_called();client.open_tab.assert_not_called()
    assert not path.exists()


def test_concurrent_grubhub_writer_cannot_reach_browser(tmp_path, monkeypatch):
    client = Mock();client.proxy = PROXY
    monkeypatch.setattr(gh, 'CamoufoxRestClient', lambda *a: client)
    with storage.capture_lock(tmp_path / 'menus/raw/grubhub-capture.lock'):
        with pytest.raises(storage.CaptureLockedError):
            gh.scrape(grubhub_args(tmp_path))
    client.health.assert_not_called();client.open_tab.assert_not_called()


def test_grubhub_pickup_uses_an_independent_lock(tmp_path, monkeypatch):
    client = Mock();client.proxy = PROXY
    monkeypatch.setattr(gh, 'CamoufoxRestClient', lambda *a: client)
    def completed(*args):
        return 'pickup ran'
    monkeypatch.setattr(gh, '_scrape_locked', completed)
    with storage.capture_lock(tmp_path / 'menus/raw/grubhub-capture.lock'):
        assert gh.scrape(grubhub_args(tmp_path, order_mode='pickup')) == 'pickup ran'


@pytest.mark.parametrize('damage', ['changed', 'missing', 'bad_reference'])
def test_grubhub_bad_artifact_becomes_retryable_without_losing_good_entries(tmp_path, damage):
    good = storage.atomic_json(tmp_path / 'good.json', {'item':'1'})
    bad = storage.atomic_json(tmp_path / 'bad.json', {'item':'2'})
    def receipt(artifact):
        return {'status':'captured','option_tree_complete':True,'scope':'all_returned_configurations',
                'option_groups':[],'raw_artifact':artifact}
    entries = {'good':receipt(good), 'bad':receipt(bad)}
    checkpoint = tmp_path / 'checkpoint.json'
    options.write_checkpoint(checkpoint, URL, entries)
    if damage == 'changed':Path(bad['path']).write_text('{}')
    elif damage == 'missing':Path(bad['path']).unlink()
    else:
        entries['bad']['raw_artifact'] = {'path': []}
        options.write_checkpoint(checkpoint, URL, entries)
    original = checkpoint.read_bytes()
    restored = options.read_checkpoint(checkpoint, URL)
    assert options.complete_capture(restored['good'])
    assert not options.complete_capture(restored['bad'])
    assert restored['bad']['status'] == 'failed'
    assert checkpoint.read_bytes() == original


@pytest.mark.parametrize('entry', ['not a receipt', {}, {'status':'captured'},
    {'status':'captured','option_groups':[],'request_context':[]},
    {'status':'captured','option_groups':[],'request_context':{'locationMode':123}}])
def test_grubhub_malformed_entry_is_retryable(tmp_path, entry):
    checkpoint = tmp_path / 'checkpoint.json'
    options.write_checkpoint(checkpoint, URL, {'bad':entry})
    assert not options.complete_capture(options.read_checkpoint(checkpoint, URL)['bad'])


def test_grubhub_legacy_relative_artifact_resumes_from_another_cwd(tmp_path, monkeypatch):
    reference = storage.atomic_json(tmp_path / 'raw/item.json', {})
    reference['path'] = os.path.relpath(reference['path'], storage.ROOT)
    entry = {'status':'captured','option_tree_complete':True,'scope':'all_returned_configurations',
             'option_groups':[],'raw_artifact':reference}
    checkpoint = tmp_path / 'checkpoint.json';options.write_checkpoint(checkpoint, URL, {'key':entry})
    monkeypatch.chdir(tmp_path.parent)
    assert options.complete_capture(options.read_checkpoint(checkpoint, URL)['key'])


@pytest.mark.parametrize('active', [[], {'batch_id':'a','selected':['bad'],'deferred_keys':[]},
    {'batch_id':'a','selected':[{'key':'x','item':{}}],'deferred_keys':[]},
    {'batch_id':'a','selected':[],'deferred_keys':[{}]}])
def test_grubhub_invalid_queue_is_rejected_without_replacing_it(tmp_path, active):
    path = tmp_path / 'batch.json'
    document = {'schema_version':1,'source_url':URL,'order_mode':'delivery',
                'active_batch':active,'history':[],'complete':False}
    storage.atomic_json(path, document);original = path.read_bytes()
    with pytest.raises(storage.CheckpointError):batches.read_batch(path, URL, 'delivery')
    assert path.read_bytes() == original


@pytest.mark.parametrize('content', [b'[]', b'null', b'{', b'\xff',
    b'{"schema_version":1,"source_url":"url","order_mode":"delivery","harvest":"bad","complete":true}'])
def test_fleet_status_rejects_damaged_files_without_mutation(tmp_path, content):
    path = tmp_path / 'state.json';path.write_bytes(content)
    assert not gh_fleet.harvest_metrics(path)['artifact_complete']
    assert not dd_fleet.harvest_metrics(path)['complete']
    assert path.read_bytes() == content
