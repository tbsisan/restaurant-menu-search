"""DoorDash redirect failures from the December 15 pickup pass. No browser or local menu data."""
import argparse
import json
from unittest.mock import Mock

import pytest

import orchestrate_doordash_harvests as fleet
import spike_doordash_network_capture as dd


BASE = "https://www.doordash.com/store/"
HAMOUDI = BASE + "hamoudi-eats-dearborn-37066545"
TEA = BASE + "z-s-bubble-tea-dearborn-hts-east-dearborn-heights-976777"
TEA_REDIRECT = BASE + "zs-bubble-tea-dearborn-heights-976777/2063949"
PICKUP = "?pickup=true"


@pytest.mark.parametrize("store,source,redirect,history_only", [
    ("37066545", HAMOUDI, HAMOUDI + "/114617749", False),
    ("976777", TEA, TEA_REDIRECT, True),
])
def test_redirect_preserves_detail_and_history_keys(tmp_path, monkeypatch, store, source, redirect, history_only):
    query = tmp_path / "query"
    query.write_text("fixture")
    monkeypatch.setattr(dd, "QUERY_PATH", query)
    monkeypatch.setattr(dd.time, "sleep", lambda *_: None)
    monkeypatch.setattr(dd, "verify_existing_capture_profile", lambda *a: None)
    monkeypatch.setattr(dd.Pacer, "maybe_browse_menu", lambda *a: None)
    client = Mock(proxy=dict(host="proxy.test", port=8000, username="test", password="test"))
    client.current_tab.return_value = "tab"
    tab_url = source + PICKUP
    client.evaluate.side_effect = lambda tab, js: tab_url if js == "location.href" else {"url": tab_url}
    output = tmp_path / "capture.json"
    args = argparse.Namespace(store_id=store, output=output, url=source + "/" + PICKUP, order_mode="pickup",
        items_file=None, sample_per_section=0, incremental_per_section=0, incremental_mean_per_section=None,
        incremental_target_fraction=1.0, sample_seed=1, limit=0, resume=True, pacing="fast", latitude=0,
        longitude=0, timezone="America/Detroit")
    fetch = Mock(return_value={"ok": True, "item_page": {"itemHeader": {"id": "1"}},
                               "diagnostic": {"outcome": "success", "fulfillment_type": "Pickup"}})
    monkeypatch.setattr(dd, "fetch_item_page", fetch)

    def discover(*args, **kwargs):
        return ([{"item_id": "1", "name": "Tea", "section": "Drinks"}],
                {"status": "complete", "stop_reason": "bottom_stable",
                 "collection_state": {"url": tab_url}})

    monkeypatch.setattr(dd, "collect_items", discover)
    history = dd.discovery_history_path(output)
    if history_only:
        dd.update_discovery_history(history, store_url=source + PICKUP, store_id=store, items=[],
            discovery={"status": "incomplete"}, observed_at="2026-01-01T00:00:00Z")
    else:
        dd.cmd_harvest(client, args)
    previous = dd.read_discovery_history(history)
    tab_url = redirect + "/" + PICKUP
    dd.cmd_harvest(client, args)
    current = dd.read_discovery_history(history)
    assert current["scope"] == previous["scope"]
    assert current["snapshots"][:-1] == previous["snapshots"]
    assert current["scope"]["source_url"] == source + PICKUP
    saved = dd.read_harvest_checkpoint(output)
    assert saved["source_url"] == source + PICKUP
    assert saved["harvest"]["discovery"]["collection_state"]["url"] == redirect + "/" + PICKUP
    assert saved["items"][0]["item_page_capture"]["fulfillment_type"] == "Pickup"
    fetch.assert_called_once()
    # Both persistent keys still omit the hydrated suffix. The prior discovery
    # is now the only evidence that ties this capture to a particular menu.
    before = output.read_bytes(), history.read_bytes()
    tab_url = redirect.rsplit("/", 1)[0] + "/1234/" + PICKUP
    with pytest.raises(SystemExit, match="menu ID mismatch"):
        dd.cmd_harvest(client, args)
    assert before == (output.read_bytes(), history.read_bytes())
    fetch.assert_called_once()


