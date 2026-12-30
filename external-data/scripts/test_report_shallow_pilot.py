import csv
import json

import pytest

from report_shallow_pilot import _coverage, collect_rows, main, report_row
from shallow_harvest import evidence


TARGET = {"provider": "doordash", "canonical_id": "dr-abc", "name": "Bakery",
          "city": "Taylor", "latitude": 42.2, "longitude": -83.2,
          "url": "https://www.doordash.com/store/123/", "store_id": "123"}


def save(path, **record):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record), encoding="utf-8")


def test_retry_keeps_timings_and_counts_published_items_once(tmp_path):
    folder = tmp_path / "doordash/dr-abc"
    for hour, attempt, status in [(9, "z", "failed"), (10, "a", "complete")]:
        save(folder / "attempts" / attempt / "result.json", target=TARGET, status=status,
             finished_at=f"2026-12-29T{hour:02}:00:00Z", duration_seconds=hour,
             failure_kind="blocked" if status == "failed" else None)
    save(folder / "raw.json", source="fixture")
    save(folder / "menu.json", target=TARGET, scope="pickup_inventory",
         raw_path="raw.json", raw_sha256=evidence(folder, "raw.json"),
         inventory_complete=True, duration_seconds=10,
         hours=["Mon"], restaurant={"rating": 4.6, "rating_count": 10},
         items=[
             {"item_id": "1", "name": "Roll", "like_percent": 0, "price_text": "$1.20",
              "sections": ["Sides", "Breakfast"], "shelf_positions": {"Most Ordered": 3}},
             {"item_id": "2", "name": "Bun", "is_popular": True, "price_minor_units": 0},
             {"item_id": "2", "name": "Bun", "is_best_seller": True, "price": "0.00"},
             {"item_id": "3", "name": "Bagel", "sections": ["Uncategorized"],
              "shelf_positions": {"Featured": 1}}],
         review_flags=["address_mismatch"])
    row = report_row(tmp_path, TARGET)
    assert row["status"] == "complete"
    assert row["attempts"] == 2 and row["attempt_seconds"] == 19
    assert row["capture_seconds"] == 10 and row["last_failure"] == "blocked"
    assert row["distinct_item_ids"] == 3 and row["menu_rows"] == 4
    assert row["placements"] == 6 and row["priced_rows"] == 3
    assert row["rated_ids"] == row["popular_ids"] == 1 and row["shelf_ids"] == 2
    assert row["review_flags"] == "address_mismatch"
    assert row["hours_observed"] and row["restaurant_rating"] == 4.6
    save(folder / "raw.json", source="changed")
    assert report_row(tmp_path, TARGET)["status"] == "incomplete"


def test_omit_unpublished_and_unrelated_menus(tmp_path):
    folder = tmp_path / "doordash/dr-abc"
    save(folder / "attempts/2/result.json", target=TARGET, status="complete", duration_seconds=3,
         finished_at="2026-12-29T12:00:00Z")
    for other in (dict(TARGET, store_id="987"), TARGET):
        save(folder / "menu.json", target=other, inventory_complete=other != TARGET,
             items=[{"name": "Pita", "item_id": "1"}])
        row = report_row(tmp_path, TARGET)
        assert row["status"] == "incomplete"
        assert row["distinct_item_ids"] is None and row["priced_rows"] is None
        assert row["review_flags"] == "publication_not_validated"


