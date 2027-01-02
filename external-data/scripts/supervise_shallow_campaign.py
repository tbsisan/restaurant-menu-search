"""Supervise a frozen shallow campaign. Default to an offline projection."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import hashlib
import json
import math
from pathlib import Path
import sqlite3
from statistics import median
import sys
import time

import menu_challenge_policy as policy
from menu_capture_storage import atomic_json, atomic_write
import menu_harvest_orchestrator_core as core
import shallow_catalog as catalog
from plan_shallow_pilot import QUOTAS
from shallow_batches import (Campaign, DEFAULT_SIZE, MAX_SIZE, STAGES, challenge_retries,
                             control_retries, coverage, preview, menu_retries, menu_retry_offsets)
from shallow_harvest import LOOKAHEAD_PROVIDERS, load_targets
import supervise_shallow as pilot

# Keep the safety state across independent audit ledgers. Never carry a PID,
# a finished-job history or listing-specific retry budgets into a fresh roster.
CARRY = ("provider_challenges", "paused_profiles", "profile_cooldowns",
         "duration_ema_seconds", "next_dispatch_at", "provider_due")


def read(path):
    return json.loads(path.read_text())


def checked_pacing(settings):
    keys = {"spacing_seconds", "provider_spacing_seconds", "job_cycle", "overlap", "sample_routes"}
    if not isinstance(settings, dict) or settings.keys() - keys:
        raise ValueError("Unknown pacing settings")
    spacing = settings.get("spacing_seconds")
    cycle = settings.get("job_cycle")
    overrides = settings.get("provider_spacing_seconds", {})
    if not isinstance(overrides, dict) or overrides.keys() - QUOTAS.keys():
        raise ValueError("Expected provider_spacing_seconds keyed by shallow provider")
    for bounds in (spacing, *overrides.values()):
        if not (isinstance(bounds, list) and len(bounds) == 2
                and all(type(n) is int for n in bounds) and 0 < bounds[0] <= bounds[1] < 900):
            raise ValueError("Specify spacing_seconds as [minimum, maximum] below the idle limit")
    if not isinstance(cycle, list) or not cycle or not all(type(n) is int and 1 <= n <= 7 for n in cycle):
        raise ValueError("Specify job_cycle as a list of job caps between 1 and 7")
    for key in ("overlap", "sample_routes"):
        entries = settings.get(key, [])
        if not isinstance(entries, list) or not all(isinstance(x, str) and x for x in entries):
            raise ValueError(f"Invalid {key}")
    if set(settings.get("overlap", [])) - {"doordash", "grubhub", "toast", "ubereats"}:
        raise ValueError("Overlap is supported only for DoorDash, Grubhub, Toast and Uber Eats")
    return settings


def directory(root, number):
    return root / f"batch-{number:04d}"


def state_path(batch):
    return batch / "shallow/state.json"


def fingerprint(conn, limit=None):
    """Detect replacing, rolling back or appending to a catalog behind a campaign."""
    digest = hashlib.sha256()
    count = 0
    for row in conn.execute("SELECT id,identity,canonical_id,listing_key,status FROM visits ORDER BY id LIMIT ?",
                            (-1 if limit is None else limit,)):
        digest.update(json.dumps(tuple(row), separators=(",", ":")).encode())
        count += 1
    return dict(rows=count, sha256=digest.hexdigest())


def check_catalog(conn, checkpoint):
    saved = checkpoint["catalog"]
    if saved != fingerprint(conn, saved["rows"]):
        raise ValueError("Catalog history differs from campaign checkpoint")
    # A crash after COMMIT but before the checkpoint can leave exactly the
    # audited batch appended. finish_batch replays the idempotent import.
    extra = list(conn.execute("SELECT listing_key FROM visits ORDER BY id LIMIT -1 OFFSET ?", (saved["rows"],)))
    if extra:
        active = checkpoint["active"]
        allowed = set(active["keys"]) if active else set()
        if any(row["listing_key"] not in allowed for row in extra):
            raise ValueError("Unexpected visits added to campaign catalog")
    return len(extra)


def checkpoint_for(root, plan, db, conn):
    path = root / "campaign.json"
    identity = dict(version=1, plan=plan.digest, database=str(db.resolve()))
    if path.exists():
        cp = read(path)
        if any(cp.get(k) != v for k, v in identity.items()):
            raise ValueError("Campaign plan or catalog changed")
        return cp
    if any(root.glob("batch-*")):
        raise ValueError("Existing batches without a campaign checkpoint")
    cp = dict(**identity, catalog=fingerprint(conn), active=None, batches=[], seconds={})
    atomic_json(path, cp)
    return cp


def previous_state(root, cp):
    if not cp["batches"]:
        return core.default_state()
    path = state_path(directory(root, len(cp["batches"])))
    if not path.is_file() or core.read_state(path)["jobs"]:
        raise ValueError("Previous safety state missing or still active")
    return pilot.refresh(path)


def prepare(root, cp, group, state, *, controls=frozenset(), challenges=None, menu_repeats=None,
            unattended_minutes=None, attended_minutes=None):
    number = len(cp["batches"]) + 1
    batch = directory(root, number)
    data = "".join(json.dumps(t, sort_keys=True, ensure_ascii=False) + "\n" for t in group.targets).encode()
    # No dispatch can happen before campaign.json points to this batch.
    # An interrupted preparation with no launches is safe to reconstruct.
    if batch.exists() and ((batch / "control.json").exists() or (batch / "result.json").exists()
                           or any((batch / "shallow").glob("*/*/attempts/*"))):
        raise ValueError("Unexpected work outside the campaign checkpoint")
    batch.mkdir(mode=0o700, exist_ok=True)
    atomic_write(batch / "pickup.jsonl", data)
    initial = core.default_state()
    initial.update({k: state[k] for k in CARRY if k in state})
    challenges = challenges or {}
    # Count prior visits once, even when this batch is resumed. A first
    # timeout on a control or stall retry has already used one extra visit.
    menu_repeats = menu_repeats or {}
    carried = dict.fromkeys(controls, 1) | challenges | menu_repeats
    offsets = {t["provider"] + ":" + t["canonical_id"]: carried[t["listing_key"]]
               for t in group.targets if t["listing_key"] in carried}
    initial["shallow_retry_offsets"] = offsets
    initial["shallow_menu_retry_keys"] = [
        t["provider"] + ":" + t["canonical_id"] for t in group.targets if t["listing_key"] in menu_repeats
    ]
    initial["shallow_challenge_keys"] = [
        t["provider"] + ":" + t["canonical_id"] for t in group.targets if t["listing_key"] in challenges
    ]
    if group.fallbacks:
        initial["shallow_priority"] = [
            t["provider"] + ":" + t["canonical_id"] for t in group.targets if t["listing_key"] not in challenges
        ][:group.fallbacks]
    if cp.get("pacing"):
        initial["shallow_pacing"] = cp["pacing"]
    if unattended_minutes:
        initial["unattended_until"] = time.time() + unattended_minutes * 60
    elif attended_minutes:
        initial["attended_until"] = time.time() + attended_minutes * 60
    atomic_json(state_path(batch), initial)
    keys = [t["listing_key"] for t in group.targets]
    cp["active"] = dict(number=number, phase=group.phase,
                        shallow_retry_offsets=offsets,
                        fallbacks=group.fallbacks, reassigned=group.reassigned,
                        control_retries=[k for k in keys if k in controls],
                        menu_retries=[k for k in keys if k in menu_repeats],
                        challenge_retries=[k for k in keys if k in challenges],
                        keys=keys,
                        sha256=hashlib.sha256(data).hexdigest())
    if unattended_minutes:
        cp["active"].update(unattended_minutes=unattended_minutes,
                            unattended_until=initial["unattended_until"])
    elif attended_minutes:
        cp["active"].update(attended_minutes=attended_minutes, attended_until=initial["attended_until"])
    atomic_json(root / "campaign.json", cp)


def verify_batch(batch, active, plan):
    manifest = batch / "pickup.jsonl"
    if not state_path(batch).is_file() or hashlib.sha256(manifest.read_bytes()).hexdigest() != active["sha256"]:
        raise ValueError("Missing batch state or changed batch roster")
    rows = [t.row for t in load_targets(manifest)]
    if rows != [plan.listings[k] for k in active["keys"]]:
        raise ValueError("Batch targets differ from frozen campaign")
    return {t["provider"] + ":" + t["canonical_id"]: t for t in rows}


def finish_batch(root, cp, conn, sealed, roster):
    active = cp["active"]
    batch = directory(root, active["number"])
    result = read(batch / "result.json")
    state = core.read_state(state_path(batch))
    last_job = {job["target_key"]: job["job_id"] for job in state["history"]}
    if (state["jobs"] or result["errors"] or result["report_code"]
            or result["planned"] != len(roster)
            or state.get("shallow_retry_offsets") != active.get("shallow_retry_offsets")
            or (not result["stopped"] and not result["deferred"] and last_job.keys() != roster.keys())):
        raise ValueError("Batch incomplete or failed audit")
    checked = {}
    errors = pilot.audit(batch, state, roster, checked)
    if errors or Counter(r["result"] for r in checked.values()) != result["counts"]:
        raise ValueError(f"Worker audit failed: {errors or 'outcome totals differ'}")
    if not (result["stopped"] or result["deferred"]) and pilot.live_retries(state, checked):
        raise ValueError("Batch finished with pending retries")
    if any(h["phase"] == "checking" for h in state.get("provider_challenges", {}).values()):
        raise ValueError("Unfinished headed check")
    outcomes, durations, visited = Counter(), defaultdict(list), set()
    retried, menu_visits = [], []
    next_menu_retry = set(active.get("menu_retries", []))
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        check_catalog(conn, cp)
        for job in state["history"]:
            t = roster[job["target_key"]]
            if t["listing_key"] in next_menu_retry:
                menu_visits.append(t["listing_key"])
                next_menu_retry.remove(t["listing_key"])
            elif t["listing_key"] in visited or t["listing_key"] in active.get("challenge_retries", []):
                retried.append(t["listing_key"])
            if checked[job["job_id"]].get("empty_stall"):
                next_menu_retry.add(t["listing_key"])
            visited.add(t["listing_key"])
            expected = batch / "shallow" / t["provider"] / t["canonical_id"] / "attempts" / job["job_id"]
            if Path(job["done_file"]) != expected / "result.json":
                raise ValueError("Receipt does not belong to this batch")
            status = catalog.ingest(conn, batch / "shallow", t, sealed, attempt_id=job["job_id"],
                                    superseded=job["job_id"] != last_job[job["target_key"]])
            receipt = core.job_done(job)
            if (status == "pending" or (status != receipt["status"] and
                    (status, receipt["status"]) != ("partial", "incomplete"))):
                raise ValueError(f"Inventory and receipt disagree for {job['job_id']}")
            outcomes[status] += 1
            elapsed = receipt.get("duration_seconds")
            if status in catalog.SEARCHABLE and elapsed and math.isfinite(elapsed) and elapsed > 0:
                durations[t["provider"]].append(elapsed)
        saved = fingerprint(conn)
        if saved["rows"] != cp["catalog"]["rows"] + len(checked):
            raise ValueError("Catalog visit count disagrees with audited jobs")
    # The catalog transaction commits first. A repeat after a crash uses
    # the exact same roster, receipts and unique visit identities.
    cp["seconds"].update({p: median(times) for p, times in durations.items()})
    cp["batches"].append(dict(number=active["number"], phase=active["phase"], planned=len(roster),
                              lookahead=cp.get("lookahead", False),
                              sha256=active["sha256"], fallbacks=active["fallbacks"],
                              reassigned=active["reassigned"], visits=len(checked),
                              control_retries=[k for k in active.get("control_retries", []) if k in visited],
                              menu_retries=menu_visits,
                              challenge_retries=retried,
                              outcomes=dict(outcomes), finished=result["finished"],
                              stopped=result["stopped"], deferred=result["deferred"]))
    if "unattended_until" in active:
        cp["batches"][-1].update(unattended_until=active["unattended_until"],
                                 unattended_minutes=active["unattended_minutes"])
    elif "attended_until" in active:
        cp["batches"][-1].update(attended_until=active["attended_until"], attended_minutes=active["attended_minutes"])
    cp.update(active=None, catalog=saved)
    atomic_json(root / "campaign.json", cp)
    return result["stopped"]


def request_resume(root, provider):
    """Queue the existing incident-specific operator signal. Never launch a worker."""
    cp = read(root / "campaign.json")
    number = cp["active"]["number"] if cp["active"] else len(cp["batches"])
    policy.request_resume(core.read_state(state_path(directory(root, number))), provider)
    print(f"Requested {provider} resume on the next supervisor poll.")


def run_batches(root, cp, plan, conn, sealed, through, size, max_batches, *, lookahead=None,
                pacing=None, last_batch=None, unattended_minutes=None, attended_minutes=None):
    if last_batch is not None and len(cp["batches"]) >= last_batch:
        return 0
    if attended_minutes and unattended_minutes:
        raise ValueError("Choose one attendance mode")
    if cp["active"]:
        saved = cp["active"].get("unattended_minutes")
        attended = cp["active"].get("attended_minutes")
        if ((unattended_minutes is not None and unattended_minutes != saved)
                or (attended_minutes is not None and attended_minutes != attended)):
            raise ValueError("Cannot change unattended mode or extend an unfinished batch")
        unattended_minutes = saved
        attended_minutes = attended
    if (unattended_minutes or attended_minutes) and last_batch != len(cp["batches"]) + 1:
        raise ValueError("Set --last-batch to the timed batch number to bound service restarts")
    if pacing is None:
        pacing = cp.get("pacing")
    if cp["active"] and cp.get("pacing") != pacing:
        raise ValueError("Cannot change pacing within an unfinished batch")
    if cp["active"] and STAGES.index(cp["active"]["phase"]) > STAGES.index(through):
        raise ValueError("Requested scope excludes the unfinished batch")
    if lookahead is None:
        lookahead = cp.get("lookahead", False)
    if cp["active"] and cp.get("lookahead", False) != lookahead:
        raise ValueError("Cannot change lookahead within an unfinished batch")
    if cp.get("through") != through or cp.get("lookahead") != lookahead or cp.get("pacing") != pacing:
        check_catalog(conn, cp)
        cp["through"] = through
        cp["lookahead"] = lookahead
        cp["pacing"] = pacing
        atomic_json(root / "campaign.json", cp)
    completed = 0
    while True:
        extra = check_catalog(conn, cp)
        if not cp["active"]:
            if (root / "STOP").exists():
                pilot.notify(root, "Campaign stopped by operator")
                return 2
            state = previous_state(root, cp)
            # Leave pending attended checks for the next attended batch.
            holds = {p for p, h in state.get("provider_challenges", {}).items()
                     if h["phase"] == "manual" or (unattended_minutes and h["phase"] == "cooldown")}
            seen, covered = coverage(conn)
            controls = control_retries(conn, plan)
            challenges = challenge_retries(conn, plan)
            menu_repeats = menu_retry_offsets(conn, plan)
            group = plan.select(seen, covered, holds, through, size, cp["seconds"],
                                requeue=controls, challenges=challenges, menu_repeats=menu_repeats)
            if not group.targets:
                if group.held:
                    pilot.notify(root, "Remaining work requires provider review. Held providers " +
                                 ", ".join(sorted(holds)))
                    return 2
                phases = ("breadth",) if through == "breadth" else ("breadth", "branches")
                missing = sum(cid not in covered for phase in phases for cid in plan.primary[phase])
                pilot.notify(root, f"Finished through {through}. {len(covered)} searchable locations in catalog. "
                             f"{missing} queued locations have exhausted their providers without a menu.")
                return 0
            prepare(root, cp, group, state, controls=controls, challenges=challenges, menu_repeats=menu_repeats,
                    unattended_minutes=unattended_minutes, attended_minutes=attended_minutes)
        active = cp["active"]
        if active["number"] != len(cp["batches"]) + 1:
            raise ValueError("Batch number differs from checkpoint history")
        batch = directory(root, active["number"])
        with core.scheduler_lock(batch / "supervisor", True):
            roster = verify_batch(batch, active, plan)
            state = read(state_path(batch))
            if state.get("shallow_retry_offsets") != active.get("shallow_retry_offsets"):
                raise ValueError("Batch retry counts differ from checkpoint")
            if any(state.get(k) != active.get(k) for k in ("unattended_until", "attended_until")):
                raise ValueError("Batch deadline differs from checkpoint")
            if state.get("shallow_pacing") != pacing:
                raise ValueError("Batch pacing differs from checkpoint")
            if not (batch / "result.json").exists():
                if extra:
                    raise ValueError("Catalog advanced without batch result")
                print(core.iso(), batch.name, active["phase"], len(roster), "jobs", flush=True)
                code = pilot.supervise(batch, campaign=root, lookahead=lookahead, excluded=plan.food_holds)
                if not (batch / "result.json").is_file():
                    return code or 2  # Unreaped workers or restart limit. Keep this batch active.
            reason = finish_batch(root, cp, conn, sealed, roster)
        completed += 1
        latest = cp["batches"][-1]
        print(core.iso(), batch.name, latest["outcomes"], "saved to catalog", flush=True)
        if reason or (root / "STOP").exists():
            return 2
        if not latest["visits"] and latest["deferred"] not in (
                "Manual provider holds", "Prepared food review", "Retired listing"):
            pilot.notify(root, "Empty batch. Stopped for review.")
            return 2
        if ((max_batches is not None and completed >= max_batches)
                or (last_batch is not None and len(cp["batches"]) >= last_batch)):
            return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--db", type=Path)
    parser.add_argument("--root", type=Path, help="Persistent campaign directory")
    parser.add_argument("--through", choices=STAGES, default="branches")
    parser.add_argument("--batch-size", type=int, default=DEFAULT_SIZE)
    parser.add_argument("--max-batches", type=int)
    parser.add_argument("--last-batch", type=int, help="Absolute inclusive batch limit, including on service restart")
    window = parser.add_mutually_exclusive_group()
    window.add_argument("--attended-minutes", type=int, metavar="N",
                        help="Minutes for new starts with headed reviews. Set --last-batch to the batch number.")
    window.add_argument("--unattended-minutes", type=int, metavar="N",
                        help="One headless batch with N minutes for new starts. Set --last-batch to its number.")
    parser.add_argument("--pacing-file", type=Path, help="JSON launch settings, inherited on resume")
    parser.add_argument("--lookahead", action=argparse.BooleanOptionalAction, default=None,
                        help="Save dated pickup evidence on DoorDash, Uber Eats, Toast and Grubhub. "
                             "Off for new campaigns unless enabled. Resumes inherit the last setting.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--run", action="store_true", help="Enable live dispatch and checkpoint imports")
    mode.add_argument("--resume-provider", choices=pilot.access.PROVIDERS)
    args = parser.parse_args(argv)
    if args.resume_provider:
        if not args.root:
            parser.error("Specify the campaign --root")
        request_resume(args.root.resolve(), args.resume_provider)
        return 0
    if not args.plan or not args.db or (args.run and not args.root):
        parser.error("Specify --plan and --db, plus --root for a live run")
    if not 1 <= args.batch_size <= MAX_SIZE or (args.max_batches is not None and args.max_batches < 1):
        parser.error("Batch size must be 1 to 500 and max batches must be positive")
    if args.last_batch is not None and args.last_batch < 1:
        parser.error("Last batch must be positive")
    if args.unattended_minutes is not None and not 1 <= args.unattended_minutes <= pilot.MAX_AGE // 60:
        parser.error("Unattended launch window must be between 1 and 360 minutes")
    if args.attended_minutes is not None and not 1 <= args.attended_minutes <= pilot.MAX_AGE // 60:
        parser.error("Attended launch window must be between 1 and 360 minutes")
    pacing = checked_pacing(read(args.pacing_file)) if args.pacing_file else None
    sealed = catalog.blind_set()
    plan = Campaign(args.plan, sealed)
    with closing(catalog.connect(args.db, writable=args.run)) as conn:
        seen, covered = coverage(conn)
        if len(covered) < plan.expected_reuse:
            raise ValueError("Catalog is missing previously searchable locations")
        if not args.run:
            seconds = None
            if args.root and (args.root / "campaign.json").is_file():
                checkpoint = checkpoint_for(args.root, plan, args.db, conn)
                check_catalog(conn, checkpoint)
                seconds = checkpoint.get("seconds")
            projection = preview(plan, seen, covered, args.through, args.batch_size,
                                 requeue=control_retries(conn, plan), challenges=challenge_retries(conn, plan),
                                 menu_repeats=menu_retries(conn, plan), seconds=seconds)
            if pacing:
                projection["pacing"] = pacing
            if args.lookahead:
                projection["lookahead_eligible"] = {
                    provider: sum(batch["providers"].get(provider, 0) for batch in projection["batches"])
                    for provider in LOOKAHEAD_PROVIDERS}
            print(json.dumps(projection, indent=2))
            return 0
        root = args.root.resolve()
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (core.scheduler_lock(args.db.resolve().with_suffix(".campaign"), True),
              core.scheduler_lock(root / "campaign", True)):
            try:
                cp = checkpoint_for(root, plan, args.db, conn)
                return run_batches(root, cp, plan, conn, sealed, args.through, args.batch_size,
                                   args.max_batches, lookahead=args.lookahead,
                                   pacing=pacing, last_batch=args.last_batch, unattended_minutes=args.unattended_minutes,
                                   attended_minutes=args.attended_minutes)
            except Exception as exc:
                pilot.notify(root, f"Campaign stopped ({type(exc).__name__}). Check the supervisor log before resuming.")
                raise


def entry(argv=None):
    # Exit 2 prevents the transient service restarting on a failed audit,
    # a bad plan, missing evidence or an operator intervention.
    try:
        return main(argv)
    except (ValueError, KeyError, FileNotFoundError, sqlite3.DatabaseError) as exc:
        print(f"Campaign needs review: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        if "another scheduler owns state" not in str(exc):
            raise
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(entry())