@pytest.mark.parametrize("invalid", [
    TEA_REDIRECT, TEA_REDIRECT.replace("976777", "976778") + PICKUP,
    TEA_REDIRECT.replace("www.doordash.com", "wrong.example") + PICKUP,
    TEA_REDIRECT.replace("https:", "http:") + PICKUP,
    BASE + "other/976777" + PICKUP, BASE + "wrong-976777/extra" + PICKUP,
    BASE + "wrong-976777/2063949/1" + PICKUP, BASE + "wrong-976777/1" + PICKUP,
])
def test_rejects_unrelated_store_mode_origin_path_and_menu(invalid):
    with pytest.raises(ValueError):
        dd.harvest_source_url("976777", TEA_REDIRECT + PICKUP, invalid, TEA + PICKUP)


def test_unrelated_slug_on_disk_is_not_a_verified_alias():
    with pytest.raises(ValueError):
        dd.harvest_source_url("976777", TEA_REDIRECT + PICKUP, TEA + PICKUP, BASE + "unknown-976777" + PICKUP)
    with pytest.raises(ValueError):
        dd.harvest_source_url("976777", TEA_REDIRECT + PICKUP, None, TEA + PICKUP)
    # Historical artifacts may use the fully resolved URL as their scope.
    assert dd.harvest_source_url("976777", TEA_REDIRECT + PICKUP, TEA + PICKUP,
                                 TEA_REDIRECT + PICKUP) == TEA_REDIRECT + PICKUP


def test_worker_passes_exact_opened_url_to_harvest(tmp_path, monkeypatch):
    restaurant = fleet.Restaurant("Z's Bubble Tea", "Dearborn Heights", TEA, "976777")
    pool = tmp_path / "pool.json"
    pool.write_text("{}")
    args = argparse.Namespace(restaurant_json=json.dumps(restaurant.__dict__), mode="pickup",
        profile_id=["fixture"], done_file=str(tmp_path / "done.json"), output=str(tmp_path / "menu.json"),
        pool=str(pool), profile_map=str(pool), secrets=str(pool), mean_per_section=1.0, pacing="fast")
    for name in ("load_export_file", "resolve_profile", "require_resolved_route", "close_current_tab_only"):
        monkeypatch.setattr(fleet, name, Mock(return_value={}))
    run = Mock(return_value=argparse.Namespace(returncode=0))
    monkeypatch.setattr(fleet.subprocess, "run", run)
    assert fleet.worker(args) == 0
    opened, harvested = [call.args[0] for call in run.call_args_list]
    assert opened[opened.index("open") + 1] == harvested[harvested.index("--url") + 1] == TEA + PICKUP


def test_explicit_menu_conflict_cannot_hide_behind_an_unhydrated_url(tmp_path):
    menu = HAMOUDI + "/114617749" + PICKUP
    other_menu = HAMOUDI + "/114617750" + PICKUP
    initial = HAMOUDI + PICKUP
    assert dd.same_store_collection_url(menu, initial)
    assert not dd.same_store_collection_url(other_menu, menu)
    assert not dd.same_store_collection_url(other_menu, initial, requested_url=menu)
    assert not dd.same_store_collection_url(other_menu, initial, previous_collection_url=menu)
    history = tmp_path / "history.json"
    with pytest.raises(ValueError, match="collection URL"):
        dd.update_discovery_history(history, store_url=menu, store_id="37066545", items=[],
            discovery={"status": "complete", "collection_state": {"url": other_menu}},
            verified_tab_url=initial, observed_at="2026-01-01T00:00:00Z")
    assert not history.exists()


def test_percent_encoded_slug_matches_raw_checkpoint_slug():
    raw = BASE + "paradise-street-eats-&-biryani-dearborn-800726/20928352" + PICKUP
    encoded = BASE + "paradise-street-eats-%26-biryani-dearborn-800726" + PICKUP
    assert dd.harvest_source_url("800726", encoded, encoded, raw) == raw