def test_cli_keeps_pending_rows_and_failed_attempts(tmp_path, capsys):
    others = [dict(TARGET, provider="grubhub", url=f"https://www.grubhub.com/restaurant/test/{i}",
                   canonical_id=f"dr-{i}") for i in range(2)]
    manifest, report = tmp_path / "manifest.jsonl", tmp_path / "report.csv"
    manifest.write_text("\n".join(map(json.dumps, [TARGET, *others])))
    for target, status in zip(others, ("failed", "incomplete")):
        save(tmp_path / "grubhub" / target["canonical_id"] / "attempts/1/result.json",
             target=target, status=status, failure_kind="unavailable" if status == "failed" else None,
             duration_seconds=30, finished_at="2026-12-29T12:00:00Z")
    main(["--manifest", str(manifest), "--output-dir", str(tmp_path), "--csv", str(report)])
    with report.open(encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    assert [r["status"] for r in rows] == ["pending", "failed", "incomplete"]
    assert all(r["menu_rows"] == "" for r in rows)
    output = capsys.readouterr().out
    assert "grubhub  0/2 complete" in output
    assert "Total  0/3 complete, 2 attempts, 1 incomplete, 1 failed, 1 pending" in output
    assert "1 × unavailable" in output


def test_no_duplicate_manifest_rows(tmp_path):
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text((json.dumps(TARGET) + "\n") * 2)
    with pytest.raises(ValueError, match="one provider"):
        collect_rows(manifest, tmp_path)


def test_export_preserves_price_and_flags_hidden_items(tmp_path):
    source = tmp_path/"manifest"
    source.write_text(json.dumps(TARGET))
    folder = tmp_path/"doordash/dr-abc"
    save(folder/"source.json", data=1)
    save(folder/"menu.json", scope="pickup_inventory", target=TARGET, inventory_complete=True,
         raw_path="source.json", raw_sha256=evidence(folder, "source.json"),
         finished_at="2026-12-29T19:00:00Z", items=[
             {"name": "Regular", "item_id":"1", "price_text":"$6.50+", "sections":["A","B"]},
             {"name": "=Test", "item_id":"2", "available":False},
             {"name": "Lunch", "item_id":"3", "is_displayed":False}])
    main(["--manifest",str(source),"--output-dir",str(tmp_path),"--csv",str(tmp_path/"report.csv"),
          "--dishes",str(tmp_path/"dishes.csv")])
    with (tmp_path/"dishes.csv").open(encoding="utf-8-sig") as f:
        a, b, c = list(csv.DictReader(f))
    assert a["displayed_price"] == "$6.50+" and a["section"] == "A | B" and not a["availability_note"]
    assert b["dish"] == "'=Test" and b["availability_note"] == "unavailable at observation"
    assert c["availability_note"] == "hidden"


def test_provider_notice_is_separate_from_scraper_failure(tmp_path):
    save(tmp_path/"doordash/dr-abc/attempts/x/result.json", target=TARGET, status="failed",
         failure_kind="ordering_unavailable", duration_seconds=5, finished_at="2026-12-29T12:00:00Z")
    assert report_row(tmp_path, TARGET)["status"] == "ordering_unavailable"


@pytest.mark.parametrize("kind", ["CalledProcessError", "pickup_unavailable"])
def test_beyondmenu_missing_control_does_not_prove_ordering_disabled(tmp_path, kind):
    target = dict(TARGET, provider="beyondmenu", url="https://www.beyondmenu.com/123/cafe.aspx")
    result = tmp_path / "beyondmenu/dr-abc/attempts/x/result.json"
    save(result, target=target, status="failed", failure_kind=kind,
         duration_seconds=5, finished_at="2026-12-29T12:00:00Z")
    result.with_name("worker.log").write_text("BeyondMenu pickup is not available")
    row = report_row(tmp_path, target)
    assert (row["status"], row["failure_kind"]) == ("failed", "pickup_control_missing")


def test_catalog_only_dish_export_shows_store_and_item_status(tmp_path, capsys):
    from shallow_harvest import publish
    target = dict(TARGET, provider="clover", url="https://www.clover.com/online-ordering/cafe")
    manifest = tmp_path/"manifest"
    manifest.write_text(json.dumps(target))
    attempt = tmp_path/"clover/dr-abc/attempts/abc"
    save(attempt/"raw.json", menu="fixture")
    notice = "Not accepting online orders"
    doc = {"scope":"catalog_only", "inventory_complete":True, "ordering_notice":notice, "raw_path":"raw.json",
           "items":[{"item_id":"1","name":"Soup","available":True,"price_text":"$3.00"},
                    {"item_id":"2","name":"Lunch","is_displayed":False}]}
    assert publish(attempt, target, doc, 2, "2026-12-29T18:00:00Z")
    main(["--manifest",str(manifest),"--output-dir",str(tmp_path),"--csv",str(tmp_path/"report.csv"),
          "--dishes",str(tmp_path/"dishes.csv")])
    row = report_row(tmp_path, target)
    assert row["status"] == "catalog_only" and not row["failure_kind"]
    assert row["distinct_item_ids"] == row["hidden_or_unavailable_rows"] == 2
    assert not row["pickup_schedule_observed"]
    with (tmp_path/"dishes.csv").open(encoding="utf-8-sig") as f:
        a, b = csv.DictReader(f)
    assert all(i["ordering_notice"] == notice and i["ordering_status"] == "ordering_unavailable"
               and "ordering unavailable" in i["availability_note"] for i in (a,b))
    assert a["displayed_price"] == "$3.00" and "hidden" in b["availability_note"]
    summary = capsys.readouterr().out
    assert "0/1 complete" in summary and "1 catalog only" in summary


def test_hours_and_zero_price_are_explicit():
    closed = _coverage({"items": [{"price_text": "$0.00"}], "hours": "Closed"})
    assert closed["hours_evidence"] == "status only" and not closed["hours_observed"]
    assert closed["zero_price_labels"] == 1
    assert not _coverage({"items": [], "pickup_schedule": {"kind": "asap"}})["pickup_schedule_observed"]
    dated = _coverage({"items": [], "pickup_slots": {"date": "2026-12-30", "choices": [{"text": "11 AM"}]}})
    assert dated["hours_detail"] == "2026-12-30 11 AM" and not dated["hours_observed"]
    assert dated["pickup_schedule_observed"]
    weekly = _coverage({"items": [], "hours": [{"dayRange": "Sunday", "sectionHours": [
        {"startTime": 540, "endTime": 1350}]}]})
    assert weekly["hours_detail"] == "Sunday 09:00–22:30" and weekly["hours_observed"]
    dated = _coverage({"items": [], "hours": {"behavior": "TAKE_OUT", "daily_schedules": [
        {"date": "2026-12-31", "service_periods": [{"start_time": "10:00", "end_time": "20:00"}]},
        {"date": "2027-01-01", "service_periods": []}]}})
    assert dated["hours_detail"] == "2026-12-31 10:00–20:00 | 2027-01-01 no times listed"
    assert dated["pickup_schedule_observed"] and dated["hours_observed"]


@pytest.mark.parametrize("message,status,reason", [
    ("Pickup is unavailable", "ordering_unavailable", "pickup_unavailable"),
    ("No supported BeyondMenu scheduling choice", "failed", "unsupported_scheduling_choice"),
    ("grubhub_order_mode.OrderControlsTimeout: Grubhub order controls did not load",
     "failed", "order_controls_timeout"),
    ("Incomplete Uber Eats inventory: undeclared_catalog_sections:1", "incomplete", "inventory_incomplete"),
])
def test_failed_cli_receipt_uses_specific_evidence(tmp_path, message, status, reason):
    result = tmp_path / "doordash/dr-abc/attempts/x/result.json"
    save(result, target=TARGET, status="failed", failure_kind="CalledProcessError",
         duration_seconds=5, finished_at="2026-12-29T12:00:00Z")
    result.with_name("worker.log").write_text(message + "\nTraceback...")
    row = report_row(tmp_path, TARGET)
    assert (row["status"], row["failure_kind"]) == (status, reason)


def test_delivery_only_is_a_pickup_restriction(tmp_path):
    target = dict(TARGET, provider="grubhub", url="https://www.grubhub.com/restaurant/example/123")
    save(tmp_path/"grubhub/dr-abc/attempts/one/result.json", target=target, status="failed",
         failure_kind="delivery_only", duration_seconds=4, finished_at="2026-12-30T17:00:00Z")
    result = report_row(tmp_path, target)
    assert result["status"] == "ordering_unavailable"
    assert result["ordering_status"] == result["failure_kind"] == "delivery_only"


def test_grubhub_empty_menu_keeps_the_storefront_message(tmp_path):
    target = dict(TARGET, provider="grubhub", url="https://www.grubhub.com/restaurant/example/123")
    banner = "This menu isn't available right now"
    save(tmp_path/"grubhub/dr-abc/attempts/one/result.json", target=target,
         status="ordering_unavailable", failure_kind="menu_unavailable", duration_seconds=24,
         finished_at="2026-12-30T17:00:00Z",
         metrics={"ordering_availability": {"availability": "menu_unavailable", "banner": banner}})
    row = report_row(tmp_path, target)
    assert row["status"] == "ordering_unavailable"
    assert row["ordering_status"] == row["failure_kind"] == "menu_unavailable"
    assert row["ordering_notice"] == banner and row["menu_rows"] is None


def test_uber_disabled_pickup_is_distinct_from_delivery_only(tmp_path):
    target = dict(TARGET, provider="ubereats")
    save(tmp_path/"ubereats/dr-abc/attempts/one/result.json", target=target,
         status="ordering_unavailable", failure_kind="ordering_unavailable", duration_seconds=4,
         finished_at="2026-12-30T17:00:00Z",
         metrics={"ordering_availability":{"availability":"pickup_disabled", "banner":"Pickup control disabled"}})
    row = report_row(tmp_path, target)
    assert row["ordering_status"] == "pickup_disabled"
    assert row["ordering_notice"] == "Pickup control disabled"
