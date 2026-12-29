"""Restaurant feedback must come from the same store, source and observation."""
import json

import pytest

import menu_ratings
from marketplace_discovery.menufy import extract_menufy_locations
from marketplace_discovery.models import merge_store_records
from marketplace_discovery.slice import extract_slice_shops
from parse_toast_menu import restaurant_metadata
from slice_data import parse_catalog
from test_slice_data import modified, SLUG, URL


STAMP = "2026-12-08T14:00:00Z"
GUID = "776d1081-7709-455a-aca9-03b5008bf140"
OTHER = "34c89f18-70ac-4578-8337-b5f2867ffe22"


def slice_page(**changes):
    def add_rating(state):
        identifiers = state["shop"]["shops"][SLUG]["value"]["identifiers"]
        row = {"rating": 4.75, "ratingsCount": 2488, "shouldDisplayRating": True,
               "id": identifiers["uuid"], "shopId": identifiers["shopId"], **changes}
        state["shopRatings"] = {"status": "success", "ratingsByShop": {
            "another": {"rating": 5, "ratingsCount": 100, "shouldDisplayRating": True},
            identifiers["slug"]: row}}
    return modified(add_rating)


@pytest.mark.parametrize("change", [{"shopId": 111}, {"id": OTHER}, {"shouldDisplayRating": None},
                                     {"ratingsCount": 0}, {"rating": 7}])
def test_slice_ignores_malformed_or_other_branch_feedback(change):
    result = parse_catalog(slice_page(**change), URL, observed_at=STAMP)
    assert "rating" not in result["restaurant"]


def test_slice_withheld_score_cannot_resurface_via_public_fields():
    page = slice_page(shouldDisplayRating=False, rating=5, ratingsCount=2)
    result = parse_catalog(page, URL, observed_at=STAMP)["restaurant"]
    assert result["rating_should_display"] is False
    assert result["rating_observed_at"] == STAMP
    assert not {"rating", "rating_count"} & result.keys()
    assert "rating_should_display" not in parse_catalog(page, URL, include_ratings=False)["restaurant"]


def test_slice_discovery_merges_score_and_visibility_together():
    def shop(visible, score, count):
        row = dict(id=123, name="Test Pizza", rating_info={"count": count, "value": score, "should_display": visible})
        return extract_slice_shops({"data": [row]})[0].to_dict()
    visible = shop(True, 4.3, 25)
    hidden = shop(False, 5, 2)
    result = merge_store_records(visible, hidden)
    assert result["rating"] is None and result["raw_extra"]["rating_should_display"] is False
    result = merge_store_records(result, shop(True, 4, 10))
    assert result["rating"] == 4 and result["rating_count"] == 10
    assert result["raw_extra"]["rating_should_display"] is True


def test_menufy_approval_is_never_promoted_to_google_stars():
    native = dict(LocationId=7, Name="Example", Rating=90, TotalVotes=52)
    def discover(**extra):
        return extract_menufy_locations({"Locations": [{**native, **extra}]})[0].to_dict()
    both = discover(GoogleReviewsRating=4.8, GoogleReviewsCount=527)
    assert (both["rating"], both["rating_count"], both["raw_extra"]["rating_source"]) == (4.8, 527, "google")
    only = discover()
    assert only["rating"] is None and only["rating_count"] is None
    assert only["raw_extra"]["menufy_rating_pct"] == 90 and only["raw_extra"]["menufy_votes"] == 52
    merged = merge_store_records(both, only)
    assert merged["rating"] is None and merged["raw_extra"]["rating_source"] is None


@pytest.mark.parametrize("changes", [{"bestRating": 5}, {"ratingCount": 0}, {"ratingValue": 101},
                                     {"ratingCount": "12+"}, {"ratingValue": False}])
def test_menufy_rejects_other_scales_and_invalid_percentages(changes):
    raw = {"@type": "AggregateRating", "ratingValue": 90, "ratingCount": 52, "bestRating": 100, **changes}
    assert menu_ratings.menufy_approval({"jsonld": {"aggregateRating": raw}}) == {}


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    monkeypatch.setattr(menu_ratings, "DISCOVERY_DIR", tmp_path)
    def write(name, **changes):
        row = {"platform": "toast", "store_id": GUID, "name": "Same Name", "rating": 4.86,
               "rating_count": 28, "last_seen_at": STAMP, **changes}
        path = tmp_path / f"toast-{name}-restaurants.jsonl"
        path.write_text("bad row\n" + json.dumps(row) + "\n")
    return write


def test_toast_latest_exact_branch_observation_survives_catalog_refresh(catalog):
    catalog("nearby", store_id=OTHER, rating=1)
    catalog("wrong", platform="slice", rating=2)
    catalog("old", last_seen_at="2026-11-10T00:00:00Z", rating=4.6, rating_count=999)
    catalog("new")
    result = menu_ratings.toast_restaurant(GUID)
    assert result == dict(restaurant_guid=GUID, rating=4.86, rating_count=28,
                          rating_count_kind="exact", rating_count_text="28",
                          rating_source="toast.local.discovery", rating_observed_at=STAMP)
    catalog("new", rating=None, rating_count=0, last_seen_at="2026-12-24T10:00:00Z")
    assert menu_ratings.toast_restaurant(GUID) == {"restaurant_guid": GUID}
    assert restaurant_metadata({"restaurant": result}) == result
    assert menu_ratings.toast_restaurant(None) == {}


