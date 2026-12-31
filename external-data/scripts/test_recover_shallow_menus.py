"""Offline recovery through the real importer, scheduler audit and FTS catalog."""
from contextlib import closing
import json

import pytest

import recover_shallow_menus as recovery
import shallow_catalog as catalog
import shallow_grubhub
import shallow_harvest as harvest
import shallow_toast
from test_shallow_campaign import EMPTY, listing, workers, write_plan
from supervise_shallow_campaign import Campaign, check_catalog, read


@pytest.fixture
def archived(workers, monkeypatch):
    w = workers
    gh, toast = listing(10, "grubhub"), listing(12, "toast")
    write_plan(w.plan, [gh, toast], [], [listing(10), listing(12)])
    w.outcomes = {("grubhub", "dr-10"): "incomplete_inventory", ("toast", "dr-12"): "toast_pickup_unverified"}

    def capture(root, state):
        job, = state["jobs"].values()
        p = root / "shallow" / job["provider"] / job["target_key"].split(":")[1] / "attempts" / job["job_id"]
        result = read(p / "result.json")
        recovery.atomic_json(p / "target.json", result["target"])
        if job["provider"] == "grubhub":
            result["status"] = "incomplete"
            recovery.atomic_json(p / "result.json", result)
            recovery.atomic_json(p / "raw.json", {"extraction_notes": {"run_id": "original"}})
            doc = dict(items=[{"name": "Tacos", "item_id": "one"}], raw_path="raw.json", inventory_complete=False)
            assert not harvest.publish(p, gh, doc, 12, result["finished_at"])
        else:
            recovery.atomic_json(p / "toast.json.discovery.json", {"verified": True})

    w.after = capture
    assert w.run("--max-batches", "1") == 0
    assert sorted(x[2] for x in w.visits()) == ["failed", "incomplete"]

    def inventory(p, url, store_id, run_id):
        assert (url, store_id, run_id) == (gh["url"], gh["store_id"], "original")
        return dict(items=[{"name": "Tacos", "item_id": "one"}], raw_path="raw.json",
                    inventory_complete=True, overlap_resolution={"reason": "empty_footer_live_menu"})

    def unverified(target, path):
        assert target == toast
        if read(path)["verified"]:
            return dict(items=[{"name": "Tacos", "item_id": "two", "available": True}],
                        raw_path=path.name, inventory_complete=True, scope="catalog_only",
                        restaurant={"restaurant_guid": toast["store_id"]}, ordering_status="pickup_unverified",
                        review_flags=["pickup_unverified"])

    monkeypatch.setattr(shallow_grubhub, "_read_inventory", inventory)
    monkeypatch.setattr(shallow_toast, "unverified_pickup_catalog", unverified)
    plan = Campaign(w.plan, EMPTY)
    with closing(catalog.connect(w.db, writable=True)) as db:
        def apply(*, write=True):
            return recovery.recover(db, w.root, read(w.root / "campaign.json"), 1,
                                    ["id-1", "id-2"], plan, apply=write)
        yield w, db, apply


def test_preview_apply_search_and_resume(archived):
    w, db, apply = archived
    batch = w.root / "batch-0001"
    evidence = {p:p.read_bytes() for p in batch.rglob("*.json")}
    assert len(apply(write=False)) == 2
    assert not list(catalog.search(db, "Tacos"))
    assert len(apply()) == 2
    assert apply() == []
    assert all(p.read_bytes() == original for p, original in evidence.items())
    assert sorted(r[2] for r in w.visits()) == ["catalog_only", "complete"]
    items = list(catalog.search(db, "Tacos"))
    assert len(items) == 2
    for item in items:
        if item["provider"] == "toast":
            assert item["availability_note"] == "pickup unverified"
            assert json.loads(item["item_json"])["available"] is None
    cp = read(w.root / "campaign.json")
    assert cp["batches"][0]["outcomes"] == {"failed": 1, "incomplete": 1}
    assert len(cp["recoveries"][0]["changes"]) == 2
    assert check_catalog(db, cp) == 0
    # Re-importing original receipts cannot duplicate or undo corrected visits.
    with db:
        for t in harvest.load_targets(batch / "pickup.jsonl"):
            catalog.ingest(db, batch / "shallow", t.row, EMPTY)
    assert len(w.visits()) == 2 and len(list(catalog.search(db, "Tacos"))) == 2
    assert w.run("--through", "breadth") == 0
    assert len(w.calls) == 2


