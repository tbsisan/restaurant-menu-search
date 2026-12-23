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


def detail_item_fingerprint(item):
    """Return the shift-independent item identity/price/option fingerprint for detail reuse."""
    if not isinstance(item, dict):
        return None
    return {
        "id": item.get("id"),
        "name": item.get("name"),
        "description": item.get("description"),
        "price_cents": item.get("price_cents"),
        "source_base_price_cents": item.get("source_base_price_cents"),
        "price_basis": item.get("price_basis"),
        "has_options": item.get("has_options"),
        "category_ids": item.get("category_ids"),
        "source_item_quantity_rules": item.get("source_item_quantity_rules"),
    }


def _requested_for_context(context):
    if not isinstance(context, dict):
        return None
    if context.get("kind") == "scheduled":
        return context.get("pickup_at")
    return "asap"


def prove_detail(receipt, target, context, catalog, requested, hours, clock=None, *, allow_cross_context=False):
    source = receipt["source"]
    if not receipt["egress"].get("verified"):
        raise SourceError("detail_runtime_or_context_mismatch")
    same_context = receipt["context"] == context
    if not same_context:
        if not allow_cross_context:
            raise SourceError("detail_runtime_or_context_mismatch")
        rc = receipt.get("context") or {}
        if (rc.get("order_mode") != context.get("order_mode")
                or rc.get("timezone") != context.get("timezone")
                or rc.get("delivery_location_id") != context.get("delivery_location_id")):
            raise SourceError("detail_runtime_or_context_mismatch")
    if not fresh(source["started_at"], hours, clock):
        raise SourceError("expired_detail")
    proof_context = context if same_context else receipt["context"]
    proof_requested = requested if same_context else _requested_for_context(proof_context)
    old_restaurant, old_catalog = prove_bookend(receipt["bookend"], target, proof_context, proof_requested, hours, clock)
    key = receipt["key"]
    item = catalog["items"].get(key)
    source_key = receipt.get("source_key", key)
    old_item = old_catalog["items"].get(source_key)
    if same_context:
        if not item or not item["eligible"] or receipt["item"] != item or old_item != item:
            raise SourceError("detail_inventory_mismatch")
    else:
        if (not item or not item["eligible"] or not old_item
                or detail_item_fingerprint(receipt["item"]) != detail_item_fingerprint(item)
                or detail_item_fingerprint(old_item) != detail_item_fingerprint(item)):
            raise SourceError("detail_inventory_mismatch")
    kind, path, _ = source_route(source["url"], target)
    if kind != "detail" or path[2] != item["id"]:
        raise SourceError("detail_source_identity_mismatch")
    validate_native_window(receipt["before"], receipt["after"], source)
    for native in (receipt["before"], receipt["after"]):
        if prove_context(native, target, receipt["bookend"]["restaurant"]["url"],
                         receipt["bookend"]["contextual"]["url"], old_restaurant,
                         proof_context["timezone"], proof_requested) != proof_context:
            raise SourceError("detail_native_context_mismatch")
    detail = parse_detail(packet_body(source), item, old_restaurant)
    if detail["unresolved_rules"] or detail != receipt["value"]:
        raise SourceError("unvalidated_detail")
    return receipt


def _validate_single_publication(value, target, *, requested=None, age=24, clock=None, merchant=None, check_current=True):
    if (value.get("schema") != SCHEMA or value.get("provider") != "activemenus"
            or value.get("source_url") != target.url or value.get("requested_pickup_at") != requested
            or not value.get("runtime_verified") or not value.get("egress", {}).get("verified")):
        raise SourceError("publication_scope_unverified")
    context = value["context"]
    if check_current and not context_is_current(context, clock):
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
        cross_ok = bool(receipt.get("reused_from_context"))
        details[key] = prove_detail(receipt, target, context, end_catalog, requested, age, clock,
                                    allow_cross_context=cross_ok)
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


def _validate_merged_publication(value, target, *, requested=None, age=24, clock=None, merchant=None):
    from menu_daypart_policy import RecheckPolicy
    if (value.get("schema") != SCHEMA or value.get("provider") != "activemenus"
            or value.get("source_url") != target.url or value.get("requested_pickup_at") != requested
            or not value.get("runtime_verified") or not value.get("egress", {}).get("verified")
            or value.get("restaurant_complete")):
        raise SourceError("publication_scope_unverified")
    coverage = value.get("daypart_coverage")
    if not isinstance(coverage, dict) or not isinstance(coverage.get("slices"), list) or len(coverage["slices"]) < 2:
        raise SourceError("daypart_coverage_invalid")
    policy = RecheckPolicy.from_dict(coverage.get("policy"))
    slices = coverage["slices"]
    newest_obs = max((s.get("observed_at") or "" for s in slices), default="")
    validated_slices = {}
    for srec in slices:
        if not isinstance(srec, dict) or not isinstance(srec.get("receipt"), dict):
            raise SourceError("daypart_slice_receipt_missing")
        raw_slice = json.loads(read_artifact(srec["receipt"]).decode("utf-8"))
        slice_doc = expand_activemenus_document(raw_slice)
        # Primary/newest slice must satisfy the caller's freshness age; older active slices follow ledger TTL
        is_newest = (srec.get("observed_at") or "") == newest_obs
        slice_age = age if is_newest else max(age, policy.slice_expire_days * 24)
        slice_details = _validate_single_publication(
            slice_doc,
            target,
            requested=slice_doc.get("requested_pickup_at"),
            age=slice_age,
            clock=clock,
            merchant=merchant,
            check_current=False,
        )
        if bool(srec.get("complete")) != bool(slice_doc.get("menu_complete")):
            raise SourceError("daypart_slice_completion_mismatch")
        validated_slices[srec["slice_id"]] = (slice_doc, slice_details)

    catalog = value.get("catalog") or {}
    items = catalog.get("items") or {}
    details = {}
    for key, receipt in (value.get("details") or {}).items():
        if receipt.get("key") != key:
            raise SourceError("detail_receipt_key_mismatch")
        sid = receipt.get("slice_id")
        if sid not in validated_slices:
            raise SourceError("merged_detail_slice_missing")
        _, slice_details = validated_slices[sid]
        source_key = receipt.get("source_key", key)
        proven = slice_details.get(source_key)
        if not proven or proven["source"] != receipt["source"] or proven["value"] != receipt["value"]:
            raise SourceError("merged_detail_receipt_mismatch")
        details[key] = receipt

    eligible = {key for key, item in items.items() if isinstance(item, dict) and item.get("eligible")}
    expected_complete = bool(eligible) and eligible <= set(details) and bool(coverage.get("all_slices_complete"))
    if value.get("menu_complete") != expected_complete:
        raise SourceError("coverage_mismatch")
    if value.get("batch_complete") != all(bool(sdoc.get("batch_complete")) for sdoc, _ in validated_slices.values()):
        raise SourceError("batch_coverage_mismatch")
    return details


