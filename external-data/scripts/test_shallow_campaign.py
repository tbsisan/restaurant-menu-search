"""Full supervisor and SQLite tests using a local stand-in for the browser worker."""
import hashlib
import json
from contextlib import closing
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import menu_challenge_watch as access
import menu_harvest_orchestrator_core as core
import shallow_catalog as catalog
import shallow_harvest as harvest
import supervise_shallow as pilot
import supervise_shallow_campaign as runner
from shallow_batches import Campaign, preview
from test_shallow_harvest import target

EMPTY = set(), set()


def listing(i, pr="doordash"):
    url = {"doordash": f"https://www.doordash.com/store/cafe-{i}/?pickup=true",
           "ubereats": f"https://www.ubereats.com/store/cafe-{i}/00000000-0000-4000-8000-{i:012d}",
           "grubhub": f"https://www.grubhub.com/restaurant/cafe/{i}",
           "toast": f"https://toast.app/r/cafe-{i}/order",
           "clover": f"https://www.clover.com/online-ordering/cafe-{i}"}[pr]
    return dict(target(), canonical_id=f"dr-{i}", store_id=str(i), url=url, provider=pr,
                listing_key=catalog.listing_key(pr, url))


def write_plan(path, *groups):
    path.mkdir(exist_ok=True)
    phases = {}
    count = 0
    for name, ts in zip(["breadth", "branches", "depth-1", "depth-2"], groups):
        if ts:
            text = "".join(json.dumps(t) + "\n" for t in ts)
            (path / (name + ".jsonl")).write_text(text)
            phases[name] = dict(sha256=hashlib.sha256(text.encode()).hexdigest(), jobs=len(ts))
            count += len(ts)
    (path / "summary.json").write_text(json.dumps(dict(phases=phases, scheduled_listings=count,
                                                       reused_locations=0)))
    return path


def test_preview_coverage_and_weighted_fallback(tmp_path):
    a, b, c, d = [listing(i) for i in range(4)]
    alt, two, later = listing(0, "grubhub"), listing(1, "toast"), listing(0, "toast")
    plan = Campaign(write_plan(tmp_path, [a, b, c], [d], [alt, two], [later]), EMPTY)
    proj = preview(plan, set(), set(), "depth", 2)
    assert proj["phase_visits"] == {"breadth": 3, "branches": 1, "depth": 3}
    assert len(proj["batches"]) == 5
    assert plan.select({a["listing_key"]}, set(), set(), "breadth", 2).targets == [alt, b]
    assert plan.select(set(), set(), {"doordash"}, "branches", 2).targets == [alt, two]
    assert plan.select(set(), {"dr-0"}, set(), "breadth", 2).targets == [b, c]
    assert plan.select(set(), set(), set(), "breadth", 3, {"doordash": 20}).targets == [later, two, c]
    with pytest.raises(ValueError):
        plan.select(set(), set(), set(), "depth", 501)


def test_marketplace_speed_changes_only_future_groups(tmp_path):
    a, alt = listing(1), listing(1, "grubhub")
    plan = Campaign(write_plan(tmp_path, [a], [], [alt]), EMPTY)
    assert plan.select(set(), set(), set(), "breadth", 2, {"doordash": 20}).targets == [a]
    assert plan.select(set(), set(), set(), "breadth", 2, {"doordash": 120}).targets == [alt]
    assert plan.select({alt["listing_key"]}, {"dr-1"}, set(), "depth", 2).targets == [a]


def test_input_checks_before_launch(tmp_path):
    t = listing(1)
    for sealed in [({"dr-1"}, set()), (set(), {t["listing_key"]})]:
        with pytest.raises(ValueError, match="sealed"):
            Campaign(write_plan(tmp_path, [t]), sealed)
    with pytest.raises(ValueError, match="Duplicate"):
        Campaign(write_plan(tmp_path, [t], [], [dict(t, canonical_id="alias")]), EMPTY)
    write_plan(tmp_path, [t])
    (tmp_path / "breadth.jsonl").write_text(json.dumps(listing(4)))
    with pytest.raises(ValueError, match="Changed"):
        Campaign(tmp_path, EMPTY)


