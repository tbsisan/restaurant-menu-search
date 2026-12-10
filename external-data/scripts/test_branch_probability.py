from collections import Counter

import pytest

from branch_probability_audit import marginal_table
from branch_probability_data import Listing, candidate_pairs, contact_counts, mark_chains
from branch_probability_model import address_scores, bin_values, measures, probability, signal_evidence
from calibrate_branch_probability import witness_label


def place(key, name="Example Cafe", street="100 North Main Street", lat=42.2, phones=(), pages=(), food=True):
    source = key.split(":")[0]
    return Listing(
        key, source, name, street, "Romulus", lat, -83.2, frozenset(phones), frozenset(pages), food=food
    )


def test_unavailable_address_is_neutral_and_partial_addresses_keep_their_evidence():
    source = place("osm:1")
    missing = place("google:2", street="")
    assert address_scores(source, missing) == (None, None, None)
    partial = place("google:3", street="N Main St")
    assert address_scores(source, partial) == (1, None, None)
    assert address_scores(source, place("google:4", street="100")) == (None, 1, None)
    model = dict(
        intercept=0,
        weights={"street": 2.0, "number": 3.0},
        log_ratios={"street": {"3": 1.0}, "number": {"3": 2.0}},
    )
    assert probability(model, {}) == 0.5
    assert probability(model, bin_values({"number": None, "street": None})) == 0.5
    assert probability(model, bin_values({"number": None, "street": 1.0})) == pytest.approx(
        1 / (1 + __import__("math").exp(-2))
    )


def test_number_and_address_scores_preserve_branch_differences_and_aligned_unit_letters():
    assert address_scores(
        place("osm:1", street="31451B Cherry Hill Rd"),
        place("google:2", street="31451 Cherry Hill Road Unit B"),
    ) == (1, 1, 1)
    street, number, full = address_scores(
        place("osm:1", street="31434 Cherry Hill Rd"), place("google:2", street="31314 Cherry Hill Road")
    )
    assert street == 1 and 0 < number < 1 and number < full < 1
    assert (
        address_scores(place("osm:1", street="123 Main St #A"), place("google:2", street="123 Main St #B"))[0]
        < 1
    )


def test_phone_uniqueness_and_webpages_are_per_source():
    a = place("osm:1", phones=["3131119999"], pages=["example.org/one"])
    b = place("google:2", phones=["3131119999"], pages=["example.org/two"])
    c = place("google:3", phones=["3131119999"])
    ph = contact_counts([a, b, c], "phones")
    web = contact_counts([a, b, c], "pages")
    pair = measures(a, b, ph, web)
    assert pair["phone"] == "shared" and pair["website"] == "domain"
    assert measures(b, a, ph, web) == pair
    assert measures(a, b, contact_counts([a, b], "phones"), web)["phone"] == "unique"


def test_name_rarity_changes_branch_evidence_with_identical_spelling_and_location():
    def pair(name):
        return bin_values(measures(place("osm:1", name=name), place("google:2", name=name), {}, {}))

    rare, common = pair("Rawan’s Pizza"), pair("Pizza House")
    assert rare["name_agreement"] == common["name_agreement"]
    model = dict(intercept=0, weights={"name_rarity": 1}, exact_name_rarity_center=-2)
    assert probability(model, rare) > probability(model, common)
    assert signal_evidence(model, "name_rarity", {}) == 0
    partial = measures(place("osm:1", name="Germania Hall"), place("google:2", name="Germania Club"), {}, {})
    assert partial["rarity_word"] == "germania" and "name_rarity" not in bin_values(partial)


def test_chain_roster_does_not_use_substrings_and_includes_local_repeated_branches(tmp_path):
    (tmp_path / "roster.csv").write_text("Chain\nBig Boy\nA&W Restaurants\n")
    names = ["Big Boy Lincoln Park", "Big Boysenberry Cafe", "A & W Drive In", "Independent Cafe"]
    rows = [place("google:" + str(i), name=n) for i, n in enumerate(names)]
    rows += [
        place("osm:" + str(i), name="Regional Example", street=f"{100 + i} Main St", lat=42.2 + 0.1 * i)
        for i in range(3)
    ]
    mark_chains(rows, tmp_path)
    assert [bool(r.chain) for r in rows] == [True, False, True, False, True, True, True]


def test_bellacinos_and_dennys_catalog_names(tmp_path):
    (tmp_path / "roster.csv").write_text("Chain\nBellacino's Pizza & Grinders\nDenny's\n")
    names = ["Bellacino's", "Bellacino's Pizza & Grinders", "Denny's", "Denny’s Gin Mill", "Denny's Gin Mill Bar"]
    rows = [place(f"google:{i}", name=name) for i, name in enumerate(names)]
    mark_chains(rows, tmp_path)
    assert [r.chain for r in rows] == ["Bellacino's Pizza & Grinders"] * 2 + ["Denny's", "", ""]


def test_candidate_generation_finds_remote_phone_and_keeps_nearby_unrelated_food_controls():
    a = place("osm:1", phones=["3131111111"])
    b = place("google:2", name="Other", street="30 Earth Avenue", lat=42.5, phones=["3131111111"])
    c = place("overture:3", name="Other local diner", street="9 Oak Road", lat=42.201)
    d = place("osm:4", name="An unrelated bank", street="12 Oak Road", lat=42.201, food=False)
    assert set(candidate_pairs([a, b, c, d])) == {(0, 1), (0, 2)}


def test_labels_require_a_third_source_and_prefer_google():
    rs = [place("osm:1"), place("overture:2"), place("google:3"), place("foursquare:4")]
    links = {(0, "overture"): 1, (1, "osm"): 0}
    args = ([0] * 4, set(), Counter(), Counter(), {})
    assert witness_label(0, 1, rs, links, *args) is None
    links.update({(0, "google"): 2, (1, "google"): 2, (0, "foursquare"): 3, (1, "foursquare"): 3})
    assert witness_label(0, 1, rs, links, *args) == (1, "google", 2, 2)


def test_undecided_reviews_widen_empirical_bounds():
    rows = [
        {"bins": {"phone": "unique"}, "weight": 1, "judgment": v} for v in ["same", "different", "unknown"]
    ]
    stats = marginal_table(rows)["phone"]["unique"]
    assert stats["fraction_of_decided"] == 0.5
    assert stats["unknown_sensitivity"] == [1 / 3, 2 / 3]
