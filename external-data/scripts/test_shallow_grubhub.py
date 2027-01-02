"""Offline tests that run the actual Grubhub CLI against a fake menu tab."""
import hashlib
import json
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

import shallow_grubhub as adapter
import grubhub_category_recovery as recovery
from menu_virtualized_discovery import Observation, Viewport
from test_grubhub_menu import gh


TARGET = {
    "provider": "grubhub", "canonical_id": "dr-example", "store_id": "12",
    "url": "https://www.grubhub.com/restaurant/example/12",
    "name": "Example", "street": "123 Main St", "city": "Taylor",
    "latitude": 42.23, "longitude": -83.27, "timezone": "America/Detroit",
}


@pytest.fixture
def visit(tmp_path, monkeypatch):
    proxy = {"host": "fixture", "port": "8000", "username": "fixture", "password": "fixture"}
    for key, value in proxy.items():
        monkeypatch.setenv("CAMOUFOX_PROXY_" + key.upper(), value)
    client = Mock(proxy=proxy, route_verified=True)
    client.open_tab.return_value = "tab"
    client.screenshot.return_value = None
    client.dismiss_modal.return_value = False
    header = {"tabs": ["Tacos"], "url": TARGET["url"], "hours": ["Mo-Fr 10:00-21:00"],
              "rating": {"ratingValue": "4.2", "ratingCount": "15"}}
    frame = {"y": 1000, "height": 1000, "total": 2000, "page_url": TARGET["url"], "selected_mode": "PICKUP"}
    mode = {"selected_mode": "pickup", "ui_verified": True, "last_restaurant_request_mode": "PICKUP"}
    menu = [{"id": "11", "name": "Taco", "description": "Corn tortilla", "price": "$4.50+",
             "category_id": "1", "category_name": "Tacos", "button_text": "Best Seller"}]
    extra = {"available": True, "restaurant_id": "12", "categories": [{"id": "2", "name": "Breakfast"}],
             "items": [{"id": "22", "name": "Breakfast taco", "category_name": "Breakfast", "category_id": "2",
                        "available": False, "price": "$6", "is_popular": True}]}
    # A lost page has no recoverable branch unless the test supplies one.
    values = {gh.CATEGORY_TABS_JS: header, gh.SCROLL_STATE_JS: frame, gh.EXTRACT_JS: menu,
              gh.ORDER_MODE_STATE_JS: {}, "location.href": "about:blank"}
    client.evaluate.side_effect = lambda tab, js: values[js]
    monkeypatch.setattr(gh, "CamoufoxRestClient", lambda *args: client)
    monkeypatch.setattr(gh, "select_order_mode", lambda *a, **kw: mode)
    monkeypatch.setattr(gh, "capture_options", lambda *a, **kw: pytest.fail("unexpected item details"))
    monkeypatch.setattr(gh, "fetch_full_catalog", lambda *a: extra)
    monkeypatch.setattr(gh.time, "sleep", lambda _: None)

    def run(argv, env, check):
        assert check and argv[:2] == [sys.executable, str(adapter.SCRAPER)]
        assert argv[argv.index("--order-mode") + 1] == "pickup"
        assert "--no-options" in argv and "--revisit-categories" in argv
        assert not any(flag.startswith("--incremental") for flag in argv)
        assert argv[argv.index("--user") + 1] == "fixture"
        monkeypatch.setattr(sys, "argv", argv[1:])
        gh.main()

    monkeypatch.setattr(adapter.subprocess, "run", run)
    return header, frame, mode


def test_inventory_only_includes_dayparts_and_feedback(tmp_path, visit):
    output = adapter.capture(TARGET, tmp_path, "fixture")
    assert output["inventory_complete"] and (tmp_path / output["raw_path"]).is_file()
    assert output["hours"] == ["Mo-Fr 10:00-21:00"]
    assert output["restaurant"]["rating"] == 4.2
    taco, breakfast = output["items"]
    assert taco["item_id"] == "11" and taco["price_text"] == "$4.50+" and taco["is_best_seller"]
    assert taco["description"] == "Corn tortilla" and taco["section"] == "Tacos"
    assert breakfast["is_popular"] and breakfast["daypart_unavailable_now"] and not breakfast["available"]
    assert not list(tmp_path.rglob("*options*"))


@pytest.mark.parametrize("case", ["modal", "header", "blocked", "wrong_branch", "wrong_request",
                                  "stale_request", "mode_change"])
