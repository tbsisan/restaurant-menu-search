"""Name-only comparisons from the local catalogs."""

import pytest

from restaurant_name_matching import compare_names, name_words


@pytest.mark.parametrize(("split", "joined", "compound"), [
    ("The Lobster Pit Stop", "The Lobster Pitstop", "pitstop"),
    ("Wish Bone Broasted Chicken", "Wishbone Broasted Chicken", "wishbone"),
    ("S&J's Cup Cakery", "S&j’s Cupcakery", "cupcakery"),
    ("K L Coney Island", "KL Coney Island", "kl"),
    ("Jee's Top 5 Thai Food", "Jee's Top5 Thai Food", "top5"),
    ("The Hut", "Thehut", "thehut"),
])
def test_one_real_word_boundary_scores_as_exact_in_both_orders(split, joined, compound):
    result = compare_names(split, joined)
    assert result == compare_names(joined, split)
    assert result.exact and result.matches and result.agreement == 1
    assert result.compound == compound
    assert result.score == compare_names(joined, joined).score


def test_name_score_distinguishes_rare_and_common_exact_agreements():
    rawans = compare_names("Rawan’s Pizza", "Rawan's Pizza")
    common = compare_names("Pizza House", "Pizza House")
    assert rawans.agreement == common.agreement == 1
    assert (rawans.rarity_word, common.rarity_word) == ("rawans", "house")
    assert 0 < common.score < rawans.score < 1
    assert rawans.score == compare_names("Bierhaven", "Bierhaven").score  # singleton and unseen


def test_rarity_requires_a_shared_word_and_excludes_the_city():
    result = compare_names("George’s Family Dining", "Leon's Family Dining")
    assert result.rarity_word == "dining"
    assert compare_names("Rawan's Pizza", "Pizza", "Rawan's").rarity_word == "pizza"
    assert compare_names("Rawan's Pizza", "Rawan’s Pizza", "Rawan's").rarity_word == "pizza"
    assert compare_names("Rawan's", "Bierhaven").score == 0


@pytest.mark.parametrize(("left", "right"), [
    ("Cup and Cakery", "Cupcakery"), ("Tea Red", "Tear Ed"),
    ("Wish Chicken Bone", "Wishbone Chicken"), ("A B C", "ABC"),
    ("Pit Stop 12", "Pitstop 21"),
])
def test_boundary_equivalence_requires_one_adjacent_pair_and_unchanged_other_terms(left, right):
    assert not compare_names(left, right).exact


@pytest.mark.parametrize(('spelling', 'tokens'), [
    ("B.C.'s Pizza", ('bcs', 'pizza')), ("B. C.’s Pizza", ('bcs', 'pizza')),
    ('T.G.I.F', ('tgif',)), ('T. G. I. F.', ('tgif',)),
    ('T.G.I.Fridays', ('tgi', 'fridays')), ('St.John Grill', ('st', 'john', 'grill')),
    ('3.14 Pizza', ('3', '14', 'pizza')), ('A B C', ('a', 'b', 'c')),
])
def test_only_dotted_initials_join_into_a_word(spelling, tokens):
    assert name_words(spelling) == tokens


def test_genuine_compound_once_with_competing_leading_names():
    result = compare_names("Joe’s Pit Stop", "Pete’s Pitstop")
    assert result.compound == "pitstop" and result.matches
    assert result.score == pytest.approx(compare_names("Joe’s Pitstop", "Pete’s Pitstop").score)
    assert not compare_names("George's Family Dining", "Leon's Family Dining").matches


def test_shared_rare_anchor_can_survive_changed_qualifiers_or_a_single_added_prefix():
    germania = compare_names("Germania Hall", "Germania Club Downriver", "Brownstown Township")
    assert germania.anchor == "germania" and germania.matches
    assert compare_names("Shish Palace", "K & M Shish Palace").matches
    assert compare_names("Wheat and Rye", "Southgate Wheat & Rye", "Southgate").matches


def test_one_edit_is_supporting_evidence_for_a_distinctive_word_only():
    left, right = "Rocky's Roadhoise", "Rocky's Roadhouse"
    result = compare_names(left, right)
    reverse = compare_names(right, left)
    assert result.matches and not result.exact and result.typo == ("roadhoise", "roadhouse")
    assert (reverse.score, reverse.typo) == (result.score, result.typo[::-1])
    assert compare_names("Mangoneadas Del Barrio", "Mangonadas Del Barrio").typo == ("mangoneadas", "mangonadas")
    assert not compare_names("Roadhoise", "Roadhouse").matches
    assert not compare_names("Rocky's Dininy", "Rocky's Dining").typo
    assert not compare_names("Rocky's Roahdoise", "Rocky's Roadhouse").typo
    assert compare_names("And", "The").score == 0


def test_digit_word_matches_the_same_numeral_even_with_extra_brand_words():
    name = "Three Nicks Tap Room"
    for left, right in [(name, "3 Nicks Tap Room"), ("3 Nicks Tap Room", name)]:
        match = compare_names(left, right)
        assert match.exact and match.agreement == 1 and match.matches
    assert compare_names("3 Nicks", name).matches
    other_number = compare_names("Four Nicks Tap Room", "3 Nicks Tap Room")
    assert other_number.matches and not other_number.exact and other_number.score < 1


def test_nonlinear_spelling_credit_depends_on_the_distinctive_word():
    result = compare_names("Cargo Coffee", "Qargo Coffee", "Dearborn")
    assert result.typo == ("cargo", "qargo") and result.matches and not result.exact
    assert compare_names("Qargo Coffee", "Cargo Coffee", "Dearborn").score == result.score
    assert not compare_names("Mary's Pizza", "Gary's Pizza").matches
    assert not compare_names("George's Family Dining", "Leon's Family Dining").matches
    assert not compare_names("Cargo", "Qargo").matches
