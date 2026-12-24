import csv
import io
import json
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

import holiday_pickup as holiday

DAY = date(2026, 12, 25)
STORE = "12345678-1234-1234-1234-123456789012"


def slot(start=690, *, state="PRIMARY", day=DAY, stamp=None):
    window = {"date": day.isoformat(), "startTime": start, "startTimeSeconds": stamp}
    return {"timeWindowViewModel": {"viewState": state, "timeWindow": window}}


def calendar(items, state="PRIMARY"):
    return {
        "uuid": STORE, "title": "Diner", "location": {"address": "1 Main St"},
        "scheduledOrderInfo": {"isSchedulable": True},
        "timeWindowPicker": {
            "headerText": {"accessibilityText": "Schedule pickup"},
            "dates": [{"date": DAY.isoformat(), "viewState": state, "listItems": items}],
        },
    }


def test_distinct_enabled_local_pickup_starts_only():
    data = calendar([slot(), slot(), slot(700, state="DISABLED"), slot(720),
                     slot(day=date(2026, 12, 24)), slot(-1), slot(1440)])
    assert holiday.pickup_signal(data, DAY) == ("offered", 2, False)


def test_only_explicit_disabled_empty_day_is_negative():
    assert holiday.pickup_signal(calendar([], "DISABLED"), DAY) == ("disabled", 0, False)
    assert holiday.pickup_signal(calendar([]), DAY)[0] == "unknown"
    assert holiday.pickup_signal(calendar([slot()], "DISABLED"), DAY)[0] == "unknown"
    assert holiday.pickup_signal(calendar([slot()]), date(2026, 12, 26))[0] == "unknown"


def test_missing_and_delivery_calendars_are_uninformative():
    data = calendar([slot()])
    data["timeWindowPicker"]["headerText"]["accessibilityText"] = "Schedule delivery"
    assert holiday.pickup_signal(data, DAY)[0] == "unknown"
    del data["timeWindowPicker"]
    data["adaptedDeliveryHoursInfos"] = {"dates": [DAY.isoformat()]}
    assert holiday.pickup_signal(data, DAY)[0] == "unknown"
    paused = calendar([slot()])
    paused["scheduledOrderInfo"]["isSchedulable"] = False
    assert holiday.pickup_signal(paused, DAY)[0] == "unknown"


def test_clock_conflict_and_local_date_boundary():
    def stamp(hour):
        return int(datetime(2026, 12, 26, hour, tzinfo=timezone.utc).timestamp())

    # 23:00 Detroit is already the 26th UTC. Midnight Detroit is the following day.
    assert holiday.pickup_signal(calendar([slot(1380, stamp=stamp(4))]), DAY) == ("offered", 1, False)
    assert holiday.pickup_signal(calendar([slot(1320, stamp=stamp(4))]), DAY) == ("offered", 1, True)
    assert holiday.pickup_signal(calendar([slot(1380, stamp=stamp(5))]), DAY) == ("unknown", None, True)


def receipt(path: Path, data, **changes):
    request = {"diningMode": "PICKUP", "storeUuid": STORE, "time": {"asap": True}}
    doc = {"endpoint": "getStoreV1", "request_body": request | changes,
           "response": {"http_status": 200, "body": {"status": "success", "data": data}}}
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(doc))
    return path


@pytest.mark.parametrize("changes", [{"storeUuid": "elsewhere"}, {"diningMode": "DELIVERY"},
                                     {"time": {"scheduled": True}}])
def test_identity_mode_and_time_must_match(tmp_path, changes):
    with pytest.raises(ValueError, match="matching pickup"):
        holiday.read_receipt(receipt(tmp_path / "a", calendar([slot()]), **changes), DAY)


def test_pair_latest_per_store_without_counting_unknown_as_withdrawn(tmp_path):
    def sample(day, data):
        return receipt(tmp_path / f"202612{day}T010203000000Z" / "store-end.json", data)

    old = sample(19, calendar([], "DISABLED"))
    recent = sample(20, calendar([slot()]))
    baseline = holiday.load([recent, old, recent], DAY)
    newer = holiday.load([sample(23, calendar([], "DISABLED"))], DAY)
    output = io.StringIO()
    assert holiday.report(baseline, newer, DAY, output) == {("offered", "disabled"): 1}
    assert list(csv.DictReader(io.StringIO(output.getvalue())))[0]["previous_et"].startswith("2026-12-19T20")
    assert holiday.report(baseline, {}, DAY, io.StringIO()) == {("offered", "missing"): 1}
    missing = holiday.load([sample(24, calendar([]))], DAY)
    assert holiday.report(baseline, missing, DAY, io.StringIO()) == {("offered", "unknown"): 1}
    with pytest.raises(ValueError, match="newer"):
        holiday.report(newer, baseline, DAY, io.StringIO())


def test_no_live_mode_without_explicit_route():
    with patch("sys.argv", ["holiday_pickup", DAY.isoformat(), "old.json", "--refresh-into", "new"]):
        with pytest.raises(SystemExit) as exc:
            holiday.main()
    assert exc.value.code == 2


def test_offline_compare_uses_store_id_and_timestamp(tmp_path, capsys):
    earlier = receipt(tmp_path / "20261221T220000000000Z" / "store-end.json", calendar([slot()]))
    newer = receipt(tmp_path / "later" / "other-name.ue.json", calendar([], "DISABLED"))
    doc = json.loads(newer.read_text())
    doc.update(source_url=f"https://www.ubereats.com/store/diner/{STORE}",
               observed_at="2026-12-24T00:00:00+00:00")
    newer.write_text(json.dumps(doc))
    argv = ["holiday_pickup", DAY.isoformat(), str(earlier), "--compare-with", str(newer.parent)]
    with patch("sys.argv", argv), patch.object(holiday, "refresh") as refresh:
        holiday.main()
        refresh.assert_not_called()
    output = capsys.readouterr()
    row, = csv.DictReader(io.StringIO(output.out))
    assert row["checked_et"] == "2026-12-23T19:00:00-05:00"
    assert row["signal"] == "disabled" and row["previous_signal"] == "offered"
    assert "offered -> disabled  1" in output.err
    doc["source_url"] = doc["source_url"][:-1] + "0"
    newer.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="URL mismatch"):
        holiday.read_receipt(newer, DAY)