def test_explicit_delivery_only_visits_keep_separate_catalog(tmp_path, visit, monkeypatch, case):
    import shallow_harvest as harvest

    attempt = tmp_path / "attempts/one"
    _, frame, _ = visit
    frame["selected_mode"] = "PICKUP" if case == "mode_change" else "DELIVERY"
    client = gh.CamoufoxRestClient()
    proof = dict(restaurant_id="99" if case == "wrong_branch" else "12",
                 delivery_only=case != "header", delivery_prompt_dismissed=case != "blocked",
                 delivery_header=True, request_matches_restaurant=True, last_request_mode="DELIVERY")
    calls = []

    def select(client, tab, mode, **kwargs):
        calls.append(mode)
        assert kwargs["expected_restaurant_id"] == "12"
        if mode == "pickup":
            raise gh.PickupUnavailable("Delivery only", "delivery_only", proof)
        return dict(ui_verified=True, selected_mode="delivery", delivery_request_matches_branch=case != "wrong_request",
                    last_restaurant_request_mode="PICKUP" if case == "stale_request" else "DELIVERY")

    monkeypatch.setattr(gh, "select_order_mode", select)
    fetch = Mock(wraps=gh.fetch_full_catalog)
    monkeypatch.setattr(gh, "fetch_full_catalog", fetch)
    if case in ("blocked", "wrong_branch", "wrong_request", "stale_request", "mode_change"):
        with pytest.raises(ValueError if case == "mode_change" else SystemExit) as failure:
            adapter.capture(TARGET, attempt, "fixture")
        if case != "mode_change":
            assert failure.value.code == 2
            fetch.assert_not_called()
        assert not list(attempt.rglob("grubhub-menu-12.json"))
        return
    doc = adapter.capture(TARGET, attempt, "fixture", lookahead=True)
    assert calls == ["pickup", "delivery"] and client.open_tab.call_count == 1
    assert fetch.call_args.args[-1] == "delivery"
    assert doc["inventory_complete"] and doc["scope"] == "catalog_only"
    assert doc["ordering_notice"] == "Delivery only" and "pickup_calendar" not in doc
    assert [item["item_id"] for item in doc["items"]] == ["11", "22"]
    assert not (attempt / "pickup/menus/grubhub-menu-12.json").exists()
    assert harvest.publish(attempt, TARGET, doc, 30, doc["captured_at"])
    assert harvest.completed(tmp_path / "menu.json", TARGET)
    assert doc["price_basis"] == "delivery" and all(item["available"] is False for item in doc["items"])


@pytest.mark.parametrize("case", ["recovered", "redirect", "blocked"])
def test_blank_then_reload_requires_same_branch_and_pickup(tmp_path, visit, monkeypatch, case):
    from types import SimpleNamespace
    from menu_browser_interactions import _RELOAD_STATE_JS

    client = gh.CamoufoxRestClient()
    evaluate = client.evaluate.side_effect
    def read(tab, js):
        if js == _RELOAD_STATE_JS:
            return dict(url=TARGET["url"], y=0, blocked=case == "blocked", title="Restaurant")
        if js == "location.href":
            return TARGET["url"] if case != "redirect" else "https://www.grubhub.com/restaurant/shop/99"
        return evaluate(tab, js)
    client.evaluate.side_effect = read
    blank = dict(restaurant_id="12", restaurant_requests=0, menu_cards=0, category_tabs=0,
                 document_state="complete", dialog_visible=False)
    timeout = gh.OrderControlsTimeout(SimpleNamespace(value=blank, elapsed_s=90, attempts=90))
    select = Mock(side_effect=[timeout, visit[2]])
    monkeypatch.setattr(gh, "select_order_mode", select)
    if case == "recovered":
        doc = adapter.capture(TARGET, tmp_path, "fixture")
        assert doc["inventory_complete"] and doc["items"][0]["name"] == "Taco"
        assert select.call_count == 2
        for call in select.call_args_list:
            assert call.args[2] == "pickup" and call.kwargs["expected_restaurant_id"] == "12"
        assert doc["control_reload"] == "no_menu_or_restaurant_request"
    else:
        with pytest.raises(gh.ControlFailure) as error:
            adapter.capture(TARGET, tmp_path, "fixture")
        assert error.value.reason == ("grubhub_branch_mismatch" if case == "redirect" else "no_menu_or_restaurant_request")
        select.assert_called_once()
    client.open_tab.assert_called_once()
    assert client.refresh.call_count == int(case != "blocked")


def test_partial_inventory_is_kept_separate(tmp_path, visit):
    header, _, _ = visit
    header["tabs"].append("Drinks")
    output = adapter.capture(TARGET, tmp_path, "fixture")
    assert not output["inventory_complete"] and "candidate" in output["raw_path"]


def test_missing_section_keeps_rendered_cards_only(tmp_path, visit):
    import shallow_harvest as worker
    from report_shallow_pilot import report_row
    from shallow_partial import verified_subset

    header, _, _ = visit
    header["tabs"].append("Drinks")
    attempt = tmp_path / "grubhub" / TARGET["canonical_id"] / "attempts/one"
    attempt.mkdir(parents=True)
    doc = adapter.capture(TARGET, attempt, "fixture")
    finished = "2026-12-30T17:00:00Z"
    assert not worker.publish(attempt, TARGET, doc, 10, finished)
    receipt = dict(target=TARGET, status="incomplete", failure_kind="missing_menu_sections",
                   duration_seconds=10, finished_at=finished)
    (attempt / "result.json").write_text(json.dumps(receipt))
    subset = verified_subset(TARGET, attempt, receipt)
    assert subset and subset["inventory_complete"] is False
    assert [i["name"] for i in subset["items"]] == ["Taco"]
    assert subset["ordering_status"] == "pickup_verified"
    row = report_row(tmp_path, TARGET)
    assert row["partial_pickup_rows"] == 1 and row["partial_catalog_rows"] is None
    assert not (attempt.parent.parent / "menu.json").exists()
    progress = attempt / "pickup/menus/raw/grubhub-discovery-progress.json"
    dom = json.loads(progress.read_bytes())
    for changed in (dict(dom, run_id="other"), dict(dom, order_mode="delivery"),
                    dict(dom, items=[dict(dom["items"][0], price="$0.01")])):
        progress.write_text(json.dumps(changed))
        assert verified_subset(TARGET, attempt, receipt) is None