class Workers:
    def __init__(self, root):
        self.root = root
        self.plan = root / "plan"
        self.db = root / "catalog.sqlite"
        self.calls = []
        self.lookahead = []
        self.outcomes = {}
        self.after = lambda *args: None
        catalog.connect(self.db, create=True).close()

    def run(self, *options):
        return runner.main(["--db", str(self.db), "--plan", str(self.plan),
                            "--root", str(self.root), "--run", *options])

    def visits(self):
        with closing(catalog.connect(self.db)) as db:
            return [tuple(r) for r in db.execute("SELECT canonical_id,provider,status FROM visits ORDER BY id")]

    def dispatch(self, root, remaining, cap, *, lookahead=False, retry_keys=frozenset()):
        self.lookahead.append(lookahead)
        path = runner.state_path(root)
        state = core.read_state(path)
        hold = state.get("provider_challenges", {})
        t = next(r for r in remaining if r["provider"] not in hold)
        pr, cid = t["provider"], t["canonical_id"]
        if any(j["target_key"] == pr + ":" + cid for j in state["history"]):
            assert pr + ":" + cid in retry_keys
        self.calls.append((pr, cid))
        status = self.outcomes.get((pr, cid), "complete")
        job_id = f"id-{len(self.calls)}"
        attempt = path.parent / pr / cid / "attempts" / job_id
        attempt.mkdir(parents=True)
        key = pr + ":" + cid
        ctx = access.visit_context(path, SimpleNamespace(provider=SimpleNamespace(name=pr),
                    key=key, name=t["name"]), "pickup", "profile", "route")
        job = dict(job_id=job_id, started_at=core.iso(), target_key=key, target_name=t["name"], pid=99999,
                   status="running", mode="pickup", profile_id="profile", provider=pr,
                   done_file=str(attempt / "result.json"))
        pilot.policy.started(state, job, ctx)
        state["jobs"][job_id] = job
        if status != "no_egress":
            access.journal(ctx, "egress_verified", verified=True)
        event = status if status in access.TERMINAL else "page_seen"
        access.signal(ctx, event)
        good = status in ("complete", "catalog_only")
        if good:
            pilot.atomic_json(attempt / "raw.json", {"fixture": True})
            doc = dict(inventory_complete=True, items=[{"name": "Pizza", "price_text": "$6", "item_id": "1"}],
                       restaurant={"name": "Cafe"}, raw_path="raw.json")
            if status == "catalog_only":
                doc.update(scope=status, ordering_notice="Not accepting orders")
            harvest.publish(attempt, t, doc, 12, core.iso())
        receipt = core.browser_worker_receipt(0 if good else 1, {}, not good)
        receipt.update(duration_seconds=12, target=t, failure_kind=None if good else status,
                       status=status if good else "failed")
        pilot.atomic_json(attempt / "result.json", receipt)
        core.write_state(path, state)
        self.after(root, state)
        return 0


@pytest.fixture
def workers(tmp_path, monkeypatch):
    worker = Workers(tmp_path)
    monkeypatch.setattr(catalog, "blind_set", lambda: EMPTY)
    monkeypatch.setattr(pilot, "dispatch_one", worker.dispatch)
    monkeypatch.setattr(pilot, "time", SimpleNamespace(monotonic=time.monotonic, time=time.time,
                                                        sleep=lambda _: None))
    monkeypatch.setattr(pilot, "notify", Mock())
    monkeypatch.setattr(pilot.observer, "observe_resources", lambda root, stop: stop.wait(10))
    monkeypatch.setattr(pilot.observer, "inspect", lambda *args: None)
    monkeypatch.setattr(pilot.observer, "memory_mb", lambda: 8000)
    monkeypatch.setattr(pilot, "shutil", SimpleNamespace(disk_usage=lambda _: SimpleNamespace(free=2**34)))
    return worker


