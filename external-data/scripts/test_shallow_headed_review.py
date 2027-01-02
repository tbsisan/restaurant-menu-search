"""Attended batch recovery using fake local REST replies and a real scheduler ledger."""
from copy import deepcopy
import hashlib
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
import requests

from camoufox_rest_client import CamoufoxRestClient
import menu_challenge_watch as access
import menu_challenge_policy as policy
import menu_harvest_orchestrator_core as core
import shallow_headed_review as review
import supervise_shallow as pilot
from test_menu_challenges import clock, context, rows, browser, page, install

TAB = "a" * 32
URL = "https://www.doordash.com/store/example-pizza-detroit-123/456/"
TARGET = dict(provider="doordash", url="https://www.doordash.com/store/123/?pickup=true")


@pytest.fixture
def incident(tmp_path, clock, monkeypatch):
    path = tmp_path / "state.json"
    ctx = context(tmp_path, headed=True)
    ctx.update(provider="doordash", target="doordash:dr-123")
    state = core.default_state()
    held = policy.holds(state)
    held["grubhub"] = dict(phase="profiles", profiles=["region"], routes=["other"], context=ctx)
    held["doordash"] = dict(phase="cooldown", cycle="original", routes=["other"], context=ctx)
    job = dict(job_id="trial", target_key=ctx["target"], started_at=core.iso(), provider="doordash")
    policy.started(state, job, ctx)
    with access.launching(ctx):
        client = CamoufoxRestClient(access.HEADED, "a", direct_egress_resolver=lambda: "198.51.100.1")
        client.proxy = {"host": "proxy.test"}
        client.health = lambda: True
        client.evaluate = Mock(return_value="203.0.113.2")
        client._post = Mock(return_value={"tabId": TAB})
        client._request = Mock(return_value={"result": {"modal": True}})
        with pytest.raises(access.AccessStop):
            client.open_tab(TARGET["url"], 42, -83, "America/Detroit")
    assert clock.now == 60
    assert access.latest(ctx)["review_tab_sha256"] == hashlib.sha256(TAB.encode()).hexdigest()
    policy.observe(state, job)
    policy.finish(state, job, 60)
    state["history"].append(job)
    core.write_state(path, state)
    session = MagicMock()
    session.__enter__.return_value = session
    tabs = [dict(tabId=TAB, url=URL)]
    health = dict(backend="official-camoufox", headless=False)
    session.get.side_effect = lambda url, **kw: Mock(json=lambda: health if url.endswith("/health") else dict(tabs=tabs))
    result = dict(url=URL, page=dict(status=200, ready=True, denied=False),
                  store=dict(content=True, prompt=False, refused=False), menu=True, loaded=True, limit=False)
    session.post.return_value.json.return_value = dict(result=result)
    monkeypatch.setattr(review.observer, "local_session", lambda: session)
    monkeypatch.setattr(review, "time", clock)
    roster = {ctx["target"]: TARGET}
    return SimpleNamespace(**locals(), monitor=review.Reviews(path, roster))


def test_late_clear_keeps_timeout_retry_and_audit(incident):
    i = incident
    i.monitor.poll(i.state)
    assert i.monitor.delay(2) == 2
    i.clock.sleep(4)
    assert i.monitor.delay(2) == 1
    i.monitor.poll(i.state)
    assert i.session.post.call_count == 1 and not i.session.delete.called
    i.clock.sleep(1)
    state = i.monitor.poll(i.state)
    assert state["provider_challenges"] == {"grubhub": i.held["grubhub"]}
    assert state["history"] == i.state["history"]
    assert not pilot.reconcile(i.path)[3]
    state["shallow_retry_offsets"] = {}
    failed = dict(result="failed", failure="challenge_timeout", observation="unresolved")
    assert pilot.live_retries(state, {"trial": failed}) == {i.ctx["target"]: 1}
    assert access.latest(i.ctx)["event"] == "unresolved"
    assert rows(i.ctx)[-1]["reason"] == "headed_late_clear"
    assert TAB not in str(rows(i.ctx)) and URL not in str(rows(i.ctx))
    i.session.delete.assert_called_once()
    assert i.session.delete.call_args.args[0] == access.HEADED + "/tabs/" + TAB
    assert all(c.args[0].endswith("/evaluate") for c in i.session.post.call_args_list)


