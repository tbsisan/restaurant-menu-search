"""Offline shallow menu and pickup calendar integration checks."""
import csv
from datetime import datetime
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import shallow_catalog as catalog
import shallow_harvest as worker
import shallow_lookahead as calendars
from test_doordash_pickup_lookahead import STORE as DD_URL, view
from test_holiday_pickup import STORE, URL, calendar, slot
from test_shallow_harvest import target
from test_toast_pickup_lookahead import schedule, URL as TOAST_URL


def test_calendar_stops_before_request_unless_pickup_and_route_verified():
    client = Mock(route_verified=False, egress_evidence={"verified": True})
    read = calendars.dd.capture_open_pickup
    assert read(client, "tab", "42")["error"] == "unverified_route"
    client.evaluate.assert_not_called()
    client.route_verified = True
    client.evaluate.side_effect = [DD_URL, view("delivery"), DD_URL, view(store_id="99")]
    assert read(client, "tab", "42")["error"] == "mode_mismatch"
    assert read(client, "tab", "42")["error"] == "store_mismatch"
    assert client.evaluate.call_count == 4


def test_access_stop_is_never_swallowed():
    with pytest.raises(worker.access.AccessStop):
        calendars.collect("doordash", Mock(side_effect=worker.access.AccessStop()))


def run_worker(tmp_path, monkeypatch, row, capture):
    root = tmp_path / row["provider"] / row["canonical_id"]
    attempt = root / "attempts" / "one"
    attempt.mkdir(parents=True)
    (attempt / "target.json").write_text(json.dumps(row))
    monkeypatch.setattr(worker, "route_environment", lambda _: {})
    monkeypatch.setattr(worker, "profile_tabs", lambda _: [])
    monkeypatch.setattr(worker, "close_current_tab_only", Mock())
    adapter = worker.importlib.import_module("shallow_" + row["provider"])
    monkeypatch.setattr(adapter, "capture", capture)
    assert worker.run_worker(SimpleNamespace(attempt=attempt, profile_id="fake", lookahead=True)) == 0
    assert worker.completed(root / "menu.json", row)
    receipt = json.loads((attempt / "result.json").read_text())
    assert receipt["status"] == "complete"
    return json.loads((root / "menu.json").read_text()), receipt["metrics"]["pickup_calendar"]


def test_calendar_refusal_still_reports_access_event_and_keeps_verified_menu(tmp_path, monkeypatch):
    def capture(row, attempt, profile, *, lookahead):
        assert lookahead
        (attempt / "raw").write_bytes(b"data")
        client = Mock(route_verified=True, egress_evidence={"verified": True})
        client.evaluate.side_effect = [DD_URL, view(), {"error": "calendar_unavailable", "status": 403}]
        result = calendars.collect("doordash", calendars.doordash, client, "tab", "42", attempt)
        return dict(items=[{"name": "Pizza"}], inventory_complete=True, raw_path="raw",
                    pickup_calendar=result)

    ctx = dict(visit="a" * 32, provider="doordash", directory=str(tmp_path), headed=False,
               server=worker.access.NORMAL, profile="fake", restaurant="Cafe", route="test")
    notify = Mock()
    monkeypatch.setattr(worker.access, "notify", notify)
    with worker.access.launching(ctx):
        _, stats = run_worker(tmp_path, monkeypatch, dict(target(), store_id="42", url=DD_URL), capture)
    assert stats["days"] == 0 and stats["reason"] == "access_denied"
    assert worker.access.latest(ctx)["kind"] == "pickup_calendar"
    assert worker.access.latest(ctx)["event"] == "access_denied"
    notify.assert_called_once()


