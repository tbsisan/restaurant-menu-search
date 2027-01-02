"""Offline campaign replay for stalled menus and reviewed incomplete visits."""
from contextlib import closing
import json
from pathlib import Path

import pytest

import shallow_batches as batches
import shallow_catalog as catalog
import supervise_shallow_campaign as runner
from test_shallow_campaign import EMPTY, listing, workers, write_plan
from test_shallow_challenge_retries import timeout
from test_shallow_dashboard import snapshot


@pytest.mark.parametrize("provider,reason,label", [
    ("toast", "toast_partial_catalog", "Toast"),
    ("clover", "unsupported_catalog", "Clover"),
    ("ubereats", "inventory_incomplete", "Uber Eats"),
    ("ubereats", "pickup_control_missing", "Uber Eats"),
    ("grubhub", "delivery_only", "Grubhub"),
    ("grubhub", "grubhub_branch_mismatch", "Grubhub"),
    ("grubhub", "grubhub_region_unavailable", "Grubhub"),
])
def test_reviewed_retry_requires_exact_branch_and_is_consumed_once(workers, monkeypatch, provider, reason, label):
    w = workers
    requested, other = listing(1, provider), listing(2, provider)
    if provider == "clover":
        # Slug-based Clover URLs may lack a numeric store ID, as at Tiliani.
        requested["store_id"] = other["store_id"] = None
    write_plan(w.plan, [requested, other, listing(3)])
    w.outcomes = {(provider, target["canonical_id"]): reason for target in (requested, other)}
    # Give identical failure receipts distinct observation times across batches.
    def finish(root, state):
        job, = state["jobs"].values()
        path = Path(job["done_file"])
        receipt = runner.read(path)
        if receipt["failure_kind"] == "delivery_only":
            receipt["status"] = "ordering_unavailable"
        runner.atomic_json(path, dict(receipt, finished_at=f"2027-01-01T11:{len(w.calls):02}:00Z"))
    w.after = finish
    assert w.run("--batch-size", "2", "--last-batch", "1") == 0
    with closing(catalog.connect(w.db)) as conn:
        identity, = conn.execute("SELECT identity FROM visits WHERE canonical_id='dr-1'").fetchone()
        plan = batches.Campaign(w.plan, EMPTY)
        review = w.root / "reviews.json"
        monkeypatch.setattr(batches, "MENU_RETRY_REVIEWS", review)
        review.write_text(json.dumps([dict(other, visit_identity=identity)]))
        assert not batches.menu_retries(conn, plan)
        review.write_text(json.dumps([dict(requested, visit_identity=identity)]))
        assert batches.menu_retries(conn, plan) == {requested["listing_key"]}
    assert any(i["follow"] == f"{label} reviewed retry pending" for i in snapshot(w)["issues"])
    if provider != "toast":
        w.outcomes[provider, "dr-1"] = "complete"
    assert w.run("--batch-size", "1", "--last-batch", "2") == 0
    assert w.calls[-1] == (provider, "dr-1")
    if provider != "toast":
        assert any(i["follow"] == "Reviewed retry · Menu saved" for i in snapshot(w)["issues"])
    assert runner.read(w.root / "campaign.json")["batches"][-1]["menu_retries"] == [requested["listing_key"]]
    assert w.run() == 0 and len(w.calls) == 4
    assert snapshot(w)["remaining"] == 0


@pytest.mark.parametrize("placements", [0, 1])
def test_reviewed_doordash_inventory_after_timeout_keeps_visit_budget(workers, monkeypatch, placements):
    w = workers
    target = listing(1)
    write_plan(w.plan, [target, listing(2)])

    def incomplete(root, state):
        job, = state["jobs"].values()
        path = Path(job["done_file"])
        receipt = runner.read(path)
        if receipt["failure_kind"] == "incomplete_inventory":
            receipt.update(status="incomplete")
            receipt["metrics"]["placements"] = placements
            runner.atomic_json(path, receipt)

    timeout(w, next_result="incomplete_inventory", inspect=incomplete)
    assert w.run("--batch-size", "1", "--last-batch", "1") == 0
    plan = batches.Campaign(w.plan, EMPTY)
    with closing(catalog.connect(w.db)) as conn:
        assert not batches.menu_retries(conn, plan)
        identity, = conn.execute("SELECT identity FROM visits ORDER BY id DESC LIMIT 1").fetchone()
        review = w.root / "reviews.json"
        monkeypatch.setattr(batches, "MENU_RETRY_REVIEWS", review)
        review.write_text(json.dumps([dict(target, visit_identity=identity)]))
        if placements:
            assert not batches.menu_retries(conn, plan)
            return
        assert batches.menu_retry_offsets(conn, plan) == {target["listing_key"]: 2}
    assert any(i["follow"] == "DoorDash reviewed retry pending" for i in snapshot(w)["issues"])
    active = []
    timeout(w, inspect=lambda *_: active.append(snapshot(w)))
    assert w.run("--batch-size", "1", "--last-batch", "2") == 0
    assert any(i["follow"] == "DoorDash reviewed retry in progress" for i in active[0]["issues"])
    assert any(i["follow"].startswith("Reviewed retry · ") for i in snapshot(w)["issues"])
    assert w.run() == 0
    assert w.calls == [("doordash", "dr-1")] * 3 + [("doordash", "dr-2")]


