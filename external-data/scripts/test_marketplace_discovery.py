"""Offline unit and regression tests for marketplace_discovery."""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from marketplace_discovery.doordash import (  # noqa: E402
    DoorDashBrowseAdapter,
    classify_doordash_store,
    extract_facet_stores,
    is_non_restaurant_carousel_title,
    parse_flight_stream,
)
from marketplace_discovery.engine import resolve_datacenter_proxy  # noqa: E402
from marketplace_discovery.grubhub import (  # noqa: E402
    GrubhubBrowseAdapter,
    classify_grubhub_store,
    extract_grubhub_stores,
    is_non_restaurant_grubhub_label,
)
from marketplace_discovery.models import DiscoveredStore, SurfaceTarget, merge_store_records  # noqa: E402
from marketplace_discovery.pacing import BrowsePacer  # noqa: E402
from marketplace_discovery.storage import DiscoveryStorage  # noqa: E402
from marketplace_discovery.toast import (  # noqa: E402
    ToastBrowseAdapter,
    extract_toast_restaurants,
    parse_place_details,
)
from marketplace_discovery.ubereats import (  # noqa: E402
    UberEatsBrowseAdapter,
    decode_pl_param,
    extract_ubereats_stores,
    is_non_restaurant_ubereats_label,
)


def _make_sample_json_card(
    *,
    store_id: str = "51045167",
    name: str = "Manuels Taco Hut",
    desc: str = "$ • Mexican, Casual Dining",
    is_retail: str = "false",
    bvid: str | None = "0",
    spvid: str | None = "1",
    uri: str = "store/51045167/?pickup=false",
    lat: float | None = 42.257008,
    lng: float | None = -83.21954,
    stringify_graphql: bool = False,
) -> dict:
    logging = {
        "store_id": store_id,
        "business_id": "24454441",
        "place_id": "place-123",
        "store_name": name,
        "star_rating": "4.7",
        "num_star_rating": "67",
        "price_range": 1.0,
        "store_distance_in_miles": 5.2,
        "delivery_available": True,
        "pickup_available": True,
        "next_open_time": "2026-12-06T21:26:49Z",
        "next_close_time": "2026-12-07T01:40:00Z",
        "delivery_fee_amount": 0.0,
        "final_delivery_fee_line_str": "$0 delivery fee",
        "display_image_url": "https://img.cdn4dd.com/sample.png",
        "store_primary_vertical_ids": "1,192",
    }
    if bvid is not None:
        logging["business_vertical_id"] = bvid
    if spvid is not None:
        logging["store_primary_vertical_id"] = spvid
    if lat is not None:
        logging["store_latitude"] = lat
    if lng is not None:
        logging["store_longitude"] = lng

    custom = {
        "store_id": store_id,
        "is_currently_available": True,
        "rating": {"average_rating": 4.7, "display_num_ratings": "(50+)"},
        "window_shopping": {
            "cards": [{"card_id": "card.preview_item:1", "name": "Taco Dinner", "price": "$17.40"}]
        },
    }
    click_data = {"uri": uri, "domain": "https://www.doordash.com/"}

    if stringify_graphql:
        text_custom = [
            {"key": "is_retail", "value": is_retail},
            {"key": "eta_display_string", "value": "5.2 mi • 36 min"},
        ]
        return {
            "id": f"row.store:{store_id}:0",
            "component": {"id": "row.store", "category": "row"},
            "text": {"title": name, "description": desc, "custom": text_custom},
            "events": {"click": {"name": "navigate", "data": json.dumps(click_data)}},
            "logging": json.dumps(logging),
            "custom": json.dumps(custom),
        }

    return {
        "id": f"row.store:{store_id}:0",
        "component": {"id": "row.store", "category": "row"},
        "text": {
            "title": name,
            "description": desc,
            "custom": {"is_retail": is_retail, "eta_display_string": "5.2 mi • 36 min"},
        },
        "events": {"click": {"name": "navigate", "data": click_data}},
        "logging": logging,
        "custom": custom,
    }


def test_extract_homepage_and_graphql_cards():
    adapter = DoorDashBrowseAdapter()

    # 1. Dict-style homepage gateway JSON
    home_payload = {"body": [{"id": "store_feed", "body": [_make_sample_json_card()]}]}
    stores = adapter.parse_response(
        "https://www.doordash.com/unified-gateway/cx/v3/feed/homepage?cursor=abc",
        "application/json",
        json.dumps(home_payload).encode("utf-8"),
        surface_label="homepage",
    )
    assert len(stores) == 1
    st = stores[0]
    assert st.store_id == "51045167"
    assert st.business_id == "24454441"
    assert st.name == "Manuels Taco Hut"
    assert st.latitude == pytest.approx(42.257008)
    assert st.longitude == pytest.approx(-83.21954)
    assert st.cuisines == ["Mexican", "Casual Dining"]
    assert st.rating == pytest.approx(4.7)
    assert st.rating_count == 67
    assert st.is_restaurant is True
    assert st.featured_items == [{"card_id": "card.preview_item:1", "name": "Taco Dinner", "price": "$17.40"}]

    # 2. Stringified GraphQL searchWithFilterFacetFeed JSON
    gql_payload = {
        "data": {
            "searchWithFilterFacetFeed": {
                "body": [
                    {
                        "id": "Search Results",
                        "body": [
                            _make_sample_json_card(
                                store_id="44202345",
                                name="Dearborn Pizza Kitchen",
                                desc="$$ • Pizza, Italian",
                                stringify_graphql=True,
                            )
                        ],
                    }
                ]
            }
        }
    }
    gql_stores = adapter.parse_response(
        "https://www.doordash.com/graphql/searchWithFilterFacetFeed?operation=searchWithFilterFacetFeed",
        "application/json",
        json.dumps(gql_payload).encode("utf-8"),
        surface_label="top_bar:pizza",
    )
    assert len(gql_stores) == 1
    g = gql_stores[0]
    assert g.store_id == "44202345"
    assert g.cuisines == ["Pizza", "Italian"]
    assert g.is_restaurant is True
    assert g.discovered_via == ["top_bar:pizza"]


def test_parse_flight_stream_with_utf8_t_chunks_and_refs():
    logging_json = json.dumps(
        {
            "store_id": "998877",
            "store_name": "Café Olé",
            "store_latitude": 42.21,
            "store_longitude": -83.20,
            "business_vertical_id": "0",
            "star_rating": "4.8",
            "num_star_rating": "142",
        },
        ensure_ascii=False,
    )
    logging_bytes_len = len(logging_json.encode("utf-8"))
    row_obj = {
        "id": "row.store:998877:0",
        "component": {"id": "row.store", "category": "row"},
        "text": {"title": "Café Olé", "description": "$$ • Mexican, Coffee", "custom": {"is_retail": "false"}},
        "events": {"click": {"name": "navigate", "data": {"uri": "store/998877/?pickup=false"}}},
        "logging": "$9a",
        "custom": {"store_id": "998877", "is_currently_available": True},
    }
    stream = f"9a:T{logging_bytes_len:x},{logging_json}10:{json.dumps(row_obj)}\n"
    html = f"<html><body><script>self.__next_f.push([1,{json.dumps(stream)}])</script></body></html>"

    rows = parse_flight_stream(html)
    assert "9a" in rows
    assert "10" in rows

    stores = extract_facet_stores(rows, surface_label="homepage", flight_rows=rows)
    assert len(stores) == 1
    assert stores[0].name == "Café Olé"
    assert stores[0].latitude == pytest.approx(42.21)
    assert stores[0].rating_count == 142
    assert stores[0].is_restaurant is True


def test_classification_excludes_grocery_retail_liquor_and_gift_cards():
    # Grocery (bvid=68)
    assert classify_doordash_store(
        business_vertical_id="68", is_retail_flag=True, uri_prefix="convenience/store",
        cuisines=["Grocery", "Convenience"], description="$$$ • Grocery, Convenience"
    )[0] is False

    # Gift Card Store (tricky: is_retail=false and store/ URI, caught by bvid=398)
    is_rest, reason = classify_doordash_store(
        business_vertical_id="398", is_retail_flag=False, uri_prefix="store",
        cuisines=["Gift Card", "Gift"], description="$$ • Gift Card, Gift"
    )
    assert is_rest is False
    assert "398" in reason

    # Alcohol store (bvid=168)
    assert classify_doordash_store(
        business_vertical_id="168", is_retail_flag=True, uri_prefix="convenience/store",
        cuisines=["Alcohol", "Beer"], description="$$$ • Alcohol, Beer"
    )[0] is False

    # Restaurant with bvid=None (like Thai Place / Culver's)
    assert classify_doordash_store(
        business_vertical_id=None, is_retail_flag=False, uri_prefix="store",
        cuisines=["Thai", "Fried Rice"], description="$$ • Thai, Fried Rice"
    )[0] is True

    # Non-restaurant carousel titles
    assert is_non_restaurant_carousel_title("See All Grocery") is True
    assert is_non_restaurant_carousel_title("See All Home essentials") is True
    assert is_non_restaurant_carousel_title("See All Local liquor stores") is True
    assert is_non_restaurant_carousel_title("See All Retail stores delivered") is True
    assert is_non_restaurant_carousel_title("See All Most popular local restaurants") is False
    assert is_non_restaurant_carousel_title("See All Quick and affordable dinners") is False
    assert is_non_restaurant_carousel_title("See All Deals for you") is False
    assert is_non_restaurant_carousel_title("Healthy") is False


def test_parse_rsc_x_component_response():
    adapter = DoorDashBrowseAdapter()
    assert adapter.should_capture_response(
        "https://www.doordash.com/search/store/Pizza?suggestion_type=cuisine&_rsc=4ztgw",
        "fetch",
        "text/x-component",
    ) is True
    logging_json = json.dumps(
        {"store_id": "555111", "store_name": "Metro Pizza", "store_latitude": 42.22, "store_longitude": -83.19, "business_vertical_id": "0"}
    )
    row_obj = {
        "id": "row.store:555111:0",
        "component": {"id": "row.store", "category": "row"},
        "text": {"title": "Metro Pizza", "description": "$$ • Pizza", "custom": {"is_retail": "false"}},
        "events": {"click": {"name": "navigate", "data": {"uri": "store/555111/?pickup=false"}}},
        "logging": "$a1",
        "custom": {"store_id": "555111"},
    }
    rsc_body = f"a1:T{len(logging_json.encode('utf-8')):x},{logging_json}b2:{json.dumps(row_obj)}\n".encode("utf-8")
    stores = adapter.parse_response(
        "https://www.doordash.com/search/store/Pizza?suggestion_type=cuisine&_rsc=4ztgw",
        "text/x-component",
        rsc_body,
        surface_label="top_bar:pizza",
    )
    assert len(stores) == 1
    assert stores[0].name == "Metro Pizza"
    assert stores[0].latitude == pytest.approx(42.22)
    assert stores[0].is_restaurant is True


def test_merge_store_records_enriches_and_preserves_non_restaurant():
    # Initial lighter observation from categories page (no lat/lon, no bvid)
    light = DiscoveredStore(
        platform="doordash",
        store_id="12345",
        name="Thai Place",
        store_url="https://www.doordash.com/store/12345/",
        rating=4.6,
        rating_count=120,
        is_restaurant=True,
        classification_reason="store_uri_default",
        discovered_via=["see_all:most_loved"],
    ).to_dict()
    rich = DiscoveredStore(
        platform="doordash",
        store_id="12345",
        name="Thai Place",
        store_url="https://www.doordash.com/store/12345/",
        business_id="999",
        latitude=42.201,
        longitude=-83.205,
        cuisines=["Thai", "Fried Rice"],
        description="$$ • Thai, Fried Rice",
        business_vertical_id="0",
        is_restaurant=True,
        classification_reason="business_vertical_id=0",
        discovered_via=["homepage"],
    ).to_dict()
    merged = merge_store_records(light, rich)
    assert merged["latitude"] == pytest.approx(42.201)
    assert merged["business_id"] == "999"
    assert merged["cuisines"] == ["Thai", "Fried Rice"]
    assert merged["discovered_via"] == ["see_all:most_loved", "homepage"]
    assert merged["is_restaurant"] is True

    # Non-restaurant signal from another view wins over weak default
    retail_obs = DiscoveredStore(
        platform="doordash",
        store_id="777",
        name="Target",
        business_vertical_id="10610006",
        is_retail_flag=True,
        uri_prefix="convenience/store",
        is_restaurant=False,
        classification_reason="non_restaurant_bvid:10610006",
        discovered_via=["homepage"],
    ).to_dict()
    weak_obs = DiscoveredStore(
        platform="doordash",
        store_id="777",
        name="Target",
        is_restaurant=True,
        classification_reason="store_uri_default",
        discovered_via=["see_all:deals"],
    ).to_dict()
    assert merge_store_records(weak_obs, retail_obs)["is_restaurant"] is False
    assert merge_store_records(retail_obs, weak_obs)["is_restaurant"] is False


def test_pacer_covers_human_regimes_and_scales_cleanly():
    pacer = BrowsePacer(seed=42, scale=0.0)
    scroll_regimes = set()
    for _ in range(400):
        ev = asyncio.run(pacer.sleep_scroll())
        assert ev.seconds == 0.0
        scroll_regimes.add(ev.regime)
    assert {"dedicated_scroll", "reading_card", "tv_distraction_short"}.issubset(scroll_regimes)

    trans_regimes = set()
    for _ in range(300):
        ev = asyncio.run(pacer.sleep_transition())
        assert ev.seconds == 0.0
        trans_regimes.add(ev.regime)
    assert {"dedicated_browsing", "distracted_by_tv", "using_bathroom", "getting_food"} == trans_regimes

    # Scale 1.0 samples stay within realistic positive bounds
    live_pacer = BrowsePacer(seed=7, scale=1.0)
    t_ev = live_pacer.sample_transition_pause()
    assert 5.0 <= t_ev.seconds <= 480.0


