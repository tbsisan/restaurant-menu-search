"""Run the actual Toast CLI and receipt validators against an offline store."""
import json
import sys
from copy import deepcopy
from unittest.mock import Mock

import pytest

import menu_ratings
import scrape_toast_menu as toast
import shallow_toast
import toast_app
from toast_discovery import coverage, inventory_signature
from toast_daypart import toast_scope
from toast_observation_history import scope
from plan_shallow_pilot import target_for
from shallow_harvest import validate_target
from toast_test_support import inventory_snapshot


GUID = "2173debc-ace4-491d-b139-518cdfef7a67"
URL = "https://order.toasttab.com/online/test-cafe?diningOption=takeout"
TARGET = {"url": URL, "store_id": GUID, "latitude": 42.2, "longitude": -83.3,
          "timezone": "America/Detroit"}


@pytest.fixture
def store(tmp_path, monkeypatch):
    cards = [{"item_id": "one", "section": "Lunch", "name": "Soup", "price": "$6.00+",
              "description": "With bread"},
             {"item_id": "two", "section": "Dinner", "name": "Salad", "price": None}]
    page = inventory_snapshot(cards + [dict(cards[0], section="Featured Items")], URL)
    page["restaurants"] = [{"guid": GUID, "short_url": "test-cafe"}]
    periods = [{"date": "2026-12-30", "servicePeriods": [{"startTime": "11:00", "endTime": "19:00"}]}]
    schedule = {"upcomingSchedules": [{"behavior": "TAKE_OUT", "dailySchedules": periods}]}
    root = {
        "restaurantV2(nearby)": {"__typename": "Restaurant", "guid": "other"},
        "restaurantV2(here)": {"__typename": "Restaurant", "guid": GUID, "schedule": schedule},
    }

    def evaluate(tab, expression, **kwargs):
        if expression == "location.href":
            return page["source_url"]
        if expression == toast.PAGE_IDENTITY_JS:
            return {"url": page["source_url"], "title": "Test Cafe"}
        if expression == toast.DISCOVERY_SNAPSHOT_JS:
            return page
        if expression == toast.TOAST_SCHEDULE_STATE_JS:
            return {"source_url": page["source_url"], "ordering_state": {"ROOT_QUERY": root}}
        pytest.fail("Unexpected browser read")

    client = Mock()
    client.proxy = {"host": "test", "port": 8000, "username": "test", "password": "test"}
    client.health.return_value = True
    client.open_tab.return_value = "tab"
    client.evaluate.side_effect = evaluate
    monkeypatch.setattr(toast, "CamoufoxRestClient", lambda *args: client)
    monkeypatch.setattr(toast.time, "sleep", lambda *_: None)
    monkeypatch.setattr(menu_ratings, "DISCOVERY_DIR", tmp_path)
    (tmp_path / "toast-1-restaurants.jsonl").write_text(json.dumps({
        "platform": "toast", "store_id": GUID, "rating": 4.75, "rating_count": 39,
        "last_seen_at": "2026-12-15T19:00:00Z",
    }))

    def invoke(command, *, check):
        assert check and command[0] == sys.executable and "--no-options" in command
        assert "--sweep-dayparts" not in command and command[command.index("--user") + 1] == "test"
        monkeypatch.setattr(sys, "argv", command[1:])
        toast.main()

    monkeypatch.setattr(shallow_toast.subprocess, "run", invoke)
    return client, page


def test_complete_menu_with_embedded_hours_and_featured_placement(tmp_path, store):
    client, _ = store
    result = shallow_toast.capture(TARGET, tmp_path, "test")
    assert result["inventory_complete"] and result["restaurant"]["rating_count"] == 39
    assert result["hours"]["daily_schedules"][0]["service_periods"][0]["end_time"] == "19:00"
    assert result["daypart_assessment"]
    soup, salad = result["items"]
    assert soup["section"] == "Lunch" and soup["is_featured"]
    assert soup["price_text"] == "$6.00+" and soup["description"] == "With bread"
    assert not salad["is_featured"] and salad["price_text"] is None
    assert not json.loads((tmp_path / result["raw_path"]).read_text())["options_captured"]
    client.open_tab.assert_called_once()
    client.click.assert_not_called()
    client.close_tab.assert_called_once()


def test_mismatched_guid(tmp_path, store):
    with pytest.raises(ValueError, match="GUID"):
        shallow_toast.capture(dict(TARGET, store_id="wrong"), tmp_path, "test")


def test_missing_final_proof_cannot_complete_inventory(tmp_path, store, monkeypatch):
    invoke = shallow_toast.subprocess.run

    def lose_receipt(command, **kwargs):
        invoke(command, **kwargs)
        output = tmp_path / "toast.json"
        document = json.loads(output.read_text())
        del document["harvest"]["discovery"]["final_artifact"]
        output.write_text(json.dumps(document))

    monkeypatch.setattr(shallow_toast.subprocess, "run", lose_receipt)
    assert not shallow_toast.capture(TARGET, tmp_path, "test")["inventory_complete"]


def test_reject_delivery_before_navigation(tmp_path, store):
    with pytest.raises(ValueError, match="takeout"):
        shallow_toast.capture(dict(TARGET, url=URL.replace("takeout", "delivery")), tmp_path, "test")
    store[0].open_tab.assert_not_called()


def test_reject_stale_receipt(tmp_path, store):
    (tmp_path / "toast.json").write_text("existing")
    with pytest.raises(ValueError, match="fresh"):
        shallow_toast.capture(TARGET, tmp_path, "test")
    store[0].open_tab.assert_not_called()


APP = "https://toast.app/r/test-cafe/order"
MENU = "17f7d00b-b4b4-42a1-af81-f15301c62618"
GROUP = "8eda353a-b1bb-4c04-ad81-5bb423c68bb8"
ITEM = "09e80602-4cd6-4e13-a17d-868d77c35d74"


