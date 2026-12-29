"""Offline regression checks for the registry's ordering provider evidence."""
import json
import pytest

from master_registry.discovery import attach_history, maps_checks, merge_discovery
from master_registry.loaders import load_google_records
from master_registry.models import SourceRecord


def write(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj) + "\n", encoding="utf-8")
    return path


def maps_run(tmp_path, suffix, **record):
    lid = record.pop("lid", "one")
    return write(tmp_path / ("google-maps-provider-discovery" + suffix) / "results" / "result.json", {
        "listing": {"id": lid},
        "record": {"source_id": lid, "result": "no_chooser", **record},
    })


def load(tmp_path, **extra):
    return load_google_records({
        "google": write(tmp_path / "catalog.jsonl", {
            "listing_id": "one", "point": [42.2, -83.2], "name": "Cafe", "address": "12 Main St, Taylor, MI",
        }),
        "google_maps_cleaned": write(tmp_path / "cleaned.jsonl", {
            "listing_id": "one", "providers": ["Clover"], "outcome": "no_chooser",
        }),
        "google_fleet_results": tmp_path / "google-maps-provider-discovery" / "results",
        **extra,
    })[0]


def test_reruns_merge_and_keep_branch_specific_evidence(tmp_path):
    maps_run(tmp_path, "")
    maps_run(tmp_path, "-followup", providers=["Owner"], platforms=["Owner", "Grubhub"],
             provider_sources={"Owner": [{"method": "merchant_website", "query": "Cafe Taylor order",
                                          "target_url": "https://cafe.example/menu?sessionid=x"}]})
    maps_run(tmp_path, "-20261225", checked_at="2026-12-25", result="resolution_failed")
    maps_run(tmp_path, "-other", lid="two", providers=["BeyondMenu"])
    m = load(tmp_path)
    assert m.closure_status == "open"
    assert "clover" in m.maps_fleet_providers
    channels = {}
    checks = merge_discovery([m], channels, {})
    assert len(checks) == 3
    assert set(channels) == {"owner"}
    assert channels["owner"]["store_url"] == "https://cafe.example/menu"
    assert any(f.get("query") == "Cafe Taylor order" for c in checks for f in c["findings"])
    assert any(f.get("review") == "platform_mention" for c in checks for f in c["findings"])


def test_marketplace_authority_and_non_ordering_results(tmp_path):
    maps_run(tmp_path, "", providers=["DoorDash", "Postmates", "Slice", "Toast"], provider_sources={
        "DoorDash": [{"method": "google_chooser", "target_url": "https://www.doordash.com/store/wrong-987/"}],
        "Slice": [{"method": "google_organic_result", "identity": "provider_url_address"}],
        "Toast": [{"method": "google_organic_result", "target_url": "https://www.toasttab.com/local/place"}],
    })
    m = load(tmp_path)
    channels = {"doordash": {"store_id": "123", "store_url": None, "discovered_via": "marketplace_discovery"}}
    checks = merge_discovery([m], channels, {"ubereats": {}})
    assert list(channels) == ["doordash"]
    assert not channels["doordash"]["store_url"]
    assert {f["review"] for f in checks[0]["findings"]} == {
        "different_store_id", "inactive_marketplace", "unrelated_embedded_url", "unverified_destination",
    }
    assert "review" not in m.discovery_checks[0]["findings"][0]


def test_branch_review_and_conflicting_receipts(tmp_path):
    maps_run(tmp_path, "", providers=["Wix", "Owner"])
    reviews = write(tmp_path / "reviews.json", [
        {"listing_id": "one", "restaurant": "Cafe", "address": "12 Main St, Taylor, MI",
         "provider": "wix", "hold": "wrong business"},
        {"listing_id": "one", "restaurant": "Cafe", "address": "12 Main St, Taylor, MI",
         "provider": "Owner", "ordering_url": "https://cafe.example/menu",
         "verified_on": "2026-12-23", "location_id": "branch-4"},
    ])
    m = load(tmp_path, provider_reviews=reviews)
    channels = {}
    merge_discovery([m], channels, {})
    assert list(channels) == ["owner"]
    assert channels["owner"]["store_id"] == "branch-4"
    path = maps_run(tmp_path, "-later", source_id="wrong")
    with pytest.raises(ValueError, match="Inconsistent Google listing"):
        maps_checks(path.parents[2] / "google-maps-provider-discovery" / "results")


def test_historical_links_are_keyed_by_catalog_and_id(tmp_path):
    path = write(tmp_path / "state.jsonl", {"name": "Cafe", "osm_id": "1", "result": "no_chooser",
                                         "pos": "Clover", "pos_url": "https://www.clover.com/online-ordering/cafe"})
    matches = [SourceRecord(key, source, "spatial", sid, "Cafe")
               for key, source, sid in [("osm:node/1", "osm", "node/1"), ("overture:1", "overture", "1")]]
    attach_history(matches, path)
    assert not matches[1].discovery_checks
    channels = {}
    checks = merge_discovery(matches, channels, {})
    assert not channels
    assert checks[0]["findings"][0]["review"] == "historical_branch_only"
    matches.append(SourceRecord("google:cafe", "google", "spatial", "cafe", "Cafe", closure_status="open"))
    merge_discovery(matches, channels, {})
    assert channels["clover"]["store_url"].endswith("/cafe")



