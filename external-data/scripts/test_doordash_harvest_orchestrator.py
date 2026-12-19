"""Unit tests for the scheduler's pure selection and timing behavior."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from datetime import timedelta
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "external-data/scripts/orchestrate_doordash_harvests.py"
spec = importlib.util.spec_from_file_location("dd_orchestrator", SCRIPT)
assert spec and spec.loader
orchestrator = importlib.util.module_from_spec(spec)
sys.modules["dd_orchestrator"] = orchestrator
spec.loader.exec_module(orchestrator)


def test_parse_comparison_cohort(tmp_path) -> None:
    path = tmp_path / "cohort.md"
    path.write_text(
        "| # | Restaurant | City | URL |\n"
        "| --- | --- | --- | --- |\n"
        "| 1 | Cafe | Wayne | https://www.doordash.com/store/cafe-123/ |\n"
        "| 2 | Grill | Taylor | https://www.doordash.com/store/456/?pickup=true |\n"
    )
    rows = orchestrator.parse_cohort(path)
    assert [(r.name, r.city, r.store_id) for r in rows] == [
        ("Cafe", "Wayne", "123"), ("Grill", "Taylor", "456")
    ]


def test_parse_local_comparison_cohort() -> None:
    path = ROOT / "external-data/menu-scraping/recent-doordash-pos-comparison-cohort.md"
    if not path.exists():
        pytest.skip("Local comparison cohort is unavailable")
    restaurants = orchestrator.parse_cohort(path)
    assert len(restaurants) == 16
    assert restaurants[0].name == "Zak's Grill"
    assert restaurants[-1].name == "Ford's Garage"
    assert restaurants[-1].store_id == "228677"


def test_order_url_switches_only_pickup_parameter() -> None:
    source = "https://www.doordash.com/store/example-123/?pickup=true&foo=bar"
    assert orchestrator.order_url(source, "delivery") == "https://www.doordash.com/store/example-123/?foo=bar"
    assert orchestrator.order_url(source, "pickup") == source


def test_fractional_concurrency_has_longer_arrival_interval() -> None:
    low = orchestrator.exponential_interval_seconds(600, 0.5, __import__("random").Random(17))
    high = orchestrator.exponential_interval_seconds(600, 2.0, __import__("random").Random(17))
    assert low == high * 4


def test_job_mean_jitter_is_bounded_centered_and_reproducible() -> None:
    rng = __import__("random").Random(17)
    values = [orchestrator.jittered_mean_per_section(1.9, 0.20, rng) for _ in range(1_000)]
    assert all(1.52 <= value <= 2.28 for value in values)
    assert abs(sum(values) / len(values) - 1.9) < 0.03
    assert orchestrator.jittered_mean_per_section(1.9, 0, __import__("random").Random(99)) == 1.9


def test_worker_profile_id_unwraps_the_single_argparse_append_value() -> None:
    assert orchestrator.worker_profile_id(["doordash-warmup-newyork-20260910"]) == "doordash-warmup-newyork-20260910"
    for value in (None, [], ["one", "two"], [""]):
        try:
            orchestrator.worker_profile_id(value)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected invalid worker profile value: {value!r}")


def test_proxy_rotation_compares_routes_and_restaurant_history() -> None:
    routes = {"a": "route-1", "alias-a": "route-1", "b": "route-2", "c": "route-3"}
    state = {"history": [
        {"restaurant_key": "target", "profile_id": "a"},
        {"restaurant_key": "other", "profile_id": "b"},
    ]}
    assert orchestrator.rotating_profile_candidates(list(routes), "target", state, routes) == ["c"]
    assert orchestrator.rotating_profile_candidates(["a", "alias-a", "b"], "target", state, routes) == []


def test_proxy_rotation_uses_saved_route_even_when_profile_was_removed() -> None:
    state = {"history": [{"restaurant_key": "target", "profile_id": "old", "proxy_route_id": "one"}]}
    assert orchestrator.rotating_profile_candidates(["a", "b"], "target", state, {"a": "one", "b": "two"}) == ["b"]


def test_proxy_rotation_starts_with_any_known_route() -> None:
    assert orchestrator.rotating_profile_candidates(["a", "unknown"], "target", {"history": []}, {"a": "one"}) == ["a"]


def test_continuous_dispatch_ignores_saved_future_poisson_clock() -> None:
    now = orchestrator.utcnow()
    future = now + timedelta(hours=2)
    state = {"next_dispatch_at": orchestrator.iso(future)}
    assert orchestrator.dispatch_due_at(state, now, True) == now
    assert orchestrator.dispatch_due_at(state, now, False) == orchestrator.parse_iso(state["next_dispatch_at"])


def test_scheduler_defaults_preserve_cooldown_and_poisson_dispatch() -> None:
    args = orchestrator.parser().parse_args([])
    assert args.same_restaurant_cooldown_hours == 24
    assert args.continuous is False


def test_choose_work_respects_restaurant_wide_cooldown() -> None:
    restaurant = orchestrator.Restaurant("One", "City", "https://www.doordash.com/store/one-123/?pickup=true", "123")
    state = orchestrator.default_state()
    state["history"] = [{"restaurant_key": restaurant.key, "started_at": orchestrator.iso()}]
    assert orchestrator.choose_work([restaurant], ("delivery", "pickup"), state,
                                    orchestrator.dt.timedelta(hours=24), __import__("random").Random(1)) is None


def test_batch_path_reuses_matching_legacy_checkpoint(tmp_path: Path) -> None:
    restaurant = orchestrator.Restaurant(
        "Example Place", "Detroit", "https://www.doordash.com/store/example-place-123/?pickup=true", "123",
    )
    legacy = tmp_path / "example-place-detroit-incremental-harvest-20260911.json"
    legacy.write_text(json.dumps({"store_id": "123", "source_url": restaurant.doordash_url}), encoding="utf-8")
    assert orchestrator.batch_path(tmp_path, restaurant, "pickup") == legacy
    assert orchestrator.batch_path(tmp_path, restaurant, "delivery").name.endswith("delivery-poisson-incremental-harvest.json")


def test_completed_work_is_tracked_per_order_mode(tmp_path: Path) -> None:
    restaurant = orchestrator.Restaurant(
        "Example Place", "Detroit", "https://www.doordash.com/store/example-place-123/?pickup=true", "123",
    )
    path = tmp_path / "example-place-detroit-incremental-harvest-20260911.json"
    path.write_text(json.dumps({"store_id": "123", "source_url": restaurant.doordash_url, "complete": True}),
                    encoding="utf-8")
    assert orchestrator.completed_work_keys([restaurant], tmp_path) == {(restaurant.key, "pickup")}


def test_batch_lookup_never_confuses_newer_discovery_sidecars_with_harvest(tmp_path: Path) -> None:
    restaurant = orchestrator.Restaurant(
        'Example Place', 'Detroit', 'https://www.doordash.com/store/example-place-123/?pickup=true', '123')
    path = tmp_path / 'example-place-detroit-incremental-harvest.json'
    payload = {'store_id':'123', 'source_url':restaurant.doordash_url}
    path.write_text(json.dumps(payload))
    os.utime(path, (1, 1))
    for suffix, fields in [('.discovery.json', {'schema_version':1,'state':'complete','discovery':{},'items':[]}),
                           ('.discovery-history.json', {'schema_version':1,'snapshots':[],'items':{}})]:
        sidecar = path.with_name(path.stem + suffix)
        sidecar.write_text(json.dumps({**payload, **fields}))
    assert orchestrator.batch_path(tmp_path, restaurant, 'pickup') == path


def test_unproductive_worker_blocks_work_without_pausing_profile(tmp_path: Path) -> None:
    done = tmp_path / "worker.done.json"
    done.write_text(json.dumps({
        "finished_at": orchestrator.iso(), "exit_code": 0, "unproductive": True,
        "metrics": {"new_successful": 0},
    }), encoding="utf-8")
    restaurant = orchestrator.Restaurant("One", "City", "https://www.doordash.com/store/one-123/?pickup=true", "123")
    state = orchestrator.default_state()
    state["jobs"] = {
        "job": {
            "pid": 999999, "done_file": str(done), "started_at": orchestrator.iso(),
            "profile_id": "profile-a", "restaurant_key": restaurant.key,
            "restaurant_name": restaurant.name, "mode": "pickup",
        }
    }
    orchestrator.reap_jobs(state, ema_alpha=0.25, max_unproductive_attempts=1)
    assert not state["paused_profiles"]
    assert orchestrator.work_key(restaurant.key, "pickup") in state["blocked_work"]
    assert orchestrator.choose_work([restaurant], ("pickup",), state, timedelta(), __import__("random").Random(1)) is None


def test_empty_poisson_batch_does_not_pause_a_healthy_profile(tmp_path: Path) -> None:
    done = tmp_path / "worker.done.json"
    done.write_text(json.dumps({
        "finished_at": orchestrator.iso(), "exit_code": 0, "unproductive": False,
        "metrics": {"new_successful": 0, "active_batch_items": 0, "artifact_complete": False},
    }), encoding="utf-8")
    restaurant = orchestrator.Restaurant("One", "City", "https://www.doordash.com/store/one-123/", "123")
    state = orchestrator.default_state()
    state["jobs"] = {
        "job": {
            "pid": 999999, "done_file": str(done), "started_at": orchestrator.iso(),
            "profile_id": "profile-a", "restaurant_key": restaurant.key,
            "restaurant_name": restaurant.name, "mode": "delivery",
        }
    }
    orchestrator.reap_jobs(state, ema_alpha=0.25, max_unproductive_attempts=2)
    assert state["paused_profiles"] == {}
    assert state["history"][0]["status"] == "finished"
    assert not orchestrator.worker_is_unproductive(0, {
        "new_successful": 0, "active_batch_items": 0, "artifact_complete": False,
    })
    assert orchestrator.worker_is_unproductive(0, {
        "new_successful": 0, "active_batch_items": 2, "artifact_complete": False,
    })
    assert orchestrator.worker_is_unproductive(1, {
        "new_successful": 5, "active_batch_items": 0, "artifact_complete": False,
    })