def test_storage_atomic_checkpoint_resume_and_exports(tmp_path: Path):
    raw_dir = tmp_path / "raw"
    derived_dir = tmp_path / "derived"
    st = DiscoveryStorage(
        raw_dir=raw_dir,
        derived_dir=derived_dir,
        output_prefix="doordash-test",
        platform="doordash",
        address="Southgate, MI, USA",
        route_id="webshare-static-05",
    )
    with st.lock():
        st.load_or_init(resume=False)
        st.merge_discovered_surfaces(
            [
                SurfaceTarget("homepage", "homepage", "Homepage", "https://www.doordash.com/home"),
                SurfaceTarget("top_bar:pizza", "top_bar", "Top bar: Pizza", "https://www.doordash.com/search/store/Pizza"),
            ]
        )
        new_tot, new_rest = st.upsert_stores(
            [
                DiscoveredStore(platform="doordash", store_id="1", name="Joe's Pizza", latitude=42.2, longitude=-83.2, is_restaurant=True, discovered_via=["homepage"]),
                DiscoveredStore(platform="doordash", store_id="2", name="Meijer", business_vertical_id="68", is_restaurant=False, classification_reason="non_restaurant_bvid:68", discovered_via=["homepage"]),
            ]
        )
        assert (new_tot, new_rest) == (2, 1)
        st.save_checkpoint(pacing_summary={"total_sleep_s": 12.5})
        outputs = st.export_derived()

    rest_lines = Path(outputs["restaurants_jsonl"]).read_text().strip().splitlines()
    all_lines = Path(outputs["all_stores_jsonl"]).read_text().strip().splitlines()
    assert len(rest_lines) == 1
    assert json.loads(rest_lines[0])["name"] == "Joe's Pizza"
    assert len(all_lines) == 2
    assert "Joe's Pizza" in Path(outputs["restaurants_csv"]).read_text()
    assert "Meijer" not in Path(outputs["restaurants_csv"]).read_text()

    # Resume reloads persisted state cleanly
    st2 = DiscoveryStorage(
        raw_dir=raw_dir,
        derived_dir=derived_dir,
        output_prefix="doordash-test",
        platform="doordash",
        address="Southgate, MI, USA",
        route_id="webshare-static-05",
    )
    with st2.lock():
        loaded = st2.load_or_init(resume=True)
        assert len(loaded["stores"]) == 2
        assert len(loaded["surfaces"]) == 2


def test_proxy_policy_refuses_missing_and_residential_routes(tmp_path: Path):
    pool_path = tmp_path / "pool.json"
    secrets_path = tmp_path / "secrets.env"
    pool_path.write_text(
        json.dumps(
            {
                "providers": {
                    "dc": {
                        "kind": "static",
                        "auth": {"username_env": "U_DC", "password_env": "P_DC"},
                        "endpoints": [{"id": "dc-1", "host": "10.0.0.1", "port": 8080, "label": "Test DC"}],
                    },
                    "res-detroit": {
                        "kind": "rotating_residential",
                        "host": "10.0.0.2",
                        "port": 9090,
                        "auth": {"username_template_env": "U_RES", "password_env": "P_RES"},
                    },
                }
            }
        )
    )
    secrets_path.write_text('export U_DC="user1"\nexport P_DC="pass1"\nexport U_RES="res-{session_code}"\nexport P_RES="respass"\n')

    with pytest.raises(RuntimeError, match="requires a configured datacenter proxy"):
        resolve_datacenter_proxy("", pool_path=pool_path, secrets_path=secrets_path)

    with pytest.raises(RuntimeError, match="residential proxy"):
        resolve_datacenter_proxy("res-detroit", pool_path=pool_path, secrets_path=secrets_path)

    pw_proxy, meta = resolve_datacenter_proxy("dc-1", pool_path=pool_path, secrets_path=secrets_path)
    assert pw_proxy["server"] == "http://10.0.0.1:8080"
    assert meta == {"route_id": "dc-1", "proxy_kind": "static", "proxy_label": "Test DC"}
    assert "pass1" not in json.dumps(meta)


def test_interruption_detection():
    adapter = DoorDashBrowseAdapter()
    assert adapter.detect_interruption("https://identity.doordash.com/auth?foo=1", "Sign In", "", 200).kind == "login_required"
    assert adapter.detect_interruption("https://www.doordash.com/home", "Just a moment...", "Checking your browser", 200).kind == "challenge"
    assert adapter.detect_interruption("https://www.doordash.com/home", "DoorDash", "", 429).kind == "rate_limited"
    assert adapter.detect_interruption("https://www.doordash.com/home", "DoorDash", "Restaurants near you", 200) is None


def _make_grubhub_entity(
    *,
    restaurant_id: str = "975290",
    name: str = "Taco Bell",
    merchant_types: list[str] | None = None,
    cuisines: list[str] | None = None,
    open_now: bool = True,
) -> dict:
    return {
        "restaurant_id": restaurant_id,
        "merchant_id": "WRJWQMDzEei6aPmP2RjRcQ",
        "restaurant_hash": "d6c11c502ea9ed3727f994d5dd1d20a8",
        "brand_id": "brand-1",
        "brand_name": name,
        "chain_id": "chain-1",
        "chain_name": name,
        "name": name,
        "merchant_url_path": "taco-bell-12260-fort-st-southgate",
        "pickup": True,
        "delivery": True,
        "open": open_now,
        "next_closed_at": "2026-12-07T05:00:00.000Z",
        "price_rating": 1.0,
        "distance_from_location": "0.64",
        "delivery_time_estimate_lower_bound": 26,
        "delivery_time_estimate_upper_bound": 41,
        "delivery_fee": {"price": 299, "currency": "USD"},
        "delivery_minimum": {"price": 0, "currency": "USD"},
        "ratings": {"rating_count": 1415.0, "rating_bayesian10_point": 4.6, "actual_rating_value": 4.55},
        "cuisines": cuisines if cuisines is not None else ["Mexican", "Fast Food", "Tacos"],
        "merchant_types": merchant_types if merchant_types is not None else [],
        "phone_number": {"country_code": "1", "phone_number": "7342851061"},
        "address": {
            "street_address": "12260 Fort St",
            "address_locality": "Southgate",
            "address_region": "MI",
            "postal_code": "48195",
            "latitude": "42.21570968",
            "longitude": "-83.18160248",
        },
        "media_image": {
            "base_url": "https://res.cloudinary.com/grubhub/image/upload/",
            "public_id": "sample123",
            "format": "jpg",
        },
        "menu_items": [{"id": 101, "name": "Crunchwrap Supreme", "price": {"price": 599}}],
    }


def test_grubhub_topics_and_search_listing_parsing():
    adapter = GrubhubBrowseAdapter()

    # 1. topics-gateway/v1/topic/content response
    topics_url = "https://api-gtm.grubhub.com/topics-gateway/v1/topic/content?pageSource=HOME&topicSource=search%2Flisting"
    assert adapter.should_capture_response(topics_url, "fetch", "application/json") is True
    topics_payload = {
        "object": {
            "data": {
                "content": [
                    {"entity": _make_grubhub_entity()},
                    {"entity": {"non_restaurant_promo": True}},  # skipped cleanly
                ],
                "pagination": {"current": 1, "total_pages": 9},
            }
        }
    }
    stores = adapter.parse_response(
        topics_url, "application/json", json.dumps(topics_payload).encode("utf-8"), surface_label="homepage"
    )
    assert len(stores) == 1
    st = stores[0]
    assert st.platform == "grubhub"
    assert st.store_id == "975290"
    assert st.store_url == "https://www.grubhub.com/restaurant/taco-bell-12260-fort-st-southgate/975290"
    assert st.street_address == "12260 Fort St"
    assert st.city == "Southgate"
    assert st.state == "MI"
    assert st.postal_code == "48195"
    assert st.phone == "7342851061"
    assert st.latitude == pytest.approx(42.21570968)
    assert st.longitude == pytest.approx(-83.18160248)
    assert st.delivery_fee_amount == pytest.approx(2.99)
    assert st.eta_str == "26-41 min"
    assert st.rating == pytest.approx(4.6)
    assert st.rating_count == 1415
    assert st.is_restaurant is True
    assert st.featured_items == [{"card_id": "101", "name": "Crunchwrap Supreme", "price": "$5.99"}]

    # 2. restaurants/search/search_listing response (including closed store + sponsored + retail exclusion)
    listing_url = (
        "https://api-gtm.grubhub.com/restaurants/search/search_listing?"
        "location=POINT(-83.19381714%2042.21392822)&geohash=dpsb4uu1gw9f&pageSize=36"
    )
    assert adapter.should_capture_response(listing_url, "fetch", "application/json") is True
    listing_payload = {
        "pager": {"current_page": 1, "total_pages": 2},
        "results": [
            _make_grubhub_entity(restaurant_id="1001", name="Closed Pizza Spot", cuisines=["Pizza"], open_now=False),
            _make_grubhub_entity(
                restaurant_id="1002",
                name="7-Eleven",
                merchant_types=["CONVENIENCE", "ALCOHOL_STORE"],
                cuisines=["Convenience", "Alcohol", "Pizza"],
            ),
        ],
    }
    res = adapter.parse_response(
        listing_url, "application/json", json.dumps(listing_payload).encode("utf-8"), surface_label="cuisine:pizza"
    )
    assert len(res) == 2
    assert res[0].is_restaurant is True
    assert res[0].is_currently_available is False
    assert res[1].is_restaurant is False
    assert "ALCOHOL_STORE" in res[1].classification_reason
    assert adapter._location_coords == {"longitude": "-83.19381714", "latitude": "42.21392822", "geohash": "dpsb4uu1gw9f"}
    assert adapter._last_pager == {"current_page": 1, "total_pages": 2}


def test_grubhub_classification_facets_and_interruption():
    assert classify_grubhub_store(name="A Budding Florist", merchant_types=["FLOWERS"], cuisines=[]) == (
        True, "review_flower_merchant")
    assert classify_grubhub_store(name="Edible Arrangements", merchant_types=["FLOWERS"], cuisines=["Dessert"]) == (
        True, "merchant_types_present")
    assert classify_grubhub_store(name="Flowers and Gifts", merchant_types=["FLOWERS", "GROCERY_ITEMS"],
                                  cuisines=["Grocery"])[0] is False
    assert classify_grubhub_store(merchant_types=[], cuisines=["Pizza", "Italian"])[0] is True
    assert classify_grubhub_store(merchant_types=["ALCOHOL_STORE"], cuisines=["Alcohol", "American"])[0] is False
    assert classify_grubhub_store(merchant_types=[], cuisines=["Convenience", "Candy", "Pizza"])[0] is False
    assert classify_grubhub_store(merchant_types=[], cuisines=["Alcohol"])[0] is False
    assert is_non_restaurant_grubhub_label("Grocery") is True
    assert is_non_restaurant_grubhub_label("Alcohol") is True
    assert is_non_restaurant_grubhub_label("Healthy") is False
    assert is_non_restaurant_grubhub_label("Pizza") is False

    adapter = GrubhubBrowseAdapter()
    # Metadata facet_list capture merges open_now:true (/lets-eat) + open_now:false (/search)
    meta_open_only = {
        "search_result": {
            "facet_list": [
                {
                    "id": "cuisine",
                    "values": [
                        {"value": "Pizza", "count": 46, "link_fragment": "facet=cuisine%3APizza"},
                        {"value": "Steak", "count": 12, "link_fragment": "facet=cuisine%3ASteak"},
                    ],
                }
            ]
        }
    }
    assert adapter.parse_response(
        "https://api-gtm.grubhub.com/restaurants/search?pageSize=0&geohash=dpsb4uu1gw9f",
        "application/json",
        json.dumps(meta_open_only).encode("utf-8"),
        surface_label="homepage",
    ) == []
    assert adapter._saw_include_closed_facets is False
    assert [f["value"] for f in adapter._cuisine_facets] == ["Pizza", "Steak"]

    meta_include_closed = {
        "search_result": {
            "facet_list": [
                {
                    "id": "cuisine",
                    "values": [
                        {"value": "Pizza", "count": 154, "link_fragment": "facet=cuisine%3APizza"},
                        {"value": "Seafood", "count": 42, "link_fragment": "facet=cuisine%3ASeafood"},
                    ],
                }
            ]
        }
    }
    assert adapter.parse_response(
        "https://api-gtm.grubhub.com/restaurants/search?pageSize=0&facet=open_now%3Afalse&geohash=dpsb4uu1gw9f",
        "application/json",
        json.dumps(meta_include_closed).encode("utf-8"),
        surface_label="search:all_restaurants",
    ) == []
    assert adapter._saw_include_closed_facets is True
    assert adapter._cuisine_facets == [
        {"value": "Pizza", "count": 154, "link_fragment": "facet=cuisine%3APizza"},
        {"value": "Steak", "count": 12, "link_fragment": "facet=cuisine%3ASteak"},
        {"value": "Seafood", "count": 42, "link_fragment": "facet=cuisine%3ASeafood"},
    ]
    built_url = adapter._build_search_url(cuisine_facet="Fast Food")
    assert "facet=open_now%3Afalse" in built_url
    assert "facet=cuisine%3AFast+Food" in built_url

    # Interruption checks (harmless 403 on sub-API is not passed here; 403 on www.grubhub.com is blocked)
    assert adapter.detect_interruption("https://www.grubhub.com/search", "Access to this page has been denied", "Press & Hold", 200).kind == "challenge"
    assert adapter.detect_interruption("https://www.grubhub.com/search", "Grubhub", "", 429).kind == "rate_limited"
    assert adapter.detect_interruption("https://www.grubhub.com/lets-eat", "Grubhub", "Local restaurants", 200) is None


def _make_ubereats_store(
    *,
    uuid: str = "e82b7c52-1c6c-426f-adc7-6873bca808e5",
    name: str = "Taco Bell",
    action_url: str = "/store/taco-bell-13865-eureka-rd/6Ct8UhxsQm-tx2hzvKgI5Q?diningMode=DELIVERY",
    lat: float = 42.1988,
    lng: float = -83.1925,
    is_orderable: bool = True,
    avail_state: str = "NOT_ACCEPTING_ORDERS",
) -> dict:
    return {
        "storeUuid": uuid,
        "title": {"text": name},
        "actionUrl": action_url,
        "mapMarker": {"latitude": lat, "longitude": lng},
        "meta": [{"text": "10 min", "badgeType": "ETD"}],
        "meta2": [{"text": "Opens 8:00 AM • Schedule ahead"}] if not is_orderable else None,
        "rating": {"text": "4.4", "accessibilityText": "Rated 4.4 out of 5 stars based on more than 260 reviews."},
        "image": {"items": [{"url": "https://tb-static.uber.com/img-550.jpg", "width": 550, "height": 440}]},
        "endorsements": [{"viewData": {"metadata": {"badge_type": "in_store_prices"}}}],
        "signposts": [{"text": "Buy 1, get 1"}],
        "tracking": {
            "metaInfo": {"verticalType": "UNKNOWN"},
            "storePayload": {
                "storeUUID": uuid,
                "isOrderable": is_orderable,
                "storeAvailablityState": avail_state,
                "etdInfo": {"dropoffETARange": {"min": 10, "max": 31}},
                "ratingInfo": {"storeRatingScore": 4.401, "ratingCount": "260+"},
            },
        },
    }


