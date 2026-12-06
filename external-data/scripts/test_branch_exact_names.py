import pytest

from branch_exact_names import (
    CatalogNames,
    distance_band,
    estimate,
    fit_cells,
    fit_distance_bands,
    name_folds,
)
from branch_probability_data import Listing


def place(key, name):
    return Listing(key, key.split(":")[0], name, "", "Riverview", 42.1, -83.1, frozenset(), frozenset())


def row(name, band, label=None, source="osm/overture", venues=(), group="unique_word", review=None):
    return dict(
        name_key=name,
        group=group,
        band=band,
        source_pair=source,
        label=label,
        venues=venues,
        review_group=review,
        reserved_example=False,
    )


def test_unique_word_counts_use_full_sources_and_are_symmetric():
    a, b = place("osm:1", "Rawan's Pizza"), place("overture:2", "Rawan’s Pizza")
    index = CatalogNames([a, b, place("google:3", "Rawan's Coffee")])
    result = index.compare(a, b)
    assert result == index.compare(b, a)
    assert (result["group"], result["shared_word"], result["word_counts"]) == (
        "unique_word",
        "rawans",
        [1, 1],
    )
    index = CatalogNames([a, b, place("osm:4", "Rawan's Subs")])
    assert index.compare(a, b)["group"] == "unique_name"
    index = CatalogNames([a, b, place("osm:5", "Rawan's Pizza")])
    assert index.compare(a, b)["group"] == "repeated_name"
    assert index.compare(a, place("overture:6", "Rawan's Grill"))["group"] is None


def test_city_and_descriptors_cannot_make_a_name_distinctive():
    a, b = place("osm:1", "Riverview Pizza"), place("overture:2", "Riverview Pizza")
    assert CatalogNames([a, b]).compare(a, b)["group"] == "unique_name"


def test_all_distances_enter_name_only_even_when_unlabeled():
    rows = [row("a", 0, 1), row("b", 0, 1), row("c", 3, 0), row("d", 3, None)]
    table = fit_cells(rows, rows[:3])["osm/overture", "unique_word"]
    close, *_, far = table["name_and_pin"]
    assert far < table["name_only"] < close
    assert table["name_only"] == pytest.approx((close + far) / 2)
    assert table["population_by_distance"] == [2, 0, 0, 2]
    assert table["support_source"][1:3] == ["no eligible pairs", "no eligible pairs"]
    assert distance_band(5) == 0 and distance_band(5.01) == 1


def test_other_catalogs_supply_one_vote_per_name_only_when_needed():
    rows = [
        row("a", 0, 1),
        row("b", 3, None),
        row("c", 3, 0, "google/osm"),
        row("c", 3, 0, "google/overture"),
    ]
    t = fit_cells(rows, [r for r in rows if r["label"] is not None])["osm/overture", "unique_word"]
    assert t["training_counts"][3] == [0, 1]
    assert "other source pairs" in t["support_source"][3]
    rates, support = fit_distance_bands([(1, 0), (2, 0), (0, 0), (0, 2)])
    assert support == [[0, 1], [0, 1], [], [3]]
    assert rates == pytest.approx([0.875, 0.875, (0.875 + 1 / 6) / 2, 1 / 6])


def test_reserving_a_name_holds_out_its_alias_and_all_catalog_pairs():
    rows = [
        row("a", 0, 1, venues=(1, 2), review="close_holdout"),
        row("alias", 1, 1, venues=(2, 3)),
        row("alias", 1, 1, venues=(4, 5)),
        row("b", 2, 0, venues=(6, 7)),
    ]
    folds, reserved = name_folds(rows)
    assert reserved == {"a", "alias"}
    assert folds["a"] == folds["alias"]


def test_name_and_pin_estimates_survive_missing_contacts_and_keep_different_addresses():
    cell = dict(
        name_only=0.9,
        name_and_pin=[0.99, 0.9, 0.6, 0.05],
        training_counts=[[10, 0]] * 4,
        pooled_bands=[[0], [1], [2], [3]],
        support_source=["example"] * 4,
    )
    fit = dict(
        cells={"osm/overture|unique_word": cell}, additional_weights=[1, 1, -2, -2, 1, 0, -1, 1, 0, 0, -1]
    )
    model = dict(production=fit)
    inventory = dict(group="unique_word", sources=["osm", "overture"])
    vals = dict(pin=4, street=None, number=None, phone=None, website=None)
    p = estimate(model, "rawans", inventory, vals)
    assert p["name_only"] == 0.9 and p["probability"] == pytest.approx(0.99)
    far = estimate(model, "rawans", inventory, dict(vals, pin=1000, number=0.3))
    assert far["name_only"] == p["name_only"] and far["probability"] < far["name_and_pin"] == 0.05
