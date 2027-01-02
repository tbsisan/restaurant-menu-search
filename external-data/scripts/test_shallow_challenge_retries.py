"""Offline replay of the shallow campaign's security timeout retry budget."""
from contextlib import closing
import json
from pathlib import Path
import random

import pytest

import shallow_catalog as catalog
from shallow_batches import Campaign, challenge_retries, coverage, preview
import supervise_shallow_campaign as runner
from test_shallow_campaign import EMPTY, listing, workers, write_plan
from test_shallow_dashboard import snapshot


@pytest.mark.parametrize("phase", ["breadth", "depth"])
def test_small_batches_leave_room_for_new_listings(tmp_path, phase):
    targets = [listing(i) for i in range(32)]
    plan = Campaign(write_plan(tmp_path, targets), EMPTY)
    old = {t["listing_key"] for t in targets[:16]}
    covered = {t["canonical_id"] for t in targets} if phase == "depth" else set()
    group = plan.select(old, covered, set(), phase, 12, challenges=old)
    assert group.phase == phase and len(group.targets) == 12
    assert [i for i,t in enumerate(group.targets, 1) if t["listing_key"] in old] == [4, 8, 12]
    assert not group.fallbacks
    # No work is dropped when only a few ordinary visits are left.
    assert len(plan.select(old, covered, set(), phase, 32, challenges=old).targets) == 32


def launch(row, n):
    return dict(target_key=row["provider"] + ":" + row["canonical_id"], provider=row["provider"],
                started_at=f"2027-01-01T10:{n:02d}:00Z", job_id=str(n))


def test_carried_and_new_retries_mix_even_after_restart():
    old, live = listing(1), listing(2)
    state = runner.core.default_state()
    state["shallow_challenge_keys"] = ["doordash:dr-1"]
    state["history"] = [launch(live, 0)]
    pending = {"doordash:dr-2": 1}
    eligible = [old, live, *(listing(i) for i in range(3, 11))]
    rng = random.Random(3)
    sequence = []
    while eligible:
        # Restore from disk and simulate the existing random listing draw.
        pool = runner.pilot.mix_ready(json.loads(json.dumps(state)), eligible, pending)
        row = rng.choice(pool)
        eligible.remove(row)
        sequence.append(row in (old, live))
        job = launch(row, len(sequence))
        state["history"].append(job)
        pending.pop(job["target_key"], None)
    assert sum(sequence) == 2 and not sequence[-1]
    assert not any(a and b for a, b in zip(sequence, sequence[1:]))


def test_mixing_uses_launch_order_and_serializes_retry_only_work():
    dd, toast = listing(1), listing(2, "toast")
    other, fresh = listing(3, "toast"), listing(4, "grubhub")
    state = runner.core.default_state()
    state["shallow_challenge_keys"] = ["doordash:dr-1", "toast:dr-2", "toast:dr-3"]
    state["jobs"] = {"2": launch(dd, 2)}
    state["history"] = [launch(listing(5), 1)]
    assert runner.pilot.mix_ready(state, [toast, fresh], {}) == [fresh]
    assert runner.pilot.mix_ready(state, [toast, other], {}) == []
    state["history"].insert(0, state["jobs"].pop("2"))
    assert runner.pilot.mix_ready(state, [toast, fresh], {}) == [fresh]
    assert runner.pilot.mix_ready(state, [toast, other], {}) == [toast, other]
    state["history"].append(launch(fresh, 3))
    # A launch elsewhere doesn't count as a regular visit for Toast.
    ordinary = listing(6, "toast")
    assert runner.pilot.mix_ready(state, [ordinary, toast], {}) == [ordinary]


def test_requeued_timeout_mixes_with_regular_work_in_real_supervisor(workers):
    w = workers
    write_plan(w.plan, [listing(i) for i in range(1, 9)])
    timeout(w)
    assert w.run("--last-batch", "1") == 0
    positions = [i for i, (_, cid) in enumerate(w.calls) if cid == "dr-1"]
    assert len(positions) == 3 and positions[0] == 0
    assert positions[1] >= 2 and positions[2] > positions[1] + 1
    assert len(w.visits()) == len(w.calls) == 10


