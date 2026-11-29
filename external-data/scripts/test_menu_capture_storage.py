"""Storage crash safety and cross-process locking; no browser/network work."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

import menu_capture_storage as storage


def test_atomic_json_creates_parents_and_returns_verified_reference(tmp_path):
    path = tmp_path / 'menus' / 'checkpoint.json'
    value = {'schema_version': 1, 'items': ['jalapeño']}
    reference = storage.atomic_json(path, value)
    assert json.loads(storage.read_artifact(reference)) == value
    assert reference['path'] == str(path.resolve())
    assert storage.load_checkpoint(path, schema_version=1, fields={'items': list}) == value
    assert list(path.parent.glob('.*.tmp')) == []


@pytest.mark.parametrize('failure', ['write', 'fsync', 'replace'])
def test_failed_write_preserves_previous_checkpoint_and_cleans_temp(tmp_path, monkeypatch, failure):
    path = tmp_path / 'checkpoint.json'
    storage.atomic_json(path, {'accepted': True})
    previous = path.read_bytes()
    if failure == 'write':
        # An invalid bytes argument fails inside the file write, after opening
        # the temporary file. Serialization failures are covered separately.
        content = object()
    else:
        content = b'{"candidate":true}'
        monkeypatch.setattr(storage.os, failure, lambda *a: (_ for _ in ()).throw(OSError('disk failure')))
    with pytest.raises((TypeError, OSError)):
        storage.atomic_write(path, content)
    assert path.read_bytes() == previous
    assert list(tmp_path.glob('.*.tmp')) == []


@pytest.mark.parametrize('value', [float('nan'), object()])
def test_serialization_failure_never_touches_accepted_file(tmp_path, value):
    path = tmp_path / 'checkpoint.json'
    path.write_text('{"accepted":true}')
    with pytest.raises((TypeError, ValueError)):
        storage.atomic_json(path, value)
    assert path.read_text() == '{"accepted":true}'


def test_concurrent_atomic_writers_cannot_collide_on_a_temp_filename(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    path = tmp_path / 'checkpoint.json'
    values = [{'writer': i, 'payload': 'x' * 10000} for i in range(12)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda value: storage.atomic_json(path, value), values))
    assert storage.load_checkpoint(path) in values
    assert list(tmp_path.glob('.*.tmp')) == []


@pytest.mark.parametrize('content, reason', [
    (b'{"truncated":', 'checkpoint_not_json'),
    (b'\xff', 'checkpoint_not_json'),
    (b'{"price":NaN}', 'checkpoint_not_json'),
    (b'null', 'checkpoint_invalid_schema'),
    (b'[]', 'checkpoint_invalid_schema'),
    (b'{"schema_version":2,"items":[]}', 'checkpoint_invalid_schema'),
    (b'{"schema_version":true,"items":[]}', 'checkpoint_invalid_schema'),
    (b'{"schema_version":1,"items":{}}', 'checkpoint_invalid_schema'),
])
def test_damaged_checkpoint_is_reported_without_reset_or_rename(tmp_path, content, reason):
    path = tmp_path / 'checkpoint.json'
    path.write_bytes(content)
    with pytest.raises(storage.CheckpointError) as caught:
        storage.load_checkpoint(path, schema_version=1, fields={'items': list})
    assert caught.value.reason == reason
    assert 'file left unchanged' in str(caught.value)
    assert path.read_bytes() == content
    assert list(tmp_path.iterdir()) == [path]


def test_missing_and_unreadable_checkpoints_have_distinct_outcomes(tmp_path, monkeypatch):
    path = tmp_path / 'missing.json'
    assert storage.load_checkpoint(path) is None
    assert not path.exists()
    def denied(*a):
        raise PermissionError('denied')
    monkeypatch.setattr(Path, 'read_bytes', denied)
    with pytest.raises(storage.CheckpointError, match='checkpoint_unreadable'):
        storage.load_checkpoint(path)


def test_hash_checks_exact_bytes_and_relative_refs_survive_cwd_change(tmp_path, monkeypatch):
    path = tmp_path / 'raw' / 'item.json'
    body = b'{ "name": "Taco", "options": [] }'
    reference = storage.atomic_write(path, body)
    relative = {**reference, 'path': 'raw/item.json'}
    monkeypatch.chdir(tmp_path.parent)
    assert storage.read_artifact(reference) == body
    assert storage.read_artifact(relative, root=tmp_path) == body
    path.write_bytes(body + b'\n')
    assert not storage.artifact_matches(reference)
    with pytest.raises(ValueError, match='hash mismatch'):
        storage.read_artifact(reference)


@pytest.mark.parametrize('reference', [None, {}, {'path': ''}, {'path': []},
    {'path': '/unused', 'sha256': 'bad'}, {'path': '/unused', 'sha256': 'x' * 64}])
def test_invalid_artifact_refs_are_not_reusable(reference):
    assert not storage.artifact_matches(reference)


def test_missing_and_unreadable_artifacts_are_not_reusable(tmp_path, monkeypatch):
    reference = storage.atomic_json(tmp_path / 'item.json', {})
    def denied(*a):
        raise PermissionError('denied')
    with monkeypatch.context() as patch:
        patch.setattr(Path, 'read_bytes', denied)
        assert not storage.artifact_matches(reference)
    Path(reference['path']).unlink()
    assert not storage.artifact_matches(reference)


def test_capture_lock_excludes_other_processes_and_releases_after_interrupt(tmp_path):
    path = tmp_path / 'capture.lock'
    script = '''import sys
sys.path.insert(0, sys.argv[1])
from menu_capture_storage import capture_lock, CaptureLockedError
try:
    with capture_lock(sys.argv[2]):
        print('acquired')
except CaptureLockedError:
    print('locked')
'''
    def contender():
        return subprocess.run([sys.executable, '-c', script, str(Path(storage.__file__).parent), str(path)],
                              capture_output=True, text=True, check=True, timeout=10).stdout.strip()
    with pytest.raises(KeyboardInterrupt):
        with storage.capture_lock(path):
            assert contender() == 'locked'
            with pytest.raises(storage.CaptureLockedError):
                with storage.capture_lock(path):
                    pytest.fail('Second writer entered')
            raise KeyboardInterrupt()
    assert path.exists()  # Keep the inode; never turn a held lock into a new file.
    assert contender() == 'acquired'
