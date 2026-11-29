"""File storage for capture workers; platform receipt rules stay with scrapers."""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import tempfile
from typing import Any

ROOT = Path(__file__).resolve().parents[2]


class CheckpointError(ValueError):
    """A checkpoint is present but cannot safely be resumed or overwritten."""

    def __init__(self, path, reason, detail=''):
        self.reason = reason
        super().__init__(f'{reason}: {path}' + (f' ({detail})' if detail else '') +
                         '; file left unchanged. Repair it or use a new output path.')


class CaptureLockedError(RuntimeError):
    pass


def atomic_write(path, content: bytes) -> dict:
    """Replace one file atomically, flushing data and directory before returning.

    Unique sibling temporary files avoid collisions. The caller must hold a
    capture lock across read/modify/write operations involving multiple files.
    """
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f'.{path.name}.',
                                         suffix='.tmp', delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return {'path': str(path), 'sha256': hashlib.sha256(content).hexdigest()}


def atomic_json(path, value: Any) -> dict:
    content = json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + '\n'
    return atomic_write(path, content.encode('utf-8'))


def validate_object(value, *, schema_version=None, fields=None) -> dict:
    """Check object/version/field types; source identity and receipts are separate."""
    if not isinstance(value, dict):
        raise ValueError('expected a JSON object')
    if schema_version is not None and (type(value.get('schema_version')) is not int or
                                       value['schema_version'] != schema_version):
        raise ValueError('schema version mismatch')
    for name, expected in (fields or {}).items():
        if name not in value or not isinstance(value[name], expected):
            raise ValueError(f'missing or invalid field: {name}')
    return value


def _reject_constant(value):
    raise ValueError('non-finite JSON number')


def load_checkpoint(path, *, schema_version=None, fields=None) -> dict | None:
    """Missing means new work; damaged files raise and are never reset/renamed."""
    path = Path(path)
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise CheckpointError(path, 'checkpoint_unreadable') from exc
    try:
        value = json.loads(content, parse_constant=_reject_constant)
    except (ValueError, UnicodeError) as exc:
        raise CheckpointError(path, 'checkpoint_not_json') from exc
    try:
        return validate_object(value, schema_version=schema_version, fields=fields)
    except ValueError as exc:
        raise CheckpointError(path, 'checkpoint_invalid_schema', str(exc)) from exc


def read_artifact(reference, *, root=ROOT) -> bytes:
    """Verify saved bytes. Legacy relative references resolve against the project."""
    if not isinstance(reference, dict) or not isinstance(reference.get('path'), str) or not reference['path']:
        raise ValueError('Invalid artifact path')
    digest = reference.get('sha256')
    if not isinstance(digest, str) or len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
        raise ValueError('Invalid artifact hash')
    path = Path(reference['path'])
    if not path.is_absolute():
        path = Path(root) / path
    content = path.read_bytes()
    if hashlib.sha256(content).hexdigest() != digest:
        raise ValueError('Artifact hash mismatch')
    return content


def artifact_matches(reference, *, root=ROOT) -> bool:
    try:
        read_artifact(reference, root=root)
        return True
    except (OSError, ValueError):
        return False


@contextlib.contextmanager
def capture_lock(path):
    """Fail immediately if another writer owns this capture; never unlink locks."""
    path = Path(path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CaptureLockedError(f'Another capture owns {path}') from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
