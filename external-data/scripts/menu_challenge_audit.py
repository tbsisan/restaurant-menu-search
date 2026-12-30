"""Account for supervised visits independently of the workers being monitored."""
from collections import defaultdict
import json
from pathlib import Path


def records(path, errors):
    if not path.exists():
        return
    with path.open() as stream:
        for number, line in enumerate(stream, 1):
            try:
                row = json.loads(line)
                if not isinstance(row, dict) or not all(isinstance(row.get(k), str)
                        for k in ("visit", "event", "at", "provider", "profile")):
                    raise ValueError()
            except ValueError:
                errors.append(f"{path.name}:{number} unreadable record")
                continue
            yield row


def reconcile(state_path):
    """History is capped. The separate append-only launch list covers older jobs."""
    path = Path(state_path).resolve()
    root = path.with_suffix(".access")
    state = json.loads(path.read_text()) if path.exists() else {}
    errors = []
    expected, active, history = {}, set(), {}
    ledger = root / "launches.jsonl"
    for row in records(ledger, errors):
        visit = row["visit"]
        if visit in expected:
            errors.append(f"{visit} duplicate launch")
        expected[visit] = row
    for running, jobs in [(True, state.get("jobs", {}).values()), (False, state.get("history", []))]:
        for job in jobs:
            ctx = job.get("access")
            if not ctx:
                continue
            visit = ctx["visit"]
            if ledger.exists() and visit not in expected:
                errors.append(f"{visit} missing launch record")
            launch = expected.setdefault(visit, dict(ctx, job_id=job["job_id"]))
            if launch.get("job_id") != job["job_id"]:
                errors.append(f"{visit} launch disagrees with scheduler job")
            if running:
                active.add(visit)
            else:
                history[visit] = job
    observed = defaultdict(list)
    for row in records(root / "challenges.jsonl", errors):
        observed[row["visit"]].append(row)
    for visit, launch in expected.items():
        events = observed.get(visit, [])
        label = f"{launch.get('job_id')} {launch['provider']} {launch.get('restaurant', '')} ({visit})"
        if not events and visit not in active:
            errors.append(f"{label} missing entire visit")
            continue
        if any(any(e.get(k) != launch.get(k) for k in ("target","profile","provider","route","headed"))
               for e in events):
            errors.append(f"{label} mismatched attribution")
        finishes = [e for e in events if e["event"] == "visit_finished"]
        if not finishes and visit not in active:
            errors.append(f"{label} missing finish")
        if len(finishes) > 1:
            errors.append(f"{label} duplicate finish")
        if finishes:
            finish = finishes[0]
            if finish.get("job_id", launch.get("job_id")) != launch.get("job_id"):
                errors.append(f"{label} wrong job on finish")
            outcome = finish.get("outcome")
            for correction in (e for e in events if e["event"] == "outcome_corrected"):
                if (correction.get("previous") != outcome or correction.get("job_id") != launch.get("job_id")
                        or not correction.get("reason") or correction["at"] < finish["at"]):
                    errors.append(f"{label} invalid outcome correction")
                else:
                    outcome = correction.get("outcome")
            if visit in history and outcome != history[visit].get("status"):
                errors.append(f"{label} outcome disagrees with scheduler")
            marker = finish.get("observation")
            if marker and not any(e["event"] == marker for e in events):
                errors.append(f"{label} missing observation {marker}")
    if ledger.exists():
        for visit in observed.keys() - expected.keys():
            errors.append(f"{visit} orphan journal visit")
    return expected, observed, active, errors