@pytest.mark.parametrize("surface", ["homepage", "cuisine:pizza", "see_all:popular"])
def test_ubereats_pharmacy_in_restaurant_feed(surface):
    names = ["Walgreens", "WALGREENS PHARMACY #123", "Walgreens (1765 Fort St)", "Cafe at Walgreens"]
    payload = {"feedItems": [
        {"type": "REGULAR_STORE", "store": _make_ubereats_store(uuid=str(i), name=name)}
        for i, name in enumerate(names)
    ]}
    stores = extract_ubereats_stores(payload, surface_label=surface)
    assert [store.name for store in stores] == names
    for store in stores[:-1]:
        assert store.is_restaurant is False
        assert store.is_retail_flag is True
        assert store.classification_reason == "non_restaurant_name:pharmacy"
    assert stores[-1].is_restaurant is True


def test_ubereats_feed_search_and_exclusion_parsing():
    adapter = UberEatsBrowseAdapter()
    feed_url = "https://www.ubereats.com/_p/api/getFeedV1?localeCode=en-US"
    assert adapter.should_capture_response(feed_url, "fetch", "application/json; charset=utf-8") is True
    assert adapter.should_capture_response("https://www.ubereats.com/_p/api/setRobotEventsV1", "xhr", "application/json") is False

    feed_payload = {
        "status": "success",
        "data": {
            "cacheKey": "JTdCJTIyYWRkcmVzcyUyMiUzQSUyMlNvdXRoZ2F0ZSUyMiU3RA==/DELIVERY///",
            "meta": {"offset": 120, "hasMore": True},
            "feedHeader": {
                "headerFeedItems": [
                    {
                        "payload": {
                            "sortAndFiltersPayload": {
                                "type": "multiVerticalDesktopSidebar",
                                "sortAndFilters": [
                                    {
                                        "values": [
                                            {
                                                "options": [
                                                    {
                                                        "value": "Convenience",
                                                        "title": {"accessibilityText": "Convenience"},
                                                        "action": {"getFeedAction": {"feedID": "convenience_feed"}},
                                                    },
                                                    {
                                                        "value": "Deals",
                                                        "title": {"accessibilityText": "Offers"},
                                                        "action": {"getFeedAction": {"feedID": "offershub"}},
                                                    },
                                                ]
                                            }
                                        ]
                                    }
                                ],
                            }
                        }
                    },
                    {
                        "payload": {
                            "sortAndFiltersPayload": {
                                "type": "cuisines",
                                "sortAndFilters": [
                                    {
                                        "values": [
                                            {
                                                "options": [
                                                    {"value": "Pizza", "title": {"accessibilityText": "Pizza"}, "action": {"type": "getFeedAction"}},
                                                    {"value": "Gifts", "title": {"accessibilityText": "Gifts"}, "action": {"type": "deepLinkAction"}},
                                                ]
                                            }
                                        ]
                                    }
                                ],
                            }
                        }
                    },
                ]
            },
            "feedItems": [
                {"type": "REGULAR_STORE", "store": _make_ubereats_store()},
                {
                    "type": "REGULAR_CAROUSEL",
                    "carousel": {
                        "header": {
                            "title": {"text": "Save big on groceries"},
                            "callToAction": {"actionUrl": "ubereats://eatswebfeed?id=MerchantCollectionSeeAllPlugin&serializedRequestContext=abc"},
                        },
                        "stores": [_make_ubereats_store(uuid="uuid-kroger", name="Kroger", action_url="/store/kroger/abc")],
                    },
                },
                {
                    "type": "REGULAR_CAROUSEL",
                    "carousel": {
                        "header": {
                            "title": {"text": "Popular in your area"},
                            "callToAction": {"actionUrl": "ubereats://eatswebfeed?id=TopStoresByCityV2IGSeeAllPlugin&serializedRequestContext=xyz"},
                        },
                        "stores": [_make_ubereats_store(uuid="uuid-pop", name="Guys Pizza", action_url="/store/guys-pizza/def")],
                    },
                },
                {
                    "type": "FEATURED_STORES",
                    "payload": {
                        "header": {"title": {"text": "Stores near you"}},
                        "stores": [{"storeUuid": "uuid-cvs", "title": "CVS", "actionUrl": "/store/cvs/ghi"}],
                    },
                },
            ],
        },
    }
    stores = adapter.parse_response(
        feed_url, "application/json", json.dumps(feed_payload).encode("utf-8"), surface_label="homepage"
    )
    by_id = {s.store_id: s for s in stores}
    assert by_id["e82b7c52-1c6c-426f-adc7-6873bca808e5"].is_restaurant is True
    assert by_id["e82b7c52-1c6c-426f-adc7-6873bca808e5"].latitude == pytest.approx(42.1988)
    assert by_id["e82b7c52-1c6c-426f-adc7-6873bca808e5"].rating == pytest.approx(4.4)
    assert by_id["e82b7c52-1c6c-426f-adc7-6873bca808e5"].rating_count == 260
    assert by_id["e82b7c52-1c6c-426f-adc7-6873bca808e5"].eta_str == "10-31 min"
    assert by_id["e82b7c52-1c6c-426f-adc7-6873bca808e5"].store_url == "https://www.ubereats.com/store/taco-bell-13865-eureka-rd/6Ct8UhxsQm-tx2hzvKgI5Q"
    assert by_id["e82b7c52-1c6c-426f-adc7-6873bca808e5"].raw_extra["endorsements"] == ["in_store_prices"]
    assert by_id["uuid-kroger"].is_restaurant is False
    assert "non_restaurant_carousel" in by_id["uuid-kroger"].classification_reason
    assert by_id["uuid-cvs"].is_restaurant is False
    assert by_id["uuid-pop"].is_restaurant is True
    assert adapter._pl_param == "JTdCJTIyYWRkcmVzcyUyMiUzQSUyMlNvdXRoZ2F0ZSUyMiU3RA=="
    assert adapter._sidebar_exclusion_feeds == [("convenience_feed", "Convenience")]
    assert adapter._cuisine_shortcuts == [("Pizza", "Pizza")]
    assert len(adapter._restaurant_see_all) == 1
    assert adapter._restaurant_see_all[0][0] == "Popular in your area"

    # Search response (REGULAR_STORE_WITH_ITEMS with dishes + vertical=RESTAURANTS)
    search_payload = {
        "data": {
            "meta": {"offset": 80, "hasMore": False},
            "feedItems": [
                {
                    "type": "REGULAR_STORE_WITH_ITEMS",
                    "store": _make_ubereats_store(
                        uuid="uuid-pizza",
                        name="Papa Johns Pizza (12841 Michigan Ave)",
                        is_orderable=False,
                        avail_state="STORE_CLOSED",
                    ),
                    "dishes": [{"title": "Cheese Pizza", "price": "$10.80", "dishUuid": "dish-1"}],
                }
            ],
        }
    }
    search_stores = adapter.parse_response(
        "https://www.ubereats.com/_p/api/getSearchFeedV1",
        "application/json",
        json.dumps(search_payload).encode("utf-8"),
        surface_label="cuisine:pizza",
    )
    assert len(search_stores) == 1
    ps = search_stores[0]
    assert ps.is_restaurant is True
    assert ps.classification_reason == "vertical_restaurants"
    assert ps.is_currently_available is False
    assert ps.next_open_time == "Opens 8:00 AM • Schedule ahead"
    assert ps.featured_items == [{"card_id": "dish-1", "name": "Cheese Pizza", "price": "$10.80"}]

    # Exclusion feed (MINI_STORE, hasMore=False -> should_scroll_surface returns False)
    excl_payload = {
        "data": {
            "meta": {"offset": 0, "hasMore": False},
            "feedItems": [{"type": "MINI_STORE", "store": _make_ubereats_store(uuid="uuid-711", name="7-Eleven")}],
        }
    }
    excl_stores = adapter.parse_response(
        "https://www.ubereats.com/_p/api/getFeedByIdV1",
        "application/json",
        json.dumps(excl_payload).encode("utf-8"),
        surface_label="exclude:convenience_feed",
    )
    assert len(excl_stores) == 1
    assert excl_stores[0].is_restaurant is False
    assert excl_stores[0].classification_reason == "non_restaurant_vertical:convenience_feed"
    assert adapter.should_scroll_surface(SurfaceTarget("exclude:convenience_feed", "exclusion", "Convenience", "https://www.ubereats.com/feeds/convenience_feed")) is False


def test_ubereats_classification_merge_and_interruption():
    assert is_non_restaurant_ubereats_label("Save big on groceries") is True
    assert is_non_restaurant_ubereats_label("Flowers near you") is True
    assert is_non_restaurant_ubereats_label("Health") is True
    assert is_non_restaurant_ubereats_label("Healthy") is False
    assert is_non_restaurant_ubereats_label("Popular in your area") is False
    assert is_non_restaurant_ubereats_label("Offers for late night") is False
    assert is_non_restaurant_ubereats_label("Today’s offers") is False

    # Convenience exclusion beats feed_default (sticky non-restaurant)
    from_feed = DiscoveredStore(
        platform="ubereats", store_id="s1", name="Party Palace", is_restaurant=True, classification_reason="feed_default"
    ).to_dict()
    from_conv = DiscoveredStore(
        platform="ubereats", store_id="s1", name="Party Palace", is_restaurant=False, is_retail_flag=True,
        classification_reason="non_restaurant_vertical:convenience_feed",
    ).to_dict()
    assert merge_store_records(from_feed, from_conv)["is_restaurant"] is False
    assert merge_store_records(from_conv, from_feed)["is_restaurant"] is False

    # vertical_restaurants beats alcohol_feed so real restaurants selling beer aren't dropped
    from_alc = DiscoveredStore(
        platform="ubereats", store_id="s2", name="Mexican Grill", is_restaurant=False, is_retail_flag=True,
        classification_reason="non_restaurant_vertical:alcohol_feed",
    ).to_dict()
    from_rest = DiscoveredStore(
        platform="ubereats", store_id="s2", name="Mexican Grill", is_restaurant=True, is_retail_flag=False,
        classification_reason="vertical_restaurants",
    ).to_dict()
    merged_alc = merge_store_records(from_alc, from_rest)
    assert merged_alc["is_restaurant"] is True
    assert merged_alc["is_retail_flag"] is False
    assert merged_alc["classification_reason"] == "vertical_restaurants_overrides_alcohol_feed"

    adapter = UberEatsBrowseAdapter()
    # reconcile_stores catches second retail chain branches on /feed without touching verified restaurants
    reconcile_map = {
        "u1": DiscoveredStore(platform="ubereats", store_id="u1", name="Family Dollar", is_restaurant=False, is_retail_flag=True, classification_reason="non_restaurant_vertical:retail_feed").to_dict(),
        "u2": DiscoveredStore(platform="ubereats", store_id="u2", name="Family Dollar", is_restaurant=True, classification_reason="feed_default").to_dict(),
        "u3": DiscoveredStore(platform="ubereats", store_id="u3", name="Family Dollar", is_restaurant=True, classification_reason="vertical_restaurants").to_dict(),
    }
    assert adapter.reconcile_stores(reconcile_map) == 1
    assert reconcile_map["u2"]["is_restaurant"] is False
    assert reconcile_map["u2"]["classification_reason"] == "non_restaurant_chain_match"
    assert reconcile_map["u3"]["is_restaurant"] is True

    pl_sample = "JTdCJTIyYWRkcmVzcyUyMiUzQSUyMjE0NjgyJTIwRm9yZGxpbmUlMjBTdCUyQyUyMFNvdXRoZ2F0ZSUyQyUyME1JJTIwNDgxOTUlMjIlMkMlMjJsYXRpdHVkZSUyMiUzQTQyLjIwMTclMkMlMjJsb25naXR1ZGUlMjIlM0EtODMuMjAwMCU3RA=="
    decoded = decode_pl_param(pl_sample)
    assert "Southgate, MI" in decoded["address"]
    assert decoded["latitude"] == pytest.approx(42.2017)
    assert adapter.detect_interruption("https://auth.uber.com/v2/", "Sign in", "", 200).kind == "login_required"
    assert adapter.detect_interruption("https://www.ubereats.com/feed", "Uber Eats", "Verify you are human", 200).kind == "challenge"
    assert adapter.detect_interruption("https://www.ubereats.com/feed", "Uber Eats", "", 429).kind == "rate_limited"
    assert adapter.detect_interruption("https://www.ubereats.com/feed", "Uber Eats", "Local restaurants", 200) is None


