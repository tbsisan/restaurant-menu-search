"""Replayable scope and capture receipt validation."""
from datetime import datetime, timedelta, timezone
import json
import math
import random

from activemenus_browser import instant, prove_context, source_route
from activemenus_contract import SCHEMA, SourceError, match_merchant
from menu_capture_storage import load_checkpoint, read_artifact
from parse_activemenus_menu import (
    compact_activemenus_document,
    expand_activemenus_document,
    parse_catalog,
    parse_detail,
    parse_restaurant,
    source_body,
)


def load_activemenus_checkpoint(path, *, schema_version=None, fields=None):
    """Load an ActiveMenus checkpoint and transparently expand option_groups_table."""
    doc = load_checkpoint(path, schema_version=schema_version, fields=fields)
    if doc is None:
        return None
    return expand_activemenus_document(doc)


def fresh(value, hours, clock=None):
    if not isinstance(hours, (int, float)) or not math.isfinite(hours) or hours <= 0:
        raise SourceError("invalid_freshness_policy")
    return timedelta() <= (clock or datetime.now(timezone.utc)) - instant(value) <= timedelta(hours=hours)


def ordinary_inventory(catalog):
    return {
        "items":catalog["items"],
        **{key: {cid:{**value, "items":sorted(value["items"])} for cid, value in catalog[key].items()}
           for key in ("categories", "contextual_categories")},
    }


def validate_native_window(before, after, packet):
    if not instant(before["observed_at"]) <= instant(packet["started_at"]) <= instant(packet["finished_at"]) <= instant(after["observed_at"]):
        raise SourceError("native_acquisition_context_unbracketed")


def packet_body(packet):
    return source_body({**packet, "body":json.loads(read_artifact(packet["body_reference"]))})


def prove_bookend(bookend, target, context, requested, hours, clock=None):
    packets = {k: bookend[k] for k in ("restaurant", "contextual", "ordinary")}
    for kind, packet in packets.items():
        if source_route(packet["url"], target)[0] != kind:
            raise SourceError("source_route_kind_mismatch")
        if not fresh(packet["started_at"], hours, clock):
            raise SourceError("expired_catalog")
        validate_native_window(bookend["before"], bookend["after"], packet)
    restaurant = parse_restaurant(packet_body(packets["restaurant"]), target)
    if source_route(packets["ordinary"]["url"], target)[1][1] != restaurant["menu_id"]:
        raise SourceError("ordinary_route_menu_mismatch")
    for native in (bookend["before"], bookend["after"]):
        if prove_context(native, target, packets["restaurant"]["url"], packets["contextual"]["url"],
                         restaurant, context["timezone"], requested) != context:
            raise SourceError("bookend_context_mismatch")
    catalog = parse_catalog(packet_body(packets["contextual"]), packet_body(packets["ordinary"]), restaurant)
    return restaurant, catalog


def prove_detail(receipt, target, context, catalog, requested, hours, clock=None):
    source = receipt["source"]
    if not receipt["egress"].get("verified") or receipt["context"] != context:
        raise SourceError("detail_runtime_or_context_mismatch")
    if not fresh(source["started_at"], hours, clock):
        raise SourceError("expired_detail")
    old_restaurant, old_catalog = prove_bookend(receipt["bookend"], target, context, requested, hours, clock)
    key = receipt["key"]
    item = catalog["items"].get(key)
    if not item or not item["eligible"] or receipt["item"] != item or old_catalog["items"].get(key) != item:
        raise SourceError("detail_inventory_mismatch")
    kind, path, _ = source_route(source["url"], target)
    if kind != "detail" or path[2] != item["id"]:
        raise SourceError("detail_source_identity_mismatch")
    validate_native_window(receipt["before"], receipt["after"], source)
    for native in (receipt["before"], receipt["after"]):
        if prove_context(native, target, receipt["bookend"]["restaurant"]["url"],
                         receipt["bookend"]["contextual"]["url"], old_restaurant,
                         context["timezone"], requested) != context:
            raise SourceError("detail_native_context_mismatch")
    detail = parse_detail(packet_body(source), item, old_restaurant)
    if detail["unresolved_rules"] or detail != receipt["value"]:
        raise SourceError("unvalidated_detail")
    return receipt