def test_supervision_and_fallback_do_not_repeat_at_depth(workers):
    w = workers
    write_plan(w.plan, [listing(1, "toast"), listing(2, "clover")], [listing(3)],
               [listing(1), listing(2)], [listing(1, "grubhub")])
    w.outcomes.update({("toast", "dr-1"): "unavailable", ("clover", "dr-2"): "catalog_only",
                       ("doordash", "dr-1"): "missing"})
    assert w.run("--max-batches", "1") == 0
    assert len(w.visits()) == 2
    assert w.run("--through", "breadth") == 0
    assert w.calls == [("toast", "dr-1"), ("clover", "dr-2"), ("doordash", "dr-1"), ("grubhub", "dr-1")]
    assert w.run() == 0 and w.calls[-1] == ("doordash", "dr-3")
    assert w.run("--through", "depth") == 0 and w.calls[-1] == ("doordash", "dr-2")
    assert w.run("--through", "depth") == 0
    assert len(set(w.calls)) == len(w.visits()) == len(w.calls) == 6
    assert [status for _, _, status in w.visits()] == ["failed", "catalog_only", "failed"] + ["complete"]*3


def test_restart_after_worker_receipt_and_after_sqlite_commit(workers, monkeypatch):
    w = workers
    write_plan(w.plan, [listing(1), listing(2)])
    w.after = Mock(side_effect=InterruptedError)
    with pytest.raises(InterruptedError):
        w.run()
    assert len(w.calls) == 1 and not w.visits()
    w.after = Mock()
    save = runner.atomic_json

    def break_save(path, cp):
        if path.name == "campaign.json" and cp["batches"]:
            raise InterruptedError()
        save(path, cp)

    monkeypatch.setattr(runner, "atomic_json", break_save)
    with pytest.raises(InterruptedError):
        w.run()
    assert len(w.visits()) == 2
    monkeypatch.setattr(runner, "atomic_json", save)
    assert w.run() == 0
    assert len(w.calls) == len(w.visits()) == 2
    assert len(runner.read(w.root / "campaign.json")["batches"]) == 1


def test_stop_drain_and_resume_preserves_profiles(workers):
    w = workers
    write_plan(w.plan, [listing(1), listing(2)])

    def stop(root, state):
        state["paused_profiles"] = {"bad": {"reason": "failed verification"}}
        core.write_state(runner.state_path(root), state)
        (w.root / "STOP").touch()

    w.after = stop
    assert w.run() == 2
    assert len(w.visits()) == 1
    assert w.run() == 2 and len(w.calls) == 1
    (w.root / "STOP").unlink()
    w.after = Mock()
    assert w.run() == 0
    assert len(w.calls) == 2
    assert "bad" in core.read_state(runner.state_path(runner.directory(w.root, 2)))["paused_profiles"]


def test_manual_hold_continues_healthy_work_and_requires_explicit_resume(workers):
    w = workers
    write_plan(w.plan, [listing(1), listing(2)], [listing(3, "grubhub")])
    w.outcomes["doordash", "dr-1"] = "access_denied"
    assert w.run() == 2
    assert w.calls == [("doordash", "dr-1"), ("grubhub", "dr-3")]
    assert w.run() == 2
    assert runner.main(["--root", str(w.root), "--resume-provider", "doordash"]) == 0
    assert len(w.calls) == 2
    assert w.run() == 0
    assert w.calls[-1] == ("doordash", "dr-2")
    for n in [1, 2, 3]:
        assert not pilot.reconcile(runner.state_path(runner.directory(w.root, n)))[3]