def timeout(w, *, stop_after=None, next_result=None, inspect=None, pause=False):
    # The fixture emits a real unresolved observation and the corresponding
    # worker receipt. Simulate release after review without a live browser.
    w.outcomes["doordash", "dr-1"] = "unresolved"

    def finish(root, state):
        job, = state["jobs"].values()
        path = Path(job["done_file"])
        result = runner.read(path)
        if result["failure_kind"] == "unresolved":
            result["failure_kind"] = "challenge_timeout"
            runner.policy.observe(state, job)
            if pause:
                hold = state["provider_challenges"]["doordash"]
                runner.policy.pause(hold, job["access"], "unresolved", alert=False)
            else:
                runner.policy.release(state, "doordash", job["access"], "fixture_review")
            runner.core.write_state(runner.state_path(root), state)
            if next_result:
                w.outcomes["doordash", "dr-1"] = next_result
        result["finished_at"] = f"2026-12-31T11:{len(w.calls):02}:00Z"
        runner.atomic_json(path, result)
        if stop_after == len(w.calls):
            (w.root / "STOP").touch()
        if inspect:
            inspect(root, state)
    w.after = finish


def test_two_retries_inside_one_batch_and_each_visit_audited(workers):
    w = workers
    first = listing(1)
    write_plan(w.plan, [first, listing(2)])
    active = []
    timeout(w, inspect=lambda *_: active.append(snapshot(w)))
    assert w.run("--batch-size", "1", "--last-batch", "1") == 0
    assert w.calls == [("doordash", "dr-1")] * 3
    assert [s["batch"]["total"] for s in active] == [1, 2, 3]
    assert [s["provisional"] for s in active] == [0, 1, 2]
    for n in (1, 2):
        assert f"retry {n} of 2 in progress" in active[n]["issues"][0]["follow"]
    assert w.run("--through", "depth") == 0
    assert w.run("--through", "depth") == 0
    assert len(w.calls) == len(w.visits()) == 4
    data = snapshot(w)
    assert data["remaining"] == 0 and data["exhausted"] == 1
    assert [i["batch_number"] for i in data["issues"]] == [1, 1, 1]
    assert data["issues"][0]["follow"].startswith("No retries left")
    assert data["issues"][-1]["follow"] == "Retry 1 of 2 · Security check timed out"
    batches = runner.read(w.root / "campaign.json")["batches"]
    assert [b["challenge_retries"] for b in batches] == [[first["listing_key"]] * 2, []]
    assert not any(b["control_retries"] for b in batches)


def test_retry_gets_same_provider_before_alternative_and_keeps_both_receipts(workers):
    w = workers
    write_plan(w.plan, [listing(1)], [], [listing(1, "toast")])
    timeout(w, next_result="complete")
    assert w.run("--max-batches", "1") == 0
    assert w.calls == [("doordash", "dr-1")] * 2
    assert [v[2] for v in w.visits()] == ["failed", "complete"]
    data = snapshot(w)
    assert data["issues"][0]["follow"] == "Retry 1 of 2 · Menu saved"
    assert data["dishes"] == data["covered"] == 1
    assert data["completed"] == 2
    assert w.run("--through", "depth") == 0
    assert w.calls[-1] == ("toast", "dr-1") and len(w.calls) == 3


@pytest.mark.parametrize("result", ["complete", "unavailable", "store_feed_mismatch", "access_denied", "rate_limited"])
def test_another_result_ends_the_timeout_retry(workers, result):
    w = workers
    write_plan(w.plan, [listing(1)])
    timeout(w, next_result=result)
    assert w.run("--max-batches", "1") == 0
    assert len(w.calls) == 2
    assert snapshot(w)["remaining"] == 0
    with closing(catalog.connect(w.db)) as db:
        assert not challenge_retries(db, Campaign(w.plan, EMPTY))


