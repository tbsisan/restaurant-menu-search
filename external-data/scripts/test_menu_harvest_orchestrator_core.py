"""Regression tests for provider-neutral harvest-supervisor primitives."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path


import menu_harvest_orchestrator_core as core


class Target:
    def __init__(self, key: str) -> None:
        self.key = key


def test_choose_work_accepts_a_non_restaurant_target_and_respects_cooldown() -> None:
    target = Target("toast-location-123")
    state = core.default_state()
    state["history"] = [{"target_key": target.key, "started_at": core.iso()}]
    assert core.choose_work([target], ("pickup",), state, timedelta(hours=1), __import__("random").Random(4)) is None


def test_audited_retry_only_relaxes_its_own_restaurant_interval():
    target = Target("doordash:dr-1")
    other = Target("doordash:dr-2")
    state = core.default_state()
    state["history"] = [dict(target_key=t.key, started_at=core.iso()) for t in (target, other)]
    def choose(**kwargs):
        return core.choose_work([other, target], ("pickup",), state, timedelta(hours=24),
                                __import__("random").Random(4), shallow_retry_keys=frozenset([target.key]), **kwargs)
    assert choose() == (target, "pickup")
    assert choose(eligible_profiles=lambda key: []) is None
    state["jobs"]["job"] = {"target_key": target.key}
    assert choose() is None
    state["jobs"].clear()
    state["blocked_work"][core.work_key(target.key, "pickup")] = {"reason": "blocked"}
    assert choose() is None


def test_shallow_retry_history_survives_the_normal_rolling_window():
    state = dict(core.default_state(), shallow_retry_offsets={}, history=list(range(501)))
    core.reap_jobs(state, ema_alpha=.25, max_unproductive_attempts=1)
    assert len(state["history"]) == 501
    del state["shallow_retry_offsets"]
    core.reap_jobs(state, ema_alpha=.25, max_unproductive_attempts=1)
    assert len(state["history"]) == 500


def test_reap_jobs_accepts_provider_neutral_job_labels(tmp_path: Path) -> None:
    done = tmp_path / "done.json"
    done.write_text(json.dumps({
        "finished_at": core.iso(), "exit_code": 0, "unproductive": True, "metrics": {},
    }), encoding="utf-8")
    state = core.default_state()
    state["jobs"] = {
        "job": {
            "pid": 999999, "done_file": str(done), "started_at": core.iso(),
            "profile_id": "profile-a", "target_key": "toast-location-123",
            "target_name": "Toast Place", "mode": "pickup",
        }
    }
    messages = core.reap_jobs(state, ema_alpha=0.25, max_unproductive_attempts=1)
    assert messages == ["reaped Toast Place (pickup): interrupted_or_failed"]
    assert "toast-location-123|pickup" in state["blocked_work"]


def test_incomplete_discovery_and_lost_worker_count_only_against_the_listing(tmp_path):
    state = core.default_state()
    for i in range(2):
        done = tmp_path / f'worker-{i}.json'
        if i == 0:
            receipt = core.browser_worker_receipt(0, {'new_successful': 0, 'menu_complete': False}, True)
            done.write_text(json.dumps(receipt))
        state['jobs'][str(i)] = dict(done_file=str(done), started_at=core.iso(), profile_id='a',
                                     target_key='grubhub:123', mode='pickup')
        core.reap_jobs(state, ema_alpha=.25, max_unproductive_attempts=2)
        assert not state['paused_profiles']
        assert state['unproductive_attempts'] == {'grubhub:123|pickup': i + 1}
        assert bool(state['blocked_work']) == (i == 1)
    assert list(state['blocked_work']) == ['grubhub:123|pickup']


def test_legacy_profile_evidence_respects_explicit_neutral_assessment():
    metrics = {'failure_kind': 'proxy_verification_error'}
    assert core.profile_failure_reason(metrics) == 'proxy_verification_error'
    assert core.profile_failure_reason({**metrics, 'failure_effect': 'neutral'}) is None
    assert core.profile_failure_reason({'failure_kind': 'worker_failed'}) is None


def test_datacenter_profile_ids_accepts_any_static_name_and_excludes_residential(tmp_path: Path) -> None:
    pool = tmp_path / "pool.json"
    pool.write_text(json.dumps({
        "providers": {
            "static_dc": {"kind": "static", "endpoints": [{"id": "dc-01"}, {"id": "dc-02"}]},
            "res": {"kind": "rotating_residential", "endpoints": [{"id": "res-detroit"}]},
        }
    }))
    pmap = tmp_path / "profiles.json"
    pmap.write_text(json.dumps({
        "profiles": [
            {"profile_id": "doordash-warmup-a", "route_id": "dc-01"},
            {"profile_id": "harvest-custom-b", "route_id": "dc-02"},
            {"profile_id": "detroit-home-c", "route_id": "res-detroit"},
            {"profile_id": "other-res-d", "route_id": "webshare-residential-mi"},
        ]
    }))
    assert core.datacenter_profile_ids(pmap, None, pool_path=pool) == ["doordash-warmup-a", "harvest-custom-b"]
    assert core.datacenter_profile_ids(pmap, ["detroit-home-c"], pool_path=pool) == ["detroit-home-c"]


def test_choose_work_enforces_max_per_provider_and_balances_providers() -> None:
    dd_targets = [Target(f"doordash:dd-{i}") for i in range(20)]
    cl_targets = [Target("clover:cl-1")]
    all_targets = dd_targets + cl_targets
    state = core.default_state()
    state["jobs"] = {
        "j1": {"provider": "doordash", "target_key": "doordash:dd-0", "started_at": core.iso()},
    }
    # With max_per_provider=1 and 1 active DoorDash job, DoorDash is skipped and Clover wins.
    picked = core.choose_work(
        all_targets, ("pickup",), state, timedelta(hours=1), __import__("random").Random(7),
        max_per_provider=1,
    )
    assert picked is not None and picked[0].key == "clover:cl-1"

    # With max_per_provider=2 and balance_providers=True, the 0-active provider (Clover) still wins ahead of 1-active DoorDash.
    picked_bal = core.choose_work(
        all_targets, ("pickup",), state, timedelta(hours=1), __import__("random").Random(7),
        max_per_provider=2, balance_providers=True,
    )
    assert picked_bal is not None and picked_bal[0].key == "clover:cl-1"


def test_split_restaurant_and_profile_cooldowns_allow_different_proxy_after_short_gap() -> None:
    now = core.utcnow()
    twenty_min_ago = core.iso(now - timedelta(minutes=20))
    state = core.default_state()
    state["history"] = [
        {
            "target_key": "doordash:store-1",
            "profile_id": "prof-a",
            "proxy_route_id": "dc-01",
            "started_at": twenty_min_ago,
        }
    ]
    routes = {"prof-a": "dc-01", "prof-b": "dc-02"}
    # 15-minute restaurant cooldown has already expired after 20 minutes...
    # ...while 24-hour (restaurant, profile/route) cooldown still blocks prof-a and allows prof-b!
    cands = core.eligible_profile_candidates(
        ["prof-a", "prof-b"],
        "doordash:store-1",
        state,
        routes,
        rotate=True,
        profile_cooldown=timedelta(hours=24),
        now=now,
    )
    assert cands == ["prof-b"]

    target = Target("doordash:store-1")
    picked = core.choose_work(
        [target],
        ("pickup",),
        state,
        timedelta(minutes=15),
        __import__("random").Random(3),
        eligible_profiles=lambda tk: core.eligible_profile_candidates(
            ["prof-a", "prof-b"], tk, state, routes, rotate=True, profile_cooldown=timedelta(hours=24), now=now,
        ),
        now=now,
    )
    assert picked is not None and picked[0].key == "doordash:store-1"
    # If ONLY prof-a is idle, it is still blocked by the 24h profile cooldown -> returns None!
    blocked_same_prof = core.choose_work(
        [target],
        ("pickup",),
        state,
        timedelta(minutes=15),
        __import__("random").Random(3),
        eligible_profiles=lambda tk: core.eligible_profile_candidates(
            ["prof-a"], tk, state, routes, rotate=True, profile_cooldown=timedelta(hours=24), now=now,
        ),
        now=now,
    )
    assert blocked_same_prof is None


def test_reap_jobs_resets_unproductive_attempts_after_productive_finish(tmp_path: Path) -> None:
    done = tmp_path / "ok.done.json"
    done.write_text(json.dumps({
        "finished_at": "2026-12-19T23:00:00Z",
        "exit_code": 0,
        "unproductive": False,
        "metrics": {"new_successful": 12},
    }), encoding="utf-8")
    state = core.default_state()
    state["unproductive_attempts"]["toast:modern-greek|takeout"] = 1
    state["jobs"]["j1"] = {
        "job_id": "j1",
        "provider": "toast",
        "target_key": "toast:modern-greek",
        "target_name": "Modern Greek",
        "mode": "takeout",
        "profile_id": "p1",
        "started_at": "2026-12-19T22:58:00Z",
        "done_file": str(done),
    }
    core.reap_jobs(state, ema_alpha=0.25, max_unproductive_attempts=2)
    assert "toast:modern-greek|takeout" not in state["unproductive_attempts"]
    assert not state["blocked_work"]