def test_no_launch_after_failed_accounting_or_changed_manifest(workers):
    w = workers
    write_plan(w.plan, [listing(1), listing(2)])
    w.outcomes["doordash", "dr-1"] = "no_egress"
    with pytest.raises(ValueError, match="audit"):
        w.run()
    assert len(w.calls) == 1 and not w.visits()
    (runner.directory(w.root, 1) / "pickup.jsonl").write_text(json.dumps(listing(42)))
    with pytest.raises(ValueError, match="changed batch"):
        w.run()
    assert len(w.calls) == 1


def test_resource_limits_never_start_a_worker(workers, monkeypatch):
    w = workers
    write_plan(w.plan, [listing(1)])
    monkeypatch.setattr(pilot.observer, "memory_mb", lambda: 900)
    monkeypatch.setattr(pilot.time, "monotonic", Mock(side_effect=[0, 1, 2, 999]))
    assert w.run() == 2
    assert not w.calls
    assert any("Low memory" in args[1] for args, _ in pilot.notify.call_args_list)


def test_projection_does_not_touch_catalog_or_create_a_run(workers, capsys):
    w = workers
    write_plan(w.plan, [listing(1)], [listing(2)], [listing(1, "toast")])
    out = w.root / "absent"
    args = ["--plan", str(w.plan), "--db", str(w.db), "--root", str(out)]
    before = w.db.read_bytes()
    assert runner.entry(args) == 0
    assert json.loads(capsys.readouterr().out)["phase_visits"] == {"breadth": 1, "branches": 1}
    assert runner.entry([*args, "--lookahead"]) == 0
    assert json.loads(capsys.readouterr().out)["lookahead_eligible"] == {
        "doordash": 2, "toast": 0, "ubereats": 0, "grubhub": 0}
    assert w.db.read_bytes() == before and not out.exists() and not w.calls
    with core.scheduler_lock(w.db.with_suffix(".campaign"), True):
        assert runner.entry([*args, "--run"]) == 2
    assert not w.calls


def test_batch_age_rollover_only_consumes_audited_listings(workers, monkeypatch):
    w = workers
    write_plan(w.plan, [listing(1), listing(2)])

    def age(root, state):
        monkeypatch.setattr(pilot, "MAX_AGE", -1 if len(w.calls) == 1 else 3600)

    w.after = age
    assert w.run("--max-batches", "1") == 0
    assert w.visits() == [("dr-1", "doordash", "complete")]
    cp = runner.read(w.root / "campaign.json")
    assert cp["batches"][0]["deferred"] == "Batch time limit"
    monkeypatch.setattr(pilot, "MAX_AGE", 3600)
    assert w.run() == 0 and w.calls == [("doordash", "dr-1"), ("doordash", "dr-2")]


def test_unattended_deadline_survives_restart_and_does_not_consume_pending_work(workers, monkeypatch):
    w = workers
    write_plan(w.plan, [listing(1), listing(2), listing(3)])
    args = ("--unattended-minutes", "85", "--last-batch", "1", "--batch-size", "2")
    now = SimpleNamespace(value=500)
    timer = SimpleNamespace(time=lambda: now.value)
    monkeypatch.setattr(runner, "time", timer)
    monkeypatch.setattr(pilot.time, "time", timer.time)
    w.after = Mock(side_effect=InterruptedError())
    with pytest.raises(InterruptedError):
        w.run(*args)
    cp = runner.read(w.root / "campaign.json")
    assert cp["active"]["unattended_until"] == 500 + 85 * 60
    now.value = cp["active"]["unattended_until"]
    with pytest.raises(ValueError, match="extend"):
        w.run("--last-batch", "1", "--unattended-minutes", "86")
    w.after = Mock()
    assert w.run(*args) == 0
    assert w.visits() == [("dr-1", "doordash", "complete")]
    finished = runner.read(w.root / "campaign.json")["batches"][0]
    assert finished["deferred"] == "Unattended time limit" and finished["planned"] == 2
    assert finished["unattended_until"] == now.value
    assert w.run(*args) == 0 and len(w.calls) == 1
    assert w.run() == 0 and len(w.calls) == 3
    assert "unattended_until" not in runner.read(runner.state_path(runner.directory(w.root, 2)))


