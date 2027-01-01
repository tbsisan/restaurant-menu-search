#!/usr/bin/env python3
"""Shared dispatch loop and supervision for resumable menu-harvest workers.

Providers keep their own menu discovery, per-item collection, artifact schema,
and worker command.  This module owns only the operational concerns shared by
those workers: profile availability, persistent supervisor state, stochastic
dispatch timing, restaurant-wide cooldowns, and separate circuit breakers
for profile health and repeated failures of an individual listing.
"""

from __future__ import annotations

import datetime as dt
import contextlib
import fcntl
import json
import math
import os
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import requests
import menu_challenge_policy as challenges
import menu_challenge_watch as access
from camoufox_rest_client import PROFILE_FAILURE_EXIT_CODE
from camoufox_rest_health import is_official_backend, official_health
from scrape_network_policy import validate_dispatch_routes


DEFAULT_DURATION_SECONDS = 8 * 60
STATE_VERSION = 1
DEFAULT_CAMOUFOX_REST_SERVER = "http://localhost:9377"


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(value: dt.datetime | None = None) -> str:
    return (value or utcnow()).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def default_state() -> dict[str, Any]:
    return {
        "schema_version": STATE_VERSION,
        "duration_ema_seconds": DEFAULT_DURATION_SECONDS,
        "next_dispatch_at": None,
        "jobs": {},
        "history": [],
        "paused_profiles": {},
        "unproductive_attempts": {},
        "blocked_work": {},
    }


def read_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return default_state()
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"could not read scheduler state {path}: {exc}") from exc
    if state.get("schema_version") != STATE_VERSION or not isinstance(state.get("jobs"), dict):
        raise ValueError(f"unsupported scheduler state at {path}")
    state.setdefault("history", [])
    state.setdefault("duration_ema_seconds", DEFAULT_DURATION_SECONDS)
    state.setdefault("next_dispatch_at", None)
    state.setdefault("paused_profiles", {})
    state.setdefault("unproductive_attempts", {})
    state.setdefault("blocked_work", {})
    return state


def write_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def profile_ids(profile_map_path: Path, explicit: list[str] | None, *, prefix: str | None = None) -> list[str]:
    """Resolve either an explicit profile pool or a named profile-map subset."""
    if explicit:
        return explicit
    document = json.loads(profile_map_path.read_text(encoding="utf-8"))
    profiles = document.get("profiles")
    if not isinstance(profiles, list):
        raise ValueError(f"profile map {profile_map_path} has no profiles list")
    result = [
        entry.get("profile_id") for entry in profiles
        if isinstance(entry, dict)
        and (prefix is None or str(entry.get("profile_id", "")).startswith(prefix))
    ]
    if not result:
        qualifier = f" matching {prefix!r}" if prefix else ""
        raise ValueError(f"no profiles{qualifier} in the profile map")
    return [str(value) for value in result]


