"""Replay the shallow inventory cases without making requests."""
import json
from unittest.mock import Mock

import pytest

import grubhub_category_recovery as recovery
import grubhub_control_evidence as proof
from grubhub_inventory import (ScrollBudget, category_budget, delivery_price_index,
                               matches_delivery_price, retail_counts)
from grubhub_options_api import normalize_full_catalog_payload
from menu_virtualized_discovery import Observation, OverlapPolicy, Viewport
import shallow_grubhub as adapter
from shallow_partial import select_rows
from test_grubhub_menu import gh
from test_menu_virtualized_discovery import Page, row
from test_shallow_grubhub import TARGET, visit


@pytest.mark.parametrize("adaptive,after,expected", [
    (True, ["c", "d"], "resolved"), (False, ["c", "d"], "unresolved"),
    (True, ["d"], "unresolved"), (True, ["c", "e"], "unresolved"), (True, [], "unresolved"),
])
def test_small_wheel_overshoot_requires_a_direct_bridge_and_no_new_cards(adaptive, after, expected):
    page = Page([row(ids, y, 200) for ids, y in [
        (["a", "b"], 0), (["c", "d"], 80), (["b", "c"], 50), (after, 100)]])
    result = page.run(scroll_back=page.scroll, recovery_settle=lambda: None,
                      overlap_policy=OverlapPolicy(allow_connected_overshoot=adaptive))
    gap = result.progress["overlap_gaps"][0]
    assert gap["status"] == expected
    assert bool(gap.get("connected_overshoot")) == (expected == "resolved")


def test_third_backtrack_finds_cards_missing_from_first_two():
    page = Page([row(ids, y, 200) for ids, y in [
        (["a"], 0), ([], 100), ([], 70), (["c"], 40), (["a", "b", "c"], 10), (["c"], 100)]])
    result = page.run(scroll_back=page.scroll, recovery_settle=lambda: None,
                      overlap_policy=OverlapPolicy(max_backtracks=4))
    gap, = result.progress["overlap_gaps"]
    assert gap["status"] == "resolved" and len(gap["backtracks"]) == 3
    assert {i["id"] for i in result.items} == {"a", "b", "c"}


@pytest.mark.parametrize("invalid", [None, "new", "foreign", "wrong_suffix", "ambiguous", "forward", "mounted"])
def test_backtracking_above_last_shelf_only_accepts_known_suffix(invalid):
    ids = list("abcdef")
    gap = dict(frame=2, previous_keys=list("ef"), forward_keys=[], resume_keys=[], previous_y=3144,
               forward_y=4170, resume_y=4350, reason="frontier_not_restored", backtracks=[
                   dict(frame=3, y=3600, visible_keys=[], anchor_overlap_count=0),
                   dict(frame=4, y=3048, visible_keys=list("cdef"), anchor_overlap_count=2)])
    trace = [dict(frame=k, motion=motion, visible_item_count=count, extraction=dict(mounted_items=count),
                  observed_item_count=6, new_items=0, updated_items=0, scroll_y=y, viewport_height=1306)
             for k, (motion, count, y) in enumerate([
                 ("forward", 2, 3144), ("forward", 0, 4170), ("backtrack", 0, 3600),
                 ("backtrack", 4, 3048), ("resume", 0, 4350), ("forward", 0, 4648)], 1)]
    if invalid == "new":
        trace[3]["new_items"] = 1
    if invalid in ("foreign", "wrong_suffix"):
        gap["backtracks"][1]["visible_keys"][0] = "x" if invalid == "foreign" else "a"
    if invalid == "ambiguous":
        ids[0] = "c"
    if invalid == "forward":
        gap["backtracks"][1]["y"] = trace[3]["scroll_y"] = 3200
    if invalid == "mounted":
        trace[-1]["extraction"]["mounted_items"] = 1
    args = ([gap], dict(scroll_trace=trace, observed_item_count=6), [dict(item_id=i) for i in ids])
    assert not adapter._footer_only(*args)
    assert adapter._footer_only(*args, ids) == (invalid is None)