def test_unattended_skips_a_pending_headed_review_and_keeps_other_work(workers):
    w = workers
    write_plan(w.plan, [listing(1), listing(2), listing(3, "grubhub")])
    w.outcomes["doordash", "dr-1"] = "unresolved"
    assert w.run("--last-batch", "1", "--batch-size", "1") == 0
    with pytest.raises(ValueError, match="last-batch"):
        w.run("--unattended-minutes", "85", "--last-batch", "3")
    assert w.run("--unattended-minutes", "85", "--last-batch", "2") == 0
    assert w.calls == [("doordash", "dr-1"), ("grubhub", "dr-3")]
    state = runner.read(runner.state_path(runner.directory(w.root, 2)))
    assert state["provider_challenges"]["doordash"]["phase"] == "cooldown"
    assert pilot.ready_providers(state, {"doordash", "grubhub"}, core.utcnow()) == {"grubhub"}


def test_profile_holds_allow_normal_work_and_survive_batch_boundary(workers):
    w = workers
    write_plan(w.plan, [listing(1), listing(2, "grubhub")], [listing(3, "clover")])
    w.outcomes["doordash", "dr-1"] = "unresolved"
    assert w.run("--last-batch", "1", "--unattended-minutes", "85") == 0
    assert len(w.calls) == 2
    assert w.run() == 0
    state = runner.read(runner.state_path(runner.directory(w.root, 2)))
    assert state["provider_challenges"]["doordash"]["phase"] == "profiles"
    assert pilot.ready_providers(state, {"doordash"}, core.utcnow()) == {"doordash"}
    assert runner.main(["--root", str(w.root), "--resume-provider", "doordash"]) == 0
    assert not pilot.refresh(runner.state_path(runner.directory(w.root, 2)))["provider_challenges"]


def test_cooldown_state_follows_provider_into_next_batch(workers):
    w = workers
    write_plan(w.plan, [listing(1)], [listing(2, "clover")])
    w.outcomes["doordash", "dr-1"] = "unresolved"
    assert w.run() == 0
    states = [core.read_state(runner.state_path(runner.directory(w.root, n))) for n in (1, 2)]
    assert states[0]["provider_challenges"] == states[1]["provider_challenges"]
    hold = states[1]["provider_challenges"]["doordash"]
    assert hold["phase"] == "cooldown" and hold["routes"] == ["route"]
    assert len(states[1]["history"]) == 1
    assert states[1]["history"][0]["provider"] == "clover"


def test_rolled_back_db_cannot_revisit_prior_listings(workers):
    w = workers
    write_plan(w.plan, [listing(1), listing(2)])
    snapshot = w.db.read_bytes()
    assert w.run("--batch-size", "1", "--max-batches", "1") == 0
    w.db.write_bytes(snapshot)
    with pytest.raises(ValueError, match="Catalog history"):
        w.run()
    assert len(w.calls) == 1


def test_batch_import_is_atomic_and_can_resume_after_evidence_repair(workers):
    w = workers
    write_plan(w.plan, [listing(1), listing(2)])
    bad = w.root / "batch-0001/shallow/doordash/dr-2/attempts/id-2/raw.json"

    def corrupt(root, state):
        if len(w.calls) == 2:
            bad.write_text("changed")

    w.after = corrupt
    with pytest.raises(ValueError, match="Unvalidated"):
        w.run()
    assert not w.visits()
    pilot.atomic_json(bad, {"fixture": True})
    assert w.run() == 0
    assert len(w.calls) == len(w.visits()) == 2


def test_failed_reassignment_promotes_remaining_provider(tmp_path):
    a, b = listing(1), listing(2)
    alt = listing(2, "toast")
    plan = Campaign(write_plan(tmp_path, [a, b], [], [alt]), EMPTY)
    first = plan.select(set(), set(), {"doordash"}, "breadth", 1)
    assert first.targets == [alt] and first.reassigned == 1 and first.fallbacks == 0
    second = plan.select({alt["listing_key"]}, set(), set(), "breadth", 1)
    assert second.targets == [b] and second.fallbacks == 1 and second.reassigned == 0


