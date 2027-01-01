"""Branch closures, inactive listings and prepared-food holds have different scopes."""
from contextlib import closing
from datetime import date
import json

import menu_harvest_orchestrator_core as core
from master_registry.loaders import DEFAULT_PATHS
from master_registry.matcher import build_master_registry
from master_registry.models import SourceRecord
from marketplace_discovery.models import DiscoveredStore
from marketplace_discovery.storage import DiscoveryStorage
import plan_shallow_campaign as planner
from plan_shallow_pilot import target_for
import prepared_food_reviews as food
from restaurant_status_reviews import retired_target
from shallow_batches import Campaign, Selection, preview
import shallow_catalog as catalog
import supervise_shallow_campaign as runner
from test_plan_shallow_campaign import INDEXES, venue
from test_shallow_campaign import EMPTY, listing, workers, write_plan


def test_old_marketplace_cards_survive_as_history_without_closing_new_tenants():
    def store(sid, name, location):
        street, city, lat, lon = location
        return SourceRecord(key=f"doordash:{sid}", source="doordash", source_id=sid,
                            source_kind="marketplace", name=name, street=street, city=city,
                            lat=lat, lon=lon, closure_status="open",
                            store_url=f"https://www.doordash.com/store/{sid}/")

    ford = ("22444 Ford Rd", "Dearborn Heights", 42.327351, -83.258603)
    eureka = ("13615 Eureka Rd", "Southgate", 42.197835, -83.189061)
    cards = [store("32327459", "Fahem Steakhouse•Charcoal Grill", ford),
             store("49857765", "Brunch Room by Detroit Perk", ford),
             store("2305192", "smoothie island", eureka),
             store("30234389", "Planet Juice", eureka)]
    result = build_master_registry(dict(google=[], marketplaces=cards, overture=[], osm=[],
                                        foursquare=[], hybrids=[]), model_path=DEFAULT_PATHS["branch_model"])
    rows = {r["source_records"][0]["source_id"]: r for r in result["canonical_venues"]}
    for sid, status in [("32327459", "permanently_closed"), ("2305192", "inactive_on_platform")]:
        old = rows[sid]
        assert old["operating_status"] == old["status_review"]["status"] == status
        assert old["evidence_tier"] == "tier4_closed_or_inactive"
        assert not old["ordering_channels"] and not old["harvest_priority_order"]
        assert old["inactive_ordering_channels"]["doordash"]["store_id"] == sid
        assert old["per_source_closure"]["doordash"]["status"] == "open"
    for sid in ("49857765", "30234389"):
        assert rows[sid]["operating_status"] == "active"
        assert rows[sid]["ordering_channels"]["doordash"]["store_id"] == sid
        assert not rows[sid]["co_located_group_id"]


def test_reviewed_temporary_closure_preserves_marketplace_evidence_and_branch_scope():
    sid = "ad150646-1eff-513d-9fe9-e1c5f7190cbc"
    live = SourceRecord(key="ubereats:" + sid, source="ubereats", source_id=sid,
                        source_kind="marketplace", name="Vyyybe Bistro",
                        street="722 Southfield Rd", city="Lincoln Park", lat=42.25, lon=-83.18,
                        closure_status="open", store_url="https://www.ubereats.com/store/vyyybe-bistro/")
    result = build_master_registry(dict(google=[], marketplaces=[live], overture=[], osm=[],
                                        foursquare=[], hybrids=[]), model_path=DEFAULT_PATHS["branch_model"])
    row, = result["canonical_venues"]
    assert row["operating_status"] == row["status_review"]["status"] == "temporarily_closed"
    assert row["per_source_closure"]["ubereats"]["status"] == "open"
    assert row["inactive_ordering_channels"]["ubereats"]["store_id"] == sid
    assert not row["ordering_channels"] and not row["harvest_priority_order"]
    branch = dict(listing(42), name="Vyyyb Bistro & Lounge", canonical_id="dr-71af2489db8e")
    assert retired_target(branch)["status"] == "temporarily_closed"
    assert not retired_target(dict(branch, name="Different Business"))
    romulus = dict(listing(43), name="Big Boy", canonical_id="dr-5b43cea9d50f")
    assert retired_target(romulus)["status"] == "permanently_closed"
    assert not retired_target(dict(romulus, canonical_id="dr-different-branch"))


