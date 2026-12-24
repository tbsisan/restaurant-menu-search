"""Runner, replay and route safeguards. All tests are offline."""
from contextlib import nullcontext
from datetime import date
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