def test_resource_record_includes_disk_and_subsecond_memory_minimum(tmp_path, monkeypatch):
    obs = pilot.observer
    stop = Mock()
    stop.is_set.side_effect = [False, True]
    stop.wait.side_effect = [False, False, True]
    monkeypatch.setattr(obs, "memory_mb", Mock(side_effect=[5000, 1400, 4600]))
    monkeypatch.setattr(obs, "cpu_ticks", Mock(side_effect=[(10, 5), (20, 6), (30, 11)]))
    monkeypatch.setattr(obs, "shutil", SimpleNamespace(disk_usage=lambda _: SimpleNamespace(free=5 * 2**30)))
    monkeypatch.setattr(obs, "pool", lambda *_: {"sessions": 1, "tabs": 2})
    obs.observe_resources(tmp_path, stop)
    health = runner.read(tmp_path / "health.json")
    assert health["disk_free_mb"] == 5120 and health["min_available_mb"] == 1400
    assert health["cpu_peak_pct"] == 90 and health["cpu_mean_pct"] == 70
    assert all(args == (0.5,) for args, _ in stop.wait.call_args_list)


def test_lookahead_persists_across_restarts_and_changes_only_between_batches(workers):
    w = workers
    write_plan(w.plan, [listing(1), listing(2), listing(3)])
    w.after = Mock(side_effect=InterruptedError)
    with pytest.raises(InterruptedError):
        w.run("--lookahead", "--batch-size", "1")
    with pytest.raises(ValueError, match="lookahead"):
        w.run("--no-lookahead")
    w.after = lambda *args: None
    assert w.run("--max-batches", "2", "--batch-size", "1") == 0
    assert w.lookahead == [True, True]
    assert w.run("--no-lookahead") == 0
    assert w.lookahead == [True, True, False]
    assert pilot.command(w.root, 1, lookahead=True).lookahead
    assert not pilot.command(w.root, 1).lookahead


def test_absolute_batch_limit_survives_a_restart(workers):
    w = workers
    write_plan(w.plan, [listing(1), listing(2)])
    settings = dict(spacing_seconds=[30, 36], job_cycle=[5, 6, 7, 6], overlap=["grubhub", "ubereats"])
    path = w.root / "pace.json"
    path.write_text(json.dumps(settings))
    args = ["--batch-size", "1", "--last-batch", "1", "--pacing-file", str(path)]
    assert w.run(*args) == w.run(*args) == 0
    assert len(w.calls) == 1
    assert runner.read(runner.state_path(runner.directory(w.root, 1)))["shallow_pacing"] == settings
    assert w.run("--last-batch", "2") == 0 and len(w.calls) == 2
    assert runner.read(runner.state_path(runner.directory(w.root, 2)))["shallow_pacing"] == settings


@pytest.mark.parametrize("bad", [dict(job_cycle=[]), dict(job_cycle=[0]), dict(spacing_seconds=[36, 30]),
                                  dict(overlap=["clover"]), dict(typo=2), dict(sample_routes="abc")])
def test_bad_pacing_refused(bad):
    with pytest.raises(ValueError):
        runner.checked_pacing(dict(spacing_seconds=[30, 36], job_cycle=[5, 6, 7, 6]) | bad)


