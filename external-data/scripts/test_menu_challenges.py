"""Offline scheduler and worker checks. Only the opt-in fixture uses a local about:blank tab."""
import datetime as dt
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

import camoufox_rest_client as rest
import menu_challenge_policy as policy
import menu_challenge_watch as watch
import menu_harvest_orchestrator_core as core
import orchestrate_menu_harvests as cli
from test_menu_harvest_dispatch import provider, setup
from test_menu_browser_interactions_rest import browser, page, install


def context(tmp_path, profile="a", route="one", *, headed=False):
    target = SimpleNamespace(name="Example", key="toast:123", provider=SimpleNamespace(name="toast"))
    return watch.visit_context(tmp_path/"state.json", target, "pickup", profile, route, headed=headed)


def rows(ctx):
    return [json.loads(line) for line in (Path(ctx["directory"])/"challenges.jsonl").read_text().splitlines()]


@pytest.fixture
def clock(monkeypatch):
    fake = SimpleNamespace(now=0)
    def sleep(seconds):
        fake.now += seconds
    fake.sleep = sleep
    fake.monotonic = lambda: fake.now
    fake.notify = Mock()
    monkeypatch.setattr(watch, "time", fake)
    monkeypatch.setattr(watch, "notify", fake.notify)
    return fake


@pytest.mark.parametrize("snapshot,expected", [
    ({"manual": True, "status": 403}, "verification_widget"),
    ({"title": "Just a moment...", "status": 403}, "challenge_page"),
    ({"spinner": True}, "challenge_page"), ({"modal": True}, "verification_prompt"),
    ({"status": 403}, "access_denied"), ({"status": 429, "modal": True}, "rate_limited"),
    ({"status": 502}, None), ({"title": "Restaurant closed"}, None)])
def test_signal(snapshot, expected):
    assert watch.classify(snapshot) == expected


def test_passive_timeout_and_headed_retention(tmp_path, clock, monkeypatch):
    ctx = context(tmp_path, headed=True)
    with watch.launching(ctx):
        client = rest.CamoufoxRestClient(watch.NORMAL, "a")
        assert client.server == watch.HEADED
        monkeypatch.setattr(requests, "delete", Mock(side_effect=AssertionError("held tab removed")))
        client._request = Mock(return_value={"result": {"modal": True, "title": "sensitive page text"}})
        with pytest.raises(watch.AccessStop):
            client._check_access("tab", force=True)
        assert clock.now == 60
        assert all(c.args[0] == "/tabs/tab/evaluate" for c in client._request.call_args_list)
        client.close_tab("tab")
        client.close_session()
        core.close_current_tab_only("a")
        # Another provider subprocess cannot restart this visit over the held tab.
        with pytest.raises(watch.AccessStop):
            rest.CamoufoxRestClient(watch.NORMAL, "a").open_tab("unused", 0, 0, "America/Detroit")
    assert watch.ENV not in os.environ
    assert [r["event"] for r in rows(ctx)] == ["detected", "unresolved"]
    assert "sensitive" not in str(rows(ctx))
    assert rows(ctx)[1]["wait_s"] == 60
    clock.notify.assert_called_once()


def test_auto_clear_ignores_blank_page_and_interrupted_navigation(tmp_path, clock, capsys):
    ctx = context(tmp_path)
    monitor = watch.Watch(ctx)
    read = Mock(side_effect=[{"spinner": True}, {"manual": True}, requests.Timeout(),
                             {"ready": False}, {"ready": True}])
    monitor.check(read)
    assert [r["event"] for r in rows(ctx)] == ["detected", "changed", "cleared"]
    assert clock.now == 4 and not clock.notify.called
    clean = context(tmp_path)
    watch.Watch(clean).check(lambda _: {"ready": True})
    watch.journal(clean, "visit_finished", outcome="finished")
    watch.report(tmp_path/"state.json")
    assert "toast one a normal | 2 1 1 0 0 0 0" in capsys.readouterr().out


