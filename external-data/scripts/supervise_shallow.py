"""Supervise a frozen shallow roster and audit each launch, including bounded retries."""
import argparse
from collections import Counter
import contextlib
import hashlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time

import menu_challenge_policy as policy
import menu_challenge_watch as access
import menu_harvest_orchestrator_core as core
import orchestrate_menu_harvests as cli
import report_shallow_pilot as report
import shallow_observer as observer
from menu_capture_storage import atomic_json, atomic_write
from menu_challenge_audit import reconcile
from shallow_batches import MAX_CHALLENGE_RETRIES, RETRY_STRIDE
from shallow_harvest import load_targets, retryable_stall
from shallow_headed_review import Reviews
from prepared_food_reviews import held_branches, on_hold
from restaurant_status_reviews import retired_target

# Keep alerts and recovery finite, even after a service restart.
STALL = 600
MAX_AGE = 6 * 3600
RESTART_LIMIT = 2


def notify(root, message):
    print(core.iso(), message, flush=True)
    try:
        subprocess.run(['notify-send', '--app-name=Menu harvest', '--', root.name, message],
                       check=True, timeout=4, capture_output=True)
        sent = True
    except (OSError, subprocess.SubprocessError):
        sent = False
    with (root/'alerts.jsonl').open('a') as stream:
        print(json.dumps(dict(at=core.iso(), message=message, accepted=sent)), file=stream)