def stall(w, *, repeat=False, inspect=None, reload="scroll_stalled", placements=0):
    w.outcomes["doordash", "dr-1"] = "menu_scroll_stalled"

    def finish(root, state):
        job, = state["jobs"].values()
        path = Path(job["done_file"])
        receipt = runner.read(path)
        if receipt["failure_kind"] == "menu_scroll_stalled":
            receipt.update(status="incomplete")
            receipt["metrics"].update(placements=placements)
            if reload:
                receipt["metrics"]["scroll_reload"] = dict(outcome=reload, observed_item_count=0,
                                                            same_menu=True)
            if not repeat:
                w.outcomes["doordash", "dr-1"] = "complete"
        receipt["finished_at"] = f"2027-01-01T10:{len(w.calls):02}:00Z"
        runner.atomic_json(path, receipt)
        if inspect:
            inspect()
    w.after = finish


@pytest.mark.parametrize("repeat", [False, True])
def test_empty_stall_reenters_once_in_active_batch_and_preserves_receipts(workers, repeat):
    w = workers
    first = listing(1)
    write_plan(w.plan, [first, listing(2), listing(3)])
    active = []
    stall(w, repeat=repeat, inspect=lambda: active.append(snapshot(w)))
    assert w.run("--last-batch", "1") == 0
    assert w.calls[0] == ("doordash", "dr-1") and w.calls[1] != w.calls[0]
    assert len(w.calls) == len(w.visits()) == 4
    assert any("empty menu retry in progress" in i["follow"] for s in active for i in s["issues"])
    assert any("empty menu retry pending" in i["follow"] for s in active for i in s["issues"])
    batch, = runner.read(w.root / "campaign.json")["batches"]
    assert batch["menu_retries"] == [first["listing_key"]] and not batch["challenge_retries"]
    assert [s for cid, _, s in w.visits() if cid == "dr-1"] == [
        "incomplete", "incomplete" if repeat else "complete"]
    data = snapshot(w)
    assert data["remaining"] == 0 and data["covered"] == (2 if repeat else 3)
    assert data["issues"][-1]["follow"] == "Empty menu retry · " + (
        "Menu stopped moving while scrolling" if repeat else "Menu saved")
    assert w.run("--through", "depth") == 0 and len(w.calls) == 4


@pytest.mark.parametrize("reload,placements", [("skipped", 0), ("scroll_stalled", 1), (None, 0)])
def test_no_automatic_repeat_for_skipped_refresh_nonempty_or_legacy(workers, reload, placements):
    w = workers
    write_plan(w.plan, [listing(1)])
    stall(w, reload=reload, placements=placements)
    assert w.run() == 0 and len(w.calls) == 1
    assert not snapshot(w)["remaining"]


@pytest.mark.parametrize("legacy", [False, True])
def test_carry_exact_stall_after_cutoff_or_individual_legacy_review(workers, monkeypatch, legacy):
    w = workers
    target, other = listing(1), listing(1, "toast")
    write_plan(w.plan, [target, listing(2)], [], [other])
    age = runner.pilot.MAX_AGE
    stall(w, reload=None if legacy else "scroll_stalled",
          inspect=lambda: monkeypatch.setattr(runner.pilot, "MAX_AGE", -1))
    assert w.run("--batch-size", "1", "--last-batch", "1") == 0
    monkeypatch.setattr(runner.pilot, "MAX_AGE", age)
    w.after = lambda *_: None
    plan = batches.Campaign(w.plan, EMPTY)
    with closing(catalog.connect(w.db)) as conn:
        if legacy:
            identity, = conn.execute("SELECT identity FROM visits").fetchone()
            review = w.root / "reviews.json"
            monkeypatch.setattr(batches, "MENU_RETRY_REVIEWS", review)
            review.write_text(json.dumps([dict(target, visit_identity="other")]))
            assert not batches.menu_retries(conn, plan)
            review.write_text(json.dumps([dict(target, visit_identity=identity)]))
        keys = batches.menu_retries(conn, plan)
        assert keys == {target["listing_key"]}
        assert plan.select(keys, set(), {"doordash"}, "breadth", 1, menu_repeats=keys).targets == [other]
        plan.excluded_keys.add(target["listing_key"])
        assert not batches.menu_retries(conn, plan)
    assert "empty menu retry pending" in snapshot(w)["issues"][0]["follow"]
    assert w.run("--batch-size", "1", "--last-batch", "2") == 0
    assert w.calls == [("doordash", "dr-1")] * 2
    assert snapshot(w)["issues"][0]["follow"] == "Empty menu retry · Menu saved"
    assert runner.read(w.root / "campaign.json")["batches"][-1]["menu_retries"] == list(keys)
    assert w.run() == 0 and w.calls[-1] == ("doordash", "dr-2") and len(w.calls) == 3