@pytest.mark.parametrize("url", [TOAST_URL, "https://toast.app/r/example-123/order"])
def test_toast_worker_and_read_only_export(tmp_path, monkeypatch, url):
    row = dict(target(), provider="toast", url=url, store_id=STORE)
    hours = dict(schedule(), restaurant_guid=STORE)
    hours["daily_schedules"].extend([
        dict(date="2026-12-26", service_periods=[dict(start_time="08:00", end_time="16:00")],
             override_description=None),
        dict(date="2026-12-27", service_periods=[], override_description="Holiday break")])

    def capture(t, attempt, profile):
        (attempt / "raw").write_text(json.dumps({"harvest": {"ordering_schedule": hours}}))
        return dict(inventory_complete=True, source_url=url, final_url=url, raw_path="raw",
                    items=[{"name": "Coffee"}], hours=hours)

    doc, stats = run_worker(tmp_path, monkeypatch, row, capture)
    assert stats["days"] == 3 and stats["offered"] == 1
    days = doc["pickup_calendar"]["days"]
    assert days["2026-12-25"]["hours"][0]["end_day_offset"] == 1
    assert days["2026-12-25"]["starts"] == ["07:15", "23:45"]
    assert days["2026-12-26"]["reason"] == "hours_only"
    assert days["2026-12-27"]["signal"] == "disabled"
    assert calendars.from_menu(dict(row, store_id="wrong"), doc, None)["days"] == {}
    no_id = dict(row, store_id=None)
    assert not calendars.from_menu(no_id, doc, None)["days"]
    verified = dict(doc, restaurant={"restaurant_guid": STORE})
    assert calendars.from_menu(no_id, verified, None)["days"] == days
    wrong = dict(doc, restaurant={"restaurant_guid": "a" + STORE[1:]})
    assert not calendars.from_menu(row, wrong, None)["days"]
    assert not calendars.from_menu(no_id, wrong, None)["days"]
    assert calendars.from_menu(row, dict(doc, final_url=url.replace("123", "456")), None)["days"] == {}
    assert calendars.from_menu(row, dict(doc, scope="catalog_only"), None)["days"] == {}

    db = tmp_path / "catalog.sqlite"
    with catalog.connect(db, create=True) as conn:
        catalog.ingest(conn, tmp_path, row, (set(), set()))
    conn.close()
    dest = tmp_path / "report.csv"
    catalog.main(["--db", str(db), "export-calendars", str(dest), "--date", "2026-12-25",
                  "--date", "2027-01-01", "--replay-saved"])
    with dest.open(encoding="utf-8-sig") as f:
        first, missing = csv.DictReader(f)
    assert first["source"] == "captured" and first["starts"] == "07:15 23:45"
    assert missing["signal"] == "unknown" and missing["reason"] == "date_not_observed"


def test_uber_replay_uses_last_verified_pickup_picker_and_checks_digest(tmp_path):
    stamp = int(datetime.fromisoformat("2026-12-25T12:30:00-05:00").timestamp())
    item = slot(690, stamp=stamp)
    item["timeWindowViewModel"]["timeWindow"]["endTime"] = 720
    item["timeWindowViewModel"]["text"] = {"accessibilityText": "11:30 AM – 12:00 PM"}
    data = calendar([item])
    data["timeWindowPicker"]["dates"].append(dict(date="2026-12-26", viewState="DISABLED", listItems=[]))
    req = dict(storeUuid=STORE, diningMode="PICKUP", time=dict(asap=True))
    end = tmp_path / "store-end.json"
    end.write_text(json.dumps(dict(endpoint="getStoreV1", request_body=req,
                   response=dict(http_status=200, body=dict(status="success", data=data)))))
    raw = tmp_path / "menu-inventory.json"
    raw.write_text(json.dumps(dict(order_mode="pickup", order_mode_verified=True,
        restaurant=dict(platform_restaurant_id=STORE), request_context=dict(request_body=req),
        raw_artifacts=[dict(path=str(end), sha256=worker.evidence(tmp_path, end.name))])))
    row = dict(provider="ubereats", url=URL, store_id=STORE)
    doc = dict(source_url=URL, inventory_complete=True)
    visit = dict(provider="ubereats", source=str(tmp_path), raw_path=raw.name,
                 raw_sha256=worker.evidence(tmp_path, raw.name), target_json=json.dumps(row))
    result = catalog._saved_calendar(visit, doc)
    day = result["days"]["2026-12-25"]
    assert day["starts"] == ["11:30"] and day["clock_conflict"] and day["clock_offsets_minutes"] == [60]
    assert day["windows"] == [{"start": "11:30", "end": "12:00", "end_day_offset": 0}]
    assert result["days"]["2026-12-26"]["signal"] == "disabled"
    assert not calendars.from_menu(dict(row, store_id="other"), doc, raw)["days"]
    receipt = json.loads(end.read_bytes())
    picker = receipt["response"]["body"]["data"]["timeWindowPicker"]["dates"][0]
    picker["listItems"][0]["timeWindowViewModel"]["text"]["accessibilityText"] = "12:30 PM – 1:00 PM"
    conflict = calendars._uber_day(receipt, picker)
    assert conflict["signal"] == "unknown" and not conflict["starts"] and not conflict["windows"]
    end.write_text("{}")
    assert calendars.collect("ubereats", catalog._saved_calendar, visit, doc)["reason"] == "calendar_read_failed"
    raw.write_text("{}")
    assert catalog._saved_calendar(visit, doc)["reason"] == "inventory_digest_mismatch"
