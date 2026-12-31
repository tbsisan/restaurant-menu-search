import csv
import json
import random

import pytest

import plan_shallow_campaign as campaign
from plan_shallow_pilot import read_rows
from shallow_catalog import listing_key

EMPTY = set(), set()
INDEXES = dict(cohort_idx={}, cohort_dd_idx={}, supp_idx={}, maps_idx={}, pds_idx={}, ev_idx={})


def target(cid, pr="doordash", chain=None, *, city="Taylor", sid=None, key=None):
    url = f"https://www.{pr}.com/store/test-{cid}/?pickup=true"
    return dict(canonical_id=cid, provider=pr, chain=chain, name="Restaurant", city=city, street="123 Main",
                store_id=sid, url=url, latitude=42, longitude=-83, review_flags=[], discovered_via="registry",
                listing_key=key or pr + ":" + cid)


def venue(t, **kw):
    return dict(canonical_id=t["canonical_id"], canonical_name=t["name"], city=t["city"],
                street_address=t["street"], latitude=42, longitude=-83, provider_discovery=[],
                ordering_channels={t["provider"]: dict(store_url=t["url"], store_id=t["store_id"])}, **kw)


def visit(t, status="complete"):
    return dict(canonical_id=t["canonical_id"], listing_key=t["listing_key"], provider=t["provider"], status=status)


def test_two_per_brand_interleaved_and_remaining_branches_before_depth():
    t = [target(str(i), pr, "chain" if i < 6 else None, city="Taylor" if i != 5 else "Trenton")
         for i in range(12) for pr in ("doordash", "grubhub", "clover")]
    waves, skipped, _ = campaign.plan(t, [])
    assert not skipped
    assert list(waves) == ["breadth", "branches", "depth-1", "depth-2"]
    assert [len(group) for group in waves.values()] == [8, 4, 12, 12]
    assert {r["provider"] for r in waves["breadth"] + waves["branches"]} == {"clover"}
    assert {r["canonical_id"] for r in waves["breadth"] if r["chain"]} == {"0", "5"}
    assert all(any(r["chain"] for r in waves["breadth"][start:start+4]) for start in [0, 4])
    assert len({r["listing_key"] for group in waves.values() for r in group}) == len(t)
    random.Random(42).shuffle(t)
    assert waves == campaign.plan(t, [])[0]


def test_reuse_defer_depth_try_another_provider_and_respect_chain_quota():
    t = [target(str(i), pr, "chain") for i in range(6) for pr in ("doordash", "grubhub")]
    history = [visit(t[0], "failed"), visit(t[10], "partial")]
    waves, skipped, _ = campaign.plan(t, history)
    assert waves["breadth"] == [t[1]]
    assert len(waves["branches"]) == 4
    assert t[11] in waves["depth-1"]
    assert len(skipped) == 2
    for kind in ("catalog_only", "complete"):
        assert campaign.plan(t, [visit(t[0], kind), visit(t[10])])[0]["breadth"] == []


def test_unavoidable_load_is_reserved_before_flexible_providers():
    # A flexible branch sorts first by ID. Count mandatory DD work before placing it.
    t = [target("0", pr) for pr in campaign.BIG] + [target(str(i)) for i in range(1, 6)]
    waves, _, _ = campaign.plan(t, [])
    assert t[1] in waves["breadth"]
    assert t[0] in waves["depth-1"]
    assert t[2] in waves["depth-2"]


def test_shared_listing_owner_and_never_cross_credit(tmp_path):
    t1, t2 = target("1", key="same"), target("2", sid="42", key="same")
    dest = tmp_path / "plan"
    summary = campaign.write_plan(dest, [t1, t2], [], [])
    only, = read_rows(dest / "breadth.jsonl")
    assert only["canonical_id"] == "2"
    assert "shared_listing_owner" in only["review_flags"]
    assert summary["unresolved"] == ["1"]
    with (dest / "excluded.csv").open(encoding="utf-8-sig") as f:
        assert next(csv.DictReader(f))["owner"] == "2"
    with pytest.raises(FileExistsError):
        campaign.write_plan(dest, [t1, t2], [], [])
    # Previously visited listing stays with its actual source even across registry changes.
    empty, skips, covered = campaign.plan([t2], [visit(t1)])
    assert not any(empty.values()) and covered == {"1"}
    assert skips["2", "doordash"] == ("shared_listing", "1")


def test_broad_resolution_holds_out_both_ids_and_aliases_and_allows_incomplete_addresses():
    one, two, three = [target(str(i), sid=str(i), city="") for i in range(1, 4)]
    rows = [venue(t, operating_status="closure_conflict") for t in (one, two, three)]
    x, review = campaign.resolve(rows, INDEXES, ({"1"}, {listing_key("doordash", two["url"])}))
    assert [t["canonical_id"] for t in x] == ["3"]
    assert [t["reason"] for t in review] == ["blind_test_listing"]


def test_reviewed_link_requires_exact_id_and_preserves_inactive_warning():
    raw = "https://www.doordash.com/en/store/sub-central-grill-dearborn-35372657/84720775/"
    row = venue(dict(target("dr-9e735c2022f5"), url=None), provider_review_candidates=[
        dict(channel="doordash", reasons=["unverified_search_result"], url=raw)])
    candidates, review = campaign.resolve([row], INDEXES, EMPTY)
    assert not review
    t, = candidates
    assert t["store_id"] == "35372657" and t["url"].endswith("?pickup=true")
    assert "reported_inactive" in t["review_flags"]
    row["provider_review_candidates"][0]["url"] = raw.replace("35372657", "991122")
    assert not campaign.resolve([row], INDEXES, EMPTY)[0]


def test_toast_use_registered_location_and_hold_reservation_link():
    row = venue(dict(target("10", "toast", sid="guid"), url="https://toast.app/r/southgate-123-main"))
    t = campaign.make_target(row, "toast", dict(url="https://order.toasttab.com/online/wrong",
                                                store_id="guid", url_provenance="enrichment"))
    assert t["url"] == "https://toast.app/r/southgate-123-main/order"
    assert t["review_flags"] == ["toast_enrichment_conflict"]
    row["ordering_channels"]["toast"]["store_url"] = "https://toast.app/r/resy/12345"
    blocked, review = campaign.resolve([row], INDEXES, EMPTY)
    assert not blocked
    assert review[0]["reason"] == "unsupported_toast_app_path"


def test_hashes_and_location_accounting(tmp_path):
    t = [target(str(i)) for i in range(4)]
    history = [visit(t[0]), visit(t[1], "failed")]
    review = [dict(canonical_id="4", name="Other", city="Detroit", provider="toast", reason="blind_test_listing",
                   url=None, flags=[], rejected_target=True)]
    dest = tmp_path / "queue"
    result = campaign.write_plan(dest, t, review, history)
    assert result["location_dispositions"] == dict(reused=1, no_remaining_provider=1, breadth=2,
                                                    blind_test_listing=1)
    assert result["candidate_locations"] == 5
    assert result["candidate_links"] == 5
    assert result["phases"]["breadth"]["sha256"] == campaign.hashlib.sha256(
        (dest / "breadth.jsonl").read_bytes()).hexdigest()
    assert json.loads((dest / "summary.json").read_text()) == result
