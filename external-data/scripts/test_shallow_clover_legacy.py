"""Offline fixtures for Clover's disabled-only legacy inventory."""
from copy import deepcopy
import json
from unittest.mock import Mock

import pytest

import shallow_clover_legacy as legacy
from clover_capture_storage import archive
from menu_capture_storage import atomic_json

URL = "https://www.clover.com/online-ordering/ABC"
TARGET = dict(provider="clover", url=URL, store_id="ABC", latitude=42.2, longitude=-83.2,
              timezone="America/Detroit")
BANNER = "Thai Cafe isn’t accepting online orders right now."


def snapshot():
    return dict(url="https://www.clover.com/online-ordering/thai-cafe", legacy_menu_merchants=["ABC"],
                legacy_disabled=dict(name="Thai Cafe", notice=BANNER), legacy_card_count=1,
                legacy_item_ids=["dish"], ready_state="complete", flight_scripts=[], cards=[])


def payload():
    item = dict(id="dish", name="Soup", price=325, available=True, categoryIds=["cat"])
    return dict(snapshot=snapshot(), cards=[dict(id="dish", name="Soup", price="$3.25")],
                menu=dict(items=[item], categories={"cat": dict(id="cat", name="", items=["dish"])}))


def failed(output, *, page=None, status=502, phase="legacy_storefront"):
    page = page or snapshot()
    obs = dict(status=phase, artifact=archive(output, "page", page),
               alternate_url="https://thai-cafe.cloveronline.com/menu/all")
    proof = dict(attempt_label="run-attempt-2-bootstrap", source_url=URL,
                 traversal=dict(stop_reason="browser_error"), observations=[obs])
    last = dict(attempt=2, evidence=archive(output, "discovery", proof),
                http_status=status, kind="browser_transport_error")
    atomic_json(str(output) + ".attempts.json", dict(run_id="run", order_mode="pickup", source_url=URL,
                                                      status="attempt_limit", attempts=[last]))


def browser(monkeypatch):
    client = Mock(proxy=dict(host="proxy.invalid", port=1234, username="test", password="test"),
                  route_verified=True)
    client.open_tab.return_value = "tab"
    client.evaluate.side_effect = [snapshot(), payload()]
    monkeypatch.setattr(legacy, "CamoufoxRestClient", Mock(return_value=client))
    return client


def test_legacy_is_an_unavailable_shallow_catalog_only(monkeypatch, tmp_path):
    client = browser(monkeypatch)
    path = tmp_path / "attempts/one/clover.json"
    failed(path)
    doc = legacy.recover(TARGET, path, "run", "profile")
    assert doc["scope"] == "catalog_only" and doc["ordering_notice"] == BANNER
    assert not doc["fulfillment"]["verified"]
    item, = doc["items"]
    assert item["name"] == "Soup" and item["price_type"] == "unknown" and item["price_text"] == "$3.25"
    assert item["section"] == "Uncategorized" and item["catalog_available"] and not item["available"]
    assert "/oloservice/v1/merchants/ABC/menu" in client.evaluate.call_args.args[1]
    client.close_tab.assert_called_once_with("tab", strict=True)
    raw = json.loads((path.parent / doc["raw_path"]).read_text())
    assert raw["menu"] == payload()["menu"]
    assert raw["run_id"] == "run" and raw["proxy_verified"] is True
    assert legacy.inventory(TARGET, raw["prior"], raw)["items"] == doc["items"]


def test_tampered_handoff_is_rejected_before_revisiting(monkeypatch, tmp_path):
    client = browser(monkeypatch)
    path = tmp_path/"clover.json"
    failed(path)
    page = next(tmp_path.rglob("page-*.json"))
    page.write_text("{}")
    with pytest.raises(ValueError, match="hash|digest"):
        legacy.recover(TARGET, path, "run", "profile")
    client.open_tab.assert_not_called()


@pytest.mark.parametrize("reason", ["no_banner", "closed", "wrong_name", "other_store", "stale",
                                    "denied", "bad_phase", "modern_data", "ambiguous"])
def test_no_recovery_for_live_unrelated_or_uncertain_visits(monkeypatch, tmp_path, reason):
    client = browser(monkeypatch)
    page = snapshot()
    if reason == "no_banner":
        page["legacy_disabled"] = None
    if reason == "closed":
        page["legacy_disabled"]["notice"] = "Closed"
    if reason == "wrong_name":
        page["legacy_disabled"]["name"] = "Other"
    if reason == "other_store":
        page["legacy_menu_merchants"] = ["XYZ"]
    if reason == "ambiguous":
        page["legacy_menu_merchants"].append("XYZ")
    if reason == "modern_data":
        page["flight_scripts"] = ["new menu"]
    path = tmp_path/"clover.json"
    failed(path, page=page, status=403 if reason == "denied" else 502,
           phase="rejected" if reason == "bad_phase" else "legacy_storefront")
    assert legacy.recover(TARGET, path, "old" if reason == "stale" else "run", "profile") is None
    client.open_tab.assert_not_called()


@pytest.mark.parametrize("change", ["notice", "merchant", "price", "name", "ids", "category", "duplicate"])
def test_conflicting_storefront_is_rejected(change):
    data = payload()
    if change == "notice":
        data["snapshot"]["legacy_disabled"] = None
    if change == "merchant":
        data["snapshot"]["legacy_menu_merchants"] = ["other"]
    if change in ("price", "name"):
        data["cards"][0][change] = "different"
    if change == "ids":
        data["cards"][0]["id"] = "other"
    if change == "category":
        data["menu"]["categories"]["cat"]["items"] = []
    if change == "duplicate":
        data["menu"]["items"].append(deepcopy(data["menu"]["items"][0]))
    with pytest.raises(ValueError):
        legacy.inventory(TARGET, snapshot(), data)


def test_no_menu_read_if_ordering_resumes(monkeypatch, tmp_path):
    client = browser(monkeypatch)
    path = tmp_path/"clover.json"
    failed(path)
    client.evaluate.side_effect = [{**snapshot(), "legacy_disabled": None}]
    assert legacy.recover(TARGET, path, "run", "profile") is None
    assert client.evaluate.call_count == 1
    client.close_tab.assert_called_once()