def test_toast_place_details_flight_parsing_and_interruption():
    adapter = ToastBrowseAdapter()
    assert adapter.should_capture_response(
        "https://toast.app/api/place-details?place_id=ChIJ123", "fetch", "application/json"
    ) is True
    assert adapter.should_capture_response(
        "https://toast.app/pickup/search?lat=42.2&long=-83.1&_rsc=abc", "fetch", "text/x-component"
    ) is True
    assert adapter.should_capture_response(
        "https://toast.app/cdn-cgi/challenge-platform/foo", "xhr", "text/plain"
    ) is False

    # GeoIP homepage cards before /api/place-details must be ignored
    pre_loc_rsc = f"10:{json.dumps({'results': [{'restaurant': {'guid': '00000000-0000-0000-0000-000000000001', 'guestFacingInfo': {'restaurantDisplayName': 'DC GeoIP Spot'}}}]})}\n".encode("utf-8")
    assert adapter.parse_response("https://toast.app/", "text/x-component", pre_loc_rsc, surface_label="homepage") == []

    # 1. /api/place-details parsing
    place_payload = {
        "address_components": [
            {"long_name": "Southgate", "short_name": "Southgate", "types": ["locality", "political"]},
            {"long_name": "Michigan", "short_name": "MI", "types": ["administrative_area_level_1", "political"]},
        ],
        "formatted_address": "Southgate, MI, USA",
        "geometry": {"location": {"lat": 42.2139284, "lng": -83.1938147}},
        "name": "Southgate",
        "place_id": "ChIJlUic83Y3O4gR7z4J9yU9gJM",
    }
    assert adapter.parse_response(
        "https://toast.app/api/place-details?place_id=ChIJlUic83Y3O4gR7z4J9yU9gJM",
        "application/json",
        json.dumps(place_payload).encode("utf-8"),
        surface_label="homepage",
    ) == []
    assert adapter._place_info["place"] == "Southgate, MI"
    assert adapter._place_info["city_slug"] == "southgate-mi"
    assert adapter._place_info["latitude"] == pytest.approx(42.2139284)

    url = adapter._build_search_url(mode="pickup", cuisine_slug="italian")
    assert "toast.app/pickup/search?" in url
    assert "cuisine=italian" in url
    assert "place=Southgate%2C+MI" in url

    # 2. Next.js Flight RSC payload with full restaurant object + closed brunch spot + bookingConfig
    r1 = {
        "guid": "3a607836-1e27-4e00-9e0d-ead87955ef7d",
        "managementSetGuid": "463e7081-0e65-4bc2-b4f6-b17d80499139",
        "shortUrl": "3-nicks-taproom-14594-eureka-rd",
        "location": {"latitude": 42.19938, "longitude": -83.20185, "city": "Southgate", "state": "MI", "country": "US"},
        "guestFacingInfo": {
            "restaurantDisplayName": "3 Nicks Taproom - Taproom",
            "categoryType": "Burgers",
            "bannerImage": {"small": "https://cdn.example/3nicks.jpg"},
        },
        "aggregatedExperienceRatingForDisplay": {"average": {"average": 4.8611, "count": 36}},
        "priceTier": {"label": "$$", "range": "$1-15"},
        "minimumDeliveryTime": 45,
        "minimumTakeoutTime": 35,
        "onlineOrderingEnabled": True,
        "schedule": {"asapAvailableForDelivery": True, "asapAvailableForTakeout": True},
        "promoBanners": {"promoCodeBanners": [{"bannerText": "Save 10%"}]},
        "bookingConfig": {"onlineReservationsEnabled": True, "bookingHours": {"friday": [{"start": "11:00", "end": "21:30"}]}},
    }
    r2 = {
        "guid": "db02efd8-e264-4812-94bc-21bc8595a3f6",
        "shortUrl": "the-corner-brunch-house-12250-dix-toledo",
        "location": {"latitude": 42.218628, "longitude": -83.194259, "city": "Southgate", "state": "MI"},
        "guestFacingInfo": {"restaurantDisplayName": "The corner brunch house", "categoryType": "Breakfast"},
        "schedule": {"asapAvailableForDelivery": False, "asapAvailableForTakeout": False},
    }
    rsc_stream = f"10:{json.dumps({'results': [{'restaurant': r1}, {'restaurant': r2}]})}\n".encode("utf-8")
    stores = adapter.parse_response(
        "https://toast.app/pickup/search?lat=42.2139&_rsc=abc",
        "text/x-component",
        rsc_stream,
        surface_label="search:pickup",
    )
    by_id = {s.store_id: s for s in stores}
    assert len(by_id) == 2
    s1 = by_id["3a607836-1e27-4e00-9e0d-ead87955ef7d"]
    assert s1.platform == "toast"
    assert s1.name == "3 Nicks Taproom - Taproom"
    assert s1.store_url == "https://toast.app/r/3-nicks-taproom-14594-eureka-rd"
    assert s1.raw_extra["toast_order_url"] == "https://order.toasttab.com/online/3-nicks-taproom-14594-eureka-rd"
    assert s1.latitude == pytest.approx(42.19938)
    assert s1.longitude == pytest.approx(-83.20185)
    assert s1.city == "Southgate"
    assert s1.state == "MI"
    assert s1.cuisines == ["Burgers"]
    assert s1.price_range == 2
    assert s1.rating == pytest.approx(4.86)
    assert s1.rating_count == 36
    assert s1.is_restaurant is True
    assert s1.is_currently_available is True
    assert s1.pickup_available is True
    assert s1.raw_extra["reservations_listed"] is True

    s2 = by_id["db02efd8-e264-4812-94bc-21bc8595a3f6"]
    assert s2.is_currently_available is False
    assert adapter.should_scroll_surface(SurfaceTarget("search:pickup", "search_all", "Pickup", url)) is False

    # 3. Interruption checks
    assert adapter.detect_interruption("https://toast.app/pickup/search", "Just a moment...", "Checking your browser", 200).kind == "challenge"
    assert adapter.detect_interruption("https://toast.app/pickup/search", "Toast", "", 429).kind == "rate_limited"
    assert adapter.detect_interruption("https://auth.toasttab.com/u/login", "Log in", "", 200).kind == "login_required"
    assert adapter.detect_interruption("https://toast.app/pickup/search", "Toast Local", "100 restaurants", 200) is None


def test_ubereats_existing_feed_location_matches_landmark_checkpoint():
    from marketplace_discovery.ubereats import _matches_existing_feed_location

    saved = {
        "address": "Wayne, MI 48184, USA",
        "pl_decoded": {
            "address": "Shisha Wholesale USA",
            "latitude": 42.2817045,
            "longitude": -83.3882021,
            "reference": "5e1e9d51-eb28-530d-cbce-c74efa7c5f4a",
        },
    }
    cur_pl = {
        "address": "Shisha Wholesale USA",
        "latitude": 42.2817045,
        "longitude": -83.3882021,
        "reference": "5e1e9d51-eb28-530d-cbce-c74efa7c5f4a",
    }
    # Matches via saved checkpoint even when landmark title omits city token "Wayne"
    assert _matches_existing_feed_location("Wayne, MI 48184, USA", cur_pl, "Delivery • Shisha Wholesale USA", saved) == "Shisha Wholesale USA"
    # Does not match a different target city
    assert _matches_existing_feed_location("Southgate, MI, USA", cur_pl, "Delivery • Shisha Wholesale USA", saved) is None
    # Still rejects wrong-state text when no checkpoint match
    assert _matches_existing_feed_location("Wayne, MI 48184, USA", {"address": "Wayne, NJ"}, "Wayne, NJ", None) is None


def test_pacing_tuning_defaults_and_ubereats_skip_when_has_more_false():
    from scrape_marketplace_discovery import build_parser

    # CLI default pacing scale is 0.25
    args = build_parser().parse_args(["--address", "Wayne, MI", "--route", "webshare-static-05"])
    assert args.pacing_scale == pytest.approx(0.25)

    # Pacer glance-up default is 8.5% and stride covers 0.8-1.4x viewport height
    pacer = BrowsePacer(seed=123, scale=0.25)
    assert pacer.scroll_up_probability == pytest.approx(0.085)
    strides = [pacer.sample_scroll_distance(1000) for _ in range(100)]
    assert all(800 <= dy <= 1400 and 4 <= ticks <= 6 for dy, ticks in strides)
    assert min(dy for dy, _ in strides) < 900
    assert max(dy for dy, _ in strides) > 1300

    # Uber Eats skips scrolling for any surface once meta.hasMore is False
    ue = UberEatsBrowseAdapter()
    cuisine_surf = SurfaceTarget("cuisine:vietnamese", "top_bar", "Vietnamese", "https://www.ubereats.com/search?q=Vietnamese")
    see_all_surf = SurfaceTarget("see_all:local", "see_all", "Local", "https://www.ubereats.com/feeds/local")
    assert ue.should_scroll_surface(cuisine_surf) is True

    has_more_true = json.dumps({"data": {"meta": {"hasMore": True, "offset": 80}, "feedItems": []}}).encode("utf-8")
    ue.parse_response("https://www.ubereats.com/_p/api/getSearchFeedV1", "application/json", has_more_true, surface_label="cuisine:vietnamese")
    assert ue.should_scroll_surface(cuisine_surf) is True

    has_more_false = json.dumps({"data": {"meta": {"hasMore": False, "offset": 0}, "feedItems": []}}).encode("utf-8")
    ue.parse_response("https://www.ubereats.com/_p/api/getSearchFeedV1", "application/json", has_more_false, surface_label="cuisine:vietnamese")
    assert ue.should_scroll_surface(cuisine_surf) is False
    assert ue.should_scroll_surface(see_all_surf) is False


def test_grubhub_supplementary_cuisines_pickup_pass_and_pagination_stop():
    gh = GrubhubBrowseAdapter(include_closed=True)
    gh._location_coords = {"latitude": "42.2139", "longitude": "-83.1938", "geohash": "dpsb4uu1gw9f"}
    gh._saw_include_closed_facets = True
    gh._cuisine_facets = [
        {"value": "Pizza", "count": 120},
        {"value": "Mexican", "count": 90},
        {"value": "Breakfast", "count": 80},  # overlaps supplementary list -> must dedupe
        {"value": "Convenience", "count": 20},  # non-restaurant -> skipped
    ]

    # URL builder supports both delivery and pickup modes with official cuisine facets
    deliv_url = gh._build_search_url(cuisine_facet="Middle Eastern", order_method="delivery")
    assert "orderMethod=delivery" in deliv_url and "locationMode=DELIVERY" in deliv_url
    assert "cuisine%3AMiddle+Eastern" in deliv_url and "open_now%3Afalse" in deliv_url
    pickup_url = gh._build_search_url(cuisine_facet="Pizza", order_method="pickup")
    assert "orderMethod=pickup" in pickup_url and "locationMode=PICKUP" in pickup_url
    assert "cuisine%3APizza" in pickup_url

    # Discover surfaces without touching browser (facets already marked open_now:false)
    surfaces = asyncio.run(gh.discover_surfaces(page=None, engine=None))
    by_id = {s.surface_id: s for s in surfaces}
    assert len(by_id) == len(surfaces)  # no duplicate surface IDs
    assert "cuisine:pizza" in by_id
    assert "cuisine:breakfast" in by_id
    assert "cuisine:middle_eastern" in by_id
    assert "cuisine%3AMiddle+Eastern" in by_id["cuisine:middle_eastern"].url
    assert by_id["cuisine:convenience"].status == "skipped"
    assert "search:pickup_all" in by_id
    assert "orderMethod=pickup" in by_id["search:pickup_all"].url
    assert "pickup:pizza" in by_id
    assert "pickup:middle_eastern" in by_id

    # search_listing stats control should_scroll_surface (ignoring page_size==0 metadata calls)
    pickup_surf = by_id["pickup:pizza"]
    assert "homepage" not in by_id  # skipped by default (0/1,838 exclusive restaurants across 11 runs)
    home_surf = SurfaceTarget(surface_id="homepage", kind="homepage", label="Grubhub /lets-eat feed", url="https://www.grubhub.com/lets-eat")
    assert gh.should_scroll_surface(pickup_surf) is True

    meta_zero = json.dumps({"stats": {"total_results": 31, "result_count": 0, "page_size": 0}}).encode("utf-8")
    gh.parse_response("https://api-gtm.grubhub.com/restaurants/search/search_listing?x=1", "application/json", meta_zero, surface_label="pickup:pizza")
    assert gh.should_scroll_surface(pickup_surf) is True  # page_size==0 ignored

    full_page = json.dumps({"stats": {"total_results": 101, "result_count": 36, "page_size": 36}, "results": []}).encode("utf-8")
    gh.parse_response("https://api-gtm.grubhub.com/restaurants/search/search_listing?x=2", "application/json", full_page, surface_label="pickup:pizza")
    assert gh.should_scroll_surface(pickup_surf) is True

    last_page = json.dumps({"stats": {"total_results": 31, "result_count": 31, "page_size": 36}, "results": []}).encode("utf-8")
    gh.parse_response("https://api-gtm.grubhub.com/restaurants/search/search_listing?x=3", "application/json", last_page, surface_label="pickup:pizza")
    assert gh.should_scroll_surface(pickup_surf) is False
    assert gh.should_scroll_surface(home_surf) is True  # homepage stays scrollable

    # Delivery + Pickup merge preserves pickup_available=True and delivery_available=True
    a = DiscoveredStore(platform="grubhub", store_id="99", name="Papa's", delivery_available=True, pickup_available=False, discovered_via=["search:all_restaurants"]).to_dict()
    b = DiscoveredStore(platform="grubhub", store_id="99", name="Papa's", delivery_available=False, pickup_available=True, discovered_via=["pickup:pizza"]).to_dict()
    merged = merge_store_records(a, b)
    assert merged["delivery_available"] is True
    assert merged["pickup_available"] is True

    # Store capture suppression during set_location prevents GeoIP-default leaks while keeping metadata capture
    gh._suppress_store_capture = True
    sac_payload = json.dumps({
        "results": [{"restaurant_id": "ca-1", "name": "Sacramento Spot", "address": {"address_region": "CA"}}],
        "stats": {"total_results": 1, "result_count": 1, "page_size": 36},
    }).encode("utf-8")
    assert gh.parse_response(
        "https://api-gtm.grubhub.com/restaurants/search/search_listing?location=POINT(-121.49%2038.58)",
        "application/json",
        sac_payload,
        surface_label="homepage",
    ) == []
    assert gh._location_coords["latitude"] == "38.58"
    gh._suppress_store_capture = False


