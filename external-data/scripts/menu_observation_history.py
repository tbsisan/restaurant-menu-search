"""Provider-neutral discovery history, independent of detail queues and databases.

Keep every observation time, but store identical normalized inventories once.
An observation covers a discovery window, not continuous availability. Only a
complete, nonempty, warning-free observation supports absence in its context.
Provider adapters own identity, extraction, completeness and warning decisions.
"""
from __future__ import annotations

import copy
from datetime import datetime, timezone as utc_timezone
import hashlib
import json
from pathlib import Path
import uuid
from zoneinfo import ZoneInfo

from menu_capture_storage import atomic_json, atomic_write, capture_lock, load_checkpoint, CheckpointError

VERSION = 2


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError('Expected nonempty text')
    return value


def _instant(value):
    parsed = datetime.fromisoformat(_text(value).replace('Z', '+00:00'))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError('Observation timestamps must have an offset')
    return parsed.astimezone(utc_timezone.utc)


def _stamp(value):
    return _instant(value).isoformat().replace('+00:00', 'Z')


def _scope(value):
    if not isinstance(value, dict) or set(value) != {'provider', 'restaurant_id', 'source_url', 'order_mode'}:
        raise ValueError('Invalid observation scope')
    for field in value.values():
        _text(field)
    return copy.deepcopy(value)


def new_history(scope):
    return {'schema_version': VERSION, 'scope': _scope(scope), 'inventories': {}, 'snapshots': []}


def normalize_inventory(items, categories):
    """Small card fields only; never duplicate option trees or raw documents.

    Categories are native ID -> label (labels can serve as IDs when a provider
    has no native IDs). Items have item_id, category_ids and optional scalar
    fields such as name, description or price_text. Ordering is not identity.
    """
    if not isinstance(categories, dict) or not isinstance(items, list):
        raise ValueError('Invalid inventory containers')
    labels = {_text(key): _text(value) for key, value in sorted(categories.items())}
    normalized = {}
    for item in items:
        if not isinstance(item, dict) or set(item) - {'item_id', 'category_ids', 'fields'}:
            raise ValueError('Invalid observation item')
        key = _text(item.get('item_id'))
        memberships = item.get('category_ids')
        fields = item.get('fields', {})
        if not isinstance(memberships, list) or not isinstance(fields, dict):
            raise ValueError('Invalid observation item fields')
        for category in memberships:
            if _text(category) not in labels:
                raise ValueError('Unresolved observation category')
        for name, value in fields.items():
            _text(name)
            if value is not None and not isinstance(value, (str, int, float, bool)):
                raise ValueError('Card fields must be JSON scalars')
        record = {'category_ids': sorted(set(memberships)), 'fields': copy.deepcopy(fields)}
        if key in normalized and normalized[key] != record:
            raise ValueError('Conflicting duplicate observation item')
        normalized[key] = record
    result = {'items': dict(sorted(normalized.items())), 'categories': labels}
    digest(result)  # Reject NaN/Infinity before writing anything.
    return result


def make_observation(*, items, categories, started_at, finished_at, timezone,
                     context, complete, stop_reason, warnings=(), diagnostics=None, observation_id=None):
    """Build a normalized inventory and the small event referring to it."""
    inventory = normalize_inventory(items, categories)
    key = digest(inventory)
    snapshot = _snapshot(key, bool(inventory['items']), started_at=started_at,
        finished_at=finished_at, timezone=timezone, context=context, complete=complete,
        stop_reason=stop_reason, warnings=warnings, diagnostics=diagnostics, observation_id=observation_id)
    return key, inventory, snapshot


def _snapshot(key, nonempty, *, started_at, finished_at, timezone, context, complete,
              stop_reason, warnings, diagnostics, observation_id):
    started, finished = _stamp(started_at), _stamp(finished_at)
    if _instant(started) > _instant(finished):
        raise ValueError('Observation window is reversed')
    if timezone is not None:
        zone = ZoneInfo(_text(timezone))
        local_start = _instant(started).astimezone(zone).isoformat()
        local_finish = _instant(finished).astimezone(zone).isoformat()
    else:
        local_start = local_finish = None
    if type(complete) is not bool or not isinstance(context, dict):
        raise ValueError('Invalid observation context/completeness')
    if not isinstance(warnings, (list, tuple)):
        raise ValueError('Invalid observation warnings')
    warnings = sorted(set(_text(warning) for warning in warnings))
    if diagnostics is None:
        diagnostics = {}
    if not isinstance(diagnostics, dict):
        raise ValueError('Invalid observation diagnostics')
    digest(context)
    digest(diagnostics)
    snapshot = {'observation_id': _text(observation_id if observation_id is not None else uuid.uuid4().hex),
        'started_at': started, 'finished_at': finished, 'timezone': timezone,
        'local_started_at': local_start, 'local_finished_at': local_finish,
        'context': copy.deepcopy(context), 'inventory_id': key, 'complete': complete,
        'absence_supported': bool(complete and nonempty and not warnings),
        'stop_reason': _text(stop_reason), 'warnings': warnings, 'diagnostics': copy.deepcopy(diagnostics)}
    return snapshot


def inventory_for(history, snapshot):
    return history['inventories'][snapshot['inventory_id']]


def item_presence(history, snapshot, item_id):
    """Absence applies only to this observed surface/window/context, not retirement."""
    if str(item_id) in inventory_for(history, snapshot)['items']:
        return 'present'
    return 'absent' if snapshot['absence_supported'] else 'unknown'


