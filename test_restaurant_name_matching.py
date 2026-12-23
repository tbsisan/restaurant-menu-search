"""Catalog and Google discovery integration cases."""

import google_provider_discovery as discovery
from compare_overture_osm import name_address_match_details
from restaurant_name_matching import compare_names


def test_dotted_possessive_matches_in_catalog_and_google_panel():
    entry = dict(name="B.C.'s Pizza", street='1226 Fort St', city='Lincoln Park', source='foursquare')
    other = dict(names=["BC's Pizza"], street='1226 Fort Street')
    result = name_address_match_details(entry, other, 19.6)
    assert result['matches'] and result['name_similarity'] == 1
    panel = '''- heading "BC's Pizza" [level=2]
- generic:
  - link "Address" [e1]
  - text: 1226 Fort Street, Lincoln Park, MI'''
    assert discovery.restaurant_matches_target(entry, panel)
    assert not discovery.restaurant_matches_target(entry, panel.replace('1226', '1250'))


def test_foursquare_compound_panel_needs_branch_evidence():
    entry = dict(name="Wish Bone Broasted Chicken", street="18617 Ecorse Rd", city="Allen Park", source="foursquare")
    panel = '''- heading "Wishbone Broasted Chicken" [level=2]
- generic:
  - link "Address" [e1]
  - text: 18617 Ecorse Rd, Allen Park, MI'''
    assert discovery.restaurant_matches_target(entry, panel)
    assert not discovery.restaurant_matches_target({**entry, 'street': ''}, panel)
    assert not discovery.restaurant_matches_target(entry, panel.replace("18617", "18671"))


def test_fuzzy_panel_name_requires_corroboration_beyond_the_city():
    entry = dict(name="Germania Hall", street="23156 King Rd", city="Brownstown Township")
    panel = '''- heading "Germania Club Downriver" [level=2]
- generic:
  - link "Address" [e1]
  - text: 23156 King Rd, Brownstown Township, MI'''
    assert discovery.restaurant_matches_target(entry, panel)
    assert not discovery.restaurant_matches_target(entry, panel.replace("23156", "23165"))


def test_scoped_catalog_match_uses_same_compound_logic_and_its_existing_location_limits():
    entry = dict(name="Al Basha Subs", street="26517 Ford Rd", city="Dearborn Heights")
    other = dict(names=["Albasha Subs"], street="26517 Ford Rd")
    match = name_address_match_details(entry, other, 18)
    assert match["matches"] and match["name_similarity"] == 1
    assert not name_address_match_details(entry, other, 501)["matches"]
    assert not name_address_match_details(entry, {**other, "street": "26518 Ford Rd"}, 18)["matches"]


def test_shared_name_check_and_branch_evidence_for_biryani_house():
    entry = dict(name="Charminar Biryani House", street="3337 Greenfield Rd", city="Dearborn",
                 source="foursquare")
    other = "Astoria Biryani House"
    assert compare_names(entry["name"], other).matches
    assert discovery.organic_result_name_matches(entry["name"], other + " - Order Online", entry["city"])
    panel = f'''- heading "{other}" [level=2]
- generic:
  - link "Address" [e1]
  - text: 3337 Greenfield Rd, Dearborn, MI'''
    assert discovery.restaurant_matches_target(entry, panel)
    assert not discovery.restaurant_matches_target(entry, panel.replace("3337", "3347"))
    catalog = name_address_match_details(entry, dict(names=[other], street=entry["street"]), 10)
    assert .50 < catalog["name_similarity"] < .75 and not catalog["matches"]


def test_germania_yelp_qualifiers_require_the_same_street_city_and_named_venue():
    title = "GERMANIA CLUB DOWNRIVER - CLOSED"
    text = f'''- generic:
  - link "{title} Yelp" [e1]:
    - /url: https://www.yelp.com/biz/germania-club-downriver
    - heading "{title}" [level=3]
  - button "About this result" [e2]
  - text: 23156 King Rd ... Brownstown Twp, MI 48183'''
    entry = dict(name="Germania Hall", street="23156 King Road", city="Brownstown Township")
    assert discovery.address_matched_yelp_closure(entry, text) == title
    for old, new in [("23156", "23165"), ("Brownstown Twp", "Brownstown"),
                     ("GERMANIA CLUB DOWNRIVER", "GERMANIA EXPRESS"), ("GERMANIA", "ANOTHER")]:
        assert discovery.address_matched_yelp_closure(entry, text.replace(old, new)) is None
    assert not discovery.yelp_closed_title(text, entry["name"])


def test_organic_compound_match_requires_address_in_its_own_result():
    entry = dict(name="The Lobster Pit Stop", street="10405 Ford Rd", city="Dearborn")
    text = '''- link "The Lobster Pitstop - Dearborn Grubhub https://www.grubhub.com › store" [e1]:
  - /url: /goto?url=opaque
- button "About this result" [e2]
- text: 10405 Ford Rd in Dearborn'''
    assert [v["platform"] for v in discovery.address_matched_organic_listings(entry, text)] == ["Grubhub"]
    assert discovery.address_matched_organic_listings(entry, text.replace("10405", "10450")) == []
    assert not discovery.organic_result_name_matches("The Lobster Pit Stop",
        "Another Grill https://www.example.com/the-lobster-pit-stop", "Dearborn")
