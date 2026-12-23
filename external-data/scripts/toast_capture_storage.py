"""Toast checkpoint shape/identity rules over shared file storage.

Receipt eligibility belongs to toast_options_api: a damaged per-item receipt
should be fetched again, rather than making the whole checkpoint unreadable.
Versionless historical captures remain readable without being rewritten.
"""
from __future__ import annotations

import math
from pathlib import Path

from menu_capture_storage import CheckpointError, load_checkpoint, validate_object
from menu_options_storage import expand_toast_document

SCHEMA_VERSION = 1
# Distinguish local storage failures from browser/proxy failures in the worker.
STORAGE_ERROR_EXIT_CODE = 3


def checkpoint_lock_path(path: Path) -> Path:
    """Resolve aliases before deriving the shared <output>.lock convention."""
    return Path(str(Path(path).expanduser().resolve()) + '.lock')


def _optional_fields(document, fields):
    for key, expected in fields.items():
        if key in document and document[key] is not None and type(document[key]) not in expected:
            raise ValueError(f'invalid field: {key}')


def _string_lists(document, keys):
    for key in keys:
        if key in document and (not isinstance(document[key], list) or
                                not all(isinstance(value, str) for value in document[key])):
            raise ValueError(f'invalid string list: {key}')


def _validate_entries(entries):
    if not isinstance(entries, list):
        raise ValueError('invalid item list')
    for entry in entries:
        validate_object(entry)
        _optional_fields(entry, {
            'item_id': (str, int), 'section': (str,), 'name': (str,), 'description': (str,),
            'option_groups': (list,), 'modal_capture_status': (str,), 'modal_attempts': (int,),
            'source_item_id': (str, int), 'canonical_source_item_id': (str, int),
            'daypart_variant': (bool,),
        })
        _string_lists(entry, ('observed_slices', 'dayparts', 'sections'))
        if entry.get('modal_attempts', 0) is not None and entry.get('modal_attempts', 0) < 0:
            raise ValueError('negative modal_attempts')
        if 'capture_attempts' in entry:
            _validate_attempts(entry['capture_attempts'])
        if 'capture_diagnostic' in entry:
            _validate_attempts([entry['capture_diagnostic']])


def _validate_attempts(attempts):
    if not isinstance(attempts, list):
        raise ValueError('invalid capture attempts')
    for diagnostic in attempts:
        validate_object(diagnostic, fields={'outcome': str})
        if diagnostic['outcome'] not in ('success', 'failure'):
            raise ValueError('invalid attempt outcome')
        _optional_fields(diagnostic, {
            'attempt': (int,), 'max_attempts': (int,), 'elapsed_ms': (int,),
            'retryable': (bool,), 'recovery_required': (bool,), 'retry_planned': (bool,),
            'retry_delay_s': (float, int),
        })
        for key in ('attempt', 'max_attempts', 'elapsed_ms', 'retry_delay_s'):
            value = diagnostic.get(key)
            if value is not None and (value < 0 or (isinstance(value, float) and not math.isfinite(value))):
                raise ValueError('invalid attempt timing/budget')


def _validate_selection(selection):
    validate_object(selection)
    _string_lists(selection, ('active_batch_item_ids', 'active_batch_deferred_item_ids'))
    _optional_fields(selection, {
        'kind': (str,), 'active_batch_seed': (int,), 'live_unique_item_count': (int,),
        'per_section': (int,), 'mean_per_section': (float, int),
        'target_fraction': (float, int), 'max_per_section': (int,), 'overlap_rate': (float, int),
    })
    for key in ('active_batch_seed', 'live_unique_item_count', 'per_section', 'mean_per_section', 'target_fraction', 'max_per_section', 'overlap_rate'):
        value = selection.get(key)
        if value is not None and (value < 0 or (isinstance(value, float) and not math.isfinite(value))):
            raise ValueError(f'invalid field: {key}')


def validate_toast_checkpoint(document: dict) -> dict:
    """Validate containers consumed by Toast, leaving receipt contents local."""
    validate_object(document, fields={'result': list})
    if 'schema_version' in document:
        validate_object(document, schema_version=SCHEMA_VERSION, fields={
            'source_url': str, 'final_url': str, 'complete': bool, 'options_captured': bool,
        })
    _optional_fields(document, {
        'source_url': (str,), 'final_url': (str,), 'harvest': (dict,),
        'daypart_coverage': (dict,), 'daypart_assessment': (dict,),
    })
    for key in ('complete', 'options_captured', 'option_trees_complete'):
        if key in document and type(document[key]) is not bool:
            raise ValueError(f'invalid field: {key}')
    _string_lists(document, ('option_capture_methods',))
    _validate_entries(document['result'])
    harvest = document.get('harvest') or {}
    _optional_fields(harvest, {'selection': (dict,), 'modal_failures': (dict,), 'progress': (dict,), 'run_id': (str,)})
    if 'discovery' in harvest:
        validate_object(harvest['discovery'], schema_version=1, fields={'method': str, 'complete': bool, 'artifact': dict})
        for name in ('observation','final_observation'):
            if name in harvest['discovery']:
                validate_object(harvest['discovery'][name],fields={'history_path':str,'observation_id':str,'inventory_id':str})
    _validate_selection(harvest.get('selection') or {})
    _validate_entries(harvest.get('historical_entries', []))
    history = harvest.get('batch_history', [])
    if not isinstance(history, list):
        raise ValueError('invalid batch history')
    for selection in history:
        _validate_selection(selection)
    stages = harvest.get('control_stages', {})
    validate_object(stages)
    for stage in stages.values():
        validate_object(stage, fields={'attempts': list})
        _validate_attempts(stage['attempts'])
    _string_lists(harvest.get('modal_failures') or {}, ('retryable_item_ids', 'terminal_item_ids'))
    return document


def same_toast_source(saved, requested):
    """Ignore only Google's referral token. Keep all other URL fields verbatim."""
    def identity(url):
        base, marker, fragment = url.partition('#')
        path, separator, query = base.partition('?')
        fields = query.split('&') if separator else []
        return path, [field for field in fields if not field.startswith('rwg_token=')], marker + fragment

    return isinstance(saved, str) and isinstance(requested, str) and identity(saved) == identity(requested)


def read_toast_checkpoint(path: Path, *, source_url: str | None = None) -> dict | None:
    document = load_checkpoint(path, fields={'result': list})
    if document is None:
        return None
    document = expand_toast_document(document)
    try:
        validate_toast_checkpoint(document)
    except ValueError as exc:
        raise CheckpointError(path, 'checkpoint_invalid_schema', str(exc)) from exc
    if source_url is not None and not same_toast_source(document.get('source_url'), source_url):
        raise CheckpointError(path, 'checkpoint_source_url_mismatch')
    return document