def category_presence(history, snapshot, category_id):
    if str(category_id) in inventory_for(history, snapshot)['categories']:
        return 'present'
    return 'absent' if snapshot['absence_supported'] else 'unknown'


def validate_history(history, scope=None):
    if not isinstance(history, dict) or type(history.get('schema_version')) is not int or history['schema_version'] != VERSION:
        raise ValueError('Invalid observation history version')
    actual_scope = _scope(history.get('scope'))
    if scope is not None and actual_scope != _scope(scope):
        raise ValueError('Observation history scope mismatch')
    inventories, snapshots = history.get('inventories'), history.get('snapshots')
    if not isinstance(inventories, dict) or not isinstance(snapshots, list):
        raise ValueError('Invalid observation history containers')
    for key, inventory in inventories.items():
        if not isinstance(inventory, dict) or set(inventory) != {'items', 'categories'} or not isinstance(inventory['items'], dict):
            raise ValueError('Invalid saved inventory')
        normalized = normalize_inventory([
            {'item_id': item_id, **record} for item_id, record in inventory['items'].items()
        ], inventory['categories'])
        if normalized != inventory or key != digest(inventory):
            raise ValueError('Observation inventory hash/content mismatch')
    seen = set()
    for snapshot in snapshots:
        if not isinstance(snapshot, dict) or snapshot.get('inventory_id') not in inventories:
            raise ValueError('Unresolved observation inventory')
        inventory = inventory_for(history, snapshot)
        expected = _snapshot(snapshot['inventory_id'], bool(inventory['items']), started_at=snapshot.get('started_at'),
            finished_at=snapshot.get('finished_at'), timezone=snapshot.get('timezone'),
            context=snapshot.get('context'), complete=snapshot.get('complete'),
            stop_reason=snapshot.get('stop_reason'), warnings=snapshot.get('warnings'),
            diagnostics=snapshot.get('diagnostics'),
            observation_id=snapshot.get('observation_id'))
        if expected != snapshot or snapshot['observation_id'] in seen:
            raise ValueError('Invalid or duplicate observation')
        seen.add(snapshot['observation_id'])
    if set(inventories) != {snapshot['inventory_id'] for snapshot in snapshots}:
        raise ValueError('Unreferenced observation inventory')
    return history


def _decode(document, path, scope, upgrade):
    if document is None:
        return new_history(scope) if scope is not None else None
    try:
        if document.get('schema_version') != VERSION:
            if upgrade is None:
                raise ValueError('Unsupported observation history version')
            document = upgrade(document)
        return validate_history(document, scope)
    except (ValueError, KeyError, TypeError) as error:
        raise CheckpointError(path, 'observation_history_invalid', str(error)) from error


def read_history(path, *, scope=None, upgrade=None):
    """Read or project legacy history without rewriting it."""
    return _decode(load_checkpoint(path), path, scope, upgrade)


def record_observation(path, *, scope, upgrade=None, **observation):
    """Atomically add one observation; preserve an exact archive when upgrading.

    The separate history lock also protects callers without a worker/output lock.
    Reusing an explicit observation_id is idempotent only for identical evidence.
    """
    key, inventory, snapshot = make_observation(**observation)
    path = Path(path).resolve()
    with capture_lock(Path(str(path) + '.lock')):
        original = load_checkpoint(path)
        history = _decode(original, path, scope, upgrade)
        prior = next((row for row in history['snapshots']
                      if row['observation_id'] == snapshot['observation_id']), None)
        if prior is not None:
            if prior != snapshot:
                raise ValueError('Observation ID reused with different evidence')
            return history
        history['inventories'].setdefault(key, inventory)
        history['snapshots'].append(snapshot)
        if original is not None and original.get('schema_version') != VERSION:
            content = path.read_bytes()
            checksum = hashlib.sha256(content).hexdigest()
            archive = path.with_name(path.name + '.legacy-' + checksum + '.json')
            if archive.exists():
                if archive.read_bytes() != content:
                    raise CheckpointError(archive, 'legacy_history_archive_mismatch')
                reference = {'path': str(archive.resolve()), 'sha256': checksum}
            else:
                reference = atomic_write(archive, content)
            history['legacy_artifact'] = reference
        atomic_json(path, history)
        return history


def summarize_history(history):
    """Derived positive-sighting index; no per-item absence matrix is stored."""
    items, categories = {}, {}
    for snapshot in sorted(history['snapshots'], key=lambda row: (_instant(row['finished_at']), row['observation_id'])):
        inventory = inventory_for(history, snapshot)
        for key, record in inventory['items'].items():
            old = items.get(key)
            items[key] = {'first_seen_at': old['first_seen_at'] if old else snapshot['finished_at'],
                'last_seen_at': snapshot['finished_at'], 'observation_count': (old['observation_count'] if old else 0) + 1,
                'first_seen_categories': old['first_seen_categories'] if old else record['category_ids'],
                'last_seen_categories': record['category_ids'],
                'last_fields': record['fields'] or (old['last_fields'] if old else {})}
        for key, name in inventory['categories'].items():
            old = categories.get(key)
            categories[key] = {'name': name,
                'first_seen_at': old['first_seen_at'] if old else snapshot['finished_at'],
                'last_seen_at': snapshot['finished_at'], 'observation_count': (old['observation_count'] if old else 0) + 1}
    return {'items': items, 'categories': categories}
