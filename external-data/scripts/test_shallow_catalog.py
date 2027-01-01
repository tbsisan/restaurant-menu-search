import csv
import hashlib
import json
from contextlib import closing

import pytest

import shallow_catalog as catalog
from shallow_harvest import evidence


@pytest.fixture
def db(tmp_path):
    with closing(catalog.connect(tmp_path / "db.sqlite", create=True)) as db:
        yield db


TARGET = dict(canonical_id="dr-test", name="Cafe", city="Detroit", street="1 Fort", latitude=42,
              longitude=-83, provider="doordash", url="https://www.doordash.com/store/test-123/?pickup=true")
EMPTY = set(), set()


def publish(root, target=TARGET, *, name="Almond chicken", date="2026-12-30", catalog_only=False):
    folder = root / target["provider"] / target["canonical_id"]
    folder.mkdir(parents=True)
    (folder / "raw").write_text(name)
    doc = dict(target=target, scope="pickup_inventory", raw_path="raw", raw_sha256=evidence(folder, "raw"),
               finished_at=date + "T00:01:00Z", inventory_complete=True,
               restaurant={"name": "Listed Cafe", "rating": 4.8},
               items=[dict(name=name, description="Toasted sesame", price_text="$7+", item_id="abc",
                           sections=["Specials"], like_percent=85, is_sold_out=True)])
    if catalog_only:
        doc.update(scope="catalog_only", order_mode="catalog_only", ordering_status="ordering_unavailable",
                   order_mode_verified=False, ordering_notice="Not accepting orders")
        doc["items"][0].update(ordering_status="ordering_unavailable", available=False)
    (folder / "menu.json").write_text(json.dumps(doc))
    return folder


def test_search_and_export_merge_history_and_preserve_provider_metadata(tmp_path, db):
    bm = dict(TARGET, provider="beyondmenu", url="https://www.beyondmenu.com/500/city/cafe.aspx")
    publish(tmp_path / "new", name="=Chicken curry")
    publish(tmp_path / "old", date="2026-12-29")
    publish(tmp_path / "old", bm, catalog_only=True)
    for root, target in [("new", TARGET), ("old", TARGET), ("old", bm)] * 2:
        with db:
            catalog.ingest(db, tmp_path / root, target, EMPTY)
    assert db.execute("SELECT count(*) FROM visits").fetchone()[0] == 3
    assert db.execute("SELECT count(*) FROM items").fetchone()[0] == 3
    assert len(list(catalog.search(db, 'chick'))) == 2
    row, = catalog.search(db, "chicken curry")
    assert row["provider_name"] == "Listed Cafe"
    assert row["displayed_price"] == "$7+"
    assert row["availability_note"] == "sold out"
    assert json.loads(row["item_json"])["like_percent"] == 85
    row, = catalog.search(db, "almond chicken")
    assert row["ordering_status"] == "ordering_unavailable"
    assert row["menu_status"] == "catalog_only"
    assert "unavailable" in row["availability_note"]
    dest = tmp_path / "dishes.csv"
    catalog.export(db, dest)
    with dest.open(encoding="utf-8-sig") as f:
        assert sorted(r["dish"] for r in csv.DictReader(f)) == ["'=Chicken curry", "Almond chicken"]
    with pytest.raises(FileExistsError):
        catalog.export(db, dest)


def test_reviewed_pickup_prices_are_rebuildable_and_scoped_to_exact_capture(tmp_path, db, monkeypatch):
    target = dict(TARGET, provider="grubhub", store_id="12", url="https://www.grubhub.com/restaurant/cafe/12")
    drink = dict(section="Drinks", item_id="33", name="Latte", price_text="$6.65+", raw_text="Latte $6.65+")
    other = dict(drink, section="Specials", price_text="$5.95+", raw_text="Latte $5.95+")
    partial = dict(target=target, source_url=target["url"], scope="pickup_inventory", captured_at="2026-12-31T01:00:00Z",
                   items=[drink, other], inventory_complete=False, order_mode="pickup", order_mode_verified=True,
                   ordering_status="pickup_verified", raw_sha256="original", raw_path="original.json")
    fresh = dict(partial, inventory_complete=True, captured_at="2026-12-31T13:00:00Z", raw_sha256="retry",
                 items=[dict(other, section="Drinks"), dict(other, price_text="$5.95"), dict(drink, item_id="44")])
    menu = tmp_path / "menu.json"
    menu.write_text(json.dumps(fresh))
    changes = [["Drinks", "33", "Latte", "$6.65+", "$5.95+"]]
    review = dict(canonical_id=target["canonical_id"], store_id="12", pickup_menu=menu.name,
                  pickup_menu_sha256=hashlib.sha256(menu.read_bytes()).hexdigest(), rows=1,
                  changes_sha256=hashlib.sha256(json.dumps(changes).encode()).hexdigest())
    reviews = tmp_path / "reviews.json"
    reviews.write_text(json.dumps({"original": review}))
    monkeypatch.setattr(catalog, "PRICE_REVIEWS", reviews)
    monkeypatch.setattr(catalog.resolver, "DEFAULT_RAW_UNTRACKED", tmp_path)
    monkeypatch.setattr(catalog, "_report_inventory", lambda *_, **kwargs: (None, partial, [], []))
    for _ in range(2):
        assert catalog.ingest(db, tmp_path, target, EMPTY) == "partial"
    results = list(catalog.search(db, "latte"))
    assert len(results) == 2 and {r["displayed_price"] for r in results} == {"$5.95+"}
    assert all(json.loads(r["item_json"])["raw_text"] == "Latte $5.95+" for r in results)
    meta = json.loads(db.execute("SELECT metadata_json FROM visits").fetchone()[0])
    assert meta["price_correction"]["captured_at"] == fresh["captured_at"]
    assert drink["price_text"] == "$6.65+"
    untouched = dict(partial, raw_sha256="unrelated")
    assert catalog.reviewed_pickup_prices(target, untouched) is untouched
    with pytest.raises(ValueError, match="branch and mode"):
        catalog.reviewed_pickup_prices(target, dict(partial, order_mode="delivery"))
    with pytest.raises(ValueError, match="reviewed placements"):
        catalog.reviewed_pickup_prices(target, dict(partial, items=[dict(drink, item_id="99")]))
    menu.write_text("{}")
    with pytest.raises(ValueError, match="menu changed"):
        catalog.reviewed_pickup_prices(target, partial)