@pytest.mark.parametrize("part,key,value", [
    (0, "url", "https://www.grubhub.com/restaurant/other/99"),
    (1, "page_url", "https://www.grubhub.com/restaurant/other/99"),
    (1, "selected_mode", "DELIVERY"),
    (2, "ui_verified", False),
    (2, "last_restaurant_request_mode", "DELIVERY"),
])
def test_redirect_or_wrong_mode_rejected(tmp_path, visit, part, key, value):
    visit[part][key] = value
    with pytest.raises(ValueError, match="mismatch"):
        adapter.capture(TARGET, tmp_path, "fixture")


def test_redirected_branch_stops_before_menu_scroll(tmp_path, visit):
    header, _, _ = visit
    header["url"] = "https://www.grubhub.com/restaurant/other/99"
    client = gh.CamoufoxRestClient()
    with pytest.raises(ValueError, match="restaurant identity mismatch .*requested=12, observed=99"):
        adapter.capture(TARGET, tmp_path, "fixture")
    assert all(call.args[1] != gh.EXTRACT_JS for call in client.evaluate.call_args_list)
    client.scroll.assert_not_called()


@pytest.mark.parametrize("phase", ["item extraction", "scroll check"])
def test_delivery_mid_scroll_stops_before_another_frame(tmp_path, visit, phase):
    client = gh.CamoufoxRestClient()
    evaluate = client.evaluate.side_effect
    reads = 0

    def change_method(tab, js):
        nonlocal reads
        result = evaluate(tab, js)
        if js == gh.EXTRACT_JS:
            reads += 1
            if reads == 2:
                if phase == "item extraction":
                    return [dict(result[0], id="delivery-price", selected_mode="DELIVERY")]
                return []  # Koja's last scroll had no mounted items.
        if js == gh.SCROLL_STATE_JS and reads == 2 and phase == "scroll check":
            return dict(result, selected_mode="DELIVERY")
        return result

    client.evaluate.side_effect = change_method
    with pytest.raises(gh.ControlFailure, match="pickup mode mismatch during " + phase):
        adapter.capture(TARGET, tmp_path, "fixture")
    assert reads == 2
    progress = json.loads(next(tmp_path.rglob("grubhub-discovery-progress.json")).read_text())
    assert [item["id"] for item in progress["items"]] == ["11"]
    assert not progress["complete"] and not list(tmp_path.rglob("grubhub-menu-*.json"))


@pytest.mark.parametrize("phase", ["item extraction", "scroll check"])
def test_switch_to_pickup_overrides_stale_pickup_during_scroll(tmp_path, visit, phase):
    client = gh.CamoufoxRestClient()
    evaluate = client.evaluate.side_effect
    reads = 0

    def change_method(tab, js):
        nonlocal reads
        result = evaluate(tab, js)
        if js == gh.EXTRACT_JS:
            reads += 1
            if reads == 2:
                if phase == "item extraction":
                    return [dict(result[0], price="$6.65+", delivery_address_prompt=True)]
                return []
        if js == gh.SCROLL_STATE_JS and reads == 2 and phase == "scroll check":
            return dict(result, delivery_address_prompt=True)
        return result

    client.evaluate.side_effect = change_method
    with pytest.raises(gh.ControlFailure, match="Switch to pickup during " + phase):
        adapter.capture(TARGET, tmp_path, "fixture")
    saved = json.loads(next(tmp_path.rglob("grubhub-order-failure.json")).read_text())
    failure = adapter.read_failure(tmp_path, saved["run_id"], "12")
    assert failure.reason == "pickup_mode_mismatch" and failure.state["delivery_address_prompt"]
    progress = json.loads(next(tmp_path.rglob("grubhub-discovery-progress.json")).read_text())
    assert [item["price"] for item in progress["items"]] == ["$4.50+"]
    assert not progress["complete"] and not list(tmp_path.rglob("grubhub-menu-*.json"))


def test_bad_target_or_missing_route_never_launches(tmp_path, monkeypatch):
    monkeypatch.setattr(adapter.subprocess, "run", lambda *a, **kw: pytest.fail("must not run"))
    with pytest.raises(ValueError, match="registered"):
        adapter.capture({**TARGET, "store_id": "999"}, tmp_path, "fixture")
    for prefix in ("CAMOFOX", "CAMOUFOX"):
        monkeypatch.delenv(prefix + "_PROXY_HOST", raising=False)
    with pytest.raises(RuntimeError, match="configured proxy"):
        adapter.capture(TARGET, tmp_path, "fixture")


