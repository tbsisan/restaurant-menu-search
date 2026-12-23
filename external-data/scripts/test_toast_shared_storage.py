"""Toast storage boundaries, exercised offline through the real capture loop."""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

import menu_capture_storage as storage
import toast_capture_storage as state
from test_toast_graphql_integration import setup_run, toast, URL
from test_toast_harvest_orchestrator import orchestrator


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    monkeypatch.setattr(toast.time, 'sleep', lambda _: None)


BAD_CHECKPOINTS = [
    b'{', b'[]', b'null', b'\xff', b'{"result": [], "extra": NaN}',
    b'{"result": {}}', b'{"result": [null]}',
    b'{"result": [{"item_id": []}]}', b'{"result": [], "complete": "true"}',
    b'{"result": [], "options_captured": null}', b'{"result": [], "harvest": []}',
    b'{"result": [], "harvest": {"selection": []}}',
    b'{"result": [], "harvest": {"selection": {"active_batch_item_ids": "one"}}}',
    b'{"result": [], "harvest": {"selection": {"active_batch_seed": true}}}',
    b'{"result": [], "harvest": {"modal_failures": {"terminal_item_ids": [1]}}}',
    b'{"schema_version": 99, "result": []}', b'{"schema_version": true, "result": []}',
    b'{"schema_version": 1, "result": []}',
    b'{"source_url": "https://another-restaurant.test/order", "result": []}',
]


@pytest.mark.parametrize('content', BAD_CHECKPOINTS)
@pytest.mark.parametrize('mode', ['resume', 'no-resume', 'no-options'])
def test_bad_checkpoint_never_contacts_browser_or_overwrites_file(tmp_path, monkeypatch, content, mode):
    args, _, clients, _ = setup_run(tmp_path, monkeypatch)
    args.resume = mode != 'no-resume'
    args.no_options = mode == 'no-options'
    args.output.write_bytes(content)
    with pytest.raises(storage.CheckpointError):
        toast.scrape(args)
    assert args.output.read_bytes() == content
    clients[0].health.assert_not_called()
    clients[0].open_tab.assert_not_called()
    clients[0].close_tab.assert_not_called()
    # The error released the lock even though it happened before browser work.
    with storage.capture_lock(state.checkpoint_lock_path(args.output)):
        pass


def assert_locked(path):
    with pytest.raises(storage.CaptureLockedError):
        with storage.capture_lock(state.checkpoint_lock_path(path)):
            pytest.fail('capture lock was not held')


def test_lock_spans_details_cleanup_and_final_publication(tmp_path, monkeypatch):
    args, _, clients, _ = setup_run(tmp_path, monkeypatch)
    original_write = toast.write_checkpoint
    original_capture = toast.capture_item_options
    writes = []

    def write(*a, **kw):
        assert_locked(args.output)
        writes.append(kw['complete'])
        clients[0].close_tab.side_effect = lambda *_: assert_locked(args.output)
        return original_write(*a, **kw)

    def capture(*a, **kw):
        assert_locked(args.output)
        return original_capture(*a, **kw)

    monkeypatch.setattr(toast, 'write_checkpoint', write)
    monkeypatch.setattr(toast, 'capture_item_options', capture)
    toast.scrape(args)
    assert writes[0] is False and writes[-1] is True
    with storage.capture_lock(state.checkpoint_lock_path(args.output)):
        pass


def test_symlink_alias_and_separate_process_cannot_bypass_capture_lock(tmp_path, monkeypatch):
    args, _, clients, _ = setup_run(tmp_path, monkeypatch)
    args.output.write_text(json.dumps({'source_url': URL, 'result': []}))
    canonical = args.output
    alias = tmp_path / 'alias.json'
    alias.symlink_to(canonical)
    args.output = alias
    with storage.capture_lock(state.checkpoint_lock_path(canonical)):
        with pytest.raises(storage.CaptureLockedError):
            toast.scrape(args)
        probe = subprocess.run([
            sys.executable, '-c',
            'import sys; sys.path.insert(0, sys.argv[1]); '
            'from menu_capture_storage import capture_lock; '
            'from toast_capture_storage import checkpoint_lock_path; '
            'with_lock = capture_lock(checkpoint_lock_path(sys.argv[2])); with_lock.__enter__()',
            str(Path(toast.__file__).parent), str(alias),
        ], capture_output=True, text=True, timeout=10)
        assert probe.returncode != 0 and 'CaptureLockedError' in probe.stderr
    clients[0].health.assert_not_called()
    clients[0].close_tab.assert_not_called()
    assert json.loads(canonical.read_text()) == {'source_url': URL, 'result': []}


