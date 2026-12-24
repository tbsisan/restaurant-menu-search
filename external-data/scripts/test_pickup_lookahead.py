"""Runner, replay and route safeguards. All tests are offline."""
from contextlib import contextmanager, nullcontext
from datetime import date, datetime
import gzip
import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import pickup_lookahead as cli

URL = "https://www.doordash.com/store/123/"
DAY = date(2035, 12, 25)


def sample():
    return {
        "schema_version": 1, "provider": "doordash", "mode": "pickup",
        "url": URL, "store_id": "123", "day": DAY.isoformat(), "timezone": "America/Detroit",
        "observed_at": "2035-12-24T11:00:00-05:00",
        "evidence": {"day": DAY.isoformat(), "error": "challenge"},
        "result": {"signal": "offered", "starts": ["12:00"]},
    }


@pytest.mark.parametrize("provider,url,store", [
    ("toast", "https://order.toasttab.com/online/example", "order.toasttab.com/example"),
    ("doordash", URL, "123"),
    ("grubhub", "https://www.grubhub.com/restaurant/test-100-example/1234", "1234"),
    ("clover", "https://example.cloveronline.com/menu/all", "example"),
])
def test_adapters_and_strip_settings(provider, url, store):
    assert cli.branch(provider, url + "?mode=delivery#id", store) == (url, store)


@pytest.mark.parametrize("url", [
    "http://www.doordash.com/store/123/", "https://b@www.doordash.com/store/123/",
    "https://www.doordash.com:443/store/123/", "https://www.doordash.com.example.org/store/123/",
    "https://www.doordash.com/store/321/",
])
def test_invalid_branch_before_browser(url, tmp_path, monkeypatch):
    nav = MagicMock()
    monkeypatch.setattr(cli, "verified_page", nav)
    with pytest.raises(ValueError):
        cli.check("doordash", DAY, url, route="test", output=tmp_path / "out", store_id="123")
    nav.assert_not_called()


@pytest.mark.parametrize("overrides", [
    {"provider": "../invalid"}, {"schema_version": 2}, {"mode": "delivery"}, {"store_id": None},
    {"store_id": "321"}, {"timezone": "UTC"}, {"observed_at": "2035-12-24T00:00:00"},
    {"observed_at": "2035-12-26T06:00:00Z"},
])
def test_replay_requires_valid_context(overrides):
    with pytest.raises(ValueError):
        cli.interpret({**sample(), **overrides})


def test_utc_already_tomorrow_and_recompute_not_trust_summary():
    result = cli.interpret({**sample(), "observed_at": "2035-12-26T03:00:00Z"})
    assert result["signal"] == "unknown"
    assert result["first_start"] is result["last_start"] is None


def test_record_and_offline_replay(tmp_path, monkeypatch, capsys):
    page = MagicMock()
    monkeypatch.setattr(cli, "verified_page", lambda route: nullcontext(page))
    capture = MagicMock(return_value=sample()["evidence"])
    monkeypatch.setattr(cli.adapter("doordash"), "capture", capture)
    out = tmp_path / "out"
    cli.main(["check", "doordash", DAY.isoformat(), URL + "?delivery", "--route", "test", "--out", str(out)])
    capture.assert_called_once_with(page, URL, "123", DAY)
    page.screenshot.assert_called_once()
    summary = json.loads(capsys.readouterr().out)
    path = out / "receipt.json"
    receipt = json.loads(path.read_text())
    assert receipt["result"] == summary["result"] and receipt["url"] == URL
    assert receipt["result"]["signal"] == "unknown"
    receipt["result"] = sample()["result"]
    path.write_text(json.dumps(receipt))
    monkeypatch.setattr(cli, "verified_page", None)
    cli.main(["replay", str(path)])
    assert json.loads(capsys.readouterr().out) == summary
    with pytest.raises(FileExistsError):
        cli.check("doordash", DAY, URL, route="test", output=out)
    with pytest.raises(ValueError):
        cli.check("doordash", date(1999, 1, 1), URL, route="test", output=tmp_path / "past")