@pytest.mark.parametrize("change", [
    None, "earlier_gap", "forward_cards", "resume_cards", "new_at_backtrack",
    "cards_after_gap", "offscreen_cards", "catalog_mismatch", "other_store", "no_catalog",
    "footer_overshoot", "footer_reversal", "missing_dom_card", "changed_daypart_id",
    "daypart_available", "changed_digest", "wrong_mode", "wrong_run",
    "large_blank_footer", "empty_backtracks_mounted", "exact_ids", "wrong_ids", "stale_ids",
    "missing_ids", "malformed_ids", "repeated_label", "unavailable_not_proven",
])
def test_only_catalog_confirmed_empty_footer_can_resolve_a_gap(tmp_path, visit, change):
    """Model the Dec 29 blank footer and Jonna's supplemental unavailable items."""
    out = adapter.capture(TARGET, tmp_path, "fixture")
    path = tmp_path / out["raw_path"]
    menu = json.loads(path.read_text())
    notes = menu["extraction_notes"]
    notes["overlap_review_required"] = True
    trace = [
        {"motion": motion, "visible_item_count": count, "extraction": {"mounted_items": count},
         "observed_item_count": 1, "new_items": 0, "updated_items": 0, "at_bottom": bottom}
        for motion, count, bottom in [
            ("initial", 1, False), ("forward", 0, False), ("backtrack", 1, False),
            ("resume", 0, False), ("forward", 0, True), ("forward", 0, True),
        ]
    ]
    gap = {"frame": 2, "previous_keys": ["11"], "forward_keys": [], "resume_keys": [],
           "status": "unresolved", "reason": "no_overlap_bridge",
           "backtracks": [{"visible_keys": ["11"], "anchor_overlap_count": 1}]}
    notes["traversal"].update(scroll_trace=trace, frames=len(trace), overlap_gaps=[gap], overlap_review_required=True)
    catalog_path = path.parent / "raw/grubhub-full-catalog.json"
    catalog = json.loads(catalog_path.read_text())
    assert catalog["schema_version"] == 2 and catalog["placements"] == [["Breakfast", "22"]]
    if change in ("exact_ids", "wrong_ids", "stale_ids", "missing_ids", "malformed_ids", "unavailable_not_proven"):
        # An actual gap in the menu requires exact catalog evidence.
        gap.update(forward_keys=["11"], resume_keys=["11"])
        catalog["placements"].append(["Tacos", "11"])
        if change == "wrong_ids":
            catalog["placements"][1][1] = "101"
        if change == "stale_ids":
            catalog["run_id"] = "other"
        if change == "missing_ids":
            del catalog["placements"]
        if change == "malformed_ids":
            catalog["placements"][1] = None
    else:
        catalog["schema_version"] = 1
        del catalog["placements"], catalog["run_id"]
    if change in ("large_blank_footer", "empty_backtracks_mounted"):
        gap["backtracks"] = [{"visible_keys": [], "anchor_overlap_count": 0}]
        trace[2]["visible_item_count"] = 0
        if change == "large_blank_footer":
            trace[2]["extraction"]["mounted_items"] = 0
    catalog.update(item_count=2, categories=[{"name": "Tacos ", "item_count": 1},
                                             {"name": "Breakfast", "item_count": 1}])
    if change == "repeated_label":
        catalog["categories"].append({"name":"Breakfast", "item_count":1})
    if change == "earlier_gap":
        notes["traversal"]["overlap_gaps"].append(dict(gap))
    if change == "forward_cards":
        gap["forward_keys"] = ["33"]
    if change == "resume_cards":
        gap["resume_keys"] = ["44"]
    if change == "new_at_backtrack":
        trace[2]["new_items"] = 1
    if change == "cards_after_gap":
        trace[4]["visible_item_count"] = 1
    if change == "offscreen_cards":
        trace[4]["extraction"]["mounted_items"] = 1
    if change == "catalog_mismatch":
        catalog["categories"][0]["name"] = "Desserts"
    if change == "other_store":
        catalog["restaurant_id"] = "99"
    if change in ("footer_overshoot", "footer_reversal"):
        gap.update(reason="frontier_not_restored", forward_y=4264,
                   resume_y=4376 if change == "footer_overshoot" else 4152)
    receipt = menu["daypart_coverage"]["slices"][0]["receipt"]
    source_path = Path(receipt["path"])
    source = json.loads(source_path.read_text())
    source["extraction_notes"] = notes
    source_path.write_text(json.dumps(source))
    receipt["sha256"] = hashlib.sha256(source_path.read_bytes()).hexdigest()
    dom_path = path.parent / "raw/grubhub-discovery-progress.json"
    dom = json.loads(dom_path.read_text())
    dom["traversal"] = notes["traversal"]
    if change == "missing_dom_card":
        dom["items"][0]["id"] = "77"
    if change == "wrong_run":
        dom["run_id"] = "different"
    if change == "wrong_mode":
        dom["order_mode"] = "delivery"
    dom_path.write_text(json.dumps(dom))
    if change == "changed_digest":
        receipt["sha256"] = "0" * 64
    if change == "changed_daypart_id":
        menu["menu"]["sections"][1]["items"][0]["platform_item_id"] = "44"
    if change in ("daypart_available", "unavailable_not_proven"):
        menu["menu"]["sections"][1]["items"][0]["available"] = True
    path.write_text(json.dumps(menu))
    catalog_path.write_text(json.dumps(catalog))
    if change == "no_catalog":
        catalog_path.unlink()
    replay = adapter._read_inventory(tmp_path, TARGET["url"], "12", notes["run_id"])
    expected = change in (None, "footer_overshoot", "large_blank_footer", "exact_ids")
    assert replay["inventory_complete"] is expected
    assert bool(replay["overlap_resolution"]) is expected
    assert replay["overlap_review_required"]  # Original evidence retained.


