"""Public descriptions for the local shallow dashboard. Never render diagnostic text."""
from __future__ import annotations

from grubhub_control_evidence import TRANSIENT_CONTROLS
from shallow_dialogs import LABELS


ACCESS = {
    "challenge_timeout": "Security check timed out",
    "consecutive_challenges": "Two consecutive security checks timed out on different setups",
    "access_denied": "Access denied",
    "rate_limited": "Provider rate limit reached",
    "inspection_inconclusive": "Could not verify page access",
    "headed_check_inconclusive": "Visible browser check was inconclusive",
    "headed_service_unavailable": "Visible browser service unavailable",
    "no_alternate_route": "No other connection available for the next check",
}

REASONS = {
    **ACCESS,
    "browser_profile_verification_failed": "Browser connection could not be verified",
    "proxy_verification_error": "Couldn’t verify the browser’s network connection",
    "profile_settings_conflict": "Browser settings conflicted with the active session",
    "backend_unavailable": "Browser service unavailable",
    "browser_response_invalid": "Browser service returned an invalid response",
    "browser_access_denied": "Browser service refused the request",
    "browser_rate_limited": "Browser service rate limit reached",
    "browser_transport_error": "Communication with the browser failed",
    "browser_interaction_error": "Couldn’t complete the page interaction",
    "browser_service_timeout": "Browser service timed out",
    "browser_scroll_bad_gateway": "Browser returned HTTP 502 while scrolling",
    "modal_dismissal_timeout": "Timed out closing a dialog",
    "timeout": "Visit timed out",
    "http_error": "Menu request returned an HTTP error",
    "response_not_json": "Menu response wasn’t JSON",
    "unsuccessful_payload": "Provider reported an unsuccessful menu request",
    "grubhub_branch_mismatch": "Grubhub showed a different branch",
    "store_feed_mismatch": "Menu data didn’t match the requested store",
    "store_path_or_id_mismatch": "Store URL or ID didn’t match the requested page",
    "inactive_listing": "Provider marked this listing inactive",
    "ordering_unavailable": "Online ordering unavailable during this visit",
    "delivery_only": "Listing offered delivery only",
    "menu_unavailable": "Provider marked the menu unavailable during this visit",
    "grubhub_listing_unavailable": "Grubhub marked the listing unavailable during this visit",
    "grubhub_region_unavailable": "Grubhub unavailable in this region",
    "delivery_menu_unavailable": "Delivery menu unavailable, pickup unknown",
    "pickup_closed_now": "Pickup marked closed during this visit",
    "pickup_preorder_only": "Preorder offered without a current pickup menu",
    "pickup_unavailable": "Pickup unavailable during this visit",
    "pickup_control_disabled": "Pickup button disabled",
    "pickup_control_blocked": "Page or dialog blocked the pickup controls",
    "pickup_control_missing": "Couldn’t find a pickup control",
    "pickup_switch_unconfirmed": "Couldn’t confirm the switch to pickup",
    "pickup_selection_unverified": "Couldn’t verify pickup was selected",
    "fulfillment_unverified": "Couldn’t verify how orders are fulfilled",
    "interaction_unverified": "Couldn’t confirm the page responded to an action",
    "pickup_mode_mismatch": "Menu failed the pickup mode check",
    "pickup_request_without_controls": "Page requested pickup data but showed no pickup controls",
    "delivery_without_pickup_controls": "Page requested delivery data but showed no pickup controls",
    "order_controls_timeout": "Timed out waiting for ordering controls",
    "menu_without_order_controls": "Menu appeared without ordering controls",
    "no_menu_or_restaurant_request": "No menu or restaurant data request detected",
    "empty_pickup_page": "Page stayed empty after requesting pickup data",
    "empty_delivery_page": "Page stayed empty after requesting delivery data",
    "grubhub_schedule_blocked": "Couldn’t finish scheduling pickup",
    "unsupported_scheduling_choice": "No supported pickup time to select",
    "scheduled_pickup_time_mismatch": "Pickup summary showed a different time than requested",
    "toast_pickup_unverified": "Couldn’t verify Toast takeout",
    "toast_page_not_found": "Toast ordering page not found",
    "toast_empty_menu": "Toast returned zero menu items",
    "toast_interaction_error": "Couldn’t complete the Toast page interaction",
    "toast_operation_error": "Toast menu operation failed",
    "toast_inventory_changed": "Toast menu changed during capture",
    "toast_dialog_cleanup_error": "Couldn’t close the Toast dialog",
    "toast_partial_catalog": "Toast reported more items than the menu showed",
    "unsupported_catalog": "Unsupported catalog format",
    "unsupported_menu_structure": "Unsupported menu layout",
    "catalog_invalid": "Catalog failed validation",
    "item_validation_error": "Menu item failed validation",
    "options_rejected": "Item options failed validation",
    "empty_inventory": "No menu items captured",
    "incomplete_inventory": "Couldn’t verify the full menu",
    "unresolved_scroll_gap": "Scrolling may have skipped part of the menu",
    "menu_scroll_limit": "Reached the scroll limit before verifying the full menu",
    "menu_scroll_stalled": "Menu stopped moving while scrolling",
    "missing_menu_sections": "Some menu categories didn’t load",
    "unverified_catalog_items": "Some catalog items couldn’t be verified on the menu",
    "conflicting_pickup_prices": "Same item showed different pickup prices",
    "conflicting_delivery_prices": "Same item showed different delivery prices",
    "oversized_retail_inventory": "Large retail catalog needs prepared food review",
}

