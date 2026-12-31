"""Prepared menu eligibility is independent of discovery and storefront closure."""
from contextlib import closing
import csv
from datetime import date
import json
from unittest.mock import Mock

import pytest

import menu_harvest_orchestrator_core as core
import plan_downriver_harvest_queue as direct
import plan_shallow_campaign as planner
from plan_shallow_pilot import target_for
import prepared_food_reviews as food
from shallow_batches import Campaign, Selection, preview
import shallow_catalog as catalog
import supervise_shallow_campaign as runner
from test_plan_downriver_harvest_queue import _make_venue
from test_plan_shallow_campaign import EMPTY, INDEXES, venue
from test_shallow_campaign import listing, workers, write_plan
from test_shallow_dashboard import snapshot


@pytest.fixture
def hold(tmp_path, monkeypatch):
    # Keep this scenario stable after a real branch starts offering prepared food.
    path = tmp_path / "reviews.json"
    row = dict(name="The Mini-Mart", street="100 West Oak Avenue", city="Taylor",
               canonical_id="dr-original", reviewed="2026-12-31", next_review="2027-03-31",
               evidence="Sandwiches in store only", decision="hold",
               listings={"grubhub": "https://www.grubhub.com/restaurant/market/901",
                         "doordash": "https://www.doordash.com/convenience/store/902/"})
    path.write_text(json.dumps([row]))
    monkeypatch.setattr(food, "REVIEWS", path)
    food.reviews.cache_clear()
    yield row
    food.reviews.cache_clear()


def test_register_is_valid_and_only_holds_suppress_storefronts():
    for row in food.reviews()[0]:
        for provider, url in row["listings"].items():
            assert food.on_hold(dict(provider=provider, url=url)) == (row["decision"] == "hold")


def test_hold_survives_rediscovery_without_excluding_neighbors(hold):
    assert food.on_hold(dict(canonical_id="dr-original"))
    assert food.on_hold(dict(provider="grubhub", url="https://www.grubhub.com/restaurant/new-slug/901?x=y"))
    assert food.on_hold(dict(provider="doordash", url="https://www.doordash.com/store/market-902/"))
    assert food.on_hold(dict(provider="grubhub", store_id=901))
    assert not food.on_hold(dict(provider="doordash", store_id="901"))
    branch = dict(canonical_name="THE MINI MART", street_address="100 W Oak Ave", city="Taylor")
    assert food.on_hold(branch)
    assert not food.on_hold(dict(branch, canonical_name="A different restaurant"))
    assert not food.on_hold(dict(branch, street_address="100 W Oak Ave Unit 2"))
    assert not food.on_hold(dict(branch, city="Ecorse"))


def test_new_plans_explain_hold_without_marking_a_scrape_failure(hold, tmp_path):
    row = venue(listing(901, "grubhub"))
    row["ordering_channels"].update(venue(listing(904))["ordering_channels"])
    other = venue(listing(903, "grubhub"))
    other["ordering_channels"]["grubhub"]["discovered_via"] = "registry"
    assert not target_for(row, "doordash")
    assert target_for(other, "grubhub")
    candidates, review = planner.resolve([row, other], INDEXES, EMPTY)
    assert [t["canonical_id"] for t in candidates] == ["dr-903"]
    result = planner.write_plan(tmp_path / "new", candidates, review, [])
    assert result["excluded_rows"] == {food.REASON: 2}
    assert result["location_dispositions"] == {"prepared_food_hold": 1, "breadth": 1}
    assert result["unresolved"] == []
    assert [(r["provider"], r["owner"]) for r in csv.DictReader(
        (tmp_path / "new/excluded.csv").read_text(encoding="utf-8-sig").splitlines())] == [
            ("doordash", ""), ("grubhub", "")]


def test_direct_and_marketplace_planner_respects_hold(hold, tmp_path):
    rows = [_make_venue("dr-" + str(i), "Market", "Taylor",
                        {"grubhub": {"store_url": listing(i, "grubhub")["url"]},
                         "clover": {"store_url": listing(i, "clover")["url"]}}) for i in (901, 903)]
    registry = tmp_path / "registry.jsonl"
    registry.write_text("".join(json.dumps(r) + "\n" for r in rows))
    plan = direct.plan_harvest_queue(registry, cohort_path=tmp_path / "cohort", pds_path=tmp_path / "pds",
        menu_scraping_dir=tmp_path, raw_untracked_dir=tmp_path, artifacts_dir=tmp_path)
    assert [v["canonical_id"] for v in plan["venues"]] == ["dr-903"]


def test_frozen_campaign_skips_primary_and_depth_without_changing_roster(hold, workers):
    w = workers
    held, other = listing(901, "grubhub"), listing(903)
    alt = listing(901, "toast")
    write_plan(w.plan, [held, other], [], [alt])
    before = {p: p.read_bytes() for p in w.plan.iterdir()}
    plan = Campaign(w.plan, EMPTY)
    assert set(plan.listings) == {t["listing_key"] for t in (held, other, alt)}
    assert preview(plan, set(), set(), "depth", 20, requeue={held["listing_key"]})["visits"] == 1
    view = snapshot(w)
    assert view["prepared_food_holds"] == view["planned"] == view["goal"] == view["remaining"] == 1
    assert w.run("--through", "depth") == w.run("--through", "depth") == 0
    assert w.visits() == [("dr-903", "doordash", "complete")]
    assert {p: p.read_bytes() for p in w.plan.iterdir()} == before