@pytest.mark.parametrize("footer", [False, True])
@pytest.mark.parametrize("failure", [None, "unknown_id", "bad_anchor", "jump", "reversal", "wrong_direction",
                                     "untied_cards", "new_after", "suffix", "missing_tail"])
def test_legacy_recovery_requires_connected_windows(footer, failure):
    # The return frame either connects two windows or picks up the last two
    # dishes while still showing a card from the previous section.
    ids = ["a", "b", "c", "d"]
    gap = {"frame": 2, "reason": "frontier_not_restored", "previous_keys": ["a", "b"],
           "previous_y": 100, "forward_y": 170, "resume_y": 179,
           "forward_keys": [] if footer else ["c", "d"], "resume_keys": [] if footer else ["c"],
           "backtracks": [{"frame": 3, "y": 130, "visible_keys": ["b", "c", "d"], "anchor_overlap_count": 1}]}

    def row(motion, y, count, new, total):
        return {"motion": motion, "scroll_y": y, "viewport_height": 100, "visible_item_count": count,
                "extraction": {"mounted_items": count}, "new_items": new, "updated_items": 0,
                "observed_item_count": total}

    trace = [row("initial", 100, 2, 2, 2),
             row("forward", 170, 0, 0, 2) if footer else row("forward", 170, 2, 2, 4),
             row("backtrack", 130, 3, 2 if footer else 0, 4),
             row("resume", 179, 0 if footer else 1, 0, 4), row("forward", 240, 0, 0, 4)]
    step = gap["backtracks"][0]
    if failure == "unknown_id":
        step["visible_keys"][2] = "other"
    elif failure == "bad_anchor":
        step["anchor_overlap_count"] = 2
    elif failure in ("jump", "reversal"):
        trace[3]["scroll_y"] = gap["resume_y"] = 500 if failure == "jump" else 165
    elif failure == "wrong_direction":
        trace[2]["motion"] = "forward"
    elif failure == "untied_cards":
        step["visible_keys"] = ["c", "d"]
        trace[2]["visible_item_count"] = 2
    elif failure == "new_after":
        trace[3]["new_items"] = 1
    elif failure == "suffix":
        ids[0], ids[-1] = ids[-1], ids[0]
    elif failure == "missing_tail":
        trace.pop()
    assert adapter._covered_overshoot(gap, trace, ids) is (failure is None)


def test_missing_catalog_reports_both_read_failures_without_response_text(tmp_path, visit, monkeypatch):
    read = Mock(side_effect=[{"available": False, "reason": "no_restaurant_api_template"},
                             {"available": False, "reason": "malformed_full_catalog:sensitive details"}])
    monkeypatch.setattr(gh, "fetch_full_catalog", read)
    output = adapter.capture(TARGET, tmp_path, "fixture")
    notes = json.loads((tmp_path / output["raw_path"]).read_text())["extraction_notes"]
    assert read.call_count == 2 and notes["catalog_reads"] == [
        {"phase": "initial", "result": "no_restaurant_api_template"},
        {"phase": "after_scroll", "result": "malformed_full_catalog"}]


@pytest.mark.parametrize("kind", ["live", "capped"])
@pytest.mark.parametrize("change", [None, "other_run", "not_bottom", "new_item", "jump",
                                    "bad_price", "other_gap", "wrong_catalog", "unverified_mode"])
