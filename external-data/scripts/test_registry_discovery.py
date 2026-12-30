"""Offline regression checks for the registry's ordering provider evidence."""
import csv
import json
import pytest

from build_downriver_master_registry import _write_provider_review
from master_registry.discovery import attach_history, maps_checks, merge_discovery, review_candidates
from master_registry.loaders import load_google_records
from master_registry.matcher import build_master_registry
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


def test_reviewed_marketplace_alias_and_missing_link_are_store_specific(tmp_path):
    g = {"listing_id": "one", "point": [42.329197, -83.153214], "name": "Prime Eats Food Truck",
         "phone": "+13138280894", "address": "9138 Michigan Ave, Detroit, MI 48210"}
    identity = {"listing_id": "one", "restaurant": g["name"], "address": g["address"]}
    url = "https://www.ubereats.com/store/prime-eat-too-llc/MqZ8StTRRdSrBH90M-sXXA"
    sid = "32a67c4a-d4d1-45d4-ab04-7f7433eb175c"
    old = "https://www.grubhub.com/restaurant/old/15638808"
    reviews = [{**identity, "provider": "Uber Eats", "ordering_url": url,
                "catalog_name": "Prime eat too llc", "verified_phone": "3138280894"},
               {**identity, "provider": "Grubhub", "ordering_url": old, "hold": "listing_reported_missing"}]
    paths = {"google": write(tmp_path/"maps.jsonl", g),
             "google_maps_cleaned": write(tmp_path/"cleaned.jsonl", {"listing_id":"one"}),
             "google_fleet_results": tmp_path/"google-maps-provider-discovery"/"results",
             "provider_reviews": write(tmp_path/"reviews.json", reviews)}
    google = load_google_records(paths)
    def resolve(**changes):
        fields = dict(source="ubereats", source_kind="marketplace", source_id=sid, key="ubereats:"+sid,
                      store_url=url, name="Prime eat too llc", lat=42.3292, lon=-83.1532, closure_status="open")
        store = SourceRecord(**{**fields, **changes})
        return build_master_registry({"google":google,"marketplaces":[store]})["canonical_venues"]

    venue, = resolve()
    assert venue["ordering_channels"]["ubereats"]["store_id"] == sid
    assert any(c["url"] == old and c["reasons"] == ["listing_reported_missing"]
               for c in venue["provider_review_candidates"])
    # A stale catalog entry, an alias URL and a bare chooser label must all
    # yield to the branch review. A replacement store can still be selected.
    prior = {"store_id": "15638808", "store_url": old, "discovered_via": "marketplace_discovery"}
    channels, inactive = {"grubhub": prior}, {}
    google[0].discovery_checks.append({
        "checked_at": "2026-12-08", "receipt": "old", "outcome": "pickup_chooser",
        "findings": [{"channel": "grubhub", "method": "reported"},
                     {"channel": "grubhub", "method": "google_chooser", "url": old.replace("/old/", "/alias/")}],
    })
    merge_discovery(google, channels, inactive)
    assert "grubhub" not in channels
    assert inactive["grubhub"] == {**prior, "inactive_signals": ["listing_reported_missing"]}
    assert channels["ubereats"]["store_url"] == url
    replacement = old.replace("15638808", "15638809")
    google[0].discovery_checks.append({
        "checked_at": "2026-12-30", "receipt": "new", "outcome": "confirmed",
        "findings": [{"channel": "grubhub", "method": "verified_branch", "url": replacement}],
    })
    channels = {"grubhub": prior}
    merge_discovery(google, channels, {})
    assert channels["grubhub"]["store_url"] == replacement
    assert len(resolve(phones=frozenset({"3135550145"}))) == 2
    assert len(resolve(street="9123 Michigan Ave")) == 2
    assert len(resolve(name="Prime eat three")) == 2
    write(paths["google"], {**g, "phone":"+13135550145"})
    with pytest.raises(ValueError, match="Stale marketplace identity"):
        load_google_records(paths)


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
        candidate, = review_candidates(checks, channels)
        assert candidate["scope"] == "possible_provider"
        assert candidate["url"] == "https://cafe.example/menu"
    else:
        assert not review_candidates(checks, channels)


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
    assert {c["channel"] for c in review_candidates(checks, channels)} == {"toast", "paytronix"}


