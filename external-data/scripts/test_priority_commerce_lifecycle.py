from datetime import datetime, timedelta, timezone

import pytest

from menu_capture_storage import atomic_json
from priority_commerce_contract import PriorityCommerceError
from priority_commerce_data import parse_catalog, parse_detail
from priority_commerce_lifecycle import detail_record, reusable, select
from test_priority_commerce_data import TARGET, fixture


def packet(path, body, url, stamp):
    return {"status": 200, "content_type": "application/json",
            "started_at": stamp, "finished_at": stamp, "url": url,
            "body_reference": atomic_json(path, body)}


def example(tmp_path):
    source = fixture("hummus-detail")
    catalog_body = fixture("browse-menu")
    catalog = parse_catalog(catalog_body)
    category, item = source["route"].split("/")[-3::2]
    key = f"{category}/{item}"
    context = {"mode": "pickup", "kind": "asap", "date": "11/18/26", "time": "12:50"}
    instant = datetime.now(timezone.utc)
    stamp = (instant - timedelta(seconds=2)).isoformat()
    url = (f"https://api.e-tab.com/api/v1/wo/venue/{TARGET.venue_id}/menu?orderType=carryout"
           "&menuOption=All&campaignId=&categoryId=0&searchItemId=0&date=11/18/26&time=12:50")
    proof = {"url": TARGET.url, "accepted_label": "Carryout - Today @ 12:50pm", "observed_at": stamp,
             "details_modal": False}
    receipt = {"source_url": TARGET.url, "context": context, "key": key, "egress": {"verified": True},
               "catalog": packet(tmp_path / "menu.json", catalog_body, url, stamp),
               "source": packet(tmp_path / "detail.json", source["body"], source["route"], stamp),
               "before": proof, "after": proof, "max_age_hours": 24,
               "value": parse_detail(source["body"], source["route"], TARGET, catalog["items"][key])}
    return context, catalog, receipt, instant


def test_receipt_is_replayed_from_original_hash_time_and_context(tmp_path):
    context, catalog, receipt, instant = example(tmp_path)
    assert detail_record(receipt, TARGET, catalog, context) == receipt
    with pytest.raises(PriorityCommerceError, match="expired_detail_receipt"):
        detail_record(receipt, TARGET, catalog, context, clock=instant + timedelta(days=2))
    changed = {**context, "time": "12:55"}
    assert reusable({"entries": {receipt["key"]: receipt}}, TARGET, catalog, changed)[1] == {
        receipt["key"]: "receipt_context_mismatch",
    }
    (tmp_path / "detail.json").write_text("{}")
    assert reusable({"entries": {receipt["key"]: receipt}}, TARGET, catalog, context)[1] == {
        receipt["key"]: "invalid_receipt",
    }


def test_unbracketed_native_state_is_rejected(tmp_path):
    context, catalog, receipt, _ = example(tmp_path)
    receipt["after"] = {**receipt["after"], "accepted_label": "Delivery - Today @ 12:50pm"}
    with pytest.raises(PriorityCommerceError, match="native_pickup_context_changed"):
        detail_record(receipt, TARGET, catalog, context)


def test_queue_resumes_and_preserves_disappeared_deferral():
    work = {"selection": {"selected_keys": ["a", "b", "c"], "deferred_keys": []}}
    result = select(work, ["a", "c", "d"], {"a"}, lambda: pytest.fail("committed selection changed"))
    assert result["resumed"]
    assert result["deferred_keys"] == ["b"]
    assert result["pending_keys"] == ["c"]


def test_latest_failure_retains_progress_but_masks_published_acceptance(tmp_path):
    from menu_detail_queue import capture_progress
    from orchestrate_priority_commerce_harvests import Target, metrics
    from scrape_priority_commerce_menu import paths

    context, catalog, receipt, _ = example(tmp_path)
    key, old = receipt["key"], receipt["catalog"]
    proof = receipt["before"]
    source = fixture("closed-venue")
    # Source reproduces Angelina's overnight false flag with a valid native slot.
    source["data"]["hours"] = [{"isToday": True, "workingTimeSlots": ["11/18/2026 12:50 PM"]}]
    venue = packet(tmp_path / "venue.json", source,
                   "https://api.e-tab.com/api/v1/wo/venue/pitatogo/pitatogo/currentInfo", old["started_at"])
    target = Target("Pita To Go", "Lincoln Park", TARGET.url)
    output = tmp_path / "publication.json"
    value = {"provider": "priority-commerce", "source_url": TARGET.url, "runtime_verified": True,
             "egress": {"verified": True}, "context": context, "venue": venue, "catalog": old, "final_catalog": old,
             "before": proof, "after": proof, "details": {key: receipt}, "menu_complete": False,
             "batch": capture_progress([key], [key]), "run_id": "success", "new_successful": 1}
    publication = atomic_json(output, value)
    work, attempt = paths(output)
    atomic_json(work, {"catalog": old, "context": context, "entries": {key: receipt}})
    atomic_json(attempt, {"source_url": TARGET.url, "run_id": "success", "status": "partial",
                          "publication": publication})
    assert metrics(output, target)["accepted"]
    atomic_json(attempt, {"source_url": TARGET.url, "run_id": "failed", "status": "interrupted",
                          "diagnostic": {"kind": "interrupted"}})
    latest = metrics(output, target, run_id="failed")
    assert latest["successful"] == 1 and latest["state"] == "interrupted"
    assert not latest["accepted"] and not latest["menu_complete"]
    assert latest["failure_effect"] == "neutral"


def test_saved_target_alias_and_dispatch_flags(tmp_path):
    import json

    from orchestrate_menu_harvests import parser
    from orchestrate_priority_commerce_harvests import batch_path, discover

    path = tmp_path / "targets.jsonl"
    path.write_text(json.dumps({"name": "Pita To Go", "city": "Lincoln Park",
                               "pos_url": TARGET.url + "?campaignId=#menu"}) + "\n")
    target, = discover([path])
    assert target.ordering_url == TARGET.url
    assert batch_path(tmp_path, target).parent.name == "pickup"
    assert "priority-commerce" not in parser().parse_args([]).providers
    args = parser().parse_args(["--providers", "priority-commerce",
                                "--priority-commerce-output-dir", str(tmp_path)])
    assert args.providers == ["priority-commerce"]
    assert args.priority_commerce_output_dir == tmp_path


def test_wrong_source_scope_and_transport_have_distinct_failure_domains():
    import requests

    from camoufox_rest_client import ProxyVerificationError
    from orchestrate_priority_commerce_harvests import effect
    from scrape_priority_commerce_menu import classify

    invalid = classify(PriorityCommerceError("detail_route_mismatch"), "detail_get")
    capacity = requests.Response()
    capacity.status_code = 429
    busy = classify(requests.HTTPError(response=capacity), "browser_open")
    proxy = classify(ProxyVerificationError("route unverified"), "browser_open")
    assert effect(invalid["kind"]) == "target" and not invalid["retryable"]
    assert effect(busy["kind"]) == "neutral" and not busy["retryable"]
    assert effect(proxy["kind"]) == "profile" and not proxy["retryable"]