@pytest.mark.parametrize("code,event", [(403, "access_denied"), (429, "rate_limited")])
def test_plain_refusal_separate_manual_review(tmp_path, clock, code, event):
    ctx = context(tmp_path)
    with pytest.raises(watch.AccessStop):
        watch.Watch(ctx).check(lambda _: {"status": code})
    state = core.default_state()
    policy.observe(state, {"access": ctx})
    assert clock.now == 0
    assert policy.holds(state)["toast"]["phase"] == "manual"
    assert policy.holds(state)["toast"]["reason"] == event


def test_unresolved_challenge_alert_matches_cooldown(tmp_path, clock):
    ctx = context(tmp_path)
    with pytest.raises(watch.AccessStop):
        watch.Watch(ctx).check(lambda _: {"spinner": True})
    assert clock.now == 60
    clock.notify.assert_called_once_with(
        ctx, "Challenge did not clear in 60s. Provider cooling down for 3 minutes.")


def test_concurrent_jobs_isolate_provider_and_route_aliases(tmp_path):
    contexts = [context(tmp_path), context(tmp_path, "b", "two")]
    state = core.default_state()
    for ctx in contexts:
        watch.signal(ctx, "unresolved")
        job = {"access": ctx}
        assert policy.observe(state, job)
        assert not policy.observe(state, job)
    hold = policy.holds(state)["toast"]
    assert hold["routes"] == ["one", "two"]
    assert hold["cycle"] == contexts[0]["visit"]
    until = dt.datetime.fromisoformat(hold["until"])
    assert until == dt.datetime.fromisoformat(watch.latest(contexts[0])["at"]) + dt.timedelta(minutes=3)
    routes = {"a": "one", "alias": "one", "b": "two", "c": "three"}
    def eligible(p, now):
        return policy.eligible(state, p, list(routes)+["unknown"], routes, now)
    assert "a" in eligible("grubhub", until - dt.timedelta(seconds=1))
    assert eligible("toast", until - dt.timedelta(milliseconds=1)) == []
    assert eligible("toast", until) == ["c"]
    state["jobs"]["old"] = {"provider": "toast"}
    assert eligible("toast", until) == []
    assert len([r for r in rows(ctx) if r["event"] == "provider_cooldown"]) == 1


def receipt(job, code):
    Path(job["done_file"]).write_text(json.dumps(dict(exit_code=code, unproductive=bool(code), metrics={})))


@pytest.mark.parametrize("result", ["cleared", "headed_page_clear", "unresolved", None])
def test_supervised_cycle_restarts_and_resume(setup, tmp_path, result, monkeypatch, clock):
    adapter = provider(tmp_path, "toast")
    original_launch = adapter.launch
    def launch(profile, target, mode, mean, state):
        assert watch.current(profile)["provider"] == "toast"
        return original_launch(profile, target, mode, mean, state)
    adapter.launch = launch
    def run():
        core.run_dispatch(setup, [adapter], namespaced=True)
        return core.read_state(setup.state)
    job, = run()["jobs"].values()
    assert not job["access"]["headed"]
    watch.signal(job["access"], "unresolved", wait_s=60)
    receipt(job, 78)
    state = run()
    assert not state["jobs"] and not state["blocked_work"] and not state["paused_profiles"]
    assert state["history"][0]["status"] == "challenge_timeout"
    hold = policy.holds(state)["toast"]
    assert hold["phase"] == "cooldown"
    now = dt.datetime.fromisoformat(hold["until"])
    monkeypatch.setattr(core, "utcnow", lambda: now)
    monkeypatch.setattr(policy, "ensure_headed", lambda: {"sessions": 0, "maxSessions": 2})
    state = run()
    trial, = state["jobs"].values()
    assert trial["access"]["headed"] and trial["proxy_route_id"] != job["proxy_route_id"]
    assert policy.holds(state)["toast"]["phase"] == "checking"
    assert not policy.eligible(state, "toast", ["a","b"], {}, now)
    if result:
        watch.signal(trial["access"], result)
    receipt(trial, 78 if result == "unresolved" else 1)
    # Keep the test's original target ineligible after reaping the trial.
    setup.same_restaurant_cooldown_hours = 24
    state = run()
    if result in ("cleared", "headed_page_clear"):
        assert not policy.holds(state)
        assert policy.eligible(state, "toast", ["a","b"], {}, now) == ["a","b"]
        again = context(tmp_path)
        watch.signal(again, "unresolved")
        policy.observe(state, {"access": again})
        assert policy.holds(state)["toast"]["phase"] == "cooldown"
        assert policy.holds(state)["toast"]["cycle"] == again["visit"]
    else:
        assert policy.holds(state)["toast"]["phase"] == "manual"
        with core.scheduler_lock(setup.state, True):
            assert core.resume_provider(setup.state, "toast") == 0
            assert policy.holds(core.read_state(setup.state))
        assert not policy.holds(run())


