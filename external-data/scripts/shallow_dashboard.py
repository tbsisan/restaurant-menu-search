"""Read-only local progress report for the Downriver shallow campaign."""
from __future__ import annotations

import argparse
import base64
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
import hashlib
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import sys
from urllib.parse import parse_qsl, urlencode
from zoneinfo import ZoneInfo

import shallow_catalog as catalog
from shallow_batches import Campaign, MAX_CHALLENGE_RETRIES, challenge_retries, control_retries, menu_retries
from shallow_failure_reasons import describe, hold_reason
from shallow_harvest import validated_provider_url
from supervise_shallow_campaign import check_catalog, directory, pilot, read, state_path

PROJECT = catalog.resolver.ROOT
OUT = PROJECT / "external-data/derived-untracked/shallow-production"
ROOT = PROJECT / "external-data/raw-untracked/shallow-production"
DETROIT = ZoneInfo("America/Detroit")
PROVIDERS = dict(doordash="DoorDash", ubereats="Uber Eats", grubhub="Grubhub",
                 toast="Toast", clover="Clover", beyondmenu="BeyondMenu")
SCOPE = dict(breadth="First locations", branches="All branches", depth="All providers")
REFRESH = 10
STALE = 3 * REFRESH
MIN_SAMPLE = 10


def optional(path):
    return read(path) if path.is_file() else {}


