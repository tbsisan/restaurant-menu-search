"""Exercise the shallow worker through the existing offline Uber Eats fixture."""
import json
import sys
from unittest.mock import Mock

import pytest

import scrape_ubereats_menu as worker
import shallow_ubereats as adapter
from test_ubereats_capture import URL, run_capture
import ubereats_capture as ue


STORE = ue.store_id_from_url(URL)
TARGET = dict(provider="ubereats", url=URL, store_id=STORE, latitude=42.2, longitude=-83.2,
              timezone="America/Detroit")


@pytest.fixture
def captured(tmp_path, monkeypatch):
    _, client = run_capture(tmp_path, monkeypatch)
    monkeypatch.setattr(ue.time, "sleep", lambda _: None)
    monkeypatch.setattr(worker.checkpoints, "install_interrupt_handler", lambda: None)
    for key, value in dict(HOST="proxy.test", PORT="8080", USERNAME="user", PASSWORD="fixture",
                           KIND="datacenter").items():
        monkeypatch.setenv("CAMOUFOX_PROXY_" + key, value)
    monkeypatch.setattr(ue, "capture_options", lambda *a: pytest.fail("Unexpected item request"))
    initial = ue.verified_context
    read = client.evaluate.side_effect

    def context(*args):
        result, receipt = initial(*args)
        receipt["response"]["body"]["data"].update(
            hours=[{"dayRange": "Monday", "sectionHours": [
                {"sectionTitle": "Lunch", "startTime": 660, "endTime": 840}]}],
            rating={"ratingValue": 4.5, "reviewCount": "1,500+"},
        )
        return result, receipt

    def evaluate(tab, js):
        rows = read(tab, js)
        if js == worker.EXTRACT_RATINGS_JS:
            return [dict(row, like_percent=95, like_review_count=40, is_popular=True) for row in rows]
        return rows

    def execute(command, *, env, check):
        assert command[0] == sys.executable and check
        assert env["CAMOUFOX_PROXY_GEO_MODE"] == "session-location"
        assert "--no-options" in command and "--no-capture-scheduled-dayparts" in command
        assert command[command.index("--user") + 1] == "fixture"
        monkeypatch.setattr(sys, "argv", command[1:])
        worker.main()

    monkeypatch.setattr(ue, "verified_context", context)
    client.evaluate.side_effect = evaluate
    monkeypatch.setattr(adapter.subprocess, "run", execute)
    return adapter.capture(TARGET, tmp_path, "fixture")


def test_native_inventory_publication(captured, tmp_path):
    assert captured["inventory_complete"] is True
    assert captured["restaurant"]["rating"] == 4.5
    assert captured["restaurant"]["rating_count_kind"] == "lower_bound"
    assert captured["hours"][0]["sectionHours"][0]["endTime"] == 840
    assert captured["order_time"] == {"asap": True}
    assert len(captured["items"]) == 2
    item = captured["items"][0]
    assert item["section"] and item["item_id"] == item["platform_item_id"]
    assert item["like_percent"] == 95 and item["is_popular"]
    assert item["options_capture_status"] == "not_requested"
    assert (tmp_path / captured["raw_path"]).is_file()
    assert not (tmp_path / "pickup/menu.json").exists()


@pytest.mark.parametrize("status", [403, 502])
def test_failed_read_saves_status_without_guessing_from_visible_page(captured, tmp_path, monkeypatch, status):
    failed = tmp_path / "failed"
    monkeypatch.setattr(ue, "verified_context", Mock(side_effect=ue.CaptureReadError(
        "getStoreV1 HTTP failure", kind="http_error", http_status=status)))
    with pytest.raises(SystemExit) as exc:
        adapter.capture(TARGET, failed, "fixture")
    assert exc.value.code == 2
    assert adapter.menu_http_failure(failed, TARGET) == status
    assert adapter.menu_http_failure(failed, dict(TARGET, store_id="wrong")) is None
    path = failed / "evidence/pickup/notes.json"
    notes = json.loads(path.read_text())
    assert notes["error"] == "getStoreV1 HTTP failure"
    notes.pop("http_status")
    path.write_text(json.dumps(notes))
    assert adapter.menu_http_failure(failed, TARGET) is None


def test_optional_calendar_from_real_worker_inventory_without_picker(captured, tmp_path):
    import shallow_lookahead as calendars

    result = calendars.from_menu(TARGET, captured, tmp_path / captured["raw_path"])
    assert result == calendars.unknown("missing_pickup_picker")