@pytest.mark.parametrize("fields", [
    {"starts": ["24:15"]}, {"starts": ["09:60"]}, {"starts": []}, {"signal": "closed"},
    {"signal": "unknown"}, {"hours": [{"start": "18:15", "end": "02:00", "end_day_offset": 0}]},
    {"windows": [{"start": "18:15", "end": "20:00", "end_day_offset": 2}]},
])
def test_reject_invalid_summary(fields, monkeypatch):
    result = {"signal": "offered", "reason": "slots", "starts": ["12:00"], **fields}
    monkeypatch.setattr(cli.adapter("doordash"), "interpret", lambda *args: result)
    with pytest.raises(ValueError):
        cli.interpret(sample())


def test_separate_starts_never_fill_breaks(monkeypatch):
    result = {"signal": "offered", "reason": "slots", "starts": ["18:15", "12:15", "18:15"]}
    monkeypatch.setattr(cli.adapter("doordash"), "interpret", lambda *args: result)
    value = cli.interpret(sample())
    assert value["slot_count"] == 2
    assert value["starts"] == ["12:15", "18:15"]
    assert "hours" not in value and "windows" not in value


@pytest.mark.parametrize("kind,ip", [
    ("static", "192.0.2.1"), ("static", "192.0.2.2"), ("rotating_residential", "192.0.2.1"),
])
def test_require_verified_datacenter_egress(monkeypatch, kind, ip):
    proxy = {"server": "http://192.0.2.1:1000"}
    monkeypatch.setattr(cli, "resolve_datacenter_proxy", lambda route: (proxy, {"proxy_kind": kind}))
    launch = MagicMock()
    monkeypatch.setitem(sys.modules, "camoucat.sync_api", SimpleNamespace(Camoucat=launch))
    browser = launch.return_value.__enter__.return_value
    page = browser.new_page.return_value
    page.locator.return_value.inner_text.return_value = json.dumps({"ip": ip})
    if kind == "static" and ip == "192.0.2.1":
        with cli.verified_page("test") as actual:
            assert page is actual
        assert launch.call_args.kwargs["humanize"] and launch.call_args.kwargs["proxy"] == proxy
        assert browser.new_page.call_args.kwargs["timezone_id"] == "America/Detroit"
    else:
        with pytest.raises((ValueError, RuntimeError)):
            with cli.verified_page("test"):
                pytest.fail("Should never yield an unverified page")
    if kind == "static":
        page.goto.assert_called_once()
        assert "ipify.org" in page.goto.call_args.args[0]
    else:
        launch.assert_not_called()


def test_toast_registry_check_persists_and_replays(tmp_path, monkeypatch, capsys):
    import toast_pickup_lookahead as toast

    page = MagicMock()
    monkeypatch.setattr(cli, "verified_page", lambda route: nullcontext(page))
    url = "https://order.toasttab.com/online/store"
    guid = "12345678-1234-1234-1234-123456789abc"
    evidence = {
        "store_id": toast.store_id_from_url(url), "resolved_url": "https://store.example/order/store",
        "restaurant_guid": guid, "timezone": "America/Detroit", "behavior": "TAKE_OUT",
        "daily_schedules": [{"date": str(DAY), "override_description": None, "service_periods": [
            {"start_time": "11:00", "end_time": "17:00"}]}], "future_schedule_dates": [
            {"date": DAY.isoformat(), "times": ["2035-12-25T17:00:00Z"]}],
    }
    monkeypatch.setattr(toast, "capture", lambda *args: evidence)
    out = tmp_path / "check"
    cli.main(["check", "toast", DAY.isoformat(), url, "--route", "test", "--out", str(out),
              "--toast-guid", guid, "--toast-host", "store.example"])
    assert json.loads(capsys.readouterr().out)["result"]["starts"] == ["12:00"]
    path = out / "receipt.json"
    receipt = json.loads(path.read_text())
    assert receipt["toast_guid"] == guid
    assert cli.interpret(receipt)["signal"] == "offered"
    with pytest.raises(ValueError, match="conflicts"):
        cli.interpret(receipt, toast_guid="2" + guid[1:])
    with pytest.raises(ValueError, match="conflicts"):
        cli.interpret(receipt, toast_host="other.example")
    del receipt["toast_host"]
    assert cli.interpret(receipt)["signal"] == "unknown"
    del receipt["toast_guid"]
    assert cli.interpret(receipt)["signal"] == "unknown"
    path.write_text(json.dumps(receipt))
    cli.main(["replay", str(path), "--toast-guid", guid, "--toast-host", "store.example"])
    assert json.loads(capsys.readouterr().out)["result"]["signal"] == "offered"
    assert json.loads(path.read_text()) == receipt