def test_empty_footer_proof_and_scroll_limit(tmp_path, visit, monkeypatch, kind, change):
    # Start with the real CLI's one-card visit. Add a scroll into the blank
    # footer, one backtrack to the card, and a return to the bottom.
    if kind == "live":
        monkeypatch.setattr(gh, "fetch_full_catalog", lambda *a: {
            "available": False, "reason": "no_restaurant_api_template"})
    output = adapter.capture(TARGET, tmp_path, "fixture")
    path = tmp_path / output["raw_path"]
    raw = path.parent / "raw"
    menu = json.loads(path.read_text())
    notes = menu["extraction_notes"]
    run = notes["run_id"]
    trace = [
        dict(frame=k, motion=motion, visible_item_count=n, extraction={"mounted_items": n},
             observed_item_count=1, new_items=int(k == 1), updated_items=0, scroll_y=y,
             viewport_height=800, at_bottom=k >= 4, stable_bottom_frames=max(0, k-4))
        for k, (motion, n, y) in enumerate([
            ("forward", 1, 0), ("forward", 0, 600), ("backtrack", 1, 300),
            ("resume", 0, 700), ("forward", 0, 700)], 1)]
    gap = dict(frame=2, previous_keys=["11"], forward_keys=[], resume_keys=[], previous_y=0,
               forward_y=600, resume_y=700, status="unresolved", reason="frontier_not_restored",
               backtracks=[dict(frame=3, y=300, visible_keys=["11"], anchor_overlap_count=1)])
    if change == "new_item":
        trace[2]["new_items"] = 1
    if change == "not_bottom":
        trace[-1]["at_bottom"] = False
    if change == "jump":
        trace[0]["viewport_height"] = 400
    if change == "unverified_mode":
        notes["inventory_context"]["final_selected_mode"] = None
    notes["overlap_review_required"] = True
    notes["traversal"].update(scroll_trace=trace, frames=len(trace), overlap_review_required=True,
                              overlap_gaps=[gap, gap] if change == "other_gap" else [gap])
    catalog_path = raw / "grubhub-full-catalog.json"
    if kind == "live":
        receipt = menu["daypart_coverage"]["slices"][0]["receipt"]
        source_path = Path(receipt["path"])
        source = json.loads(source_path.read_text())
        source["extraction_notes"] = notes
        source_path.write_text(json.dumps(source))
        receipt["sha256"] = hashlib.sha256(source_path.read_bytes()).hexdigest()
        if change == "wrong_catalog":
            catalog_path.write_text("{}")
    else:
        notes.update(stop_reason="max_scrolls", complete=False, menu_complete=False)
        notes["traversal"]["stop_reason"] = "scroll_limit_reached"
        menu.pop("daypart_coverage")
        path.unlink()
        path = raw / f"grubhub-candidate-{run}-menu.json"
        candidate = json.loads((raw / "grubhub-scroll-extracted-menu-raw.json").read_text())
        candidate["capture"] = notes
        (raw / f"grubhub-candidate-{run}-raw.json").write_text(json.dumps(candidate))
        catalog = json.loads(catalog_path.read_text())
        catalog["categories"][0]["item_count"] = 1
        catalog["categories"].append(dict(name="Tacos", item_count=1))
        catalog["item_count"] = 2
        catalog["placements"].append(["Tacos", "99" if change == "wrong_catalog" else "11"])
        catalog_path.write_text(json.dumps(catalog))
    dom_path = raw / "grubhub-discovery-progress.json"
    dom = json.loads(dom_path.read_text())
    dom["traversal"] = notes["traversal"]
    if change == "other_run":
        dom["run_id"] = "other"
    if change == "bad_price":
        dom["items"][0]["price"] = "$88.00"
    dom_path.write_text(json.dumps(dom))
    path.write_text(json.dumps(menu))
    reviewed = adapter._read_inventory(tmp_path, TARGET["url"], "12", run)
    assert reviewed["inventory_complete"] is (change is None)
    if change is None:
        assert reviewed["overlap_resolution"]["reason"] == (
            "empty_footer_live_menu" if kind == "live" else "catalog_at_scroll_limit")
    else:
        assert reviewed["inventory_issue"] in ("unresolved_scroll_gap", "menu_scroll_limit")


def test_conflicting_displayed_prices_block_an_otherwise_complete_menu(tmp_path, visit):
    output = adapter.capture(TARGET, tmp_path, "fixture")
    path = tmp_path / output["raw_path"]
    menu = json.loads(path.read_text())
    items = menu["menu"]["sections"][0]["items"]
    items.append(dict(items[0], price_text="$6.65+"))
    notes = menu["extraction_notes"]
    notes["item_count"] += 1
    path.write_text(json.dumps(menu))
    reviewed = adapter._read_inventory(tmp_path, TARGET["url"], "12", notes["run_id"])
    assert not reviewed["inventory_complete"] and reviewed["conflicting_prices"] == 1
    assert reviewed["inventory_issue"] == "conflicting_pickup_prices"
    assert not adapter._price_conflicts([dict(item_id="1", section=s, price_text=p)
                                         for s, p in [("Best Sellers", "$5"), ("Lunch", "$6")]])


