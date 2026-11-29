"""Durable selection and receipt validation for verified FOX pickup captures."""
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
import random

from fromtherestaurant_contract import FoxError, SOURCE_SCHEMA
from fromtherestaurant_data import detail
from menu_capture_storage import atomic_json, load_checkpoint, read_artifact
from menu_detail_queue import plan_batch, resume_batch, sample_categories
from menu_observation_history import digest


def side(output, name):
    output = Path(output)
    return output.with_name(output.name + f'.{name}.json')


def fresh(timestamp, hours, now=None):
    at = datetime.fromisoformat(timestamp)
    if at.utcoffset() is None:
        raise FoxError('bad_receipt_timestamp')
    now = now or datetime.now(timezone.utc)
    return 0 <= (now - at).total_seconds() <= hours * 3600


def context_fresh(context):
    if context.get('mode') != 'pickup':
        return False
    if context.get('timing') == 'asap':
        return context.get('accepted_at') is None
    if context.get('timing') != 'scheduled':
        return False
    at = datetime.fromisoformat(context['accepted_at'])
    return at.utcoffset() is not None and datetime.now(timezone.utc) < at


def artifact_html(ref, output):
    path = Path(ref['path'])
    expected = side(output, 'source').with_suffix('').resolve()
    if path.resolve().parent != expected or path.name != ref['sha256'] + '.html':
        raise FoxError('invalid_artifact_scope')
    return read_artifact(ref).decode('utf-8')


def validated_receipts(output, work, snapshot, target, context, age):
    if (work['target'] != asdict(target) or work['source_schema'] != SOURCE_SCHEMA
            or work['context'] != context or context['mode'] != 'pickup'):
        raise FoxError('invalid_receipt_scope')
    accepted = {}
    if not context_fresh(context):
        return accepted
    for key, receipt in work['receipts'].items():
        item = snapshot['items'].get(key)
        if (not item or item['availability'] == 'disabled' or receipt['item_signature'] != digest(item)
                or not fresh(receipt['acquired_at'], age)):
            continue
        parsed = detail(artifact_html(receipt['artifact'], output), item['detail_url'], target, item)
        if receipt['detail'] != parsed or parsed['option_status'] != 'verified':
            raise FoxError('invalid_detail_receipt', key)
        accepted[key] = receipt
    return accepted


def prepare_work(output, target, context, snapshot, catalog_ref, *, item_id, limit, mean, age, seed):
    path = side(output, 'checkpoint')
    original = load_checkpoint(path, schema_version=1, fields={'streams': dict}) or {'schema_version': 1, 'streams': {}}
    key = digest([asdict(target), context, SOURCE_SCHEMA])
    streams = original['streams']
    work = streams.setdefault(key, {'target': asdict(target), 'source_schema': SOURCE_SCHEMA,
        'context': context, 'receipts': {}, 'selected': [], 'deferred': []})
    accepted = validated_receipts(output, work, snapshot, target, context, age)
    eligible = {key: row for key, row in snapshot['items'].items() if row['availability'] != 'disabled'}
    if item_id is not None and item_id not in eligible:
        raise FoxError('item_unavailable')
    categories = {key: [item for item in category['item_ids'] if item in eligible]
                  for key, category in snapshot['categories'].items()}
    rng = random.Random(seed)

    def sample():
        draw, _count = sample_categories(categories, accepted, mean=mean, rng=rng)
        # Zero is a valid Poisson draw. Guarantee useful progress when eligible.
        remaining = sorted(set(eligible) - set(accepted))
        return draw or (rng.sample(remaining, 1) if remaining else [])

    selection_match = work.get('requested_item') == item_id
    old_selected = work['selected'] if selection_match else []
    old_deferred = work['deferred'] if selection_match else []
    if item_id is not None:
        selection = resume_batch([item_id], eligible, accepted)
    else:
        selection = plan_batch(eligible, accepted, sample, selected_keys=old_selected, deferred_keys=old_deferred)
    work.update(selected=selection['selected_keys'], deferred=selection['deferred_keys'],
                requested_item=item_id, catalog=snapshot, catalog_artifact=catalog_ref)
    atomic_json(path, original)
    return original, work, accepted, selection['pending_keys'][:limit]


def remember(output, original, work, item_id, receipt):
    if receipt['detail']['option_status'] == 'verified':
        work['receipts'][item_id] = receipt
        atomic_json(side(output, 'checkpoint'), original)


def coverage(work, eligible, accepted):
    batch = set(work['selected']) - set(work['deferred'])
    return {'successful': len(accepted), 'eligible_count': len(eligible),
            'batch_complete': bool(batch) and batch <= set(accepted),
            'menu_complete': bool(eligible) and set(eligible) == set(accepted),
            'deferred': len(work['deferred'])}
