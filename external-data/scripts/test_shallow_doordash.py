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
    feed["storeHeader"].update(name="Pie House", address=dict(
        street="123 Main Rd", city="Taylor", state="MI", displayAddress="123 Main Rd, Taylor, MI 48180",
        countryShortname="US", irrelevant="unused"))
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
    assert "pickup_calendar" not in result
    assert result["inventory_complete"]
    assert result["restaurant"]["rating"] == 4.6
    restaurant = result["restaurant"]
    assert restaurant["name"] == "Pie House" and restaurant["name"] != TARGET["name"]
    assert restaurant["address"] == dict(streetAddress="123 Main Rd", addressLocality="Taylor",
                                          addressRegion="MI", displayAddress="123 Main Rd, Taylor, MI 48180",
                                          addressCountry="US")
    assert restaurant["address_source"] == "doordash.storeHeader"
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
    browser.state["listing"] = {"name": "Pie Shop", "address": {"streetAddress": "52 Broadway"}}
    browser.state["mosaic_card_count"] = 1
    result = worker.capture({**TARGET, "url": URL.replace("/78/", "/")}, tmp_path, "fixture")
    assert result["inventory_complete"]
    assert result["items"][1]["price_text"] is None
    assert result["source_url"] == URL.replace("/78/", "/")
    assert result["final_url"].endswith("/78?pickup=true")
    assert result["items"][1]["shelf_positions"] == {"Picked for you": 1}
    assert result["restaurant"]["name"] == "Pie Shop"
    assert result["restaurant"]["address_source"] == "doordash.restaurant_jsonld"
    assert result["restaurant"]["address"]["streetAddress"] == "52 Broadway"


def test_mosaic_omits_conflicting_store_without_copying_target(browser, tmp_path):
    browser.feed = extract(mosaic())
    browser.state.update(mosaic_card_count=1, listing=dict(url="https://www.doordash.com/store/other-99/",
                         name="Wrong Restaurant", address={"streetAddress": "99 Other St"}))
    result = worker.capture({**TARGET, "street": "1 Expected St"}, tmp_path, "fixture")
    assert result["inventory_complete"]
    assert result["restaurant"] == {"store_id": "42"}


def test_store_name_keeps_late_rating_and_rejects_other_restaurant_address(browser, tmp_path):
    browser.feed.pop("store_rating")
    browser.feed["listing"].pop("address")
    browser.final.update(store_rating={"score": "4.4", "count": "4k+"},
                         listing={"name": "Other restaurant", "address": {"streetAddress": "Wrong street"}})
    store = worker.capture(TARGET, tmp_path, "fixture")["restaurant"]
    assert store["name"] == "Pie House" and store["rating"] == 4.4
    assert "address" not in store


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


@pytest.mark.parametrize("outcome", ["restarted", "dialog", "frame", "both", "image_failure", "late_notice"])
def test_empty_scroll_refreshes_once_or_preserves_the_blocker(browser, tmp_path, monkeypatch, outcome):
    import menu_browser_interactions as ui
    browser.state.update(feed_candidate=False)
    original = browser.evaluate
    refreshed = []
    browser.refresh = refreshed.append
    screenshots = []

    def screenshot(tab):
        screenshots.append(tab)
        if outcome == "image_failure":
            raise OSError("offline")
        return b"\x89PNG\r\n\x1a\nfixture"

    browser.screenshot = screenshot

    def evaluate(tab, expression):
        if expression == ui._RELOAD_STATE_JS:
            return dict(url=URL, y=0, blocked=outcome != "restarted",
                        dialog=outcome in {"dialog", "both", "image_failure", "late_notice"},
                        frame=outcome in {"frame", "both"})
        if expression == dd.COLLECT_STEP_JS:
            return {"items": []}
        if expression == dd.SCROLL_STATE_JS:
            return dict(y=0, h=12000, viewport=900)
        if expression == dd.DISCOVERY_PAGE_STATE_JS and browser.scrolls and outcome == "late_notice":
            return dict(browser.state, problem_signals=["inactive_listing"], inactive_notice="Pizza is not active")
        return original(tab, expression)

    monkeypatch.setattr(browser, "evaluate", evaluate)
    result = worker.capture(TARGET, tmp_path, "fixture")
    assert not result["inventory_complete"] and result["items"] == []
    assert len(refreshed) == (1 if outcome == "restarted" else 0)
    assert screenshots == ([] if outcome == "restarted" else ["tab"])
    png = tmp_path / "evidence/pickup/page.png"
    if outcome in {"restarted", "image_failure"}:
        assert not png.exists()
    else:
        assert png.read_bytes() == b"\x89PNG\r\n\x1a\nfixture"
    if outcome == "late_notice":
        assert result["ordering_status"] == "inactive_listing"
    else:
        assert result["stop_reason"] == "scroll_stalled"
        reload = result["scroll_reload"]
        assert reload["observed_item_count"] == 0 and reload["same_menu"]
        if outcome == "restarted":
            assert reload["outcome"] == "scroll_stalled"
        else:
            assert reload["skip_reason"] == {"dialog": "dialog_visible", "frame": "challenge_frame",
                                             "both": "dialog_and_challenge_frame",
                                             "image_failure": "dialog_visible"}[outcome]
            assert reload["screenshot"] == ("failed" if outcome == "image_failure" else "saved")