def validate_publication(value, target, *, requested=None, age=24, clock=None, merchant=None):
    value = expand_activemenus_document(value)
    if (value.get("schema") != SCHEMA or value.get("provider") != "activemenus"
            or value.get("source_url") != target.url or value.get("requested_pickup_at") != requested
            or not value.get("runtime_verified") or not value.get("egress", {}).get("verified")):
        raise SourceError("publication_scope_unverified")
    context = value["context"]
    if not context_is_current(context, clock):
        raise SourceError("expired_pickup_context")
    start_restaurant, start_catalog = prove_bookend(value["initial"], target, context, requested, age, clock)
    end_restaurant, end_catalog = prove_bookend(value["final"], target, context, requested, age, clock)
    if merchant:
        match_merchant(end_restaurant, **merchant)
    if (start_restaurant != value["restaurant"] or end_restaurant != value["restaurant"]
            or ordinary_inventory(start_catalog) != ordinary_inventory(end_catalog) or end_catalog != value["catalog"]):
        raise SourceError("publication_bookends_mismatch")
    details = {}
    for key, receipt in value["details"].items():
        if receipt["key"] != key:
            raise SourceError("detail_receipt_key_mismatch")
        details[key] = prove_detail(receipt, target, context, end_catalog, requested, age, clock)
    eligible = {key for key, item in end_catalog["items"].items() if item["eligible"]}
    if "batch" in value:
        batch = value["batch"]
        if batch != batch_progress(batch, eligible, details, value.get("failures", {})):
            raise SourceError("batch_progress_mismatch")
        new = value["new_successful_keys"]
        if len(new) != len(set(new)) or not set(new) <= set(batch["successful_keys"]):
            raise SourceError("batch_new_successes_mismatch")
        if batch["complete"] != value["batch_complete"]:
            raise SourceError("batch_coverage_mismatch")
    if value["menu_complete"] != (bool(eligible) and eligible == set(details)) or value["restaurant_complete"]:
        raise SourceError("coverage_mismatch")
    return details


def context_is_current(context, clock=None):
    return context["kind"] != "scheduled" or instant(context["pickup_at"]) > (clock or datetime.now(timezone.utc))


def reusable(scope, target, catalog, requested, age, clock=None):
    accepted, rejected = {}, {}
    for key, receipt in scope["entries"].items():
        try:
            if key != receipt["key"]:
                raise SourceError("detail_receipt_key_mismatch")
            accepted[key] = prove_detail(receipt, target, scope["context"], catalog, requested, age, clock)
        except (KeyError, TypeError, OSError, ValueError) as error:
            rejected[key] = getattr(error, "code", "damaged_detail_receipt")
    return accepted, rejected


def select_batch(eligible, accepted, previous, sampler):
    from menu_detail_queue import plan_batch, resume_batch
    selected = plan_batch(eligible, accepted, sampler, selected_keys=previous.get("selected_keys", ()),
                          deferred_keys=previous.get("deferred_keys", ()))
    if not selected["selected_keys"] and previous.get("selected_keys"):
        completed = resume_batch(previous["selected_keys"], eligible, accepted, previous.get("deferred_keys", ()))
        if completed["active_batch_items"] and not completed["pending_keys"]:
            return {**completed, "resumed": False}
    return selected


def plan_detail_pass(
    catalog,
    eligible,
    accepted,
    previous=None,
    *,
    explicit=(),
    mean=None,
    target_fraction=None,
    max_per_section=None,
    overlap_rate=0.0,
    detail_limit=0,
    failure_counts=None,
    seed="default",
):
    """Plan one ActiveMenus detail pass with proportional sampling, finish_tail=5, and overlap."""
    from menu_detail_queue import sample_categories, sample_overlap_keys
    previous = previous or {}
    failure_counts = failure_counts or {}
    explicit = list(dict.fromkeys(explicit))
    if not previous and set(explicit) - set(eligible):
        raise SourceError("selected_item_unavailable")
    categories = {
        cid: [key for key in cat["items"] if key in eligible]
        for cid, cat in catalog["contextual_categories"].items()
    }

    def sample():
        if explicit:
            return [key for key in explicit if key in eligible]
        if target_fraction is not None:
            policy = {"fraction": target_fraction}
        elif mean is not None:
            policy = {"mean": mean}
        else:
            policy = {"count": 1}
        if max_per_section is not None:
            policy["max_per_section"] = max_per_section
        return sample_categories(categories, accepted, rng=random.Random(seed), **policy)[0]

    selection = select_batch(eligible, accepted, previous, sample)
    pending = sorted(selection["pending_keys"], key=lambda key: failure_counts.get(key, 0))
    if detail_limit:
        pending = pending[:detail_limit]
    revisit_keys = []
    if not selection.get("resumed") and overlap_rate and overlap_rate > 0 and pending and accepted and not explicit:
        named_categories = {}
        for cid, cat in catalog["contextual_categories"].items():
            cat_items = [key for key in cat["items"] if key in eligible]
            if cat_items:
                named_categories[f"{cat['name']} [{cid}]"] = cat_items
        pop_keys = [key for key in catalog.get("popularity") or () if key in eligible]
        if pop_keys:
            named_categories["Most Popular"] = pop_keys
        revisit_keys = sample_overlap_keys(
            named_categories,
            accepted,
            len(pending),
            overlap_rate=overlap_rate,
            rng=random.Random(f"{seed}:overlap"),
        )
    pending_set = set(pending)
    visit_order = list(pending) + [k for k in revisit_keys if k not in pending_set]
    if revisit_keys:
        random.Random(f"{seed}:order").shuffle(visit_order)
    return {
        "selection": selection,
        "pending_keys": pending,
        "revisit_keys": revisit_keys,
        "visit_order": visit_order,
    }


def batch_progress(selection, eligible, accepted, failed=()):
    from menu_detail_queue import capture_progress, resume_batch
    state = resume_batch(selection["selected_keys"], eligible, accepted, selection["deferred_keys"])
    active = set(state["selected_keys"]) - set(state["deferred_keys"])
    return {**state, **capture_progress(active, accepted, failed)}
