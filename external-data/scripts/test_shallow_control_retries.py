"""Campaign-level checks for the one permitted Grubhub repeat visit."""
from contextlib import closing
import json
from pathlib import Path
import pytest

import shallow_catalog as catalog
from shallow_batches import Campaign, control_retries, coverage, preview
from test_shallow_campaign import EMPTY, listing, workers, write_plan
from test_shallow_dashboard import snapshot
import supervise_shallow_campaign as runner


def fail_controls(w, *, notice=False, refreshed=True):
    w.outcomes["grubhub", "dr-1"] = "empty_pickup_page"

    def record(root, state):
        job, = state["jobs"].values()
        receipt = Path(job["done_file"])
        result = runner.read(receipt)
        if result["failure_kind"] == "empty_pickup_page":
            fields = dict(restaurant_id="1", document_state="complete", dialog_visible=False,
                          menu_cards=0, category_tabs=0, last_request_mode="PICKUP",
                          restaurant_requests=1, menu_unavailable_banner=notice)
            if refreshed:
                fields["control_reload"] = "empty_delivery_page"
            result["metrics"]["grubhub_controls"] = {"state": fields}
            result["finished_at"] = f"2026-12-30T11:{len(w.calls):02}:00Z"
            runner.atomic_json(receipt, result)
    w.after = record


def test_retry_is_last_in_phase_stops_after_two_and_survives_restart(workers):
    w = workers
    first, other = listing(1, "grubhub"), listing(2)
    write_plan(w.plan, [first, other])
    fail_controls(w)
    assert w.run("--batch-size", "1", "--max-batches", "1") == 0
    report = snapshot(w)
    assert report["remaining"] == 2 and not report["exhausted"]
    assert report["issues"][0]["follow"] == "Remaining · Grubhub retry"
    plan = Campaign(w.plan, EMPTY)
    with closing(catalog.connect(w.db)) as db:
        seen, covered = coverage(db)
        again = control_retries(db, plan)
        assert again == {first["listing_key"]}
        assert preview(plan, seen, covered, "depth", 1, requeue=again)["visits"] == 2
        assert plan.select(seen, covered, {"grubhub"}, "depth", 5, requeue=again).targets == [other]
    assert w.run("--batch-size", "1") == 0
    assert w.run("--through", "depth") == 0
    assert w.calls == [("grubhub", "dr-1"), ("doordash", "dr-2"), ("grubhub", "dr-1")]
    assert len(w.visits()) == 3
    report = snapshot(w)
    assert report["completed"] == 3 and report["failed"] == 2
    assert [i["batch_number"] for i in report["issues"]] == [3, 1]
    assert report["exhausted"] == 1 and report["remaining"] == 0
    assert runner.read(w.root / "campaign.json")["batches"][-1]["control_retries"] == list(again)


@pytest.mark.parametrize("notice,refreshed", [(True, True), (False, False)])
def test_no_automatic_revisit_without_clean_reload(workers, notice, refreshed):
    w = workers
    write_plan(w.plan, [listing(1, "grubhub")])
    fail_controls(w, notice=notice, refreshed=refreshed)
    assert w.run("--through", "depth") == 0
    assert len(w.calls) == 1 and snapshot(w)["exhausted"] == 1


def test_success_elsewhere_defers_retry_until_depth(workers):
    w = workers
    write_plan(w.plan, [listing(1, "grubhub")], [], [listing(1)])
    fail_controls(w)
    assert w.run() == 0
    assert w.calls == [("grubhub", "dr-1"), ("doordash", "dr-1")]
    assert snapshot(w)["remaining"] == 0
    w.outcomes.clear()
    assert w.run("--through", "depth") == 0
    assert w.calls[-1] == ("grubhub", "dr-1")
    report = snapshot(w)
    assert report["completed"] == 3 and report["covered"] == 1 and report["menus"]["complete"] == 2


def test_retry_import_and_dashboard_after_checkpoint_interruption(workers, monkeypatch):
    w = workers
    write_plan(w.plan, [listing(1, "grubhub")])
    fail_controls(w)
    assert w.run("--max-batches", "1") == 0
    w.outcomes.clear()
    write = runner.atomic_json

    def interrupt(path, cp):
        if path.name == "campaign.json" and len(cp["batches"]) == 2:
            raise InterruptedError()
        write(path, cp)

    monkeypatch.setattr(runner, "atomic_json", interrupt)
    with pytest.raises(InterruptedError):
        w.run()
    report = snapshot(w)
    assert report["completed"] == 2 and report["provisional"] == report["remaining"] == 0
    monkeypatch.setattr(runner, "atomic_json", write)
    assert w.run() == 0
    assert len(w.visits()) == len(w.calls) == 2
    assert snapshot(w)["covered"] == 1


def test_old_diagnosis_requires_explicit_review_of_matching_controls(workers):
    w = workers
    branch = listing(1, "grubhub")
    write_plan(w.plan, [branch])
    fail_controls(w, refreshed=False)
    assert w.run() == 0
    plan = Campaign(w.plan, EMPTY)
    with closing(catalog.connect(w.db, writable=True)) as db, db:
        meta = json.loads(db.execute("select metadata_json from visits").fetchone()[0])
        last = meta["last_attempt"]
        last["failure_kind"] = "order_controls_timeout"
        meta["grubhub_controls"] = last["metrics"].pop("grubhub_controls")

        def eligible():
            db.execute("update visits set metadata_json=?", (json.dumps(meta),))
            return control_retries(db, plan)
        assert not eligible()
        meta["grubhub_control_review"] = dict(retry=True)
        assert eligible() == {branch["listing_key"]}
        meta["grubhub_controls"]["state"]["restaurant_id"] = "2"
        assert not eligible()