def target_cap(elapsed, memory, disk, cycle=(4, 5)):
    # Capacity limits apply only to new launches. Never interrupt a running worker.
    if memory < 1536 or disk < 4096:
        return 0
    cap = cycle[int(elapsed // 60) % len(cycle)]
    if memory < 2560:
        return min(cap, 3)
    return min(cap, 4) if memory < 3584 else cap


def ready_providers(state, waiting, now):
    """Treat a launch deadline as a lower bound. Never queue behind an active challenge."""
    pacing = state.get('shallow_pacing', {})
    overlap = pacing.get('overlap', [])
    busy = core.active_provider_counts(state)
    ready = set()
    for name in waiting:
        if busy.get(name, 0) >= (2 if name in overlap else 1):
            continue
        due = state.get('provider_due', {}).get(name)
        if due and core.parse_iso(due) > now:
            continue
        hold = state.get('provider_challenges', {}).get(name)
        if hold and hold['phase'] != 'profiles' and (
                busy.get(name) or not policy.needs_headed_check(state, hold) or core.parse_iso(hold['until']) > now):
            continue
        if not policy.pending_check(state, name):
            ready.add(name)
    return ready


def refresh(path):
    with core.scheduler_lock(path, True):
        state = core.read_state(path)
        previous = json.dumps(state)
        for line in core.reap_jobs(state, ema_alpha=.25, max_unproductive_attempts=1):
            print(core.iso(), line, flush=True)
        policy.apply_resumes(state)
        if not path.exists() or json.dumps(state) != previous:
            core.write_state(path, state)
    return state


def live_retries(state, checked):
    """Replay audited outcomes in order. A launch consumes its pending retry.

    Only new campaign batches have offsets. Standalone pilots and older
    checkpoints keep their single-attempt contract.
    """
    offsets = state.get("shallow_retry_offsets")
    seen, pending = {}, {}
    for job in [*state["history"], *state["jobs"].values()]:
        key = job["target_key"]
        number = pending.pop(key, None)
        if key in seen:
            if number is None:
                raise ValueError("Repeated target without an audited retry")
            finished = core.parse_iso(seen[key].get("finished_at"))
            started = core.parse_iso(job.get("started_at"))
            if not finished or not started or started < finished:
                raise ValueError("Overlapping retry")
        seen[key] = job
        row = checked.get(job.get("job_id"))
        if offsets is None or not row:
            continue
        used = offsets.get(key, 0) if number is None else number
        if not used and row.get("empty_stall"):
            pending[key] = 1
        elif (used < MAX_CHALLENGE_RETRIES and row["result"] == "failed"
              and row["failure"] == "challenge_timeout" and row["observation"] == "unresolved"):
            pending[key] = used + 1
    return pending


def mix_ready(state, eligible, pending):
    """Choose a class of work per ready provider before the random listing draw."""
    carried = set(state.get("shallow_challenge_keys", ())) | set(state.get("shallow_menu_retry_keys", ()))
    retry_keys = carried | pending.keys()
    if not retry_keys:
        return eligible
    regular, retries, new_retries = {}, {}, set()
    for row in eligible:
        provider = row["provider"]
        key = provider + ":" + row["canonical_id"]
        if key in pending:
            new_retries.add(provider)
        pool = retries if key in retry_keys else regular
        pool.setdefault(provider, []).append(row)
    if not retries:
        return eligible

    # Count launches, including active visits. Worker completion order can
    # differ from launch order and should not change the mix on restart.
    gaps = Counter()
    last_retry = False
    busy = set()
    seen = carried.copy()
    jobs = [*state["history"], *state["jobs"].values()]
    last_key = None
    for job in sorted(jobs, key=lambda j: j["started_at"]):
        key, provider = job["target_key"], job["provider"]
        last_key = key
        last_retry = key in seen
        seen.add(key)
        if last_retry and job["job_id"] in state["jobs"]:
            busy.add(provider)
        if last_retry:
            gaps[provider] = 0
        else:
            gaps[provider] += 1

    selected = []
    for provider in dict.fromkeys(row["provider"] for row in eligible):
        ordinary = regular.get(provider, [])
        again = retries.get(provider, [])
        if regular:
            # Give a just-stalled listing a break when other work is ready.
            again = [row for row in again if provider + ":" + row["canonical_id"] != last_key]
        if not again or provider in busy or (last_retry and regular):
            selected.extend(ordinary)
        elif not ordinary:
            # Let a retry-only tail drain without starting a burst in parallel.
            if regular or not busy:
                selected.extend(again)
        else:
            # Distribute the remaining regular starts between the retries.
            # Leave room for further timeouts when new retries are arriving.
            gap = (len(ordinary) + gaps[provider]) // (len(again) + 1)
            if provider in new_retries:
                gap -= 1
            gap = max(1, min(RETRY_STRIDE - 1, gap))
            selected.extend(again if gaps[provider] >= gap else ordinary)
    return selected


def audit(root, state, roster, checked):
    """Reconcile independent records before permitting another launch."""
    path = root/'shallow/state.json'
    expected, events, active, errors = reconcile(path)
    jobs = state['history'] + list(state['jobs'].values())
    keys = [j['target_key'] for j in jobs]
    if not set(keys) <= roster.keys():
        errors.append('Unexpected target')
    if len(expected) != len(jobs) or len(active) != len(state['jobs']):
        errors.append('Launch totals disagree')
    if jobs and not (access.directory(path)/'launches.jsonl').is_file():
        errors.append('Missing launch ledger')
    # A hard kill between creating an attempt and persisting its PID must
    # block re-dispatch. An unmatched directory may still own a worker.
    attempts = {p.name for p in path.parent.glob('*/*/attempts/*') if p.is_dir()}
    if attempts != {j['job_id'] for j in jobs}:
        errors.append('Attempt folders disagree with recorded jobs')
    for job in state['history']:
        jid = job['job_id']
        if jid in checked:
            continue
        receipt = core.job_done(job)
        if not receipt or receipt.get('exit_code') != job['exit_code'] or receipt.get('target') != roster.get(job['target_key']):
            errors.append('Missing or inconsistent worker receipt '+jid)
            continue
        rows = events[job['access']['visit']]
        signals = {r['event'] for r in rows}
        verified = [r.get('verified') for r in rows if r['event']=='egress_verified']
        if (verified and not all(verified)) or (not verified and
                (receipt['status'] in ('complete','catalog_only') or signals & {'page_seen','headed_page_clear','detected'})):
            errors.append('Missing or failed egress verification '+jid)
        evidence = observer.evidence(root, jid)
        if (evidence.get('prompt',0)+evidence.get('refused',0)>=2
                and not signals.intersection(access.TERMINAL | {'detected','cleared','reviewed_challenge'})):
            errors.append('Independent samples suggest an unrecorded prompt '+jid)
        checked[jid] = dict(provider=job['provider'], name=job['target_name'],
                            result=receipt['status'], failure=receipt.get('failure_kind'),
                            verified_opens=len(verified), observation=job.get('access_event',{}).get('event'),
                            independent=evidence)
        if verified and not signals.intersection(access.TERMINAL) and retryable_stall(receipt):
            checked[jid]["empty_stall"] = True
    try:
        live_retries(state, checked)
    except ValueError as exc:
        errors.append(str(exc))
    return errors


def command(root, cap, *, lookahead=False, overlap=False):
    return cli.parser().parse_args([
        *(['--lookahead'] if lookahead else []),
        '--shallow','--shallow-manifest',str(root/'remaining.jsonl'),'--output-dir',str(root),
        '--order-mode','pickup','--average-concurrency',str(cap),'--max-concurrency',str(cap),
        '--max-per-provider-concurrency','2' if overlap else '1','--continuous','--balance-providers',
        '--poll-seconds','2','--max-unproductive-attempts','1',
        '--same-restaurant-cooldown-hours','24','--once','--run'])


def dispatch_one(root, remaining, cap, *, lookahead=False, retry_keys=frozenset()):
    atomic_write(root/'remaining.jsonl', ''.join(json.dumps(r)+'\n' for r in remaining).encode())
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        state = core.read_state(root/'shallow/state.json')
        overlap = bool(state.get('shallow_pacing', {}).get('overlap'))
        args = command(root, cap, lookahead=lookahead, overlap=overlap)
        # Only the supervisor's audited, requeued targets may return inside
        # the ordinary 24h restaurant interval. All provider holds still apply.
        args.shallow_retry_keys = retry_keys
        code = cli.scheduler(args)
    # Do not flood the system journal with idle polling.
    for line in output.getvalue().splitlines():
        if not line.startswith(('active=','Waiting for eligible','next:','no restaurant is eligible',
                                'no available profile')) and 'next headed check eligible' not in line:
            print(core.iso(), line, flush=True)
    return code


def launch_once(root, roster, control, stop, *, campaign=None, excluded=frozenset()):
    path = root/'shallow/state.json'
    reviews = Reviews(path, roster)
    food_holds = {key for key, row in roster.items() if row["canonical_id"] in excluded or on_hold(row)}
    retired = {key for key, row in roster.items() if retired_target(row)}
    checked, monitors, warned = {}, {}, set()
    metrics = threading.Thread(target=observer.observe_resources, args=(root,stop),daemon=True)
    metrics.start()
    def attach(jobs):
        for jid, job in jobs.items():
            if jid not in monitors:
                thread = threading.Thread(target=observer.inspect, args=(root,job,stop), daemon=True)
                monitors[jid] = thread
                thread.start()
    last_change, previous, stopping = time.monotonic(), None, None
    deferred = None
    while True:
        state = reviews.poll(refresh(path))
        active = state['jobs']
        attach(active)
        history = state['history']
        elapsed = time.time() - control['started']
        cycle = state.get('shallow_pacing', {}).get('job_cycle', (4, 5))
        cap = target_cap(elapsed, observer.memory_mb(), shutil.disk_usage(root).free//2**20, cycle)
        attempted = {j['target_key'] for j in [*history, *active.values()]}
        current = (len(history),len(active))
        if current != previous:
            last_change = time.monotonic()
        for jid, job in active.items():
            age = (core.utcnow()-core.parse_iso(job['started_at'])).total_seconds()
            if age >= STALL and jid not in warned:
                warned.add(jid)
                notify(root, f"Long worker: {job['provider']} {job['target_name']} ({int(age)}s)")
            if age >= 2*STALL:
                notify(root, 'Worker exceeded 20 minutes. Dispatch stopped for review. Check remaining workers.')
                return 2
        if current != previous or not active:
            new = set(checked)
            errors = audit(root, state, roster, checked)
            if errors:
                stopping = errors[0]
            for jid in checked.keys() - new:
                row = checked[jid]
                if (row['result'] in ('failed','incomplete') and row['observation'] not in access.TERMINAL
                        and (previous is not None or control['starts']==1)):
                    notify(root, f"{row['provider']} {row['name']} — {row['failure'] or row['result']}")
            if current != previous:
                previous = current
                atomic_json(root/'audit.json', dict(jobs=checked,errors=errors))
                print(core.iso(), f'visits={len(history)} listings={len(attempted)}/{len(roster)} active={len(active)} cap={cap}', flush=True)
        pending = live_retries(state, checked) if not stopping else {}
        remaining = [row for key, row in roster.items()
                     if (key not in attempted or key in pending) and key not in food_holds and key not in retired]
        unfinished = (roster.keys() - attempted) | pending.keys()
        if not remaining and not active and unfinished:
            deferred = "Retired listing" if retired & unfinished else "Prepared food review"
        if not metrics.is_alive():
            stopping = 'Resource monitor stopped'
        if (root/'STOP').exists() or (campaign is not None and (campaign/'STOP').exists()):
            stopping = stopping or 'Operator stop'
        deadline = state.get('unattended_until') or state.get('attended_until')
        if deadline and time.time() >= deadline and remaining:
            deferred = 'Unattended time limit' if state.get('unattended_until') else 'Attended time limit'
        elif elapsed > MAX_AGE:
            if campaign is None:
                stopping = stopping or 'Time limit'
            else:
                deferred = 'Batch time limit'
        holds = state.get('provider_challenges',{})
        waiting = {t['provider'] for t in remaining}
        ready = ready_providers(state, waiting, core.utcnow())
        idle = time.monotonic()-last_change if not active and remaining and not deferred else 0
        if (not active and waiting and all(holds.get(p,{}).get('phase')=='manual' for p in waiting)
                and (not waiting.intersection(reviews.pending) or idle > 900)):
            if campaign is None:
                stopping = stopping or 'Remaining providers require manual review'
            else:
                deferred = 'Manual provider holds'
        if not deferred and idle > 900:
            stopping = 'No dispatch for 15 minutes'
        if not cap and 'low' not in warned:
            notify(root, 'Low memory or disk space. Waiting before launching new work.')
            warned.add('low')
        if cap:
            warned.discard('low')
        if stopping and 'stop' not in warned:
            notify(root, stopping+'. No further launches.')
            warned.add('stop')
        if not active and (stopping or deferred or not remaining):
            break
        if not stopping and not deferred and ready and len(active)<cap:
            eligible = mix_ready(state, [r for r in remaining if r['provider'] in ready], pending)
            opts = {"retry_keys": frozenset(pending)} if pending else {}
            if eligible and dispatch_one(root, eligible, cap, lookahead=control.get('lookahead', False), **opts) == 2:
                stopping = 'No eligible work, check the scheduler'
            # Attach the sampler promptly, including after recovery from a supervisor exit.
            attach(core.read_state(path)['jobs'])
        time.sleep(reviews.delay(2))
    stop.set()
    metrics.join(6)
    for thread in monitors.values():
        thread.join(1)
    final = {}
    errors = audit(root, state, roster, final)
    atomic_json(root/'audit.json', dict(jobs=final, errors=errors))
    with (root/'summary.txt').open('w') as log, contextlib.redirect_stdout(log):
        report.main(['--manifest',str(root/'pickup.jsonl'),'--output-dir',str(root/'shallow'),
                     '--csv',str(root/'coverage.csv'),'--dishes',str(root/'dishes.csv')])
        code = access.report(path)
    counts = Counter(row['result'] for row in final.values())
    result = dict(finished=core.iso(), planned=len(roster), counts=dict(counts),
                  errors=errors, stopped=stopping, deferred=deferred,
                  report_code=code, restarts=control['starts']-1)
    atomic_json(root/'result.json', result)
    notify(root, f"{len(final)} visits across {len(attempted)}/{len(roster)} listings, {counts['complete']+counts['catalog_only']} menus, "
                 f"{len(errors)} accounting errors. "+(stopping or deferred or "Reports ready."))
    return 2 if errors or stopping or code else 0


def supervise(root, *, campaign=None, lookahead=None, excluded=None):
    path = root/'control.json'
    manifest = root/'pickup.jsonl'
    digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    targets = load_targets(manifest)
    roster = {t.row['provider']+':'+t.key:t.row for t in targets}
    if len(roster)>500:
        raise ValueError('The audit must fit in scheduler history')
    control = (json.loads(path.read_text()) if path.exists() else
               dict(sha256=digest, started=time.time(), starts=0))
    if lookahead is not None:
        if control['starts'] and control.get('lookahead', False) != lookahead:
            raise ValueError('Cannot change lookahead within an unfinished batch')
        control['lookahead'] = lookahead
    if control['sha256'] != digest:
        raise ValueError('Frozen roster changed')
    if (root/'result.json').exists() or (root/'STOP').exists():
        return 2
    if control['starts'] > RESTART_LIMIT:
        notify(root,'Restart limit reached. Review required.')
        return 2
    control['starts']+=1
    atomic_json(path, control)
    if control['starts']>1:
        notify(root, f"Supervisor restarted ({control['starts']-1}/{RESTART_LIMIT}). Checking receipts.")
    stop = threading.Event()
    try:
        if excluded is None:
            excluded = held_branches(roster.values())
        return launch_once(root, roster, control, stop, campaign=campaign, excluded=excluded)
    finally:
        stop.set()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root',type=Path)
    parser.add_argument('--lookahead', action='store_true', default=None)
    parser.add_argument('--run',action='store_true',required=True)
    args = parser.parse_args()
    root = args.root.resolve()
    if not root.is_dir():
        parser.error('Missing run directory')
    try:
        with core.scheduler_lock(root/'supervisor',True):
            return supervise(root, lookahead=args.lookahead)
    except (ValueError, FileNotFoundError, KeyError) as exc:
        notify(root, f'Configuration or state error ({type(exc).__name__}). Review before restart.')
        raise SystemExit(2) from exc
    except Exception as exc:
        notify(root, f'Supervisor stopped unexpectedly ({type(exc).__name__}). Check service log.')
        raise


if __name__=='__main__':
    sys.exit(main())