def test_leos_uses_remaining_height_once_and_separate_expansion_allowance():
    frame = dict(scrolls=60, viewport_height=826, scroll_height=47433, scroll_y=39102, observed_item_count=633)
    budget = ScrollBudget(60, 3, True)
    assert not budget.reached(frame) and budget.limit == 87
    assert budget.reached(dict(frame, scrolls=87, scroll_height=90000))
    assert ScrollBudget(60, 3, False).reached(frame)
    assert ScrollBudget(60, 3, True).reached(dict(frame, observed_item_count=0))
    huge = ScrollBudget(60, 3, True)
    assert not huge.reached(dict(frame, scroll_height=200000)) and huge.limit == 120
    items = [dict(id=str(k), category_name="Soups/Salads", category_id="9", name=f"Soup {k}",
                  price="$5", available=True, category_available=True) for k in range(74)]
    catalog = {"items": items}
    observed = items[:50]
    allowance = category_budget(catalog, observed, 0, True)
    assert allowance == 28 and category_budget(catalog, observed, 0, False) == 0
    assert category_budget(catalog, items, 0, True) == 0
    # The View More page starts at the beginning and virtualizes the last 24.
    restaurant = dict(url=TARGET["url"], document_start=10, mode="PICKUP",
                      tabs=[dict(id="menuNavCategory9", name="Soups/Salads")],
                      more=["restaurant-menu-section-footer-9"])
    page = dict(url=TARGET["url"] + "?category=9", document_start=10,
                back=1, heading="Soups/Salads", can_page=True)
    frames = [items[i:i+3] for i in range(0, 74, 3)]
    client = Mock()
    client.evaluate.side_effect = [restaurant] * 3 + [
        dict(page, section_items=[c["id"] for c in group]) for group in frames] + [restaurant]
    read = Mock(side_effect=[Observation([]), Observation(observed[:1])] + [
        Observation([dict(i, category_name="", category_id="") for i in group]) for group in frames])
    positions = iter([0, 0] + list(range(0, 7500, 300)))
    report, = recovery.revisit(client, "tab", "12", catalog, observed, read_items=read,
        read_position=lambda: Viewport(next(positions), 300, 7500), settle=Mock(),
        budget=allowance, checkpoint=Mock())
    assert report["waited_for_section"] and report["expanded_page"]["pickup_reverified"]
    assert report["remaining"] == 0 and len(observed) == 74 and client.press.call_count == 24


@pytest.mark.parametrize("overrides,reason", [
    (dict(menu_unavailable_banner=True, order_mode_closed=["PICKUP"], preorder_time="10:15am"), "pickup_closed_now"),
    (dict(menu_unavailable_banner=True), "menu_unavailable"),
    (dict(preorder_time="10:15am"), "pickup_preorder_only"),
    (dict(preorder_time="invalid"), None), ({}, None),
    (dict(menu_unavailable_banner=True, last_request_mode="DELIVERY"), None),
    (dict(menu_unavailable_banner=True, dialog_visible=True), None),
    (dict(menu_unavailable_banner=True, menu_cards=2), None),
    (dict(menu_unavailable_banner=True, restaurant_requests=1, request_matches_restaurant=False), None),
])
def test_empty_pickup_after_scheduling_and_catalog_checks(tmp_path, visit, monkeypatch, overrides, reason):
    header, _, _ = visit
    header["tabs"] = []
    client = gh.CamoufoxRestClient()
    original = client.evaluate.side_effect
    state = dict(restaurant_id="12", restaurant_requests=0, selected="PICKUP", document_state="complete",
                 dialog_visible=False, menu_cards=0, category_tabs=0)
    state.update(overrides)
    client.evaluate.side_effect = lambda t, js: ([] if js == gh.EXTRACT_JS else state
        if js == gh.ORDER_MODE_STATE_JS else original(t, js))
    catalog = Mock(return_value=dict(available=False, reason="no_restaurant_api_template"))
    monkeypatch.setattr(gh, "fetch_full_catalog", catalog)
    if reason:
        with pytest.raises(gh.ControlFailure) as exc:
            adapter.capture(TARGET, tmp_path, "fixture")
        assert exc.value.reason == reason
        path = tmp_path / proof.RAW / proof.ARTIFACT
        saved = json.loads(path.read_bytes())
        recovered = proof.read_failure(tmp_path, saved["run_id"], "12")
        assert recovered.reason == reason and recovered.state.get("preorder_time") == state.get("preorder_time")
        saved["state"]["selected"] = "DELIVERY"
        path.write_text(json.dumps(saved))
        assert proof.read_failure(tmp_path, saved["run_id"], "12") is None
    else:
        assert adapter.capture(TARGET, tmp_path, "fixture")["inventory_issue"] == "empty_inventory"
    assert catalog.call_count == 2


