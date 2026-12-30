"""Catalog-only recovery for a disabled Clover store with a failed modern handoff."""
from collections import Counter
from datetime import datetime, timezone
import json
import re
import time

from camoufox_rest_client import CamoufoxRestClient
from clover_capture_storage import read_json_artifact
from clover_catalog import money
from clover_discovery import INITIAL_PAYLOAD_TIMEOUT_S, INITIAL_POLL_S, legacy_menu_url
from menu_capture_storage import atomic_json, load_checkpoint
from scrape_clover_menu import SNAPSHOT_JS
from scrape_network_policy import require_capture_proxy


def disabled_store(snapshot, target):
    """Only a visible, named store-wide notice paired with one observed menu."""
    if not legacy_menu_url(snapshot, target["url"]):
        return None
    merchants = snapshot.get("legacy_menu_merchants")
    disabled = snapshot.get("legacy_disabled") or {}
    name, notice = disabled.get("name"), disabled.get("notice")
    if (not isinstance(merchants, list) or len(merchants) != 1
            or not re.fullmatch(r"[A-Za-z0-9_-]+", merchants[0])
            or (target.get("store_id") and target["store_id"] != merchants[0])
            or not name or not notice
            or notice.replace("’", "'") != name.replace("’", "'") + " isn't accepting online orders right now."):
        return None
    return merchants[0], name, notice


def failed_handoff(output, run_id, target):
    """Require the current job's last failed navigation, never a generic timeout."""
    report = load_checkpoint(str(output) + ".attempts.json")
    if (not report or report.get("run_id") != run_id or report.get("status") != "attempt_limit"
            or report.get("source_url") != target["url"] or report.get("order_mode") != "pickup"
            or not report.get("attempts")):
        return None
    last = report["attempts"][-1]
    if (last.get("kind") != "browser_transport_error" or last.get("http_status") not in (502, 504)
            or not last.get("evidence")):
        return None
    proof = read_json_artifact(last["evidence"])
    if (proof.get("attempt_label") != f"{run_id}-attempt-{last['attempt']}-bootstrap"
            or proof.get("source_url") != target["url"] or not proof.get("observations")
            or proof.get("traversal", {}).get("stop_reason") != "browser_error"):
        return None
    handoff = proof["observations"][-1]
    if handoff.get("status") != "legacy_storefront":
        return None
    snapshot = read_json_artifact(handoff["artifact"])
    if (disabled_store(snapshot, target)
            and handoff["alternate_url"] == legacy_menu_url(snapshot, target["url"])):
        return snapshot
    return None


# Read only the same-origin public menu the storefront itself requested.
# The REST browser does not expose previously loaded response bodies.
READ_MENU = r"""(async () => {
  const path = __MENU_PATH__;
  if (!performance.getEntriesByName(location.origin + path, 'resource').length) return null;
  const response = await fetch(path, {mode:'same-origin', redirect:'error', cache:'force-cache',
                                      signal:AbortSignal.timeout(__TIMEOUT_MS__)});
  if (!response.ok || response.url !== location.origin + path) return null;
  const menu = await response.json();
  const cards = [...document.querySelectorAll('[data-testid="card"]')].map(el => ({
    id:el.id, name:el.querySelector('h3')?.innerText.trim(),
    price:el.querySelector('[data-testid="card-item-price"]')?.innerText.trim()
  }));
  return {menu, cards, snapshot:__SNAPSHOT__};
})()""".replace("__SNAPSHOT__", SNAPSHOT_JS)