def test_review_scope_and_quarterly_list(tmp_path):
    former = dict(listing(2305192), name="Smoothie Island", canonical_id="dr-0fafdd710d30")
    assert retired_target(former)["possible_successor"]["name"] == "Planet Juice"
    assert not retired_target(dict(former, store_id="30234389"))
    assert not retired_target(dict(former, name="Planet Juice"))
    assert not retired_target(dict(former, provider="grubhub"))
    assert retired_target(dict(listing(42, "toast"), name="Fahem Steakhouse",
                               canonical_id="dr-49499168b9b3"))["status"] == "permanently_closed"
    due = food.recheck_rows(date(2027, 3, 31), tmp_path / "missing", tmp_path)
    assert all(r["name"] not in {"Fahem Steakhouse•Charcoal Grill", "Smoothie Island"} for r in due)
    assert any(r["name"] == "Ecorse Market" and r["due"] for r in due)
    assert food.on_hold(listing(48725021)) and not food.on_hold(listing(30234389))


def test_redundant_listing_does_not_retire_the_live_sheeba_or_other_providers():
    duplicate = dict(name="Sheeba restaurants", canonical_id="dr-38bac9d883cb",
                     provider="ubereats", store_id="9acda491-f371-4682-a9ac-63034255ef33")
    review = retired_target(duplicate)
    assert review["reason"] == "redundant_listing"
    assert review["status"] == "inactive_on_platform"
    live = review["duplicate_of"]
    assert live["canonical_id"] == "dr-9a6e1d4b2cf0"
    assert live["source_key"] == "ubereats:97590227-d0b1-5a6a-82aa-6b8517e39a58"
    assert not retired_target(dict(duplicate, store_id=live["source_key"].split(":")[1]))
    assert not retired_target(dict(duplicate, provider="doordash", store_id="835633"))
    assert not retired_target(dict(duplicate, canonical_id=live["canonical_id"], name=live["name"],
                                   store_id=live["source_key"].split(":")[1]))


def test_mod_fresh_closure_preserves_other_tenants_and_other_branches():
    branch = dict(name="MOD Fresh", canonical_id="dr-1e9e3597b64a", provider="doordash", store_id="27702738")
    assert retired_target(branch)["status"] == "permanently_closed"
    assert retired_target(dict(branch, provider="toast", store_id="other"))
    assert not retired_target(dict(branch, name="MOD Pizza"))
    assert not retired_target(dict(branch, canonical_id="other", store_id="another"))


def test_dearborn_mrbeast_closure_does_not_retire_other_branches():
    branch = dict(name="MrBeast Burger", canonical_id="dr-4deb28e88c09", provider="ubereats",
                  store_id="a31d726a-d83a-59f0-a275-99190b7d9a32")
    assert retired_target(branch)["status"] == "permanently_closed"
    for other in ("dr-074946876915", "dr-6e2796814b4f", "dr-a5f0da0b5ce5", "dr-18a40c80cb14"):
        assert not retired_target(dict(branch, canonical_id=other, provider="doordash", store_id=None))


def test_florist_stays_out_of_discovery_on_new_and_resumed_sweeps(tmp_path):
    params = dict(raw_dir=tmp_path/"raw", derived_dir=tmp_path/"derived", output_prefix="garden-city",
                  platform="grubhub", address="Garden City, MI", route_id="fixture")
    store = DiscoveryStorage(**params)
    store.load_or_init(resume=False)
    record = dict(platform="grubhub", name="A Budding Florist", street_address="271 Inkster Road",
                  primary_vertical_ids=["FLOWERS"], business_vertical_id="FLOWERS",
                  city="Garden City", is_restaurant=True, classification_reason="merchant_types_empty")
    florist = DiscoveredStore(store_id="11999952", **record)
    assert store.upsert_stores([florist]) == (1, 0)
    assert store.upsert_stores([florist]) == (0, 0)
    assert store.upsert_stores([DiscoveredStore(store_id="new-id", **record)]) == (1, 0)
    assert store.upsert_stores([DiscoveredStore(store_id="cafe", **dict(record, name="New Cafe"))]) == (1, 1)
    store.save_checkpoint()
    resumed = DiscoveryStorage(**params)
    resumed.load_or_init(resume=True)
    assert resumed.state["stores"]["11999952"]["is_restaurant"]  # original provider classification
    assert resumed.counts()["restaurants"] == 1 and resumed.counts()["non_restaurants"] == 2
    resumed.export_derived()
    all_rows = list(map(json.loads, (tmp_path/"derived/garden-city-all-stores.jsonl").read_text().splitlines()))
    assert len(all_rows) == 3
    assert all(not r["is_restaurant"] and r["classification_reason"] == "reviewed_non_restaurant"
               and not r["hybrid_food_counter_candidate"] for r in all_rows if r["store_id"] != "cafe")
    assert json.loads((tmp_path/"derived/garden-city-restaurants.jsonl").read_text())["store_id"] == "cafe"


