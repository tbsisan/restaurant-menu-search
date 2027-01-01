"""Offline regressions for a separate, completed menu between campaign batches."""
from contextlib import closing
import pytest

import import_shallow_rechecks as importer
import shallow_catalog as catalog
import shallow_harvest as harvest
import supervise_shallow_campaign as runner
from test_shallow_campaign import listing, workers, write_plan
from test_shallow_dashboard import snapshot


def menu(w, target):
    path = w.root / "separate" / target["provider"] / target["canonical_id"]
    attempt = path / "attempts" / "recheck"
    runner.atomic_json(attempt / "raw.json", {"external": True})
    assert harvest.publish(attempt, target, dict(inventory_complete=True,
        items=[{"name": "Pizza", "price_text": "$6", "item_id": "1"}],
        restaurant={"name": "Cafe"}, raw_path="raw.json"), 12, "2026-12-31T22:00:00Z")
    return path / "menu.json"


def prepare(w):
    write_plan(w.plan, [listing(1), listing(2)], [], [listing(1, "grubhub")])
    w.outcomes["doordash", "dr-1"] = "broken"
    assert w.run("--batch-size", "1", "--last-batch", "1") == 0
    assert w.visits() == [("dr-1", "doordash", "failed")]
    return ["--root", str(w.root), "--plan", str(w.plan), "--db", str(w.db), str(menu(w, listing(1)))]


def test_verified_recheck_preserves_history_and_skips_fallback(workers):
    w = workers
    args = prepare(w)
    old = (w.root / "campaign.json").read_bytes()
    importer.main(args)
    assert (w.root / "campaign.json").read_bytes() == old and len(w.visits()) == 1
    importer.main([*args, "--apply"])
    importer.main([*args, "--apply"])
    assert len(w.visits()) == 2 and w.visits()[1][-1] == "complete"
    view = snapshot(w)
    assert view["covered"] == view["completed"] == view["failed"] == 1
    assert view["issues"][0]["follow"] == "Menu saved" and view["issues"][0]["batch_number"] == 1
    assert w.run("--through", "breadth") == 0
    assert w.calls == [("doordash", "dr-1"), ("doordash", "dr-2")]
    assert snapshot(w)["completed"] == 2 and snapshot(w)["covered"] == 2
    with closing(catalog.connect(w.db)) as db:
        assert runner.check_catalog(db, runner.read(w.root / "campaign.json")) == 0


def test_unvisited_or_mismatched_menu_rolls_back_entire_import(workers):
    args = prepare(workers)
    with pytest.raises(ValueError, match="previously visited"):
        importer.main([*args, str(menu(workers, listing(2))), "--apply"])
    assert len(workers.visits()) == 1 and snapshot(workers)["covered"] == 0


def test_recheck_commit_crash_is_recoverable(workers, monkeypatch):
    args = prepare(workers) + ["--apply"]
    real = importer.atomic_json

    def interrupt(path, data):
        if path.name == "campaign.json":
            raise InterruptedError()
        real(path, data)

    with monkeypatch.context() as m:
        m.setattr(importer, "atomic_json", interrupt)
        with pytest.raises(InterruptedError):
            importer.main(args)
    assert len(workers.visits()) == 2
    importer.main(args)
    assert len(workers.visits()) == 2 and snapshot(workers)["covered"] == 1
    assert not (workers.root / "rechecks.pending.json").exists()