def _pool_route_kinds(pool_path: Path | None) -> dict[str, str]:
    """Map route_id -> proxy kind ('static', 'datacenter', 'rotating_residential', ...)."""
    if pool_path is None or not Path(pool_path).is_file():
        return {}
    try:
        pool = json.loads(Path(pool_path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    providers = pool.get("providers")
    if not isinstance(providers, dict):
        return {}
    kinds: dict[str, str] = {}
    for provider in providers.values():
        if not isinstance(provider, dict):
            continue
        kind = str(provider.get("kind") or "").casefold()
        for endpoint in provider.get("endpoints") or []:
            if isinstance(endpoint, dict) and endpoint.get("id"):
                kinds[str(endpoint["id"])] = kind
    return kinds


def datacenter_profile_ids(
    profile_map_path: Path,
    explicit: list[str] | None,
    *,
    pool_path: Path | None = None,
) -> list[str]:
    """Select all non-residential mapped profiles without requiring a ``doordash-warmup-`` prefix.

    Still excludes any residential route (checked via ``pool_path`` provider kind and
    ``route_id`` naming) so datacenter-by-default scraping never touches residential proxies
    unless explicitly requested via ``--profile-id``.
    """
    if explicit:
        return explicit
    document = json.loads(profile_map_path.read_text(encoding="utf-8"))
    profiles = document.get("profiles")
    if not isinstance(profiles, list):
        raise ValueError(f"profile map {profile_map_path} has no profiles list")
    route_kinds = _pool_route_kinds(pool_path)
    result: list[str] = []
    for entry in profiles:
        if not isinstance(entry, dict) or not entry.get("profile_id"):
            continue
        route_id = str(entry.get("route_id") or "")
        kind = route_kinds.get(route_id, "")
        if "residential" in kind or "residential" in route_id.casefold():
            continue
        result.append(str(entry["profile_id"]))
    if not result:
        raise ValueError("no datacenter/static profiles found in the profile map")
    return result


def profile_tabs(profile_id: str, *, server: str = DEFAULT_CAMOUFOX_REST_SERVER) -> list[dict[str, Any]]:
    if context := access.current(profile_id):
        server = context["server"]
    if not is_official_backend(server):
        raise RuntimeError(f'Camoufox REST official backend unavailable at {server}')
    try:
        response = requests.get(f"{server.rstrip('/')}/tabs", params={"userId": profile_id}, timeout=10)
        response.raise_for_status()
        tabs = response.json().get("tabs") or []
        return tabs if isinstance(tabs, list) else []
    except requests.RequestException as exc:
        raise RuntimeError(f"could not inspect Camoufox REST tabs for {profile_id}: {exc}") from exc


def close_current_tab_only(profile_id: str, *, server: str = DEFAULT_CAMOUFOX_REST_SERVER) -> None:
    """Release worker tabs while retaining the warmed persistent profile."""
    if context := access.current(profile_id):
        if access.retained(context):
            return
        server = context["server"]
    for tab in profile_tabs(profile_id, server=server):
        tab_id = tab.get("tabId") or tab.get("id")
        if tab_id:
            requests.delete(
                f"{server.rstrip('/')}/tabs/{tab_id}",
                json={"userId": profile_id},
                timeout=15,
            )


def pid_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def job_done(job: dict[str, Any]) -> dict[str, Any] | None:
    path_value = job.get("done_file")
    if not isinstance(path_value, str):
        return None
    path = Path(path_value)
    if not path.exists():
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def work_key(target_key: str, mode: str) -> str:
    return f"{target_key}|{mode}"


def job_target_key(job: dict[str, Any]) -> str:
    """Read either the provider-neutral or legacy DoorDash target key."""
    return str(job.get("target_key", job.get("restaurant_key", "")))


def job_target_name(job: dict[str, Any]) -> str:
    """Read either the provider-neutral or legacy DoorDash target label."""
    return str(job.get("target_name", job.get("restaurant_name", job_target_key(job))))


def active_profile_cooldowns(state: dict[str, Any]) -> dict[str, dict]:
    now = iso()
    return {profile: delay for profile, delay in state.get('profile_cooldowns', {}).items()
            if delay['retry_at'] > now}


def browser_worker_receipt(exit_code: int, metrics: dict, unproductive: bool) -> dict:
    """Normalize the four browser scrapers that use run_capture_cli."""
    if exit_code == PROFILE_FAILURE_EXIT_CODE:
        unproductive = True
        metrics = {**metrics, "failure_kind": "browser_profile_verification_failed",
                   "failure_effect": "profile", "profile_health_effect": "pause"}
    return {"finished_at": iso(), "exit_code": exit_code,
            "metrics": metrics, "unproductive": unproductive}


def profile_failure_reason(metrics: Any) -> str | None:
    """Only an explicit adapter assessment can implicate a profile."""
    if not isinstance(metrics, dict):
        return None
    kind = metrics.get("failure_kind")
    if (metrics.get("failure_effect") == "profile"
            or metrics.get("profile_health_effect") in ("pause", "negative")):
        return kind if isinstance(kind, str) and kind else "profile_failure"
    # Older adapters such as Clover report the verification error directly.
    if ("failure_effect" not in metrics and "profile_health_effect" not in metrics
            and kind in ("proxy_verification_error", "ProxyVerificationError", "BrowserProfileError")):
        return kind
    return None


def reap_jobs(state: dict[str, Any], *, ema_alpha: float, max_unproductive_attempts: int,
              unavailable: set[tuple[str, str]] | None = None, persist=True) -> list[str]:
    """Move completed worker records into history and enforce health guards."""
    messages: list[str] = []
    for job_id, job in list(state["jobs"].items()):
        done = job_done(job)
        if persist:
            challenges.observe(state, job)
        if done is None and pid_alive(job.get("pid")):
            continue
        finished_at = parse_iso(done.get("finished_at") if done else None) or utcnow()
        started_at = parse_iso(job.get("started_at"))
        duration = max(1.0, (finished_at - started_at).total_seconds()) if started_at else None
        if duration is not None:
            old = float(state.get("duration_ema_seconds", DEFAULT_DURATION_SECONDS))
            state["duration_ema_seconds"] = round((1 - ema_alpha) * old + ema_alpha * duration, 2)
        exit_code = done.get("exit_code") if done else None
        unproductive = bool(done.get("unproductive")) if done else True
        job["worker_metrics"] = done.get("metrics") if done else None
        job["finished_at"] = iso(finished_at)
        job["exit_code"] = exit_code
        job["status"] = "finished" if exit_code == 0 and not unproductive else "interrupted_or_failed"
        access_failure = job.get("access_event", {}).get("event") in access.TERMINAL
        metrics = job["worker_metrics"]
        availability = metrics.get("ordering_availability") if isinstance(metrics, dict) else None
        if (not access_failure and not unproductive and isinstance(availability, dict)
                and availability.get("status") == "ordering_unavailable"):
            job["status"] = "ordering_unavailable"
            if unavailable is not None:
                unavailable.add((job_target_key(job), job["mode"]))
        if not access_failure and done and not unproductive and isinstance(done.get('retry_at'), str):
            retry_at = parse_iso(done['retry_at'])
            if retry_at and retry_at.utcoffset() is not None:
                job['retry_at'] = iso(retry_at.astimezone(dt.timezone.utc))
                job['status'] = 'retry_scheduled'
                state.setdefault('profile_cooldowns', {})[job['profile_id']] = {
                    'retry_at': job['retry_at'], 'target_key': job_target_key(job),
                    'mode': job['mode'], 'job_id': job_id}
        # Write the final classification, including catalog-only and retry
        # outcomes, after interpreting the provider receipt.
        challenges.finish(state, job, duration, persist=persist)
        target_failure = done.get('target_failure') if done else None
        if not access_failure and isinstance(target_failure, dict) and isinstance(target_failure.get('reason'), str):
            # A provider can identify bad source data/local evidence without
            # blaming the assigned browser profile. The work key comes from
            # this registered job, never from worker-controlled receipt keys.
            state['blocked_work'][work_key(job_target_key(job), str(job['mode']))] = {
                'blocked_at':iso(finished_at), 'reason':target_failure['reason'], 'job_id':job_id}
        # A failed route says nothing about the listing. A failed scrape,
        # including a missing receipt, says nothing about the route.
        profile_reason = profile_failure_reason(job["worker_metrics"]) if unproductive else None
        if access_failure:
            # The provider hold controls new work. Keep unrelated providers
            # and the listing's ordinary failure budget intact.
            pass
        elif profile_reason:
            job["failure_scope"] = "profile"
            state["paused_profiles"][job["profile_id"]] = {
                "paused_at": iso(finished_at),
                "reason": profile_reason,
                "job_id": job_id,
                "restaurant": job_target_name(job),
                "mode": job["mode"],
            }
        elif unproductive:
            job["failure_scope"] = "work"
            key = work_key(job_target_key(job), str(job["mode"]))
            attempts = int(state["unproductive_attempts"].get(key, 0)) + 1
            state["unproductive_attempts"][key] = attempts
            if attempts >= max_unproductive_attempts:
                state["blocked_work"][key] = {
                    "blocked_at": iso(finished_at),
                    "attempts": attempts,
                    "reason": "repeated_unproductive_harvests",
                }
        elif job["status"] == "finished":
            state["unproductive_attempts"].pop(work_key(job_target_key(job), str(job["mode"])), None)
        state["history"].append(job)
        del state["jobs"][job_id]
        messages.append(f"reaped {job_target_name(job)} ({job['mode']}): {job['status']}")
    # A frozen shallow batch needs every launch through the final audit,
    # including bounded retries. Other schedulers keep their rolling window.
    if "shallow_retry_offsets" not in state:
        state["history"] = state["history"][-500:]
    return messages


def active_profile_ids(state: dict[str, Any]) -> set[str]:
    return {str(job["profile_id"]) for job in state["jobs"].values()}


def active_target_keys(state: dict[str, Any]) -> set[str]:
    return {job_target_key(job) for job in state["jobs"].values()}


def jittered_cooldown(base, jitter, target_key, started_at, profile_id=None):
    """Draw once per visit and scope, reproducibly across polls and restarts."""
    if not jitter or not base:
        return base
    seed = json.dumps([target_key, started_at, profile_id])
    return base * (1 + random.Random(seed).uniform(*jitter))


def recently_used_target_keys(state: dict[str, Any], cooldown: dt.timedelta, *, jitter=None, now=None) -> set[str]:
    now = now or utcnow()
    records = list(state["history"]) + list(state["jobs"].values())
    return {
        job_target_key(job)
        for job in records
        if (started_at := parse_iso(job.get("started_at")))
        and now - started_at < jittered_cooldown(cooldown, jitter, job_target_key(job), job["started_at"])
    }


def active_provider_counts(state: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for job in state["jobs"].values():
        provider = job.get("provider")
        if not provider:
            tk = job_target_key(job)
            provider = tk.split(":", 1)[0] if ":" in tk else ""
        if provider:
            counts[str(provider)] = counts.get(str(provider), 0) + 1
    return counts


def provider_last_started(state: dict[str, Any]) -> dict[str, dt.datetime]:
    latest: dict[str, dt.datetime] = {}
    for job in list(state.get("history", [])) + list(state["jobs"].values()):
        provider = job.get("provider")
        if not provider:
            tk = job_target_key(job)
            provider = tk.split(":", 1)[0] if ":" in tk else ""
        started = parse_iso(job.get("started_at"))
        if provider and started is not None:
            prev = latest.get(str(provider))
            if prev is None or started > prev:
                latest[str(provider)] = started
    return latest


def _target_provider_name(target: Any) -> str:
    prov = getattr(target, "provider", None)
    if prov is not None and getattr(prov, "name", None):
        return str(prov.name)
    key = str(getattr(target, "key", ""))
    return key.split(":", 1)[0] if ":" in key else ""


def choose_work(
    targets: list[Any],
    modes: tuple[str, ...] | Callable[[Any], tuple[str, ...]],
    state: dict[str, Any],
    cooldown: dt.timedelta,
    rng: random.Random,
    completed: set[tuple[str, str]] | None = None,
    *,
    max_per_provider: int | None = None,
    provider_cooldown: dt.timedelta | None = None,
    restaurant_cooldown_jitter=None,
    balance_providers: bool = False,
    shallow_retry_keys: frozenset[str] = frozenset(),
    eligible_profiles: Callable[[str], list[str]] | None = None,
    now: dt.datetime | None = None,
) -> tuple[Any, str] | None:
    """Choose an eligible target/mode pair without platform-specific fields.

    Supports optional per-provider concurrency caps (``max_per_provider``),
    per-provider launch spacing (``provider_cooldown``), provider-balanced
    selection (``balance_providers``), and per-target profile eligibility checks
    (``eligible_profiles``) so targets without an eligible idle profile do not
    block other runnable targets.
    """
    busy = active_target_keys(state)
    recent = recently_used_target_keys(state, cooldown, jitter=restaurant_cooldown_jitter, now=now)
    completed = completed or set()
    blocked = set(state.get("blocked_work", {}))
    prov_counts = active_provider_counts(state)
    prov_latest = provider_last_started(state) if (provider_cooldown and provider_cooldown.total_seconds() > 0) else {}
    current_time = now or utcnow()

    choices = []
    for target in targets:
        if target.key in busy or (target.key in recent and target.key not in shallow_retry_keys):
            continue
        pname = _target_provider_name(target)
        if max_per_provider is not None and pname and prov_counts.get(pname, 0) >= max_per_provider:
            continue
        if provider_cooldown and provider_cooldown.total_seconds() > 0 and pname:
            last = prov_latest.get(pname)
            if last is not None and (current_time - last) < provider_cooldown:
                continue
        if eligible_profiles is not None and not eligible_profiles(target.key):
            continue
        for mode in (modes(target) if callable(modes) else modes):
            if (target.key, mode) not in completed and work_key(target.key, mode) not in blocked:
                choices.append((target, mode))

    if not choices:
        return None
    if balance_providers:
        by_provider: dict[str, list[tuple[Any, str]]] = {}
        for item in choices:
            by_provider.setdefault(_target_provider_name(item[0]), []).append(item)
        min_active = min(prov_counts.get(p, 0) for p in by_provider)
        least_busy = [p for p in by_provider if prov_counts.get(p, 0) == min_active]
        chosen_provider = rng.choice(least_busy)
        pool = by_provider[chosen_provider]
        # Prioritize unserved branches within a ready provider. Neither a
        # held provider nor an ineligible listing can block the other work.
        if priority := state.get("shallow_priority"):
            preferred = set(priority)
            pool = [item for item in pool if item[0].key in preferred] or pool
        return rng.choice(pool)
    return rng.choice(choices)


def exponential_interval_seconds(mean_duration: float, average_concurrency: float, rng: random.Random) -> float:
    """Time to the next job arrival; valid for fractional concurrency targets."""
    return rng.expovariate(average_concurrency / max(1.0, mean_duration))


def worker_is_unproductive(exit_code: int, metrics: dict[str, Any]) -> bool:
    """Default health rule for workers that report active-batch progress."""
    if exit_code != 0:
        return True
    return (
        metrics["new_successful"] == 0
        and metrics["active_batch_items"] > 0
        and not metrics["artifact_complete"]
    )


def worker_profile_id(value: list[str] | None) -> str:
    """Recover the one profile passed through argparse's append action."""
    if not isinstance(value, list) or len(value) != 1 or not isinstance(value[0], str) or not value[0]:
        raise ValueError("internal worker requires exactly one --profile-id")
    return value[0]


def rotating_profile_candidates(idle_profiles, target_key, state, profile_routes):
    """Rotate actual routes, including provider-neutral and older job records."""
    history = list(state.get("history", []))
    blocked_routes = set()
    for previous in reversed(history):
        route = previous.get("proxy_route_id") or profile_routes.get(previous.get("profile_id", ""))
        if route:
            blocked_routes.add(route)
            break
    for previous in reversed(history):
        if job_target_key(previous) != target_key:
            continue
        route = previous.get("proxy_route_id") or profile_routes.get(previous.get("profile_id", ""))
        if route:
            blocked_routes.add(route)
            break
    return [profile for profile in idle_profiles
            if profile_routes.get(profile) and profile_routes[profile] not in blocked_routes]


def eligible_profile_candidates(
    idle_profiles: list[str],
    target_key: str,
    state: dict[str, Any],
    profile_routes: dict[str, str],
    *,
    rotate: bool = False,
    profile_cooldown: dt.timedelta | None = None,
    restaurant_cooldown_jitter=None,
    now: dt.datetime | None = None,
) -> list[str]:
    """Filter idle profiles by route rotation and per-(restaurant, profile/route) cooldown."""
    candidates = rotating_profile_candidates(idle_profiles, target_key, state, profile_routes) if rotate else list(idle_profiles)
    if not candidates or profile_cooldown is None or profile_cooldown.total_seconds() <= 0:
        return candidates
    now = now or utcnow()
    blocked_profiles: set[str] = set()
    blocked_routes: set[str] = set()
    for job in list(state.get("history", [])) + list(state.get("jobs", {}).values()):
        if job_target_key(job) != target_key:
            continue
        started = parse_iso(job.get("started_at"))
        pid = job.get("profile_id")
        if started is None or now - started >= jittered_cooldown(
            profile_cooldown, restaurant_cooldown_jitter, target_key, job["started_at"], pid
        ):
            continue
        if pid:
            blocked_profiles.add(str(pid))
        route = job.get("proxy_route_id") or profile_routes.get(str(pid or ""))
        if route:
            blocked_routes.add(str(route))
    return [
        p for p in candidates
        if p not in blocked_profiles and (not profile_routes.get(p) or profile_routes[p] not in blocked_routes)
    ]


def dispatch_due_at(state, now, continuous):
    return now if continuous else (parse_iso(state.get("next_dispatch_at")) or now)


def jittered_mean_per_section(mean, jitter, rng):
    return mean if jitter == 0 else mean * rng.uniform(1 - jitter, 1 + jitter)


def sampling_cli_flags(
    state: dict[str, Any] | None,
    args: Any,
    mean_per_section: float | None = None,
) -> list[str]:
    """Build worker CLI flags for mean-per-section vs target-fraction, max-per-section, and overlap."""
    ctx = (state or {}).get("_launch_sampling") if isinstance(state, dict) else None
    target_fraction = (ctx or {}).get("target_fraction", getattr(args, "target_fraction", None))
    max_per_section = (ctx or {}).get("max_per_section", getattr(args, "max_per_section", None))
    overlap_rate = (ctx or {}).get("overlap_rate", getattr(args, "overlap_rate", 0.0) or 0.0)
    flags: list[str] = []
    if target_fraction is not None:
        flags += ["--target-fraction", str(target_fraction)]
    elif mean_per_section is not None:
        flags += ["--mean-per-section", str(mean_per_section)]
    if max_per_section is not None:
        flags += ["--max-per-section", str(max_per_section)]
    if overlap_rate and overlap_rate > 0:
        flags += ["--overlap-rate", str(overlap_rate)]
    return flags


@dataclass
class HarvestProvider:
    """The provider-specific boundary; this adapter does not schedule anything."""
    name: str
    modes: tuple[str, ...]
    load_targets: Callable
    completed: Callable
    recent: Callable
    output_path: Callable
    launch: Callable
    blocked: Callable | None = None


@dataclass
class DispatchTarget:
    source: Any
    provider: HarvestProvider
    key: str

    @property
    def name(self):
        return self.source.name

    @property
    def city(self):
        return self.source.city


@contextlib.contextmanager
def scheduler_lock(path, enabled):
    """One state-writing supervisor at a time; workers keep running on exit."""
    if not enabled:
        yield
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + '.lock').open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"another scheduler owns state {path}") from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def resume_provider(path, provider):
    challenges.request_resume(read_state(path), provider)
    try:
        with scheduler_lock(path, True):
            state = read_state(path)
            if challenges.apply_resumes(state):
                write_state(path, state)
    except RuntimeError as exc:
        if "another scheduler owns state" not in str(exc):
            raise
        print(f"Queued resume for {provider} at the next scheduler poll.")
    return 0


def poll_access(state, path):
    changed = False
    for job in state["jobs"].values():
        changed |= challenges.observe(state, job)
    if changed:
        write_state(path, state)
    return changed


def wait_for_poll(args, state):
    """Surface alerts promptly without speeding up the dispatch cadence."""
    if not args.run or not any(j.get("access") for j in state["jobs"].values()):
        time.sleep(args.poll_seconds)
        return
    deadline = time.monotonic() + args.poll_seconds
    while (remaining := deadline - time.monotonic()) > 0:
        time.sleep(min(remaining, 2))
        if remaining <= 2:
            break
        poll_access(state, args.state)


def validate_dispatch_args(args):
    jitter = getattr(args, 'restaurant_cooldown_jitter', None)
    if jitter is not None:
        low, high = jitter
        if not (math.isfinite(low) and math.isfinite(high) and -1 <= low <= high):
            raise SystemExit("--restaurant-cooldown-jitter requires finite values with -1 <= LOW <= HIGH")
    target_fraction = getattr(args, 'target_fraction', None)
    max_per_section = getattr(args, 'max_per_section', None)
    overlap_rate = getattr(args, 'overlap_rate', 0.0)
    max_per_provider = getattr(args, 'max_per_provider_concurrency', None)
    provider_cooldown_s = getattr(args, 'provider_cooldown_seconds', 0.0)
    profile_cooldown_h = getattr(args, 'same_restaurant_profile_cooldown_hours', None)
    if not args.status:
        shallow = getattr(args, "shallow", False)
        if shallow and any((args.mean_per_section is not None, target_fraction is not None,
                            max_per_section is not None, overlap_rate)):
            raise SystemExit("--shallow does not take detail sampling options")
        if args.mean_per_section is not None and target_fraction is not None:
            raise SystemExit("choose either --mean-per-section or --target-fraction, not both")
        if target_fraction is not None:
            if not math.isfinite(target_fraction) or not (0 < target_fraction <= 1.0):
                raise SystemExit("--target-fraction must be in (0, 1]")
        elif not shallow and (args.mean_per_section is None or not math.isfinite(args.mean_per_section) or args.mean_per_section <= 0):
            raise SystemExit("--mean-per-section must be greater than zero (or pass --target-fraction)")
        if args.average_concurrency is None or not math.isfinite(args.average_concurrency) or args.average_concurrency <= 0:
            raise SystemExit("--average-concurrency must be greater than zero")
        minimum = getattr(args,'min_concurrency',None)
        maximum = getattr(args,'max_concurrency',None)
        if minimum is not None and not 0 <= minimum <= args.average_concurrency:
            raise SystemExit("--min-concurrency must be between zero and the average")
        if maximum is not None and maximum < math.ceil(args.average_concurrency):
            raise SystemExit("--max-concurrency must be at least the rounded-up average")
    if max_per_section is not None and (type(max_per_section) is not int or max_per_section < 1):
        raise SystemExit("--max-per-section must be a positive integer")
    if overlap_rate is not None and (not math.isfinite(overlap_rate) or not (0.0 <= overlap_rate <= 1.0)):
        raise SystemExit("--overlap-rate must be in [0, 1]")
    if max_per_provider is not None and (type(max_per_provider) is not int or max_per_provider < 1):
        raise SystemExit("--max-per-provider-concurrency must be a positive integer")
    if provider_cooldown_s is not None and (not math.isfinite(provider_cooldown_s) or provider_cooldown_s < 0):
        raise SystemExit("--provider-cooldown-seconds cannot be negative")
    if profile_cooldown_h is not None and (not math.isfinite(profile_cooldown_h) or profile_cooldown_h < 0):
        raise SystemExit("--same-restaurant-profile-cooldown-hours cannot be negative")
    if not math.isfinite(args.poll_seconds) or args.poll_seconds <= 0 or not math.isfinite(args.same_restaurant_cooldown_hours) or args.same_restaurant_cooldown_hours < 0 or args.max_unproductive_attempts < 1:
        raise SystemExit("--poll-seconds must be positive and the cooldown cannot be negative")
    if not 0 <= args.mean_per_section_jitter < 1:
        raise SystemExit("--mean-per-section-jitter must be in [0, 1)")
    if not 0 < args.duration_ema_alpha <= 1:
        raise SystemExit("--duration-ema-alpha must be in (0, 1]")


def run_dispatch(args, providers, *, namespaced=False, profile_busy=None):
    """Single dispatch loop for one provider or a mixed provider fleet.

    Single-provider wrappers retain legacy target keys and state paths. Mixed
    dispatch uses provider-qualified keys and its own shared supervisor state;
    provider artifact paths and worker checkpoint formats remain unchanged.
    A standalone dispatcher that owns native browser profiles can provide its
    own profile_busy check instead of using the Camoufox REST profile registry.
    """
    validate_dispatch_args(args)
    if not providers or len({p.name for p in providers}) != len(providers):
        raise ValueError('provide at least one provider, without duplicates')
    if len(providers) > 1 and not namespaced:
        raise ValueError('multiple providers require provider-qualified target keys')
    if args.run and not args.status:
        profiles = datacenter_profile_ids(args.profile_map, args.profile_id, pool_path=getattr(args, 'pool', None))
        validate_dispatch_routes(args, profiles)
    mutating = args.run or bool(args.unpause_profile) or args.clear_blocked_work
    with scheduler_lock(args.state, mutating):
        return _dispatch_loop(args, providers, namespaced=namespaced, profile_busy=profile_busy)


def _dispatch_loop(args, providers, *, namespaced, profile_busy=None):
    state = read_state(args.state)
    if args.run and not args.status and profile_busy is None:
        if state.get("unattended_until"):
            if (official_health(DEFAULT_CAMOUFOX_REST_SERVER) or {}).get("headless") is not True:
                raise ValueError("Unattended dispatch requires the official headless Camoufox service")
        elif not is_official_backend(DEFAULT_CAMOUFOX_REST_SERVER):
            raise RuntimeError('Camoufox REST with backend official-camoufox is required at http://localhost:9377; start camoufox-rest --headful or camoufox-rest')
    changed = False
    for profile in args.unpause_profile or []:
        if state['paused_profiles'].pop(profile, None) is not None:
            changed = True
            print(f'unpaused profile {profile}')
    if args.clear_blocked_work and state['blocked_work']:
        if getattr(args, 'shallow', False):
            # Retry a corrected parser on a small roster without releasing
            # unrelated challenges or unavailable restaurants in this run.
            if state.get('key_namespace') != 'shallow':
                raise ValueError('cannot release shallow work in another scheduler state')
            selected = {work_key(f"{p.name}:{t.key}", "pickup")
                        for p in providers for t in p.load_targets()}
            cleared = selected.intersection(state['blocked_work'])
            for key in cleared:
                state['blocked_work'].pop(key)
                state['unproductive_attempts'].pop(key, None)
            changed |= bool(cleared)
            print(f'cleared {len(cleared)} blocked shallow jobs from this manifest')
        else:
            state['blocked_work'] = {}
            state['unproductive_attempts'] = {}
            changed = True
            print('cleared blocked work')
    if changed:
        write_state(args.state, state)
    if args.status:
        print(f"Challenge log {access.directory(args.state) / 'challenges.jsonl'}")
        for line in challenges.describe(state):
            print(line)
        for job in state['jobs'].values():
            print(f"running  {job['profile_id']:<42} {job_target_name(job)} ({job['mode']})")
        for profile, detail in state['paused_profiles'].items():
            print(f"paused   {profile:<42} {detail.get('reason','unknown')}")
        for profile, detail in active_profile_cooldowns(state).items():
            print(f"cooldown {profile:<42} retry eligible at {detail['retry_at']}")
        print(f"active={len(state['jobs'])}; paused={len(state['paused_profiles'])}; blocked={len(state['blocked_work'])}; duration_ema={state['duration_ema_seconds']:.0f}s")
        return 0

    namespace = 'shallow' if getattr(args, 'shallow', False) else ('provider' if namespaced else 'legacy')
    recorded = state.get('key_namespace')
    if recorded is not None and recorded != namespace:
        raise ValueError('scheduler state uses a different target namespace; use a separate state file')
    if namespaced and recorded is None and (state['jobs'] or state['history'] or state['blocked_work']):
        raise ValueError('mixed-provider dispatch needs its own state file; existing worker checkpoints can still be reused')
    if not namespaced and state.get('providers') not in (None, [providers[0].name]):
        raise ValueError('scheduler state belongs to another provider')
    state['key_namespace'] = namespace
    state['providers'] = [p.name for p in providers]
    raw_targets = {p.name: p.load_targets() for p in providers}

    def key(provider, raw_key):
        return f'{provider.name}:{raw_key}' if namespaced else raw_key

    targets = [DispatchTarget(t,p,key(p,t.key)) for p in providers for t in raw_targets[p.name]]
    provider_by_key = {t.key: t.provider.name for t in targets}
    profiles = datacenter_profile_ids(args.profile_map, args.profile_id, pool_path=getattr(args, 'pool', None))
    routes = {}
    if args.profile_map.exists():
        routes = {p['profile_id']:p['route_id'] for p in json.loads(args.profile_map.read_text())['profiles'] if p.get('profile_id') and p.get('route_id')}
    rotate = getattr(args,'rotate_proxies',False)
    continuous = getattr(args,'continuous',False)
    if rotate and len({routes.get(p) for p in profiles} - {None}) < 2:
        raise ValueError('--rotate-proxies requires at least two distinct mapped proxy routes')
    rng = random.Random(args.random_seed)
    cooldown = dt.timedelta(hours=args.same_restaurant_cooldown_hours)
    jitter = getattr(args, 'restaurant_cooldown_jitter', None)
    profile_cooldown_hours = getattr(args, 'same_restaurant_profile_cooldown_hours', None)
    profile_cooldown = dt.timedelta(hours=profile_cooldown_hours) if profile_cooldown_hours is not None and profile_cooldown_hours > 0 else None
    max_per_provider = getattr(args, 'max_per_provider_concurrency', None)
    provider_cooldown_s = getattr(args, 'provider_cooldown_seconds', 0.0) or 0.0
    provider_cooldown = dt.timedelta(seconds=provider_cooldown_s) if provider_cooldown_s > 0 else None
    balance_providers = bool(getattr(args, 'balance_providers', False))
    cap = getattr(args,'max_concurrency',None) or math.ceil(args.average_concurrency)
    floor = getattr(args,'min_concurrency',None) or 0
    requested = {(t.key,mode) for t in targets for mode in t.provider.modes}
    # The notice describes current availability. Skip repeats in this dispatch
    # without creating a persistent work block or tying up a profile.
    unavailable = set()
    scan_cache: dict[str, tuple[float, set[tuple[str, str]], dict[tuple[str, str], dict[str, Any]]]] = {}
    scan_cache_ttl = 60.0 if (not args.once and args.poll_seconds >= 1.0) else 0.0

    while True:
        jobs_before = {
            jid: (j.get('provider') or job_target_key(j).split(':', 1)[0])
            for jid, j in state['jobs'].items()
        }
        for message in reap_jobs(state,ema_alpha=args.duration_ema_alpha,
                                 max_unproductive_attempts=args.max_unproductive_attempts, unavailable=unavailable,
                                 persist=args.run):
            print(message)
        if args.run and (challenges.apply_resumes(state) or len(jobs_before) != len(state["jobs"])):
            write_state(args.state, state)
        reaped_providers = {prov for jid, prov in jobs_before.items() if jid not in state['jobs']}
        completed, recent = set(), set()
        if jitter:
            # The last checkpoint write can be later than launch. Use the same
            # duration for both clocks, even when a fresh process checks them.
            last_start = {job_target_key(j): j.get('started_at')
                          for j in [*state['history'], *state['jobs'].values()]}
        now_mono = time.monotonic()
        for provider in providers:
            source = raw_targets[provider.name]
            cached = scan_cache.get(provider.name)
            if (
                scan_cache_ttl > 0.0
                and cached is not None
                and provider.name not in reaped_providers
                and (now_mono - cached[0]) < scan_cache_ttl
            ):
                prov_completed, prov_blocked = cached[1], cached[2]
            else:
                prov_completed = set(provider.completed(source))
                prov_blocked = dict(provider.blocked(source)) if provider.blocked else {}
                if scan_cache_ttl > 0.0:
                    scan_cache[provider.name] = (now_mono, prov_completed, prov_blocked)
            completed.update((key(provider,k),m) for k,m in prov_completed)
            if jitter:
                for target in source:
                    tk = key(provider, target.key)
                    wait = jittered_cooldown(cooldown, jitter, tk, last_start.get(tk))
                    if target.key in provider.recent([target], wait):
                        recent.add(tk)
            else:
                recent.update(key(provider,k) for k in provider.recent(source,cooldown))
            if prov_blocked:
                for (raw_key,mode), detail in prov_blocked.items():
                    work = work_key(key(provider,raw_key),mode)
                    if work not in state['blocked_work']:
                        state['blocked_work'][work] = {'blocked_at':iso(),**detail}
                        print(f'blocked {provider.name} {raw_key}: {detail["reason"]}')

        active = len(state['jobs'])
        healthy = [p for p in profiles if p not in state['paused_profiles']]
        cooldowns = active_profile_cooldowns(state)
        if 'profile_cooldowns' in state:
            state['profile_cooldowns'] = cooldowns
        busy = active_profile_ids(state)
        idle, external_busy = [], []
        for profile in healthy:
            if profile not in busy and profile not in cooldowns:
                is_busy = profile_tabs(profile) if profile_busy is None else profile_busy(profile)
                (external_busy if is_busy else idle).append(profile)
        retry_keys = getattr(args, "shallow_retry_keys", frozenset()) if namespace == "shallow" else frozenset()
        # An audited empty-menu retry has already used the shallow worker's
        # one unproductive attempt. Keep explicit and unrelated blocks intact.
        for target in retry_keys:
            if (target, "pickup") not in requested:
                continue
            key_to_retry = work_key(target, "pickup")
            block = state["blocked_work"].get(key_to_retry, {})
            if block.get("reason") == "repeated_unproductive_harvests" and block.get("attempts") == 1:
                del state["blocked_work"][key_to_retry]
        blocked = {pair for pair in requested if work_key(*pair) in state['blocked_work']}
        if not state['jobs'] and requested <= completed:
            print('all requested harvests are complete; stopping')
            if args.run:write_state(args.state,state)
            return 0
        if not state['jobs'] and requested <= completed | blocked:
            print('all remaining requested work is blocked; stopping for manual review')
            if args.run:write_state(args.state,state)
            return 2
        if not state['jobs'] and requested <= completed | blocked | unavailable:
            print(f'ordering unavailable for {len(requested & unavailable)} requested mode(s), '
                  f'{len(blocked)} blocked. Stopping with incomplete captures.')
            if args.run:write_state(args.state,state)
            return 2
        if not healthy and not state['jobs']:
            print('all configured profiles are paused; stopping for manual review')
            if args.run:write_state(args.state,state)
            return 2
        now = utcnow()
        if args.run:
            poll_access(state, args.state)
            challenges.check_route_availability(state, state['providers'], healthy, routes, now)
        for line in challenges.describe(state):
            print(line, flush=True)
        due = now if active < floor else dispatch_due_at(state,now,continuous)
        can_start = active < cap and bool(idle) and now >= due
        deferred = {(delay['target_key'], delay['mode']) for delay in cooldowns.values()}
        deferred.update(pair for pair in requested if pair[0] in recent)
        def profile_filter(tk):
            candidates = eligible_profile_candidates(
                idle, tk, state, routes, rotate=rotate, profile_cooldown=profile_cooldown, now=now,
                restaurant_cooldown_jitter=jitter,
            )
            return challenges.eligible(state, provider_by_key[tk], candidates, routes, now)
        selected = (
            choose_work(
                targets,
                lambda t: t.provider.modes,
                state,
                cooldown,
                rng,
                completed | deferred | unavailable,
                max_per_provider=max_per_provider,
                provider_cooldown=provider_cooldown,
                restaurant_cooldown_jitter=jitter,
                balance_providers=balance_providers,
                shallow_retry_keys=retry_keys,
                eligible_profiles=profile_filter,
                now=now,
            )
            if can_start
            else None
        )
        prov_summary = ' '.join(f'{p}={c}' for p, c in sorted(active_provider_counts(state).items()))
        prov_part = f' [{prov_summary}]' if prov_summary else ''
        print(f"active={active}/{cap}{prov_part} target={args.average_concurrency:g}; idle_profiles={len(idle)}; held_tabs={len(external_busy)}; paused_profiles={len(state['paused_profiles'])}; duration_ema={state['duration_ema_seconds']:.0f}s")
        if selected:
            target, mode = selected
            provider_name = target.provider.name
            hold = state.get("provider_challenges", {}).get(provider_name)
            candidates = profile_filter(target.key)
            headed = challenges.needs_headed_check(state, hold)
            if headed and args.run:
                candidates = challenges.headed_candidates(hold, candidates, profile_tabs)
            if not candidates:
                print('waiting for an available proxy route different from the preceding batch')
            else:
                profile = rng.choice(candidates)
                target_fraction_cfg = getattr(args, 'target_fraction', None)
                if getattr(args, 'shallow', False):
                    mean = eff_fraction = None
                    sampling_desc = 'inventory only'
                elif target_fraction_cfg is not None:
                    eff_fraction = min(1.0, jittered_mean_per_section(target_fraction_cfg, args.mean_per_section_jitter, rng))
                    # Fallback positive mean for opt-in adapters that do not yet accept --target-fraction;
                    # adapters using sampling_cli_flags() still receive the exact eff_fraction.
                    mean = round(max(1.0, eff_fraction * 10.0), 3)
                    sampling_desc = f'target_fraction={eff_fraction:.3g}'
                else:
                    eff_fraction = None
                    mean = jittered_mean_per_section(args.mean_per_section, args.mean_per_section_jitter, rng)
                    sampling_desc = f'mean_per_section={mean:.3g}'
                if getattr(args, 'max_per_section', None) is not None:
                    sampling_desc += f', max_per_section={args.max_per_section}'
                if (getattr(args, 'overlap_rate', 0.0) or 0.0) > 0:
                    sampling_desc += f', overlap_rate={args.overlap_rate:g}'
                output = target.provider.output_path(target.source, mode)
                print(f'next: {target.provider.name} {target.name} ({target.city}), {mode}, profile={profile}, {sampling_desc}, output={output}')
                if args.run:
                    # A worker can signal while we inspect the REST profiles.
                    if poll_access(state, args.state) and profile not in profile_filter(target.key):
                        if args.once:
                            return 0
                        continue
                    deadline = state.get("unattended_until") or state.get("attended_until")
                    if deadline and time.time() >= deadline:
                        # REST profile checks can take us past the supervisor's last poll.
                        return 0
                    context = None
                    if provider_name in access.PROVIDERS and profile_busy is None:
                        context = access.visit_context(args.state, target, mode, profile,
                                                       routes.get(profile), headed=headed)
                        if state.get("unattended_until"):
                            context["unattended"] = True
                        # Assign the comparison group only after ordinary route selection.
                        # Keep the same profile lock, route, failure budget and access holds.
                        sample = state.get("shallow_pacing", {}).get("sample_routes", [])
                        if namespace == "shallow" and not headed and context["route"] in sample:
                            context["fresh_sample"] = rng.randrange(10) == 0
                    state['_launch_sampling'] = {
                        'target_fraction': eff_fraction,
                        'max_per_section': getattr(args, 'max_per_section', None),
                        'overlap_rate': getattr(args, 'overlap_rate', 0.0) or 0.0,
                    }
                    try:
                        with access.launching(context):
                            job = target.provider.launch(profile, target.source, mode, mean, state)
                    finally:
                        state.pop('_launch_sampling', None)
                    job.update(provider=target.provider.name, target_key=target.key, target_name=target.name, proxy_route_id=routes.get(profile))
                    challenges.started(state, job, context)
                    if eff_fraction is not None:
                        job['target_fraction'] = eff_fraction
                        job['configured_target_fraction'] = target_fraction_cfg
                    if getattr(args, 'max_per_section', None) is not None:
                        job['max_per_section'] = args.max_per_section
                    if (getattr(args, 'overlap_rate', 0.0) or 0.0) > 0:
                        job['overlap_rate'] = args.overlap_rate
                    print(f"launched {job['job_id']} (pid {job['pid']})")
                interval = 0 if continuous else exponential_interval_seconds(float(state['duration_ema_seconds']),args.average_concurrency,rng)
                state['next_dispatch_at'] = iso(now + dt.timedelta(seconds=interval))
        elif active >= cap:
            print('at concurrency cap; waiting for a worker to finish')
        elif cooldowns and (not idle or can_start):
            print(f"waiting for available work and profiles; earliest retry at {min(d['retry_at'] for d in cooldowns.values())}")
        elif not idle:
            print('no available profile: tabs open or profiles already assigned')
        elif not can_start:
            print(f'next dispatch eligible at {iso(due)}')
        elif state.get("provider_challenges"):
            print("Waiting for eligible work. Provider holds shown above.")
        else:
            print(f'no restaurant is eligible under the per-restaurant cooldown ({len(requested-completed-blocked)} mode(s) remain incomplete)')
        if args.run:write_state(args.state,state)
        if args.once:return 0
        wait_for_poll(args, state)
