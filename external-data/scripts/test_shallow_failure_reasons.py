"""Saved and in-flight diagnoses, without opening provider pages or reading worker logs."""
import json
from pathlib import Path

import pytest

import grubhub_control_evidence as controls
import shallow_dashboard as view
from shallow_failure_reasons import describe, hold_reason
from test_shallow_campaign import listing, workers, write_plan
from test_shallow_dashboard import snapshot


@pytest.mark.parametrize("reason,label", [
    ("dialog_or_challenge_frame", "dialog or security frame (type not recorded)"),
    ("dialog_visible", "dialog visible"),
    ("challenge_frame", "security frame visible"),
    ("dialog_and_challenge_frame", "dialog and security frame visible"),
])
def test_skipped_scroll_refresh_describes_only_observed_blockers(reason, label):
    reload = {"outcome": "skipped", "skip_reason": reason}
    metrics = {"scroll_reload": reload}
    result = describe("menu_scroll_stalled", "incomplete", metrics)
    detail = result["detail"]
    review = reason in ("dialog_visible", "dialog_and_challenge_frame")
    assert result["reason"] == ("Dialog needs review" if review else "Menu stopped moving while scrolling")
    original = "Menu stopped moving while scrolling · " if review else ""
    assert detail == original + "Refresh skipped · " + label
    assert result["code"] == "menu_scroll_stalled"
    reload["screenshot"] = "failed"
    assert describe("menu_scroll_stalled", "incomplete", metrics)["detail"] == detail + " · Screenshot failed"


def test_all_control_failures_are_named_and_availability_is_distinct():
    for code in controls.REASONS:
        assert describe(code, "failed")["code"] == code
    assert len({describe(code, "failed")["reason"] for code in (
        "pickup_closed_now", "delivery_only", "pickup_selection_unverified", "pickup_control_disabled",
        "empty_pickup_page", "menu_unavailable", "pickup_request_without_controls",
    )}) == 7
    assert hold_reason("unresolved") == describe("challenge_timeout", "failed")["reason"]
    assert hold_reason("access_denied") != hold_reason("rate_limited")


def test_delivery_only_card_count_does_not_imply_menu_capture():
    result = describe("delivery_only", "ordering_unavailable",
                      controls={"state": {"delivery_only": True, "menu_cards": 8}})
    assert result["detail"] == "8 visible items · No menu saved on this visit"


def test_closed_channels_use_known_description_only():
    def detail(banner):
        return describe("ordering_unavailable", "ordering_unavailable",
                        {"ordering_availability": {"banner": banner}})["detail"]

    assert detail("Pickup and delivery marked closed") == "Pickup and delivery marked closed"
    assert not detail("Pickup and delivery marked closed for 123 Private St")


def test_grubhub_address_prompt_explains_mode_failure():
    controls = {"state": {"delivery_address_prompt": True}}
    result = describe("pickup_mode_mismatch", "failed", controls=controls)
    assert "Switch to pickup" in result["detail"]
    assert "Switch to pickup" in describe("pickup_switch_unconfirmed", "failed", controls=controls)["detail"]
    prices = describe("pickup_mode_mismatch", "failed", controls={"state": {"delivery_price_match": True}})
    assert "matched delivery" in prices["detail"]
    assert not describe("pickup_mode_mismatch", "failed")["detail"]


@pytest.mark.parametrize("original", ["ValueError", "CalledProcessError"])
def test_reviewed_branch_evidence_wins_over_original_failure(original):
    # The original Subway visit also had an HTTP 502. The branch check is primary.
    info = describe("grubhub_branch_mismatch", "failed", dict(failure_kind=original), 1,
                    dict(secondary="browser_scroll_bad_gateway", state={"restaurant_id": "999"}))
    assert "branch" in info["reason"]
    assert "502" in info["detail"] and "scrolling" in info["detail"]
    assert "999" not in str(info) and original not in str(info)
    assert describe(original, "failed", dict(failure_kind="grubhub_branch_mismatch"))["code"] == info["code"]
    assert describe(original, "failed")["code"] == original


def test_grubhub_branch_recovery_names_attempted_method_only():
    def reason(method):
        return describe("grubhub_branch_mismatch", "failed", controls={"state": {"branch_recovery": method}})
    assert "different branch" in reason(None)["reason"]
    assert "Switch location" in reason("switch_location")["detail"]
    assert "nearby public address" in reason("public_address")["detail"]
    assert reason("private text")["detail"] == ""


@pytest.mark.parametrize("outcome,expected", [
    ("no_switch", "No “Switch location” button"), ("target_absent", "Requested store missing")])