def test_sibling_store_and_mixed_outcomes(tmp_path):
    maps_run(tmp_path, "", result="pickup_chooser", providers=["DoorDash", "ChowNow Local"],
             provider_sources={"DoorDash": [{"method": "google_organic_result",
                 "identity": "organic_result_address", "target_url": "https://www.doordash.com/store/pizza-42/"}]})
    maps_run(tmp_path, "-other", result="permanently_closed", providers=["Square"])
    primary = tmp_path / "google-maps-provider-discovery"
    recheck = primary.with_name("google-maps-provider-misses-recheck-20261213")
    write(recheck / "results" / "one.json", {
        "listing": {"id": "one"}, "record": {"result": "no_chooser", "providers": ["Toast"],
            "provider_sources": {"Toast": [{"method": "merchant_website",
                "target_url": "https://order.toasttab.com/online/cafe-804-main-st"}]}},
    })
    m = load(tmp_path)
    channels = {}
    checks = merge_discovery([m], channels, {}, {("doordash", "42")})
    assert len(checks) == 3
    assert set(channels) == {"chownow"}
    assert {f["review"] for c in checks for f in c["findings"] if "review" in f} == {
        "store_on_another_branch", "different_street_number", "permanently_closed",
    }


def test_union_is_order_independent_and_keeps_the_marketplace_url(tmp_path):
    for suffix, date, name in [("-first", "2026-12-19", "fresh"), ("-last", "2026-12-03", "old")]:
        maps_run(tmp_path, suffix, checked_at=date, providers=["Owner", "DoorDash"],
                 pos="Owner", pos_url=f"https://{name}.example/menu",
                 doordash_url="https://www.doordash.com/store/alias-123/")
    m = load(tmp_path)
    results = []
    for _ in range(2):
        channels = {"doordash": {"store_id": "123", "store_url": "https://www.doordash.com/store/123/",
                                 "discovered_via": "marketplace_discovery"}}
        checks = merge_discovery([m], channels, {})
        assert channels["owner"]["store_url"] == "https://fresh.example/menu"
        assert channels["doordash"]["store_url"].endswith("/store/123/")
        assert channels["doordash"]["corroborated_by_maps_fleet"]
        results.append((channels, checks))
        m.discovery_checks.reverse()
    assert results[0] == results[1]



def test_retail_remains_review_only_and_failed_checks_are_retained(tmp_path):
    maps_run(tmp_path, "", providers=["DoorDash"], doordash_url="https://doordash.com/store/shop-123/")
    maps_run(tmp_path, "-retry", result="resolution_failed")
    m = load(tmp_path)
    channels = {}
    history = merge_discovery([m], channels, {}, retail_only=True)
    assert not channels
    assert len(history) == 2
    assert next(f for c in history for f in c["findings"])["review"] == "retail_without_food_counter"


def test_new_catalog_evidence_survives_old_website_and_store_id_conflicts(tmp_path):
    maps_run(tmp_path, "", result="pickup_chooser", providers=["Clover"])
    m = load(tmp_path)
    channels = {"clover": {"store_id": "catalog-id", "store_url": "https://www.clover.com/online-ordering/cafe",
                           "discovered_via": "marketplace_discovery"}}
    m.discovery_checks.append({"checked_at": "2026-12-29", "receipt": "confirmation",
                               "outcome": "confirmed", "findings": [
        {"channel": "clover", "method": "verified_branch", "location_id": "other-id",
         "url": "https://www.clover.com/online-ordering/other"},
    ]})
    merge_discovery([m], channels, {})
    assert channels["clover"]["store_id"] == "catalog-id"
    assert channels["clover"]["store_url"].endswith("/cafe")


@pytest.mark.parametrize(("address", "page_id", "accepted"), [
    ("12 Main St, Taylor, MI 48180", "one", True),
    ("12 Main St, Chicago, IL 60639", "one", False),
    ("12 Main St, Taylor, MI 48180", "other", False),
])
def test_hostname_search_needs_local_address_on_the_same_listing(tmp_path, address, page_id, accepted):
    receipt = maps_run(tmp_path, "-followup", providers=["Owner"], provider_sources={
        "Owner": [{"method": "merchant_website", "website_found_via": "search_result_hostname",
                   "target_url": "https://cafe.example/menu"}],
    })
    ref = "jobs/100-first-party"
    data = json.loads(receipt.read_text())
    data["listing"].update(street="12 Main Street", city="Taylor")
    write(receipt, {**data, "evidence": [ref]})
    folder = receipt.parents[1] / ref
    write(folder / "evidence.json", {"listing_id": page_id})
    (folder / "snapshot.txt").write_text(address)
    channels = {}
    checks = merge_discovery([load(tmp_path)], channels, {})
    assert ("owner" in channels) == accepted
    if not accepted:
        assert checks[0]["findings"][0]["review"] == "unverified_merchant_branch"


def test_wrong_toast_address_and_paytronix_directory_remain_review_only(tmp_path):
    maps_run(tmp_path, "", providers=["Toast", "Paytronix"], provider_sources={
        "Toast": [{"method": "google_organic_result", "identity": "organic_result_address",
                   "target_url": "https://order.toasttab.com/online/farmers-club-cafe-267-hwy-65-south"}],
        "Paytronix": [{"method": "merchant_website", "target_url": "https://cafe.orderexperience.net/locations/"}],
    })
    channels = {}
    checks = merge_discovery([load(tmp_path)], channels, {})
    assert not channels
    assert {f["review"] for f in checks[0]["findings"]} == {"different_street_number", "location_directory"}
