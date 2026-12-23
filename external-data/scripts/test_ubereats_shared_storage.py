"""Third-provider integration: common storage plus Uber Eats' own proof rules."""
import hashlib
import json
import os
from pathlib import Path
from unittest.mock import Mock

import pytest

import menu_capture_storage as storage
import scrape_ubereats_menu as uber
import ubereats_capture as capture
import ubereats_harvest_state as checkpoints
from test_ubereats_capture import run_capture, fixture, URL


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(capture.time, 'sleep', lambda _: None)


def test_existing_json_encoding_and_hash_contract_is_unchanged(tmp_path):
    document = {'name':'jalapeño', 'price':860.4, 'customizationsList':[]}
    # Existing raw-response receipts hash exactly this serialization.
    original = (json.dumps(document, indent=2, ensure_ascii=False, allow_nan=False) + '\n').encode()
    reference = capture.save_json(tmp_path / 'receipt.json', document)
    assert Path(reference['path']).read_bytes() == original
    assert reference['sha256'] == hashlib.sha256(original).hexdigest()
    assert checkpoints.read_artifact(reference) == document


@pytest.mark.parametrize('content', [b'{', b'\xff', b'[]', b'null', b'{"schema_version":1,"scope":[]}'])
@pytest.mark.parametrize('no_resume', [False, True])
def test_damaged_state_stops_before_backend_and_preserves_accepted_menu(tmp_path, monkeypatch, content, no_resume):
    args, client = run_capture(tmp_path, monkeypatch)
    args.no_resume = no_resume
    path = tmp_path / 'pickup/ubereats-harvest-state.json'
    path.parent.mkdir();path.write_bytes(content)
    menu = tmp_path / 'pickup/menu.json';menu.write_text('accepted menu')
    with pytest.raises(storage.CheckpointError):
        uber.scrape(args)
    client.health.assert_not_called();client.open_tab.assert_not_called()
    assert path.read_bytes() == content
    assert menu.read_text() == 'accepted menu'
    assert not checkpoints.harvest_metrics(path, mode='pickup')['artifact_complete']
    with storage.capture_lock(path.parent / 'ubereats-capture.lock'):
        pass


@pytest.mark.parametrize('updates', [
    {'entries':[]}, {'history':{}}, {'complete':'yes'}, {'last_run':[]},
    {'active_batch':[]}, {'active_batch':{'batch_id':'id','selected_keys':[None],'deferred_keys':[]}},
    {'active_batch':{'batch_id':'id','selected_keys':[],'deferred_keys':[{}]}},
    {'scope':{'store_uuid':[],'order_mode':'pickup'}},
])
def test_state_schema_checks_queue_shape_without_replacing_it(tmp_path, updates):
    path = tmp_path / 'state.json'
    document = checkpoints.read_state(path, URL, 'pickup')
    document.update(updates);capture.save_json(path, document)
    original = path.read_bytes()
    with pytest.raises(storage.CheckpointError):
        checkpoints.read_state(path, URL, 'pickup')
    assert not checkpoints.harvest_metrics(path, mode='pickup')['artifact_complete']
    assert path.read_bytes() == original


def test_shared_lock_and_scraper_lock_exclude_each_other_before_backend(tmp_path, monkeypatch):
    args, client = run_capture(tmp_path, monkeypatch)
    with storage.capture_lock(tmp_path / 'pickup/ubereats-capture.lock'):
        with pytest.raises(storage.CaptureLockedError):
            uber.scrape(args)
    client.health.assert_not_called();client.open_tab.assert_not_called()


def test_delivery_can_run_while_pickup_output_is_locked(tmp_path, monkeypatch):
    args, _ = run_capture(tmp_path, monkeypatch, mode='delivery')
    with storage.capture_lock(tmp_path / 'pickup/ubereats-capture.lock'):
        uber.scrape(args)
    assert checkpoints.harvest_metrics(tmp_path / 'delivery/ubereats-harvest-state.json', mode='delivery')['artifact_complete']


def test_lock_covers_raw_receipts_menu_and_evidence_publication(tmp_path, monkeypatch):
    args, client = run_capture(tmp_path, monkeypatch)
    client.screenshot.return_value = b'\x89PNG\r\n'
    original_write = storage.atomic_write
    written = []
    def locked_write(path, content):
        with pytest.raises(storage.CaptureLockedError):
            with storage.capture_lock(tmp_path / 'pickup/ubereats-capture.lock'):
                pass
        written.append(Path(path).name)
        return original_write(path, content)
    monkeypatch.setattr(storage, 'atomic_write', locked_write)
    monkeypatch.setattr(uber, 'atomic_write', locked_write)
    uber.scrape(args)
    assert {'ubereats-harvest-state.json','store-start.json','store-end.json',
            'accepted-discovery.json','menu.json','page.txt','page.png','notes.json'} <= set(written)
    assert any(name.startswith('item-') for name in written)


def test_relative_legacy_item_receipt_still_passes_provider_validation_from_other_cwd(tmp_path, monkeypatch):
    args, _ = run_capture(tmp_path, monkeypatch);uber.scrape(args)
    state = json.loads((tmp_path / 'pickup/ubereats-harvest-state.json').read_bytes())
    menu = json.loads((tmp_path / 'pickup/menu.json').read_bytes())
    item = menu['menu']['sections'][0]['items'][0]
    context = menu['request_context'];key = checkpoints.item_key(context, item)
    entry = state['entries'][key]
    entry['raw_artifact']['path'] = os.path.relpath(entry['raw_artifact']['path'], storage.ROOT)
    monkeypatch.chdir(tmp_path.parent)
    assert checkpoints.reusable_entry(entry, context, item, {(item['section_uuid'], item['subsection_uuid'])}) is not None


@pytest.mark.parametrize('which', ['accepted_discovery', 'accepted_menu', 'page_context'])
def test_valid_hash_on_malformed_publication_is_not_completion(tmp_path, monkeypatch, which):
    args, _ = run_capture(tmp_path, monkeypatch);uber.scrape(args)
    path = tmp_path / 'pickup/ubereats-harvest-state.json'
    state = json.loads(path.read_bytes())
    artifact_name = 'accepted_discovery' if which == 'page_context' else which
    artifact = state[artifact_name]
    data = json.loads(storage.read_artifact(artifact))
    if which == 'accepted_discovery':
        # Compact receipts must reject an injected inline inventory rather
        # than ignoring it while accepting unrelated source evidence.
        data['sections'] = [{'items':[None]}]
    elif which == 'page_context':
        data['context']['query_key'] = []
    else:
        data['extraction_notes'] = 'not a completeness proof'
    state[artifact_name] = capture.save_json(artifact['path'], data)
    capture.save_json(path, state)
    assert not checkpoints.harvest_metrics(path, mode='pickup')['artifact_complete']


def test_mode_verification_uses_shared_native_refresh_before_new_context(monkeypatch):
    query = fixture();client = Mock();client.evaluate.return_value = [query]
    select = Mock();monkeypatch.setattr(capture, 'select_mode', select)
    read = Mock(return_value={'store':'verified'});monkeypatch.setattr(capture, 'read_store', read)
    context, result = capture.verified_context(client, 'tab', URL, 'pickup', Mock())
    client.refresh.assert_called_once_with('tab')
    client._post.assert_not_called()
    assert select.call_count == 2
    assert context['order_mode'] == 'pickup' and result == {'store':'verified'}
