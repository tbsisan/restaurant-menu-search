"""Supervisor accounting and passive watcher regressions. Browser tests use about:blank."""
import json
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
import requests

import menu_challenge_policy as policy
import menu_challenge_watch as watch
import menu_harvest_orchestrator_core as core
from menu_challenge_audit import reconcile
from test_menu_challenges import clock, context, rows
from test_menu_browser_interactions_rest import browser, install, page


@pytest.mark.parametrize('until', [8, 59.5, 60])
def test_final_sample_finds_clearance(clock, tmp_path, until):
    ctx = context(tmp_path)
    watcher = watch.Watch(ctx)
    watcher.check(lambda timeout: {"ready":True, "modal":clock.now < until})
    assert clock.now == (8 if until == 8 else 60)
    assert watch.latest(ctx)["event"] == "cleared"
    assert not clock.notify.called


@pytest.mark.parametrize('response', [requests.Timeout(), {}, {"status":502,"ready":True}])
def test_last_sample_cannot_prove_a_timeout_when_unreadable(tmp_path, clock, response):
    ctx = context(tmp_path)
    def read(timeout):
        if clock.now < 60:
            return {"spinner":True}
        if isinstance(response, Exception):
            raise response
        return response
    with pytest.raises(watch.AccessStop):
        watch.Watch(ctx).check(read)
    assert clock.now == 60
    assert watch.latest(ctx)["event"] == "inspection_inconclusive"
    state = core.default_state()
    policy.observe(state, {"access":ctx})
    assert policy.holds(state)["toast"]["phase"] == "manual"


def test_accounting_works_even_if_journal_is_missing(tmp_path, capsys):
    state = core.default_state()
    path = tmp_path / "state.json"
    ctx = context(tmp_path)
    job = dict(job_id="x", started_at=core.iso(), status="finished")
    policy.started(state, job, ctx)
    state["history"].append(job)
    core.write_state(path,state)
    assert watch.report(path) == 2
    text = capsys.readouterr().out
    assert "missing entire visit" in text and "toast one a normal | 0 0 0 0 0 0 0 1" in text
    (watch.directory(path)/"launches.jsonl").unlink()
    assert "missing entire visit" in reconcile(path)[-1][0]


def test_missing_duplicate_orphan_and_active(tmp_path):
    state = core.default_state()
    path = tmp_path / "state.json"
    for i in range(5):
        ctx = context(tmp_path)
        job = dict(job_id=str(i), started_at=core.iso(), status="finished")
        policy.started(state, job, ctx)
        if i==4:
            state["jobs"][str(i)] = job
            break
        state["history"].append(job)
        if i==1:
            continue
        watch.signal(ctx, "page_seen")
        policy.observe(state,job)
        if i==2:
            continue
        policy.finish(state, job, 3)
        if i==3:
            policy.finish(state, job, 3)
    watch.journal(context(tmp_path),"page_seen")
    core.write_state(path,state)
    expected, observed, active, errors = reconcile(path)
    assert len(expected)==5 and len(observed)==4 and active=={ctx["visit"]}
    assert len(errors)==4
    for phrase in ("missing entire visit","missing finish","duplicate finish","orphan journal visit"):
        assert sum(phrase in e for e in errors)==1


def test_observer_stops_foreground_and_keeps_one_alert(tmp_path,monkeypatch):
    monkeypatch.setattr(watch,"PAGE_CHALLENGE_POLL_S",.01)
    monkeypatch.setattr(watch,"PAGE_CHALLENGE_TIMEOUT_S",.045)
    notify=Mock()
    monkeypatch.setattr(watch,"notify",notify)
    ctx=context(tmp_path, headed=True)
    monitor=watch.Watch(ctx)
    samples=iter([{"ready":True}])
    read=lambda timeout: next(samples, {"modal":True})
    monitor.start(read)
    try:
        end=time.monotonic()+3
        while watch.latest(ctx).get("event")!="detected" and time.monotonic()<end and not monitor.stopped:
            time.sleep(.002)
        with pytest.raises(watch.AccessStop):
            monitor.check(read,force=True)
    finally:
        monitor.shutdown()
    assert watch.retained(ctx)
    assert [r["event"] for r in rows(ctx)].count("unresolved")==1
    notify.assert_called_once()


