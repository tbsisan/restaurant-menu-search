"""Offline tests that run the actual Grubhub CLI against a fake menu tab."""
import hashlib
import json
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

import shallow_grubhub as adapter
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
    values = {gh.CATEGORY_TABS_JS: header, gh.SCROLL_STATE_JS: frame, gh.EXTRACT_JS: menu}
    client.evaluate.side_effect = lambda tab, js: values[js]
    monkeypatch.setattr(gh, "CamoufoxRestClient", lambda *args: client)
    monkeypatch.setattr(gh, "select_order_mode", lambda *a, **kw: mode)
    monkeypatch.setattr(gh, "capture_options", lambda *a, **kw: pytest.fail("unexpected item details"))
    monkeypatch.setattr(gh, "fetch_full_catalog", lambda *a: extra)
    monkeypatch.setattr(gh.time, "sleep", lambda _: None)

    def run(argv, env, check):
        assert check and argv[:2] == [sys.executable, str(adapter.SCRAPER)]
        assert argv[argv.index("--order-mode") + 1] == "pickup"
        assert "--no-options" in argv and not any(flag.startswith("--incremental") for flag in argv)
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


def test_partial_inventory_is_kept_separate(tmp_path, visit):
    header, _, _ = visit
    header["tabs"].append("Drinks")
    output = adapter.capture(TARGET, tmp_path, "fixture")
    assert not output["inventory_complete"] and "candidate" in output["raw_path"]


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
    catalog.update(item_count=2, categories=[{"name": "Tacos ", "item_count": 1},
                                             {"name": "Breakfast", "item_count": 1}])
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
    if change == "daypart_available":
        menu["menu"]["sections"][1]["items"][0]["available"] = True
    path.write_text(json.dumps(menu))
    catalog_path.write_text(json.dumps(catalog))
    if change == "no_catalog":
        catalog_path.unlink()
    replay = adapter._read_inventory(tmp_path, TARGET["url"], "12", notes["run_id"])
    expected = change in (None, "footer_overshoot")
    assert replay["inventory_complete"] is expected
    assert bool(replay["overlap_resolution"]) is expected
    assert replay["overlap_review_required"]  # Original evidence retained.
