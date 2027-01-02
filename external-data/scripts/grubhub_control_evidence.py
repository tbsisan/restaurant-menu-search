"""Bounded evidence for unsuccessful Grubhub pickup visits."""
from __future__ import annotations

import json
import math
from pathlib import Path
import re

from menu_capture_storage import atomic_json

ARTIFACT = "grubhub-order-failure.json"
RAW = Path("pickup/menus/raw")
TRANSIENT_CONTROLS = frozenset({
    "no_menu_or_restaurant_request", "empty_pickup_page", "empty_delivery_page",
    "menu_without_order_controls",
})
NOTICES = {
    "delivery_only": "Delivery only",
    "menu_unavailable": "This menu isn't available right now",
    "grubhub_listing_unavailable": "Not available on Grubhub right now",
    "pickup_closed_now": "Pickup closed at observation",
    "pickup_preorder_only": "Preorder offered with no current pickup menu",
}
REASONS = set(NOTICES) | {
    "grubhub_region_unavailable", "grubhub_branch_mismatch", "delivery_menu_unavailable",
    *TRANSIENT_CONTROLS, "order_controls_timeout", "pickup_mode_mismatch",
    "pickup_switch_unconfirmed", "pickup_selection_unverified", "delivery_without_pickup_controls",
    "pickup_request_without_controls", "pickup_control_blocked", "pickup_control_disabled",
    "browser_scroll_bad_gateway", "grubhub_schedule_blocked",
}


def diagnostics(state):
    """Keep counts, known flags and mode labels, never arbitrary DOM text, request URLs or headers."""
    values = {}
    for key in ("menu_cards", "category_tabs", "restaurant_requests", "polls", "page_age_ms"):
        if type(state.get(key)) is int and state[key] >= 0:
            values[key] = state[key]
    elapsed = state.get("elapsed_s")
    if type(elapsed) in (float, int) and math.isfinite(elapsed) and elapsed >= 0:
        values["elapsed_s"] = round(elapsed, 2)
    for key in ("blocked", "dialog_visible", "request_matches_restaurant",
                "menu_unavailable_banner", "listing_unavailable", "region_unavailable",
                "order_settings_closed", "pickup_prompt", "pickup_switch", "pickup_header",
                "delivery_address_prompt", "address_pickup_actionable", "address_switch_attempted", "delivery_price_match",
                "delivery_only", "delivery_header", "next_pickup_header", "out_of_range",
                "schedule_apply_visible", "schedule_button_visible", "preorder_applied",
                "settings_whenfor_visible", "settings_update_visible",
                "pickup_switched", "clicked", "pickup_disabled", "delivery_paused",
                "delivery_switch", "delivery_switch_clicked", "delivery_prompt_dismissed", "empty_after_scroll",
                "public_pin_applied", "address_present", "pickup_reset_attempted", "fresh_branch_attempted"):
        if type(state.get(key)) is bool:
            values[key] = state[key]
    if state.get("document_state") in ("loading", "interactive", "complete"):
        values["document_state"] = state["document_state"]
    if re.fullmatch(r"[0-9]{1,24}", str(state.get("restaurant_id"))):
        values["restaurant_id"] = str(state["restaurant_id"])
    if state.get("delivery_price_match") is True and re.fullmatch(r"[0-9]{1,24}", str(state.get("price_item_id"))):
        values["price_item_id"] = str(state["price_item_id"])
    if re.fullmatch(r"(?:1[0-2]|[1-9]):[0-5]\d[ap]m", str(state.get("preorder_time"))):
        values["preorder_time"] = state["preorder_time"]
    for key in ("last_request_mode", "selected", "settings_selected"):
        if state.get(key) in ("PICKUP", "DELIVERY", None):
            values[key] = state.get(key)
    for key in ("offered", "actionable", "order_mode_closed", "settings_toggles"):
        if isinstance(state.get(key), list):
            values[key] = [m for m in ("PICKUP", "DELIVERY") if m in state[key]]
    if state.get("control_reload") in TRANSIENT_CONTROLS:
        values["control_reload"] = state["control_reload"]
    if state.get("branch_recovery") in ("switch_location", "public_address"):
        values["branch_recovery"] = state["branch_recovery"]
    if state.get("post_pin_picker") in ("target_absent", "no_switch"):
        values["post_pin_picker"] = state["post_pin_picker"]
    return values


def timeout_kind(state):
    """Name the observed condition without inferring why the page is empty."""
    if state.get("dialog_visible") or state.get("blocked"):
        return "pickup_control_blocked"
    if state.get("menu_cards") or state.get("category_tabs"):
        return "menu_without_order_controls"
    if state.get("menu_cards") == 0 and state.get("category_tabs") == 0:
        if state.get("restaurant_requests") == 0:
            return "no_menu_or_restaurant_request"
        if state.get("last_request_mode") == "PICKUP":
            return "empty_pickup_page"
        if state.get("last_request_mode") == "DELIVERY":
            return "empty_delivery_page"
    return "order_controls_timeout"


def transient_controls(reason, state, store):
    """Missing controls alone allow recovery. An explicit notice always wins."""
    if (not store or state.get("restaurant_id") != store or reason not in TRANSIENT_CONTROLS
            or state.get("document_state") not in ("complete", "interactive")
            or (state.get("restaurant_requests") and state.get("request_matches_restaurant") is False)
            or state.get("dialog_visible") is not False or timeout_kind(state) != reason):
        return False
    return not any(state.get(k) for k in (
        "menu_unavailable_banner", "listing_unavailable", "region_unavailable", "preorder_time",
        "delivery_only", "delivery_header", "delivery_paused", "delivery_address_prompt", "order_settings_closed",
        "order_mode_closed", "pickup_disabled", "pickup_header", "next_pickup_header",
        "offered", "selected", "pickup_prompt", "out_of_range", "schedule_apply_visible",
        "schedule_button_visible", "settings_toggles", "settings_whenfor_visible", "settings_update_visible",
    ))