def test_branch_after_public_pin_explains_unresolved_redirect(outcome, expected):
    state = controls.diagnostics(dict(branch_recovery="public_address", public_pin_applied=True,
                                      post_pin_picker=outcome, pickup_reset_attempted=True))
    result = describe("grubhub_branch_mismatch", "failed", controls={"state": state})
    assert "restore pickup" in result["detail"] and expected in result["detail"]
    assert "Set a nearby public address" in result["detail"] and "Tried a nearby" not in result["detail"]


def test_fresh_branch_retry_is_visible_only_for_verified_boolean():
    for value in (True, False, "private text"):
        state = controls.diagnostics(dict(fresh_branch_attempted=value))
        label = describe("grubhub_branch_mismatch", "failed", controls={"state": state})["detail"]
        assert ("fresh session on the same proxy" in label) == (value is True)


def test_provisional_and_reviewed_controls_use_the_same_bounded_fields():
    proof = dict(state=dict(elapsed_s=90.02, menu_cards=28, control_reload="empty_delivery_page",
                            restaurant_id="12345"), raw_path="/private/worker.log")
    live = describe("menu_without_order_controls", "failed", dict(grubhub_controls=proof))
    saved = describe("menu_without_order_controls", "failed", dict(failure_kind="order_controls_timeout"),
                     controls=proof)
    assert live == saved
    assert "90s" in live["detail"] and "28 visible items" in live["detail"] and "refresh" in live["detail"]
    assert "12345" not in str(live) and "private" not in str(live)


def test_inventory_evidence_and_unknown_counts():
    assert describe("inventory_incomplete", "failed") == describe("incomplete_inventory", "incomplete")
    assert describe("incomplete_inventory", "incomplete", dict(placements=0))["code"] == "empty_inventory"
    for stage, expected in [("badges", "item badges"), ("private-value", "the menu")]:
        data = dict(placements=0, mosaic_failure=dict(cards=114, stage=stage))
        assert describe("incomplete_inventory", "incomplete", data)["detail"] == (
            "DoorDash displayed 114 menu cards · Couldn’t verify " + expected)
    assert "1,072" in describe("incomplete_inventory", "incomplete", dict(placements=1072))["detail"]
    assert "2 price conflicts" in describe("conflicting_pickup_prices", "incomplete",
                                          dict(conflicting_prices=2))["detail"]
    review = dict(reported_total=100, ordinary_rows=94)
    assert "94 regular rows of 100" in describe("toast_partial_catalog", "incomplete",
                                               dict(count_review=review))["detail"]
    retail = dict(retail_placements=400, placements=710, aisles=["private"])
    assert "400 of 710" in describe("oversized_retail_inventory", "incomplete",
                                   dict(retail_inventory=retail))["detail"]


def test_untrusted_diagnostics_never_become_dashboard_content():
    for value in ("private_token_123", "ValueError: https://secret@private", {"key": "private"}, None):
        metrics = dict(failure_stage=value, failure_kind=value, placements=value, duration_seconds=value,
                       grubhub_controls=dict(state=dict(elapsed_s=value, menu_cards=value, control_reload=value)))
        unknown = describe(value, "failed", metrics, 17)
        known = describe("order_controls_timeout", "failed", metrics, 1)
        assert unknown["detail"] == "Worker exit 17" and not known["detail"]
        text = json.dumps([unknown, known, hold_reason(value)])
        assert "private" not in text and "Check log" not in text


def test_exception_has_same_description_before_and_after_import(workers, capsys):
    w = workers
    write_plan(w.plan, [listing(1), listing(2)])
    w.outcomes["doordash", "dr-1"] = "CalledProcessError"
    live = []

    def inspect(root, state):
        if len(w.calls) == 1:
            path = Path(next(iter(state["jobs"].values()))["done_file"])
            receipt = json.loads(path.read_text())
            receipt["metrics"].update(failure_stage="capture", duration_seconds=12, raw_path="/private/worker.log")
            path.write_text(json.dumps(receipt))
        else:
            live.append(snapshot(w)["issues"][0])

    w.after = inspect
    assert w.run() == 0
    data = snapshot(w)
    saved, = data["issues"]
    assert live == [dict(saved, source="batch")]
    assert saved["source"] == "campaign" and saved["reason"] == "Menu capture failed"
    assert "Provider scraper exited" in saved["detail"] and "12s" in saved["detail"]
    view.report(data)
    assert saved["reason"] in capsys.readouterr().out
    assert "/private" not in json.dumps(data) and "/private" not in view.page(data)
