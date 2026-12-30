"""Unit tests for the 15-source Downriver Master Restaurant Registry."""
from __future__ import annotations

import json
from pathlib import Path
import sys

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from master_registry.closures import (  # noqa: E402
    classify_foursquare_closure,
    classify_google_closure,
    classify_marketplace_closure,
    classify_osm_closure,
    classify_overture_closure,
)
from master_registry.loaders import DEFAULT_PATHS, load_marketplace_records, tag_chains_on_records  # noqa: E402
from master_registry.matcher import build_master_registry  # noqa: E402
from master_registry.models import SourceRecord, in_downriver_bbox, is_ontario_border_city  # noqa: E402


def test_legacy_marketplace_export_excludes_only_the_pharmacy(tmp_path):
    rows = [
        dict(store_id=str(i), name=name, latitude=42.2505, longitude=-83.1761,
             street_address="1765 Fort St", is_restaurant=True, classification_reason="vertical_restaurants")
        for i, name in enumerate(["Walgreens", "Walgreens (1765 Fort St)", "Cafe at Walgreens"])
    ]
    (tmp_path / "ubereats-test-restaurants.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    restaurants, hybrids = load_marketplace_records({"marketplace_dir": tmp_path})
    assert [r.name for r in restaurants] == ["Cafe at Walgreens"]
    assert not hybrids


def test_osm_closure_classifiers_distinguish_disused_vs_rename():
    # Explicit disused/abandoned/demolished/end_date lifecycle flags
    st, sigs = classify_osm_closure({"disused:amenity": "restaurant", "name": "Old Diner"})
    assert st == "disused_or_historical"
    assert "osm:disused:amenity=restaurant" in sigs

    st, sigs = classify_osm_closure({"abandoned:shop": "bakery", "name": "Old Bakery"})
    assert st == "disused_or_historical"

    st, sigs = classify_osm_closure({"demolished:amenity": "fast_food"})
    assert st == "permanently_closed"

    st, sigs = classify_osm_closure({"amenity": "restaurant", "end_date": "2024-06"})
    assert st == "permanently_closed"
    assert "osm:end_date=2024-06" in sigs

    st, sigs = classify_osm_closure({"amenity": "cafe", "opening_hours": "off"})
    assert st == "temporarily_closed"

    # Active restaurant with was:name (renamed, still open!) must stay open
    st, sigs = classify_osm_closure({"amenity": "restaurant", "name": "New Bistro", "was:name": "Old Bistro"})
    assert st == "open"
    assert any("osm_rename_note:was:name=Old Bistro" == x for x in sigs)

    # Pure active food amenity
    st, _ = classify_osm_closure({"amenity": "fast_food", "name": "Taco Spot"})
    assert st == "open"


def test_overture_foursquare_and_google_closure_classifiers():
    assert classify_overture_closure({"operating_status": "permanently_closed"})[0] == "permanently_closed"
    assert classify_overture_closure({"operating_status": "open"})[0] == "open"
    assert classify_overture_closure({})[0] == "unknown"

    assert classify_foursquare_closure({"date_closed": "2021-04-01"})[0] == "permanently_closed"
    assert classify_foursquare_closure({"date_closed": ""})[0] == "unknown"

    assert classify_google_closure(fleet_result="permanently_closed")[0] == "permanently_closed"
    assert classify_google_closure(fleet_result="temporarily_closed")[0] == "temporarily_closed"
    assert classify_google_closure(fleet_result="pickup_chooser")[0] == "open"
    assert classify_google_closure(fleet_result="resolution_failed")[0] == "resolution_failed"


def test_master_registry_chain_safety_colocation_hybrids_and_tiers():
    # 1. Two McDonald's branches on Fort St (different house numbers) must NOT merge,
    #    while DoorDash + Grubhub for the SAME branch (even 360 m offset w/ matching house number) DO merge.
    mc1_gm = SourceRecord(
        key="google:mc1",
        source="google",
        source_kind="spatial",
        source_id="mc1",
        name="McDonald's",
        street="25341 Michigan Ave",
        city="Dearborn",
        lat=42.2965,
        lon=-83.2895,
        closure_status="open",
    )
    mc1_gh = SourceRecord(
        key="grubhub:mc1gh",
        source="grubhub",
        source_kind="marketplace",
        source_id="mc1gh",
        name="McDonald's",
        street="25341 Michigan Ave At Gulley",
        city="Dearborn",
        lat=42.2971,
        lon=-83.2852,  # ~360 m offset, same house number 25341!
        store_url="https://www.grubhub.com/restaurant/mcdonalds/mc1gh",
        closure_status="open",
    )
    mc2_gm = SourceRecord(
        key="google:mc2",
        source="google",
        source_kind="spatial",
        source_id="mc2",
        name="McDonald's",
        street="25900 Michigan Ave",
        city="Dearborn",
        lat=42.2968,
        lon=-83.2915,  # Only ~170 m away, but DIFFERENT house number -> MUST NOT MERGE!
        closure_status="open",
    )

    # 2. Co-located distinct businesses at 2821 Fort St (Zak's Grill vs Future Fuels) MUST stay separate
    #    and share a co_located_group_id.
    zaks_gm = SourceRecord(
        key="google:zaks",
        source="google",
        source_kind="spatial",
        source_id="zaks",
        name="Zak's Grill",
        street="2821 Fort St",
        city="Wyandotte",
        lat=42.20406,
        lon=-83.17993,
        closure_status="open",
        maps_fleet_providers={"clover": {"provider_label": "Clover", "url": "https://www.clover.com/online-ordering/zaks"}},
    )
    zaks_dd = SourceRecord(
        key="doordash:35491165",
        source="doordash",
        source_kind="marketplace",
        source_id="35491165",
        name="ZAK'S GRILL",
        street="",
        city="Wyandotte",
        lat=42.20407,
        lon=-83.17992,
        store_url="https://www.doordash.com/store/35491165/",
        closure_status="open",
    )
    # Distinct restaurant co-located at the exact same address
    peer_gm = SourceRecord(
        key="google:peer_tacos",
        source="google",
        source_kind="spatial",
        source_id="peer_tacos",
        name="Fort Street Tacos",
        street="2821 Fort St",
        city="Wyandotte",
        lat=42.20406,
        lon=-83.17993,
        closure_status="open",
    )

    # 3. Hybrid food counter promotion: La Bodega (confirmed by Google Maps + UE) rescues DoorDash bvid=67,
    #    while Home Depot / CVS (no restaurant anchor) stays excluded.
    bodega_gm = SourceRecord(
        key="google:bodega",
        source="google",
        source_kind="spatial",
        source_id="bodega",
        name="La Bodega",
        street="1755 Dix Hwy",
        city="Lincoln Park",
        lat=42.2480,
        lon=-83.1860,
        closure_status="open",
    )
    bodega_dd_hyb = SourceRecord(
        key="doordash:24938507",
        source="doordash",
        source_kind="hybrid_candidate",
        source_id="24938507",
        name="La Bodega",
        street="1755 Dix Hwy",
        city="Lincoln Park",
        lat=42.2481,
        lon=-83.1861,
        store_url="https://www.doordash.com/store/24938507/",
        is_food=False,
        hybrid_food_counter_candidate=True,
        extra={"classification_reason": "non_restaurant_bvid:67", "business_vertical_id": "67"},
    )
    cvs_dd_hyb = SourceRecord(
        key="doordash:999999",
        source="doordash",
        source_kind="hybrid_candidate",
        source_id="999999",
        name="CVS Pharmacy",
        street="1800 Dix Hwy",
        city="Lincoln Park",
        lat=42.2500,
        lon=-83.1860,
        is_food=False,
        hybrid_food_counter_candidate=True,
        extra={"classification_reason": "non_restaurant_bvid:67", "business_vertical_id": "67"},
    )

    # 4. Overture upstream_fsq + Foursquare must NOT double-count as 2 independent spatial catalogs!
    ov_fsq = SourceRecord(
        key="overture:ov_copy",
        source="overture",
        source_kind="spatial",
        source_id="ov_copy",
        name="Ghost Diner",
        street="500 Biddle Ave",
        city="Wyandotte",
        lat=42.2100,
        lon=-83.1500,
        upstream_fsq=True,
        closure_status="open",
    )
    fsq_orig = SourceRecord(
        key="foursquare:fsq_orig",
        source="foursquare",
        source_kind="spatial",
        source_id="fsq_orig",
        name="Ghost Diner",
        street="500 Biddle Ave",
        city="Wyandotte",
        lat=42.2100,
        lon=-83.1500,
        closure_status="unknown",
    )

    # 5. Closure conflict: live DoorDash + Google Maps open vs Foursquare date_closed
    bodega_fsq_closed = SourceRecord(
        key="foursquare:bodega_old",
        source="foursquare",
        source_kind="spatial",
        source_id="bodega_old",
        name="La Bodega",
        street="1755 Dix Hwy",
        city="Lincoln Park",
        lat=42.2480,
        lon=-83.1860,
        closure_status="permanently_closed",
        closure_signals=("foursquare:date_closed=2020-01-01",),
        date_closed="2020-01-01",
    )

    all_main = [mc1_gm, mc2_gm, zaks_gm, peer_gm, bodega_gm, mc1_gh, zaks_dd, ov_fsq, fsq_orig, bodega_fsq_closed]
    hybrids = [bodega_dd_hyb, cvs_dd_hyb]
    tag_chains_on_records(all_main)
    tag_chains_on_records(hybrids)

    res = build_master_registry(
        {
            "google": [mc1_gm, mc2_gm, zaks_gm, peer_gm, bodega_gm],
            "marketplaces": [mc1_gh, zaks_dd],
            "overture": [ov_fsq],
            "osm": [],
            "foursquare": [fsq_orig, bodega_fsq_closed],
            "hybrids": hybrids,
        },
        model_path=DEFAULT_PATHS["branch_model"],
    )

    by_anchor = {v["source_records"][0]["key"]: v for v in res["canonical_venues"]}

    # McDonald's 25341 merged with its 360 m-offset Grubhub match; 25900 stayed separate!
    assert "google:mc1" in by_anchor and "google:mc2" in by_anchor
    assert "grubhub" in by_anchor["google:mc1"]["sources_present"]
    assert "grubhub" not in by_anchor["google:mc2"]["sources_present"]

    # Zak's Grill merged with DoorDash, prefers Clover (direct POS) over DoorDash, and is co-located (NOT merged) with Fort Street Tacos!
    zaks_v = by_anchor["google:zaks"]
    peer_v = by_anchor["google:peer_tacos"]
    assert "doordash" in zaks_v["sources_present"]
    assert zaks_v["best_harvest_channel"] == "clover"
    assert zaks_v["has_direct_pos_channel"] is True
    assert zaks_v["co_located_group_id"] is not None
    assert zaks_v["co_located_group_id"] == peer_v["co_located_group_id"]
    assert peer_v["evidence_tier"] == "tier1_dark_menu_google"

    # La Bodega rescued DoorDash bvid=67 hybrid AND flagged Foursquare date_closed conflict!
    bodega_v = by_anchor["google:bodega"]
    assert "doordash" in bodega_v["ordering_channels"]
    assert bodega_v["ordering_channels"]["doordash"]["promoted_hybrid"] is True
    assert bodega_v["operating_status"] == "active_with_closure_conflict"
    assert bodega_v["evidence_tier"] == "tier1_online_ordering"
    # CVS stayed completely out
    assert not any("CVS" in v["canonical_name"] for v in res["canonical_venues"])
    assert len(res["hybrid_promotions"]) == 1

    # Ghost Diner (Overture upstream_fsq + Foursquare) counts as 1 independent spatial catalog -> Tier 3, NOT Tier 2!
    ghost_v = by_anchor["overture:ov_copy"]
    assert ghost_v["independent_spatial_catalog_count"] == 1
    assert ghost_v["evidence_tier"] == "tier3_single_catalog_unverified"


def test_marketplace_name_cleaning_and_hybrid_retail_guardrails():
    from master_registry.loaders import clean_marketplace_name_and_street

    assert clean_marketplace_name_and_street("Al Rayes Meats & Eats - 251 Inkster Rd") == (
        "Al Rayes Meats & Eats",
        "251 Inkster Rd",
    )
    assert clean_marketplace_name_and_street("ZAK'S GRILL (2821 Fort St)") == ("ZAK'S GRILL", "2821 Fort St")
    assert clean_marketplace_name_and_street("Al-Ameer Restaurant (Dearborn Heights)") == ("Al-Ameer Restaurant", "")
    assert clean_marketplace_name_and_street("The Great Commoner [Parent]") == ("The Great Commoner", "")
    assert clean_marketplace_name_and_street("Alamria Restaurant مطعم العامريه") == ("Alamria Restaurant", "")

    # 7-Eleven IS now eligible (hot pizza, wings, roller grill, prepared sandwiches),
    # while alcohol-only sub-storefronts ("7-Eleven Beer, Wine & Spirits") and Dollar General
    # stay blocked, AND Dollar Tree / Barnes & Noble drop to tier4_non_restaurant_retail!
    sev_gm = SourceRecord(
        key="google:sev1",
        source="google",
        source_kind="spatial",
        source_id="sev1",
        name="7-Eleven",
        street="1000 Fort St",
        city="Wyandotte",
        lat=42.21,
        lon=-83.18,
        closure_status="open",
        categories=("Convenience store", "Pizza restaurant"),
        extra={"primary_category": "Convenience store"},
    )
    sev_dd = SourceRecord(
        key="doordash:sev_dd",
        source="doordash",
        source_kind="hybrid_candidate",
        source_id="sev_dd",
        name="7-Eleven",
        street="1000 Fort St",
        city="Wyandotte",
        lat=42.21,
        lon=-83.18,
        is_food=False,
        hybrid_food_counter_candidate=True,
    )
    sev_alc = SourceRecord(
        key="grubhub:sev_alc",
        source="grubhub",
        source_kind="hybrid_candidate",
        source_id="sev_alc",
        name="7-Eleven Beer, Wine & Spirits",
        street="1000 Fort St",
        city="Wyandotte",
        lat=42.21,
        lon=-83.18,
        is_food=False,
        hybrid_food_counter_candidate=True,
    )
    dt_gm = SourceRecord(
        key="google:dt1",
        source="google",
        source_kind="spatial",
        source_id="dt1",
        name="Dollar Tree",
        street="2000 Fort St",
        city="Wyandotte",
        lat=42.22,
        lon=-83.18,
        closure_status="open",
        categories=("Discount store", "Candy store", "Grocery store"),
        extra={"primary_category": "Discount store"},
    )
    bn_gm = SourceRecord(
        key="google:bn1",
        source="google",
        source_kind="spatial",
        source_id="bn1",
        name="Barnes & Noble",
        street="2100 Fort St",
        city="Wyandotte",
        lat=42.222,
        lon=-83.18,
        closure_status="open",
        categories=("Book store", "Cafe"),
        extra={"primary_category": "Book store"},
    )
    dg_dd = SourceRecord(
        key="doordash:dg_dd",
        source="doordash",
        source_kind="hybrid_candidate",
        source_id="dg_dd",
        name="Dollar General",
        street="2010 Fort St",
        city="Wyandotte",
        lat=42.2202,
        lon=-83.18,
        is_food=False,
        hybrid_food_counter_candidate=True,
    )
    # Geographic-word-only hybrid mismatch: "Van Born Gas And Liquor" (83 m away, different/no addr)
    # must NOT promote onto "Van Born Tavern"!
    vb_tavern = SourceRecord(
        key="osm:node/901",
        source="osm",
        source_kind="spatial",
        source_id="node/901",
        name="Van Born Tavern",
        street="25000 Van Born Rd",
        city="Dearborn Heights",
        lat=42.2710,
        lon=-83.2800,
        closure_status="open",
    )
    vb_gas = SourceRecord(
        key="doordash:vb_gas",
        source="doordash",
        source_kind="hybrid_candidate",
        source_id="vb_gas",
        name="Van Born Gas And Liquor",
        street="",
        city="Dearborn Heights",
        lat=42.2717,
        lon=-83.2800,  # ~78 m away, no matching street number
        is_food=False,
        hybrid_food_counter_candidate=True,
    )
    # Different street names at same intersection (El Palenque vs El Parian) must NOT merge
    palenque = SourceRecord(
        key="overture:pal",
        source="overture",
        source_kind="spatial",
        source_id="pal",
        name="Lonchería El Palenque",
        street="Vernor And Waterman St",
        city="Detroit",
        lat=42.3160,
        lon=-83.1120,
        closure_status="open",
    )
    parian = SourceRecord(
        key="foursquare:par",
        source="foursquare",
        source_kind="spatial",
        source_id="par",
        name="Loncheria El Parian",
        street="Springwells St # 75",
        city="Detroit",
        lat=42.3160,
        lon=-83.1120,
        closure_status="unknown",
    )
    all_main = [sev_gm, dt_gm, bn_gm, vb_tavern, palenque, parian]
    hybrids = [sev_dd, sev_alc, dg_dd, vb_gas]
    tag_chains_on_records(all_main)
    tag_chains_on_records(hybrids)

    res = build_master_registry(
        {
            "google": [sev_gm, dt_gm, bn_gm],
            "marketplaces": [],
            "overture": [palenque],
            "osm": [vb_tavern],
            "foursquare": [parian],
            "hybrids": hybrids,
        },
        model_path=DEFAULT_PATHS["branch_model"],
    )
    by_anchor = {v["source_records"][0]["key"]: v for v in res["canonical_venues"]}
    # Only regular 7-Eleven promoted; alcohol sub-storefront, Dollar General, and Van Born Gas stayed out!
    assert [p["hybrid_key"] for p in res["hybrid_promotions"]] == ["doordash:sev_dd"]
    assert by_anchor["google:sev1"]["evidence_tier"] == "tier1_online_ordering"
    # Dollar Tree & Barnes & Noble cleanly moved out of tier1_dark_menu_google into tier4_non_restaurant_retail
    assert by_anchor["google:dt1"]["evidence_tier"] == "tier4_non_restaurant_retail"
    assert by_anchor["google:bn1"]["evidence_tier"] == "tier4_non_restaurant_retail"
    assert all(d["canonical_name"] not in ("Dollar Tree", "Barnes & Noble") for d in res["dark_menu_candidates"])
    # Palenque & Parian stay separate (different streets)
    assert "overture:pal" in by_anchor and "foursquare:par" in by_anchor


def test_v2_ubereats_inactive_colocated_split_and_detroit_river_border():
    # 1. Detroit River US-side border filter excludes Amherstburg ON (even with blank city)
    #    while keeping Grosse Ile, Wyandotte, River Rouge, and SW Detroit!
    assert in_downriver_bbox(42.1020, -83.1118) is False  # Amherstburg, ON (Tellers Cafe)
    assert in_downriver_bbox(42.1081, -83.1091) is False  # 83 Sandwich St, Amherstburg ON
    assert in_downriver_bbox(42.1350, -83.1414) is True   # East End Cafe, Grosse Ile MI
    assert in_downriver_bbox(42.2091, -83.1329) is True   # Wyandotte MI shore
    assert in_downriver_bbox(42.2628, -83.1254) is True   # River Rouge MI
    assert in_downriver_bbox(42.3160, -83.1090) is True   # SW Detroit MI
    assert is_ontario_border_city("Windsor") is True
    assert is_ontario_border_city("Wyandotte") is False

    # 2. Uber Eats strictly NOT_ACCEPTING_ORDERS (no eta/avail/soon/nop) -> inactive_on_platform
    assert classify_marketplace_closure("ubereats", availability_states={"NOT_ACCEPTING_ORDERS"})[0] == "inactive_on_platform"
    assert classify_marketplace_closure("ubereats", availability_states={"NOT_ACCEPTING_ORDERS"}, any_eta=True)[0] == "open"
    assert classify_marketplace_closure("ubereats", availability_states={"STORE_CLOSED"})[0] == "open"

    # 3. Closed restaurant (Luke & Lulu's Cafe) with inactive UE + Foursquare drops to tier4_closed_or_inactive,
    #    AND a historical closed tenant at an active venue's address does NOT inflate active co_located_group_id!
    luke_ue = SourceRecord(
        key="ubereats:luke",
        source="ubereats",
        source_kind="marketplace",
        source_id="luke",
        name="Luke & Lulu's Cafe",
        street="6600 Allen Rd",
        city="Allen Park",
        lat=42.2560,
        lon=-83.2100,
        closure_status="inactive_on_platform",
        closure_signals=("ubereats:NOT_ACCEPTING_ORDERS_no_eta",),
    )
    luke_fsq = SourceRecord(
        key="foursquare:luke_fsq",
        source="foursquare",
        source_kind="spatial",
        source_id="luke_fsq",
        name="Luke & Lulu's Cafe",
        street="6600 Allen Rd",
        city="Allen Park",
        lat=42.2560,
        lon=-83.2100,
        closure_status="unknown",
    )
    # Current active tenant at the same address (6600 Allen Rd) -> ONLY 1 active venue at this address,
    # so co_located_group_id MUST be None while historical_address_group_id links the turnover!
    new_tenant = SourceRecord(
        key="google:new_allen",
        source="google",
        source_kind="spatial",
        source_id="new_allen",
        name="Allen Park Bistro",
        street="6600 Allen Rd",
        city="Allen Park",
        lat=42.2560,
        lon=-83.2100,
        closure_status="open",
    )
    res = build_master_registry(
        {
            "google": [new_tenant],
            "marketplaces": [luke_ue],
            "overture": [],
            "osm": [],
            "foursquare": [luke_fsq],
            "hybrids": [],
        },
        model_path=DEFAULT_PATHS["branch_model"],
    )
    by_anchor = {v["source_records"][0]["key"]: v for v in res["canonical_venues"]}
    luke_v = by_anchor["ubereats:luke"]
    new_v = by_anchor["google:new_allen"]

    assert luke_v["operating_status"] == "inactive_on_platform"
    assert luke_v["evidence_tier"] == "tier4_closed_or_inactive"
    assert luke_v["ordering_channels"] == {}
    assert "ubereats" in luke_v["inactive_ordering_channels"]

    # Active co-located group count is 0 (only 1 active venue at 6600 Allen Rd), historical turnover group count is 1!
    assert res["summary"]["active_co_located_address_groups"] == 0
    assert res["summary"]["historical_turnover_address_groups"] == 1
    assert new_v["co_located_group_id"] is None
    assert new_v["historical_address_group_id"] is not None
    assert new_v["historical_turnover_peer_count"] == 1


def test_decision_benchmark_phone_uniqueness_signal():
    from benchmark_branch_decision_models import _build_pair_state, _compute_phone_distinct_name_counts
    from branch_probability_data import Listing

    by_key = {
        "google:g1": {"source": "google", "name": "Eagle Tavern", "phones": ["3139826001"]},
        "google:g2": {"source": "google", "name": "A Taste of History", "phones": ["3139826001"]},
        "google:g3": {"source": "google", "name": "Michigan Cafe", "phones": ["3139826001"]},
        "foursquare:f1": {"source": "foursquare", "name": "Eagle Tavern", "phones": ["3139826001"]},
        # Duplicate Foursquare record for the SAME restaurant -> still 1 distinct name!
        "foursquare:gus1": {"source": "foursquare", "name": "Gus & Us Grill", "phones": ["3133592700"]},
        "foursquare:gus2": {"source": "foursquare", "name": "Gus & Us Grill", "phones": ["3133592700"]},
        "google:gus": {"source": "google", "name": "Gus & Us Grill", "phones": ["3133592700"]},
    }
    counts = _compute_phone_distinct_name_counts(by_key)
    assert counts["3139826001"] == 3
    assert counts["3133592700"] == 1

    bl_e = Listing("foursquare:f1", "foursquare", "Eagle Tavern", "20900 Oakwood Blvd", "Dearborn", 42.303, -83.234, frozenset({"3139826001"}), frozenset())
    bl_t = Listing("google:g2", "google", "A Taste of History", "20900 Oakwood Blvd", "Dearborn", 42.304, -83.234, frozenset({"3139826001"}), frozenset())
    st_gv = _build_pair_state(by_key["foursquare:f1"], by_key["google:g2"], bl_e, bl_t, phone_distinct_counts=counts)
    assert st_gv["computed_signals"]["shared_phone"] is True
    assert st_gv["computed_signals"]["shared_phone_uniqueness"] == "shared_across_3_distinct_names"

    bl_g1 = Listing("google:gus", "google", "Gus & Us Grill", "100 Main St", "Taylor", 42.24, -83.27, frozenset({"3133592700"}), frozenset())
    bl_g2 = Listing("foursquare:gus1", "foursquare", "Gus & Us Grill", "100 Main St", "Taylor", 42.24, -83.27, frozenset({"3133592700"}), frozenset())
    st_gus = _build_pair_state(by_key["google:gus"], by_key["foursquare:gus1"], bl_g1, bl_g2, phone_distinct_counts=counts)
    assert st_gus["computed_signals"]["shared_phone_uniqueness"] == "unique"


def test_decision_panel_consensus_guard_vetoes_and_cache(tmp_path):
    from master_registry.decision_panel import (
        GUARD_MODEL,
        PRIMARY_MODELS,
        append_decision_cache,
        build_pair_panel_state,
        build_verdicts_from_cache,
        canonical_pair_key,
        compute_phone_distinct_name_counts,
        evaluate_panel_consensus,
        load_decision_cache,
    )

    m1, m2 = PRIMARY_MODELS

    # 1. Pure consensus logic (merge, guard-block, reject, guard-block-reject, error)
    v_merge = evaluate_panel_consensus(
        {
            m1: {"status": "ok", "p": 0.96, "choice": "same_branch"},
            m2: {"status": "ok", "p": 0.98, "choice": "same_branch"},
            GUARD_MODEL: {"status": "ok", "p": 0.85, "choice": "same_branch"},
        }
    )
    assert v_merge["decision"] == "merge"

    v_guard_block = evaluate_panel_consensus(
        {
            m1: {"status": "ok", "p": 0.93, "choice": "same_branch"},
            m2: {"status": "ok", "p": 0.92, "choice": "same_branch"},
            GUARD_MODEL: {"status": "ok", "p": 0.18, "choice": "colocated_distinct"},
        }
    )
    assert v_guard_block["decision"] == "review"
    assert v_guard_block["reason"] == "guard_model_blocked_merge"

    v_reject = evaluate_panel_consensus(
        {
            m1: {"status": "ok", "p": 0.05, "choice": "colocated_distinct"},
            m2: {"status": "ok", "p": 0.04, "choice": "colocated_distinct"},
            GUARD_MODEL: {"status": "ok", "p": 0.12, "choice": "colocated_distinct"},
        }
    )
    assert v_reject["decision"] == "reject"
    assert v_reject["dominant_choice"] == "colocated_distinct"

    v_guard_block_rej = evaluate_panel_consensus(
        {
            m1: {"status": "ok", "p": 0.10, "choice": "unrelated"},
            m2: {"status": "ok", "p": 0.12, "choice": "unrelated"},
            GUARD_MODEL: {"status": "ok", "p": 0.65, "choice": "same_branch"},
        }
    )
    assert v_guard_block_rej["decision"] == "review"
    assert v_guard_block_rej["reason"] == "guard_model_blocked_reject"

    v_err = evaluate_panel_consensus(
        {
            m1: {"status": "http_503", "p": None, "choice": None},
            m2: {"status": "ok", "p": 0.98, "choice": "same_branch"},
            GUARD_MODEL: {"status": "ok", "p": 0.90, "choice": "same_branch"},
        }
    )
    assert v_err["decision"] == "review"

    # 2. End-to-end Pass 1.5 in build_master_registry:
    #    - GCC Bar and Grill (DoorDash) + Garden City Cafe (Google) -> conflict_veto in Pass 1,
    #      merged cleanly in Pass 1.5!
    #    - Distinct co-located bar with unanimous reject -> stays separate & dismissed from queue!
    #    - Same-source veto: if two clusters already both contain Google, panel merge is VETOED!
    gcc_gm = SourceRecord(
        key="google:gcc1",
        source="google",
        source_kind="spatial",
        source_id="gcc1",
        name="Garden City Cafe",
        street="29475 Ford Rd",
        city="Garden City",
        lat=42.3250,
        lon=-83.3340,
        phones=frozenset({"7345550101"}),
        closure_status="open",
    )
    gcc_dd = SourceRecord(
        key="doordash:gcc_dd",
        source="doordash",
        source_kind="marketplace",
        source_id="gcc_dd",
        name="GCC Bar and Grill",
        street="29475 Ford Rd",
        city="Garden City",
        lat=42.32502,
        lon=-83.33401,
        phones=frozenset({"7345550101"}),
        store_url="https://www.doordash.com/store/gcc_dd/",
        closure_status="open",
    )
    other_dd = SourceRecord(
        key="doordash:ghost_other",
        source="doordash",
        source_kind="marketplace",
        source_id="ghost_other",
        name="Garden City Tacos",
        street="",
        city="Garden City",
        lat=42.32501,
        lon=-83.33402,
        store_url="https://www.doordash.com/store/ghost_other/",
        closure_status="open",
    )
    # Second Google record nearby (60 m, no street number) with partial name overlap to gcc_dd -> Pass 1 emits
    # (google:other_gm, doordash:gcc_dd) as ambiguous, and after gcc_gm+gcc_dd merge first,
    # Pass 1.5 same-source veto must stop google:other_gm from merging into google:gcc1!
    other_gm = SourceRecord(
        key="google:other_gm",
        source="google",
        source_kind="spatial",
        source_id="other_gm",
        name="GCC Bar",
        street="",
        city="Garden City",
        lat=42.32545,  # ~48 m (> 40 m marketplace tight-pin rule so Pass 1 keeps it in 50-90%!)
        lon=-83.33402,
        closure_status="open",
    )

    loaded = {
        "google": [gcc_gm, other_gm],
        "marketplaces": [gcc_dd, other_dd],
        "overture": [],
        "osm": [],
        "foursquare": [],
        "hybrids": [],
    }
    base = build_master_registry(loaded, model_path=DEFAULT_PATHS["branch_model"])
    # Without panel, all 3 pairs sit in ambiguous_links
    base_pairs = {canonical_pair_key(a["left_key"], a["right_key"]) for a in base["ambiguous_links"]}
    assert canonical_pair_key("google:gcc1", "doordash:gcc_dd") in base_pairs
    assert canonical_pair_key("google:gcc1", "doordash:ghost_other") in base_pairs
    assert canonical_pair_key("google:other_gm", "doordash:gcc_dd") in base_pairs

    v_merge_lower = evaluate_panel_consensus(
        {
            m1: {"status": "ok", "p": 0.91, "choice": "same_branch"},
            m2: {"status": "ok", "p": 0.91, "choice": "same_branch"},
            GUARD_MODEL: {"status": "ok", "p": 0.70, "choice": "same_branch"},
        }
    )
    verdicts = {
        canonical_pair_key("google:gcc1", "doordash:gcc_dd"): v_merge,
        canonical_pair_key("google:gcc1", "doordash:ghost_other"): v_reject,
        # Lower min_primary_p so google:gcc1 + doordash:gcc_dd merges first, then same-source veto triggers!
        canonical_pair_key("google:other_gm", "doordash:gcc_dd"): v_merge_lower,
    }
    resolved = build_master_registry(
        loaded,
        model_path=DEFAULT_PATHS["branch_model"],
        decision_panel_verdicts=verdicts,
    )
    by_anchor = {v["source_records"][0]["key"]: v for v in resolved["canonical_venues"]}
    # GCC merged cleanly with full panel provenance!
    assert "doordash" in by_anchor["google:gcc1"]["sources_present"]
    assert any(p.get("method") == "decision_panel_consensus" for p in by_anchor["google:gcc1"]["merge_provenance"])
    # Same-source veto blocked google:other_gm from merging into google:gcc1!
    assert "google:other_gm" in by_anchor
    assert resolved["summary"]["decision_panel"]["action_counts"].get("merged", 0) == 1
    assert resolved["summary"]["decision_panel"]["action_counts"].get("panel_merge_vetoed_same_source", 0) == 1
    assert resolved["summary"]["decision_panel"]["action_counts"].get("dismissed_reject", 0) == 1
    # Dismissed reject is gone from ambiguous_links
    rem_pairs = {canonical_pair_key(a["left_key"], a["right_key"]) for a in resolved["ambiguous_links"]}
    assert canonical_pair_key("google:gcc1", "doordash:ghost_other") not in rem_pairs
    assert canonical_pair_key("google:gcc1", "doordash:gcc_dd") not in rem_pairs

    # 3. Cache round-trip and state_sha256 invalidation
    cache_file = tmp_path / "decision-panel-cache.jsonl"
    recs = [gcc_gm, gcc_dd]
    ph_counts = compute_phone_distinct_name_counts(recs)
    pkey, _, sha = build_pair_panel_state(gcc_gm, gcc_dd, phone_distinct_counts=ph_counts)
    append_decision_cache(
        cache_file,
        [
            {"left_key": pkey[0], "right_key": pkey[1], "state_sha256": sha, "model": m1, "status": "ok", "p": 0.96, "choice": "same_branch"},
            {"left_key": pkey[0], "right_key": pkey[1], "state_sha256": sha, "model": m2, "status": "ok", "p": 0.98, "choice": "same_branch"},
            {"left_key": pkey[0], "right_key": pkey[1], "state_sha256": sha, "model": GUARD_MODEL, "status": "ok", "p": 0.85, "choice": "same_branch"},
        ],
    )
    loaded_cache = load_decision_cache(cache_file)
    v_map, missing = build_verdicts_from_cache(
        [{"left_key": gcc_dd.key, "right_key": gcc_gm.key}],  # reversed order must still hit cache!
        {r.key: r for r in recs},
        ph_counts,
        loaded_cache,
    )
    assert missing == []
    assert v_map[pkey]["decision"] == "merge"

    # Mutating a field changes state_sha256 -> cache miss triggers re-adjudication!
    gcc_dd_changed = SourceRecord(
        key="doordash:gcc_dd",
        source="doordash",
        source_kind="marketplace",
        source_id="gcc_dd",
        name="GCC Bar & Grill NEW",
        street="29475 Ford Rd",
        city="Garden City",
        lat=42.32502,
        lon=-83.33401,
        phones=frozenset({"7345550101"}),
        closure_status="open",
    )
    v_map2, missing2 = build_verdicts_from_cache(
        [{"left_key": gcc_gm.key, "right_key": gcc_dd_changed.key}],
        {gcc_gm.key: gcc_gm, gcc_dd_changed.key: gcc_dd_changed},
        ph_counts,
        loaded_cache,
    )
    assert v_map2 == {}
    assert len(missing2) == 3