def test_toast_historical_menu_requires_a_unique_bound_receipt(catalog):
    catalog("taylor")
    url = "https://order.toasttab.com/online/fixture"
    menu = {"source_url": url, "result": [{"request_context": {"restaurant_guid": GUID, "source_url": url}}]}
    assert restaurant_metadata(menu)["rating_count"] == 28
    menu["result"].append({"request_context": {"restaurant_guid": OTHER, "source_url": url}})
    assert not restaurant_metadata(menu)
    assert not restaurant_metadata({**menu, "source_url": url + "-another-branch"})


def test_slice_worker_replays_visible_rating_in_parsed_menu(tmp_path, monkeypatch):
    import test_slice_worker as fixture
    from parse_slice_menu import parse_slice_capture

    monkeypatch.setattr(fixture, "HTML", slice_page())
    monkeypatch.setattr("time.sleep", lambda _: None)
    browser = fixture.Browser()
    saved = fixture.worker.scrape(fixture.args(tmp_path), browser)
    restaurant = parse_slice_capture(saved)["restaurant"]
    assert restaurant["rating"] == 4.75 and restaurant["rating_count"] == 2488
    assert restaurant["rating_should_display"] is True
    assert restaurant["rating_observed_at"] and restaurant["rating_count_kind"] == "exact"
    assert [request["api"] for request in browser.requests] == [False, True]


def test_menufy_worker_validates_approval_separately_from_identity(tmp_path, monkeypatch):
    from menufy_test_support import Browser, Client, Clock
    from menufy_capture_storage import validate_capture
    from menufy_contract import MenufyContractError
    import scrape_menufy_menu as worker

    class RatedBrowser(Browser):
        def state(self):
            state = super().state()
            state["jsonld"]["aggregateRating"] = {
                "@type": "AggregateRating", "ratingValue": 97, "ratingCount": 348,
                "bestRating": 100, "worstRating": 0}
            return state

    clock = Clock()
    monkeypatch.setattr(worker, "now", clock.now)
    args = worker.parser().parse_args(["https://www.orderthesushibartaylor.com/", str(tmp_path/"menu.json"),
        "--item-id", "12284175", "--expected-location-id", "52986", "--proxy-kind", "datacenter",
        "--request-delay", "0", "0", "--retry-delay", "0", "0", "--run-id", "fixture"])
    saved = worker.scrape(args, Client(clock), browser_class=RatedBrowser)
    restaurant = saved["restaurant"]
    assert restaurant["approval_percent"] == 97 and restaurant["approval_count"] == 348
    assert restaurant["approval_observed_at"] and "rating" not in restaurant
    assert validate_capture(saved)["captured_pairs"] == 1
    restaurant["approval_count"] = 349
    with pytest.raises(MenufyContractError, match="capture_normalization_mismatch"):
        validate_capture(saved)


def test_beyondmenu_header_survives_compact_replay_without_affecting_identity(tmp_path):
    from test_beyondmenu_observation_history import collect, HTML, URL, cart_html, observations, parse_catalog

    header = '<div class="sh-rating"><span class="rating-value">4.72</span><span class="rating-count">(1,118 ratings)</span></div>'
    other = '<div class="rating-value">1</div><div class="rating-count">(1 rating)</div>'
    html = HTML.replace("</body>", header + other + cart_html() + "</body>")
    output = tmp_path / "menu.json"
    capture = collect(output, html=html)
    assert capture["restaurant"]["rating_count"] == 1118
    assert capture["restaurant"]["rating"] == 4.72
    assert capture["restaurant"]["rating_observed_at"]
    restored = observations.read_capture(observations.archive_capture(output, capture))
    assert restored == capture
    later = parse_catalog(html.replace("4.72", "4.71"), URL, URL)
    assert observations.source_matches(later, capture)
    assert "rating" not in parse_catalog(html.replace(header, ""), URL, URL)["restaurant"]


def test_toast_menu_uses_same_branch_even_without_item_options(catalog, tmp_path, monkeypatch):
    import test_toast_graphql_integration as fixture
    from test_toast_options_api import SLUG as toast_slug
    import parse_toast_menu

    catalog("taylor")
    args, _, clients, _ = fixture.setup_run(tmp_path, monkeypatch)
    args.no_options = True
    args.incremental_per_section = None
    original = fixture.inventory_snapshot

    def with_location(*args):
        return {**original(*args), "restaurants": [{"guid": OTHER, "short_url": "other-store"},
                                                  {"guid": GUID, "short_url": toast_slug}]}

    monkeypatch.setattr(fixture, "inventory_snapshot", with_location)
    monkeypatch.setattr("time.sleep", lambda _: None)
    fixture.toast.scrape(args)
    assert not clients[0].api_items
    raw = json.loads(args.output.read_text())
    assert raw["restaurant"] == menu_ratings.toast_restaurant(GUID)
    parsed = tmp_path / "parsed.json"
    monkeypatch.setattr("sys.argv", ["parse_toast_menu", str(args.output), str(parsed)])
    parse_toast_menu.main()
    assert json.loads(parsed.read_text())["restaurant"] == raw["restaurant"]


def test_toast_card_without_feedback_does_not_refresh_a_previous_observation(catalog):
    first = {"platform": "toast", "store_id": GUID, "rating": 4.8, "rating_count": 29, "last_seen_at": STAMP}
    later = {"platform": "toast", "store_id": GUID, "last_seen_at": "2026-12-25T10:00:00Z"}
    merged = merge_store_records(first, later)
    catalog("mixed", **merged)
    assert menu_ratings.toast_restaurant(GUID)["rating_observed_at"] == STAMP
    later["raw_extra"] = {"rating_observed_at": later["last_seen_at"]}
    cleared = merge_store_records(first, later)
    assert cleared["rating"] is None and cleared["rating_count"] is None
    assert cleared["raw_extra"]["rating_observed_at"] == later["last_seen_at"]