@pytest.mark.parametrize("case", ["recovered", "missing", "ambiguous", "changed", "no_budget", "unavailable"])
def test_revisit_only_missing_pickup_cards(case):
    first = dict(id="10", name="Milk", price="$2", category_name="Snacks")
    second = dict(first, id="11", name="Chips")
    observed = [first]
    catalog = {"items": [dict(second, available=case != "unavailable", category_available=True)]}
    client = Mock()
    tabs = [{"id":"menuNavCategory891", "name":"Snacks"}] * (2 if case == "ambiguous" else 1)
    state = {"mode":"PICKUP", "url": TARGET["url"], "tabs":tabs}
    client.evaluate.side_effect = [state, state, dict(state, mode="DELIVERY" if case == "changed" else "PICKUP")]
    after = dict(second, category_name="Other") if case == "missing" else second
    kwargs = dict(
        read_position=Mock(side_effect=[Viewport(0, 400, 1200), Viewport(200, 400, 1200)]),
        read_items=Mock(side_effect=[Observation([first]), Observation([first, after])]),
        settle=Mock(), budget=0 if case == "no_budget" else 1, checkpoint=Mock())
    if case == "changed":
        with pytest.raises(ValueError, match="changed"):
            recovery.revisit(client, "tab", "12", catalog, observed, **kwargs)
        assert observed == [first]
        return
    reports = recovery.revisit(client, "tab", "12", catalog, observed, **kwargs)
    if case in ("ambiguous", "unavailable"):
        assert reports == []
        client.click.assert_not_called()
        return
    client.click.assert_called_once_with("tab", 'li[role="tab"]#menuNavCategory891')
    assert client.scroll.call_count == int(case != "no_budget")
    assert observed == ([first, second] if case == "recovered" else [first])
    assert reports[0]["remaining"] == int(case != "recovered")


@pytest.mark.parametrize("failure", [None, "wrong_mode", "other_restaurant", "delivery_banner", "other_footer",
                                     "tab_prompt", "request_prompt"])
def test_revisit_on_layout_with_unmounted_radios(failure):
    item = dict(id="11", name="Chips", price="$2", category_name="Snacks",
                available=True, category_available=True)
    frame = {"url":TARGET["url"], "mode":None, "tabs":[{"id":"menuNavCategory123", "name":"Snacks"}],
             "more":["restaurant-menu-section-footer-" + ("321" if failure == "other_footer" else "123")]}
    state = {"restaurant_id":"12", "request_matches_restaurant":failure != "other_restaurant",
             "last_request_mode":"DELIVERY" if failure == "wrong_mode" else "PICKUP",
             "offered":[], "delivery_header":failure == "delivery_banner"}
    frame["delivery_address_prompt"] = failure == "tab_prompt"
    state["delivery_address_prompt"] = failure == "request_prompt"
    client = Mock()
    client.evaluate.side_effect = lambda tab, js: frame if js == recovery.TABS else state
    cards = [dict(item, id="10")]
    read = Mock(side_effect=[Observation(list(cards)), Observation([item])])
    def run():
        return recovery.revisit(client, "tab", "12", {"items":[item]}, cards, read_items=read,
                                read_position=lambda:Viewport(100,400,500), settle=Mock(),
                                budget=2, checkpoint=Mock())
    if failure in ("tab_prompt", "request_prompt"):
        with pytest.raises(gh.ControlFailure, match="Switch to pickup"):
            run()
        client.click.assert_not_called()
        return
    if failure and failure != "other_footer":
        with pytest.raises(ValueError, match="mode mismatch"):
            run()
        client.click.assert_not_called()
        return
    report, = run()
    assert client.click.call_count == (1 if failure else 2)
    assert report["recovered"] == ([] if failure else ["11"])
    assert len(cards) == (1 if failure else 2)


@pytest.mark.parametrize("change", [
    None, "wrong_section", "wrong_title", "other_store", "new_document", "changed_on_return",
    "delivery", "delivery_query", "dialog", "not_in_section", "budget", "inline", "delivery_prompt",
])
def test_expanded_category_requires_same_document_and_verified_return(change):
    first = dict(id="10", category_name="Snacks", category_id="123", name="Milk", price="$2")
    missing = dict(first, id="11", name="Chips", price="$3", available=True, category_available=True)
    observed = [first]
    restaurant = dict(url=TARGET["url"], document_start=10, mode="PICKUP",
                      tabs=[{"id":"menuNavCategory123", "name":"Snacks"}],
                      more=["restaurant-menu-section-footer-123"])
    page = dict(url=TARGET["url"] + "?category=123&merchantHeader=false", document_start=10,
                back=1, heading="Snacks", can_page=True, section_items=["10"])
    if change == "wrong_section":
        page["url"] = TARGET["url"] + "?category=456"
    elif change == "wrong_title":
        page["heading"] = "Drinks"
    elif change == "other_store":
        page["url"] = TARGET["url"] + "3?category=123"
    elif change == "new_document":
        page["document_start"] = 20
    elif change == "delivery":
        page["mode"] = "DELIVERY"
    elif change == "delivery_query":
        page["url"] += "&locationMode=DELIVERY"
    elif change == "dialog":
        page["dialog"] = True
    second = dict(page, heading=None, section_items=[] if change == "not_in_section" else ["11", "13"])
    if change == "delivery_prompt":
        second["delivery_address_prompt"] = True
    restored = dict(restaurant, mode="DELIVERY" if change == "changed_on_return" else "PICKUP")
    states = [restaurant, restaurant, page, second, restored]
    if change == "budget":
        states.pop(3)
    if change == "inline":
        states = [restaurant] * 4
    client = Mock()
    client.evaluate.side_effect = states
    blank = dict(missing, category_name="", category_id="")
    read = Mock(side_effect=[Observation([first]), Observation([missing] if change == "inline" else []),
                             Observation([blank, dict(blank, id="13")])])

    def run():
        return recovery.revisit(client, "tab", "12", {"items":[missing]}, observed,
                                read_items=read, read_position=lambda:Viewport(0, 400, 1500),
                                settle=Mock(), budget=0 if change == "budget" else 1, checkpoint=Mock())

    if change == "delivery_prompt":
        with pytest.raises(gh.ControlFailure, match="Switch to pickup"):
            run()
        assert observed == [first]
        return
    if change not in (None, "not_in_section", "budget", "inline"):
        with pytest.raises(ValueError):
            run()
        assert observed == [first]
        return
    report, = run()
    if change in ("not_in_section", "budget"):
        assert observed == [first] and report["remaining"] == 1
        return
    assert observed == [first, missing] and report["remaining"] == 0
    if change is None:
        assert report["expanded_page"]["pickup_reverified"]
        client.press.assert_called_once_with("tab", "PageDown")
        assert client.click.call_args.args[1] == 'button[data-testid="back-to-restaurant"]'