def inventory(target, prior, data):
    """Validate the old menu independently without inventing modern pricing metadata."""
    store = disabled_store(prior, target)
    snapshot = data["snapshot"]
    if (not store or store != disabled_store(snapshot, target) or prior["url"] != snapshot["url"]
            or prior["legacy_item_ids"] != snapshot["legacy_item_ids"]):
        raise ValueError("Clover merchant, ordering notice or inventory changed")
    mid, name, notice = store
    menu, cards = data["menu"], data["cards"]
    items = {i["id"]: i for i in menu["items"]}
    if len(items) != len(menu["items"]) or not items:
        raise ValueError("Duplicate or empty Clover item inventory")
    categories = menu["categories"]
    placements = [(cid, iid) for cid, c in categories.items() for iid in c["items"]]
    expected = [(cid, i["id"]) for i in items.values() for cid in i["categoryIds"]]
    placements.extend((None, i["id"]) for i in items.values() if not i["categoryIds"])
    if (Counter(x for x in placements if x[0] is not None) != Counter(expected)
            or Counter(iid for _, iid in placements) != Counter(snapshot["legacy_item_ids"])
            or [c["id"] for c in cards] != snapshot["legacy_item_ids"]):
        raise ValueError("Legacy Clover category membership differs from storefront")
    for card in cards:
        item = items[card["id"]]
        if (not item["name"].strip() or item["name"].strip() != card.get("name")
                or type(item["price"]) is not int or item["price"] < 0
                or money(item["price"]) != card.get("price") or type(item["available"]) is not bool):
            raise ValueError("Legacy Clover name, displayed price or availability mismatch")
    rows = []
    for cid, iid in placements:
        item = items[iid]
        category = categories[cid] if cid is not None else {}
        if category.get("id") != cid:
            raise ValueError("Legacy Clover category ID mismatch")
        rows.append({"item_id": iid, "section_id": cid, "section": category.get("name") or "Uncategorized",
                     "name": item["name"], "description": item.get("description") or "",
                     "price_text": money(item["price"]), "price_cents": item["price"],
                     "price_type": "unknown", "currency": "USD", "available": False,
                     "catalog_available": item["available"], "ordering_status": "ordering_unavailable"})
    return {"scope": "catalog_only", "ordering_notice": notice, "inventory_complete": True,
            "capture_method": "clover-legacy-disabled", "items": rows, "source_url": target["url"],
            "final_url": snapshot["url"], "restaurant": {"name": name, "id": mid, "store_id": mid},
            "fulfillment": {"verified": False, "mode": "unknown"}, "review_flags": ["price_type_unknown"]}


def recover(target, output, run_id, profile_id):
    prior = failed_handoff(output, run_id, target)
    if not prior:
        return None
    client = CamoufoxRestClient("http://localhost:9377", profile_id)
    require_capture_proxy(client.proxy, "Clover disabled catalog recovery")
    tab = client.open_tab(target["url"], target["latitude"], target["longitude"], target["timezone"])
    try:
        if client.route_verified is not True:
            raise ValueError("Clover recovery requires verified proxy egress")
        deadline = time.monotonic() + INITIAL_PAYLOAD_TIMEOUT_S
        while (remaining := deadline - time.monotonic()) > 0:
            current = client.evaluate(tab, SNAPSHOT_JS, timeout=remaining)
            if current.get("flight_scripts") or current.get("cards") or current.get("known_blocker"):
                return None
            if legacy_menu_url(current, target["url"]):
                break
            time.sleep(min(INITIAL_POLL_S, remaining))
        else:
            return None
        store = disabled_store(current, target)
        if not store or store != disabled_store(prior, target) or current["url"] != prior["url"]:
            return None
        path = f"/oloservice/v1/merchants/{store[0]}/menu"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        expression = READ_MENU.replace("__MENU_PATH__", json.dumps(path)).replace(
            "__TIMEOUT_MS__", str(int(remaining * 1000)))
        data = client.evaluate(tab, expression, timeout=remaining)
        if not data:
            return None
        result = inventory(target, prior, data)
        captured_at = datetime.now(timezone.utc).isoformat()
        raw = output.with_suffix(".legacy-unavailable.json")
        atomic_json(raw, {"run_id": run_id, "source_url": target["url"], "menu_path": path,
                          "proxy_verified": True, "captured_at": captured_at, "prior": prior, **data})
        return {**result, "captured_at": captured_at, "raw_path": raw.name}
    finally:
        client.close_tab(tab, strict=True)