def test_grubhub_split_pane_pickup_scroll_targets_side_panel_and_paginates(tmp_path: Path):
    """Regression test for Grubhub Pickup split-pane layout (map left, searchResults-sidePanel right)."""
    from marketplace_discovery.engine import MarketplaceBrowseEngine

    adapter = GrubhubBrowseAdapter(include_closed=True)
    # Seed page 1 stats (36 of 108 -> 3 pages exact multiple)
    page1_payload = json.dumps(
        {
            "pager": {"current_page": 1, "total_pages": 3},
            "stats": {"total_results": 108, "result_count": 36, "page_size": 36},
            "results": [_make_grubhub_entity(restaurant_id="1", name="Pickup Spot 1")],
        }
    ).encode("utf-8")
    adapter.parse_response(
        "https://api-gtm.grubhub.com/restaurants/search/search_listing?orderMethod=pickup&pageNum=1",
        "application/json",
        page1_payload,
        surface_label="search:pickup_all",
    )

    storage = DiscoveryStorage(
        raw_dir=tmp_path / "raw",
        derived_dir=tmp_path / "derived",
        output_prefix="gh-pickup-test",
        platform="grubhub",
        address="Southgate, MI, USA",
        route_id="webshare-static-08",
    )
    storage.load_or_init(resume=False)
    pacer = BrowsePacer(seed=11, scale=0.0, scroll_up_probability=0.0)
    engine = MarketplaceBrowseEngine(
        adapter=adapter,
        storage=storage,
        pacer=pacer,
        playwright_proxy={"server": "http://10.0.0.1:8080"},
        proxy_meta={"route_id": "webshare-static-08", "proxy_kind": "static", "proxy_label": "Test"},
        profile_dir=tmp_path / "profile",
    )
    # Simulate pointer left in viewport center (over the Google Map!) from a prior Delivery surface
    engine._last_pointer = (960.0, 500.0)
    engine._surface_api_hits = 1

    # Fake Playwright page reproducing exact observed Grubhub Pickup split-pane geometry:
    # Page 1: split-pane (map x:0..1152, sidePanel x:1152..1920, y:78..906, clientH=828, scrollH=5086).
    # Page 2+: transitions to full-width window scroll (sh=4200, shorter than narrow 1-col sidePanel!),
    # verifying container->window baseline reset and second pagination click through exact-multiple page 3/3.
    state = {
        "vp_w": 1920,
        "vp_h": 906,
        "is_container": True,
        "panel": {"left": 1152.0, "right": 1920.0, "top": 78.0, "bottom": 906.0, "width": 768.0, "height": 828.0},
        "scroll_top": 0.0,
        "scroll_h": 5086.0,
        "btn_x": 1473.5,
        "btn_content_y": 4927.0,
        "mouse": [960.0, 500.0],
        "move_calls": [],
        "wheel_over_map": 0,
        "wheel_over_panel": 0,
        "wheel_on_window": 0,
        "see_more_clicks": 0,
    }

    class FakeMouse:
        async def move(self, x: float, y: float) -> None:
            state["mouse"] = [x, y]
            state["move_calls"].append((x, y))

        async def wheel(self, dx: float, dy: float) -> None:
            mx, my = state["mouse"]
            if state["is_container"]:
                p = state["panel"]
                if p["left"] <= mx <= p["right"] and p["top"] <= my <= p["bottom"]:
                    state["wheel_over_panel"] += 1
                    max_st = max(0.0, state["scroll_h"] - p["height"])
                    state["scroll_top"] = max(0.0, min(max_st, state["scroll_top"] + dy))
                else:
                    state["wheel_over_map"] += 1
            else:
                state["wheel_on_window"] += 1
                max_st = max(0.0, state["scroll_h"] - state["vp_h"])
                state["scroll_top"] = max(0.0, min(max_st, state["scroll_top"] + dy))

        async def down(self) -> None:
            pass

        async def up(self) -> None:
            btn_top = state["btn_content_y"] - state["scroll_top"]
            mx, my = state["mouse"]
            if state["btn_x"] <= mx <= state["btn_x"] + 125.0 and btn_top <= my <= btn_top + 48.0:
                state["see_more_clicks"] += 1
                engine._surface_api_hits += 1
                if state["see_more_clicks"] == 1:
                    # Transition from narrow split-pane to full-width window scroll (sh drops 5086 -> 4200)
                    state["is_container"] = False
                    state["scroll_top"] = 0.0
                    state["scroll_h"] = 4200.0
                    state["btn_x"] = 890.0
                    state["btn_content_y"] = 4020.0
                    payload = {
                        "pager": {"current_page": 2, "total_pages": 3},
                        "stats": {"total_results": 108, "result_count": 36, "page_size": 36},
                        "results": [_make_grubhub_entity(restaurant_id="2", name="Pickup Spot 2")],
                    }
                else:
                    state["scroll_h"] += 3200.0
                    state["btn_content_y"] += 3200.0
                    payload = {
                        "pager": {"current_page": 3, "total_pages": 3},
                        "stats": {"total_results": 108, "result_count": 36, "page_size": 36},
                        "results": [_make_grubhub_entity(restaurant_id="3", name="Pickup Spot 3")],
                    }
                adapter.parse_response(
                    f"https://api-gtm.grubhub.com/restaurants/search/search_listing?orderMethod=pickup&pageNum={state['see_more_clicks'] + 1}",
                    "application/json",
                    json.dumps(payload).encode("utf-8"),
                    surface_label="search:pickup_all",
                )

    class FakeLocator:
        def __init__(self, selector: str) -> None:
            self.selector = selector

        @property
        def first(self) -> "FakeLocator":
            return self

        async def count(self) -> int:
            return 1 if "see-more-button" in self.selector else 0

        async def is_visible(self) -> bool:
            return "see-more-button" in self.selector

        async def is_disabled(self) -> bool:
            return False

        async def wait_for(self, *, state: str = "visible", timeout: int = 15000) -> None:
            return None

        async def bounding_box(self) -> dict[str, float] | None:
            if "see-more-button" not in self.selector:
                return None
            return {
                "x": state["btn_x"],
                "y": state["btn_content_y"] - state["scroll_top"],
                "width": 125.0,
                "height": 48.0,
            }

    class FakePage:
        url = "https://www.grubhub.com/search?orderMethod=pickup&locationMode=PICKUP"
        mouse = FakeMouse()

        async def title(self) -> str:
            return "Search Results"

        def locator(self, selector: str) -> FakeLocator:
            return FakeLocator(selector)

        async def evaluate(self, script: str) -> object:
            if "searchResults-sidePanel" in script:
                if state["is_container"]:
                    return {
                        "is_container": True,
                        "y": round(state["scroll_top"]),
                        "h": round(state["panel"]["height"]),
                        "sh": round(state["scroll_h"]),
                        "rect": dict(state["panel"]),
                        "vp_w": state["vp_w"],
                        "vp_h": state["vp_h"],
                    }
                return {
                    "is_container": False,
                    "y": round(state["scroll_top"]),
                    "h": state["vp_h"],
                    "sh": round(state["scroll_h"]),
                    "rect": None,
                    "vp_w": state["vp_w"],
                    "vp_h": state["vp_h"],
                }
            if "document.body" in script:
                return "Pickup restaurants near Southgate"
            if "window.innerHeight" in script:
                return state["vp_h"]
            return {}

    target = SurfaceTarget("search:pickup_all", "search_all", "Pickup: All", FakePage.url)
    asyncio.run(engine.scroll_surface_to_exhaustion(FakePage(), target, max_scrolls=30))

    assert state["wheel_over_map"] == 0
    assert state["wheel_over_panel"] > 0
    assert state["wheel_on_window"] > 0
    assert state["see_more_clicks"] == 2
    assert engine._surface_api_hits == 3
    # Exact multiple last page (current_page == total_pages == 3) stops immediately after pagination
    assert adapter.should_scroll_surface(target) is False
    # Pointer only retargeted once into the sidePanel + once per See more click (no twitchy jumps)
    assert len(state["move_calls"]) == 3
    first_x, first_y = state["move_calls"][0]
    assert 1152.0 < first_x < 1920.0 - 30.0
    assert 78.0 < first_y < 906.0


def test_doordash_seo_city_page_parser():
    from scrape_doordash_city_pages import extract_store_id_from_url, parse_doordash_seo_city_page

    assert extract_store_id_from_url("https://www.doordash.com/store/malek-al-kabob-taylor-238406/") == "238406"
    assert extract_store_id_from_url("/store/51965307/") == "51965307"

    ld_itemlist = json.dumps(
        {
            "@type": "ItemList",
            "itemListElement": [
                {
                    "@type": "ListItem",
                    "position": 1,
                    "@id": "https://www.doordash.com/store/malek-al-kabob-taylor-238406/",
                    "item": {
                        "@type": "Restaurant",
                        "name": "Malek Al Kabob",
                        "url": "https://www.doordash.com/store/malek-al-kabob-taylor-238406/",
                        "hasMenu": {
                            "@type": "Menu",
                            "hasMenuSection": [
                                {
                                    "@type": "MenuSection",
                                    "name": "Popular Items",
                                    "hasMenuItem": [
                                        {"@type": "MenuItem", "name": "Shish Tawook", "offers": {"price": "16.99"}}
                                    ],
                                }
                            ],
                        },
                    },
                }
            ],
        }
    )
    hints = [
        {
            "href": "https://www.doordash.com/store/malek-al-kabob-taylor-238406/",
            "text": "Malek Al Kabob\n4.6\n(9k+)\n• Pickup • Middle East\n$0 delivery fee • 2.1 mi • 25 min",
        }
    ]
    stores = parse_doordash_seo_city_page(
        [ld_itemlist], hints, city_slug="wyandotte-mi", mode="pickup", surface_label="seo:wyandotte-mi:pickup"
    )
    assert len(stores) == 1
    st = stores[0]
    assert st.store_id == "238406"
    assert st.store_url == "https://www.doordash.com/store/238406/"
    assert st.rating == pytest.approx(4.6)
    assert st.rating_count == 9000
    assert st.cuisines == ["Middle East"]
    assert st.distance_miles == pytest.approx(2.1)
    assert st.eta_str == "25 min"
    assert st.pickup_available is True
    assert st.delivery_available is None
    assert st.featured_items == [{"card_id": None, "name": "Shish Tawook", "price": "$16.99"}]
    assert st.raw_extra["seo_store_url"] == "https://www.doordash.com/store/malek-al-kabob-taylor-238406/"


def test_grubhub_city_page_pagination_stop():
    from scrape_grubhub_city_pages import should_stop_city_pagination

    assert should_stop_city_pagination(
        page_num=1,
        stats={"page_size": 36, "result_count": 36, "total_results": 351},
        pager={"current_page": 1, "total_pages": 10},
        max_pages=12,
    ) is False
    # Partial final page stops immediately
    assert should_stop_city_pagination(
        page_num=4,
        stats={"page_size": 36, "result_count": 19, "total_results": 127},
        pager={"current_page": 4, "total_pages": 4},
        max_pages=12,
    ) is True
    # Exact multiple last page stops via pager
    assert should_stop_city_pagination(
        page_num=2,
        stats={"page_size": 36, "result_count": 36, "total_results": 72},
        pager={"current_page": 2, "total_pages": 2},
        max_pages=12,
    ) is True
    # Empty post-dedup page stops immediately
    assert should_stop_city_pagination(
        page_num=8,
        stats={"page_size": 36, "result_count": 0, "total_results": 127},
        pager={"current_page": 8, "total_pages": 4},
        max_pages=12,
    ) is True


def test_ubereats_pickup_city_interruption_detection():
    from scrape_ubereats_pickup_cities import detect_ubereats_pickup_interruption

    ue = UberEatsBrowseAdapter()
    assert detect_ubereats_pickup_interruption(
        ue,
        url="https://www.ubereats.com/pickup/southgate-mi",
        title="Pickup and Takeout Food in Southgate | Uber Eats",
        h1="One more step",
        body_head="One more step",
        doc_status=200,
        feed_status=403,
    ).kind == "challenge"
    assert detect_ubereats_pickup_interruption(
        ue,
        url="https://www.ubereats.com/pickup/southgate-mi",
        title="Pickup and Takeout Food in Southgate | Uber Eats",
        h1="Pickup and Takeout Food in Southgate",
        body_head="Pickup near Southgate",
        doc_status=200,
        feed_status=403,
    ).kind == "blocked"
    assert detect_ubereats_pickup_interruption(
        ue,
        url="https://www.ubereats.com/pickup/southgate-mi",
        title="Pickup and Takeout Food in Southgate | Uber Eats",
        h1="Pickup and Takeout Food in Southgate",
        body_head="Pickup near Southgate",
        doc_status=200,
        feed_status=200,
    ) is None


def test_ubereats_pickup_ssr_redux_state_fusion_unescape():
    from scrape_ubereats_pickup_cities import extract_ubereats_redux_stores

    payload = {
        "feed": {
            "cachedResponses": {
                "/DELIVERY///0/0//HOME////////": {
                    "data": {
                        "feedItems": [
                            {
                                "type": "REGULAR_CAROUSEL",
                                "carousel": {
                                    "header": {"title": {"text": "Grocery"}},
                                    "stores": [
                                        _make_ubereats_store(
                                            uuid="uuid-kroger",
                                            name="Kroger",
                                            action_url="/store/kroger/abc999",
                                            lat=42.25,
                                            lng=-83.18,
                                        )
                                    ],
                                },
                            },
                            {
                                "type": "REGULAR_STORE",
                                "store": _make_ubereats_store(
                                    uuid="uuid-kroger",
                                    name="Kroger",
                                    action_url="/store/kroger/abc999",
                                    lat=42.25,
                                    lng=-83.18,
                                ),
                            },
                            {
                                "type": "REGULAR_STORE",
                                "store": _make_ubereats_store(
                                    uuid="uuid-allen-park",
                                    name='Joe\'s "Best" Burger & Fries',
                                    action_url="/store/joes-best-%26-burger/abc123",
                                    lat=42.257,
                                    lng=-83.211,
                                ),
                            },
                        ]
                    }
                }
            }
        }
    }
    raw_json = json.dumps(payload)
    # Apply real Uber Eats Fusion.js escaping (% -> %25, \ -> %5C, " -> \u0022, & -> \u0026, < -> \u003C, > -> \u003E)
    fusion_escaped = (
        raw_json.replace("%", "%25")
        .replace("\\", "%5C")
        .replace('"', "\\u0022")
        .replace("&", "\\u0026")
        .replace("<", "\\u003C")
        .replace(">", "\\u003E")
    )
    stores = extract_ubereats_redux_stores(fusion_escaped, surface_label="pickup_city:lincoln-park-mi")
    by_id = {s.store_id: s for s in stores}
    assert set(by_id) == {"uuid-allen-park", "uuid-kroger"}
    assert by_id["uuid-allen-park"].name == 'Joe\'s "Best" Burger & Fries'
    assert by_id["uuid-allen-park"].store_url == "https://www.ubereats.com/store/joes-best-%26-burger/abc123"
    assert by_id["uuid-allen-park"].is_restaurant is True
    assert by_id["uuid-allen-park"].pickup_available is None  # came from /DELIVERY/ cache, not /PICKUP/
    assert by_id["uuid-allen-park"].latitude == pytest.approx(42.257)
    assert by_id["uuid-kroger"].is_restaurant is False  # sticky non-restaurant from Grocery carousel