def test_interrupt_keeps_exact_batch_and_releases_lock(tmp_path, monkeypatch):
    args, items, clients, _ = setup_run(tmp_path, monkeypatch)
    original_capture = toast.capture_item_options
    calls = []

    def interrupted(*a, **kw):
        calls.append(a[2]['item_id'])
        if len(calls) == 2:
            raise KeyboardInterrupt
        return original_capture(*a, **kw)

    monkeypatch.setattr(toast, 'capture_item_options', interrupted)
    with pytest.raises(KeyboardInterrupt):
        toast.scrape(args)
    saved = state.read_toast_checkpoint(args.output, source_url=URL)
    assert not saved['complete']
    clients[0].close_tab.assert_called_once_with('tab')
    with storage.capture_lock(state.checkpoint_lock_path(args.output)):
        pass
    monkeypatch.setattr(toast, 'capture_item_options', original_capture)
    toast.scrape(args)
    resumed = state.read_toast_checkpoint(args.output, source_url=URL)
    assert resumed['complete'] and clients[1].api_items == [items[1]['item_id']]
    assert resumed['harvest']['selection'] == saved['harvest']['selection']


@pytest.mark.parametrize('damage', ['missing', 'changed', 'bad-reference'])
def test_bad_individual_receipt_refetches_only_affected_item(tmp_path, monkeypatch, damage):
    args, items, clients, _ = setup_run(tmp_path, monkeypatch)
    toast.scrape(args)
    document = state.read_toast_checkpoint(args.output)
    entry = document['result'][0]
    reference = entry['option_raw_artifact']
    receipt = Path(reference['path'])
    if damage == 'missing':
        receipt.unlink()
    elif damage == 'changed':
        receipt.write_bytes(b'changed')
    else:
        # Raw reference/receipt validation stays with Toast's API adapter.
        for duplicate in document['result']:
            if duplicate['item_id'] == entry['item_id']:
                duplicate['option_raw_artifact'] = {'path': [], 'sha256': 'bad'}
        storage.atomic_json(args.output, document)
    toast.scrape(args)
    assert clients[1].api_items == [items[0]['item_id']]
    assert state.read_toast_checkpoint(args.output)['complete']


def test_checkpoint_write_returns_verified_hash_and_failed_serialization_preserves_previous(tmp_path):
    path = tmp_path / 'toast.json'
    reference = toast.write_checkpoint(path, URL, URL, [], False)
    original = path.read_bytes()
    assert reference == {'path': str(path.resolve()), 'sha256': hashlib.sha256(original).hexdigest()}
    assert storage.read_artifact(reference) == original
    assert json.loads(original)['schema_version'] == state.SCHEMA_VERSION
    with pytest.raises(ValueError):
        toast.write_checkpoint(path, URL, URL, [{'price': float('nan')}], False)
    assert path.read_bytes() == original
    assert not list(tmp_path.glob('.*.tmp'))


@pytest.mark.parametrize('content', BAD_CHECKPOINTS[:-1])
def test_fleet_reads_damaged_checkpoints_as_incomplete_without_mutation(tmp_path, content):
    path = tmp_path / 'toast.json'
    path.write_bytes(content)
    metrics = orchestrator.harvest_metrics(path)
    assert not metrics['artifact_complete'] and metrics['checkpoint_error']
    target = orchestrator.ToastTarget('Example', 'Detroit', URL)
    assert orchestrator.compatible_artifacts(tmp_path, target) == []
    assert path.read_bytes() == content