def test_rejects_missing_proxy_and_conflicting_id_before_launch(monkeypatch, tmp_path):
    launch = Mock()
    monkeypatch.setattr(adapter.subprocess, "run", launch)
    for prefix in ("CAMOUFOX", "CAMOFOX"):
        monkeypatch.delenv(prefix + "_PROXY_HOST", raising=False)
    with pytest.raises(ValueError, match="registered"):
        adapter.capture(dict(TARGET, store_id="other"), tmp_path, "fixture")
    with pytest.raises(RuntimeError, match="configured proxy"):
        adapter.capture(TARGET, tmp_path, "fixture")
    launch.assert_not_called()


def test_rejects_mixed_capture_evidence(captured, tmp_path):
    path = tmp_path / captured["raw_path"]
    original = path.read_text()
    for field, key, value in [
        ("restaurant", "platform_restaurant_id", "wrong-store"),
        ("request_context", "order_mode", "delivery"),
        (None, "capture_id", "stale"),
    ]:
        doc = json.loads(original)
        (doc[field] if field else doc)[key] = value
        path.write_text(json.dumps(doc))
        with pytest.raises(ValueError):
            adapter._read_inventory(tmp_path, URL, STORE)
    doc = json.loads(original)
    doc["menu"]["sections"][0]["items"].pop()
    path.write_text(json.dumps(doc))
    result = adapter._read_inventory(tmp_path, URL, STORE)
    assert not result["inventory_complete"] and not result.get("partial_items_verified")
    doc = json.loads(original)
    doc["extraction_notes"]["dom_coverage"]["complete"] = False
    path.write_text(json.dumps(doc))
    result = adapter._read_inventory(tmp_path, URL, STORE)
    assert not result["inventory_complete"] and result["partial_items_verified"]


@pytest.mark.parametrize("change", ["valid", "wrong_url", "unverified", "delivery", "generic_failure", "access",
                                    "schedule", "legacy_schedule", "schedule_wrong_branch", "http", "http_challenge"])
def test_worker_carries_explicit_unavailability_to_report(tmp_path, monkeypatch, change):
    from types import SimpleNamespace
    import subprocess
    import shallow_harvest as sh
    from report_shallow_pilot import report_row

    target = {**TARGET, "canonical_id": "example", "name": "Fixture"}
    directory = tmp_path / "ubereats/example/attempts/current"
    directory.mkdir(parents=True)
    (directory / "target.json").write_text(json.dumps(target))
    banner = "Not accepting orders"

    def fail(row, attempt, profile):
        notice = {"order_mode": "delivery" if change == "delivery" else "pickup",
                  "banner": banner, "availability": "not_accepting_orders", "observed_at": sh.iso()}
        notes = {"backend": "official-camoufox", "route": "proxy", "requested_url": URL,
                 "status": "failed" if change == "generic_failure" else "ordering_unavailable",
                 "page": {"url": URL if change != "wrong_url" else "https://www.ubereats.com/store/other/11111111-1111-1111-1111-111111111111"},
                 "proxy_egress_verified": change != "unverified", "order_mode": "pickup", "ordering_availability": notice}
        if "schedule" in change:
            notes.pop("ordering_availability")
            notes.update(status="failed", error_type="ScheduledPickupTimeMismatch")
            if change == "legacy_schedule":
                notes.update(error_type="ModeSelectionFailed",
                             closed_fallback_error="ModeSelectionFailed: Uber Eats pickup summary time mismatch")
            if change == "schedule_wrong_branch":
                notes["page"]["url"] = URL.rsplit("/", 1)[0] + "/11111111-1111-1111-1111-111111111111"
            (attempt / "worker.log").write_text("Uber Eats order mode did not settle to pickup (offered=none)")
        if change.startswith("http"):
            notes.update(status="failed", error_type="CaptureReadError", read_error_kind="http_error", http_status=403)
        sh.atomic_json(attempt / "evidence/pickup/notes.json", notes)
        if change in ("access", "http_challenge"):
            (attempt / "worker.log").write_text("challenge timed out")
        raise subprocess.CalledProcessError(2, ["fixture"])

    monkeypatch.setattr(sh, "route_environment", lambda _: {})
    monkeypatch.setattr(sh, "profile_tabs", lambda _: [])
    monkeypatch.setattr(sh, "close_current_tab_only", lambda _: None)
    monkeypatch.setattr(adapter, "capture", fail)
    assert sh.run_worker(SimpleNamespace(attempt=directory, profile_id="fixture")) != 0
    row = report_row(tmp_path, target)
    assert not (directory.parent.parent / "menu.json").exists()
    if change == "valid":
        assert row["status"] == "ordering_unavailable" and row["ordering_notice"] == banner
    else:
        assert row["status"] == "failed" and not row["ordering_notice"]
        if change == "http":
            from shallow_failure_reasons import describe
            receipt = json.loads((directory / "result.json").read_text())
            assert row["failure_kind"] == "http_error"
            assert describe(row["failure_kind"], row["status"], receipt["metrics"])["detail"] == "HTTP 403"
        if change == "http_challenge":
            assert row["failure_kind"] == "challenge_timeout"
        if "schedule" in change:
            assert row["failure_kind"] == ("pickup_control_missing" if change == "schedule_wrong_branch"
                                           else "scheduled_pickup_time_mismatch")