def test_background_observation_with_idle_browser(page,tmp_path,monkeypatch):
    client,tab=page
    ctx=context(tmp_path)
    monitor=watch.Watch(ctx)
    monkeypatch.setattr(watch,"notify",Mock())
    install(client,tab,"<body>Ordinary menu<div role='dialog' hidden>Verify you are human</div></body>", """
        window.timeline=[];
        const prompt=document.querySelector('[role=dialog]');
        setTimeout(()=>{prompt.hidden=false; window.timeline.push('shown')},2000);
        setTimeout(()=>{prompt.hidden=true; window.timeline.push('hidden')},8000);
    """)
    # This controlled tab has no remote URL. Only the fixture relaxes the
    # ready check, which otherwise requires a loaded https document.
    def read(timeout):
        snapshot=client.evaluate(tab,watch.PROBE,timeout=timeout)
        snapshot["ready"]=True
        return snapshot
    monitor.start(read)
    try:
        time.sleep(10)
    finally:
        monitor.shutdown()
    assert client.evaluate(tab,"window.timeline")==["shown","hidden"]
    events=rows(ctx)
    assert [r["event"] for r in events]==["page_seen","detected","cleared","observation_finished"]
    assert 4.5 <= events[2]["wait_s"] <= 7.5
    assert events[-1]["largest_gap_s"]<2
    assert not watch.notify.called


def test_uber_verification_page_and_copy(page):
    client,tab=page
    install(client,tab,"""<body>Uber<h1>One more step</h1>
        Please wait while we complete an automated security check.</body>""")
    assert watch.classify(client.evaluate(tab,watch.PROBE))=="verification_prompt"
    assert watch.classify({"verification":True, "ready":True})=="verification_page"
    assert watch.classify({"verification":False, "ready":True, "title":"Uber"}) is None


def test_catalog_receipt_before_finish(tmp_path):
    path=tmp_path/"state.json"
    state=core.default_state()
    ctx=context(tmp_path)
    receipt=tmp_path/"receipt.json"
    job=dict(job_id="catalog",started_at=core.iso(),profile_id="a",mode="pickup",
             target_key=ctx["target"],target_name="Cafe",done_file=str(receipt))
    state["jobs"]["catalog"]=job
    policy.started(state,job,ctx)
    watch.signal(ctx,"page_seen")
    receipt.write_text(json.dumps({"exit_code":0,"unproductive":False,"metrics":{
        "ordering_availability":{"status":"ordering_unavailable"}}}))
    core.reap_jobs(state,ema_alpha=.25,max_unproductive_attempts=1)
    core.write_state(path,state)
    assert rows(ctx)[-1]["outcome"]=="ordering_unavailable"
    assert not reconcile(path)[-1]
    # Preserve a mismatched historical record, and require a matching,
    # attributable correction rather than silently overlooking the mismatch.
    state["history"][0]["status"]="finished"
    core.write_state(path,state)
    assert "disagrees" in reconcile(path)[-1][0]
    watch.journal(ctx,"outcome_corrected",previous="ordering_unavailable",outcome="finished",
                  job_id="catalog",reason="fixture")
    assert not reconcile(path)[-1]
    watch.journal(ctx,"outcome_corrected",previous="other",outcome="finished",job_id="catalog",reason="fixture")
    assert "invalid" in reconcile(path)[-1][0]


def test_supervised_wait_releases_rest_session_between_samples(clock,tmp_path,monkeypatch):
    import camoufox_rest_client as rest
    monkeypatch.setattr(rest,"time",clock)
    with watch.launching(context(tmp_path)):
        client=rest.CamoufoxRestClient(watch.NORMAL,"a")
    client._watched_tab="tab"
    paths=[]
    def request(path,body,timeout):
        paths.append(path)
        if path.endswith("/evaluate"):
            return {"result":{"ready":True, "modal":2<=clock.now<8}}
        assert path=="/tabs/tab/wait" and 1<=body["timeout"]<=1000
        clock.sleep(body["timeout"]/1000)
        return {"ready":False}
    client._request=request
    client.wait("tab",10000)
    assert clock.now==10
    assert paths.count("/tabs/tab/wait")==4
    assert watch.latest(client.watch.context)["event"]=="cleared"
    assert not clock.notify.called
    client._request=Mock(return_value={"ready":True})
    client.watch.next_probe=11
    client.wait("tab",25000)
    client._request.assert_called_once_with("/tabs/tab/wait",{"timeout":1000},90)


def test_initial_interstitial_records_read_coverage_once(clock,tmp_path):
    ctx=context(tmp_path)
    monitor=watch.Watch(ctx)
    with pytest.raises(watch.AccessStop):
        monitor.start(lambda timeout:{"spinner":True})
    monitor.shutdown()
    summary,=[r for r in rows(ctx) if r["event"]=="observation_finished"]
    assert summary["reads"]==61 and summary["largest_gap_s"]==1
    assert watch.latest(ctx)["event"]=="unresolved"