@pytest.mark.parametrize("file,reason", [
    ("raw.json", "evidence changed"), ("toast.json.discovery.json", "Unresolved Toast"),
    ("target.json", "original job"), ("pickup.jsonl", "manifest changed"),
])
def test_unverified_or_changed_evidence_rolls_back(archived, file, reason):
    w, db, apply = archived
    cp = read(w.root / "campaign.json")
    path = next((w.root / "batch-0001").rglob(file))
    recovery.atomic_json(path, {"verified": False})
    with pytest.raises(ValueError, match=reason):
        apply()
    assert check_catalog(db, cp) == 0 and not list(catalog.search(db, "Tacos"))
    assert read(w.root / "campaign.json") == cp


def test_crash_after_commit_resumes_only_exact_recovery(archived, monkeypatch):
    w, db, apply = archived
    save = recovery.atomic_json
    def crash(path, data):
        if path.name == "campaign.json":
            raise InterruptedError
        save(path, data)
    monkeypatch.setattr(recovery, "atomic_json", crash)
    with pytest.raises(InterruptedError):
        apply()
    monkeypatch.setattr(recovery, "atomic_json", save)
    with db:
        db.execute("UPDATE visits SET status='failed' WHERE provider='toast'")
    with pytest.raises(ValueError, match="journal mismatch"):
        apply()
    with db:
        db.execute("UPDATE visits SET status='catalog_only' WHERE provider='toast'")
    assert apply() == []
    assert check_catalog(db, read(w.root / "campaign.json")) == 0
    assert len(list(catalog.search(db, "Tacos"))) == 2


def test_scheduled_failure_relabels_without_accepting_menu(workers):
    from test_shallow_ubereats import TARGET

    w = workers
    t = dict(listing(1), **TARGET)
    t["listing_key"] = catalog.listing_key(t["provider"], t["url"])
    write_plan(w.plan, [t])
    w.outcomes["ubereats", "dr-1"] = "pickup_control_missing"
    assert w.run() == 0
    p = w.root / "batch-0001/shallow/ubereats/dr-1/attempts/id-1"
    recovery.atomic_json(p / "target.json", t)
    path = p / "evidence/pickup/notes.json"
    notes = dict(requested_url=t["url"], proxy_egress_verified=True, route="proxy",
                 backend="official-camoufox", order_mode="pickup", page={"url": t["url"]}, status="failed")
    cp = read(w.root / "campaign.json")
    with closing(catalog.connect(w.db, writable=True)) as db:
        def apply():
            return recovery.recover(db, w.root, cp, 1, ["id-1"], Campaign(w.plan, EMPTY), apply=True)
        recovery.atomic_json(path, notes)
        with pytest.raises(ValueError, match="No verified schedule failure"):
            apply()
        recovery.atomic_json(path, dict(notes, closed_fallback_error="ModeSelectionFailed: Uber Eats pickup summary time mismatch"))
        assert apply()[0]["rows"] == 0
        assert apply() == []
        row, = db.execute("SELECT * FROM visits")
        assert row["status"] == "failed" and row["failure_kind"] == "scheduled_pickup_time_mismatch"
        assert json.loads(row["metadata_json"])["last_attempt"]["failure_kind"] == "pickup_control_missing"
        assert not list(db.execute("SELECT * FROM items"))
        assert check_catalog(db, cp) == 0


def test_recover_legacy_toast_rows_without_claiming_pickup(workers):
    from test_shallow_toast import app_target, app_snapshot, unverified_discovery, MENU, GROUP

    w = workers
    t = app_target()
    t["listing_key"] = catalog.listing_key(t["provider"], t["url"])
    write_plan(w.plan, [t])
    w.outcomes["toast", t["canonical_id"]] = "toast_partial_catalog"
    assert w.run() == 0
    root = w.root / "batch-0001/shallow"
    p = root / "toast" / t["canonical_id"] / "attempts/id-1"
    recovery.atomic_json(p / "target.json", t)
    snapshot = app_snapshot()
    page, = snapshot["toast_app"]["pages"]
    page.update(total=2, groupings=[dict(guid=MENU, name="Lunch", item_count=2, children=[
        dict(guid=GROUP, name="Featured Items", item_count=2, nested=False)])])
    recovery.atomic_json(p / "toast.json.discovery.json", unverified_discovery(snapshot))
    with closing(catalog.connect(w.db, writable=True)) as db:
        def apply():
            return recovery.recover(db, w.root, read(w.root / "campaign.json"), 1,
                                    ["id-1"], Campaign(w.plan, EMPTY), apply=True)
        correction, = apply()
        assert correction["status"] == "partial" and correction["rows"] == 1
        assert apply() == []
        with db:
            catalog.ingest(db, root, t, EMPTY)
        row, = catalog.search(db, "Soup")
        assert row["menu_status"] == "partial" and row["ordering_status"] == "pickup_unverified"
        assert row["availability_note"] == "pickup unverified; sold out"
        assert check_catalog(db, read(w.root / "campaign.json")) == 0
        assert not (p / "partial.json").exists()
