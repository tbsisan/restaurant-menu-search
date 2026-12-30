"""Tests for Downriver Master Registry -> Harvest Queue Planner and orchestrator interop."""
from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parents[1]
for p in (str(SCRIPTS), str(ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

import orchestrate_activemenus_harvests as orch_am  # noqa: E402
import orchestrate_beyondmenu_harvests as orch_bm  # noqa: E402
import orchestrate_chownow_harvests as orch_cn  # noqa: E402
import orchestrate_clover_harvests as orch_clover  # noqa: E402
import orchestrate_doordash_harvests as orch_dd  # noqa: E402
import orchestrate_grubhub_harvests as orch_gh  # noqa: E402
import orchestrate_slice_harvests as orch_slice  # noqa: E402
import orchestrate_toast_harvests as orch_toast  # noqa: E402
import orchestrate_ubereats_harvests as orch_ue  # noqa: E402
import plan_downriver_harvest_queue as planner  # noqa: E402


def _make_venue(
    cid: str,
    name: str,
    city: str,
    channels: dict,
    *,
    tier: str = "tier1_online_ordering",
    status: str = "active",
    is_chain: bool = False,
    google_id: str | None = None,
    lat: float = 42.205,
    lon: float = -83.195,
) -> dict:
    srs = []
    if google_id:
        srs.append({
            "source": "google",
            "source_id": google_id,
            "store_url": f"https://www.google.com/maps/place/?q={google_id}",
        })
    return {
        "canonical_id": cid,
        "canonical_name": name,
        "street_address": "1234 Fort St",
        "city": city,
        "state": "MI",
        "postal_code": "48195",
        "latitude": lat,
        "longitude": lon,
        "is_chain": is_chain,
        "chain_name": name if is_chain else None,
        "evidence_tier": tier,
        "operating_status": status,
        "ordering_channels": channels,
        "source_records": srs,
        "websites": [],
        "cuisines": ["American"],
    }


def test_clover_error_page_is_not_a_merchant():
    for suffix in ("not-found", "not-found/?slug=false", "NOT-FOUND"):
        url = "https://www.clover.com/online-ordering/" + suffix
        assert planner.normalize_provider_url("clover", url) == (None, None, "invalid_clover_url")
    url = "https://www.clover.com/online-ordering/beirutrestaurantmi"
    assert planner.normalize_provider_url("clover", url) == (url, None, None)


def test_url_normalization_and_doordash_bare_store_id():
    # DoorDash bare store ID works natively in orchestrate_doordash_harvests and planner
    assert orch_dd.store_id_from_url("https://www.doordash.com/store/51556066/") == "51556066"
    assert orch_dd.store_id_from_url("https://www.doordash.com/store/foo-bar-51556066/?pickup=true") == "51556066"

    dd_url, dd_deriv, dd_err = planner.normalize_provider_url(
        "doordash", "https://www.doordash.com/store/51556066/", venue_name="313 Slider Co", venue_city="Allen Park"
    )
    assert dd_err is None
    assert dd_deriv == "normalized_doordash_store_id"
    assert dd_url == "https://www.doordash.com/store/313-slider-co-allen-park-51556066/?pickup=true"

    # Toast derivation & observed preservation
    t_obs, t_d1, _ = planner.normalize_provider_url("toast", "https://order.toasttab.com/online/habibs-cuisine")
    assert t_obs == "https://order.toasttab.com/online/habibs-cuisine?diningOption=takeout"
    assert t_d1 is None

    t_app, t_d2, _ = planner.normalize_provider_url("toast", "https://toast.app/r/west-dearborn", allow_derived=True)
    assert t_app == "https://order.toasttab.com/online/west-dearborn?diningOption=takeout"
    assert t_d2 == "derived_from_toast_app_slug"

    t_app_off, _, t_rej = planner.normalize_provider_url("toast", "https://toast.app/r/west-dearborn", allow_derived=False)
    assert t_app_off is None and t_rej == "toast_app_derivation_disabled"

    # ActiveMenus order URL -> glue/express URL accepted by activemenus_contract.storefront
    am_u, am_d, am_err = planner.normalize_provider_url(
        "activemenus", "https://www.fivestar.express/order/restaurant/camino-real-menu/83622"
    )
    assert am_err is None and am_d == "derived_from_activemenus_order_id"
    assert am_u == "https://www.fivestar.express/glue/express/83622?pickup=true"


def test_plan_queue_enrichment_ranking_and_orchestrator_interop(tmp_path: Path):
    # Synthetic mini-registry exercising every bucket, enrichment source, and orchestrator input format
    venues = [
        # 1. Quick-win: DoorDash already complete on disk, Toast URL recovered from a Maps picker receipt.
        _make_venue(
            "dr-001",
            "Bistro One",
            "Southgate",
            {
                "doordash": {"store_id": "111111", "store_url": "https://www.doordash.com/store/111111/"},
                "ubereats": {"store_url": "https://www.ubereats.com/store/bistro-one/QXhsSH0yVSeESCNVX6sQDQ"},
                "grubhub": {"store_url": "https://www.grubhub.com/restaurant/bistro-one-southgate/900111"},
                "toast": {"store_url": "https://toast.app/r/bistro-one-old", "discovered_via": "marketplace_discovery"},
            },
            google_id="0x1:0x1",
        ),
        # 2. Clover URL missing in registry -> recovered from PDS; Slice also present!
        _make_venue(
            "dr-002",
            "Slice & Clover Spot",
            "Wyandotte",
            {
                "doordash": {"store_id": "222222", "store_url": "https://www.doordash.com/store/slice-clover-222222/"},
                "clover": {"store_url": "", "discovered_via": "maps_provider_fleet"},
                "slice": {"store_url": "https://slicelife.com/restaurants/mi/wyandotte/48192/slice-clover/menu"},
            },
            lat=42.21,
            lon=-83.15,
        ),
        # 3. ActiveMenus + ChowNow + BeyondMenu + DoorDash + Uber Eats
        _make_venue(
            "dr-003",
            "Multi Direct Diner",
            "Southgate",
            {
                "doordash": {"store_id": "333333", "store_url": "https://www.doordash.com/store/multi-diner-333333/"},
                "ubereats": {"store_url": "https://www.ubereats.com/store/multi-diner/-K-sm2uxRoOfrSNYhEphcA"},
                "activemenus": {"store_id": "83622", "store_url": "https://www.fivestar.express/order/restaurant/multi-diner-menu/83622"},
                "chownow": {"store_url": "https://www.chownow.com/order/17782/locations/43909"},
                "beyondmenu": {"store_url": "https://www.beyondmenu.com/48889/southgate/multi-diner-48195.aspx"},
            },
            is_chain=True,
            lat=42.20,
            lon=-83.20,
        ),
        # 4. Needs direct URL resolution (Clover mentioned by maps_fleet, no URL anywhere)
        _make_venue(
            "dr-004",
            "Missing Clover Link",
            "Taylor",
            {
                "doordash": {"store_id": "444444", "store_url": "https://www.doordash.com/store/missing-clover-444444/"},
                "clover": {"store_url": "", "discovered_via": "maps_provider_fleet"},
            },
        ),
        # 5. Unsupported direct platform only
        _make_venue(
            "dr-005",
            "Longtail POS Cafe",
            "Taylor",
            {
                "doordash": {"store_id": "555555", "store_url": "https://www.doordash.com/store/longtail-555555/"},
                "rezku": {"store_url": "", "discovered_via": "maps_provider_fleet"},
            },
        ),
        # 6. Excluded: tier4 closed & excluded: merchant_website-only
        _make_venue(
            "dr-006",
            "Closed Place",
            "Southgate",
            {
                "doordash": {"store_id": "666666", "store_url": "https://www.doordash.com/store/closed-666666/"},
                "toast": {"store_url": "https://order.toasttab.com/online/closed"},
            },
            tier="tier4_closed_or_inactive",
        ),
        _make_venue(
            "dr-007",
            "Website Only Place",
            "Southgate",
            {
                "doordash": {"store_id": "777777", "store_url": "https://www.doordash.com/store/web-only-777777/"},
                "merchant_website": {"store_url": "https://example.com"},
            },
        ),
    ]
    reg_path = tmp_path / "registry.jsonl"
    reg_path.write_text("".join(json.dumps(v) + "\n" for v in venues), encoding="utf-8")

    # Only the structured picker source may upgrade Bistro One's Toast URL.
    raw_dir = tmp_path / "raw-untracked"
    ev_dir = raw_dir / "google-maps-provider-discovery/jobs/j1/k1/panel"
    ev_dir.mkdir(parents=True)
    (ev_dir / "provider-urls.json").write_text(
        json.dumps(["https://order.toasttab.com/online/unrelated-image-source"]),
        encoding="utf-8",
    )
    res_dir = raw_dir / "google-maps-provider-discovery/results"
    res_dir.mkdir(parents=True)
    (res_dir / "k1.json").write_text(
        json.dumps({"listing": {"source_id": "0x1:0x1"}, "evidence": ["jobs/j1/k1/panel"],
                    "record": {"provider_sources": {"Toast": [{"method": "google_chooser",
                        "target_url": "https://order.toasttab.com/online/bistro-one-southgate"}]}}}),
        encoding="utf-8",
    )

    # Mock provider-discovery-state.jsonl supplying Slice & Clover Spot's Clover URL
    pds_path = tmp_path / "pds.jsonl"
    pds_path.write_text(
        json.dumps({
            "name": "Slice & Clover Spot",
            "city": "Wyandotte",
            "result": "pickup_chooser",
            "pos": "Clover",
            "pos_url": "https://www.clover.com/online-ordering/4VCYVP9ADSR41?slug=false",
        }) + "\n",
        encoding="utf-8",
    )

    # Mock existing complete PICKUP DoorDash capture for Bistro One (store_id 111111)
    menu_dir = tmp_path / "menu-scraping"
    (menu_dir / "doordash_spike").mkdir(parents=True)
    (menu_dir / "doordash_spike/bistro-one.json").write_text(
        json.dumps({
            "store_id": "111111",
            "source_url": "https://www.doordash.com/store/bistro-one-111111/?pickup=true",
            "complete": True,
            "items": [{"item_id": "i1", "item_page": {"itemHeader": {"name": "Burger"}}}],
        }),
        encoding="utf-8",
    )

    plan = planner.plan_harvest_queue(
        reg_path,
        cohort_path=tmp_path / "no-cohort.md",
        pds_path=pds_path,
        menu_scraping_dir=menu_dir,
        raw_untracked_dir=raw_dir,
        artifacts_dir=tmp_path / "no-artifacts",
    )
    assert plan["summary"]["total_venues"] == 5
    assert plan["summary"]["ready_paired_venues"] == 3
    assert plan["summary"]["readiness_buckets"]["paired_ready_one_side_captured"] == 1
    assert plan["summary"]["readiness_buckets"]["paired_ready_both_new"] == 2
    assert plan["summary"]["readiness_buckets"]["needs_direct_url_resolution"] == 1
    assert plan["summary"]["readiness_buckets"]["unsupported_direct_platform"] == 1

    # Rank #1 MUST be Bistro One (one-side captured quick-win) with upgraded order.toasttab.com URL!
    top = plan["venues"][0]
    assert top["canonical_id"] == "dr-001"
    assert top["readiness_bucket"] == "paired_ready_one_side_captured"
    assert top["primary_direct_url"] == "https://order.toasttab.com/online/bistro-one-southgate?diningOption=takeout"
    assert top["primary_direct_provenance"] == "maps_fleet_ordering_sources"
    assert top["primary_big3_capture_status"] == "complete"

    # Write full bundle and verify EVERY real provider orchestrator parses our emitted inputs cleanly!
    out_dir = tmp_path / "queue-out"
    written = planner.write_queue_bundle(plan, out_dir)
    cohort_md = Path(written["cohort_md"])
    ds_jsonl = Path(written["discovery_state_jsonl"])
    targets_dir = Path(written["provider_targets_dir"])
    sources_dir = Path(written["sources_dir"])

    dd_targets = orch_dd.parse_cohort(cohort_md)
    assert [t.store_id for t in dd_targets] == ["111111", "222222", "333333"]

    toast_targets = orch_toast.parse_cohort(cohort_md)
    assert len(toast_targets) == 1
    assert toast_targets[0].ordering_url == "https://order.toasttab.com/online/bistro-one-southgate?diningOption=takeout"

    clover_targets = orch_clover.parse_cohort(cohort_md)
    assert len(clover_targets) == 1
    assert clover_targets[0].key == "id-4VCYVP9ADSR41"

    ue_targets = orch_ue.load_targets(sources_dir)
    assert len(ue_targets) == 2

    gh_targets = orch_gh.load_targets(sources_dir)
    assert len(gh_targets) == 1 and gh_targets[0].key == "900111"

    am_targets = orch_am.discover(targets_dir / "activemenus-targets.json", tmp_path)
    assert len(am_targets) == 1 and am_targets[0].ordering_url == "https://www.fivestar.express/glue/express/83622?pickup=true"

    cn_targets = orch_cn.discover(targets_dir / "chownow-targets.json")
    assert len(cn_targets) == 1

    slice_targets = orch_slice.discover_targets([cohort_md, ds_jsonl])
    assert len(slice_targets) == 1

    bm_targets = orch_bm.parse_targets(ds_jsonl)
    assert len(bm_targets) == 1

    # Verify CLI filters (--cities, --exclude-chains, --only-ready)
    filtered = planner.plan_harvest_queue(
        reg_path,
        cohort_path=tmp_path / "no-cohort.md",
        pds_path=pds_path,
        menu_scraping_dir=menu_dir,
        raw_untracked_dir=raw_dir,
        artifacts_dir=tmp_path / "no-artifacts",
        cities=["Southgate"],
        exclude_chains=True,
        only_ready=True,
    )
    assert [v["canonical_id"] for v in filtered["venues"]] == ["dr-001"]

    # Verify --buckets and --min-big3-count wave filters
    wave_filtered = planner.plan_harvest_queue(
        reg_path,
        cohort_path=tmp_path / "no-cohort.md",
        pds_path=pds_path,
        menu_scraping_dir=menu_dir,
        raw_untracked_dir=raw_dir,
        artifacts_dir=tmp_path / "no-artifacts",
        buckets=["paired_ready_one_side_captured"],
        min_big3_count=3,
    )
    assert [v["canonical_id"] for v in wave_filtered["venues"]] == ["dr-001"]


def test_capture_scanner_separates_pickup_delivery_and_ignores_legacy_zero_option_toast(tmp_path: Path):
    menu_dir = tmp_path / "menu-scraping"
    (menu_dir / "doordash_spike").mkdir(parents=True)
    (menu_dir / "pickup-recaptures-20261106/orchestrated").mkdir(parents=True)
    (menu_dir / "toast_spike").mkdir(parents=True)

    # 1. DoorDash delivery-only complete harvest -> must NOT mark pickup as complete/partial
    (menu_dir / "doordash_spike/deliv-only.json").write_text(
        json.dumps({
            "store_id": "1001",
            "source_url": "https://www.doordash.com/store/deliv-only-1001/",
            "complete": True,
            "items": [{"item_id": "a", "item_page": {}}],
        }),
        encoding="utf-8",
    )
    # 2. DoorDash pickup harvest under pickup-recaptures-20261106/orchestrated/ -> marks pickup complete
    (menu_dir / "pickup-recaptures-20261106/orchestrated/spot-pickup-poisson-incremental-harvest.json").write_text(
        json.dumps({
            "store_id": "1002",
            "source_url": "https://www.doordash.com/store/spot-1002/?pickup=true",
            "complete": True,
            "items": [{"item_id": "a", "item_page": {}}, {"item_id": "b", "item_page": {}}],
        }),
        encoding="utf-8",
    )
    # 3. Legacy Toast DOM-only *-raw.json (0 option modals) -> stays not_started, logs legacy_no_options_items
    (menu_dir / "toast_spike/legacy-raw.json").write_text(
        json.dumps({
            "source_url": "https://order.toasttab.com/online/legacy-spot?diningOption=takeout",
            "complete": True,
            "options_captured": False,
            "result": [{"item_id": "t1", "name": "Soup"}, {"item_id": "t2", "name": "Salad"}],
        }),
        encoding="utf-8",
    )
    # 4. Real Toast modal checkpoint with 1 captured modal -> partial
    (menu_dir / "toast_spike/real-takeout.json").write_text(
        json.dumps({
            "source_url": "https://order.toasttab.com/online/real-spot?diningOption=takeout",
            "complete": False,
            "options_captured": True,
            "result": [
                {"item_id": "t1", "name": "Kabob", "modal_capture_status": "captured", "option_groups": [{"group": "Side"}]},
                {"item_id": "t2", "name": "Rice"},
            ],
        }),
        encoding="utf-8",
    )

    caps = planner.scan_existing_captures(menu_dir)
    dd_deliv = planner.lookup_capture_status(caps, "doordash", "https://www.doordash.com/store/deliv-only-1001/")
    assert dd_deliv["status"] == "not_started"
    assert dd_deliv["delivery_status"] == "complete"
    assert dd_deliv["delivery_items"] == 1

    dd_pick = planner.lookup_capture_status(caps, "doordash", "https://www.doordash.com/store/spot-1002/?pickup=true")
    assert dd_pick["status"] == "complete"
    assert dd_pick["items"] == 2

    t_legacy = planner.lookup_capture_status(caps, "toast", "https://order.toasttab.com/online/legacy-spot?diningOption=takeout")
    assert t_legacy["status"] == "not_started"
    assert t_legacy["legacy_no_options_items"] == 2

    t_real = planner.lookup_capture_status(caps, "toast", "https://order.toasttab.com/online/real-spot?diningOption=takeout")
    assert t_real["status"] == "partial"
    assert t_real["items"] == 1

    # 5. Cohort enrichment matches by DoorDash store_id even when canonical name has an extra word
    cohort_md = tmp_path / "cohort.md"
    cohort_md.write_text(
        "| # | Restaurant | City | DoorDash | First-party ordering provider | Direct ordering URL |\n"
        "| ---: | --- | --- | --- | --- | --- |\n"
        "| 1 | Turkish Village | Dearborn | https://www.doordash.com/store/turkish-village-dearborn-30070640/?pickup=true | SpotOn | https://order.spoton.com/659dbb4466be7ca1c108c21e/pickup |\n",
        encoding="utf-8",
    )
    reg = tmp_path / "reg.jsonl"
    reg.write_text(
        json.dumps(
            _make_venue(
                "dr-tv",
                "Turkish Village Cuisine",
                "Dearborn",
                {
                    "doordash": {"store_id": "30070640", "store_url": "https://www.doordash.com/store/30070640/"},
                    "spoton": {"store_url": "", "discovered_via": "maps_provider_fleet"},
                },
            )
        ) + "\n",
        encoding="utf-8",
    )
    plan = planner.plan_harvest_queue(
        reg,
        cohort_path=cohort_md,
        pds_path=tmp_path / "none.jsonl",
        menu_scraping_dir=menu_dir,
        raw_untracked_dir=tmp_path / "none",
        artifacts_dir=tmp_path / "none",
    )
    assert plan["venues"][0]["primary_direct_channel"] == "spoton"
    assert plan["venues"][0]["primary_direct_url"] == "https://order.spoton.com/659dbb4466be7ca1c108c21e/pickup"
    assert plan["venues"][0]["primary_direct_provenance"] == "cohort_md_by_dd_id"


def test_only_resolved_picker_and_organic_urls_can_enrich_google_listing(tmp_path):
    root = tmp_path / "google-maps-provider-discovery"
    results = root / "results"
    results.mkdir(parents=True)
    wrong = "https://www.doordash.com/store/new-peking-vancouver-32153457/"
    local = "https://www.doordash.com/store/new-peking-garden-city-238480/"
    (root / "panel").mkdir()
    (root / "panel/provider-urls.json").write_text(json.dumps([wrong]))
    record = {"result": "pickup_chooser", "source_id": "garden-city", "provider_sources": {
        "DoorDash": [
            {"method": "google_results_page", "target_url": wrong},
            {"method": "google_organic_result", "identity": "provider_url_address", "target_url": wrong},
            {"method": "google_chooser", "link_url": "/goto?url=opaque"},
            {"method": "google_sidebar", "target_url": wrong},
            {"method": "google_organic_result", "target_url": local},
        ],
        "Toast": [{"method": "google_locations_chooser", "target_url": "https://order.toasttab.com/online/local"}],
    }}
    path = results / "listing.json"
    doc = {"listing": {"source_id": "garden-city"}, "record": record, "evidence": ["panel"]}
    path.write_text(json.dumps(doc))
    assert planner.load_maps_fleet_url_enrichment(tmp_path) == {
        "garden-city": {"doordash": [local], "toast": ["https://order.toasttab.com/online/local"]}}
    record["source_id"] = "another-branch"
    path.write_text(json.dumps(doc))
    assert not planner.load_maps_fleet_url_enrichment(tmp_path)
    doc.pop("record")
    path.write_text(json.dumps(doc))
    assert not planner.load_maps_fleet_url_enrichment(tmp_path)


def test_conflicting_doordash_id_cannot_replace_known_branch():
    local = "https://www.doordash.com/store/238480/"
    other = "https://www.doordash.com/store/new-peking-vancouver-32153457/"
    for info in ({"store_id": "238480", "store_url": local}, {"store_url": local}):
        venue = _make_venue("v", "New Peking", "Garden City", {"doordash": info}, google_id="g")
        candidate = planner._pick_best_url_for_channel(
            "doordash", venue=venue, channel_info=info, cohort_idx={}, cohort_dd_idx={},
            supp_idx={}, maps_idx={"g": {"doordash": [other]}}, pds_idx={}, ev_idx={}, allow_derived=True)
        assert planner.extract_doordash_store_id(candidate["url"]) == "238480"


def _pick(provider, info, flags, **sources):
    venue = _make_venue("v", "Cafe", "Taylor", {provider: info}, google_id="g")
    if isinstance(flags, list):
        venue["provider_review_candidates"] = flags
    else:
        venue.update(flags)
    before = json.dumps(venue)
    indexes = dict(cohort_idx={}, cohort_dd_idx={}, supp_idx={}, maps_idx={}, pds_idx={}, ev_idx={})
    result = planner._pick_best_url_for_channel(
        provider, venue=venue, channel_info=info, allow_derived=True, **{**indexes, **sources})
    assert json.dumps(venue) == before  # Never consume the registry's pending review.
    return result


def test_toast_wrong_branch_cannot_displace_registry_via_an_alias():
    valid = "https://toast.app/r/flame-subs-dearborn-13730-michigan-avenue"
    wrong_slug = "flame-subs-22028-ford-road"
    wrong = f"https://order.toasttab.com/online/{wrong_slug}"
    info = {"store_url": valid, "store_id": "guid", "discovered_via": "marketplace_discovery"}
    flags = [{"channel": "toast", "url": f"https://toast.app/r/{wrong_slug}",
              "reasons": ["different_street_number"]}]
    candidate = _pick("toast", info, flags, maps_idx={"g": {"toast": [wrong + "/item-drink?ref=x", wrong]}})
    assert candidate["url"] == "https://order.toasttab.com/online/flame-subs-dearborn-13730-michigan-avenue?diningOption=takeout"
    assert candidate["url_provenance"].startswith("registry:")
    # A catalog GUID alone cannot establish that a conflicting address in a slug is correct.
    only_flagged = _pick("toast", {**info, "store_url": wrong}, flags)
    assert not only_flagged["url"] and only_flagged["missing_reason"] == "provider_review_required"


def test_review_link_cannot_return_via_cohort_supplement_or_old_discovery():
    url = "https://www.clover.com/online-ordering/cafe"
    old = {"provider_discovery": [{"findings": [
        {"channel": "clover", "url": url, "review": "unverified_search_result"}]}]}
    nc = ("cafe", "taylor")
    saved = {nc: {"clover": (url, "saved")}}
    legacy = {nc: {"clover": [url + "?ref=old"]}}
    candidate = _pick("clover", {}, old, cohort_idx=saved, supp_idx=saved, pds_idx=legacy, ev_idx=legacy)
    assert candidate["url"] is None
    assert candidate["review_reasons"] == ["unverified_search_result"]


def test_same_host_different_location_remains_a_candidate():
    host = "https://cafe.square.site/"
    flags = [{"channel": "square", "url": host + "?location_id=OTHER", "reasons": ["closed_source"]}]
    links = [host + "?fulfillment=PICKUP&location_id=OTHER", host + "?location_id=HERE"]
    candidate = _pick("square", {}, flags, maps_idx={"g": {"square": links}})
    assert candidate["url"] == "https://cafe.square.site?location_id=HERE"


def test_wrong_store_id_cannot_supply_another_providers_cohort_link():
    url = "https://www.doordash.com/store/other-cafe-42/"
    venue = _make_venue("v", "Cafe", "Taylor", {"doordash": {"store_url": url}, "toast": {}})
    venue["provider_review_candidates"] = [
        {"channel": "doordash", "url": url, "reasons": ["store_on_another_branch"]},
    ]
    candidate = planner._pick_best_url_for_channel(
        "toast", venue=venue, channel_info={}, cohort_idx={},
        cohort_dd_idx={"42": {"toast": ("https://order.toasttab.com/online/other", "cohort")}},
        supp_idx={}, maps_idx={}, pds_idx={}, ev_idx={}, allow_derived=True)
    assert candidate["url"] is None


def test_reported_missing_listing_blocks_only_the_reviewed_store_id():
    flags = [{"channel":"grubhub", "url":"https://www.grubhub.com/restaurant/old/15638808",
              "reasons":["listing_reported_missing"]}]
    def pick(sid):
        return _pick("grubhub", {"store_id":sid, "store_url":"https://www.grubhub.com/restaurant/cafe/"+sid,
                                  "discovered_via":"marketplace_discovery"}, flags)
    assert pick("15638808")["missing_reason"] == "provider_review_required"
    assert pick("15638809")["url"].endswith("15638809")


def test_label_alone_cannot_claim_another_branch_but_catalog_id_can_resolve_an_alias():
    link = "https://www.doordash.com/store/cafe-42/"
    flags = [{"channel": "doordash", "url": link, "reasons": ["store_on_another_branch"]}]
    maps = {"g": {"doordash": ["https://www.doordash.com/store/different-slug-42/?pickup=true"]}}
    missing = _pick("doordash", {}, flags, maps_idx=maps)
    assert missing["url"] is None and missing["missing_reason"] == "provider_review_required"

    # A weak observation of a known ID does not veto the independent marketplace catalog.
    flags[0]["reasons"] = ["unverified_search_result"]
    info = {"store_id": "42", "store_url": "https://www.doordash.com/store/42/",
            "discovered_via": "marketplace_discovery"}
    known = _pick("doordash", info, flags, maps_idx=maps)
    assert known["url_provenance"].startswith("registry:")
    assert planner.extract_doordash_store_id(known["url"]) == "42"
    assert known["review_reasons"] == ["unverified_search_result"]


@pytest.mark.parametrize("provider,local,other", [
    ("grubhub", "https://www.grubhub.com/restaurant/cafe/901", "https://www.grubhub.com/restaurant/cafe/902"),
    ("ubereats", "https://www.ubereats.com/store/cafe/QXhsSH0yVSeESCNVX6sQDQ",
     "https://www.ubereats.com/store/cafe/-K-sm2uxRoOfrSNYhEphcA"),
    ("beyondmenu", "https://www.beyondmenu.com/123/taylor/cafe.aspx", "https://www.beyondmenu.com/124/taylor/cafe.aspx"),
])
def test_enrichment_must_match_the_store_id_in_the_registry_url(provider, local, other):
    candidate = _pick(provider, {"store_url": local}, [], maps_idx={"g": {provider: [other]}})
    assert candidate["url"] == local


def test_toast_url_normalization_strips_item_deep_links_and_rejects_truncated_ellipses():
    # 1. Strip /item-... deep links down to the storefront root (e.g. Yoshi Southwest)
    deep = (
        "https://order.toasttab.com/online/yoshi-hibachi-southwest-2709-s-fort-st/"
        "item-salmon-full_3b801024-be08-4592-94ac-4ff3440a2ca9?diningOption=takeout"
    )
    url, tag, err = planner.normalize_provider_url("toast", deep, venue_name="Yoshi Hibachi Grille Southwest", venue_city="Detroit")
    assert err is None
    assert tag == "normalized_toast_deep_link"
    assert url == "https://order.toasttab.com/online/yoshi-hibachi-southwest-2709-s-fort-st?diningOption=takeout"

    # 2. Reject truncated snippet ellipsis URLs (e.g. capitolbistro...)
    url, tag, err = planner.normalize_provider_url("toast", "https://order.toasttab.com/online/capitolbistro...")
    assert url is None and err == "truncated_url_ellipsis"

    # 3. Preserve legitimate rebrand/former-tenant Toast slugs (e.g. Yoshi Inkster reusing bbq-central slug)
    for raw, name, city, expected_slug in [
        ("https://toast.app/r/bbq-central-inkster-location-1549-middlebelt-road", "Yoshi Hibachi Grille - Inkster", "Inkster", "bbq-central-inkster-location-1549-middlebelt-road"),
        ("https://toast.app/r/bigmoeskitchen-dearborn", "Big Moe's Kitchen - Dearborn", "Dearborn", "bigmoeskitchen-dearborn"),
        ("https://toast.app/r/krum-1977-1035-mason-street", "KRÜM 1977 Pizza Club", "Dearborn", "krum-1977-1035-mason-street"),
        ("https://order.toasttab.com/online/west-dearborn", "Paradise Street Eats & Biryani", "Dearborn", "west-dearborn"),
    ]:
        u, _, e = planner.normalize_provider_url("toast", raw, venue_name=name, venue_city=city, allow_derived=True)
        assert e is None and u == f"https://order.toasttab.com/online/{expected_slug}?diningOption=takeout"

    # Advisory helper still flags zero-token-overlap slugs for human glance without blocking rebrands
    assert not planner._toast_app_slug_matches_venue("bbq-central-inkster-location-1549-middlebelt-road", "Yoshi Hibachi Grille - Inkster", "Inkster")
    assert planner._toast_app_slug_matches_venue("krum-1977-1035-mason-street", "KRÜM 1977 Pizza Club", "Dearborn")


def test_square_url_prefers_location_qualified_discovery_over_bare_host():
    bare = "https://pink-garlic-indian-cuisine.square.site"
    qualified = (
        "https://pink-garlic-indian-cuisine.square.site/"
        "?owg-fulfillment=pickup&fulfillment=PICKUP&location=11eed80a1c57ff8d941e3cecef6dbac6&location_id=L5CT4TPKS4CKA"
    )
    info = {"store_url": bare, "discovered_via": "maps_provider_fleet"}
    venue = _make_venue("v", "Pink Garlic Indian Cuisine-Allen Park", "Allen Park", {"square": info}, google_id="g")
    nc = (planner.norm_text("Pink Garlic Indian Cuisine-Allen Park"), planner.norm_text("Allen Park"))
    candidate = planner._pick_best_url_for_channel(
        "square", venue=venue, channel_info=info, cohort_idx={}, cohort_dd_idx={},
        supp_idx={}, maps_idx={"g": {"square": [bare]}},
        pds_idx={nc: {"square": [qualified]}}, ev_idx={}, allow_derived=True,
    )
    assert candidate["url_provenance"] == "provider_discovery_state"
    assert "location_id=L5CT4TPKS4CKA" in candidate["url"]
    assert "location=11eed80a1c57ff8d941e3cecef6dbac6" in candidate["url"]