@pytest.mark.parametrize("provider", ["doordash", "toast", "grubhub", "ubereats"])
def test_two_visits_still_respect_spacing_and_reviews(provider, monkeypatch):
    from datetime import timedelta
    state = core.default_state()
    state["shallow_pacing"] = runner.checked_pacing(dict(
        spacing_seconds=[24, 48], provider_spacing_seconds={"ubereats": [60, 180]},
        job_cycle=[5, 6, 7, 6], overlap=["doordash", "toast", "grubhub", "ubereats"]))
    draw = Mock(side_effect=lambda lo, hi: hi)
    monkeypatch.setattr(harvest.random, "uniform", draw)
    job = state["jobs"]["a"] = dict(provider=provider)
    harvest.record_spacing(state, job, provider)
    draw.assert_called_once_with(*((60, 180) if provider == "ubereats" else (24, 48)))
    due = core.parse_iso(state["provider_due"][provider])
    assert not pilot.ready_providers(state, {provider}, due - timedelta(seconds=1))
    assert pilot.ready_providers(state, {provider}, due) == {provider}
    state["jobs"]["b"] = dict(provider=provider)
    assert not pilot.ready_providers(state, {provider}, due)
    del state["jobs"]["b"]
    job["access_event"] = dict(event="detected")
    assert not pilot.ready_providers(state, {provider}, due)


def test_provider_spacing_and_pending_check_across_polls(tmp_path, monkeypatch):
    from datetime import timedelta
    state = core.default_state()
    state["shallow_pacing"] = dict(spacing_seconds=[30, 36], overlap=["grubhub", "ubereats"])
    random_wait = Mock(return_value=32)
    monkeypatch.setattr(harvest.random, "uniform", random_wait)
    jobs = state["jobs"]
    jobs["a"] = dict(provider="grubhub")
    jobs["b"] = dict(provider="doordash")
    before = core.utcnow()
    harvest.record_spacing(state, jobs["a"], "grubhub")
    path = tmp_path / "state.json"
    core.write_state(path, state)
    state = core.read_state(path)
    waiting = {"grubhub", "doordash", "toast"}
    assert pilot.ready_providers(state, waiting, before + timedelta(seconds=31)) == {"toast"}
    later = core.utcnow() + timedelta(seconds=33)
    assert pilot.ready_providers(state, waiting, later) == {"grubhub", "toast"}
    random_wait.assert_called_once_with(30, 36)
    for signal in ["detected", "changed"]:
        state["jobs"]["a"]["access_event"] = dict(event=signal)
        assert pilot.ready_providers(state, waiting, later) == {"toast"}
        assert pilot.policy.eligible(state, "grubhub", ["x"], {}, later) == []
    state["jobs"]["a"]["access_event"] = dict(event="cleared")
    assert pilot.ready_providers(state, waiting, later) == {"grubhub", "toast"}
    state["jobs"]["c"] = dict(provider="grubhub")
    assert pilot.ready_providers(state, waiting, later) == {"toast"}
    assert "provider_due" in runner.CARRY
    assert pilot.command(tmp_path, 6, overlap=True).max_per_provider_concurrency == 2
    caps = [5, 6, 7, 6]
    assert [pilot.target_cap(i * 60, 5500, 30000, caps) for i in range(5)] == caps + [5]
    assert pilot.target_cap(120, 2800, 30000, caps) == 4
    assert pilot.target_cap(120, 2048, 30000, caps) == 3
    assert pilot.target_cap(120, 2048, 30000, [1]) == 1


def test_provider_spacing_overrides_survive_restart_and_respect_concurrency(tmp_path, monkeypatch):
    from datetime import timedelta
    state = core.default_state()
    state["shallow_pacing"] = runner.checked_pacing(dict(
        spacing_seconds=[30, 36], provider_spacing_seconds={"ubereats": [60, 180]},
        job_cycle=[5, 6, 7, 6], overlap=["grubhub"]))
    draw = Mock(side_effect=[127, 35])
    monkeypatch.setattr(harvest.random, "uniform", draw)
    start = core.utcnow()
    job = {"provider": "ubereats"}
    harvest.record_spacing(state, job, "ubereats")
    assert job["spacing_seconds"] == 127
    harvest.record_spacing(state, {}, "doordash")
    assert [c.args for c in draw.call_args_list] == [(60, 180), (30, 36)]
    path = tmp_path / "state.json"
    core.write_state(path, state)
    state = core.read_state(path)
    assert pilot.ready_providers(state, {"ubereats", "doordash"}, start + timedelta(seconds=60)) == {"doordash"}
    assert pilot.ready_providers(state, {"ubereats"}, start + timedelta(seconds=130)) == {"ubereats"}
    state["jobs"]["a"] = job
    assert not pilot.ready_providers(state, {"ubereats"}, start + timedelta(seconds=200))