def test_suspect_links_survive_rechecks_and_an_accepted_provider(tmp_path):
    for suffix, date in [("", "2026-12-09"), ("-again", "2026-12-10")]:
        maps_run(tmp_path, suffix, checked_at=date, providers=["DoorDash"], provider_sources={
            "DoorDash": [{"method": "google_organic_result",
                          "target_url": f"https://order.online/store/cafe-456?session={date}"},
                         {"method": "google_chooser", "target_url": "https://www.doordash.com/store/cafe-789/"}],
        })
    selected = "https://www.doordash.com/store/cafe-123/"
    channels = {"doordash": {"store_id": "123", "store_url": selected, "discovered_via": "marketplace_discovery"}}
    history = merge_discovery([load(tmp_path)], channels, {})
    candidates = review_candidates(history, channels)
    assert candidates == review_candidates(list(reversed(history)), channels)
    assert all(c["scope"] == "alternate_url" and len(c["receipts"]) == 2 for c in candidates)
    assert {c["url"]: c["reasons"] for c in candidates} == {
        "https://order.online/store/cafe-456": ["unverified_destination"],
        "https://www.doordash.com/store/cafe-789/": ["different_store_id"],
    }
    assert channels["doordash"]["store_url"] == selected
    path = tmp_path / "review.csv"
    _write_provider_review(path, [{
        "canonical_id": "one", "canonical_name": "Cafe", "street_address": "12 Main St", "city": "Taylor",
        "operating_status": "open", "evidence_tier": "tier1_online_ordering",
        "ordering_channels": channels, "provider_review_candidates": candidates,
    }])
    with path.open() as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 2
    assert all(r["last_seen"] == "2026-12-10" and r["selected_url"] == selected for r in rows)
    assert "session" not in path.read_text()


def test_picker_can_identify_provider_without_trusting_destination(tmp_path):
    maps_run(tmp_path, "", providers=["Toast", "Owner", "Slice"], provider_sources={
        "Toast": [{"method": "google_chooser", "target_url": "https://www.toasttab.com/local/place"}],
        "Owner": [{"method": "google_sidebar", "target_url": "https://user:secret@shop.example/"}],
        "Slice": [{"method": "google_sidebar", "target_url": "https://www.google.com/search?q=secret"}],
    })
    channels = {}
    history = merge_discovery([load(tmp_path)], channels, {})
    candidates = {c["channel"]: c for c in review_candidates(history, channels)}
    assert set(channels) == {"toast"} and not channels["toast"]["store_url"]
    assert candidates["toast"]["url"] == "https://www.toasttab.com/local/place"
    assert candidates["toast"]["scope"] == "missing_store_url"
    assert candidates["owner"]["url"] is candidates["slice"]["url"] is None
    assert "secret" not in json.dumps(history)


def test_stronger_evidence_can_select_a_flagged_url_without_losing_its_history(tmp_path):
    link = "https://cafe.example/menu"
    for suffix, method in [("", "google_organic_result"), ("-again", "google_chooser")]:
        maps_run(tmp_path, suffix, providers=["Owner"], provider_sources={
            "Owner": [{"method": method, "target_url": link}],
        })
    channels = {}
    history = merge_discovery([load(tmp_path)], channels, {})
    candidate, = review_candidates(history, channels)
    assert candidate["url"] == channels["owner"]["store_url"] == link
    assert candidate["scope"] == "also_selected"
    assert candidate["reasons"] == ["unverified_search_result"]
