"""Validate Owner source receipts and matching staged work from disk."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
from zoneinfo import ZoneInfo

from menu_capture_storage import read_artifact
from owner_browser import asap_in_header, header_day, header_has_address, time_parts
from owner_contract import OwnerError, SCHEMA_VERSION, SOURCE_SCHEMA, bulk_receipt, instant, verify_fulfillment
from owner_menu_data import choose_location, location_listing, parse_menu, unpack


def fresh(receipt, age_hours, *, clock=None, slot_must_be_ahead=True):
    """A replayed receipt needs a pickup slot that is still ahead; finished work only ages out."""
    if isinstance(age_hours, bool) or not isinstance(age_hours, (int, float)) or not math.isfinite(age_hours) or age_hours <= 0:
        raise OwnerError('invalid_capture_limits')
    current = clock or datetime.now(timezone.utc)
    age = (current - instant(receipt.get('acquired_at'), 'invalid_receipt')).total_seconds() / 3600
    if not 0 <= age <= age_hours:
        return False
    context = receipt.get('fulfillment') or {}
    return not slot_must_be_ahead or context.get('kind') != 'scheduled' or instant(context['accepted_at']) > current


def work_matches(previous, current, age_hours):
    left, right = previous['receipt'], current['receipt']
    return (
        previous['target_key'] == current['target_key']
        and previous['requested_pickup_at'] == current['requested_pickup_at']
        and left['identity'] == right['identity']
        and left['fulfillment'] == right['fulfillment']
        and left['source'] == right['source']
        and fresh(left, age_hours)
    )


def validate_stage(stage, *, output, target_key, target_url, address, city,
                   requested=None, location_id=None, menu_id=None, age_hours=24, slot_must_be_ahead=True):
    if (type(stage.get('schema_version')) is not int or stage['schema_version'] != SCHEMA_VERSION
            or stage.get('source_schema') != SOURCE_SCHEMA):
        raise OwnerError('unsupported_capture_schema')
    if stage.get('target_key') != target_key or stage.get('requested_pickup_at') != requested:
        raise OwnerError('attempt_identity_mismatch')
    receipt = stage['receipt']
    if not fresh(receipt, age_hours, slot_must_be_ahead=slot_must_be_ahead):
        raise OwnerError('stale_evidence')
    identity = receipt['identity']
    reference = receipt['source']
    expected_source = Path(output).parent / 'source' / (reference['sha256'] + '.json')
    if Path(reference['path']).resolve() != expected_source.resolve():
        raise OwnerError('source_artifact_scope_mismatch')
    envelope = json.loads(read_artifact(reference))
    _, brand, _ = unpack(envelope)
    location = choose_location(location_listing(brand), address=address, city=city,
                               location_id=location_id or identity['location_id'])
    catalog = parse_menu(envelope, location=location, menu_id=menu_id or identity['menu_id'], requested_url=target_url)
    fulfillment = verify_fulfillment(receipt['fulfillment'], catalog['identity'], requested if requested != 'asap' else None)
    if requested == 'asap' and fulfillment['kind'] != 'asap':
        raise OwnerError('pickup_time_mismatch')
    if receipt != bulk_receipt(identity=catalog['identity'], fulfillment=fulfillment, source=reference,
                               acquired_at=receipt['acquired_at']):
        raise OwnerError('invalid_receipt')
    evidence = stage.get('native_evidence') or {}
    if (stage.get('egress', {}).get('verified') is not True
            or stage.get('source_egress', stage['egress']).get('verified') is not True
            or evidence.get('pickupSelected') is not True):
        raise OwnerError('unverified_capture_evidence')
    if evidence.get('deliverySelected') or evidence.get('dialog'):
        raise OwnerError('unverified_capture_evidence')
    if fulfillment['kind'] == 'asap':
        if not (header_has_address(evidence, catalog['identity']['street_address']) and asap_in_header(evidence)):
            raise OwnerError('unverified_capture_evidence', 'missing current ASAP')
    else:
        zone = ZoneInfo(catalog['identity']['timezone'])
        accepted = instant(fulfillment['accepted_at']).astimezone(zone)
        acquired_day = instant(receipt['acquired_at']).astimezone(zone).date()
        labels = (row['label'] for row in evidence.get('pickupButtons', []) if not row['disabled'])
        if not any(time_parts(label) == (accepted.hour, accepted.minute)
                   and header_day(label, acquired_day) == accepted.date() for label in labels):
            raise OwnerError('unverified_capture_evidence', 'missing accepted native pickup time')
    if evidence.get('documentUrl', '').rstrip('/') != catalog['identity']['source_url'].rstrip('/'):
        raise OwnerError('identity_mismatch', 'native and source document scope')
    eligible = set(catalog['eligible_item_ids'])
    verified_count = sum(row['item_id'] in eligible and row['options_complete'] for row in catalog['items'])
    if stage.get('eligible_count') != len(eligible) or stage.get('validated_option_count') != verified_count:
        raise OwnerError('invalid_stage_progress')
    return catalog