def test_ubereats_brand_city_ssr_parser_and_uuid_decode():
    from scrape_ubereats_brand_cities import (
        decode_ubereats_store_uuid,
        extract_ubereats_brand_city_stores,
        parse_brand_city_address_label,
    )

    # Known live Uber Eats mapping verified against southgate-mi getFeedV1
    assert (
        decode_ubereats_store_uuid("/store/mcdonalds-14845-eureka-road/yc78ZYVkRbGrCuEtl1pWJA?diningMode=DELIVERY")
        == "c9cefc65-8564-45b1-ab0a-e12d975a5624"
    )
    assert decode_ubereats_store_uuid("/brand-city/southgate-mi/mcdonalds") is None

    # Full 3-part address + ZIP+4 and 2-part address missing city
    assert parse_brand_city_address_label("$ • 14845 Eureka Road, SOUTHGATE, MI 48195-2001") == {
        "price_range": "$",
        "street_address": "14845 Eureka Road",
        "city": "SOUTHGATE",
        "state": "MI",
        "postal_code": "48195-2001",
    }
    assert parse_brand_city_address_label("$ • 10760 Belleville Road, MI 48111") == {
        "price_range": "$",
        "street_address": "10760 Belleville Road",
        "city": None,
        "state": "MI",
        "postal_code": "48111",
    }

    payload = {
        "seoFeed": {
            "/brand-city/southgate-mi/mcdonalds": {
                "data": {
                    "elements": [
                        {
                            "type": "map",
                            "markers": [
                                {
                                    "latitude": 42.2225849,
                                    "longitude": -83.1817021,
                                    "label": "McDonald's® (Fort & Goddard)",
                                    "href": "/store/mcdonalds-fort-%26-goddard/MTdlmKxRTDCCeXvpr5Qcug",
                                },
                                {
                                    "latitude": 42.1987042,
                                    "longitude": -83.2047832,
                                    "label": "McDonald's® (14845 EUREKA ROAD)",
                                    "href": "/store/mcdonalds-14845-eureka-road/yc78ZYVkRbGrCuEtl1pWJA",
                                },
                            ],
                        },
                        {
                            "type": "linkBlock",
                            "links": [
                                {
                                    "text": "McDonald's® (Fort & Goddard)",
                                    "label": "$ • 4180 Fort St, Lincoln Park, MI 48146",
                                    "href": "/store/mcdonalds-fort-%26-goddard/MTdlmKxRTDCCeXvpr5Qcug",
                                },
                                {
                                    "text": "McDonald's® (14845 EUREKA ROAD)",
                                    "label": "$ • 14845 Eureka Road, SOUTHGATE, MI 48195-2001",
                                    "href": "/store/mcdonalds-14845-eureka-road/yc78ZYVkRbGrCuEtl1pWJA",
                                },
                            ],
                        },
                    ]
                }
            }
        }
    }
    raw_json = json.dumps(payload)
    fusion_escaped = (
        raw_json.replace("%", "%25")
        .replace("\\", "%5C")
        .replace('"', "\\u0022")
        .replace("&", "\\u0026")
    )
    stores = extract_ubereats_brand_city_stores(
        fusion_escaped,
        surface_label="brand_city:southgate-mi:mcdonalds",
        brand_slug="mcdonalds",
    )
    by_id = {s.store_id: s for s in stores}
    assert "c9cefc65-8564-45b1-ab0a-e12d975a5624" in by_id
    assert len(by_id) == 2
    eureka = by_id["c9cefc65-8564-45b1-ab0a-e12d975a5624"]
    assert eureka.name == "McDonald's® (14845 EUREKA ROAD)"
    assert eureka.latitude == pytest.approx(42.1987042)
    assert eureka.longitude == pytest.approx(-83.2047832)
    assert eureka.street_address == "14845 Eureka Road"
    assert eureka.city == "SOUTHGATE"
    assert eureka.state == "MI"
    assert eureka.postal_code == "48195-2001"
    assert eureka.price_range == "$"
    assert eureka.delivery_available is True
    fort = next(s for sid, s in by_id.items() if sid != "c9cefc65-8564-45b1-ab0a-e12d975a5624")
    assert fort.store_url == "https://www.ubereats.com/store/mcdonalds-fort-%26-goddard/MTdlmKxRTDCCeXvpr5Qcug"
    assert fort.city == "Lincoln Park"


def test_slice_adapter_parsing_location_and_interruption():
    from marketplace_discovery.slice import SliceBrowseAdapter

    adapter = SliceBrowseAdapter()
    loc_url = "https://consumer.prod.slicelife.com/services/location/location-from-place-id?place_id=ChIJtest"
    shops_url = "https://consumer.prod.slicelife.com/services/search/v1/discover/shops"
    assert adapter.should_capture_response(loc_url, "fetch", "application/json") is True
    assert adapter.should_capture_response(shops_url, "fetch", "application/json") is True
    assert adapter.should_capture_response("https://slicelife.com/", "document", "text/html") is False

    loc_payload = {
        "full_address_string": "Southgate, MI, USA",
        "city": "Southgate",
        "state": "MI",
        "zip_code": "48195",
        "latitude": 42.2139284,
        "longitude": -83.1938147,
    }
    assert adapter.parse_response(loc_url, "application/json", json.dumps(loc_payload).encode(), surface_label="homepage") == []
    assert adapter._location_info["city"] == "Southgate"
    assert adapter._location_info["state"] == "MI"

    shops_payload = {
        "meta": {"pagination": {"total_results": 42}},
        "data": [
            {
                "id": "a9658918-447c-44b3-a529-fac9982ab856",
                "shop_id": 42848,
                "name": "Andy's Pizza & Subs",
                "slug": "andy-s-pizza-subs-southgate",
                "web_slug": "mi/southgate/48195/andy-s-pizza-subs-southgate",
                "address": "13280 Northline Rd",
                "city": "Southgate",
                "state": "MI",
                "zip_code": "48195",
                "phone": "7342811234",
                "domain_name": "andyspizzasubs.com",
                "cuisine_style": "Pizzeria",
                "cuisines": [{"name": "healthy pizza"}, {"name": "veggie pizza"}],
                "location": {"latitude": 42.2140517, "longitude": -83.1869847},
                "distance_to_user": 0.35,
                "rating_info": {"count": 2194, "value": 4.79, "display": 4.79},
                "delivery_info": {"delivers_to_user": True, "fee_amount": 0.0, "minimum_order": 0.0},
                "eta": {"min_delivery": 30, "max_delivery": 45, "min_pickup": 15, "max_pickup": 20},
                "is_open_for_delivery": True,
                "is_open_for_pickup": True,
                "is_acquired": True,
                "has_menu": True,
            },
            {
                "id": "f4504204-64aa-401a-9780-e6d736fa6c8a",
                "shop_id": 121788,
                "name": "Rawan's Pizza",
                "web_slug": "mi/riverview/48193/rawan-s-pizza-riverview",
                "address": "17000 Fort St",
                "city": "Riverview",
                "state": "MI",
                "zip_code": "48193",
                "location": {"latitude": 42.1839925, "longitude": -83.1798749},
                "rating_info": {"count": 0, "value": 0.0},
                "delivery_info": {"delivers_to_user": False},
                "is_open_for_delivery": False,
                "is_open_for_pickup": False,
                "schedule_pickup": True,
            },
        ],
    }
    stores = adapter.parse_response(shops_url, "application/json", json.dumps(shops_payload).encode(), surface_label="homepage")
    assert len(stores) == 2
    assert adapter._last_total_results == 42
    assert adapter.should_scroll_surface(SurfaceTarget("homepage", "homepage", "Slice", None)) is False
    st0 = stores[0]
    assert st0.platform == "slice"
    assert st0.store_id == "a9658918-447c-44b3-a529-fac9982ab856"
    assert st0.store_url == "https://slicelife.com/restaurants/mi/southgate/48195/andy-s-pizza-subs-southgate/menu"
    assert st0.latitude == pytest.approx(42.2140517)
    assert st0.rating == pytest.approx(4.79)
    assert st0.rating_count == 2194
    assert st0.eta_str == "30-45 min"
    assert st0.raw_extra["domain_name"] == "andyspizzasubs.com"
    assert st0.cuisines == ["Pizzeria", "healthy pizza", "veggie pizza"]
    st1 = stores[1]
    assert st1.rating is None  # zero-count 0.0 rating normalized to None
    assert st1.is_currently_available is False
    assert st1.pickup_available is True

    assert adapter.detect_interruption("https://slicelife.com/", "Just a moment...", "", 403).kind == "challenge"
    assert adapter.detect_interruption("https://slicelife.com/", "Slice", "ok", 429).kind == "rate_limited"
    assert adapter.detect_interruption("https://slicelife.com/shop/search", "Slice", "ok", 200) is None


def test_beyondmenu_adapter_loadmap_cards_and_pagination():
    import base64
    from marketplace_discovery.beyondmenu import BeyondMenuBrowseAdapter, parse_beyondmenu_pager

    adapter = BeyondMenuBrowseAdapter()
    search_url = "https://www.beyondmenu.com/address/search.aspx"
    assert adapter.should_capture_response(search_url, "document", "text/html; charset=utf-8") is True
    assert adapter.should_capture_response(search_url, "xhr", "text/plain; charset=utf-8") is True
    assert adapter.should_capture_response("https://www.beyondmenu.com/", "document", "text/html") is False

    info_html = (
        "<div class='sm-infowindow-container'>"
        "<a href='https://www.beyondmenu.com/47849/southgate/new-hunan-chinese-restaurant-southgate-48195.aspx'>"
        "<div class='sm-infowindow-restaurantname'>New Hunan Chinese Restaurant</div>"
        "<div class='sm-infowindow-rating'><span class='rating-value'>4.65</span>"
        "<span class='rating-count'>(34 ratings)</span></div>"
        "<div class='sm-infowindow-cuisines'>Chinese, Asian</div>"
        "<div class='sm-infowindow-ordertypedescription'>Delivery <b>$6.98</b> &bull; <b>No Minimum</b></div>"
        "<div class='sm-infowindow-label-coupons'>COUPONS</div></a></div>"
    )
    b64 = base64.b64encode(info_html.encode("utf-8")).decode("ascii")
    # Build realistic >500-byte Pickup page-1 HTML with both LoadMap marker and card DOM
    page1_html = (
        "<html><body><div>1 - 20 of 135 restaurants near , Southgate, MI</div>"
        "<div class='sr-restaurant-link-wrapper2'>"
        "<a href='https://www.beyondmenu.com/47849/southgate/new-hunan-chinese-restaurant-southgate-48195.aspx'>"
        "<span class='sr-restaurant-link-businessname'>1. New Hunan Chinese Restaurant</span>"
        "<span>Dist 1.97 mi</span></a></div>"
        "<script>cph_searchMapCtrl_MapAPI.LoadMap(42.2139, -83.1938, [{"
        "position: { lat: 42.2265763, lng: -83.2283495 }, "
        f"infoWindowData: {{ contentBase64: '{b64}' }}"
        "}]);</script>"
        + (" " * 200)
        + "</body></html>"
    )
    stores = adapter.parse_response(search_url, "text/html", page1_html.encode("utf-8"), surface_label="homepage")
    assert len(stores) == 1
    st = stores[0]
    assert st.platform == "beyondmenu"
    assert st.store_id == "47849"
    assert st.name == "New Hunan Chinese Restaurant"
    assert st.city == "Southgate"
    assert st.state == "MI"
    assert st.postal_code == "48195"
    assert st.latitude == pytest.approx(42.2265763)
    assert st.longitude == pytest.approx(-83.2283495)
    assert st.distance_miles == pytest.approx(1.97)
    assert st.rating == pytest.approx(4.65)
    assert st.rating_count == 34
    assert st.cuisines == ["Chinese", "Asian"]
    assert st.delivery_fee_amount == pytest.approx(6.98)
    assert st.pickup_available is True
    assert st.delivery_available is True
    assert adapter.should_scroll_surface(SurfaceTarget("homepage", "homepage", "BM", None)) is True

    # Delivery-mode HTML without LoadMap (single-page 11 restaurants -> stops scrolling)
    deliv_html = (
        "<html><body><div>11 restaurants near , Southgate, MI</div>"
        "<div class='sr-restaurant-link-wrapper2'>"
        "<a href='https://www.beyondmenu.com/62362/melvindale/ming-sun-restaurant-melvindale-48122.aspx'>"
        "<span class='sr-restaurant-link-businessname'>Ming Sun Restaurant</span>"
        "<span class='sr-restaurant-link-cuisines'>Chinese</span>"
        "<span class='sr-restaurant-link-deliveryfee-value'>Free</span>"
        "<span>4.7 mi</span></a></div>"
        + (" " * 300)
        + "</body></html>"
    )
    deliv_stores = adapter.parse_response(search_url, "text/html", deliv_html.encode("utf-8"), surface_label="mode:delivery")
    assert len(deliv_stores) == 1
    assert deliv_stores[0].store_id == "62362"
    assert deliv_stores[0].name == "Ming Sun Restaurant"
    assert deliv_stores[0].city == "Melvindale"
    assert deliv_stores[0].postal_code == "48122"
    assert deliv_stores[0].delivery_fee_amount == pytest.approx(0.0)
    assert deliv_stores[0].delivery_available is True
    assert adapter.should_scroll_surface(SurfaceTarget("mode:delivery", "mode", "BM Delivery", None)) is False

    # Last page range stops pagination
    last_pager = parse_beyondmenu_pager("121 - 135 of 135 restaurants near , Southgate, MI")
    assert last_pager["has_more"] is False
    assert last_pager["total"] == 135
    assert adapter.detect_interruption(search_url, "Just a moment...", "cloudflare", 403).kind == "challenge"
    assert adapter.detect_interruption(search_url, "Search Nearby | Beyond Menu", "ok", 200) is None