def test_resume_command_scoped_to_incident(tmp_path):
    folder = tmp_path/"shallow"
    path = folder/"state.json"
    state = core.default_state()
    ctx = context(folder)
    watch.signal(ctx, "access_denied")
    policy.observe(state, {"access":ctx})
    policy.request_resume(state, "toast")
    policy.holds(state)["toast"]["cycle"] = "another-incident"
    assert not policy.apply_resumes(state)
    core.write_state(path, state)
    args = cli.parser().parse_args(["--state", str(path), "--resume-provider", "toast"])
    assert cli.scheduler(args) == 0
    assert not policy.holds(core.read_state(path))
    assert rows(ctx)[-1]["reason"] == "operator"
    with pytest.raises(ValueError, match="not paused"):
        cli.scheduler(args)


def test_headed_service_must_really_be_headed(monkeypatch, tmp_path, clock):
    response = Mock()
    response.json.return_value = {"backend": "official-camoufox", "headless": True}
    monkeypatch.setattr(requests, "get", lambda *a, **kw: response)
    ctx = context(tmp_path)
    hold = {"context":ctx, "cycle":ctx["visit"], "routes":["one"]}
    assert not policy.headed_candidates(hold, ["b"], Mock())
    assert hold["phase"] == "manual"
    clock.notify.assert_called_once()


def test_probe_in_official_browser(page):
    client, tab = page
    for html, expected in [
        ("<body>Lunch Menu<div hidden id=px-captcha></div></body>", None),
        ("<body>Lunch Menu<div role=dialog>Verify you're human</div></body>", "verification_prompt"),
        ("<body>Checking your browser...</body>", "challenge_page"),
        ("<body>Menu<div id=px-captcha>Hold</div></body>", "verification_widget"),
        ("<body>403 Forbidden</body>", "access_denied")]:
        install(client, tab, html)
        assert watch.classify(client.evaluate(tab, watch.PROBE)) == expected


def test_report_does_not_confuse_other_route_or_profile_store_with_recovery(tmp_path, capsys):
    ctx = context(tmp_path)
    watch.signal(ctx, "detected")
    watch.signal(ctx, "unresolved")
    watch.signal(context(tmp_path, "b", "two", headed=True), "headed_page_clear")
    watch.signal(context(tmp_path, headed=True), "headed_page_clear")
    watch.signal(context(tmp_path, "alias"), "page_seen")
    watch.report(tmp_path/"state.json")
    output = capsys.readouterr().out
    assert "No later observation" in output and "Next observation" not in output
    watch.signal(context(tmp_path), "page_seen")
    watch.report(tmp_path/"state.json")
    assert "Next observation after timeout (+0.0 min) no challenge observed" in capsys.readouterr().out