def test_partial_capture_retains_evidence(browser, tmp_path):
    browser.final.update(problem_signals=["something went wrong"])
    result = worker.capture(TARGET, tmp_path, "fixture")
    assert not result["inventory_complete"]
    assert not result.get("partial_items_verified")
    assert json.loads((tmp_path / result["raw_path"]).read_text())["state"] == "incomplete"


def test_coverage_only_warning_keeps_verified_cards(browser, tmp_path, monkeypatch):
    update = dd.update_discovery_history

    def coverage_warning(*args, **kwargs):
        history = update(*args, **kwargs)
        history["snapshots"][-1]["absence_supported"] = False
        return history

    monkeypatch.setattr(dd, "update_discovery_history", coverage_warning)
    result = worker.capture(TARGET, tmp_path, "fixture")
    assert not result["inventory_complete"] and result["partial_items_verified"]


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


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize("signal,field,notice", [
    ("menu_unavailable", "menu_unavailable_notice", "Menu unavailable"),
    ("ordering_unavailable", "ordering_unavailable_notice", "Unavailable"),
])
def test_store_notice_blocks_even_a_visible_menu(browser, tmp_path, late, signal, field, notice):
    page = browser.final if late else browser.state
    page.update(problem_signals=[signal], **{field: notice})
    result = worker.capture(TARGET, tmp_path, "fixture", lookahead=True)
    assert result["ordering_status"] == signal and result["ordering_notice"] == notice
    assert not result["items"] and not browser.scrolls and "pickup_calendar" not in result
    assert not (tmp_path / "doordash.discovery-history.json").exists()


def test_verified_menu_with_closed_buttons_is_still_collected(browser, tmp_path):
    browser.state["both_methods_closed"] = True
    result = worker.capture(TARGET, tmp_path, "fixture")
    assert result["inventory_complete"] and result["items"]


@pytest.mark.parametrize("bad", ["store_id", "card_menu_id", "mode"])
def test_closed_methods_do_not_hide_a_real_mismatch(browser, tmp_path, bad):
    browser.state.update(both_methods_closed=True, mosaic_card_count=1)
    browser.feed = dict(url=URL, layout="mosaic", error="menu_selection_missing",
                        store_id="42", card_menu_id="78", mode="Pickup")
    browser.feed[bad] = "Delivery" if bad == "mode" else "999"
    with pytest.raises(ValueError, match="feed identity mismatch"):
        worker.capture(TARGET, tmp_path, "fixture")


@pytest.mark.parametrize("closed", [True, False])
def test_missing_selected_menu_needs_both_closed_signals(browser, tmp_path, closed):
    props = mosaic()
    data = props["initialReactQueryState"]["queries"][1]["state"]["data"]
    data["page_metadata"]["selected_menu_id"] = "$undefined"
    browser.feed = extract(props)
    browser.state.update(mosaic_card_count=1, both_methods_closed=closed)
    result = worker.capture(TARGET, tmp_path, "fixture")
    assert not result["inventory_complete"] and not result["items"] and not browser.scrolls
    assert not result.get("partial_items_verified")
    raw = json.loads((tmp_path / result["raw_path"]).read_text())
    assert raw["discovery"]["structured"]["error"] == "menu_selection_missing"
    if closed:
        assert result["ordering_status"] == "ordering_unavailable"
        assert result["ordering_notice"] == "Pickup and delivery marked closed"
        assert not (tmp_path / "doordash.discovery-history.json").exists()
    else:
        assert raw["state"] == "incomplete" and "ordering_status" not in result


def test_same_tab_calendar_keeps_literal_url_and_each_date(browser, tmp_path):
    import doordash_pickup_lookahead as reader
    from test_doordash_pickup_lookahead import CALENDAR, row, slot, view

    original = browser.evaluate
    calls = []

    def evaluate(tab, expression):
        assert tab == "tab"
        if expression == "location.href":
            return URL
        if expression.startswith("(" + reader._STOREFRONT):
            return view()
        if expression == reader.schedule_expression(URL, "42"):
            calls.append(expression)
            return dict(schedule_url=CALENDAR, status=200, available_days=[
                row(day=24, disabled=True), row(slot(), slot(start="14:00", end="14:10",
                                                             label="9:00 AM-9:10 AM"))])
        return original(tab, expression)

    browser.evaluate = evaluate
    result = worker.capture(TARGET, tmp_path, "fixture", lookahead=True)
    assert result["inventory_complete"] and len(calls) == 1
    calendar = result["pickup_calendar"]
    assert calendar["days"]["2026-12-24"]["signal"] == "disabled"
    assert calendar["days"]["2026-12-25"]["starts"] == ["08:00", "09:00"]
    saved = json.loads((tmp_path / calendar["evidence_file"]).read_text())
    assert len(saved["available_days"][1]["time_windows"]) == 2


@pytest.mark.parametrize("error", [TimeoutError(), {"error": "calendar_unavailable", "status": 429}])
def test_failed_optional_request_keeps_inventory(browser, tmp_path, monkeypatch, error):
    import doordash_pickup_lookahead as reader
    from unittest.mock import Mock

    monkeypatch.setattr(reader, "capture_open_pickup", Mock(side_effect=[error]))
    result = worker.capture(TARGET, tmp_path, "fixture", lookahead=True)
    assert result["inventory_complete"] and len(result["items"]) == 1
    calendar = result["pickup_calendar"]
    assert not calendar["days"]
    assert calendar["reason"] == ("rate_limited" if isinstance(error, dict) else "calendar_read_failed")
