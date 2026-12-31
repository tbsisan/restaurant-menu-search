"""Provider holds, including profile-only holds during unattended batches.

Only the scheduler mutates these records. Workers publish observations even
when the scheduler is between polls or was launched with --once.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import requests

import menu_challenge_watch as access

COOLDOWN = dt.timedelta(minutes=access.PROVIDER_COOLDOWN_MINUTES)


def holds(state):
    return state.setdefault("provider_challenges", {})


def describe(state):
    for name, hold in state.get("provider_challenges", {}).items():
        phase = hold["phase"]
        if phase == "profiles":
            yield f"{name} active with paused profiles: {', '.join(hold['profiles'])}"
            continue
        detail = {"cooldown": f"next headed check eligible at {hold['until']}",
                  "manual": f"needs --resume-provider {name}", "checking": "headed check running"}
        yield f"{name} {phase} ({hold['reason']}) routes={','.join(hold['routes'])} {detail[phase]}"


def pending_check(state, provider):
    return any(job.get("provider") == provider
               and (job.get("access_event") or {}).get("event") in ("detected", "changed")
               for job in state["jobs"].values())


def needs_headed_check(state, hold):
    return bool(hold and hold["phase"] == "cooldown" and not state.get("unattended_until"))


def remaining_profiles(hold, profiles, routes):
    return [p for p in profiles if p not in hold.get("profiles", ())
            and routes.get(p) and routes[p] not in hold["routes"]]


def eligible(state, provider, profiles, routes, now):
    # The existing job can finish its wait. Never start a second visit in that window.
    if pending_check(state, provider):
        return []
    hold = state.get("provider_challenges", {}).get(provider)
    if not hold:
        return profiles
    if hold["phase"] == "profiles":
        return remaining_profiles(hold, profiles, routes)
    if (not needs_headed_check(state, hold) or now < dt.datetime.fromisoformat(hold["until"])
            or any(j.get("provider") == provider for j in state["jobs"].values())):
        return []
    return remaining_profiles(hold, profiles, routes)


def check_route_availability(state, providers, profiles, routes, now):
    """A single-route run needs an operator instead of waiting forever."""
    for name, hold in state.get("provider_challenges", {}).items():
        due = hold["phase"] == "profiles" or (
            needs_headed_check(state, hold) and now >= dt.datetime.fromisoformat(hold["until"]))
        if name in providers and due and not remaining_profiles(hold, profiles, routes):
            pause(hold, hold["context"], "no_alternate_route", alert=True)


def pause(hold, context, reason, *, alert=False):
    hold.update(phase="manual", reason=reason, context=context)
    access.journal(context, "provider_paused", reason=reason, routes=hold["routes"], cycle=hold["cycle"])
    message = f"{context['provider']} paused for review ({reason}). Use --resume-provider {context['provider']}."
    print(message, flush=True)
    if alert:
        access.notify(context, message)


def observe(state, job):
    """Record a worker event before reaping, including one still in cleanup."""
    ctx = job.get("access")
    if not ctx:
        return False
    row = access.latest(ctx)
    if not row or job.get("access_event") == row:
        return False
    job["access_event"] = row
    event, provider = row["event"], ctx["provider"]
    if event != "page_seen":
        print(f"Access {event} · {provider} · {ctx['restaurant']} · {ctx['route']}/{ctx['profile']} "
              f"{row.get('kind', '')} {row.get('wait_s', '')}", flush=True)
    if event not in access.TERMINAL:
        return True
    until = dt.datetime.fromisoformat(row["at"]) + COOLDOWN
    hold = holds(state).setdefault(provider, {
        "phase": "cooldown", "cycle": ctx["visit"], "context": ctx,
        "routes": [], "until": until.isoformat(), "reason": event,
    })
    if ctx["route"] and ctx["route"] not in hold["routes"]:
        hold["routes"].append(ctx["route"])
    if hold["phase"] == "manual":
        # A late worker cannot downgrade an existing operator hold.
        return True
    if ctx["headed"] or event != "unresolved" or not ctx["route"]:
        pause(hold, ctx, event)
    elif state.get("unattended_until"):
        # Keep every affected pair out of normal dispatch, even after a clear
        # visit ends the streak. A duplicate signal isn't a second profile.
        profiles = hold.setdefault("profiles", [])
        if ctx["profile"] not in profiles:
            profiles.append(ctx["profile"])
        previous = hold.get("last_timeout")
        hold.update(phase="profiles", cycle=ctx["visit"], context=ctx,
                    last_timeout=ctx["profile"], timeout_at=row["at"])
        access.journal(ctx, "profile_held", cycle=hold["cycle"], held_count=len(profiles))
        if previous and previous != ctx["profile"]:
            pause(hold, ctx, "consecutive_challenges", alert=True)
    else:
        if hold["phase"] == "profiles":
            hold.update(phase="cooldown", cycle=ctx["visit"], context=ctx, until=until.isoformat())
        # Overlapping jobs can fail in the same incident. Don't reset the
        # deadline or count those as a second, supervised check.
        access.journal(ctx, "route_held", routes=hold["routes"], cycle=hold["cycle"])
        if hold["cycle"] == ctx["visit"]:
            access.journal(ctx, "provider_cooldown", until=hold["until"], cycle=hold["cycle"])
            print(f"{provider} cooling down until {hold['until']}", flush=True)
    return True


def release(state, provider, context, reason):
    hold = holds(state).pop(provider)
    access.journal(context, "provider_released", reason=reason, routes=hold["routes"], cycle=hold["cycle"])
    print(f"{provider} resumed ({reason}). Released {', '.join(hold['routes'])}.", flush=True)


def started(state, job, context):
    if not context:
        return
    job["access"] = context
    access.journal(context, "launched", filename="launches.jsonl", job_id=job["job_id"],
                   started_at=job["started_at"])
    if context["headed"]:
        hold = holds(state)[context["provider"]]
        hold.update(phase="checking", trial=context["visit"])
        access.journal(context, "headed_check_started", cycle=hold["cycle"], routes=hold["routes"])


def finish(state, job, duration, *, persist=True):
    ctx = job.get("access")
    if not ctx:
        return False
    event = job.get("access_event", {}).get("event")
    failed = event in access.TERMINAL
    if failed:
        job["status"] = access.failure_kind(event)
        job["failure_scope"] = "provider_access"
        job["worker_metrics"] = {**(job.get("worker_metrics") or {}), "failure_kind": job["status"]}
    if not persist:
        return failed
    provider = ctx["provider"]
    hold = holds(state).get(provider)
    if (hold and hold["phase"] == "profiles" and hold.get("last_timeout")
            and event in ("page_seen", "cleared")
            and job["access_event"]["at"] >= hold["timeout_at"]):
        # Only a completed visit with positive access evidence breaks the
        # streak. An older overlapping visit may finish late.
        hold.pop("last_timeout")
        access.journal(ctx, "challenge_streak_reset", cycle=hold["cycle"])
    if (hold and hold["phase"] == "checking" and hold["trial"] == ctx["visit"]):
        if event in ("headed_page_clear", "cleared"):
            release(state, provider, ctx, "headed_" + ("auto_clear" if event == "cleared" else "clear"))
        else:
            pause(hold, ctx, "headed_check_inconclusive", alert=True)
    access.journal(ctx, "visit_finished", job_id=job["job_id"], outcome=job["status"],
                   observation=event, duration_s=duration)
    return failed


def request_resume(state, provider):
    """An operator request is only valid for the incident they saw."""
    hold = holds(state).get(provider)
    if not hold or hold["phase"] not in ("manual", "profiles"):
        raise ValueError(f"{provider} is not paused for manual review")
    path = Path(hold["context"]["directory"]) / f"resume-{provider}.json"
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps({"cycle": hold["cycle"], "phase": hold["phase"]}))
    temporary.replace(path)


def apply_resumes(state):
    changed = False
    for provider, hold in list(holds(state).items()):
        if hold["phase"] not in ("manual", "profiles"):
            continue
        context = hold["context"]
        path = Path(context["directory"]) / f"resume-{provider}.json"
        if path.exists():
            request = json.loads(path.read_text())
            if request.get("cycle") == hold["cycle"] and request.get("phase", "manual") == hold["phase"]:
                release(state, provider, context, "operator")
                changed = True
            path.unlink(missing_ok=True)
    return changed


def headed_health():
    try:
        response = requests.get(access.HEADED + "/health", timeout=2)
    except requests.ConnectionError:
        return None
    response.raise_for_status()
    data = response.json()
    if data.get("backend") != "official-camoufox" or data.get("headless") is not False:
        raise RuntimeError("Headed review requires a separate official headed Camoufox service")
    return data


def ensure_headed():
    """Use a distinct profile store so an operator can inspect held tabs."""
    health = headed_health()
    if health:
        return health
    executable = shutil.which("camoufox-rest")
    if not executable or not os.environ.get("DISPLAY"):
        raise RuntimeError("Headed check requires camoufox-rest and DISPLAY")
    command = ["systemd-run", "--user", "--quiet", "--collect", "--unit=restaurant-menu-headed-review",
               "--setenv=GDK_BACKEND=x11", "--setenv=MOZ_ENABLE_WAYLAND=0",
               "--property=UnsetEnvironment=WAYLAND_DISPLAY"]
    command.extend(f"--setenv={k}={os.environ[k]}" for k in ("DISPLAY", "XAUTHORITY") if k in os.environ)
    subprocess.run([*command, executable, "--headful", "--port", access.HEADED.rsplit(":", 1)[1],
                    "--data-dir", str(Path.home()/".local/share/camoufox-rest-menu-review"),
                    "--max-sessions", "2"], check=True, timeout=10)
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        health = headed_health()
        if health:
            return health
        time.sleep(.25)
    raise RuntimeError("Headed service did not become ready")


def headed_candidates(hold, candidates, profile_tabs):
    try:
        health = ensure_headed()
        if health["sessions"] >= health["maxSessions"]:
            print("Waiting for a free headed session. Review tabs left open.", flush=True)
            return []
        # Only inspect as many profiles as needed. Never take over an open tab.
        for profile in candidates:
            if not profile_tabs(profile, server=access.HEADED):
                return [profile]
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Headed browser unavailable: {exc}", flush=True)
        pause(hold, hold["context"], "headed_service_unavailable", alert=True)
    return []