def test_reject_wrong_provider_or_malformed_guid_before_navigation(tmp_path, monkeypatch):
    nav = MagicMock()
    monkeypatch.setattr(cli, "verified_page", nav)
    for provider, url, guid in [
        ("toast", "https://order.toasttab.com/online/cafe", "abc"),
        ("doordash", URL, "12345678-1234-1234-1234-123456789abc"),
    ]:
        with pytest.raises(ValueError):
            cli.check(provider, DAY, url, route="test", output=tmp_path / "out", toast_guid=guid)
    nav.assert_not_called()


@pytest.mark.parametrize("provider, url, kwargs", [
    ("toast", "https://order.toasttab.com/online/test", {"mode": "delivery"}),
    ("doordash", URL, {"toast_host": "store.example"}),
    ("doordash", URL, {"comparison_days": (DAY,)}),
    ("doordash", URL, {"comparison_days": (date(2000, 1, 1),)}),
    ("doordash", URL, {"retry_from": ["unexpected"]}),
    ("doordash", URL, {"mode": "delivery", "compare_layout": True}),
    ("grubhub", "https://www.grubhub.com/restaurant/test/1234", {"compare_layout": True}),
    ("toast", "https://order.toasttab.com/online/test",
     {"toast_guid": "12345678-1234-1234-1234-123456789abc", "toast_host": "https://store.example"}),
])
def test_invalid_diagnostics_do_not_navigate(provider, url, kwargs, tmp_path, monkeypatch):
    nav = MagicMock()
    monkeypatch.setattr(cli, "verified_page", nav)
    with pytest.raises(ValueError):
        cli.check(provider, DAY, url, route="test", output=tmp_path / "out", **kwargs)
    nav.assert_not_called()


def test_delivery_comparisons_survive_replay_and_cannot_become_pickup(monkeypatch, tmp_path, capsys):
    import doordash_pickup_lookahead as dd

    page = MagicMock()
    monkeypatch.setattr(cli, "verified_page", lambda route: nullcontext(page))
    evidence = {
        "mode": "delivery", "day": str(DAY), "comparison_days": ["2035-12-24", "2035-12-28"],
        "store_url": URL, "storefront": {"store_id": "123", "mode": "delivery", "ready": True,
                                        "offers_delivery": True, "offers_pickup": False},
        "schedule_url": dd._calendar_url("123", "delivery"), "delivery_selected": True, "status": 200,
        "available_days": [
            {"day_timestamp": {"year": 2035, "month": 12, "day": n}, "is_disabled": n == 28,
             "time_windows": [] if n == 28 else [
                 {"range_min": f"2035-12-{n}T17:00:00Z", "range_max": f"2035-12-{n}T17:15:00Z",
                  "display_string": "12:00 PM-12:15 PM"}]} for n in (24, 25, 28)],
    }
    capture = MagicMock(return_value=evidence)
    monkeypatch.setattr(dd, "capture", capture)
    cli.main(["check", "doordash", str(DAY), URL, "--mode", "delivery", "--route", "test",
              "--compare-day", "2035-12-24", "--compare-day", "2035-12-28", "--out", str(tmp_path / "d")])
    capture.assert_called_once_with(page, URL, "123", DAY, mode="delivery",
                                    comparison_days=(date(2035, 12, 24), date(2035, 12, 28)))
    result = json.loads(capsys.readouterr().out)
    assert result["mode"] == "delivery" and result["result"]["advisory"]
    assert result["result"]["first_start"] == "12:00"
    assert result["comparisons"]["2035-12-24"]["starts"] == ["12:00"]
    assert result["comparisons"]["2035-12-28"]["signal"] == "disabled"
    path = tmp_path / "d" / "receipt.json"
    receipt = json.loads(path.read_text())
    receipt["comparisons"]["2035-12-28"]["signal"] = "offered"
    path.write_text(json.dumps(receipt))
    cli.main(["replay", str(path)])
    assert json.loads(capsys.readouterr().out) == result
    with pytest.raises(ValueError, match="modes disagree"):
        cli.interpret({**receipt, "mode": "pickup"})


