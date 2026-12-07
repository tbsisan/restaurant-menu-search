#!/usr/bin/env python3
"""Shared dispatch loop and supervision for resumable menu-harvest workers.

Providers keep their own menu discovery, per-item collection, artifact schema,
and worker command.  This module owns only the operational concerns shared by
those workers: profile availability, persistent supervisor state, stochastic
dispatch timing, restaurant-wide cooldowns, and circuit breaking after a
worker makes no progress.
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
from camoufox_rest_health import is_official_backend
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


def profile_tabs(profile_id: str, *, server: str = DEFAULT_CAMOUFOX_REST_SERVER) -> list[dict[str, Any]]:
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


def reap_jobs(state: dict[str, Any], *, ema_alpha: float, max_unproductive_attempts: int) -> list[str]:
    """Move completed worker records into history and enforce health guards."""
    messages: list[str] = []
    for job_id, job in list(state["jobs"].items()):
        done = job_done(job)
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
        if done and not unproductive and isinstance(done.get('retry_at'), str):
            retry_at = parse_iso(done['retry_at'])
            if retry_at and retry_at.utcoffset() is not None:
                job['retry_at'] = iso(retry_at.astimezone(dt.timezone.utc))
                job['status'] = 'retry_scheduled'
                state.setdefault('profile_cooldowns', {})[job['profile_id']] = {
                    'retry_at': job['retry_at'], 'target_key': job_target_key(job),
                    'mode': job['mode'], 'job_id': job_id}
        target_failure = done.get('target_failure') if done else None
        if isinstance(target_failure, dict) and isinstance(target_failure.get('reason'), str):
            # A provider can identify bad source data/local evidence without
            # blaming the assigned browser profile. The work key comes from
            # this registered job, never from worker-controlled receipt keys.
            state['blocked_work'][work_key(job_target_key(job), str(job['mode']))] = {
                'blocked_at':iso(finished_at), 'reason':target_failure['reason'], 'job_id':job_id}
        if unproductive:
            state["paused_profiles"][job["profile_id"]] = {
                "paused_at": iso(finished_at),
                "reason": "worker_returned_no_new_successes" if exit_code == 0 else "worker_nonzero_exit",
                "job_id": job_id,
                "restaurant": job_target_name(job),
                "mode": job["mode"],
            }
            key = work_key(job_target_key(job), str(job["mode"]))
            attempts = int(state["unproductive_attempts"].get(key, 0)) + 1
            state["unproductive_attempts"][key] = attempts
            if attempts >= max_unproductive_attempts:
                state["blocked_work"][key] = {
                    "blocked_at": iso(finished_at),
                    "attempts": attempts,
                    "reason": "repeated_unproductive_harvests",
                }
        state["history"].append(job)
        del state["jobs"][job_id]
        messages.append(f"reaped {job_target_name(job)} ({job['mode']}): {job['status']}")
    state["history"] = state["history"][-500:]
    return messages


def active_profile_ids(state: dict[str, Any]) -> set[str]:
    return {str(job["profile_id"]) for job in state["jobs"].values()}


def active_target_keys(state: dict[str, Any]) -> set[str]:
    return {job_target_key(job) for job in state["jobs"].values()}


def recently_used_target_keys(state: dict[str, Any], cooldown: dt.timedelta) -> set[str]:
    cutoff = utcnow() - cooldown
    records = list(state["history"]) + list(state["jobs"].values())
    return {
        job_target_key(job)
        for job in records
        if (started_at := parse_iso(job.get("started_at"))) and started_at >= cutoff
    }


def choose_work(
    targets: list[Any],
    modes: tuple[str, ...] | Callable[[Any], tuple[str, ...]],
    state: dict[str, Any],
    cooldown: dt.timedelta,
    rng: random.Random,
    completed: set[tuple[str, str]] | None = None,
) -> tuple[Any, str] | None:
    """Choose an eligible target/mode pair without platform-specific fields."""
    busy = active_target_keys(state)
    recent = recently_used_target_keys(state, cooldown)
    completed = completed or set()
    blocked = set(state.get("blocked_work", {}))
    choices = [
        (target, mode) for target in targets for mode in (modes(target) if callable(modes) else modes)
        if target.key not in busy and target.key not in recent
        and (target.key, mode) not in completed
        and work_key(target.key, mode) not in blocked
    ]
    return rng.choice(choices) if choices else None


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


def dispatch_due_at(state, now, continuous):
    return now if continuous else (parse_iso(state.get("next_dispatch_at")) or now)


def jittered_mean_per_section(mean, jitter, rng):
    return mean if jitter == 0 else mean * rng.uniform(1 - jitter, 1 + jitter)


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


def validate_dispatch_args(args):
    if not args.status:
        if args.mean_per_section is None or not math.isfinite(args.mean_per_section) or args.mean_per_section <= 0:
            raise SystemExit("--mean-per-section must be greater than zero")
        if args.average_concurrency is None or not math.isfinite(args.average_concurrency) or args.average_concurrency <= 0:
            raise SystemExit("--average-concurrency must be greater than zero")
        minimum = getattr(args,'min_concurrency',None)
        maximum = getattr(args,'max_concurrency',None)
        if minimum is not None and not 0 <= minimum <= args.average_concurrency:
            raise SystemExit("--min-concurrency must be between zero and the average")
        if maximum is not None and maximum < math.ceil(args.average_concurrency):
            raise SystemExit("--max-concurrency must be at least the rounded-up average")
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
        profiles = profile_ids(args.profile_map, args.profile_id, prefix='doordash-warmup-')
        validate_dispatch_routes(args, profiles)
    if args.run and not args.status and profile_busy is None and not is_official_backend(DEFAULT_CAMOUFOX_REST_SERVER):
        raise RuntimeError('Camoufox REST with backend official-camoufox is required at http://localhost:9377; start camoufox-rest --headful or camoufox-rest')
    mutating = args.run or bool(args.unpause_profile) or args.clear_blocked_work
    with scheduler_lock(args.state, mutating):
        return _dispatch_loop(args, providers, namespaced=namespaced, profile_busy=profile_busy)


def _dispatch_loop(args, providers, *, namespaced, profile_busy=None):
    state = read_state(args.state)
    changed = False
    for profile in args.unpause_profile or []:
        if state['paused_profiles'].pop(profile, None) is not None:
            changed = True
            print(f'unpaused profile {profile}')
    if args.clear_blocked_work and state['blocked_work']:
        state['blocked_work'] = {}
        state['unproductive_attempts'] = {}
        changed = True
        print('cleared blocked work')
    if changed:
        write_state(args.state, state)
    if args.status:
        for job in state['jobs'].values():
            print(f"running  {job['profile_id']:<42} {job_target_name(job)} ({job['mode']})")
        for profile, detail in state['paused_profiles'].items():
            print(f"paused   {profile:<42} {detail.get('reason','unknown')}")
        for profile, detail in active_profile_cooldowns(state).items():
            print(f"cooldown {profile:<42} retry eligible at {detail['retry_at']}")
        print(f"active={len(state['jobs'])}; paused={len(state['paused_profiles'])}; blocked={len(state['blocked_work'])}; duration_ema={state['duration_ema_seconds']:.0f}s")
        return 0

    namespace = 'provider' if namespaced else 'legacy'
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
    profiles = profile_ids(args.profile_map, args.profile_id, prefix='doordash-warmup-')
    routes = {}
    if args.profile_map.exists():
        routes = {p['profile_id']:p['route_id'] for p in json.loads(args.profile_map.read_text())['profiles'] if p.get('profile_id') and p.get('route_id')}
    rotate = getattr(args,'rotate_proxies',False)
    continuous = getattr(args,'continuous',False)
    if rotate and len({routes.get(p) for p in profiles} - {None}) < 2:
        raise ValueError('--rotate-proxies requires at least two distinct mapped proxy routes')
    rng = random.Random(args.random_seed)
    cooldown = dt.timedelta(hours=args.same_restaurant_cooldown_hours)
    cap = getattr(args,'max_concurrency',None) or math.ceil(args.average_concurrency)
    floor = getattr(args,'min_concurrency',None) or 0
    requested = {(t.key,mode) for t in targets for mode in t.provider.modes}

    while True:
        for message in reap_jobs(state,ema_alpha=args.duration_ema_alpha,max_unproductive_attempts=args.max_unproductive_attempts):
            print(message)
        completed, recent = set(), set()
        for provider in providers:
            source = raw_targets[provider.name]
            completed.update((key(provider,k),m) for k,m in provider.completed(source))
            recent.update(key(provider,k) for k in provider.recent(source,cooldown))
            if provider.blocked:
                for (raw_key,mode), detail in provider.blocked(source).items():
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
        blocked = {pair for pair in requested if work_key(*pair) in state['blocked_work']}
        if not state['jobs'] and requested <= completed:
            print('all requested harvests are complete; stopping')
            if args.run:write_state(args.state,state)
            return 0
        if not state['jobs'] and requested <= completed | blocked:
            print('all remaining requested work is blocked; stopping for manual review')
            if args.run:write_state(args.state,state)
            return 2
        if not healthy and not state['jobs']:
            print('all configured profiles are paused; stopping for manual review')
            if args.run:write_state(args.state,state)
            return 2
        now = utcnow()
        due = now if active < floor else dispatch_due_at(state,now,continuous)
        can_start = active < cap and bool(idle) and now >= due
        selection_state = state
        if recent:
            selection_state = {**state,'history':list(state['history']) + [{'target_key':k,'started_at':iso()} for k in recent]}
        deferred = {(delay['target_key'], delay['mode']) for delay in cooldowns.values()}
        selected = choose_work(targets,lambda t:t.provider.modes,selection_state,cooldown,rng,completed | deferred) if can_start else None
        print(f"active={active}/{cap} target={args.average_concurrency:g}; idle_profiles={len(idle)}; held_tabs={len(external_busy)}; paused_profiles={len(state['paused_profiles'])}; duration_ema={state['duration_ema_seconds']:.0f}s")
        if selected:
            target, mode = selected
            candidates = rotating_profile_candidates(idle,target.key,state,routes) if rotate else idle
            if not candidates:
                print('waiting for an available proxy route different from the preceding batch')
            else:
                profile = rng.choice(candidates)
                mean = jittered_mean_per_section(args.mean_per_section,args.mean_per_section_jitter,rng)
                output = target.provider.output_path(target.source,mode)
                print(f'next: {target.provider.name} {target.name} ({target.city}), {mode}, profile={profile}, mean_per_section={mean:.3g}, output={output}')
                if args.run:
                    job = target.provider.launch(profile,target.source,mode,mean,state)
                    job.update(provider=target.provider.name,target_key=target.key,target_name=target.name,proxy_route_id=routes.get(profile))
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
        else:
            print(f'no restaurant is eligible under the per-restaurant cooldown ({len(requested-completed-blocked)} mode(s) remain incomplete)')
        if args.run:write_state(args.state,state)
        if args.once:return 0
        time.sleep(args.poll_seconds)