@pytest.mark.parametrize("failure", ["different_store", "challenge", "blank", "error", "no_menu", "wrong_host"])
def test_uncertain_read_resets_streak(incident, failure):
    i = incident
    i.monitor.poll(i.state)
    original = deepcopy(i.result)
    if failure == "different_store":
        i.result["url"] = URL.replace("-123/", "-789/")
    elif failure == "wrong_host":
        i.result["url"] = URL.replace(".com/", ".com.invalid/")
    elif failure == "challenge":
        i.result["page"].update(manual=True, status=403)
    elif failure == "blank":
        i.result["page"]["ready"] = False
    elif failure == "no_menu":
        i.result["menu"] = False
    else:
        i.session.post.side_effect = requests.Timeout()
    i.clock.sleep(5)
    i.monitor.poll(i.state)
    i.result.update(original)
    i.session.post.side_effect = None
    i.clock.sleep(5)
    assert "doordash" in policy.holds(i.monitor.poll(i.state))
    assert not i.session.delete.called
    i.clock.sleep(5)
    assert "doordash" not in policy.holds(i.monitor.poll(i.state))


@pytest.mark.parametrize("code", [401, 403, 429, "lost", "service"])
def test_explicit_block_or_lost_tab_stays_manual_even_after_restart(incident, code):
    i = incident
    i.monitor.poll(i.state)
    if code == "lost":
        i.tabs[0]["tabId"] = "b" * 32
    elif code == "service":
        i.health["headless"] = True
    else:
        i.result["page"]["status"] = code
    i.clock.sleep(5)
    state = i.monitor.poll(i.state)
    hold = policy.holds(state)["doordash"]
    assert hold["phase"] == "manual" and hold["reason"] != "unresolved"
    assert not review.eligible(core.read_state(i.path), "doordash", i.path)
    assert not i.session.delete.called
    if code in ("lost", "service"):
        assert i.session.post.call_count == 1


def test_operator_release_wins_even_during_second_read(incident):
    i = incident
    i.monitor.poll(i.state)
    i.clock.sleep(5)
    policy.request_resume(i.state, "doordash")
    assert "doordash" not in policy.holds(i.monitor.poll(i.state))
    assert rows(i.ctx)[-1]["reason"] == "operator"
    assert not i.session.delete.called


def test_stale_cycle_cannot_release_a_new_hold(incident):
    i = incident
    i.monitor.poll(i.state)
    current = core.read_state(i.path)
    policy.holds(current)["doordash"]["cycle"] = "other"
    core.write_state(i.path, current)
    i.clock.sleep(5)
    assert "doordash" in policy.holds(i.monitor.poll(i.state))
    assert not i.session.delete.called


def test_never_watch_unattended_unverified_or_inflight_visits(incident):
    i = incident
    i.monitor.poll(dict(i.state, unattended_until=123))
    i.monitor.poll(dict(i.state, history=[], jobs={"trial": i.job}))
    i.job["access_event"].pop("review_tab_sha256")
    i.monitor.poll(i.state)
    assert not i.session.get.called


def test_review_probe_in_local_browser(page):
    client, tab = page
    install(client, tab, "<body>Example restaurant. This store is currently closed. Browse menu</body>")
    sample = client.evaluate(tab, review.PROBE)
    assert sample["loaded"] and sample["store"]["content"] and sample["menu"]
    assert not sample["page"]["ready"]  # about:blank can never authorize a resume
    install(client, tab, '<body><h1>Verify you are human</h1><p>Pizza $4</p></body>')
    assert client.evaluate(tab, review.PROBE)["page"]["modal"]