ALIASES = {
    "unresolved": "challenge_timeout",
    "inventory_incomplete": "incomplete_inventory",
    "invalid_browser_response": "browser_response_invalid",
    "catalog_rejected": "catalog_invalid",
}
EXCEPTIONS = {
    "ValueError": "A value failed validation",
    "CalledProcessError": "Provider scraper exited with an error",
    "SystemExit": "Provider scraper stopped early",
    "TimeoutError": "Operation timed out",
    "RuntimeError": "Worker encountered a runtime error",
    "FileNotFoundError": "Required file missing",
    "KeyError": "Required field missing",
    "JSONDecodeError": "Couldn’t read JSON data",
    "ConnectionError": "Connection failed",
    "PermissionError": "Permission denied",
}
STAGES = {
    "target": "Listing validation failed",
    "browser": "Browser setup failed",
    "capture": "Menu capture failed",
    "calendar": "Pickup calendar check failed",
    "publication": "Menu validation or save failed",
}


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _count(value):
    return type(value) is int and 0 <= value <= 10_000_000


def _seconds(value):
    return type(value) in (int, float) and 0 <= value <= 86400


def hold_reason(value):
    code = value if isinstance(value, str) else ""
    return ACCESS.get(ALIASES.get(code, code), "Provider check needs review")


def describe(kind, status, metrics=None, exit_code=None, controls=None):
    """Flag a dialog separately while preserving the original diagnostic and retry code."""
    finding = _describe(kind, status, metrics, exit_code, controls)
    values = _mapping(metrics)
    dialog = _mapping(values.get("dialog_review"))
    reload = _mapping(values.get("scroll_reload"))
    state = _mapping((_mapping(controls) or _mapping(values.get("grubhub_controls"))).get("state"))
    seen = (dialog or state.get("dialog_visible") is True
            or reload.get("skip_reason") in ("dialog_visible", "dialog_and_challenge_frame"))
    if not seen or status not in ("failed", "incomplete") or finding["code"] in ACCESS:
        return finding
    details = [finding["reason"]]
    if finding["detail"]:
        details.append(finding["detail"])
    if _count(count := dialog.get("buttons")):
        details.append(f"{count} button" if count == 1 else f"{count} buttons")
    labels = dialog.get("labels")
    if isinstance(labels, list):
        names = [LABELS[k] for k in LABELS if k in labels]
        if names:
            details.append(", ".join(names))
    if dialog.get("screenshot") == "failed" and reload.get("screenshot") != "failed":
        details.append("Screenshot failed")
    return dict(finding, reason="Dialog needs review", detail=" · ".join(details))


