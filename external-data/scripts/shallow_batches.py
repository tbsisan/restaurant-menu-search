"""Read a frozen shallow campaign and select the next disjoint group of visits."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

from grubhub_control_evidence import TRANSIENT_CONTROLS, transient_controls
from plan_shallow_campaign import BIG, SECONDS, SMALL
from prepared_food_reviews import held_branches, on_hold
from restaurant_status_reviews import retired_target
from shallow_catalog import SEARCHABLE, listing_key
from shallow_harvest import load_targets

STAGES = ("breadth", "branches", "depth")
DEFAULT_SIZE = 300
# One independent launch ledger per batch must fit the scheduler's retained history.
MAX_SIZE = 500
MAX_CHALLENGE_RETRIES = 2


@dataclass
class Selection:
    phase: str
    targets: list[dict]
    fallbacks: int = 0
    reassigned: int = 0
    held: int = 0


class Campaign:
    def __init__(self, plan: Path, sealed):
        source = (plan / "summary.json").read_bytes()
        self.digest = hashlib.sha256(source).hexdigest()
        summary = json.loads(source)
        self.listings = {}
        self.by_branch = defaultdict(list)
        self.primary = {s: [] for s in STAGES[:2]}
        self.order = []
        self.expected_reuse = summary["reused_locations"]
        phases = summary["phases"]
        names = [*self.primary, *(f"depth-{i}" for i in range(1, len(phases) + 1))]
        if not phases or phases.keys() - set(names):
            raise ValueError("Unknown or empty campaign phases")
        branch_providers = set()
        for phase in names:
            if phase not in phases:
                continue
            path = plan / (phase + ".jsonl")
            jobs = load_targets(path)
            if (hashlib.sha256(path.read_bytes()).hexdigest() != phases[phase]["sha256"]
                    or len(jobs) != phases[phase]["jobs"]):
                raise ValueError(f"Changed campaign manifest {phase}")
            for job in jobs:
                t = job.row
                cid, provider = t["canonical_id"], t["provider"]
                key = listing_key(provider, t["url"])
                if (key != t["listing_key"] or key in self.listings or cid in sealed[0] or key in sealed[1]
                        or (cid, provider) in branch_providers):
                    raise ValueError(f"Duplicate, sealed or mismatched listing for {cid} on {provider}")
                if phase in self.primary:
                    if cid in self.by_branch:
                        raise ValueError(f"Two primary visits for {cid}")
                    self.primary[phase].append(cid)
                branch_providers.add((cid, provider))
                self.listings[key] = t
                self.order.append(key)
                self.by_branch[cid].append(key)
        if len(self.listings) != summary["scheduled_listings"]:
            raise ValueError("Campaign listing count differs from summary")
        # Retain the signed-off roster for checking old receipts. Apply newer
        # branch decisions only to scheduling, including depth and retries.
        branches_on_hold = held_branches(self.listings.values())
        self.food_keys = {key for key, t in self.listings.items()
                          if t["canonical_id"] in branches_on_hold or on_hold(t)}
        self.retired = {key: review for key, t in self.listings.items() if (review := retired_target(t))}
        self.excluded_keys = self.food_keys | self.retired.keys()
        self.food_holds = {cid for cid, keys in self.by_branch.items() if self.food_keys.issuperset(keys)}
        excluded_branches = {cid for cid, keys in self.by_branch.items() if self.excluded_keys.issuperset(keys)}
        for phase, branches in self.primary.items():
            self.primary[phase] = [cid for cid in branches if cid not in excluded_branches]
        self.order = [k for k in self.order if k not in self.excluded_keys]

    def select(self, seen, covered, held, through, size, seconds=None, *, requeue=frozenset()):
        """Use all available providers to find one menu, then consume unused depth."""
        if not 1 <= size <= MAX_SIZE or through not in STAGES:
            raise ValueError("Invalid batch size or phase")
        waiting = 0
        for phase, branches in self.primary.items():
            retries, fresh, revisits = [], [], []
            for cid in branches:
                if cid in covered:
                    continue
                keys = self.by_branch[cid]
                remaining = [self.listings[k] for k in keys if k not in seen and k not in self.excluded_keys]
                options = [t for t in remaining if t["provider"] not in held]
                if not options:
                    again = [self.listings[k] for k in keys if k in requeue and k not in self.excluded_keys]
                    eligible = [t for t in again if t["provider"] not in held]
                    if eligible:
                        revisits.append((cid, eligible))
                    else:
                        waiting += bool(remaining or again)
                    continue
                # A failed reassignment also merits priority if the original
                # primary is still unvisited. Consume the actual listing key.
                (retries if len(remaining) < len(keys) else fresh).append((cid, options))
            # A same-listing retry is last in its phase. Keep the normal
            # priority for unused providers at a branch without a menu.
            choices = (retries + fresh + revisits)[:size]
            if choices:
                selected = _balance(choices, seconds) if seconds else {c: ts[0] for c, ts in choices}
                jobs = [selected[c] for c, _ in choices]
                fallback = min(size, len(retries))
                changed = sum(t["listing_key"] != self.by_branch[t["canonical_id"]][0]
                              for t in jobs[fallback:fallback+len(fresh)])
                return Selection(phase, jobs, fallbacks=fallback, reassigned=changed, held=waiting)
            if phase == through:
                return Selection(phase, [], held=waiting)

        # A fallback may have consumed a depth listing and left the original
        # primary unused. Include either, exactly once, even after a restart.
        targets = {}
        for key in [k for k in self.order if k not in seen] + [k for k in self.order if k in requeue]:
            t = self.listings[key]
            if t["provider"] in held:
                waiting += 1
                continue
            targets.setdefault(t["canonical_id"], t)
            if len(targets) == size:
                break
        return Selection("depth", list(targets.values()), held=waiting)


def _balance(choices, seconds):
    """Rebalance only unstarted jobs, using measured campaign times when available."""
    load = Counter()
    result = {}
    for cid, options in sorted(choices, key=lambda pair: len(pair[1])):
        by_provider = {t["provider"]: t for t in options}
        pr = next((p for p in SMALL if p in by_provider), None)
        if not pr:
            pr = min((p for p in BIG if p in by_provider),
                     key=lambda p: load[p] + seconds.get(p, SECONDS[p]))
            load[pr] += seconds.get(pr, SECONDS[pr])
        result[cid] = by_provider[pr]
    return result


def coverage(conn):
    seen, covered = set(), set()
    for row in conn.execute("SELECT canonical_id, listing_key, status FROM visits"):
        seen.add(row["listing_key"])
        if row["status"] in SEARCHABLE:
            covered.add(row["canonical_id"])
    return seen, covered


def challenge_retries(conn, plan):
    """Map a timed-out listing to its next retry number, counting committed visits only."""
    eligible = {}
    for row in conn.execute("""
            SELECT v.listing_key, v.canonical_id, v.provider, v.metadata_json,
                   (SELECT count(*) FROM visits WHERE listing_key=v.listing_key) AS attempts
            FROM visits v WHERE v.status='failed' AND v.failure_kind='challenge_timeout'
              AND NOT EXISTS (SELECT 1 FROM visits newer
                              WHERE newer.listing_key=v.listing_key AND newer.id>v.id)"""):
        key = row["listing_key"]
        target = plan.listings.get(key)
        if (row["attempts"] > MAX_CHALLENGE_RETRIES or not target or key in plan.excluded_keys
                or row["canonical_id"] != target["canonical_id"] or row["provider"] != target["provider"]):
            continue
        last = json.loads(row["metadata_json"]).get("last_attempt", {})
        if (last.get("status") == "failed" and last.get("failure_kind") == "challenge_timeout"
                and last.get("target") == target):
            eligible[key] = row["attempts"]
    return eligible


def control_retries(conn, plan):
    """The original failed visit authorizes at most one later campaign visit."""
    eligible = set()
    for row in conn.execute("""SELECT listing_key, canonical_id, failure_kind, metadata_json
            FROM visits WHERE provider='grubhub' AND status='failed' AND NOT EXISTS
            (SELECT 1 FROM visits other WHERE other.listing_key=visits.listing_key AND other.id!=visits.id)"""):
        key, reason = row["listing_key"], row["failure_kind"]
        target = plan.listings.get(key)
        if (not target or key in plan.excluded_keys or target["canonical_id"] != row["canonical_id"]
                or reason not in TRANSIENT_CONTROLS):
            continue
        meta = json.loads(row["metadata_json"])
        last = meta.get("last_attempt", {})
        if last.get("status") != "failed" or last.get("target") != target:
            continue
        state = last.get("metrics", {}).get("grubhub_controls", {}).get("state", {})
        # Older visits did not have a reload. Only explicitly reviewed
        # legacy timeouts may enter this queue, never every old failure.
        if (meta.get("grubhub_control_review", {}).get("retry") is True
                and last.get("failure_kind") == "order_controls_timeout"):
            state = meta.get("grubhub_controls", {}).get("state", {})
        elif state.get("control_reload") not in TRANSIENT_CONTROLS or last.get("failure_kind") != reason:
            continue
        if transient_controls(reason, state, target.get("store_id")):
            eligible.add(key)
    return eligible


def preview(campaign, seen, covered, through, size, *, requeue=frozenset(), seconds=None):
    """Project success using stable provider weights and ignoring temporary holds."""
    seen, covered, requeue = set(seen), set(covered), set(requeue)
    batches, counts = [], Counter()
    while True:
        group = campaign.select(seen, covered, set(), through, size, seconds, requeue=requeue)
        if not group.targets:
            break
        batches.append(dict(phase=group.phase, jobs=len(group.targets),
                            providers=dict(Counter(t["provider"] for t in group.targets))))
        counts[group.phase] += len(group.targets)
        for t in group.targets:
            seen.add(t["listing_key"])
            requeue.discard(t["listing_key"])
            covered.add(t["canonical_id"])
    return dict(plan_sha256=campaign.digest, through=through, visits=sum(counts.values()),
                prepared_food_holds=len(campaign.food_holds), prepared_food_held_listings=len(campaign.food_keys),
                retired_listings=len(campaign.retired),
                phase_visits=dict(counts), batches=batches)
