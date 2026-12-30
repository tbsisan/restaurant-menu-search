"""Replay the live store feed adapter with the existing offline DoorDash fixtures."""
import json

import pytest

import shallow_doordash as worker
import spike_doordash_network_capture as dd
from test_doordash_store_feed import Browser, URL, apollo, extract, mosaic


TARGET = dict(name="Pizza", provider="doordash", url=URL, latitude=42.2, longitude=-83.2,
              store_id="42", timezone="America/Detroit")


@pytest.fixture
def browser(monkeypatch):
    props = apollo()
    feed = props["additionalPlatformProps"]["apolloCacheData"][0]["data"]["storepageFeed"]
    feed["storeHeader"]["ratings"] = dict(averageRating=4.6, numRatings=110)
    feed["menuBook"].update(name="Lunch", displayOpenHours="11 AM - 3 PM",
                            menuList=[dict(id="79", name="Dinner", displayOpenHours="4 PM - 8 PM")])
    client = Browser(extract(props))
    client.proxy = dict(host="proxy.test", port=8000, username="test", password="test")
    client.route_verified = True
    client.egress_evidence = {"verified": True}
    client.open_tab = lambda *args: "tab"
    client.wait = lambda *args, **kwargs: None
    monkeypatch.setattr(worker, "CamoufoxRestClient", lambda *args: client)
    monkeypatch.setattr(dd.time, "sleep", lambda _: None)
    monkeypatch.setattr(dd, "fetch_item_page", lambda *a, **kw: pytest.fail("Requested item details"))
    monkeypatch.setattr(dd, "sweep_doordash_dayparts", lambda *a, **kw: pytest.fail("Swept dayparts"))
    return client


def test_capture_preserves_card_fields_hours_and_inventory_only(browser, tmp_path):
    result = worker.capture(TARGET, tmp_path, "fixture")
    assert result["inventory_complete"]
    assert result["restaurant"]["rating"] == 4.6
    assert result["hours"] == "11 AM - 3 PM"
    assert result["menu_list"][0]["display_open_hours"] == "4 PM - 8 PM"
    assert result["menu_name"] == "Lunch"
    pie, = result["items"]
    assert (pie["section"], pie["description"], pie["price_text"]) == ("Pizza", "Tomato", "$8.50+")
    assert pie["shelf_positions"] == {"Most Ordered": 1}
    assert pie["like_percent"] == 96 and pie["like_review_count"] == 1230
    raw = json.loads((tmp_path / result["raw_path"]).read_text())
    assert raw["state"] == "complete" and "item_page" not in raw["items"][0]
    assert raw["discovery"]["egress"]["verified"]


def test_mosaic_preserves_unpriced_shelf_item_and_redirect(browser, tmp_path):
    browser.feed = extract(mosaic())
    browser.state["mosaic_card_count"] = 1
    result = worker.capture({**TARGET, "url": URL.replace("/78/", "/")}, tmp_path, "fixture")
    assert result["inventory_complete"]
    assert result["items"][1]["price_text"] is None
    assert result["source_url"] == URL.replace("/78/", "/")
    assert result["final_url"].endswith("/78?pickup=true")
    assert result["items"][1]["shelf_positions"] == {"Picked for you": 1}


@pytest.mark.parametrize("target", [{"store_id": "43"}, {"url": URL.split("?")[0]},
                                    {"url": URL.replace("pizza-42", "pizza-44"), "store_id": None},
                                    {"url": URL.replace("78", "79")}])
def test_wrong_store_mode_or_explicit_menu_rejected(browser, tmp_path, target):
    with pytest.raises(ValueError):
        worker.capture({**TARGET, **target}, tmp_path, "fixture")


def test_missing_route_stops_before_navigation(browser, tmp_path):
    browser.proxy = None
    browser.open_tab = lambda *a: pytest.fail("Unproxied navigation")
    with pytest.raises(RuntimeError, match="requires a configured proxy"):
        worker.capture(TARGET, tmp_path, "fixture")


def test_partial_capture_retains_evidence(browser, tmp_path):
    browser.final.update(problem_signals=["something went wrong"])
    result = worker.capture(TARGET, tmp_path, "fixture")
    assert not result["inventory_complete"]
    assert json.loads((tmp_path / result["raw_path"]).read_text())["state"] == "incomplete"


@pytest.mark.parametrize("late", [False, True])
def test_inactive_popup_blocks_publication_even_over_rendered_menu(browser, tmp_path, late):
    page = browser.final if late else browser.state
    page.update(problem_signals=["inactive_listing"], inactive_notice="Sub Central Grill is not active")
    requested = URL.replace("/store/", "/en/store/")
    result = worker.capture({**TARGET, "url": requested}, tmp_path, "fixture")
    assert result["ordering_status"] == "inactive_listing" and not result["items"]
    assert result["ordering_notice"] == page["inactive_notice"]
    raw = json.loads((tmp_path / result["raw_path"]).read_text())
    assert raw["state"] == "inactive_listing" and raw["store_id"] == "42"
    assert not browser.scrolls and not (tmp_path / "doordash.discovery-history.json").exists()


def test_inactive_modal_cannot_override_changed_branch(browser, tmp_path):
    browser.final.update(url=URL.replace("pizza-42", "pizza-99"), problem_signals=["inactive_listing"],
                         inactive_notice="Other store is not active")
    with pytest.raises(ValueError, match="store path or ID mismatch"):
        worker.capture(TARGET, tmp_path, "fixture")
