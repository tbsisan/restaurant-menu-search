"""Exercise the Clover CLI and its evidence validation against an offline catalog."""
import json
from pathlib import Path
import sys

import pytest

import scrape_clover_menu
import shallow_clover
from test_clover_camoufox_client import SOURCE, mocked_capture, offline_environment, tiny_snapshot


TARGET = {"provider": "clover", "url": SOURCE, "store_id": "merchant1", "latitude": 42.2, "longitude": -83.2,
          "timezone": "America/Detroit"}


@pytest.fixture
def cli(monkeypatch, offline_environment):
    client = mocked_capture(monkeypatch)

    def run(command, *, check):
        assert check and command[0] == sys.executable
        assert Path(command[1]).name == "scrape_clover_menu.py"
        assert command[command.index("--user") + 1] == "test-profile"
        assert command[command.index("--order-mode") + 1] == "pickup"
        assert "--no-options" in command
        with monkeypatch.context() as m:
            m.setattr(sys, "argv", command[1:])
            try:
                scrape_clover_menu.main()
            except SystemExit as exc:
                raise shallow_clover.subprocess.CalledProcessError(exc.code, command) from exc

    monkeypatch.setattr(shallow_clover.subprocess, "run", run)
    return client


def test_shallow_clover_preserves_evidence_without_marking_full_complete(cli, tmp_path):
    def service(merchant):
        merchant["services"][0]["hours"] = {"MONDAY": [{"start": "900", "end": "1700"}]}
        merchant["services"][1]["hours"] = {"MONDAY": [{"start": "1100", "end": "1900"}]}
        merchant["address"] = {"address1": "123 Main St", "city": "Taylor"}

    def marked(menu):
        menu["items"][0]["markerIds"] = ["tag"]
        menu["markers"] = {"tag": {"name": "Featured"}}

    cli.evaluate.return_value = tiny_snapshot(merchant_change=service, catalog_change=marked)
    result = shallow_clover.capture(TARGET, tmp_path, "test-profile")
    assert result["inventory_complete"]
    assert result["restaurant"]["address"]["city"] == "Taylor"
    assert result["hours"] == [{"dayOfWeek": "Monday", "opens": "09:00", "closes": "17:00"}]
    item, = result["items"]
    assert (item["name"], item["section"], item["price_text"]) == ("Soup", "Main", "$0.00")
    assert item["description"] == "Original description" and item["modifier_group_ids"] == ["size"]
    assert result["markers"][item["marker_ids"][0]]["name"] == "Featured"
    assert "option_groups" not in item
    raw = json.loads((tmp_path / result["raw_path"]).read_text())
    assert raw["complete"] is False and raw["catalog"]["modifiers"]
    cli.open_tab.assert_called_once_with(SOURCE, 42.2, -83.2, "America/Detroit")
    cli.navigate.assert_not_called()


def test_shallow_clover_rejects_other_branch(cli, tmp_path):
    with pytest.raises(ValueError, match="merchant ID"):
        shallow_clover.capture({**TARGET, "store_id": "another"}, tmp_path, "test-profile")


def test_disabled_clover_uses_an_independent_catalog_in_the_same_tab(cli, tmp_path, monkeypatch):
    from clover_order_mode import select_order_mode
    monkeypatch.setattr(scrape_clover_menu, "select_order_mode", select_order_mode)
    banner = "Fixture isn't accepting online orders right now."
    s = tiny_snapshot()
    s["fulfillment_state"].update(ordering_banner=banner, cart_open=False, labels=[])
    cli.evaluate.return_value = s
    result = shallow_clover.capture(TARGET, tmp_path, "test-profile")
    assert result["scope"] == "catalog_only" and result["ordering_notice"] == banner
    assert not result["fulfillment"]["verified"] and "pickup_status" not in result
    assert result["items"][0]["name"] == "Soup"
    assert not (tmp_path/"clover.json").exists()
    doc = json.loads((tmp_path/result["raw_path"]).read_text())
    assert doc["capture_run"]["order_mode"] == "catalog_only"
    assert doc["options_captured"] is False
    cli.open_tab.assert_called_once()
    cli.click.assert_not_called()


@pytest.mark.parametrize("failure", ["stale", "delivery", "tampered"])
def test_shallow_clover_requires_fresh_verified_pickup(cli, tmp_path, monkeypatch, failure):
    run = shallow_clover.subprocess.run

    def altered(command, *, check):
        if failure == "stale":
            command[command.index("--run-id") + 1] = "previous"
        if failure == "delivery":
            cli.evaluate.return_value = tiny_snapshot(mode="delivery")
            original = scrape_clover_menu.scrape
            def delivery(args):
                args.order_mode = "delivery"
                original(args)
            monkeypatch.setattr(scrape_clover_menu, "scrape", delivery)
        run(command, check=check)
        if failure == "tampered":
            path = tmp_path / "clover.json"
            raw = json.loads(path.read_text())
            raw["items"][0]["price"] = "$5.00"
            path.write_text(json.dumps(raw))

    monkeypatch.setattr(shallow_clover.subprocess, "run", altered)
    with pytest.raises(ValueError, match="stale|pickup not verified|differs from source payload"):
        shallow_clover.capture(TARGET, tmp_path, "test-profile")