def delivery_fixture(tmp_path, monkeypatch, *, missing=False):
    from test_ubereats_capture import tiny_store

    args, client = run_capture(tmp_path, monkeypatch, missing=missing)
    args.no_options = args.allow_delivery_catalog = True
    monkeypatch.setattr(ue.time, "sleep", lambda _: None)
    monkeypatch.setattr(ue, "verified_context", Mock(side_effect=ue.ModeSelectionFailed("no pickup")))
    monkeypatch.setattr(ue, "post_read", lambda *_: pytest.fail("Unexpected network read"))
    query = tiny_store()
    for key in query["queryKey"][1:3]:
        key["diningMode"] = "DELIVERY"
    query["data"]["supportedDiningModes"] = [{"mode": "DELIVERY", "isSelected": True}]
    read = client.evaluate.side_effect
    values = {ue.MODE_STATE_JS: dict(url=URL, selected=[], offered=[]),
              ue.DELIVERY_RANGE_JS: True, ue.BOOTSTRAP_JS: [query]}
    client.evaluate.side_effect = lambda tab, js: values[js] if js in values else read(tab, js)
    return args, client, values


def test_out_of_range_delivery_catalog_searchable_without_pickup_claim(tmp_path, monkeypatch):
    from contextlib import closing
    import shallow_catalog as catalog
    import shallow_harvest as harvest

    target = dict(TARGET, name="Fixture", canonical_id="dr-test")
    folder = tmp_path / "ubereats/dr-test"
    attempt = folder / "attempts/one"
    args, client, _ = delivery_fixture(attempt, monkeypatch)
    worker.scrape(args)
    client.open_tab.assert_called_once()
    client.refresh.assert_not_called()
    assert not (attempt / adapter.INVENTORY).exists()
    doc = adapter._read_delivery_catalog(attempt, target)
    assert len(doc["items"]) == 2
    assert harvest.publish(attempt, target, doc, 10, doc["observed_at"])
    assert harvest.completed(folder / "menu.json", target)
    assert doc["price_basis"] == "delivery" and not doc["order_mode_verified"]
    assert all(i["available"] is False and i["order_mode"] == "delivery" for i in doc["items"])
    with closing(catalog.connect(tmp_path / "db", create=True)) as db:
        assert catalog.ingest(db, tmp_path, target, (set(), set())) == "catalog_only"
        rows = list(db.execute("SELECT ordering_status,ordering_notice,availability_note FROM dishes"))
        assert len(rows) == 2
        assert all(status == "delivery_catalog" and notice == "Too far to deliver"
                   and "delivery price" in note for status, notice, note in rows)
    doc["items"][0]["order_mode"] = "pickup"
    (folder / "menu.json").write_text(json.dumps(doc))
    assert not harvest.completed(folder / "menu.json", target)


@pytest.mark.parametrize("problem", ["no_banner", "pickup_control", "pickup_supported",
                                      "disabled_flag", "wrong_branch", "missing_card", "wrong_mode"])
def test_delivery_catalog_requires_explicit_range_and_complete_branch_menu(tmp_path, monkeypatch, problem):
    args, client, values = delivery_fixture(tmp_path, monkeypatch, missing=problem == "missing_card")
    query = values[ue.BOOTSTRAP_JS][0]
    if problem == "no_banner":
        values[ue.DELIVERY_RANGE_JS] = False
    elif problem == "pickup_control":
        values[ue.MODE_STATE_JS]["offered"] = ["PICKUP"]
    elif problem == "pickup_supported":
        query["data"]["supportedDiningModes"].append({"mode": "PICKUP", "isAvailable": True})
    elif problem == "disabled_flag":
        args.allow_delivery_catalog = False
    elif problem == "wrong_branch":
        query["data"]["uuid"] = "other"
    elif problem == "wrong_mode":
        query["queryKey"][1]["diningMode"] = "PICKUP"
    with pytest.raises((ue.ModeSelectionFailed, RuntimeError)):
        worker.scrape(args)
    assert not (tmp_path / adapter.DELIVERY_CATALOG).exists()
    assert not (tmp_path / adapter.INVENTORY).exists()