def test_tampered_publication_rolls_back_whole_import(tmp_path, db):
    publish(tmp_path / "ok")
    bad = publish(tmp_path / "bad")
    (bad / "raw").write_text("altered")
    with pytest.raises(ValueError, match="Unvalidated"), db:
        catalog.ingest(db, tmp_path / "ok", TARGET, EMPTY)
        catalog.ingest(db, tmp_path / "bad", TARGET, EMPTY)
    assert not list(db.execute("SELECT * FROM visits"))
    assert not list(catalog.search(db, "chicken"))


def test_refuse_sealed_branch_or_listing_and_mismatched_target(tmp_path, db):
    publish(tmp_path)
    for sealed in [({"dr-test"}, set()), (set(), {catalog.listing_key(
            "doordash", "https://www.doordash.com/en/store/other-123/456/")})]:
        with pytest.raises(ValueError, match="blind-test"):
            catalog.ingest(db, tmp_path, TARGET, sealed)
    with pytest.raises(ValueError, match="Unvalidated"):
        catalog.ingest(db, tmp_path, dict(TARGET, name="Other"), EMPTY)
    with pytest.raises(ValueError, match="disagrees"):
        catalog.ingest(db, tmp_path, TARGET, EMPTY, expected=dict(status="complete", menu_rows=3))


def test_failure_and_pending_attempt_are_not_menus(tmp_path, db):
    assert catalog.ingest(db, tmp_path, TARGET, EMPTY) == "pending"
    folder = tmp_path / "doordash/dr-test/attempts/a"
    folder.mkdir(parents=True)
    (folder / "result.json").write_text(json.dumps(dict(target=TARGET, status="failed",
                      failure_kind="challenge_timeout", finished_at="2026-12-31T00:00:00Z")))
    assert catalog.ingest(db, tmp_path, TARGET, EMPTY) == "failed"
    assert not list(db.execute("SELECT * FROM dishes"))
    publish(tmp_path / "earlier")
    catalog.ingest(db, tmp_path / "earlier", TARGET, EMPTY)
    assert len(list(catalog.search(db, "almond"))) == 1
    assert db.execute("SELECT failure_kind FROM visits ORDER BY observed_at DESC").fetchone()[0] == "challenge_timeout"


def test_import_run_rechecks_receipts_and_rejects_shared_menu_alias(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog, "blind_set", lambda: EMPTY)
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text(json.dumps(TARGET))
    root = tmp_path / "shallow"
    publish(root)
    args = ["--db", str(tmp_path / "catalog.sqlite"), "import-run", "--manifest", str(manifest),
            "--root", str(root)]
    catalog.main(args)
    catalog.main(args)
    other = dict(TARGET, canonical_id="dr-other", url="https://www.doordash.com/store/alias-123/?pickup=true")
    publish(root, other)
    manifest.write_text(json.dumps(other))
    with pytest.raises(ValueError, match="another location"):
        catalog.main(args)
    with closing(catalog.connect(tmp_path / "catalog.sqlite")) as db:
        assert db.execute("SELECT count(*) FROM visits").fetchone()[0] == 1
        row, = catalog.search(db, "toast")
        assert row["restaurant"] == TARGET["name"]
        catalog.export(db, tmp_path / "export.csv")
        with (tmp_path / "export.csv").open(encoding="utf-8-sig") as f:
            dish, = csv.DictReader(f)
        assert dish["restaurant_rating"] == "4.8" and dish["like_percent"] == "85"


@pytest.mark.parametrize("signal", ["hours", "modal"])
def test_preserve_closed_observation_on_valid_menu(tmp_path, db, signal):
    folder = publish(tmp_path)
    if signal == "hours":
        doc = json.loads((folder / "menu.json").read_text())
        (folder / "menu.json").write_text(json.dumps(dict(doc, hours="Closed")))
    else:
        (folder / "worker.log").write_text("dismissed closed-store modal")
    catalog.ingest(db, tmp_path, TARGET, EMPTY)
    row, = catalog.search(db, "almond")
    assert row["availability_note"] == "closed at observation; sold out"
    assert row["ordering_status"] == "pickup_verified"
    assert row["menu_status"] == "complete"
