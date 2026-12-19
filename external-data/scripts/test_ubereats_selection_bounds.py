"""Capture source-visible invalid selection bounds without guessing a correction."""
import pytest

import ubereats_capture as capture
import ubereats_harvest_state as state
from menu_options_storage import compact_ubereats_menu, expand_ubereats_menu


def fixture(minimum=1, maximum=0):
    return {"subsectionUuid": "sauces", "price": 0, "customizationsList": [{
        "uuid": "sides", "title": "Sauces on Side", "minPermitted": minimum,
        "maxPermitted": maximum, "options": [
            {"uuid": "ranch", "title": "Ranch", "price": 125,
             "defaultQuantity": 0, "childCustomizationList": []},
        ],
    }]}


def test_preserve_contradictory_required_group_and_review_evidence():
    data = fixture()
    groups = capture.normalize_options(data, "USD")
    fields = state.metadata({"response": {"body": {"data": data}}}, groups, {"path": "receipt"})
    assert fields["review_flags"] == ["inconsistent_modifier_selection_bounds"]
    assert fields["option_tree_complete"] and fields["options_capture_status"] == "captured"
    group, = fields["options"]
    assert group["selection_bounds_valid"] is False
    assert group["required"] and group["min_select"] == group["minPermitted"] == 1
    assert group["max_select"] == group["maxPermitted"] == 0
    assert group["options"][0]["price_cents"] == 125
    menu = {"menu": {"sections": [{"items": [fields]}]}}
    assert expand_ubereats_menu(compact_ubereats_menu(menu)) == menu


@pytest.mark.parametrize("minimum,maximum", [(0, 0), (0, 1), (1, 1)])
def test_regular_groups_are_unchanged(minimum, maximum):
    data = fixture(minimum, maximum)
    groups = capture.normalize_options(data, "USD")
    assert "selection_bounds_valid" not in groups[0]
    assert "review_flags" not in state.metadata({"response": {"body": {"data": data}}}, groups, {})


@pytest.mark.parametrize("minimum,maximum", [(2, 1), (2, 0), (1, -1), (1, None), (1, False)])
def test_other_malformed_bounds_remain_errors(minimum, maximum):
    with pytest.raises(RuntimeError, match="selection bounds"):
        capture.normalize_options(fixture(minimum, maximum), "USD")


def test_zero_maximum_cannot_hide_missing_choices():
    data = fixture()
    data["customizationsList"][0]["options"] = []
    with pytest.raises(RuntimeError, match="no options"):
        capture.normalize_options(data, "USD")