@pytest.mark.parametrize("bad", [None, [], {"uba": [60, 180]}, {"ubereats": [180, 60]},
                                 {"toast": [True, 45]}, {"grubhub": [0, 999]}])
def test_validate_provider_specific_bounds(bad):
    with pytest.raises(ValueError):
        runner.checked_pacing(dict(spacing_seconds=[30, 36], provider_spacing_seconds=bad, job_cycle=[5]))


def test_attended_time_limit_keeps_headed_checks_and_original_cutoff(workers, monkeypatch):
    w = workers
    write_plan(w.plan, [listing(1), listing(2)])
    now = SimpleNamespace(value=1000)
    timer = SimpleNamespace(time=lambda: now.value)
    monkeypatch.setattr(runner, "time", timer)
    monkeypatch.setattr(pilot.time, "time", timer.time)
    args = ("--attended-minutes", "130", "--last-batch", "1")
    w.after = Mock(side_effect=InterruptedError())
    with pytest.raises(InterruptedError):
        w.run(*args)
    state = runner.read(runner.state_path(runner.directory(w.root, 1)))
    assert state["attended_until"] == 8800 and "unattended_until" not in state
    assert pilot.policy.needs_headed_check(state, {"phase": "cooldown"})
    for flag, n in (("--attended-minutes", "131"), ("--unattended-minutes", "130")):
        with pytest.raises(ValueError, match="extend"):
            w.run("--last-batch", "1", flag, n)
    now.value = 8800
    w.after = Mock()
    assert w.run(*args) == 0 and len(w.calls) == 1
    saved = runner.read(w.root / "campaign.json")["batches"][0]
    assert saved["deferred"] == "Attended time limit" and saved["attended_until"] == now.value
    assert w.run(*args) == 0 and len(w.calls) == 1
    assert w.run() == 0 and len(w.calls) == 2


def test_prioritize_eligible_alternative_within_provider(workers):
    from datetime import timedelta
    write_plan(workers.plan, [listing(1, "grubhub"), listing(2)], [], [listing(1)])
    workers.outcomes["grubhub", "dr-1"] = "broken"
    assert workers.run("--last-batch", "1", "--batch-size", "1") == 0
    assert workers.run("--last-batch", "2") == 0
    saved = runner.read(runner.state_path(runner.directory(workers.root, 2)))
    assert saved["shallow_priority"] == ["doordash:dr-1"]
    state = dict(core.default_state(), shallow_priority=saved["shallow_priority"])
    fresh, fallback = (SimpleNamespace(key="doordash:dr-" + n) for n in ("2", "1"))
    rng = SimpleNamespace(choice=lambda items: items[0])
    args = ([fresh, fallback], ("pickup",), state, timedelta(), rng)
    assert core.choose_work(*args, balance_providers=True)[0] == fallback
    assert core.choose_work(*args, balance_providers=True,
                            eligible_profiles=lambda key: ["ok"] if key == fresh.key else [])[0] == fresh


def test_offline_projection_uses_checkpoint_times_without_writing(workers, capsys):
    w = workers
    write_plan(w.plan, [listing(1), listing(2, "grubhub")], [], [listing(2)])
    assert w.run("--batch-size", "1", "--last-batch", "1") == 0
    path = w.root / "campaign.json"
    before = path.read_bytes()
    capsys.readouterr()
    assert runner.main(["--plan", str(w.plan), "--db", str(w.db), "--root", str(w.root)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["batches"][0]["providers"] == {"doordash": 1}
    assert path.read_bytes() == before and len(w.calls) == 1
