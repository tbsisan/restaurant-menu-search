"""Run the actual Toast CLI and receipt validators against an offline store."""
import json
import subprocess
import sys
from copy import deepcopy
from unittest.mock import Mock

import pytest

import menu_ratings
import scrape_toast_menu as toast
import shallow_toast
import toast_app
from toast_discovery import coverage, inventory_signature, snapshot_expression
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
    client, page = store
    page["restaurants"][0].update(name="Toast Cafe", address={"streetAddress": "101 First"})
    page["restaurants"].append({"guid": "other-guid", "short_url": "other", "name": "Wrong location"})
    result = shallow_toast.capture(TARGET, tmp_path, "test")
    assert result["inventory_complete"] and result["restaurant"]["rating_count"] == 39
    assert result["restaurant"]["name"] == "Toast Cafe"
    assert result["restaurant"]["address"]["streetAddress"] == "101 First"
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


def test_toast_listing_reads_only_the_selected_restaurant_and_public_address():
    state = {
        "ROOT_QUERY": {
            "restaurantV2ByShortUrl(here)": {"__ref": "Restaurant:here"},
            "restaurantV2(nearby)": {"__typename": "Restaurant", "guid": "other", "shortUrl": "other",
                                     "name": "Other branch", "location": {"address1": "Wrong street"}},
        },
        "Restaurant:here": {"__typename": "Restaurant", "name": "Corner Cafe", "guid": GUID,
                            "shortUrl": "test-cafe", "location": {"__ref": "Location:here"}},
        "Location:here": {"address1": "123 Main", "city": "Taylor", "state": "MI", "zip": "48180",
                          "phone": "unrelated", "latitude": 42.3},
    }
    expression = snapshot_expression("({cards:[],headings:[]})", "({})")
    harness = """
        const window = {__OO_STATE__:JSON.parse(require('fs').readFileSync(0, 'utf8'))};
        const location = new URL('https://order.toasttab.com/online/test-cafe');
        const document = {querySelectorAll: () => []};
        console.log(JSON.stringify(""" + expression + """));
    """
    raw = subprocess.check_output(["node", "-e", harness], input=json.dumps(state), text=True)
    assert "unrelated" not in raw and "latitude" not in raw
    page = json.loads(raw)
    read = shallow_toast._listed_fields
    selected = read(page, GUID, "test-cafe")
    assert selected["name"] == "Corner Cafe"
    assert selected["address"] == {"streetAddress":"123 Main", "addressLocality":"Taylor",
                                   "addressRegion":"MI", "postalCode":"48180"}
    assert read(page, GUID, "other") == {}
    page["restaurants"].append(dict(page["restaurants"][0], name="Conflicting name"))
    assert read(page, GUID, "test-cafe") == {}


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
    return {"source_url": APP, "jsonld": [], "restaurants": [{"guid": GUID, "short_url": "test-cafe",
            "name": "Test Cafe", "address": {"streetAddress": "100 Main St"}}],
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
    assert result["restaurant"]["name"] == "Test Cafe"
    assert result["restaurant"]["address_source"] == "toast.restaurantV2"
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


def unverified_discovery(page, *, has_item_card=True, title="Test Cafe"):
    import hashlib

    page["signature"] = {"readyState": "complete", "hasItemCard": has_item_card,
                         "hasToastAsset": True, "hasFulfillmentPanel": False, "title": title}
    page["toast_app"]["pickup"] = False
    digest = hashlib.sha256(json.dumps(page, sort_keys=True).encode()).hexdigest()
    frame = {"extraction": {"snapshot_sha256": digest}}
    traversal = {"phase": "finished", "stop_reason": "time_limit_reached", "stable_frames": 8,
                 "frames": 9, "observation_trace": [frame] * 9}
    return {"snapshot": page, "method": shallow_toast.toast_discovery.METHOD, "requested_source_url": APP,
            "resolved_source_url": APP, "coverage": {"reasons": ["toast_app_pickup_unverified"]},
            "complete": False, "traversal": traversal}


@pytest.mark.parametrize("text,cards,expected", [
    ("Delivery\nMenu items unavailable\nOther text", [], {"menu_notice": "Menu items unavailable"}),
    (" MENU  ITEMS unavailable. ", [], {"menu_notice": "MENU ITEMS unavailable."}),
    ("Other text\nWe can't find that page", [], {"page_notice": "We can't find that page"}),
    ("We can’t  find that page.", [], {"page_notice": "We can’t find that page."}),
    ("Some menu items unavailable", [], {}),
    ("Sorry, we can't find that page in this book", [], {}),
    ("We can't find that page", [{"name": "Soup"}], {}),
    ("Menu items unavailable", [{"name": "Soup"}], {}),
])
def test_app_notice_keeps_only_whole_visible_line(text, cards, expected):
    expression = snapshot_expression("({cards:input.cards,headings:[]})", "({})")
    harness = """
        const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
        const window = {__OO_STATE__:{ROOT_QUERY:{}}};
        const location = new URL('https://toast.app/r/test-cafe/order');
        const document = {querySelectorAll: () => [],querySelector: () => null,body:{innerText: input.text}};
        console.log(JSON.stringify(""" + expression + """));
    """
    raw = subprocess.check_output(["node", "-e", harness], input=json.dumps(dict(text=text,cards=cards)), text=True)
    assert "Other text" not in raw
    assert json.loads(raw)["toast_app"] == dict(pickup=False, delivery=False, pages=[], **expected)


def missing_page():
    return dict(source_url=APP, cards=[], headings=[], restaurants=[], jsonld=[],
                toast_app=dict(pickup=False, delivery=False, pages=[]))


def test_missing_page_that_resolves_during_loading_keeps_the_menu(tmp_path):
    page = missing_page()
    page["signature"] = dict(readyState="complete", hasItemCard=False, hasFulfillmentPanel=False,
                             hasToastAsset=True, title="Page not found | Toast Local")
    client = Mock()
    client.evaluate.side_effect = [page] * 10 + [app_snapshot()] * 3
    cards, proof = shallow_toast.toast_discovery.discover_menu(
        client, "tab", "snapshot", tmp_path / "toast.json", APP, APP, pacing=Mock())
    assert proof["complete"] and {card["item_id"] for card in cards} == {ITEM}


@pytest.mark.parametrize("heading", [None, "We can’t find that page"])
def test_missing_page_reaches_toast_cli_worker_and_report(tmp_path, store, monkeypatch, heading):
    from types import SimpleNamespace
    import report_shallow_pilot as report
    import shallow_harvest as worker
    from shallow_failure_reasons import describe

    client, page = store
    page.update(missing_page())
    page["signature"] = dict(readyState="complete", hasItemCard=False, hasFulfillmentPanel=False,
                             hasToastAsset=True, title="Toast" if heading else "Page not found | Toast Local")
    if heading:
        page["toast_app"]["page_notice"] = heading
    target = app_target()
    folder = tmp_path / "toast" / target["canonical_id"]
    attempt = folder / "attempts" / "one"
    attempt.mkdir(parents=True)
    (attempt / "target.json").write_text(json.dumps(target))
    invoke = shallow_toast.subprocess.run

    def run(command, check):
        with pytest.raises(toast.ToastBatchError) as error:
            invoke(command, check=check)
        assert error.value.kind == "toast_page_not_found"
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(shallow_toast.subprocess, "run", run)
    monkeypatch.setattr(worker, "route_environment", lambda _: {})
    monkeypatch.setattr(worker, "profile_tabs", lambda _: [])
    monkeypatch.setattr(worker, "close_current_tab_only", lambda _: None)
    worker.run_worker(SimpleNamespace(attempt=attempt, profile_id="test"))
    result = json.loads((attempt / "result.json").read_text())
    assert worker.failure_kind(attempt, "unknown") == result["failure_kind"] == "toast_page_not_found"
    assert result["status"] == "ordering_unavailable" and not result["unproductive"]
    assert not (folder / "menu.json").exists()
    assert describe(result["failure_kind"], result["status"])["reason"] == "Toast ordering page not found"
    row = report.report_row(tmp_path, target)
    assert row["ordering_status"] == "toast_page_not_found"
    assert row["ordering_notice"] == (heading or "Page not found | Toast Local")
    client.open_tab.assert_called_once()


@pytest.mark.parametrize("change", [None, "generic_title", "challenge", "redirect", "restaurant",
                                    "query", "unstable", "observed", "selected", "no_asset"])
def test_missing_page_replay_needs_stable_empty_toast_evidence(tmp_path, change):
    page = missing_page()
    if change == "restaurant":
        page["restaurants"] = app_snapshot()["restaurants"]
    if change == "query":
        page["toast_app"]["pages"] = app_snapshot()["toast_app"]["pages"]
    if change == "selected":
        page["toast_app"]["delivery"] = True
    title = "Page not found" if change == "generic_title" else "Page not found | Toast Local"
    data = unverified_discovery(page, has_item_card=False, title=title)
    if change == "redirect":
        data["resolved_source_url"] = APP.replace("test-cafe", "other")
    if change == "challenge":
        data["traversal"]["stop_reason"] = "challenge_timeout"
    if change == "unstable":
        data["traversal"]["observation_trace"][-2] = {"extraction": {"snapshot_sha256": "different"}}
    if change == "observed":
        data["observed_items"] = app_snapshot()["cards"]
    if change == "no_asset":
        page["signature"]["hasToastAsset"] = False
    path = tmp_path / "toast.json.discovery.json"
    path.write_text(json.dumps(data))
    saved = shallow_toast.saved_empty_menu(app_target(), path)
    if change:
        assert saved is None
    else:
        assert saved["reason"] == "toast_page_not_found"
        assert json.loads(path.read_text()) == data


@pytest.mark.parametrize("change", [None, "no_banner", "other_guid", "different_page", "items", "challenge",
                                    "unstable", "other_query", "wrong_exit", "no_query"])
def test_empty_toast_menu_requires_stable_visible_evidence(tmp_path, monkeypatch, change):
    from types import SimpleNamespace
    import shallow_harvest as worker
    from shallow_failure_reasons import describe
    target = app_target()
    page = app_snapshot()
    page.update(cards=[], headings=[])
    app = page["toast_app"]
    app.update(delivery=True, menu_notice="Menu items unavailable")
    query, = app["pages"]
    query.update(menus=[], count=0, total=0)
    if change == "no_banner":
        del app["menu_notice"]
    if change == "items":
        query["total"] = 18
    if change == "no_query":
        app["pages"] = []
    if change == "other_query":
        query["key"] = query["key"].replace(GUID, ITEM)
    if change == "other_guid":
        target["store_id"] = ITEM
    if change == "different_page":
        page["source_url"] = APP.replace("test-cafe", "other")
    data = unverified_discovery(page, has_item_card=False)
    if change == "challenge":
        data["traversal"]["stop_reason"] = "challenge_timeout"
    if change == "unstable":
        data["traversal"]["observation_trace"][-2] = {"extraction": {"snapshot_sha256": "different"}}
    folder = tmp_path / "toast" / target["canonical_id"]
    attempt = folder / "attempts" / "one"
    attempt.mkdir(parents=True)
    (attempt / "target.json").write_text(json.dumps(target))

    def run(command, check):
        (attempt / "toast.json.discovery.json").write_text(json.dumps(data))
        raise subprocess.CalledProcessError(2 if change == "wrong_exit" else 1, command)

    monkeypatch.setattr(shallow_toast.subprocess, "run", run)
    if change not in (None, "no_query"):
        with pytest.raises(subprocess.CalledProcessError):
            shallow_toast.capture(target, attempt, "fixture")
        saved = shallow_toast.saved_empty_menu(target, attempt / "toast.json.discovery.json")
        if change == "no_banner":
            assert saved == {"reason": "toast_empty_menu", "notice": None, "mode": "delivery"}
        elif change != "wrong_exit":
            assert saved is None
        return
    monkeypatch.setattr(worker, "route_environment", lambda _: {})
    monkeypatch.setattr(worker, "profile_tabs", lambda _: [])
    monkeypatch.setattr(worker, "close_current_tab_only", lambda _: None)
    worker.run_worker(SimpleNamespace(attempt=attempt, profile_id="fixture"))
    result = json.loads((attempt / "result.json").read_text())
    assert result["status"] == "ordering_unavailable" and result["failure_kind"] == "menu_unavailable"
    assert result["metrics"]["ordering_availability"]["banner"] == "Menu items unavailable"
    assert not result["unproductive"] and not (folder / "menu.json").exists()
    assert "Pickup unknown" in describe("menu_unavailable", result["status"], result["metrics"])["detail"]


@pytest.mark.parametrize("change", [None, "partial", "delivery", "other_branch", "challenge",
                                    "unstable", "wrong_guid", "changed", "wrong_exit"])
def test_unverified_catalog_requires_stable_branch_bound_cards(tmp_path, monkeypatch, change):
    import report_shallow_pilot as report
    import shallow_harvest as worker

    target = app_target()
    page = app_snapshot()
    app = page["toast_app"]
    if change == "partial":
        app["pages"][0]["total"] += 1
    if change == "delivery":
        app["delivery"] = True
    if change == "other_branch":
        page["source_url"] = APP.replace("test-cafe", "another")
    if change == "wrong_guid":
        target["store_id"] = ITEM
    data = unverified_discovery(page)
    traversal = data["traversal"]
    if change == "changed":
        page["cards"][-1]["price"] = "$50"
    if change == "challenge":
        traversal["stop_reason"] = "challenge_timeout"
    if change == "unstable":
        traversal["observation_trace"][-2] = {"extraction": {"snapshot_sha256": "different"}}
    folder = tmp_path / "toast" / target["canonical_id"]
    attempt = folder / "attempts" / "one"
    attempt.mkdir(parents=True)

    def run(command, check):
        (attempt / "toast.json.discovery.json").write_text(json.dumps(data))
        raise subprocess.CalledProcessError(2 if change == "wrong_exit" else 1, command)

    monkeypatch.setattr(shallow_toast.subprocess, "run", run)
    monkeypatch.setattr(menu_ratings, "DISCOVERY_DIR", tmp_path)
    if change:
        with pytest.raises(subprocess.CalledProcessError):
            shallow_toast.capture(target, attempt, "test")
        return
    result = shallow_toast.capture(target, attempt, "test")
    assert worker.publish(attempt, target, result, 15, "2026-12-29T22:00:00Z")
    assert worker.completed(folder / "menu.json", target)
    assert result["scope"] == "catalog_only" and result["order_mode_verified"] is False
    item, = result["items"]
    assert item["available"] is None and item["ordering_status"] == "pickup_unverified"
    assert item["is_featured"] and item["price_text"] == "$6.00+"
    assert "pickup unverified" in report.dish_note(result, item)
    row = report.report_row(tmp_path, target)
    assert row["ordering_status"] == "pickup_unverified" and row["status"] == "catalog_only"
    assert row["provider_name"] == "Test Cafe" and row["provider_street"] == "100 Main St"
    result["order_mode_verified"] = True
    (folder / "menu.json").write_text(json.dumps(result))
    assert not worker.completed(folder / "menu.json", target)


@pytest.mark.parametrize("change", [None, "corroborated_suite", "wrong_suite", "missing_suite", "wrong_city",
                                    "wrong_street", "direction", "wrong_number", "wrong_region", "other_restaurant",
                                    "ambiguous_id", "inconsistent_address", "other_query", "no_registry"])
def test_catalog_without_queued_guid_requires_slug_query_and_branch(tmp_path, monkeypatch, change):
    import shallow_harvest as worker

    monkeypatch.setattr(menu_ratings, "DISCOVERY_DIR", tmp_path)
    target = dict(app_target(), store_id=None)
    snapshot = app_snapshot()
    row, = snapshot["restaurants"]
    row["name"] = "Test Cafe  - Taylor"
    address = row["address"] = dict(streetAddress="900 Main Street", addressLocality="Taylor", addressRegion="MI")
    if change in ("corroborated_suite", "wrong_suite", "missing_suite"):
        target["street"] += " Ste 200"
        if change != "missing_suite":
            address["streetAddress"] += " Suite 400"
            address["address2"] = "Suite 200" if change == "corroborated_suite" else "Suite 400"
    elif change == "wrong_city":
        address["addressLocality"] = "Detroit"
    elif change == "wrong_street":
        address["streetAddress"] = "900 Pine St"
    elif change == "direction":
        address["streetAddress"] = "900 W Main St"
    elif change == "wrong_number":
        address["streetAddress"] = "901 Main St"
    elif change == "wrong_region":
        address["addressRegion"] = "OH"
    elif change == "other_restaurant":
        row["name"] = "Another Cafe"
    elif change == "ambiguous_id":
        snapshot["restaurants"].append(dict(row, guid=ITEM))
    elif change == "inconsistent_address":
        snapshot["restaurants"].append(dict(row, address=dict(address, streetAddress="902 Main St")))
    elif change == "other_query":
        query, = snapshot["toast_app"]["pages"]
        query["key"] = query["key"].replace(GUID, ITEM)
    elif change == "no_registry":
        target.pop("registry_url")
    snapshot["restaurants"].append(deepcopy(row))
    attempt = tmp_path / "attempts" / "one"
    attempt.mkdir(parents=True)
    path = attempt / "toast.json.discovery.json"
    path.write_text(json.dumps(unverified_discovery(snapshot)))
    doc = shallow_toast.unverified_pickup_catalog(target, path)
    if change not in (None, "corroborated_suite"):
        assert doc is None
        return
    assert doc["restaurant"]["restaurant_guid"] == GUID and target["store_id"] is None
    assert ("provider_unit_conflict" in doc["review_flags"]) == (change == "corroborated_suite")
    assert worker.publish(attempt, target, doc, 15, "2026-12-29T22:00:00Z")
    assert worker.completed(tmp_path / "menu.json", target)
    assert doc["order_mode_verified"] is False and doc["items"][0]["available"] is None
    doc["restaurant"]["restaurant_guid"] = ITEM
    (tmp_path / "menu.json").write_text(json.dumps(doc))
    assert not worker.completed(tmp_path / "menu.json", target)


@pytest.mark.parametrize("change", [None, "short_nested", "wrong_subtotal", "mismatched_cards"])
def test_unverified_partial_localizes_flat_shortfall_with_balanced_nested_sibling(tmp_path, monkeypatch, change):
    import shallow_harvest as worker
    import report_shallow_pilot as reporter
    import shallow_catalog as catalog
    import recover_shallow_menus as recovery
    from contextlib import closing

    monkeypatch.setattr(menu_ratings, "DISCOVERY_DIR", tmp_path)
    snapshot = app_snapshot()
    page, = snapshot["toast_app"]["pages"]
    group, = page["menus"][0]["groups"]
    sibling = dict(group, guid=GUID, name="Nested")
    page["menus"][0]["groups"].append(sibling)
    snapshot["headings"].append(dict(section_id=GUID, name="Nested"))
    if change != "mismatched_cards":
        snapshot["cards"].append(dict(snapshot["cards"][-1], section_id=GUID, section="Nested"))
    page.update(count=2, total=3, groupings=[
        dict(guid=MENU, name="Lunch", item_count=4 if change == "wrong_subtotal" else 3, children=[
            dict(guid=GROUP, name=group["name"], item_count=2, nested=change == "short_nested"),
            dict(guid=GUID, name="Nested", item_count=1, nested=True)])])
    target = app_target()
    root = tmp_path / "toast" / target["canonical_id"]
    attempt = root / "attempts" / "one"
    attempt.mkdir(parents=True)
    path = attempt / "toast.json.discovery.json"
    path.write_text(json.dumps(unverified_discovery(snapshot)))
    assert shallow_toast.unverified_pickup_catalog(target, path) is None
    doc = shallow_toast._stable_listing(target, path)
    if change:
        assert doc is None
        return
    assert doc["count_review"]["section_gaps"] == [
        dict(menu="Lunch", section=group["name"], section_id=GROUP, reported=2, shown=1)]
    assert not worker.publish(attempt, target, doc, 15, "2026-12-29T22:00:00Z")
    assert doc["scope"] == "catalog_only" and not doc["order_mode_verified"]
    assert all(i["available"] is None for i in doc["items"])
    assert (attempt / "partial.json").exists() and not (root / "menu.json").exists()
    receipt = dict(target=target, status="incomplete", failure_kind="toast_partial_catalog",
                   duration_seconds=15, finished_at="2026-12-29T22:00:00Z")
    (attempt / "result.json").write_text(json.dumps(receipt))
    report = reporter.report_row(tmp_path, target)
    assert report["status"] == "incomplete" and report["ordering_status"] == "pickup_unverified"
    assert report["partial_catalog_rows"] == 2 and not report["partial_pickup_rows"]
    with closing(catalog.connect(tmp_path / "db.sqlite", create=True)) as db:
        assert catalog.ingest(db, tmp_path, target, (set(), set()), expected=report) == "partial"
        rows = list(db.execute("select * from dishes"))
        assert len(rows) == 2
        for row in rows:
            assert row["menu_status"] == "partial" and row["ordering_status"] == "pickup_unverified"
            assert "pickup unverified" in row["availability_note"]
            assert json.loads(row["item_json"])["available"] is None
    partial = attempt / "partial.json"
    partial.write_text(json.dumps(dict(doc, ordering_status="pickup_verified")))
    assert reporter.report_row(tmp_path, target)["partial_catalog_rows"] is None
    partial.unlink()
    historical = recovery.replay(attempt, target, dict(receipt, status="failed"), False)
    assert historical["items"] == doc["items"] and historical["inventory_complete"] is False


@pytest.mark.parametrize("change", [
    None, "missing_group", "pickup_missing", "price_diff", "unstable", "different_total",
    "localized", "tampered_raw", "tampered_rows", "stale", "unpriced", "nested", "bad_total", "duplicate",
])
def test_partial_pickup_keeps_verified_rows_separate_from_featured_items(tmp_path, change):
    import csv
    import hashlib
    import report_shallow_pilot as reporter
    import shallow_harvest as worker
    import toast_discovery

    target = app_target()
    root = tmp_path / "toast" / target["canonical_id"]
    attempt = root / "attempts" / "observed"
    attempt.mkdir(parents=True)
    path = attempt / "toast.json.discovery.json"
    snap = app_snapshot()
    snap["signature"] = dict(readyState="complete", hasFulfillmentPanel=False, hasItemCard=True, hasToastAsset=True)
    snap["toast_app"]["pages"][0]["total"] = 3 if change == "different_total" else 2
    if change == "price_diff":
        snap["cards"][0]["price"] = "$3.00"
    if change == "unpriced":
        for card in snap["cards"]:
            card["price"] = None
    if change in ("localized", "tampered_raw", "tampered_rows", "stale", "unpriced",
                  "nested", "bad_total", "duplicate"):
        # A real section may have the same name as the promotional shelf.
        child = dict(guid=GROUP, name="Featured Items", item_count=2, nested=change == "nested")
        snap["toast_app"]["pages"][0]["groupings"] = [
            dict(guid=MENU, name="Lunch", item_count=3 if change == "bad_total" else 2,
                 children=[child, child] if change == "duplicate" else [child])]
    if change == "missing_group":
        snap["cards"].pop()
    if change == "pickup_missing":
        snap["toast_app"]["pickup"] = False
    digest = hashlib.sha256(json.dumps(snap, sort_keys=True).encode()).hexdigest()
    trace = [dict(extraction={"snapshot_sha256":digest}) for _ in range(10)]
    if change == "unstable":
        trace[-2]["extraction"]["snapshot_sha256"] = "changed"
    doc = dict(method=toast_discovery.METHOD, complete=False, requested_source_url=APP,
               resolved_source_url=APP, coverage={"reasons":["toast_app_partial_catalog"]}, snapshot=snap,
               traversal=dict(phase="finished", stop_reason="time_limit_reached", frames=len(trace),
                              stable_frames=9, observation_trace=trace))
    path.write_text(json.dumps(doc))
    partial = shallow_toast._stable_listing(target, path)
    if change in ("missing_group", "pickup_missing", "unstable"):
        assert partial is None
        return
    assert partial["count_review"]["gap_matches_featured_repeats"] == (change not in ("price_diff", "different_total"))
    assert len(partial["items"]) == 1 and partial["items"][0]["is_featured"]
    assert not worker.publish(attempt, target, partial, 15, "2026-12-30T17:00:00Z")
    assert (attempt / "partial.json").is_file() and not (root / "menu.json").exists()
    receipt = dict(target=target, status="incomplete", failure_kind="toast_partial_catalog",
                   duration_seconds=15, finished_at="2026-12-30T17:00:00Z")
    (attempt / "result.json").write_text(json.dumps(receipt))
    if change == "tampered_raw":
        path.write_text(path.read_text() + " ")
    if change == "tampered_rows":
        partial["items"][0]["price_text"] = "$99"
        (attempt / "partial.json").write_text(json.dumps(partial))
    if change == "stale":
        later = root / "attempts" / "later"
        later.mkdir()
        (later / "result.json").write_text(json.dumps(dict(
            receipt, status="failed", failure_kind="challenge_timeout", finished_at="2026-12-30T17:01:00Z")))
    manifest = tmp_path / "targets.jsonl"
    manifest.write_text(json.dumps(target) + "\n")
    reporter.write_dishes(tmp_path / "dishes.csv", manifest, tmp_path)
    with (tmp_path / "dishes.csv").open(encoding="utf-8-sig") as stream:
        rows = list(csv.DictReader(stream))
    result = reporter.report_row(tmp_path, target)
    if change != "localized":
        assert not rows and result["partial_pickup_rows"] is None
        return
    row, = rows
    assert result["status"] == "incomplete" and result["partial_pickup_rows"] == 1
    assert result["section_shortfalls"] == "Lunch / Featured Items (1 of 2)"
    assert row["dish"] == "Soup" and row["ordering_status"] == "pickup_verified"
    assert row["availability_note"] == "sold out"
    assert row["review_flags"] == "toast_partial_catalog; provider_street_differs"
