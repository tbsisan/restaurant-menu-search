"""Validate persisted Heartland setup/stock evidence and scope a publication."""

from datetime import datetime, time, timezone
import json
from pathlib import Path
from zoneinfo import ZoneInfo

from heartland_browser import aware, group_evidence, pickup_context, verify_sample_detail
from heartland_menu_data import (
    API_ORIGIN, HeartlandError, PROVIDER, SOURCE_SCHEMA, check_address, parse_setup,
    sold_out_ingredient_ids, stock_rows, storefront, verify_identity,
)
from menu_capture_storage import read_artifact

SCHEMA_VERSION = 1
DEFAULT_SETUP_AGE = 24
DEFAULT_STOCK_AGE = .25


def source_body(output, packet, expected_path):
    reference = packet['source']
    on_disk = output.parent / 'source' / (reference['sha256'] + '.json')
    if (packet['url'] != API_ORIGIN + expected_path or packet['status'] != 200
            or Path(reference['path']).resolve() != on_disk.resolve()):
        raise HeartlandError('invalid_evidence_receipt', expected_path)
    return json.loads(read_artifact(reference))


def verify_schedule(group, service, instant):
    if service != {'order_type': 1, 'order_method': 3}:
        raise HeartlandError('unsupported_schedule_mapping', 'unverified native service')
    weekday = instant.strftime('%A').lower()
    local_time = instant.time()
    matching = []
    for schedule in group['service_schedules']:
        if (schedule.get('orderType') != service['order_type']
                or schedule.get('orderMethod') != service['order_method']
                or schedule.get(weekday) is not True):
            continue
        if (schedule.get('startDate') or schedule.get('endDate') or schedule.get('dayParts')
                or schedule.get('isRoomSpecific')):
            continue
        if time.fromisoformat(schedule['startTime']) <= local_time <= time.fromisoformat(schedule['endTime']):
            matching.append(schedule)
    if not matching:
        raise HeartlandError('unsupported_schedule_mapping', 'no supported source schedule for the accepted time')


def verify_receipt(receipt, args, *, clock=None, require_fresh_stock=True):
    clock = clock or datetime.now(timezone.utc)
    if (receipt['schema_version'] != SCHEMA_VERSION or receipt['source_schema'] != SOURCE_SCHEMA
            or receipt['egress']['verified'] is not True):
        raise HeartlandError('invalid_evidence_receipt', 'version or egress')
    setup, stock = receipt['setup'], receipt['stock']
    setup_time, stock_time = aware(setup['finished_at']), aware(stock['finished_at'])
    started, finished = aware(receipt['started_at']), aware(receipt['finished_at'])
    observed = aware(receipt['native']['observed_at'])
    if not (started <= setup_time <= stock_time <= observed <= finished <= clock):
        raise HeartlandError('invalid_evidence_receipt', 'timestamp order')
    if (clock - setup_time).total_seconds() > args.setup_age_hours * 3600:
        raise HeartlandError('stale_setup_evidence')
    if require_fresh_stock and (clock - stock_time).total_seconds() > args.stock_age_hours * 3600:
        raise HeartlandError('stale_stock_evidence')
    graph = parse_setup(source_body(args.output, setup, '/initial_data'))
    stock_by_type = stock_rows(source_body(args.output, stock, '/itemStock'))
    native = receipt['native']
    check_address(native, args.street, args.city)
    identity = verify_identity(storefront(args.url), graph['location'], native)
    if identity != receipt['identity'] or identity['location_id'] != native['location_id']:
        raise HeartlandError('identity_mismatch')
    context = pickup_context(native, args.pickup_at, args.timezone)
    if context != receipt['context']:
        raise HeartlandError('pickup_time_mismatch', 'receipt state')
    if context['accepted_at'] and aware(context['accepted_at']) <= clock:
        raise HeartlandError('stale_pickup_context')
    group, matched = group_evidence(graph, native)
    verified_instant = aware(context['accepted_at'] or native['observed_at'])
    if not context['accepted_at']:
        verified_instant = verified_instant.astimezone(ZoneInfo(args.timezone))
    verify_schedule(graph['groups'][group], receipt['service'], verified_instant)
    if (group != receipt['group_id'] or matched != receipt['matched']
            or setup['context'] != context or stock['context'] != context
            or setup['identity'] != identity or stock['identity'] != identity
            or setup['group_id'] != group or stock['group_id'] != group):
        raise HeartlandError('invalid_evidence_receipt', 'source scope')
    sample = receipt.get('sample')
    if sample:
        item_id = sample['item_id']
        if sample['card'] != matched.get(item_id) or (
                args.sample_item and graph['items'][item_id]['name'] != args.sample_item):
            raise HeartlandError('sample_unverified', 'scope')
        verify_sample_detail(graph['items'][item_id], sample['card'], sample['detail_text'],
                             sold_out=sold_out_ingredient_ids(stock_by_type))
    return graph, stock_by_type


def publication_data(receipt, graph, stock, limit):
    group = graph['groups'][receipt['group_id']]
    candidate_ids = list(dict.fromkeys(key for row in group['categories'] for key in row['item_ids']))
    unresolved = [key for key in candidate_ids if key not in graph['items']]
    native_ids = set(receipt['matched'])
    sample = receipt.get('sample') or {}
    displayed = list(dict.fromkeys([sample['item_id'], *[key for key in candidate_ids if key in native_ids]]))
    selected = displayed[:limit] if limit else displayed
    sold_out = sold_out_ingredient_ids(stock)
    items = []
    for key in selected:
        item = graph['items'][key]
        options = [group | {'choices': [choice | {'availability': 'out_of_stock'} if choice['option_id'] in sold_out
                                         else choice for choice in group['choices']]}
                   for group in item['option_groups']]
        items.append(item | {'option_groups': options})
    unknown_rules = [row['item_id'] for row in items if any(
        group['max_choices'] is None or any(choice['size_rules'] or choice['child_item_id']
                                            for choice in group['choices'])
        for group in row['option_groups'])]
    configured_memberships = {(row['category_id'], key) for row in group['categories'] for key in row['item_ids']}
    verified_memberships = {(card['section_id'], key) for key, card in receipt['matched'].items()}
    complete = (bool(selected) and not unresolved and not unknown_rules
                and set(selected) == set(candidate_ids) == native_ids
                and configured_memberships == verified_memberships
                and len(receipt['native']['cards']) == len(verified_memberships))
    return {
        'provider': PROVIDER, 'schema_version': SCHEMA_VERSION, 'source_schema': SOURCE_SCHEMA,
        'order_mode': 'pickup', 'identity': receipt['identity'], 'context': receipt['context'],
        'group': group, 'native_sample': sample, 'items': items, 'stock_evidence': stock,
        'coverage': {'validated_count': len(items), 'served_menu_complete': complete,
                     'restaurant_complete': False, 'configured_item_count': len(candidate_ids),
                     'unresolved_item_ids': unresolved, 'unknown_rule_item_ids': unknown_rules,
                     'native_matched_count': len(native_ids)},
    }