@pytest.mark.parametrize("error,expected_visits", [
    ("pickup_ui_unavailable", 2), ("challenge", 1), ("ordering_unavailable", 1),
    ("storefront_not_ready", 1), ("store_mismatch", 1),
])
def test_profile_comparison_is_conditional_and_isolated(monkeypatch, tmp_path, error, expected_visits):
    events = []

    @contextmanager
    def visit(route, *, viewport):
        events.append((route, viewport))
        yield MagicMock()
        events.append("closed")

    monkeypatch.setattr(cli, "verified_page", visit)
    evidence = {"day": str(DAY), "mode": "pickup", "error": error, "store_url": URL,
                "storefront": {"store_id": "123", "ready": True, "name": "Cafe", "status": []}}
    monkeypatch.setattr(cli.adapter("doordash"), "capture",
                        MagicMock(side_effect=[evidence, {**evidence, "error": "ordering_unavailable"}]))
    out = tmp_path / "results"
    receipt = cli.check("doordash", DAY, URL, route="test", output=out, compare_layout=True)
    assert receipt["result"]["reason"] == error
    assert ("narrow" in receipt) == (expected_visits == 2)
    assert events == [("test", (1280, 800)), "closed", ("test", (415, 835)), "closed"][:2 * expected_visits]
    assert (out / "narrow" / "receipt.json").exists() == (expected_visits == 2)
    assert "narrow" not in json.loads((out / "receipt.json").read_text())


def test_toast_service_guard_checks_all_supplied_history(tmp_path):
    guid = "12345678-1234-1234-1234-123456789abc"
    url = "https://order.toasttab.com/online/cafe"
    store = "order.toasttab.com/cafe"
    history = {"provider": "toast", "mode": "pickup", "store_id": store, "url": url, "guid": guid,
               "observed_at": "2035-12-24T08:00:00-05:00", "days": {str(DAY): {}},
               "evidence": {
                   "store_id": store, "restaurant_guid": guid, "timezone": "America/Detroit",
                   "behavior": "TAKE_OUT", "resolved_url": url, "future_schedule_dates": [],
                   "daily_schedules": [{"date": f"2035-12-{d}", "override_description": None,
                                        "service_periods": [{"start_time": "12:00", "end_time": "19:00"}]}
                                       for d in (24, 25)]}}
    early = tmp_path / "early.json.gz"
    early.write_bytes(gzip.compress(json.dumps(history).encode()))
    later = tmp_path / "later.json"
    later.write_text(json.dumps({**history, "observed_at": "2035-12-24T13:00:00-05:00"}))

    def guard(paths, hour, sid=store):
        cli._check_service_retry(paths, sid, DAY, datetime(2035, 12, 24, hour, tzinfo=cli.LOCAL),
                                 {"expected_guid": guid})

    guard([early], 17)
    with pytest.raises(ValueError, match="eligible"):
        guard([early, later], 17)
    with pytest.raises(ValueError, match="eligible"):
        guard([early], 11)
    with pytest.raises(ValueError, match="branch"):
        guard([early], 17, "order.toasttab.com/other")