@pytest.mark.parametrize("case", ["success", "new_store", "new_categories", "preorder", "second_stall"])
def test_grubhub_scroll_recovery_reverifies_menu_and_reloads_catalog(tmp_path, visit, monkeypatch, case):
    from menu_browser_interactions import _RELOAD_STATE_JS

    header, frame, mode = visit
    client = gh.CamoufoxRestClient()
    original = client.evaluate.side_effect
    frame["y"] = 0
    if case == "preorder":
        mode["closed_store_preorder"] = True

    def evaluate(tab, js):
        if js == _RELOAD_STATE_JS:
            return dict(url=TARGET["url"], blocked=False, y=0)
        if js == 'location.href':
            return TARGET["url"] + "0" if case == "new_store" else TARGET["url"]
        if js == gh.CATEGORY_TABS_JS and case == "new_categories" and client.refresh.called:
            return dict(header, tabs=["Different menu"])
        return original(tab, js)

    def scroll(*args, **kwargs):
        if client.refresh.called and case != "second_stall":
            frame["y"] = 1000

    client.scroll.side_effect = client.press.side_effect = scroll
    client.evaluate.side_effect = evaluate
    catalog = Mock(wraps=gh.fetch_full_catalog)
    monkeypatch.setattr(gh, "fetch_full_catalog", catalog)
    doc = adapter.capture(TARGET, tmp_path, "fixture")
    assert doc["inventory_complete"] == (case == "success")
    assert client.refresh.call_count == int(case != "preorder")
    if case == "success":
        assert catalog.call_count == 2
        traversal = json.loads((tmp_path / doc["raw_path"]).read_text())["extraction_notes"]["traversal"]
        assert traversal["scroll_reload"]["outcome"] == "bottom_reached"


@pytest.mark.parametrize("outcome", ["ok", "wrong_store", "absent", "refused", "stale"])
def test_optional_schedule_is_separate_from_verified_menu(visit, tmp_path, monkeypatch, outcome):
    import shallow_lookahead as calendars
    import grubhub_pickup_lookahead as reader

    today, eve, holiday = "2026-12-30", "2026-12-31", "2027-01-01"
    observed = dict(store_id="12", actions=["when-for-tab-later"], elapsed_s=3.2,
                    calendar=dict(mode="pickup", today=today, timezone="America/Detroit", horizon=2,
                                  disabled={today: True, eve: False, holiday: True}),
                    request=dict(restaurant_id="12", location_mode="PICKUP", order_type="standard"),
                    source=dict(restaurant_id="12", status=200, pickup=True, standard=True),
                    pickup_times={eve: [dict(hour=9, intervals=[30, 45])]})
    if outcome == "wrong_store":
        observed["request"]["restaurant_id"] = "13"
    if outcome == "absent":
        observed = dict(actions=[], error="no_schedule_control")
    if outcome == "refused":
        observed.update(error="picker_refused", source=dict(status=403))
    if outcome == "stale":
        observed["calendar"]["timezone"] = "America/Chicago"
    read = Mock(return_value=observed)
    monkeypatch.setattr(reader, "capture_open_pickup", read)
    doc = adapter.capture(TARGET, tmp_path, "fixture", lookahead=True)
    assert doc["inventory_complete"] and len(doc["items"]) == 2
    read.assert_called_once()
    assert read.call_args.args[1:] == ("tab", "12")
    raw = tmp_path / doc["raw_path"]
    result = calendars.collect("grubhub", calendars.from_menu, TARGET, doc, raw)
    assert today not in result["days"]
    if outcome == "ok":
        assert result["days"][eve]["starts"] == ["09:30", "09:45"]
        assert result["days"][holiday]["signal"] == "disabled"
    elif outcome == "refused":
        assert result["http_status"] == 403 and result["reason"] == "access_denied"
    elif outcome == "absent":
        assert not result["days"] and result["reason"] == "no_schedule_control"
    else:
        assert result["days"][eve]["signal"] == result["days"][holiday]["signal"] == "unknown"