def test_hold_added_after_batch_preparation_does_not_dispatch_or_loop(hold, workers):
    w = workers
    # Only the alternative provider's ID identifies this renamed branch.
    t = listing(901, "toast")
    plan = Campaign(write_plan(w.plan, [t], [], [listing(901, "grubhub")]), EMPTY)
    with closing(catalog.connect(w.db)) as conn:
        cp = runner.checkpoint_for(w.root, plan, w.db, conn)
    runner.prepare(w.root, cp, Selection("breadth", [t]), core.default_state())
    assert w.run("--through", "depth", "--max-batches", "2") == 0
    assert w.calls == w.visits() == []
    cp = runner.read(w.root / "campaign.json")
    assert cp["active"] is None and len(cp["batches"]) == 1
    assert cp["batches"][0]["deferred"] == "Prepared food review"


def test_quarterly_review_includes_unregistered_and_new_channels_without_release(hold, tmp_path, monkeypatch):
    registry = tmp_path / "registry.jsonl"
    notify = Mock()
    monkeypatch.setattr(food.subprocess, "run", notify)
    report = tmp_path / "out.csv"
    before = food.recheck_rows(date(2027, 3, 30), registry, tmp_path)
    food.write_report(before, report, notify=True)
    assert len(before) == 2 and not notify.called
    row = venue(listing(901, "grubhub"))
    row["ordering_channels"].update(venue(listing(904, "toast"))["ordering_channels"])
    registry.write_text(json.dumps(row))
    (tmp_path / "grubhub-local-all-stores.jsonl").write_text(
        json.dumps(dict(store_id=901, last_seen_at="2027-03-30", featured_items=[dict(name="Hot sandwich")])))
    due = food.recheck_rows(date(2027, 3, 31), registry, tmp_path)
    food.write_report(due, report, notify=True)
    assert len(due) == 3 and all(r["due"] for r in due)
    assert [r["provider"] for r in due if r["source"] == "new registry listing"] == ["toast"]
    assert "2027-03-30,Hot sandwich" in report.read_text()
    notify.assert_called_once()
    assert food.on_hold(row)


@pytest.fixture
def split_store(hold):
    hold.update(scope="listing")
    kitchen = dict(hold, name="The Mini-Mart Kitchen", decision="listed",
                   listings={"doordash": listing(903)["url"]})
    kitchen.pop("next_review")
    food.REVIEWS.write_text(json.dumps([hold, kitchen]))
    food.reviews.cache_clear()
    retail = dict(listing(901, "grubhub"), canonical_id=hold["canonical_id"])
    meals = dict(listing(903), canonical_id=hold["canonical_id"])
    return retail, meals


def test_listing_hold_spares_the_kitchen_and_its_review(split_store, tmp_path):
    retail, meals = split_store
    row = venue(meals)
    row["ordering_channels"].update(venue(retail)["ordering_channels"])
    for info in row["ordering_channels"].values():
        info["discovered_via"] = "registry"
    assert not food.on_hold(row) and not food.on_hold(meals)
    assert food.on_hold(retail) and food.on_hold(listing(902))
    assert food.on_hold(dict(retail, canonical_id="dr-new"))
    assert not food.on_hold(dict(meals, name="The Mini-Mart", city="Taylor", street="100 W Oak Ave"))
    assert not target_for(row, "grubhub") and target_for(row, "doordash")
    candidates, review = planner.resolve([row], INDEXES, EMPTY)
    assert [t["provider"] for t in candidates] == ["doordash"]
    assert [(t["provider"], t["reason"]) for t in review] == [("grubhub", food.REASON)]
    assert planner.write_plan(tmp_path / "new", candidates, review, [])["location_dispositions"] == {"breadth": 1}
    registry = tmp_path / "registry.jsonl"
    registry.write_text(json.dumps(row))
    checks = food.recheck_rows(date(2027, 3, 31), registry, tmp_path)
    assert len(checks) == 2 and all(c["due"] and c["url"] != meals["url"] for c in checks)


def test_direct_queue_keeps_only_the_kitchen_marketplace(split_store, tmp_path):
    retail, meals = split_store
    row = _make_venue(meals["canonical_id"], "The Mini-Mart", "Taylor",
                      {t["provider"]: {"store_url": t["url"]} for t in (retail, meals, listing(904, "clover"))})
    registry = tmp_path / "registry.jsonl"
    registry.write_text(json.dumps(row))
    plan = direct.plan_harvest_queue(registry, cohort_path=tmp_path / "cohort", pds_path=tmp_path / "pds",
        menu_scraping_dir=tmp_path, raw_untracked_dir=tmp_path, artifacts_dir=tmp_path)
    assert [x["channel"] for x in plan["venues"][0]["big3_channels"]] == ["doordash"]


def test_retail_primary_replaced_by_kitchen_even_on_resume(split_store, workers):
    retail, meals = split_store
    w = workers
    plan = Campaign(write_plan(w.plan, [retail], [], [meals]), EMPTY)
    assert plan.excluded_keys == {retail["listing_key"]} and not plan.food_holds
    assert plan.select(set(), set(), set(), "breadth", 10).targets == [meals]
    assert not plan.select({meals["listing_key"]}, set(), set(), "depth", 10,
                           requeue={retail["listing_key"]}).targets
    view = snapshot(w)
    assert view["prepared_food_held_listings"] == view["goal"] == view["remaining"] == view["planned"] == 1
    with closing(catalog.connect(w.db)) as conn:
        cp = runner.checkpoint_for(w.root, plan, w.db, conn)
    runner.prepare(w.root, cp, Selection("breadth", [retail]), core.default_state())
    assert w.run("--through", "depth") == 0
    assert w.calls == [("doordash", meals["canonical_id"])]
    assert snapshot(w)["remaining"] == 0
