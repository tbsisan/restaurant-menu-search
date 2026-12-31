"""Partial menus must never manufacture a pickup claim or a successful scrape."""
from contextlib import closing

import shallow_catalog as catalog
import shallow_harvest as harvest
from shallow_partial import select_rows, verified_subset
from test_shallow_campaign import EMPTY, workers, listing, write_plan
from supervise_shallow_campaign import check_catalog, read


def test_withhold_both_disputed_prices_and_unobserved_rows():
    soup = dict(section="Lunch", item_id="1", name="Soup", price_text="$6")
    special = dict(soup, section="Specials", price_text="$5")
    taco = dict(soup, name="Taco", item_id="2", price_text="$4+")
    items = [soup, dict(soup, price_text="$7"), special, taco, taco,
             dict(soup, item_id="3", price_text=None), dict(soup, item_id="4", name=" "),
             dict(soup, item_id="5")]
    result = select_rows(dict(inventory_complete=False, items=items), lambda i: i["item_id"] != "5")
    assert result["items"] == [special, taco]
    assert result["excluded_rows"] == dict(conflicting_labels=2, missing_fields=2, not_observed=1, repeat=1)
    assert not select_rows(dict(inventory_complete=False, items=items[:2]))


def test_production_partial_receipt_does_not_masquerade_as_complete(workers):
    w = workers
    target = listing(42)
    write_plan(w.plan, [target])
    w.outcomes[("doordash", "dr-42")] = "menu_scroll_stalled"

    def capture(root, state):
        p = root / "shallow/doordash/dr-42/attempts/id-1"
        receipt = read(p / "result.json")
        (p / "raw.json").write_text("{}")
        doc = dict(items=[dict(name="Pizza", item_id="1", price_text="$8+"),
                          dict(name="Unpriced", item_id="2", price_text=None)],
                   inventory_complete=False, raw_path="raw.json", partial_items_verified=True,
                   source_url=target["url"])
        assert not harvest.publish(p, target, doc, 12, receipt["finished_at"])
        receipt.update(status="incomplete", metrics=dict(placements=2, partial_sha256=harvest.evidence(p, "partial.json")))
        harvest.atomic_json(p / "result.json", receipt)

    w.after = capture
    assert w.run("--max-batches", "1") == 0
    assert w.visits() == [("dr-42", "doordash", "partial")]
    cp = read(w.root / "campaign.json")
    assert cp["batches"][0]["outcomes"] == {"partial": 1}
    batch = w.root / "batch-0001"
    p = batch / "shallow/doordash/dr-42/attempts/id-1"
    receipt = read(p / "result.json")
    assert receipt["status"] == "incomplete"
    assert not (p.parent.parent / "menu.json").exists()
    with closing(catalog.connect(w.db, writable=True)) as db:
        with db:
            assert catalog.ingest(db, batch / "shallow", target, EMPTY) == "partial"
        assert check_catalog(db, cp) == 0
        row, = db.execute("SELECT * FROM dishes")
        assert row["menu_status"] == "partial" and row["dish"] == "Pizza" and row["displayed_price"] == "$8+"
        assert "toast" not in row["review_flags"]
    assert not verified_subset(target, p, dict(receipt, status="failed"))
    assert not verified_subset(target, p, dict(receipt, metrics={}))
    assert not verified_subset(target, p, dict(receipt, failure_kind="challenge_timeout"))
    path = p / "partial.json"
    original = path.read_bytes()
    path.write_bytes(original + b" ")
    assert not verified_subset(target, p, receipt)
    path.write_bytes(original)
    (p / "raw.json").write_text("altered")
    assert not verified_subset(target, p, receipt)