def _describe(kind, status, metrics=None, exit_code=None, controls=None):
    """Prefer a reviewed finding to the original receipt. Only copy known labels and counts."""
    metrics = _mapping(metrics)
    controls = _mapping(controls) or _mapping(metrics.get("grubhub_controls"))
    state = _mapping(controls.get("state"))
    candidates = (kind, metrics.get("failure_kind"), status)
    codes = [ALIASES.get(v, v) for v in candidates if isinstance(v, str)]
    code = next((v for v in codes if v in REASONS), None)
    details = []
    if code is None:
        exception = next((v for v in codes if v in EXCEPTIONS), None)
        stage = metrics.get("failure_stage")
        reason = EXCEPTIONS.get(exception, "Worker stopped without a recognized failure code")
        if isinstance(stage, str) and stage in STAGES:
            reason = STAGES[stage]
            if exception:
                details.append(EXCEPTIONS[exception])
        if type(exit_code) is int and -255 <= exit_code <= 255:
            details.append(f"Worker exit {exit_code}")
        if _seconds(duration := metrics.get("duration_seconds")):
            details.append(f"{duration:g}s elapsed")
        return dict(reason=reason, detail=" · ".join(details), code=exception)

    rows = metrics.get("placements")
    if code == "menu_scroll_stalled":
        reload = _mapping(metrics.get("scroll_reload"))
        if reload.get("outcome") == "scroll_stalled":
            details.append("Still stalled after one refresh")
        elif reload.get("outcome") == "skipped":
            why = {"dialog_or_challenge_frame": "dialog or security frame (type not recorded)",
                   "dialog_visible": "dialog visible",
                   "challenge_frame": "security frame visible",
                   "dialog_and_challenge_frame": "dialog and security frame visible",
                   "access_check": "security check visible", "url_changed": "page changed",
                   "route_unverified": "unverified connection", "page_state_missing": "page state missing",
                   "unverified_store_or_mode": "unverified store or order mode"}
            details.append("Refresh skipped · " + why.get(str(reload.get("skip_reason")), "page could not be verified"))
            if reload.get("screenshot") == "failed":
                details.append("Screenshot failed")
    availability = _mapping(metrics.get("ordering_availability"))
    if code in ("menu_unavailable", "toast_empty_menu") and metrics.get("toast_menu_mode"):
        details.append("Menu items unavailable" if code == "menu_unavailable" else "No banner recorded")
        if metrics["toast_menu_mode"] == "delivery":
            details.append("Delivery selected · Pickup unknown")
    if code == "ordering_unavailable" and availability.get("banner") == "Pickup and delivery marked closed":
        details.append("Pickup and delivery marked closed")
    http_status = metrics.get("menu_http_status")
    if code == "http_error" and type(http_status) is int and 400 <= http_status <= 599:
        details.append(f"HTTP {http_status}")
    review = _mapping(metrics.get("count_review"))
    retail = _mapping(metrics.get("retail_inventory"))
    if code == "incomplete_inventory" and _count(rows) and rows == 0:
        code = "empty_inventory"
        mosaic = _mapping(metrics.get("mosaic_failure"))
        if _count(n := mosaic.get("cards")) and n:
            details.append(f"DoorDash displayed {n:,} menu cards" if n != 1 else "DoorDash displayed 1 menu card")
            stages = {"page": "page data", "category": "categories", "identity": "item IDs", "price": "prices",
                      "badges": "item badges", "description": "item text", "grids": "category counts",
                      "rendered": "visible items", "hours": "menu hours", "ranks": "rankings",
                      "projection": "menu fields"}
            field = stages.get(str(mosaic.get("stage")), "the menu")
            details.append(f"Couldn’t verify {field}")
    if (code == "toast_partial_catalog" and _count(review.get("ordinary_rows"))
            and _count(review.get("reported_total"))):
        details.append(f'{review["ordinary_rows"]:,} regular rows of {review["reported_total"]:,} reported')
    elif (code == "oversized_retail_inventory" and _count(retail.get("retail_placements"))
          and _count(retail.get("placements"))):
        details.append(f'{retail["retail_placements"]:,} of {retail["placements"]:,} rows in retail categories')
    elif code in ("conflicting_pickup_prices", "conflicting_delivery_prices") and _count(n := metrics.get("conflicting_prices")):
        details.append(f"{n:,} price conflicts" if n != 1 else "1 price conflict")
    elif code == "unverified_catalog_items" and _count(n := metrics.get("unverified_catalog_items")):
        details.append(f"{n:,} unverified items" if n != 1 else "1 unverified item")
    elif _count(rows) and rows:
        details.append(f"{rows:,} menu rows captured" if rows != 1 else "1 menu row captured")
    if controls.get("secondary") == "browser_scroll_bad_gateway":
        details.append(REASONS["browser_scroll_bad_gateway"])
    if code == "pickup_mode_mismatch" and state.get("delivery_address_prompt") is True:
        details.append("Grubhub showed “Switch to pickup” while reading prices")
    if code == "pickup_mode_mismatch" and state.get("delivery_price_match") is True:
        details.append("A menu price still matched delivery after pickup recovery"
                       if state.get("pickup_reset_attempted") else
                       "A menu price matched delivery while the pickup control was missing")
    if code == "pickup_switch_unconfirmed" and state.get("delivery_address_prompt") is True:
        details.append("Grubhub still showed “Switch to pickup”")
    if _seconds(elapsed := state.get("elapsed_s")):
        details.append(f"Waited {elapsed:.0f}s for controls" if elapsed >= 1 else "Waited under 1s for controls")
    if _count(cards := state.get("menu_cards")) and cards:
        details.append(f"{cards:,} visible items" if cards != 1 else "1 visible item")
        if code == "delivery_only":
            details.append("No menu saved on this visit")
    if isinstance(state.get("control_reload"), str) and state["control_reload"] in TRANSIENT_CONTROLS:
        details.append("Retried after a page refresh")
    if state.get("pickup_reset_attempted") is True:
        details.append("Tried to restore pickup during menu collection")
    if state.get("public_pin_applied") is True:
        details.append("Set a nearby public address")
        if state.get("post_pin_picker") == "no_switch":
            details.append("No “Switch location” button after redirect")
        elif state.get("post_pin_picker") == "target_absent":
            details.append("Requested store missing from location picker")
    if state.get("branch_recovery") == "switch_location":
        details.append("Tried “Switch location”")
    elif state.get("branch_recovery") == "public_address" and state.get("public_pin_applied") is not True:
        details.append("Tried a nearby public address")
    if state.get("fresh_branch_attempted") is True:
        details.append("Retried the original store in a fresh session on the same proxy")
    return dict(reason=REASONS[code], detail=" · ".join(details), code=code)