def price_catalog(**overrides):
    item = dict(id="11", name="Taco", pickup_price={"amount": 595}, delivery_price={"amount": 665})
    item.update(overrides)
    payload = {"menu_category_list": [dict(name="Tacos", id="1", menu_item_list=[item])]}
    return dict(normalize_full_catalog_payload(payload, "12", "pickup"), available=True)


@pytest.mark.parametrize("timing", ["initial", "after_scroll"])
def test_delivery_price_without_radio_stops_even_on_first_sighting(tmp_path, visit, monkeypatch, timing):
    client = gh.CamoufoxRestClient()
    original = client.evaluate.side_effect
    card = dict(original("tab", gh.EXTRACT_JS)[0], price="$6.65+")
    client.evaluate.side_effect = lambda t, js: [card] if js == gh.EXTRACT_JS else original(t, js)
    attempts = [price_catalog()]
    if timing == "after_scroll":
        attempts.insert(0, dict(available=False, reason="timeout"))
    monkeypatch.setattr(gh, "fetch_full_catalog", Mock(side_effect=attempts))
    with pytest.raises(gh.ControlFailure, match="delivery price") as exc:
        adapter.capture(TARGET, tmp_path, "fixture")
    assert exc.value.reason == "pickup_mode_mismatch"
    assert exc.value.diagnostics["delivery_price_match"] is True
    assert exc.value.diagnostics["price_item_id"] == "11"
    assert not list(tmp_path.rglob("grubhub-menu-*.json"))


def test_unmounted_picker_price_check_requires_explicit_distinct_prices_and_same_placement():
    card = dict(category_name="Tacos", name="Taco", id="11", price="$6.65+")
    catalog = price_catalog()
    prices = delivery_price_index(catalog, "12")
    assert matches_delivery_price(card, prices)
    for override in (dict(price="$5.95+"), dict(price="$7"), dict(price="$6.65 / lb"),
                     dict(selected_mode="PICKUP"), dict(id="22"), dict(name="Burrito"),
                     dict(category_name="Best Sellers")):
        assert not matches_delivery_price({**card, **override}, prices)
    assert not delivery_price_index(catalog, "99")
    with pytest.raises(ValueError, match="requested restaurant"):
        normalize_full_catalog_payload(dict(id="99", menu_category_list=[]), "12", "pickup")
    assert not delivery_price_index(dict(catalog, items=catalog["items"] * 2), "12")
    for override in (dict(pickup_price=None, price={"amount": 595}), dict(delivery_price=None),
                     dict(pickup_price={"amount": 665}), dict(delivery_price={"amount": 665, "currency": "CAD"})):
        assert not delivery_price_index(price_catalog(**override), "12")


def test_price_shift_retains_both_observations_and_excludes_both_prices(tmp_path, visit, monkeypatch):
    client = gh.CamoufoxRestClient()
    original = client.evaluate.side_effect
    card = dict(original("tab", gh.EXTRACT_JS)[0], price="$5.95+", selected_mode="PICKUP", in_viewport=True)
    later = dict(card, price="$6.65+", selected_mode=None)
    reads = iter([card, later])
    other = dict(card, id="12", name="Fries")
    client.evaluate.side_effect = lambda t, js: ([next(reads, later), other] if js == gh.EXTRACT_JS else original(t, js))
    payload = {"menu_category_list": [dict(name="Tacos", id="1", menu_item_list=[
        dict(id="11", name="Taco", pickup_price={"amount": 595}), dict(id="12", name="Fries", price={"amount": 595})])]}
    catalog = normalize_full_catalog_payload(payload, "12", "pickup")
    assert not catalog["items"][1].get("explicit_pickup_price")
    monkeypatch.setattr(gh, "fetch_full_catalog", lambda *a: dict(catalog, available=True))
    doc = adapter.capture(TARGET, tmp_path, "fixture")
    assert doc["inventory_issue"] == "conflicting_pickup_prices"
    assert doc["price_disputes"] == [dict(item_id="11", section="tacos", prices=["$5.95+", "$6.65+"])]
    evidence, = doc["price_observations"]
    assert evidence["observations"]["$5.95+"]["read"] == 1
    assert evidence["observations"]["$6.65+"]["read"] == 2
    assert evidence["catalog_pickup_prices"] == ["$5.95"]
    assert [i["item_id"] for i in select_rows(doc)["items"]] == ["12"]