def test_retry_obeys_actual_provider_hold_exclusions_and_original_receipt(workers):
    w = workers
    t = listing(1)
    write_plan(w.plan, [t])
    timeout(w, stop_after=1)
    assert w.run("--max-batches", "1") == 2
    plan = Campaign(w.plan, EMPTY)
    with closing(catalog.connect(w.db, writable=True)) as db, db:
        seen, covered = coverage(db)
        retry = challenge_retries(db, plan)
        assert retry == {t["listing_key"]: 1}
        for stage in ("breadth", "depth"):
            held = plan.select(seen, covered, {"doordash"}, stage, 10, challenges=retry)
            assert held.held and not held.targets
            assert plan.select(seen, covered, {"grubhub"}, stage, 10, challenges=retry).targets == [t]
            assert preview(plan, seen, covered, stage, 10, challenges=retry)["visits"] == 1
        plan.excluded_keys.add(t["listing_key"])
        assert not challenge_retries(db, plan)
        plan.excluded_keys.clear()
        meta = json.loads(db.execute("SELECT metadata_json FROM visits").fetchone()[0])
        meta["last_attempt"]["target"]["canonical_id"] = "another-branch"
        db.execute("UPDATE visits SET metadata_json=?", (json.dumps(meta),))
        assert not challenge_retries(db, plan)


def test_retry_import_survives_checkpoint_interruption(workers, monkeypatch):
    w = workers
    write_plan(w.plan, [listing(1)])
    timeout(w)
    save = runner.atomic_json

    def interrupt(path, cp):
        if path.name == "campaign.json" and len(cp["batches"]) == 1:
            raise InterruptedError()
        save(path, cp)

    monkeypatch.setattr(runner, "atomic_json", interrupt)
    with pytest.raises(InterruptedError):
        w.run()
    data = snapshot(w)
    assert data["completed"] == 3 and data["provisional"] == 0
    assert data["issues"][0]["follow"].startswith("No retries left")
    monkeypatch.setattr(runner, "atomic_json", save)
    assert w.run() == 0
    assert len(w.calls) == len(w.visits()) == 3
    assert snapshot(w)["remaining"] == 0


def test_cutoff_does_not_consume_queued_retry_and_next_batch_resumes_it_first(workers, monkeypatch):
    w = workers
    write_plan(w.plan, [listing(1), listing(2)], [], [listing(1, "toast")])
    max_age = runner.pilot.MAX_AGE

    def expire(root, state):
        monkeypatch.setattr(runner.pilot, "MAX_AGE", -1)

    timeout(w, inspect=expire)
    assert w.run("--batch-size", "1", "--last-batch", "1") == 0
    batch = runner.read(w.root / "campaign.json")["batches"][-1]
    assert batch["planned"] == batch["visits"] == 1 and not batch["challenge_retries"]
    assert "DoorDash retry 1 of 2 pending" in snapshot(w)["issues"][0]["follow"]
    monkeypatch.setattr(runner.pilot, "MAX_AGE", max_age)
    assert w.run("--batch-size", "1", "--last-batch", "2") == 0
    assert "DoorDash retry 2 of 2 pending" in snapshot(w)["issues"][0]["follow"]
    monkeypatch.setattr(runner.pilot, "MAX_AGE", max_age)
    assert w.run("--batch-size", "1", "--last-batch", "3") == 0
    assert w.calls == [("doordash", "dr-1")] * 3
    assert snapshot(w)["issues"][0]["follow"].startswith("No retries left")


def test_restart_during_retry_keeps_attempt_count_and_distinct_receipts(workers):
    w = workers
    write_plan(w.plan, [listing(1)])

    def interrupt(root, state):
        if len(w.calls) == 2:
            raise InterruptedError()

    timeout(w, inspect=interrupt)
    with pytest.raises(InterruptedError):
        w.run()
    assert not w.visits()
    w.outcomes.clear()
    assert w.run("--last-batch", "1") == 0
    assert [v[2] for v in w.visits()] == ["failed", "failed", "complete"]
    data = snapshot(w)
    assert data["issues"][0]["follow"] == "Retry 2 of 2 · Menu saved"
    assert len(w.calls) == 3 and data["dishes"] == 1


