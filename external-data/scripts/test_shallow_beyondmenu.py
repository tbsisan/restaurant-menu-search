"""Exercise the inventory CLI and receipt validators with an offline BeyondMenu tab."""
import json
import sys

import pytest

from beyondmenu_fulfillment import select_order_mode, OrderingUnavailable
import scrape_beyondmenu_menu as scraper
import shallow_beyondmenu as adapter
from test_beyondmenu_catalog import URL
from test_beyondmenu_fulfillment import workflow
import test_beyondmenu_harvest_orchestrator as fixture


TARGET = {"url": URL, "store_id": "33250", "latitude": 42.2, "longitude": -83.2,
          "timezone": "America/Detroit"}


@pytest.fixture
def browser(monkeypatch):
    html = fixture.HTML.replace("</h1>", """</h1><div class="sh-rating">
        <span class="rating-value">4.72</span><span class="rating-count">(118 ratings)</span></div>""")
    html = html.replace('style="display:none">', 'style="display:none" data-is-popular-group="true">'
                        '<div class="menu-groupheader-desc">Lunch until 3 PM</div>')
    monkeypatch.setattr(fixture, "HTML", html)
    monkeypatch.setattr("time.sleep", lambda *_: None)
    client = fixture.install(monkeypatch)

    def run(cmd, *, check):
        assert check and cmd[0] == sys.executable and cmd[1] == str(adapter.SCRAPER)
        assert cmd[cmd.index("--user") + 1] == "pilot"
        assert "--no-options" in cmd
        monkeypatch.setattr(sys, "argv", cmd[1:])
        try:
            scraper.main()
        except SystemExit as exc:
            raise adapter.subprocess.CalledProcessError(exc.code, cmd) from exc

    monkeypatch.setattr(adapter.subprocess, "run", run)
    return client


def test_full_inventory_without_detail_requests(tmp_path, browser):
    result = adapter.capture(TARGET, tmp_path, "pilot")
    assert result["inventory_complete"] and browser.posts == []
    assert result["restaurant"]["rating"] == 4.72 and result["restaurant"]["rating_count"] == 118
    assert result["hours"] is None and result["pickup_schedule"]["kind"] == "scheduled"
    first, lunch = result["items"]
    assert first["price_text"] == "$3.99+" and first["price_is_starting"]
    assert first["description"] == "Each & fresh"
    assert lunch["section"] == "Lunch" and lunch["is_displayed"] is False
    assert result["sections"][1]["description"] == "Lunch until 3 PM"
    assert result["sections"][1]["is_popular"]
    raw = json.loads((tmp_path / result["raw_path"]).read_text())
    assert raw["complete"] is False and raw["options_captured"] is False


def test_different_store_id_stops_before_visit(tmp_path, browser):
    with pytest.raises(ValueError, match="store ID"):
        adapter.capture({**TARGET, "store_id": "999"}, tmp_path, "pilot")
    browser.open_tab.assert_not_called()


@pytest.mark.parametrize("changed", [False, True])
@pytest.mark.parametrize("banner", ["Not accepting online orders", "Not accepting orders"])
def test_recover_disabled_menu_only_with_stable_notice(tmp_path, browser, monkeypatch, changed, banner):
    def disabled(*a, **kw):
        raise OrderingUnavailable(banner)
    monkeypatch.setattr(scraper, "select_order_mode", disabled)
    read = browser.evaluate.side_effect
    def snapshot(tab, expr, **kw):
        data = read(tab, expr, **kw)
        if expr == fixture.RENDERED_CATALOG_JS:
            data["fulfillment_state"] = {"url": URL, "ordering_notice": None if changed else banner}
        return data
    browser.evaluate.side_effect = snapshot
    if changed:
        with pytest.raises(ValueError, match="ordering notice"):
            adapter.capture(TARGET, tmp_path, "pilot")
    else:
        result = adapter.capture(TARGET, tmp_path, "pilot")
        assert result["scope"] == "catalog_only" and result["ordering_notice"] == banner
        assert result["restaurant"]["rating"] == 4.72 and "pickup_schedule" not in result
        assert result["items"][0]["price_text"] == "$3.99+"
        sidecar = json.loads((tmp_path/result["raw_path"]).read_text())
        assert not sidecar["order_mode_verified"] and not sidecar["complete"]
        with pytest.raises(ValueError, match="unavailable BeyondMenu receipt"):
            adapter.validate_unavailable_inventory(sidecar, URL, "another-run")
    assert not (tmp_path/"pickup/menu.json").exists() and browser.posts == []
    browser.open_tab.assert_called_once()
    browser.click.assert_not_called()


@pytest.mark.parametrize("change", [
    {"order_mode": "delivery"}, {"runtime_receipt": None}, {"result": []},
])
def test_reject_corrupt_artifact(tmp_path, browser, change, monkeypatch):
    result = adapter.capture(TARGET, tmp_path, "pilot")
    path = tmp_path / result["raw_path"]
    path.write_text(json.dumps({**json.loads(path.read_text()), **change}))
    monkeypatch.setattr(adapter.subprocess, "run", lambda *a, **kw: None)
    with pytest.raises(ValueError):
        adapter.capture(TARGET, tmp_path, "pilot")


@pytest.mark.parametrize("asap", [False, True])
def test_keep_only_enabled_scheduled_pickup_slots(tmp_path, asap):
    client, _ = workflow(asap=asap)
    read = client.evaluate.side_effect

    def with_disabled_slot(*args):
        state = read(*args)
        state["times"].append({"value": "705", "disabled": True, "text": "11:45 AM"})
        return state

    client.evaluate.side_effect = with_disabled_slot
    receipt = select_order_mode(client, "owned", "pickup", URL, tmp_path / "menu.json")
    if asap:
        assert "pickup_slots" not in receipt
    else:
        assert receipt["pickup_slots"]["date"] == receipt["schedule"]["date"]
        assert [c["text"] for c in receipt["pickup_slots"]["choices"]] == ["11:30 AM"]
