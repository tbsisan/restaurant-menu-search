"""Offline replay of the shallow campaign's security timeout retry budget."""
from contextlib import closing
import json
from pathlib import Path

import pytest

import shallow_catalog as catalog
from shallow_batches import Campaign, challenge_retries, coverage, preview
import supervise_shallow_campaign as runner
from test_shallow_campaign import EMPTY, listing, workers, write_plan
from test_shallow_dashboard import snapshot


def timeout(w):
    # Simulate the catalog receipt, independent of browser hold policy. The
    # stand-in can complete three fake visits within the same wall-clock second.
    w.outcomes["doordash", "dr-1"] = "challenge_timeout"

    def timestamp(root, state):
        job, = state["jobs"].values()
        path = Path(job["done_file"])
        result = runner.read(path)
        result["finished_at"] = f"2026-12-31T11:{len(w.calls):02}:00Z"
        runner.atomic_json(path, result)
    w.after = timestamp


def test_two_later_visits_at_most_and_each_appears_in_its_own_batch(workers):
    w = workers
    first = listing(1)
    write_plan(w.plan, [first, listing(2)])
    timeout(w)
    assert w.run("--batch-size", "1", "--last-batch", "1") == 0
    assert snapshot(w)["issues"][0]["follow"] == "Remaining · DoorDash retry 1/2"
    assert w.run("--batch-size", "1", "--last-batch", "3") == 0
    assert w.calls == [("doordash", "dr-1"), ("doordash", "dr-2"), ("doordash", "dr-1")]
    assert snapshot(w)["issues"][0]["follow"] == "Remaining · DoorDash retry 2/2"
    assert w.run("--through", "depth") == 0
    assert w.run("--through", "depth") == 0
    assert len(w.calls) == len(w.visits()) == 4
    data = snapshot(w)
    assert data["remaining"] == 0 and data["exhausted"] == 1
    assert [i["batch_number"] for i in data["issues"]] == [4, 3, 1]
    assert all(i["follow"] == "No queued alternative" for i in data["issues"])
    batches = runner.read(w.root / "campaign.json")["batches"]
    assert [b["challenge_retries"] for b in batches] == [[], [], [first["listing_key"]], [first["listing_key"]]]
    assert not any(b["control_retries"] for b in batches)


def test_unused_provider_before_revisit_then_success_in_depth_ends_retries(workers):
    w = workers
    write_plan(w.plan, [listing(1)], [], [listing(1, "toast")])
    timeout(w)
    assert w.run() == 0
    assert w.calls == [("doordash", "dr-1"), ("toast", "dr-1")]
    assert snapshot(w)["issues"][0]["follow"] == "Menu saved · DoorDash retry 1/2 in depth phase"
    w.outcomes.clear()
    assert w.run("--through", "depth") == 0
    assert w.calls[-1] == ("doordash", "dr-1") and len(w.calls) == 3
    assert snapshot(w)["issues"][0]["follow"] == "Menu saved"


@pytest.mark.parametrize("result", ["complete", "unavailable", "store_feed_mismatch", "access_denied", "rate_limited"])
def test_another_result_ends_the_timeout_retry(workers, result):
    w = workers
    write_plan(w.plan, [listing(1)])
    timeout(w)
    assert w.run("--max-batches", "1") == 0
    w.outcomes["doordash", "dr-1"] = result
    assert w.run("--max-batches", "1") == 0
    assert len(w.calls) == 2
    assert snapshot(w)["remaining"] == 0
    with closing(catalog.connect(w.db)) as db:
        assert not challenge_retries(db, Campaign(w.plan, EMPTY))


def test_retry_obeys_actual_provider_hold_exclusions_and_original_receipt(workers):
    w = workers
    t = listing(1)
    write_plan(w.plan, [t])
    timeout(w)
    assert w.run("--max-batches", "1") == 0
    plan = Campaign(w.plan, EMPTY)
    with closing(catalog.connect(w.db, writable=True)) as db, db:
        seen, covered = coverage(db)
        retry = challenge_retries(db, plan)
        assert retry == {t["listing_key"]: 1}
        for stage in ("breadth", "depth"):
            held = plan.select(seen, covered, {"doordash"}, stage, 10, requeue=retry)
            assert held.held and not held.targets
            assert plan.select(seen, covered, {"grubhub"}, stage, 10, requeue=retry).targets == [t]
            assert preview(plan, seen, covered, stage, 10, requeue=retry)["visits"] == 1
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
    assert w.run("--max-batches", "1") == 0
    save = runner.atomic_json

    def interrupt(path, cp):
        if path.name == "campaign.json" and len(cp["batches"]) == 2:
            raise InterruptedError()
        save(path, cp)

    monkeypatch.setattr(runner, "atomic_json", interrupt)
    with pytest.raises(InterruptedError):
        w.run()
    data = snapshot(w)
    assert data["completed"] == 2 and data["provisional"] == 0
    assert data["issues"][0]["follow"] == "Remaining · DoorDash retry 2/2"
    monkeypatch.setattr(runner, "atomic_json", save)
    assert w.run() == 0
    assert len(w.calls) == len(w.visits()) == 3
    assert snapshot(w)["remaining"] == 0


def test_retry_planned_but_never_launched_does_not_consume_budget(workers, monkeypatch):
    w = workers
    write_plan(w.plan, [listing(1), listing(2)])
    timeout(w)
    assert w.run("--batch-size", "1", "--last-batch", "1") == 0

    def expire(root, state):
        monkeypatch.setattr(runner.pilot, "MAX_AGE", -1)

    w.after = expire
    assert w.run("--last-batch", "2") == 0
    batch = runner.read(w.root / "campaign.json")["batches"][-1]
    assert batch["planned"] == 2 and batch["visits"] == 1 and not batch["challenge_retries"]
    assert snapshot(w)["issues"][0]["follow"] == "Remaining · DoorDash retry 1/2"