def test_fleet_storage_refusal_does_not_penalize_proxy_or_close_other_tabs(tmp_path, monkeypatch):
    path = tmp_path / 'toast.json'
    path.write_bytes(b'{')
    done = tmp_path / 'nested' / 'done.json'
    target = orchestrator.ToastTarget('Example', 'Detroit', URL)
    resolve = Mock(side_effect=AssertionError('must not resolve route'))
    close = Mock(side_effect=AssertionError('must not close another capture tab'))
    monkeypatch.setattr(orchestrator, 'resolve_profile', resolve)
    monkeypatch.setattr(orchestrator, 'close_current_tab_only', close)
    args = argparse.Namespace(target_json=json.dumps(target.__dict__), profile_id=['test'],
                              output=path, done_file=done)
    assert orchestrator.worker(args) == state.STORAGE_ERROR_EXIT_CODE
    report = json.loads(done.read_text())
    assert report['metrics']['local_storage_error']
    assert report['metrics']['checkpoint_error'] == 'checkpoint_not_json'
    assert not report['unproductive'] and path.read_bytes() == b'{'
    resolve.assert_not_called()
    close.assert_not_called()


def test_fleet_lock_refusal_after_route_setup_does_not_close_running_capture(tmp_path, monkeypatch):
    path = tmp_path / 'toast.json'
    toast.write_checkpoint(path, URL, URL, [], False)
    config = tmp_path / 'config.json'
    config.write_text('{}')
    target = orchestrator.ToastTarget('Example', 'Detroit', URL)
    monkeypatch.setattr(orchestrator, 'load_export_file', lambda _: {})
    monkeypatch.setattr(orchestrator, 'resolve_profile', lambda *a: {
        'CAMOFOX_PROXY_HOST': 'fixture', 'CAMOFOX_PROXY_PORT': '8000',
        'CAMOFOX_PROXY_USERNAME': 'fixture', 'CAMOFOX_PROXY_PASSWORD': 'fixture',
    })
    process = Mock(return_value=argparse.Namespace(returncode=state.STORAGE_ERROR_EXIT_CODE))
    monkeypatch.setattr(orchestrator.subprocess, 'run', process)
    close = Mock()
    monkeypatch.setattr(orchestrator, 'close_current_tab_only', close)
    args = argparse.Namespace(target_json=json.dumps(target.__dict__), profile_id=['test'],
                              output=path, done_file=tmp_path/'done.json', pool=config,
                              profile_map=config, secrets=config, mean_per_section=1, pacing='fast')
    assert orchestrator.worker(args) == state.STORAGE_ERROR_EXIT_CODE
    process.assert_called_once()
    close.assert_not_called()
    report = json.loads(args.done_file.read_text())
    assert report['metrics']['local_storage_error'] and not report['unproductive']


def test_cli_reports_checkpoint_error_without_traceback(tmp_path, monkeypatch, capsys):
    args, _, clients, _ = setup_run(tmp_path, monkeypatch)
    args.output.write_bytes(b'{')
    monkeypatch.setattr(sys, 'argv', [toast.__file__, URL, str(args.output), '--no-resume'])
    with pytest.raises(SystemExit) as error:
        toast.main()
    assert error.value.code == state.STORAGE_ERROR_EXIT_CODE
    assert 'file left unchanged' in capsys.readouterr().err
    clients[0].health.assert_not_called()
    assert args.output.read_bytes() == b'{'


def test_cli_does_not_classify_browser_request_errors_as_disk_errors(monkeypatch):
    monkeypatch.setattr(sys, 'argv', [toast.__file__, URL, 'unused.json'])
    monkeypatch.setattr(toast, 'scrape', Mock(side_effect=toast.requests.ConnectionError('fixture')))
    with pytest.raises(toast.requests.ConnectionError):
        toast.main()


def test_parser_rejects_damage_and_preserves_existing_output(tmp_path):
    source = tmp_path / 'raw.json'
    output = tmp_path / 'parsed.json'
    source.write_bytes(b'{"complete": true, "result": [null]}')
    output.write_bytes(b'previous parsed menu')
    result = subprocess.run([
        sys.executable, str(Path(toast.__file__).with_name('parse_toast_menu.py')), str(source), str(output),
    ], capture_output=True, text=True, timeout=10)
    assert result.returncode != 0 and 'checkpoint_invalid_schema' in result.stderr
    assert output.read_bytes() == b'previous parsed menu'
