"""Revalidate e|tab capture receipts and persisted menu projections."""
from datetime import datetime, timedelta, timezone
import json
import math

from menu_capture_storage import read_artifact
from menu_detail_queue import capture_progress, plan_batch, resume_batch
from priority_commerce_browser import clock_label, native_matches, venue_slot_matches
from priority_commerce_contract import PriorityCommerceError
from priority_commerce_data import parse_catalog, parse_detail, parse_timed_catalog_url, parse_venue


def instant(value):
    try:
        result = datetime.fromisoformat(value)
        if result.utcoffset() is not None:
            return result
    except (TypeError, ValueError):
        pass
    raise PriorityCommerceError("invalid_acquisition_timestamp")


def fresh(value, hours, clock=None):
    if not isinstance(hours, (int, float)) or not math.isfinite(hours) or hours <= 0:
        raise PriorityCommerceError("invalid_freshness_policy")
    age = (clock or datetime.now(timezone.utc)) - instant(value)
    return timedelta() <= age <= timedelta(hours=hours)


def packet_body(packet):
    if packet.get("status") != 200 or not packet.get("content_type", "").startswith("application/json"):
        raise PriorityCommerceError("invalid_source_document")
    if instant(packet["started_at"]) > instant(packet["finished_at"]):
        raise PriorityCommerceError("invalid_acquisition_window")
    return json.loads(read_artifact(packet["body_reference"]))


def timed_catalog(packet, target, context):
    if parse_timed_catalog_url(packet["url"], target) != context:
        raise PriorityCommerceError("catalog_context_changed")
    return parse_catalog(packet_body(packet))


def verify_bracket(before, after, packet, target, context):
    if not native_matches(before, target, context) or not native_matches(after, target, context):
        raise PriorityCommerceError("native_pickup_context_changed")
    if (instant(before["observed_at"]) > instant(packet["started_at"])
            or instant(after["observed_at"]) < instant(packet["finished_at"])):
        raise PriorityCommerceError("unbracketed_context")


def detail_record(receipt, target, catalog, context, hours=24, clock=None, *, allow_unresolved=False):
    if receipt["context"] != context or receipt["source_url"] != target.url:
        raise PriorityCommerceError("receipt_context_mismatch")
    if not receipt["egress"].get("verified"):
        raise PriorityCommerceError("receipt_egress_unverified")
    old = timed_catalog(receipt["catalog"], target, context)
    key = receipt["key"]
    card = catalog["items"].get(key)
    if not card or not card["eligible"] or old["items"].get(key) != card:
        raise PriorityCommerceError("receipt_inventory_mismatch")
    source = receipt["source"]
    age_limit = min(hours, receipt.get("max_age_hours", hours))
    if not fresh(source["started_at"], age_limit, clock) or not fresh(receipt["catalog"]["started_at"], age_limit, clock):
        raise PriorityCommerceError("expired_detail_receipt")
    value = parse_detail(packet_body(source), source["url"], target, card)
    verify_bracket(receipt["before"], receipt["after"], source, target, context)
    saved = {k: v for k, v in receipt["value"].items() if k != "display_price_cents"}
    if value != saved or (value["unresolved_price_rules"] and not allow_unresolved):
        raise PriorityCommerceError("unresolved_detail_prices")
    return receipt


def reusable(work, target, catalog, context, hours=24):
    results = {}
    rejected = {}
    for key, receipt in work["entries"].items():
        try:
            if receipt["key"] != key:
                raise PriorityCommerceError("receipt_key_mismatch")
            results[key] = detail_record(receipt, target, catalog, context, hours)
        except (OSError, ValueError, KeyError, TypeError) as error:
            rejected[key] = getattr(error, "code", "invalid_receipt")
    return results, rejected


def select(work, visible, successful, sample):
    old = work.get("selection", {})
    plan = plan_batch(visible, successful, sample,
                      selected_keys=old.get("selected_keys", ()), deferred_keys=old.get("deferred_keys", ()))
    if not plan["selected_keys"] and old.get("selected_keys"):
        previous = resume_batch(old["selected_keys"], visible, successful, old.get("deferred_keys", ()))
        if previous["active_batch_items"] and not previous["pending_keys"]:
            return {**previous, "resumed": True}
    return plan


def validate_publication(value, target, hours=24, clock=None):
    if value.get("provider") != "priority-commerce" or value.get("source_url") != target.url:
        raise PriorityCommerceError("publication_scope_mismatch")
    if not value.get("runtime_verified") or not value.get("egress", {}).get("verified"):
        raise PriorityCommerceError("runtime_unverified")
    context = value["context"]
    venue = value["venue"]
    location = parse_venue(packet_body(venue), target)
    for field in ("currency", "currency_basis"):
        if field in value and value[field] != location[field]:
            raise PriorityCommerceError("publication_currency_mismatch")
    expected_venue = (f"https://api.e-tab.com/api/v1/wo/venue/{target.organization}/"
                      f"{location['venue']['slug']}/currentInfo")
    if not venue_slot_matches(location, context) or venue["url"].split("?")[0] != expected_venue:
        raise PriorityCommerceError("fulfillment_unverified")
    if "selection_proof" in value:
        proof = value["selection_proof"]
        if (proof.get("url") != target.url or not proof.get("details_modal")
                or not proof.get("carryout_pressed") or not proof.get("start_enabled")
                or not proof.get("selected_radio", "").startswith("ASAP")
                or clock_label(proof["selected_radio"]) != context["time"]
                or instant(proof["observed_at"]) > instant(value["before"]["observed_at"])):
            raise PriorityCommerceError("native_asap_unverified")
    start, end = value["catalog"], value["final_catalog"]
    start_catalog = timed_catalog(start, target, context)
    if not fresh(start["started_at"], hours, clock):
        raise PriorityCommerceError("expired_catalog")
    if timed_catalog(end, target, context) != start_catalog:
        raise PriorityCommerceError("inventory_drift")
    for packet in (start, end):
        verify_bracket(value["before"], value["after"], packet, target, context)
    records = {}
    for key, receipt in value["details"].items():
        if receipt["key"] != key:
            raise PriorityCommerceError("receipt_key_mismatch")
        records[key] = detail_record(receipt, target, start_catalog, context, hours, clock)
    for key, record in value.get("unresolved_details", {}).items():
        receipt = json.loads(read_artifact(record["receipt_reference"]))
        if key in records or receipt["key"] != key or receipt["value"] != record["value"] or not receipt["value"]["unresolved_price_rules"]:
            raise PriorityCommerceError("unresolved_detail_reference_mismatch")
        detail_record(receipt, target, start_catalog, context, hours, clock, allow_unresolved=True)
    visible = {key for key, card in start_catalog["items"].items() if card["eligible"]}
    if value["menu_complete"] != (bool(visible) and visible == set(records)):
        raise PriorityCommerceError("coverage_mismatch")
    if "selection" in value:
        selection = value["selection"]
        batch = resume_batch(selection["selected_keys"], visible, records, selection["deferred_keys"])
        active = set(batch["selected_keys"]) - set(batch["deferred_keys"])
        if value["batch"] != capture_progress(active, records):
            raise PriorityCommerceError("batch_coverage_mismatch")
    return records