def test_profile_probe_cannot_confirm_provider_access(tmp_path, clock):
    ctx = context(tmp_path, headed=True)
    with watch.launching(ctx):
        client = rest.CamoufoxRestClient(watch.NORMAL, "a", {
            "host":"proxy.test", "username":"test", "password":"never-log", "port":1234},
            direct_egress_resolver=lambda: "198.51.100.1")
        client.health = lambda: True
        client._request = Mock(side_effect=[
            {"tabId": "probe"}, {"result":"203.0.113.2"}, {},
            {"tabId": "real"}, {"result":"203.0.113.2"}, {}, {"result": {"ready": True}},
        ])
        client.open_tab(rest.EGRESS_URLS[0], 42, -83, "America/Detroit")
        assert not watch.latest(ctx)
        client.open_tab("https://store.test", 42, -83, "America/Detroit")
        client.watch.shutdown()
        calls = client._request.call_args_list
        assert calls[-3].args[1]["expression"] == "document.body.innerText.trim()"
        assert calls[-2].args[0] == "/tabs/real/navigate"
        assert calls[-1].args[1]["expression"] == watch.PROBE
        assert watch.latest(ctx)["event"] == "headed_page_clear"
        assert "never-log" not in str(rows(ctx))


def test_shallow_worker_preserves_terminal_signal_and_receipt(tmp_path, clock, monkeypatch):
    import shallow_harvest as sh
    from test_shallow_harvest import target
    ctx = context(tmp_path, headed=True)
    ctx["provider"] = "doordash"
    attempt = tmp_path/"doordash"/"dr-123"/"attempts"/"one"
    attempt.mkdir(parents=True)
    (attempt/"target.json").write_text(json.dumps(target()))
    def capture(*_):
        watch.Watch(ctx).check(lambda _: {"manual":True})
    monkeypatch.setattr(sh, "route_environment", lambda _: {})
    monkeypatch.setattr(sh, "profile_tabs", lambda _: [])
    monkeypatch.setattr(sh, "importlib", SimpleNamespace(import_module=lambda _:SimpleNamespace(capture=capture)))
    monkeypatch.setattr(requests, "delete", Mock(side_effect=AssertionError("unexpected cleanup")))
    with watch.launching(ctx):
        assert sh.run_worker(SimpleNamespace(attempt=attempt, profile_id="a")) == watch.EXIT_BLOCKED
    result = json.loads((attempt/"result.json").read_text())
    assert result["failure_kind"] == "challenge_timeout"
    assert result["metrics"]["failure_kind"] == "challenge_timeout"
    assert result["unproductive"] and not result["metrics"].get("cleanup_failed")
    clock.notify.assert_called_once()


def test_missing_alternate_never_reuses_original_route(tmp_path, clock):
    ctx = context(tmp_path)
    state = core.default_state()
    watch.signal(ctx, "unresolved")
    policy.observe(state, {"access":ctx})
    until = dt.datetime.fromisoformat(policy.holds(state)["toast"]["until"])
    policy.check_route_availability(state, ["toast"], ["alias"], {"alias":"one"}, until)
    assert policy.holds(state)["toast"]["phase"] == "manual"
    clock.notify.assert_called_once()


def test_desktop_notification_failure_is_logged(tmp_path, monkeypatch):
    ctx = context(tmp_path)
    monkeypatch.setattr(watch.subprocess, "run", Mock(side_effect=FileNotFoundError()))
    watch.notify(ctx, "message")
    assert rows(ctx)[-1]["event"] == "notification_failed"


def test_worker_records_actual_mode_and_fails_closed_if_review_service_changed(tmp_path, monkeypatch):
    ctx = context(tmp_path, headed=True)
    response = {"headless": True, "browserVersion": "fixture"}
    monkeypatch.setattr(rest, "official_health", lambda _: response)
    with watch.launching(ctx):
        client = rest.CamoufoxRestClient(watch.NORMAL, "a")
        assert not client.health()
        response["headless"] = False
        assert client.health()
        client.watch.check(lambda _: {"ready":True})
    assert watch.latest(ctx)["headless"] is False
    assert watch.latest(ctx)["browser_version"] == "fixture"