def validate_publication(value, target, *, requested=None, age=24, clock=None, merchant=None):
    value = expand_activemenus_document(value)
    coverage = value.get("daypart_coverage")
    if isinstance(coverage, dict) and coverage.get("merged") is True:
        return _validate_merged_publication(value, target, requested=requested, age=age, clock=clock, merchant=merchant)
    return _validate_single_publication(value, target, requested=requested, age=age, clock=clock, merchant=merchant)


def context_is_current(context, clock=None):
    return context["kind"] != "scheduled" or instant(context["pickup_at"]) > (clock or datetime.now(timezone.utc))


def reusable(scope, target, catalog, requested, age, clock=None):
    accepted, rejected = {}, {}
    for key, receipt in scope["entries"].items():
        try:
            if key != receipt["key"]:
                raise SourceError("detail_receipt_key_mismatch")
            cross_ok = bool(receipt.get("reused_from_context"))
            accepted[key] = prove_detail(receipt, target, scope["context"], catalog, requested, age, clock,
                                         allow_cross_context=cross_ok)
        except (KeyError, TypeError, OSError, ValueError) as error:
            rejected[key] = getattr(error, "code", "damaged_detail_receipt")
    return accepted, rejected


def reusable_across_scopes(work, target, current_context, catalog, requested, age, clock=None):
    """Reuse fresh verified detail receipts from the current scope first, then compatible prior scopes/shifts.

    Because Five Star's ``/menu/menu-item/{itemId}/{rid}`` detail endpoint is
    shift-independent, a fresh receipt from another verified pickup context
    (same restaurant, delivery location, timezone, and identical item
    fingerprint) is safely reusable without re-fetching over the network.
    """
    accepted, rejected = {}, {}
    scopes = (work or {}).get("scopes") or {}
    # 1. Current exact context first (strict same-context validation)
    current_scopes = [s for s in scopes.values() if isinstance(s, dict) and s.get("context") == current_context]
    other_scopes = [s for s in scopes.values() if isinstance(s, dict) and s.get("context") != current_context]

    for scope in current_scopes:
        acc, rej = reusable(scope, target, catalog, requested, age, clock)
        accepted.update(acc)
        rejected.update(rej)

    # 2. Scan other scopes newest-first by last_bookend timestamp for remaining eligible items
    def _scope_recency(scope):
        bookend = scope.get("last_bookend") or {}
        before = bookend.get("before") or {}
        return str(before.get("observed_at") or "")

    other_scopes.sort(key=_scope_recency, reverse=True)
    eligible_keys = {k for k, item in catalog["items"].items() if item.get("eligible")}
    remaining = eligible_keys - accepted.keys()
    if not remaining:
        return accepted, rejected

    # Index remaining eligible keys by native item["id"] for cross-menu_id reuse
    remaining_by_item_id = {}
    for key in remaining:
        iid = str(catalog["items"][key].get("id") or "")
        if iid:
            remaining_by_item_id.setdefault(iid, []).append(key)

    for scope in other_scopes:
        entries = scope.get("entries") or {}
        for orig_key, receipt in entries.items():
            if not isinstance(receipt, dict):
                continue
            cand_keys = []
            if orig_key in remaining:
                cand_keys.append(orig_key)
            else:
                orig_item = receipt.get("item") or {}
                iid = str(orig_item.get("id") or "")
                for k in remaining_by_item_id.get(iid, ()):
                    if k in remaining:
                        cand_keys.append(k)
            for target_key in cand_keys:
                candidate = dict(receipt)
                candidate["reused_from_context"] = True
                if target_key != orig_key:
                    candidate["source_key"] = receipt.get("source_key", orig_key)
                    candidate["key"] = target_key
                try:
                    proven = prove_detail(
                        candidate,
                        target,
                        current_context,
                        catalog,
                        requested,
                        age,
                        clock,
                        allow_cross_context=True,
                    )
                except (KeyError, TypeError, OSError, ValueError):
                    continue
                accepted[target_key] = proven
                remaining.discard(target_key)
                rejected.pop(target_key, None)
        if not remaining:
            break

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