def epoch(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def local(seconds):
    return datetime.fromtimestamp(seconds, DETROIT).strftime("%b %-d, %-I:%M:%S %p %Z")


def listing_url(provider, value):
    """Link to the requested storefront without forwarding referral tokens."""
    try:
        parsed = validated_provider_url(provider, value)
    except ValueError:
        return None
    if parsed.netloc.lower() != parsed.hostname or "\\" in value:
        return None
    options = {"doordash": ("pickup", "true"), "toast": ("diningOption", "takeout"),
               "clover": ("slug", "false")}
    option = options.get(provider)
    query = urlencode([option]) if option in parse_qsl(parsed.query) else ""
    return parsed._replace(query=query, fragment="").geturl()


def matching_attempt(archive, visit, last):
    """Resolve a single receipt in the expected batch and branch directory."""
    folder = (PROJECT / visit["folder"]).resolve()
    if not folder.is_relative_to(archive) or folder.parts[-2:] != (visit["provider"], visit["canonical_id"]):
        return None
    matches = []
    for receipt in folder.glob("attempts/*/result.json"):
        if receipt.resolve() != receipt:
            continue
        if visit.get("attempt"):
            if receipt.parent.name != visit["attempt"]:
                continue
        else:
            try:
                actual = read(receipt)
            except (ValueError, OSError):
                continue
            # A later review can change the failure label in the catalog.
            if actual.get("finished_at") != last.get("finished_at") or actual.get("target") != last.get("target"):
                continue
        matches.append(receipt.parent)
    return matches[0] if len(matches) == 1 else None


def screenshot_links(images, attempt):
    """Register only known PNG artifacts from the matching attempt, never whole directories."""
    if not attempt:
        return []
    raw = attempt / "pickup/menus/raw"
    candidates = [("Page", attempt / "evidence/pickup/page.png"),
                  ("Dialog", attempt / "evidence/pickup/dialog.png"),
                  ("Order controls", raw / "grubhub-order-failure.png")]
    candidates.extend(("Menu", p) for p in sorted(raw.glob("grubhub-*-evidence.png")))
    links = []
    for label, path in candidates:
        if path.resolve() != path or not path.is_file():
            continue
        key = hashlib.sha256(str(path).encode()).hexdigest()
        href = f"/screenshots/{key}.png"
        images[href] = path
        links.append(dict(label=label, href=href))
    return links


def challenge_totals(path):
    """Aggregate the batch journal without exposing browser or route IDs."""
    visits = defaultdict(set)
    if path.exists():
        with path.open() as stream:
            for line in stream:
                if not line.endswith("\n"):
                    break  # A concurrent append can finish on the next refresh.
                row = json.loads(line)
                visits[(row["provider"], row["visit"])].add(row["event"])
    totals = defaultdict(Counter)
    for (provider, _), events in visits.items():
        if events & pilot.access.OBSERVED:
            for key in (provider, "all"):
                totals[key].update(observed=1, challenged=int(bool(events & pilot.access.CHALLENGED)),
                                   cleared=int("cleared" in events), timed_out=int("unresolved" in events))
    return dict(totals)


def read_batch(root, cp, plan, now):
    active = cp.get("active")
    history = cp.get("batches", [])
    number = active["number"] if active else len(history)
    batch = directory(root, number)
    state = read(state_path(batch)) if number else {}
    holds = {}
    restricted = {}
    for name, hold in state.get("provider_challenges", {}).items():
        phase = hold["phase"]
        if phase == "profiles":
            restricted[name] = len(hold["profiles"])
            continue
        status = {"manual": "Review required", "checking": "Headed check", "cooldown": "Cooling down"}[phase]
        if phase == "cooldown":
            wait = int(epoch(hold["until"]) - now)
            status = f"Cooldown · {1 + (wait-1)//60} min" if wait > 0 else "Check due"
        holds[name] = dict(phase=phase, status=status, reason=hold_reason(hold.get("reason")))

    elapsed = 0
    for entry in history:
        ctrl = optional(directory(root, entry["number"]) / "control.json")
        if "started" in ctrl:
            elapsed += max(0, epoch(entry["finished"]) - ctrl["started"])
    result = dict(number=number, batches=len(history), elapsed=elapsed, holds=holds, restricted=restricted, health=None,
                  phase=history[-1]["phase"] if history else "breadth", total=0, done=0, pending=0,
                  stopped=(root / "STOP").exists(), errors=False, stale=False, active=bool(active),
                  jobs={}, restarts=0, limited=False, stalled=False,
                  challenges=challenge_totals(pilot.access.directory(state_path(batch)) / "challenges.jsonl")
                  if number else {})
    if not active:
        if history and history[-1].get("stopped"):
            result["stopped"] = True
        return result, {}
    if deadline := active.get("unattended_until") or active.get("attended_until"):
        result["launch_limit"] = local(deadline)
        result["attendance"] = "Unattended" if active.get("unattended_until") else "Attended"
    ctrl = optional(batch / "control.json")
    health = optional(batch / "health.json")
    audit = optional(batch / "audit.json")
    outcome = optional(batch / "result.json")
    started = ctrl.get("started", state_path(batch).stat().st_mtime)
    end = epoch(outcome["finished"]) if outcome else now
    last = epoch(health["at"]) if health else started
    result.update(phase=active["phase"], total=len(active["keys"]), done=len(state["history"]),
                  pending=len(state["history"]) - len(audit.get("jobs", {})),
                  stopped=result["stopped"] or (batch / "STOP").exists() or bool(outcome.get("stopped")),
                  errors=bool(audit.get("errors") or outcome.get("errors") or outcome.get("report_code")),
                  stale=now - last > STALE, elapsed=elapsed + max(0, end-started),
                  restarts=max(0, ctrl.get("starts", 1)-1))
    if health:
        sample = {k: health[k] for k in ("min_available_mb", "disk_free_mb", "cpu_mean_pct", "cpu_peak_pct")}
        sample["time"] = local(last)
        sample["cap"] = pilot.target_cap(last-started, sample["min_available_mb"], sample["disk_free_mb"],
                                         state.get("shallow_pacing", {}).get("job_cycle", (4, 5)))
        result.update(health=sample, limited=not sample["cap"])
    roster = {(t["provider"] + ":" + t["canonical_id"]): t for t in (plan.listings[k] for k in active["keys"])}
    counts = Counter(j["target_key"] for j in state["history"])
    offsets = state.get("shallow_retry_offsets", {})
    pending = pilot.live_retries(state, audit.get("jobs", {})) if not result["errors"] else {}
    result["_queued"] = {roster[k]["listing_key"]: n for k, n in pending.items()}
    result["_running"] = {}
    for job in state["jobs"].values():
        t = roster[job["target_key"]]
        number = counts[job["target_key"]] + offsets.get(job["target_key"], 0)
        if number and (counts[job["target_key"]] or t["listing_key"] in active.get("challenge_retries", [])
                       or t["listing_key"] in active.get("menu_retries", [])):
            result["_running"][t["listing_key"]] = number
        counts[job["target_key"]] += 1
        age = max(0, int(now-epoch(job["started_at"])))
        pr = t["provider"]
        key = pr if pr not in result["jobs"] else pr + "-2"
        result["jobs"][key] = dict(name=t["name"], city=t.get("city"), seconds=age)
        result["stalled"] |= age >= pilot.STALL
    result["_repeats"] = [roster[k]["listing_key"] for k, n in counts.items() for _ in range(n - 1)]
    result["total"] += len(result["_repeats"]) + len(pending)
    provisional = {}
    for job in state["history"]:
        receipt = audit.get("jobs", {}).get(job["job_id"])
        if receipt:
            t = roster[job["target_key"]]
            provisional[job["job_id"]] = dict(restaurant=t["name"], city=t.get("city"),
                canonical_id=t["canonical_id"], listing_key=t["listing_key"], provider=t["provider"], status=receipt["result"],
                menu_url=t["url"], folder=batch.resolve() / "shallow" / t["provider"] / t["canonical_id"],
                attempt=job["job_id"],
                failure_kind=receipt.get("failure"), metrics=job.get("worker_metrics"), exit_code=job.get("exit_code"))
    return result, provisional


def run_status(batch, remaining, started):
    if batch["errors"]:
        return "Audit failed", True
    if batch["stopped"]:
        return ("Stopping" if batch["jobs"] and not batch["stale"] else "Stopped"), True
    if batch["stale"]:
        return "Health report overdue", True
    if batch["stalled"]:
        return "Long-running job", True
    if batch["limited"]:
        return "Resource limit", True
    if any(h["phase"] == "manual" for h in batch["holds"].values()):
        return "Provider review", True
    if batch["active"]:
        if batch["done"] == batch["total"]:
            return "Checking batch", False
        return ("Running" if batch["health"] else "Awaiting health report"), False
    if not remaining:
        return "Scope complete", False
    return ("At checkpoint" if started else "Not started"), False


def snapshot(plan, db, root, now=None, *, images=None):
    """Use a single SQLite read transaction. Never refresh, reap or signal jobs."""
    now = datetime.now(timezone.utc).timestamp() if now is None else now
    cp = optional(root / "campaign.json")
    if cp and (cp["version"] != 1 or cp["plan"] != plan.digest or cp["database"] != str(db.resolve())):
        raise ValueError("Plan or catalog does not match checkpoint")
    if not cp and any(root.glob("batch-*")):
        raise ValueError("Missing campaign checkpoint")
    batch, provisional = read_batch(root, cp, plan, now)
    through = cp.get("through", "depth" if batch["phase"] == "depth" else "branches")
    with closing(catalog.connect(db)) as conn:
        conn.execute("BEGIN")
        if cp:
            check_catalog(conn, cp)
        challenges = challenge_retries(conn, plan)
        menu_repeats = menu_retries(conn, plan)
        requeue = control_retries(conn, plan) | challenges.keys() | menu_repeats
        visits = list(conn.execute("""SELECT id,listing_key,canonical_id,restaurant,city,provider,status,failure_kind,
                                        menu_url,source AS folder,
                                        CASE WHEN status NOT IN (?,?,?) THEN metadata_json END AS diagnostic
                                    FROM visits ORDER BY id""", catalog.SEARCHABLE))
        menus = list(conn.execute("SELECT canonical_id,provider,status FROM current_menus"))
        dishes = conn.execute("SELECT count(*) FROM items WHERE visit_id IN (SELECT id FROM current_menus)").fetchone()[0]
    # The catalog can be one commit ahead of campaign.json after an interruption.
    # Supplemental rechecks add searchable menus. They were never dispatched
    # inside a batch and must not shift the batch or pilot boundaries.
    rechecks = {r["id"]: r["listing_key"] for r in cp.get("rechecks", [])}
    if rechecks != {v["id"]: v["listing_key"] for v in visits
                    if v["id"] in rechecks and v["status"] == "complete"}:
        raise ValueError("Recheck history differs from campaign")
    scheduled = [v for v in visits if v["id"] not in rechecks]
    cutoff = cp["catalog"]["rows"] - len(rechecks) - sum(b["visits"] for b in cp["batches"]) if cp else len(visits)
    previous = scheduled[:cutoff]
    current = scheduled[cutoff:]
    counts_by_key = Counter(v["listing_key"] for v in current)
    ledgers = [*cp.get("batches", []), cp.get("active") or {}]
    authorized = Counter(k for b in ledgers for k in b.get("challenge_retries", []))
    authorized.update(k for b in ledgers for k in b.get("menu_retries", []))
    authorized.update(batch.pop("_repeats", []))
    authorized.update({k for b in ledgers for k in b.get("control_retries", [])
                       if plan.listings.get(k, {}).get("provider") == "grubhub"})
    if (cutoff < 0 or counts_by_key.keys() - plan.listings.keys()
            or any(n - 1 > min(authorized[k], MAX_CHALLENGE_RETRIES) for k, n in counts_by_key.items())
            or any(row["listing_key"] in plan.listings for row in previous)):
        raise ValueError("Visits do not match this campaign")
    # A prior failure of the same listing isn't this batch's import.
    imported = {v["listing_key"] for v in visits[cp["catalog"]["rows"]:]} if cp else set()
    provisional = {k: v for k, v in provisional.items() if v["listing_key"] not in imported}
    observed = {v["listing_key"] for v in provisional.values()}
    seen = {v["listing_key"] for v in visits} | observed
    requeue.difference_update(observed)
    running = batch.pop("_running", {})
    queued = batch.pop("_queued", {})
    latest_failure = {v["listing_key"]: v["failure_kind"] for v in [*visits, *provisional.values()]}
    menu_repeats.update(k for k in observed if latest_failure[k] == "menu_scroll_stalled")
    for key, number in (queued | running).items():
        if key not in menu_repeats or (number > 1 and key in observed):
            challenges[key] = number
    requeue.update(queued.keys() | running.keys())
    pending = ((plan.listings.keys() - seen) | requeue) - plan.excluded_keys
    # A later hold stops new work. Keep visits already made in both the
    # numerator and denominator of the campaign progress report.
    skipped = plan.excluded_keys - seen
    covered = {m["canonical_id"] for m in menus}
    reused = {v["canonical_id"] for v in previous if v["status"] in catalog.SEARCHABLE}
    if len(reused) < plan.expected_reuse:
        raise ValueError("Catalog is missing previous menus")
    waiting = {v["canonical_id"] for v in provisional.values() if v["status"] in catalog.SEARCHABLE}
    targets = set(plan.primary["breadth"])
    if through != "breadth":
        targets.update(plan.primary["branches"])
    unfilled = targets - covered - waiting
    retryable = {cid for cid in unfilled if any(k in pending for k in plan.by_branch[cid])}
    remaining = len(pending) if through == "depth" else len(retryable)
    status, alert = run_status(batch, remaining, bool(cp))
    completed = len(current) + len(provisional)
    rate = eta = None
    if completed >= MIN_SAMPLE and batch["elapsed"] >= 60 and not batch["stale"]:
        rate = round(completed * 3600 / batch["elapsed"], 1)
        if status == "Running" and remaining and not batch["holds"]:
            eta = local(now + remaining * batch["elapsed"] / completed)

    available = defaultdict(list)
    counts = {p: Counter() for p in PROVIDERS}
    for k, t in plan.listings.items():
        if k in skipped:
            continue
        counts[t["provider"]]["planned"] += 1
        if k in pending:
            counts[t["provider"]]["pending"] += 1
            if k not in requeue:
                available[t["canonical_id"]].append(PROVIDERS[t["provider"]])
    retries = {}
    for key in sorted(requeue):
        target = plan.listings[key]
        name = PROVIDERS[target["provider"]]
        label = name + " retry"
        if key in challenges:
            action = "in progress" if key in running else "pending"
            label = f"{name} retry {challenges[key]} of {MAX_CHALLENGE_RETRIES} {action}"
        elif key in menu_repeats:
            action = "in progress" if key in running else "pending"
            kind = "empty menu" if latest_failure[key] == "menu_scroll_stalled" else "reviewed"
            label = f"{name} {kind} retry {action}"
        retries[key] = label
        available[target["canonical_id"]].append(label)
    for m in menus:
        counts[m["provider"]]["menus"] += 1
    # Imports append visits in batch order. A retry can have the same listing
    # key as an earlier visit, so use the checkpoint's actual visit counts.
    groups = [("pilot", None, previous)]
    start = 0
    for entry in cp.get("batches", []):
        end = start + entry["visits"]
        groups.append(("campaign", entry["number"], current[start:end]))
        start = end
    if batch["active"]:
        # A committed import can be visible before its checkpoint is written.
        groups.append(("campaign", batch["number"], current[start:]))
        groups.append(("batch", batch["number"], provisional.values()))
    issues = []
    attempts = defaultdict(list)
    for _, _, rows in groups:
        for row in rows:
            attempts[row["listing_key"]].append(row)
    for source, batch_number, rows in groups:
        archive = (directory(root, batch_number) if batch_number else ROOT.parent).resolve()
        for v in rows:
            p, cid = v["provider"], v["canonical_id"]
            if source != "pilot":
                counts[p]["done"] += 1
            if v["status"] in catalog.SEARCHABLE:
                continue
            counts[p]["pilot" if source == "pilot" else "failed"] += 1
            if review := plan.retired.get(v["listing_key"]):
                follow = "Permanently closed" if review["status"] == "permanently_closed" else "Inactive listing"
                if review["status"] == "non_restaurant":
                    follow = "Non-restaurant · Excluded"
                elif review["status"] == "temporarily_closed":
                    follow = "Temporarily closed · Check for reopening"
                elif live := review.get("duplicate_of"):
                    follow = "Redundant listing · Use " + live["name"]
                elif successor := review.get("possible_successor"):
                    follow += " · Possibly replaced by " + successor["name"]
            elif cid in plan.food_holds:
                follow = "Prepared menu on hold"
            elif cid in covered:
                follow = "Menu saved"
                if v["listing_key"] in retries:
                    follow += " · " + retries[v["listing_key"]] + " in depth phase"
            elif cid in waiting:
                follow = "Awaiting import"
            elif v["listing_key"] in menu_repeats and v["listing_key"] in retries:
                follow = retries[v["listing_key"]]
            elif available[cid]:
                follow = "Remaining · " + ", ".join(available[cid])
            else:
                follow = "No queued alternative"
            reviewed_retry = (v["failure_kind"] == "toast_partial_catalog"
                              or (p == "clover" and v["failure_kind"] == "unsupported_catalog")
                              or (p == "doordash" and v["failure_kind"] == "incomplete_inventory")
                              or (p == "grubhub" and v["failure_kind"] in (
                                  "grubhub_branch_mismatch", "grubhub_region_unavailable", "delivery_only"))
                              or (p == "ubereats" and v["failure_kind"] in ("inventory_incomplete", "pickup_control_missing")))
            if source != "pilot" and (reviewed_retry or v["failure_kind"] in ("challenge_timeout", "menu_scroll_stalled")):
                sequence = attempts[v["listing_key"]]
                number = sequence.index(v) + 1
                if number < len(sequence):
                    retry = sequence[number]
                    outcome = ("Menu saved" if retry["status"] in catalog.SEARCHABLE else
                               describe(retry["failure_kind"], retry["status"])["reason"])
                    label = ("Reviewed retry" if reviewed_retry else
                             "Empty menu retry" if v["failure_kind"] == "menu_scroll_stalled" else
                             f"Retry {number} of {MAX_CHALLENGE_RETRIES}")
                    follow = f"{label} · {outcome}"
                elif number > MAX_CHALLENGE_RETRIES and v["failure_kind"] == "challenge_timeout":
                    follow = "No retries left · " + follow
            if source == "batch":
                last = None
                finding = describe(v["failure_kind"], v["status"], v["metrics"], v["exit_code"])
            else:
                metadata = json.loads(v["diagnostic"])
                last = metadata.get("last_attempt", {})
                finding = describe(v["failure_kind"], v["status"], last.get("metrics"), last.get("exit_code"),
                                   metadata.get("grubhub_controls"))
            shot_visit = v if source == "batch" else {**v, "attempt": metadata.get("attempt_id")}
            check_toast = p == "toast" and last and v["failure_kind"] == "toast_pickup_unverified"
            attempt = matching_attempt(archive, shot_visit, last) if images is not None or check_toast else None
            if check_toast and attempt:
                from shallow_toast import saved_empty_menu
                empty = saved_empty_menu(last.get("target", {}), attempt / "toast.json.discovery.json")
                if empty:
                    finding = describe(empty["reason"], v["status"], {"toast_menu_mode": empty["mode"]})
            shots = screenshot_links(images, attempt) if images is not None else []
            issues.append(dict(provider=p, restaurant=v["restaurant"], city=v["city"] or "",
                               menu_url=listing_url(p, v["menu_url"]), screenshots=shots,
                               source=source, batch_number=batch_number, follow=follow, **finding))
    providers = []
    for p, name in PROVIDERS.items():
        hold = batch["holds"].get(p)
        job = batch["jobs"].get(p)
        state = hold["status"] if hold else "Working" if job else "Ready"
        if not job and not hold and not counts[p]["pending"]:
            state = "Finished" if counts[p]["done"] else "No visits"
        if n := batch["restricted"].get(p):
            state += f" · {n} setup{'s' if n != 1 else ''} paused"
        providers.append(dict(key=p, name=name, state=state, job=job, second=batch["jobs"].get(p+"-2"), hold=hold,
                              **{k: counts[p][k] for k in ("planned", "done", "failed", "menus", "pilot")}))
    return dict(time=local(now), status=status, alert=alert, through=through, scope=SCOPE[through],
                batch=batch, providers=providers, completed=completed, remaining=remaining,
                rate=rate, eta=eta, provisional=len(provisional), exhausted=len(unfilled-retryable),
                covered=len(covered), reused=len(reused), goal=len(reused | targets),
                scope_covered=len((reused | targets) & covered), dishes=dishes,
                menus=dict(Counter(m["status"] for m in menus)), issues=issues[::-1],
                failed=sum(p["failed"] for p in providers), pilot=sum(p["pilot"] for p in providers),
                planned=len(plan.listings) - len(skipped), prepared_food_holds=len(plan.food_holds),
                prepared_food_held_listings=len(plan.food_keys), retired_listings=len(plan.retired))


def report(data):
    b = data["batch"]
    print(f'{data["status"]} · {data["scope"]} · {data["time"]}')
    if b["errors"]:
        print("Check the audit and supervisor log before restarting.")
    if b["stale"]:
        print("No recent health report. Job status may be outdated.")
    if data["prepared_food_held_listings"]:
        print(f'Listings held for prepared menu review · {data["prepared_food_held_listings"]}')
    if b["active"]:
        print(f'Batch {b["number"]} · {b["phase"]} · {b["done"]}/{b["total"]} finished · '
              f'{len(b["jobs"])} in flight · {data["provisional"]} awaiting import')
        if b.get("launch_limit"):
            print(f'{b["attendance"]} · Launch cutoff {b["launch_limit"]}')
    if totals := b["challenges"].get("all"):
        print(f'Batch {b["number"]} challenges · {totals["challenged"]}/{totals["observed"]} observed visits · '
              f'{totals["cleared"]} cleared · {totals["timed_out"]} timed out')
    for p in data["providers"]:
        if p["hold"]:
            print(f'{p["name"]} · {p["state"]} · {p["hold"]["reason"]}')
        elif p["key"] in b["restricted"]:
            print(f'{p["name"]} · {p["state"]}')
    print(f'{data["scope_covered"]:,}/{data["goal"]:,} locations with menus ({data["reused"]:,} reused) · '
          f'{data["dishes"]:,} dish rows · {data["exhausted"]} out of alternatives')
    unit = "visits" if data["through"] == "depth" else "locations"
    finish = data["eta"] or ("pending" if data["remaining"] or b["active"] else "done")
    pace = f'{data["rate"]} visits/h · ' if data["rate"] else ""
    print(f'{data["completed"]:,} new visits · {data["remaining"]:,} {unit} left · {pace}ETA {finish}')
    reasons = Counter(i["reason"] for i in data["issues"] if i["source"] != "pilot")
    print(f'{data["failed"]} unsuccessful visits · {data["pilot"]} earlier pilot issues excluded')
    if reasons:
        print(" · ".join(f"{reason} ({count})" for reason, count in reasons.most_common(4)))
    print("Full queue · " + " · ".join(f'{p["name"]} {p["done"]}/{p["planned"]}'
                                       + (f' ({p["failed"]} failed)' if p["failed"] else "")
                                       for p in data["providers"]))
    if b["health"]:
        h = b["health"]
        print(f'CPU {h["cpu_mean_pct"]}% (peak {h["cpu_peak_pct"]}%) · '
              f'{h["min_available_mb"]:,} MiB available · {h["disk_free_mb"]:,} MiB free · {h["time"]}')


def page(data, live=False):
    template = Path(__file__).with_suffix(".html").read_text()
    assets = PROJECT / "mockups/search"
    license_file = assets / "figtree-license.txt"
    if not live and license_file.is_file():
        notice = escape(license_file.read_text())
        template = template.replace("</body>", f'<template id="font-license">{notice}</template>\n</body>')
    for token, path, kind in [("LOGO", "logos/bite.svg", "image/svg+xml"), ("FONT", "figtree.woff2", "font/woff2")]:
        asset = assets / path
        available = asset.is_file() and (token != "FONT" or license_file.is_file())
        url = f"data:{kind};base64,{base64.b64encode(asset.read_bytes()).decode()}" if available else ""
        template = template.replace(f"@{token}@", url)
    config = json.dumps(dict(data=data, refresh=REFRESH if live else 0), allow_nan=False)
    return template.replace("@CONFIG@", config.replace("<", r"\u003c"))


def server(port, load, *, images=None):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            allowed = {f"{host}:{self.server.server_port}" for host in ("localhost", "127.0.0.1")}
            if self.headers.get("Host") not in allowed:
                return self.send_error(403)
            if images is not None and (path := images.get(self.path)):
                try:
                    if path.resolve() != path or not path.is_file():
                        return self.send_error(404)
                    body = path.read_bytes()
                except OSError:
                    return self.send_error(404)
                if not body.startswith(b"\x89PNG\r\n\x1a\n"):
                    return self.send_error(404)
                return self.respond(body, "image/png")
            if self.path not in ("/", "/status.json"):
                return self.send_error(404)
            html = self.path == "/"
            try:
                data = load()
                body = (page(data, True) if html else json.dumps(data, allow_nan=False)).encode()
            except (KeyError, ValueError, OSError, sqlite3.Error):
                return self.send_error(503, "Check local catalog and campaign checkpoint")
            self.respond(body, ("text/html" if html else "application/json") + "; charset=utf-8")

        def respond(self, body, content_type):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Security-Policy", "default-src 'none'; script-src 'unsafe-inline'; "
                             "style-src 'unsafe-inline'; font-src data:; img-src data:; connect-src 'self'; "
                             "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, default=OUT / "plan")
    parser.add_argument("--db", type=Path, default=OUT / "catalog.sqlite")
    parser.add_argument("--root", type=Path, default=ROOT)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--serve", type=int, nargs="?", const=8791, metavar="PORT", help="Serve on loopback only")
    mode.add_argument("--html", type=Path, help="Write a standalone snapshot to a new path")
    mode.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    plan = Campaign(args.plan, catalog.blind_set())
    images = {} if args.serve is not None else None

    def load():
        return snapshot(plan, args.db, args.root, images=images)

    data = load()
    if args.serve is not None:
        with server(args.serve, load, images=images) as http:
            print(f"Dashboard at http://127.0.0.1:{http.server_port}/", flush=True)
            try:
                http.serve_forever()
            except KeyboardInterrupt:
                pass
    elif args.html:
        with args.html.open("x", encoding="utf-8") as stream:
            stream.write(page(data))
    elif args.json:
        print(json.dumps(data, indent=2, allow_nan=False))
    else:
        report(data)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
        sys.exit(f"Cannot read progress: {exc}")