def app_target():
    return target_for({
        "canonical_id": "dr-test", "canonical_name": "Test Cafe", "latitude": 42.2,
        "longitude": -83.3, "street_address": "900 Main St", "city": "Taylor",
        "ordering_channels": {"toast": {"store_id": GUID, "store_url": APP.removesuffix("/order"),
                                         "discovered_via": "marketplace_discovery"}},
    }, "toast")


def app_snapshot():
    item = {"guid": ITEM, "name": "Soup", "out_of_stock": True,
            "default_modifiers_price": 1.5, "has_modifiers": True}
    group = {"guid": GROUP, "name": "Featured Items", "items": [item]}
    menu = {"id": MENU, "name": "Lunch", "groups": [group]}
    query = {"input": {"restaurantGuid": GUID, "offset": 0, "respectAvailability": True}}
    page = {"key": "paginatedMenuItems:" + json.dumps(query), "count": 1, "total": 1, "menus": [menu]}
    card = {"section": group["name"], "section_id": GROUP, "item_id": ITEM, "price": "$6.00+",
            "name": "Soup", "description": "With bread"}
    return {"source_url": APP, "jsonld": [], "restaurants": [{"guid": GUID, "short_url": "test-cafe"}],
            "toast_app": {"pickup": True, "pages": [page]},
            "headings": [{"section_id": None, "name": "Featured Items"},
                         {"section_id": GROUP, "name": group["name"]}],
            "cards": [dict(card, section_id=None), card]}


def test_app_inventory_from_listing_to_replayed_checkpoint(tmp_path, store):
    client, page = store
    page.update(app_snapshot())
    target = app_target()
    validate_target(target)
    assert target["url"] == APP
    assert toast_scope(APP)["order_mode"] == scope(APP)["order_mode"] == "pickup"
    result = shallow_toast.capture(target, tmp_path, "test")
    assert result["inventory_complete"] and result["restaurant"]["rating"] == 4.75
    assert result["hours"]["behavior"] == "TAKE_OUT"
    item, = result["items"]
    assert item["item_id"] == ITEM and item["is_sold_out"] and item["is_featured"]
    assert item["menu_name"] == "Lunch" and item["section_id"] == GROUP
    assert item["price_text"] == "$6.00+" and item["default_modifiers_price"] == 1.5
    assert client.open_tab.call_args.args[0] == APP
    client.click.assert_not_called()


@pytest.mark.parametrize("url", [
    "http://toast.app/r/test-cafe", "https://toast.app.example/r/test-cafe",
    "https://user@toast.app/r/test-cafe", "https://toast.app/r/../order",
    "https://toast.app/r/test-cafe/item/foo", APP + "?diningOption=delivery",
])
def test_app_planner_rejects_nonbranch_pages(url):
    assert toast_app.order_url(url) is None


def test_app_branch_and_pickup_binding(tmp_path, store):
    with pytest.raises(ValueError, match="registered branch"):
        shallow_toast.capture(dict(app_target(), url=APP.replace("test-cafe", "other")), tmp_path, "test")
    store[0].open_tab.assert_not_called()
    for mutation in ["pickup", "restaurant", "query", "filtered", "offset"]:
        snapshot = app_snapshot()
        page = snapshot["toast_app"]["pages"][0]
        if mutation == "pickup":
            snapshot["toast_app"]["pickup"] = False
        elif mutation == "restaurant":
            snapshot["restaurants"][0]["short_url"] = "other"
        elif mutation == "query":
            page["key"] = page["key"].replace(GUID, ITEM)
        else:
            param = {"filters": ["Soup"]} if mutation == "filtered" else {"offset": 1}
            page["key"] = "paginatedMenuItems:" + json.dumps(
                {"input": {"restaurantGuid": GUID, "respectAvailability": True, "offset": 0, **param}})
        with pytest.raises(ValueError):
            coverage(snapshot, APP, APP)


def test_app_shelf_cannot_cover_missing_native_category_or_a_partial_page():
    snapshot = app_snapshot()
    snapshot["cards"].pop()
    assert not coverage(snapshot, APP, APP)["complete"]
    snapshot = app_snapshot()
    snapshot["toast_app"]["pages"][0]["total"] = 2
    assert "toast_app_partial_catalog" in coverage(snapshot, APP, APP)["reasons"]


def test_app_offer_badge_requires_matching_section_and_placements():
    snapshot = app_snapshot()
    snapshot["headings"][1]["name"] = snapshot["cards"][1]["section"] = "PiesOFFER"
    snapshot["toast_app"]["pages"][0]["menus"][0]["groups"][0]["name"] = "Pies"
    result = coverage(snapshot, APP, APP)
    assert result["complete"] and result["category_repairs"][0]["section"] == "Pies"
    snapshot["cards"][1]["section_id"] = ITEM
    assert not coverage(snapshot, APP, APP)["complete"]


def test_app_duplicate_next_pickup_menu_requires_identical_catalog():
    snapshot = app_snapshot()
    page, = snapshot["toast_app"]["pages"]
    timed = deepcopy(page)
    query = json.loads(page["key"].split(":", 1)[1])
    query["input"]["dateTime"] = "2026-12-30T15:30:00+0000"
    timed["key"] = "paginatedMenuItems:" + json.dumps(query)
    snapshot["toast_app"]["pages"].append(timed)
    assert coverage(snapshot, APP, APP)["complete"]
    assert inventory_signature(snapshot) == inventory_signature(app_snapshot())
    timed["menus"][0]["groups"][0]["items"][0]["out_of_stock"] = False
    with pytest.raises(ValueError, match="ambiguous_catalog"):
        coverage(snapshot, APP, APP)
