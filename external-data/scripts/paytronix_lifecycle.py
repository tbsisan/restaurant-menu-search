"""Paytronix receipts, progress and shared observation history."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import math

from menu_capture_storage import atomic_json, read_artifact
from menu_detail_queue import capture_progress
from menu_observation_history import digest, record_observation
from paytronix_browser import accepted
from paytronix_contract import PaytronixError, timestamp
from paytronix_data import parse_catalog, parse_detail


def now():
    return datetime.now(timezone.utc).isoformat()


def sidecar(output, name):
    return Path(str(output) + "." + name + ".json")


def save_blob(output, value):
    key = digest(value)
    path = Path(str(output) + ".evidence") / (key + ".json")
    if path.is_file():
        import hashlib
        reference = {"path": str(path.resolve()), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        if load_blob(reference) != value:
            raise PaytronixError("evidence_collision")
        return reference
    return atomic_json(path, value)


def load_blob(reference):
    return json.loads(read_artifact(reference))


def observe(output, context, catalog, started_at, finished_at, event, run_id):
    items = []
    categories = {}
    if catalog:
        categories = {c["id"]: c["name"] for c in catalog["categories"]}
        items = [{"item_id": row["id"], "category_ids": row["category_ids"],
                  "fields": {"name": row["name"], "price_text": row["display_price"],
                             "active": row["active"], "sold_out": row["is_sold_out"]}}
                 for row in catalog["items"].values()]
    return record_observation(
        sidecar(output, "observations"), scope={
            "provider": "paytronix", "restaurant_id": context["location_id"],
            "source_url": context["source_url"], "order_mode": "pickup",
        }, timezone=context["timezone"], started_at=started_at, finished_at=finished_at,
        items=items, categories=categories, context={"mode": "pickup", "schedule": "asap"},
        complete=bool(catalog) and event in ("initial", "final"), stop_reason=event,
        warnings=[] if catalog else ["no_valid_catalog"], observation_id=f"{run_id}:{event}",
    )


def is_fresh(stamp, hours=24, clock=None):
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not math.isfinite(hours) or hours <= 0:
        raise PaytronixError("invalid_max_age")
    age = (clock if clock is not None else datetime.now(timezone.utc)) - timestamp(stamp)
    return timedelta(0) <= age <= timedelta(hours=hours)


def check_window(context, packet, proof, detail_id=None):
    dates = [timestamp(proof["before"]["observed_at"]), timestamp(packet["started_at"]),
             timestamp(packet["finished_at"]), timestamp(proof["after"]["observed_at"])]
    if dates != sorted(dates):
        raise PaytronixError("unbracketed_source")
    for state in (proof["before"], proof["after"]):
        if not accepted(state, context) or state["detail_id"] != detail_id:
            raise PaytronixError("native_context_mismatch")


def persist_receipt(output, context, packet, before, after, item=None):
    proof = {"before": before, "after": after}
    check_window(context, packet, proof, item["id"] if item else None)
    parsed = parse_detail(packet, context, item) if item else parse_catalog(packet, context)
    # Identical sanitized bodies use the same artifact while proof and acquisition
    # time remain receipt-specific.
    reference = save_blob(output, packet["body"])
    return parsed, {"context": context, "packet": {k: v for k, v in packet.items() if k != "body"},
                    "body": reference, "native": proof, "item_signature": digest(item) if item else None}


def replay(receipt, context, max_age, item=None, *, clock=None):
    if receipt["context"] != context or receipt["item_signature"] != (digest(item) if item else None):
        raise PaytronixError("stale_context_or_item")
    packet = dict(receipt["packet"])
    if not is_fresh(packet["started_at"], max_age, clock):
        raise PaytronixError("expired_receipt")
    check_window(context, packet, receipt["native"], item["id"] if item else None)
    packet["body"] = load_blob(receipt["body"])
    return parse_detail(packet, context, item) if item else parse_catalog(packet, context)


def reconcile_details(records, context, catalog, max_age, clock=None):
    valid = {}
    for item_id, receipt in records.items():
        item = catalog["items"].get(item_id)
        if not item:
            continue
        try:
            valid[item_id] = replay(receipt, context, max_age, item, clock=clock)
        except (KeyError, OSError, ValueError, TypeError):
            continue
    return valid


def coverage(catalog, batch, details, deferred=()):
    successful = {key for key, detail in details.items() if not detail["unsupported"]}
    visible = set(catalog["items"])
    selected = (set(batch) & visible) - set(deferred)
    return {
        **capture_progress(visible, successful),
        "batch_complete": bool(selected) and selected <= successful,
        "menu_complete": bool(visible) and visible <= successful,
        "restaurant_complete": False,
        "catalog_items": len(visible),
        "captured": len(details),
        "unsupported_items": sorted(set(details) - successful),
        "batch": capture_progress(selected, successful),
        "deferred_items": sorted(set(deferred)),
    }


def validate_publication(document, max_age):
    context = document["context"]
    catalog = replay(document["catalog_receipt"], context, max_age)
    if catalog != document["catalog"]:
        raise PaytronixError("published_catalog_mismatch")
    details = reconcile_details(document["receipts"], context, catalog, max_age)
    if details != document["details"]:
        raise PaytronixError("published_detail_mismatch")
    progress = coverage(catalog, document["batch"], details, document.get("deferred", ()))
    comparison = progress if "deferred" in document else {
        key: value for key, value in progress.items() if key not in {"batch", "deferred_items"}
    }
    if comparison != document["completion"]:
        raise PaytronixError("published_progress_mismatch")
    return progress