def test_florist_exclusion_is_distinct_from_closure_and_scoped_to_the_business():
    old = dict(name="A Budding Florist", canonical_id="dr-3c0d7ac5b2ae", provider="grubhub", store_id="11999952")
    assert retired_target(old)["status"] == "non_restaurant"
    fresh = dict(old, provider="ubereats", store_id="new", canonical_id="new",
                 street="271 Inkster Road", city="Garden City")
    assert retired_target(fresh)["status"] == "non_restaurant"
    for change in (dict(city="Taylor"), dict(street="271 Inkster Rd Ste B"), dict(name="A Budding Cafe")):
        assert not retired_target(dict(fresh, **change))
    row = SourceRecord(key="grubhub:11999952", source="grubhub", source_id="11999952",
                       source_kind="marketplace", name=old["name"], street=fresh["street"], city=fresh["city"],
                       lat=42.313286, lon=-83.311356, closure_status="open",
                       store_url="https://www.grubhub.com/restaurant/a-budding-florist/11999952")
    result = build_master_registry(dict(google=[], marketplaces=[row], overture=[], osm=[],
                                        foursquare=[], hybrids=[]), model_path=DEFAULT_PATHS["branch_model"])
    venue, = result["canonical_venues"]
    assert venue["operating_status"] == "active"
    assert venue["evidence_tier"] == "tier4_non_restaurant_retail"
    assert venue["status_review"]["status"] == "non_restaurant"
    assert not venue["ordering_channels"] and not venue["harvest_priority_order"]


def test_unreviewed_flower_shop_in_old_export_is_flagged_and_stays_eligible():
    record = SourceRecord(key="grubhub:56", source="grubhub", source_id="56",
                          source_kind="marketplace", name="Example Flowers", street="12 Main St", city="Taylor",
                          lat=42.2412, lon=-83.2565, closure_status="open",
                          store_url="https://www.grubhub.com/restaurant/example-flowers/56",
                          extra={"business_vertical_id": "FLOWERS,GROCERY_ITEMS",
                                 "classification_reason": "merchant_types_empty"})
    result = build_master_registry(dict(google=[], marketplaces=[record], overture=[], osm=[],
                                        foursquare=[], hybrids=[]), model_path=DEFAULT_PATHS["branch_model"])
    venue, = result["canonical_venues"]
    assert venue["ordering_channels"]["grubhub"]["review_flags"] == ["review_flower_merchant"]
    targets, _ = planner.resolve([venue], INDEXES, EMPTY)
    assert len(targets) == 1 and "review_flower_merchant" in targets[0]["review_flags"]


def test_old_plans_skip_closed_branch_even_when_prepared_before_review(workers):
    w = workers
    old = dict(listing(32327459), name="Fahem Steakhouse")
    row = venue(old)
    targets, review = planner.resolve([row], INDEXES, EMPTY)
    assert not targets and review[0]["reason"] == "permanently_closed"
    assert target_for(row, "doordash") is None
    plan = Campaign(write_plan(w.plan, [old]), EMPTY)
    projected = preview(plan, set(), set(), "depth", 10, requeue={old["listing_key"]})
    assert projected["visits"] == projected["prepared_food_holds"] == 0
    assert projected["retired_listings"] == 1
    with closing(catalog.connect(w.db)) as conn:
        cp = runner.checkpoint_for(w.root, plan, w.db, conn)
    runner.prepare(w.root, cp, Selection("breadth", [old]), core.default_state())
    assert w.run("--through", "depth", "--max-batches", "2") == 0
    assert not w.calls and not w.visits()
    assert runner.read(w.root / "campaign.json")["batches"][0]["deferred"] == "Retired listing"