def selection_kind(state):
    if (state.get("pickup_switched") or state.get("pickup_prompt")
            or state.get("delivery_address_prompt") or state.get("address_switch_attempted")):
        return "pickup_switch_unconfirmed"
    if state.get("dialog_visible") or state.get("blocked"):
        return "pickup_control_blocked"
    if state.get("pickup_disabled"):
        return "pickup_control_disabled"
    if state.get("offered") == [] and not state.get("selected"):
        if state.get("last_request_mode") == "DELIVERY":
            return "delivery_without_pickup_controls"
        if state.get("last_request_mode") == "PICKUP":
            return "pickup_request_without_controls"
    return "pickup_selection_unverified"


def save_failure(raw, client, tab, run_id, store, reason, state):
    """Persist the diagnosis before attempting an optional local screenshot."""
    if reason not in REASONS or not store:
        return
    record = dict(version=1, run_id=run_id, store_id=store, order_mode="pickup",
                  proxy_egress_verified=True, reason=reason, state=diagnostics(state))
    atomic_json(raw / ARTIFACT, record)
    try:
        shot = client.screenshot(tab)
        if isinstance(shot, bytes) and shot.startswith(b"\x89PNG\r\n\x1a\n"):
            path = raw / "grubhub-order-failure.png"
            path.write_bytes(shot)
            atomic_json(raw / ARTIFACT, dict(record, screenshot=path.name))
    except Exception:
        # The tab can be gone by the time the local browser service responds.
        pass


class VisitFailure(RuntimeError):
    def __init__(self, reason, state):
        self.reason = reason
        self.state = state
        super().__init__(f"Grubhub pickup visit failed ({reason})")


def read_failure(workdir, run_id, store):
    """The subprocess may have exited before producing a menu checkpoint."""
    try:
        data = json.loads((workdir / RAW / ARTIFACT).read_bytes())
        state = diagnostics(data["state"])
        kind = data["reason"]
        if (data["version"] != 1 or data["run_id"] != run_id or data["store_id"] != store
                or data["order_mode"] != "pickup" or data["proxy_egress_verified"] is not True
                or kind not in REASONS or (kind in NOTICES and state.get("restaurant_id") != store)):
            return None
        # Never promote an error code alone to an ordering notice.
        if kind == "delivery_only" and not delivery_only(state):
            return None
        if (kind in {"pickup_closed_now", "pickup_preorder_only", "menu_unavailable", "grubhub_listing_unavailable",
                     "delivery_menu_unavailable"} and
                (empty_menu_reason(state) if state.get("empty_after_scroll") else terminal_reason(state)) != kind):
            return None
        return VisitFailure(kind, state)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def delivery_only(state):
    return bool(state.get("delivery_only")) or (
        state.get("delivery_header") and not state.get("offered") and not state.get("delivery_address_prompt")
        and not state.get("pickup_prompt") and not state.get("pickup_header")
        and state.get("request_matches_restaurant") and state.get("last_request_mode") == "DELIVERY"
    )


def empty_menu_reason(state):
    """Only after verified pickup, stable bottom and an unsuccessful catalog fallback."""
    if (state.get("empty_after_scroll") is not True or not state.get("restaurant_id")
            or state.get("document_state") != "complete" or state.get("dialog_visible") is not False
            or state.get("menu_cards") != 0 or state.get("category_tabs") != 0
            or state.get("selected") != "PICKUP" or state.get("last_request_mode") == "DELIVERY"
            or (state.get("restaurant_requests") and not state.get("request_matches_restaurant"))
            or any(state.get(k) for k in ("blocked", "out_of_range", "region_unavailable", "delivery_only",
                                          "delivery_header", "delivery_address_prompt", "pickup_prompt", "schedule_apply_visible",
                                          "schedule_button_visible", "settings_toggles", "settings_whenfor_visible",
                                          "settings_update_visible"))):
        return None
    if state.get("listing_unavailable"):
        return "grubhub_listing_unavailable"
    if "PICKUP" in (state.get("order_mode_closed") or []):
        return "pickup_closed_now"
    if state.get("menu_unavailable_banner"):
        return "menu_unavailable"
    if state.get("preorder_time"):
        return "pickup_preorder_only"


def terminal_reason(state, wanted="PICKUP", *, preorder_applied=False):
    """Only call after normal selection and scheduling opportunities have elapsed."""
    if (not state.get("request_matches_restaurant") or state.get("document_state") != "complete"
            or any(state.get(k) for k in ("blocked", "dialog_visible", "pickup_prompt", "out_of_range",
                                          "delivery_address_prompt", "schedule_apply_visible", "schedule_button_visible",
                                          "settings_toggles", "settings_whenfor_visible", "settings_update_visible"))):
        return None
    if (wanted == "PICKUP" and not preorder_applied and state.get("pickup_disabled")
            and wanted in (state.get("order_mode_closed") or [])
            and state.get("selected") != wanted and wanted not in (state.get("actionable") or [])):
        return "pickup_closed_now"
    if state.get("menu_cards") != 0 or state.get("category_tabs") or state.get("offered"):
        return None
    if state.get("listing_unavailable"):
        return "grubhub_listing_unavailable"
    if state.get("menu_unavailable_banner"):
        if state.get("last_request_mode") == wanted:
            return "menu_unavailable"
        if (wanted == "PICKUP" and state.get("last_request_mode") == "DELIVERY"
                and state.get("order_settings_closed") and state.get("category_tabs") == 0):
            return "delivery_menu_unavailable"
    return None
