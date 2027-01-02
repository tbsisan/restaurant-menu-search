"""Capture the current DoorDash pickup inventory without entering the itemPage queue."""
from argparse import Namespace
from pathlib import Path

import spike_doordash_network_capture as dd
from camoufox_rest_client import CamoufoxRestClient, ProxyVerificationError
from scrape_network_policy import require_capture_proxy


def _ordering_stop(discovery):
    """Keep storefront restrictions distinct from an unverified or stale menu."""
    page = discovery["final_page"]
    if (not page.get("url") or page.get("challenge_signal")
            or {"access denied", "verify you are human", "something went wrong"}.intersection(discovery["problem_signals"])):
        return None
    if discovery["stop_reason"] == "page_problem_signaled":
        for field, status in (("inactive_notice", "inactive_listing"),
                              ("menu_unavailable_notice", "menu_unavailable"),
                              ("ordering_unavailable_notice", "ordering_unavailable")):
            if page.get(field):
                return status, page[field]
    if discovery["stop_reason"] == "menu_selection_missing" and page.get("both_methods_closed"):
        return "ordering_unavailable", "Pickup and delivery marked closed"
    return None


def capture(target: dict, workdir: Path, profile_id: str, *, lookahead=False) -> dict:
    requested = target["url"]
    store_id = str(target.get("store_id") or dd.store_id_from_url(requested) or "")
    # Check the exact destination before navigation, including the numeric branch ID.
    dd.harvest_source_url(store_id, requested, requested, None)
    if target["provider"] != "doordash" or dd.fulfillment_type_from_url(requested) != "Pickup":
        raise ValueError("DoorDash shallow capture requires a pickup URL")
    client = CamoufoxRestClient("http://localhost:9377", profile_id)
    require_capture_proxy(client.proxy, "DoorDash shallow menu")
    try:
        return _inventory(client, target, workdir, requested, store_id, lookahead=lookahead)
    finally:
        # The outer shallow worker owns cleanup. Finish the independent
        # observer before that worker reads the last signal and closes tabs.
        if getattr(client, "watch", None):
            client.end_observation()


def _inventory(client, target, workdir, requested, store_id, *, lookahead=False):
    # open_tab checks the official backend and browser egress before navigation.
    # Keep this tab throughout discovery, even if the page opens another tab.
    try:
        tab = dd.cmd_open(client, Namespace(
            url=requested, latitude=target["latitude"], longitude=target["longitude"], timezone=target["timezone"],
        ))
    except SystemExit as exc:
        raise RuntimeError("DoorDash could not open the store page") from exc
    if client.route_verified is not True or not (client.egress_evidence or {}).get("verified"):
        raise ProxyVerificationError("DoorDash browser egress was not verified")
    identity = dd.verify_tab_store(client, tab, store_id)
    if identity["status"] != "match":
        raise ValueError(f"DoorDash store verification failed ({identity['status']})")
    live = identity["url"]
    dd.harvest_source_url(store_id, live, requested, None)
    output = workdir / "doordash.discovery.json"

    def checkpoint(items, progress):
        dd.write_discovery_checkpoint(output, store_url=live, store_id=store_id, items=items,
                                      discovery={"traversal": progress}, state="in_progress")

    started = dd.utc_timestamp()
    items, discovery = dd.collect_items(client, tab, progress_callback=checkpoint,
                                        blocked_screenshot=workdir / "evidence/pickup/page.png")
    observed = dd.utc_timestamp()
    dd.stamp_live_discovery_items(items, observed)
    discovery["egress"] = client.egress_evidence
    feed = discovery.get("structured") or {}
    collected = (discovery.get("collection_state") or {}).get("url")
    final = discovery["final_page"].get("url")
    # A fallback scroll cannot repair direct evidence of a different store or mode.
    if feed.get("error") in {"feed_identity_mismatch", "apollo_identity_mismatch", "card_identity_mismatch"}:
        raise ValueError("DoorDash feed identity mismatch")
    if final:
        dd.harvest_source_url(store_id, live, requested, None, collection_url=final,
                              previous_collection_url=collected)
    page = discovery["final_page"]
    stop = _ordering_stop(discovery)
    if stop:
        status, notice = stop
        # Keep the notice as evidence. The page may have rendered a menu
        # behind it, but this cannot establish pickup or item absence.
        dd.write_discovery_checkpoint(output, store_url=live, store_id=store_id, items=[],
                                      discovery=discovery, state=status)
        return {"ordering_status": status, "ordering_notice": notice,
                "inventory_complete": False, "items": [], "raw_path": output.name}
    history = dd.update_discovery_history(
        workdir / "doordash.discovery-history.json",
        store_url=live, store_id=store_id, requested_url=requested, verified_tab_url=live,
        items=items, discovery=discovery, observed_at=observed, started_at=started, timezone=target["timezone"],
    )
    snapshot = history["snapshots"][-1]
    complete = bool(collected and final and snapshot["absence_supported"]
                    and discovery["observed_item_count"] == len(items))
    dd.write_discovery_checkpoint(output, store_url=live, store_id=store_id, items=items,
                                  discovery=discovery, state="complete" if complete else "incomplete")
    result = {
        "inventory_complete": complete,
        "items": [{**item, "price_text": item.get("card_price")} for item in items],
        "restaurant": {"store_id": store_id, **discovery.get("restaurant", {})},
        "hours": feed.get("display_open_hours"),
        "menu_list": feed.get("menu_list", []),
        "menu_id": feed.get("menu_id"),
        "menu_name": feed.get("menu_name"),
        "source_url": requested,
        "final_url": dd.canonical_store_url(collected or live),
        "raw_path": output.name,
        "captured_at": observed,
        "stop_reason": discovery["stop_reason"],
        "warnings": snapshot["warnings"],
    }
    if discovery["stop_reason"] == "unverified_mosaic_inventory":
        result["mosaic_failure"] = {
            "cards": page.get("mosaic_card_count"), "stage": (feed.get("diagnostic") or {}).get("stage"),
        }
    if (reload := discovery.get("traversal", {}).get("scroll_reload")):
        result["scroll_reload"] = {k: reload[k] for k in ("outcome", "observed_item_count", "skip_reason", "screenshot")
                                   if k in reload}
        result["scroll_reload"]["same_menu"] = bool(collected and collected == final
                                                    and not discovery.get("problem_signals")
                                                    and not page.get("challenge_signal"))
    if (items and not complete and collected and final and not discovery.get("problem_signals")
            and not page.get("challenge_signal") and not page.get("inactive_notice")
            and discovery["stop_reason"] != "page_problem_signaled"
            and discovery["observed_item_count"] == len(items)):
        # Pickup URLs and branch identity were checked at both ends of
        # collection. A coverage warning cannot establish item absence.
        result["partial_items_verified"] = True
    if lookahead and complete:
        import shallow_lookahead as calendars
        result["pickup_calendar"] = calendars.collect("doordash", calendars.doordash,
                                                       client, tab, store_id, workdir)
    return result