def test_fivestar_and_takeoutstar_activemenus_adapter():
    from marketplace_discovery.fivestar import (
        ActiveMenusBrowseAdapter,
        TakeoutStarBrowseAdapter,
        extract_activemenus_markets,
        match_activemenus_markets,
    )

    fs = ActiveMenusBrowseAdapter()
    ts = TakeoutStarBrowseAdapter()
    assert fs.should_capture_response("https://www.fivestar.express/restaurants", "document", "text/html") is True
    assert fs.should_capture_response("https://www.takeoutstar.com/restaurants", "document", "text/html") is False
    assert ts.should_capture_response("https://www.takeoutstar.com/restaurants", "document", "text/html") is True

    dir_html = (
        '<html><body>'
        '<a href="https://www.fivestar.express/restaurants/Best-Restaurants-In-Dothan-Food-Delivery">AL | Dothan (45)</a>'
        '<a href="https://www.fivestar.express/restaurants/Allen-Park-Brownstown-Southgate-Taylor-Wyandotte-Food-Delivery">'
        'Down River Food Express (73)</a>'
        '<a class="restaurant-card-wrapper " title="Order food from Camino Real Mexican Grill" '
        'href="https://www.fivestar.express/order/restaurant/camino-real-mexican-grill-menu/83622">'
        '<div class="restaurant-card-image" style="background-image: url(https://cdn.example/83622.jpg)"></div>'
        '<p class="restaurant-card-title">Camino Real Mexican Grill</p>'
        '<p class="restaurant-card-cuisine">Mexican, Tex-Mex</p>'
        '<p class="restaurant-card-fee">$3.99</p>'
        '<p class="restaurant-card-time">30-45 min</p>'
        '</a></body></html>'
    )
    markets = extract_activemenus_markets(dir_html, base_url="https://www.fivestar.express")
    assert len(markets) == 2
    matched = match_activemenus_markets(markets, city_token="Southgate", state_token="MI")
    assert len(matched) == 1
    assert "Down River" in matched[0]["label"]

    # Before open_surface enables card capture, `/restaurants` extracts markets only (no AL leak)
    assert fs.parse_response("https://www.fivestar.express/restaurants", "text/html", dir_html.encode(), surface_label="homepage") == []
    assert len(fs._markets) == 2

    # Market page extracts cards cleanly
    fs._active_market_label = "Down River Food Express (73)"
    fs._target_state = "MI"
    fs._capture_directory_cards = True
    stores = fs.parse_response(
        "https://www.fivestar.express/restaurants/Allen-Park-Brownstown-Southgate-Taylor-Wyandotte-Food-Delivery",
        "text/html",
        dir_html.encode(),
        surface_label="market:down_river_food_express",
    )
    assert len(stores) == 1
    st = stores[0]
    assert st.platform == "fivestar"
    assert st.store_id == "83622"
    assert st.name == "Camino Real Mexican Grill"
    assert st.store_url == "https://www.fivestar.express/order/restaurant/camino-real-mexican-grill-menu/83622"
    assert st.cuisines == ["Mexican", "Tex-Mex"]
    assert st.delivery_fee_amount == pytest.approx(3.99)
    assert st.eta_str == "30-45 min"
    assert st.raw_extra["market"] == "Down River Food Express (73)"

    # Lightning API response capture & enrichment merge (addresses, coordinates, googlePlacesID)
    lightning_url = (
        "https://www.fivestar.express/rest_api/lightning/v1/restaurant/"
        "83622/11/22/ABCD/12345?language=en&date=12/08/2026&time=ASAP&type=TAKEOUT"
    )
    assert fs.should_capture_response(lightning_url, "fetch", "application/json; charset=utf-8") is True
    assert (
        fs.should_capture_response(
            "https://www.fivestar.express/rest_api/lightning/v1/restaurant/83622/menu?dlid=1",
            "fetch",
            "application/json",
        )
        is False
    )
    assert (
        fs.should_capture_response(
            "https://www.fivestar.express/rest_api/lightning/v1/restaurant/search",
            "fetch",
            "application/json",
        )
        is False
    )
    lightning_payload = {
        "status": 200,
        "entityId": 83622,
        "sourceId": 83622,
        "entityName": "Camino Real Mexican Grill",
        "merchantName": "Camino Real Mexican Grill",
        "merchantPhone": "734-281-0000",
        "merchantWebsite": "https://caminoreal.example",
        "googlePlacesID": "ChIJcamino123",
        "delivery": "Y",
        "takeout": "Y",
        "isOpen": True,
        "cuisines": [{"name": "Mexican"}],
        "entityAddress": {
            "address": "3851 Fort St",
            "city": "Wyandotte",
            "state": "MI",
            "zip": "48192",
            "geolocation": {"lat": "42.2015", "lng": "-83.1752"},
        },
        "entityAdditionalInfo": {"deliveryLocation": {"deliveryLocationId": 42}},
        "menu": {"menuId": 9901},
    }
    enriched = fs.parse_response(
        lightning_url,
        "application/json",
        json.dumps(lightning_payload).encode(),
        surface_label="market:down_river_food_express",
    )
    assert len(enriched) == 1
    merged = merge_store_records(st.to_dict(), enriched[0].to_dict())
    assert merged["store_url"] == "https://www.fivestar.express/order/restaurant/camino-real-mexican-grill-menu/83622"
    assert merged["street_address"] == "3851 Fort St"
    assert merged["city"] == "Wyandotte"
    assert merged["state"] == "MI"
    assert merged["postal_code"] == "48192"
    assert merged["latitude"] == pytest.approx(42.2015)
    assert merged["longitude"] == pytest.approx(-83.1752)
    assert merged["place_id"] == "ChIJcamino123"
    assert merged["phone"] == "734-281-0000"
    assert merged["raw_extra"]["market"] == "Down River Food Express (73)"
    assert merged["raw_extra"]["enriched_via_lightning"] is True


def test_menufy_adapter_parsing_and_geoip_guard():
    from marketplace_discovery.menufy import MenufyBrowseAdapter

    adapter = MenufyBrowseAdapter()
    url = "https://order.menufy.com/locations"
    assert adapter.should_capture_response(url, "fetch", "application/json; charset=utf-8") is True
    assert adapter.should_capture_response("https://order.menufy.com/", "document", "text/html") is False

    payload = {
        "IsAccurateAddress": True,
        "Locations": [
            {
                "LocationId": 53476,
                "Name": "Thai Place",
                "Domain": "Thaiplacemi.com",
                "DomainUrl": "https://www.Thaiplacemi.com/order",
                "Address": "15230 Eureka Rd",
                "Lat": 42.1998735,
                "Lon": -83.2083635,
                "Distance": 1.2,
                "AllCuisines": ["Thai", "Asian"],
                "Carryout": 1,
                "Delivery": 1,
                "DeliveryFee": "$4.99",
                "DeliveryFeeDecimal": "4.99",
                "DeliveryMinimum": 15.0,
                "Open": 1,
                "GooglePlaceId": "ChIJb_RkDYI3O4gRWgtFNK2QRfE",
                "GoogleReviewsRating": 4.0,
                "GoogleReviewsCount": 646,
            }
        ],
    }
    # Ignored before set_location activates _location_ready
    assert adapter.parse_response(url, "application/json", json.dumps(payload).encode(), surface_label="homepage") == []
    adapter._location_ready = True
    adapter._target_state = "MI"
    stores = adapter.parse_response(url, "application/json", json.dumps(payload).encode(), surface_label="homepage")
    assert len(stores) == 1
    st = stores[0]
    assert st.platform == "menufy"
    assert st.store_id == "53476"
    assert st.name == "Thai Place"
    assert st.store_url == "https://www.Thaiplacemi.com/order"
    assert st.street_address == "15230 Eureka Rd"
    assert st.latitude == pytest.approx(42.1998735)
    assert st.rating == pytest.approx(4.0)
    assert st.rating_count == 646
    assert st.raw_extra["google_place_id"] == "ChIJb_RkDYI3O4gRWgtFNK2QRfE"
    assert adapter.should_scroll_surface(SurfaceTarget("homepage", "homepage", "Menufy", None)) is False


def test_chownow_adapter_parsing_and_pagination():
    from marketplace_discovery.chownow import ChowNowBrowseAdapter, _pick_best_suggestion_index

    # Street-name lookalike regression: never pick "Southgate DrivePlainwell, MI, USA" over "SouthgateMI, USA"
    assert (
        _pick_best_suggestion_index(
            ["Southgate DrivePlainwell, MI, USA", "SouthgateMI, USA", "Southgate, KY, USA"],
            city_token="Southgate",
            state_token="MI",
        )
        == 1
    )
    assert (
        _pick_best_suggestion_index(
            ["Southgate DrivePlainwell, MI, USA"],
            city_token="Southgate",
            state_token="MI",
        )
        is None
    )

    adapter = ChowNowBrowseAdapter()
    url = "https://api.chownow.com/api/restaurant?pf=1&u_lat=42.21&u_lon=-83.19&limit=30"
    assert adapter.should_capture_response(url, "fetch", "application/json") is True
    assert adapter.should_capture_response("https://api.chownow.com/api/restaurant/facets", "fetch", "application/json") is False

    payload = {
        "total": 7,
        "offset": 0,
        "limit": 30,
        "next": None,
        "restaurants": [
            {
                "id": "22907",
                "restaurant_company_id": "16133",
                "name": "Mexican Gardens Restaurant - Southgate",
                "phone": "7342821234",
                "distance": 1.56,
                "primary_cuisine": "Mexican",
                "cuisines": [{"name": "Mexican"}, {"name": "Latin"}],
                "is_delivery_available": True,
                "is_pickup_available": True,
                "address": {
                    "street_address1": "15950 Eureka Rd",
                    "city": "Southgate",
                    "state": "MI",
                    "zip": "48195",
                    "latitude": 42.1992722,
                    "longitude": -83.2171783,
                },
            }
        ],
    }
    adapter._location_ready = True
    stores = adapter.parse_response(url, "application/json", json.dumps(payload).encode(), surface_label="homepage")
    assert len(stores) == 1
    st = stores[0]
    assert st.platform == "chownow"
    assert st.store_id == "22907"
    assert st.store_url == "https://www.chownow.com/order/16133/locations/22907"
    assert st.city == "Southgate"
    assert st.postal_code == "48195"
    assert st.cuisines == ["Mexican", "Latin"]
    assert adapter.should_scroll_surface(SurfaceTarget("homepage", "homepage", "ChowNow", None)) is False


def test_eatstreet_adapter_parsing_and_locale_url():
    from marketplace_discovery.eatstreet import EatStreetBrowseAdapter

    adapter = EatStreetBrowseAdapter()
    url = "https://eatstreet.com/api/v2/restaurant-cards/locales/detroit-mi"
    assert adapter.should_capture_response(url, "xhr", "application/json;charset=utf-8") is True
    payload = {
        "locale": {"url": "detroit-mi", "state": "MI"},
        "cards": [
            {
                "id": 89188,
                "name": "Potbelly Sandwich Shop - Campus Martius (331)",
                "vanityUrl": "/potbelly-sandwich-shop-campus-martius-woodward-ave",
                "location": {"latitude": 42.331257, "longitude": -83.0474648},
                "cuisines": ["Subs & Sandwiches", "Soup"],
                "deliveryFee": "$2.49+",
                "baseDeliveryFee": 2.49,
                "minDeliveryEta": 25,
                "maxDeliveryEta": 40,
                "orderingAvailability": {"delivery": "OPEN_NOW", "takeout": "OPEN_NOW"},
                "filters": ["OPEN_NOW", "OFFERS_PICKUP", "OFFERS_DELIVERY"],
            }
        ],
    }
    stores = adapter.parse_response(url, "application/json", json.dumps(payload).encode(), surface_label="homepage")
    assert len(stores) == 1
    st = stores[0]
    assert st.platform == "eatstreet"
    assert st.store_id == "89188"
    assert st.store_url == "https://eatstreet.com/detroit-mi/restaurants/potbelly-sandwich-shop-campus-martius-woodward-ave"
    assert st.state == "MI"
    assert st.eta_str == "25-40 min"
    assert st.delivery_available is True
    assert st.pickup_available is True


def test_gohalalfood_adapter_parsing_retail_filter_and_distance_cap():
    from marketplace_discovery.gohalalfood import GoHalalFoodBrowseAdapter

    adapter = GoHalalFoodBrowseAdapter(max_distance_miles=20.0)
    url = "https://api.gohalalfood.com/restaurants?page=1&limit=12&state=MI&latitude=42.32&longitude=-83.17&sortOrder=asc"
    assert adapter.should_capture_response(url, "fetch", "application/json") is True
    assert (
        adapter.should_capture_response(
            "https://api.gohalalfood.com/restaurants/with-active-offers?limit=10", "fetch", "application/json"
        )
        is False
    )

    payload = {
        "data": {
            "total": 339,
            "data": [
                {
                    "id": "961ad522-acb7-4fa6-b2b6-68bed19d3998",
                    "name": "Fratelli's Eateries",
                    "slug": "mi/dearborn/fratellis-eateries",
                    "latitude": 42.3329531,
                    "longitude": -83.1759328,
                    "address_json": json.dumps({"street_address": ["5960 Schaefer Road"], "city": "Dearborn", "state": "MI", "zip_code": "48126"}),
                    "phone": "+13134666600",
                    "cuisine_type": "Pizza/Pasta",
                    "order_type": "BOTH",
                    "is_open": True,
                    "distance": 1.19,
                },
                {
                    "id": "grocery-1",
                    "name": "Al-Barakah Halal Grocery Shop",
                    "slug": "mi/dearborn/al-barakah",
                    "latitude": 42.31,
                    "longitude": -83.18,
                    "category": "Halal Grocery Shops",
                    "distance": 2.5,
                },
            ],
        }
    }
    adapter._location_ready = True
    stores = adapter.parse_response(url, "application/json", json.dumps(payload).encode(), surface_label="homepage")
    assert len(stores) == 2
    by_id = {s.store_id: s for s in stores}
    frat = by_id["961ad522-acb7-4fa6-b2b6-68bed19d3998"]
    assert frat.store_url == "https://gohalalfood.com/restaurant/mi/dearborn/fratellis-eateries/961ad522-acb7-4fa6-b2b6-68bed19d3998"
    assert frat.street_address == "5960 Schaefer Road"
    assert frat.city == "Dearborn"
    assert frat.distance_miles == pytest.approx(0.74)
    assert frat.raw_extra["distance_km"] == pytest.approx(1.19)
    assert frat.is_restaurant is True
    assert by_id["grocery-1"].is_restaurant is False
    assert adapter.should_scroll_surface(SurfaceTarget("homepage", "homepage", "GHF", None)) is True

    # Distance cap stops infinite scroll once all stores on page exceed max_distance_miles
    far_payload = {
        "data": {
            "total": 339,
            "data": [{"id": "far-1", "name": "Far Spot", "slug": "mi/flint/far", "distance": 35.0}],
        }
    }
    adapter.parse_response(url.replace("page=1", "page=10"), "application/json", json.dumps(far_payload).encode(), surface_label="homepage")
    assert adapter.should_scroll_surface(SurfaceTarget("homepage", "homepage", "GHF", None)) is False


def test_doordash_state_token_extraction_and_response_gate():
    assert DoorDashBrowseAdapter._extract_state_token("6000 Middlebelt Rd, Garden City, MI 48135") == "MI"
    assert DoorDashBrowseAdapter._extract_state_token("23555 Goddard Rd, Taylor, MI 48180") == "MI"
    assert DoorDashBrowseAdapter._extract_state_token("Garden City, MI, USA") == "MI"
    assert DoorDashBrowseAdapter._extract_state_token("123 Main St, San Jose, CA 95112") == "CA"
    assert DoorDashBrowseAdapter._extract_state_token("123 Main St, Toronto, CA") is None

    adapter = DoorDashBrowseAdapter()
    adapter._accept_responses = False
    assert (
        adapter.should_capture_response(
            "https://www.doordash.com/unified-gateway/cx/v3/feed/homepage?cursor=abc",
            "fetch",
            "application/json",
        )
        is False
    )
    adapter._accept_responses = True
    assert (
        adapter.should_capture_response(
            "https://www.doordash.com/unified-gateway/cx/v3/feed/homepage?cursor=abc",
            "fetch",
            "application/json",
        )
        is True
    )


def test_engine_scroll_performance_defaults_and_non_reflow_interruption_check(tmp_path):
    from marketplace_discovery.engine import MarketplaceBrowseEngine
    from marketplace_discovery.slice import SliceBrowseAdapter

    dd = DoorDashBrowseAdapter()
    ue = UberEatsBrowseAdapter()
    gh = GrubhubBrowseAdapter()
    sl = SliceBrowseAdapter()
    assert dd.supports_tab_recycle is True
    assert ue.supports_tab_recycle is True
    assert gh.supports_tab_recycle is True
    assert sl.supports_tab_recycle is False

    storage = DiscoveryStorage(
        raw_dir=tmp_path / "raw",
        derived_dir=tmp_path / "derived",
        output_prefix="test-dd",
        platform="doordash",
        address="Taylor, MI",
        route_id="webshare-static-02",
    )
    engine = MarketplaceBrowseEngine(
        adapter=dd,
        storage=storage,
        pacer=BrowsePacer(scale=0.0),
        playwright_proxy={"server": "http://127.0.0.1:8080"},
        proxy_meta={"route_id": "webshare-static-02", "proxy_kind": "static"},
        profile_dir=tmp_path / "profile",
    )
    assert engine.recycle_page_every == 12
    assert engine.blocker_check_interval == 8

    captured_scripts: list[str] = []

    class _FakePage:
        url = "https://www.doordash.com/home"

        async def title(self):
            return "DoorDash"

        async def evaluate(self, script: str):
            captured_scripts.append(script)
            return "Welcome to DoorDash Taylor MI"

    assert asyncio.run(engine.check_interruption(_FakePage())) is None
    assert len(captured_scripts) == 1
    assert "createTreeWalker" in captured_scripts[0]
    assert "innerText" not in captured_scripts[0]