def test_manual_hold_prevents_live_retries_and_resume_preserves_budget(workers):
    w = workers
    write_plan(w.plan, [listing(1), listing(2, "clover")])
    timeout(w, pause=True)
    assert w.run("--last-batch", "1") == 0
    assert w.calls == [("doordash", "dr-1"), ("clover", "dr-2")]
    assert "retry 1 of 2 pending" in snapshot(w)["issues"][0]["follow"]
    assert runner.read(w.root / "campaign.json")["batches"][0]["deferred"] == "Manual provider holds"
    runner.request_resume(w.root, "doordash")
    timeout(w)
    assert w.run("--last-batch", "2") == 0
    assert w.calls.count(("doordash", "dr-1")) == 3
    assert snapshot(w)["remaining"] == 0


def test_queued_retry_keeps_provider_spacing_and_review_hold():
    from datetime import timedelta
    now = runner.core.utcnow()
    state = dict(runner.core.default_state(), shallow_retry_offsets={},
                 provider_due={"doordash": runner.core.iso(now + timedelta(minutes=1))})
    assert not runner.pilot.ready_providers(state, {"doordash"}, now)
    state["provider_challenges"] = {"doordash": dict(phase="manual")}
    assert not runner.pilot.ready_providers(state, {"doordash"}, now + timedelta(minutes=2))
    state["provider_challenges"].clear()
    assert runner.pilot.ready_providers(state, {"doordash"}, now + timedelta(minutes=2)) == {"doordash"}


def test_audit_rejects_unearned_or_concurrent_repeats():
    a, b = (dict(target_key="doordash:dr-1", job_id=j, started_at="2027-01-01T10:00:00Z",
                 finished_at="2027-01-01T10:00:00Z") for j in ("a", "b"))
    state = dict(shallow_retry_offsets={}, history=[a], jobs={"b": b})
    checked = {"a": dict(result="failed", failure="challenge_timeout", observation="unresolved")}
    assert runner.pilot.live_retries(state, checked) == {}
    for row in [dict(observation="access_denied"), dict(failure="unavailable"), dict(result="complete")]:
        with pytest.raises(ValueError, match="Repeated target"):
            runner.pilot.live_retries(state, {"a": {**checked["a"], **row}})
    b["started_at"] = "2027-01-01T09:59:59Z"
    with pytest.raises(ValueError, match="Overlapping"):
        runner.pilot.live_retries(state, checked)
    state.update(history=[], jobs={"a": a, "b": b})
    with pytest.raises(ValueError, match="Repeated target"):
        runner.pilot.live_retries(state, {})


def test_last_provider_waits_for_verified_late_clear_and_retries(workers, monkeypatch):
    import shallow_headed_review as review
    from unittest.mock import Mock

    w = workers
    write_plan(w.plan, [listing(1)])
    started = runner.policy.started
    signal = runner.pilot.access.signal

    def launch_review(state, job, ctx):
        if len(w.calls) == 1:
            ctx.update(headed=True, server=runner.pilot.access.HEADED)
            runner.policy.holds(state)["doordash"] = dict(phase="cooldown", cycle="first",
                                                          routes=["original"], context=ctx)
        started(state, job, ctx)

    def worker_signal(ctx, event):
        if event == "unresolved":
            return signal(ctx, event, review_tab_sha256="a" * 64)
        return signal(ctx, event)

    monkeypatch.setattr(runner.policy, "started", launch_review)
    monkeypatch.setattr(runner.pilot.access, "signal", worker_signal)
    monkeypatch.setattr(review, "time", Mock(monotonic=Mock(side_effect=lambda: elapsed[0])))
    elapsed = [0]

    def sleep(seconds):
        elapsed[0] += seconds
        assert elapsed[0] < 30, "retained tab did not resolve"

    monkeypatch.setattr(runner.pilot.time, "sleep", sleep)
    reads = []
    monkeypatch.setattr(review, "read", lambda *_: reads.append(elapsed[0]) or ("clear", "tab"))
    monkeypatch.setattr(review, "close_review", Mock())
    timeout(w, pause=True, next_result="complete")
    assert w.run("--last-batch", "1") == 0
    assert len(reads) == 2 and reads[1] - reads[0] == 5
    assert w.calls == [("doordash", "dr-1")] * 2
    assert len(w.visits()) == 2
    assert not runner.pilot.reconcile(runner.state_path(runner.directory(w.root, 1)))[3]
