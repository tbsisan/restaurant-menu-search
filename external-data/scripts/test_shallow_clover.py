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


def test_separately_priced_oyster_sizes_survive_bootstrap_and_shallow_capture(cli, tmp_path):
    from clover_observation_history import project_inventory
    from menu_observation_history import normalize_inventory
    from parse_clover_menu import parse_structured_capture

    def sizes(menu):
        template, = menu["items"]
        menu["items"] = [
            dict(template, id=key, name="Oysters " + label, price=price, modifierGroupIds=[],
                 itemUrl="fixture.cloveronline.com/menu/oysters-" + key,
                 options=[{"id": "size" + key, "name": label}])
            for key, label, price in (("12", "Dozen", 4000), ("6", "Half Dozen", 2000))
        ]
        menu["categories"]["main"]["items"] = ["12", "6"]

    snapshot = tiny_snapshot(catalog_change=sizes)
    snapshot["cards"] = [
        {"href": "/menu/oysters-12", "name": "Oysters Dozen", "price": "$40.00"},
        {"href": "/menu/oysters-6", "name": "Oysters Half Dozen", "price": "$20.00"},
    ]
    bootstrap = shallow_clover.rebuild(snapshot, SOURCE, True)
    parsed = parse_structured_capture(bootstrap)["menu_sections"][0]["items"]
    assert [(i["variant"]["name"], i["minimum_price_cents"], i["options"]) for i in parsed] == [
        ("Dozen", 4000, []), ("Half Dozen", 2000, [])]
    history = normalize_inventory(*project_inventory(bootstrap))
    assert history["items"]["6"]["fields"]["variant_name"] == "Half Dozen"
    assert history["items"]["6"]["fields"]["has_options"] is False

    cli.evaluate.return_value = snapshot
    result = shallow_clover.capture(TARGET, tmp_path, "test-profile")
    assert [(i["item_id"], i["name"], i["variant"]["id"], i["price_text"]) for i in result["items"]] == [
        ("12", "Oysters Dozen", "size12", "$40.00"), ("6", "Oysters Half Dozen", "size6", "$20.00")]
    assert all("option_groups" not in i for i in result["items"])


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


@pytest.fixture
def failed_selection(cli, monkeypatch):
    """Run real discovery and the failure checkpoint, with a simulated UI step."""
    from contextlib import contextmanager
    from clover_capture_storage import archive
    from clover_fulfillment import FulfillmentError

    snap = tiny_snapshot()
    snap["fulfillment_state"].update(cart_items=[], cart_open=False, labels=[], scheduled=None)
    cli.evaluate.return_value = snap

    @contextmanager
    def fail(client, tab, mode, url, output, *, label, pacing, on_observation, **kwargs):
        scrape_clover_menu.wait_for_catalog(client, tab, url, output=output, pacing=pacing,
                                            label=label+"-bootstrap", on_observation=on_observation)
        archive(output, label+"-mode-cleanup", snap["fulfillment_state"])
        raise FulfillmentError("Clover UI did not become ready")
        yield

    monkeypatch.setattr(scrape_clover_menu, "select_order_mode", fail)
    return cli


def test_stable_menu_before_failed_pickup_is_searchable_only(failed_selection, tmp_path):
    import shallow_harvest as sh

    work = tmp_path / "attempts" / "current"
    work.mkdir(parents=True)
    menu = shallow_clover.capture(TARGET, work, "test-profile")
    assert menu["review_flags"] == ["pickup_unverified", "fulfillment_unverified"]
    assert "pickup_status" not in menu and "option_groups" not in menu["items"][0]
    assert not (work / "clover.json").exists()
    failed_selection.open_tab.assert_called_once()
    failed_selection.click.assert_not_called()
    failed_selection.navigate.assert_not_called()
    assert sh.publish(work, TARGET, menu, 10, sh.iso())
    assert menu["scope"] == "catalog_only" and not menu["order_mode_verified"]
    assert menu["items"][0]["available"] is None and menu["items"][0]["catalog_available"] is True
    assert sh.completed(tmp_path / "menu.json", TARGET)
    assert not sh.unverified_catalog(menu, {**TARGET, "store_id": "wrong"})
    menu["restaurant"]["slug"] = "other"
    assert not sh.unverified_catalog(menu, TARGET)
    (tmp_path / "menu.json").write_text(json.dumps(menu))
    assert not sh.completed(tmp_path / "menu.json", TARGET)


@pytest.mark.parametrize("change", ["stale", "earlier", "denied", "rate_limit", "missing_cleanup",
                                   "cart", "mismatch", "unstable", "tampered", "missing_frame"])
def test_failed_pickup_replay_requires_the_same_stable_attempt(failed_selection, tmp_path, change):
    from clover_capture_storage import archive, read_json_artifact

    shallow_clover.capture(TARGET, tmp_path, "test-profile")
    output = tmp_path / "clover.json"
    path = tmp_path / "clover.json.attempts.json"
    report = json.loads(path.read_text())
    run = report["run_id"]
    last = report["attempts"][-1]
    proof = read_json_artifact(last["evidence"])
    if change == "stale":
        run = "previous"
    elif change == "earlier":
        report["attempts"].append(last.copy())
    elif change == "denied":
        last["kind"] = "browser_access_denied"
    elif change == "rate_limit":
        last.update(kind="browser_transport_error", http_status=429)
    elif change in ("missing_cleanup", "cart"):
        next(tmp_path.rglob("*-mode-cleanup-*.json")).unlink()
        if change == "cart":
            archive(output, run+"-attempt-1-mode-cleanup", {"cart_items": [{"id": "soup"}], "cart_open": False})
    elif change == "mismatch":
        report["observation"]["inventory_id"] = "other"
    elif change == "unstable":
        proof["traversal"]["stop_reason"] = "timeout"
        last["evidence"] = archive(output, "partial", proof)
    elif change == "tampered":
        Path(proof["observations"][-1]["artifact"]["path"]).write_text("{}")
    elif change == "missing_frame":
        proof["observations"].pop()
        last["evidence"] = archive(output, "broken", proof)
    path.write_text(json.dumps(report))
    if change in ("tampered", "mismatch", "missing_frame"):
        with pytest.raises(ValueError):
            shallow_clover.bootstrap_catalog(TARGET, output, run)
    else:
        assert shallow_clover.bootstrap_catalog(TARGET, output, run) is None


def test_explicit_catalog_check_does_not_imply_pickup(cli, tmp_path, monkeypatch):
    run = "catalog"
    output = tmp_path / "clover.json"
    cli.evaluate.return_value["fulfillment_state"].update(cart_items=[], cart_open=False, labels=[], scheduled=None)
    monkeypatch.setattr(sys, "argv", ["scrape_clover_menu.py", SOURCE, str(output), "--user", "test-profile",
                                      "--run-id", run, "--order-mode", "catalog_only", "--no-options"])
    scrape_clover_menu.main()
    result = shallow_clover.read_inventory(TARGET, output, run, mode="catalog_only")
    assert result["ordering_status"] == "pickup_unverified" and "pickup_status" not in result
    with pytest.raises(ValueError, match="notice"):
        shallow_clover.read_inventory(TARGET, output, run, mode="catalog_only", require_notice=True)