def test_oversized_retail_is_a_review_flag_not_a_store_exclusion(tmp_path, visit):
    output = adapter.capture(TARGET, tmp_path, "fixture")
    path = tmp_path / output["raw_path"]
    menu = json.loads(path.read_bytes())
    rows = [dict(platform_item_id=str(k), name=f"Item {k}", price_text="$5", available=True,
                 category_available=True, daypart_unavailable_now=True) for k in range(490)]
    menu["menu"]["sections"] = [dict(name="Beer (Must be 21)", items=rows[:200]),
        dict(name="Liquor", items=rows[200:480]), dict(name="Hot Food", items=rows[480:])]
    notes = menu["extraction_notes"]
    notes["item_count"] = len(rows)
    path.write_text(json.dumps(menu))
    doc = adapter._read_inventory(tmp_path, TARGET["url"], "12", notes["run_id"])
    assert doc["inventory_issue"] == "oversized_retail_inventory" and not doc["inventory_complete"]
    assert doc["retail_inventory"]["retail_placements"] == 480
    assert category_budget({"items": doc["items"]}, [], 0, True) == 0
    assert not retail_counts([dict(section="Soup") for _ in range(657)])
    assert not retail_counts(doc["items"][:275])
    assert not retail_counts([dict(section="Beer") for _ in range(401)])
    assert not retail_counts([dict(section=s) for s in ("Vodka", "Whiskey", "Pizza", "Pasta")] * 120)


def test_preorder_only_reaches_worker_receipt_and_report(tmp_path, visit, monkeypatch):
    import subprocess
    from types import SimpleNamespace
    from report_shallow_pilot import report_row
    import shallow_harvest as worker

    header, _, _ = visit
    header["tabs"] = []
    client = gh.CamoufoxRestClient()
    original = client.evaluate.side_effect
    state = dict(restaurant_id="12", selected="PICKUP", menu_cards=0, category_tabs=0,
                 dialog_visible=False, document_state="complete", preorder_time="10:15am")
    client.evaluate.side_effect = lambda t, js: ([] if js == gh.EXTRACT_JS else state
        if js == gh.ORDER_MODE_STATE_JS else original(t, js))
    monkeypatch.setattr(gh, "fetch_full_catalog", lambda *a: dict(available=False))
    attempt = tmp_path / "grubhub" / TARGET["canonical_id"] / "attempts/first"
    attempt.mkdir(parents=True)
    (attempt / "target.json").write_text(json.dumps(TARGET))
    monkeypatch.setattr(worker, "route_environment", lambda args: {})
    monkeypatch.setattr(worker, "profile_tabs", lambda _: [])
    monkeypatch.setattr(worker, "close_current_tab_only", lambda _: None)
    execute = subprocess.run

    def child(command, **kw):
        try:
            execute(command, **kw)
        except gh.ControlFailure as exc:
            raise subprocess.CalledProcessError(1, command) from exc

    monkeypatch.setattr(subprocess, "run", child)
    worker.run_worker(SimpleNamespace(attempt=attempt, profile_id="fixture"))
    receipt = json.loads((attempt / "result.json").read_bytes())
    assert receipt["status"] == "ordering_unavailable"
    assert receipt["metrics"]["grubhub_controls"]["state"]["preorder_time"] == "10:15am"
    assert report_row(tmp_path, TARGET)["ordering_status"] == "pickup_preorder_only"


def test_future_pickup_with_loaded_menu_keeps_cards(tmp_path, visit):
    _, _, mode = visit
    mode.update(closed_store_preorder=True, pickup_closed_at_observation=True)
    doc = adapter.capture(TARGET, tmp_path, "fixture")
    assert doc["inventory_complete"] and doc["closed_store_preorder"]
    assert doc["items"] and doc["pickup_closed_at_observation"]