def test_doordash_cuisine_modes_on_page_all_top_bottom_and_custom():
    from marketplace_discovery.doordash import (
        DOORDASH_CUISINES_BY_COUNT,
        parse_doordash_cuisine_spec,
    )
    from scrape_marketplace_discovery import build_parser

    assert parse_doordash_cuisine_spec("on-page") == [("on-page", None)]
    assert parse_doordash_cuisine_spec("all") == [("all", None)]
    assert parse_doordash_cuisine_spec("all-chips") == [("all", None)]
    assert parse_doordash_cuisine_spec("top:10") == [("top", 10)]
    assert parse_doordash_cuisine_spec("top-5") == [("top", 5)]
    assert parse_doordash_cuisine_spec("bottom:8") == [("bottom", 8)]
    assert parse_doordash_cuisine_spec("bottom-4") == [("bottom", 4)]
    assert parse_doordash_cuisine_spec("Italian, Indian, BBQ") == [
        ("custom", "Italian"),
        ("custom", "Indian"),
        ("custom", "BBQ"),
    ]
    assert parse_doordash_cuisine_spec(["on-page", "top:10", "bottom:5", "Indian"]) == [
        ("on-page", None),
        ("top", 10),
        ("bottom", 5),
        ("custom", "Indian"),
    ]
    assert parse_doordash_cuisine_spec("on-page,top:10") == [("on-page", None), ("top", 10)]
    with pytest.raises(ValueError):
        parse_doordash_cuisine_spec("top:0")
    with pytest.raises(ValueError):
        parse_doordash_cuisine_spec("bottom:abc")
    with pytest.raises(ValueError):
        parse_doordash_cuisine_spec(["on-page", "top:bad"])

    # CLI accepts space-separated, repeated, or comma-separated multiple selectors
    parser = build_parser()
    a1 = parser.parse_args(
        ["--address", "Taylor, MI", "--route", "webshare-static-02", "--doordash-cuisines", "on-page", "top:5"]
    )
    assert [t for g in a1.doordash_cuisines for t in g] == ["on-page", "top:5"]
    a2 = parser.parse_args(
        [
            "--address", "Taylor, MI", "--route", "webshare-static-02",
            "--doordash-cuisines", "on-page", "--doordash-cuisines", "bottom:3",
        ]
    )
    assert [t for g in a2.doordash_cuisines for t in g] == ["on-page", "bottom:3"]

    class _FakeHomePage:
        async def evaluate(self, _script: str):
            return {
                "url": "https://www.doordash.com/home",
                "topBar": [
                    {"text": "Chicken", "href": "/search/store/Chicken?suggestion_type=cuisine"},
                    {"text": "Pizza", "href": "/search/store/Pizza?suggestion_type=cuisine"},
                    {"text": "Deals", "href": "/offers"},
                ],
                "seeAll": [
                    {"text": "See All", "aria": "See All Most loved", "href": "/categories/most-loved"},
                ],
            }

    # 1. Default on-page mode preserves exact live chips only
    ad_default = DoorDashBrowseAdapter()
    t_default = asyncio.run(ad_default.discover_surfaces(_FakeHomePage(), None))
    ids_default = [t.surface_id for t in t_default]
    assert ids_default == ["homepage", "see_all:most_loved", "top_bar:chicken", "top_bar:pizza", "top_bar:deals"]

    # 2. All mode keeps live chips first, then appends all missing observed chips
    ad_all = DoorDashBrowseAdapter(cuisine_spec="all")
    t_all = asyncio.run(ad_all.discover_surfaces(_FakeHomePage(), None))
    top_all = [t for t in t_all if t.kind == "top_bar"]
    assert len(top_all) == len(DOORDASH_CUISINES_BY_COUNT) + 1  # +1 for live "Deals"
    assert top_all[0].surface_id == "top_bar:chicken" and top_all[0].href is not None
    italian_t = next(t for t in top_all if t.surface_id == "top_bar:italian")
    assert italian_t.href is None
    assert italian_t.url == "https://www.doordash.com/search/store/Italian?suggestion_type=cuisine"

    # 3. Combined on-page + top:5 preserves live chips first and appends missing top-5 without duplicating Chicken
    ad_combo = DoorDashBrowseAdapter(cuisine_spec=["on-page", "top:5"])
    t_combo = asyncio.run(ad_combo.discover_surfaces(_FakeHomePage(), None))
    combo_top = [t for t in t_combo if t.kind == "top_bar"]
    assert [t.label for t in combo_top] == [
        "Top bar: Chicken",
        "Top bar: Pizza",
        "Top bar: Deals",
        "Top bar: Sandwiches",
        "Top bar: Burgers",
        "Top bar: Steak",
        "Top bar: Coffee",
    ]
    assert combo_top[0].href == "/search/store/Chicken?suggestion_type=cuisine"
    assert combo_top[3].href is None

    # 4. Combined top:3 + bottom:3 + overlapping top/bottom dedupes cleanly
    ad_tb = DoorDashBrowseAdapter(cuisine_spec=["top:3", "bottom:3"], cuisines_only=True)
    t_tb = asyncio.run(ad_tb.discover_surfaces(_FakeHomePage(), None))
    assert all(t.kind == "top_bar" for t in t_tb)
    assert [t.label for t in t_tb] == [
        "Top bar: Chicken",
        "Top bar: Sandwiches",
        "Top bar: Burgers",
        "Top bar: Snacks",
        "Top bar: Korean",
        "Top bar: Indian",
    ]
    ad_overlap = DoorDashBrowseAdapter(cuisine_spec=["top:25", "bottom:25"], cuisines_only=True)
    t_overlap = asyncio.run(ad_overlap.discover_surfaces(_FakeHomePage(), None))
    assert len(t_overlap) == len(DOORDASH_CUISINES_BY_COUNT)
    assert len({t.surface_id for t in t_overlap}) == len(DOORDASH_CUISINES_BY_COUNT)

    # 5. Custom explicit list combined with on-page
    ad_custom = DoorDashBrowseAdapter(cuisine_spec="Italian, Middle Eastern", cuisines_only=True)
    t_custom = asyncio.run(ad_custom.discover_surfaces(_FakeHomePage(), None))
    assert [t.url for t in t_custom] == [
        "https://www.doordash.com/search/store/Italian?suggestion_type=cuisine",
        "https://www.doordash.com/search/store/Middle%20Eastern?suggestion_type=cuisine",
    ]


def test_hybrid_food_counter_candidate_flag_and_export(tmp_path):
    from marketplace_discovery.models import is_hybrid_food_counter_candidate

    assert is_hybrid_food_counter_candidate(
        {"platform": "doordash", "is_restaurant": False, "business_vertical_id": "67", "classification_reason": "non_restaurant_bvid:67"}
    ) is True
    assert is_hybrid_food_counter_candidate(
        {"platform": "doordash", "is_restaurant": False, "business_vertical_id": "168", "classification_reason": "non_restaurant_bvid:168"}
    ) is True
    assert is_hybrid_food_counter_candidate(
        {"platform": "doordash", "is_restaurant": False, "business_vertical_id": "10606905", "classification_reason": "non_restaurant_bvid:10606905"}
    ) is False  # Home Depot / Lowe's
    assert is_hybrid_food_counter_candidate(
        {"platform": "doordash", "is_restaurant": False, "business_vertical_id": "265", "classification_reason": "non_restaurant_bvid:265"}
    ) is False  # Five Below
    assert is_hybrid_food_counter_candidate(
        {"platform": "doordash", "is_restaurant": True, "business_vertical_id": "0", "classification_reason": "business_vertical_id=0"}
    ) is False
    assert is_hybrid_food_counter_candidate(
        {"platform": "grubhub", "is_restaurant": False, "classification_reason": "non_restaurant_merchant_type:CONVENIENCE"}
    ) is True
    assert is_hybrid_food_counter_candidate(
        {"platform": "ubereats", "is_restaurant": False, "classification_reason": "non_restaurant_vertical:convenience_feed"}
    ) is True
    assert is_hybrid_food_counter_candidate(
        {"platform": "ubereats", "is_restaurant": False, "classification_reason": "non_restaurant_vertical:pharmacy_feed"}
    ) is False

    storage = DiscoveryStorage(
        raw_dir=tmp_path / "raw",
        derived_dir=tmp_path / "derived",
        output_prefix="doordash-test",
        platform="doordash",
        address="Lincoln Park, MI",
        route_id="webshare-static-02",
    )
    storage.load_or_init(resume=False)
    storage.upsert_stores(
        [
            DiscoveredStore(
                platform="doordash",
                store_id="24938507",
                name="La Bodega",
                business_vertical_id="67",
                is_restaurant=False,
                classification_reason="non_restaurant_bvid:67",
            ),
            DiscoveredStore(
                platform="doordash",
                store_id="32732337",
                name="The Home Depot",
                business_vertical_id="10606905",
                is_restaurant=False,
                classification_reason="non_restaurant_bvid:10606905",
            ),
            DiscoveredStore(
                platform="doordash",
                store_id="1001",
                name="Local Taco",
                business_vertical_id="0",
                is_restaurant=True,
                classification_reason="business_vertical_id=0",
            ),
        ]
    )
    out = storage.export_derived()
    all_rows = [json.loads(l) for l in Path(out["all_stores_jsonl"]).read_text().splitlines() if l.strip()]
    by_id = {r["store_id"]: r for r in all_rows}
    assert by_id["24938507"]["hybrid_food_counter_candidate"] is True
    assert by_id["32732337"]["hybrid_food_counter_candidate"] is False
    assert by_id["1001"]["hybrid_food_counter_candidate"] is False
    summary = json.loads(Path(out["summary_json"]).read_text())
    assert summary["counts"]["hybrid_food_counter_candidates"] == 1


def test_grubhub_fast_surface_ordering_and_cuisine_cap():
    import asyncio
    import scrape_marketplace_discovery as cli

    adapter = GrubhubBrowseAdapter(
        include_closed=True,
        include_supplementary_cuisines=False,
        include_pickup_pass=True,
        include_pickup_cuisines=False,
        max_cuisines=2,
    )
    adapter._location_coords = {"latitude": "42.2575", "longitude": "-83.2110", "geohash": "dpsb4uu"}
    adapter._saw_include_closed_facets = True
    adapter._cuisine_facets = [
        {"value": "Steak", "count": 12, "link_fragment": ""},
        {"value": "Grocery", "count": 300, "link_fragment": ""},
        {"value": "American", "count": 210, "link_fragment": ""},
        {"value": "Pizza", "count": 155, "link_fragment": ""},
        {"value": "Mexican", "count": 90, "link_fragment": ""},
    ]

    class DummyEngine:
        _current_surface_label = ""

        async def drain_responses(self):
            return None

    targets = asyncio.run(adapter.discover_surfaces(page=None, engine=DummyEngine()))
    ids = [t.surface_id for t in targets]
    # homepage is omitted by default; search:pickup_all runs right after search:all_restaurants
    assert ids[:2] == ["search:all_restaurants", "search:pickup_all"]
    assert "homepage" not in ids
    # Opting back into homepage restores it
    adapter_hp = GrubhubBrowseAdapter(
        include_closed=True,
        include_homepage=True,
        include_supplementary_cuisines=False,
        include_pickup_pass=True,
        include_pickup_cuisines=False,
        max_cuisines=2,
    )
    adapter_hp._location_coords = dict(adapter._location_coords)
    adapter_hp._saw_include_closed_facets = True
    adapter_hp._cuisine_facets = list(adapter._cuisine_facets)
    assert [t.surface_id for t in asyncio.run(adapter_hp.discover_surfaces(page=None, engine=DummyEngine()))[:3]] == [
        "homepage",
        "search:all_restaurants",
        "search:pickup_all",
    ]
    # Grocery is skipped without eating into max_cuisines=2; top 2 food cuisines by count are American & Pizza
    pending_cuisines = [t.surface_id for t in targets if t.surface_id.startswith("cuisine:") and t.status == "pending"]
    assert pending_cuisines == ["cuisine:american", "cuisine:pizza"]
    skipped = [t.surface_id for t in targets if t.status == "skipped"]
    assert skipped == ["cuisine:grocery"]
    # No per-cuisine pickup tabs when include_pickup_cuisines=False
    assert not any(t.surface_id.startswith("pickup:") for t in targets)

    parsed = cli.build_parser().parse_args(
        [
            "--platform",
            "grubhub",
            "--address",
            "6790 Allen Rd, Allen Park, MI 48101",
            "--route",
            "webshare-static-05",
            "--grubhub-no-supplementary",
            "--grubhub-no-pickup-cuisines",
            "--grubhub-max-cuisines",
            "18",
        ]
    )
    assert parsed.grubhub_include_homepage is False
    assert parsed.grubhub_no_supplementary is True
    assert parsed.grubhub_no_pickup_cuisines is True
    assert parsed.grubhub_max_cuisines == 18


def test_engine_ipc_timeout_bounds_hung_evaluate(tmp_path):
    import asyncio
    import pytest
    from marketplace_discovery.engine import MarketplaceBrowseEngine

    storage = DiscoveryStorage(
        raw_dir=tmp_path / "raw",
        derived_dir=tmp_path / "derived",
        output_prefix="test-timeout",
        platform="grubhub",
        address="Dearborn, MI",
        route_id="webshare-static-09",
    )
    engine = MarketplaceBrowseEngine(
        adapter=GrubhubBrowseAdapter(),
        storage=storage,
        pacer=BrowsePacer(scale=0.0),
        playwright_proxy={"server": "http://127.0.0.1:8080"},
        proxy_meta={"route_id": "webshare-static-09", "proxy_kind": "static"},
        profile_dir=tmp_path / "profile",
        ipc_timeout_s=0.1,
    )

    class HungPage:
        url = "https://www.grubhub.com/search?orderMethod=pickup"

        async def evaluate(self, *args, **kwargs):
            await asyncio.sleep(5.0)
            return {}

    with pytest.raises((TimeoutError, asyncio.TimeoutError)):
        asyncio.run(engine._read_scroll_metrics(HungPage()))
