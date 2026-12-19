#!/usr/bin/env python3
"""Schedule small, resumable DoorDash menu-harvest batches across warmed profiles.

This is deliberately a thin supervisor over ``spike_doordash_network_capture.py``:
the existing scraper remains responsible for browser recovery, item discovery,
per-item checkpoints, and replaying an interrupted active batch.

The scheduler controls *when* a new batch starts.  ``--average-concurrency``
means a time-average, including fractional values.  It is implemented as a
Poisson stream of batch starts whose rate is ``concurrency / mean_duration``;
the duration estimate is updated from completed jobs.  A hard cap of
``ceil(average-concurrency)`` prevents short bursts from using every profile.

``--mean-per-section`` is a population mean, not a fixed setting imposed on
every worker: each dispatched job receives a uniformly jittered mean within
``--mean-per-section-jitter`` of it.  The worker then independently takes
Poisson draws for its remaining menu sections using that job-specific mean.

Dry-run is the default.  Use ``--run`` to start worker processes.

Examples:
  # Inspect the next eligible batch without touching DoorDash.
  python external-data/scripts/orchestrate_doordash_harvests.py \
      --mean-per-section 1.9 --average-concurrency 0.65 --once

  # Run continuously; pickup and delivery for one restaurant are spaced apart.
  python external-data/scripts/orchestrate_doordash_harvests.py \
      --run --mean-per-section 1.9 --average-concurrency 1.8 --order-mode both
"""

from __future__ import annotations

from scrape_network_policy import require_resolved_route

import argparse
import datetime as dt
import json
import os
import random
import re
import subprocess
import sys
import time
import urllib.parse
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from camoufox_rest_health import is_official_backend
from menu_capture_storage import atomic_json, validate_object
from spike_doordash_network_capture import read_harvest_checkpoint
from menu_detail_queue import capture_progress

from menu_harvest_orchestrator_core import (
    HarvestProvider,
    rotating_profile_candidates,
    sampling_cli_flags,
    dispatch_due_at,
    run_dispatch,
    validate_dispatch_args,
    jittered_mean_per_section,
    DEFAULT_DURATION_SECONDS,
    active_profile_ids,
    choose_work,
    close_current_tab_only,
    default_state,
    exponential_interval_seconds,
    iso,
    parse_iso,
    profile_ids as core_profile_ids,
    profile_tabs,
    read_state,
    reap_jobs,
    utcnow,
    worker_is_unproductive,
    worker_profile_id,
    work_key,
    write_state,
)
from harvest_location import location_flags
from resolve_proxy_env import (
    DEFAULT_POOL,
    DEFAULT_PROFILE_MAP,
    DEFAULT_SECRETS,
    load_export_file,
    resolve_profile,
)


ROOT = Path(__file__).resolve().parents[2]
SCRAPER = ROOT / "external-data/scripts/spike_doordash_network_capture.py"
DEFAULT_COHORT = ROOT / "external-data/menu-scraping/recent-doordash-pos-comparison-cohort.md"
DEFAULT_OUTPUT_DIR = ROOT / "external-data/menu-scraping/doordash_spike"
DEFAULT_STATE = ROOT / "external-data/raw-untracked/doordash-orchestrator-state.local.json"
DEFAULT_LOG_DIR = ROOT / "external-data/raw-untracked/doordash-orchestrator-logs"
CAMOFOX_SERVER = "http://localhost:9377"

DEFAULT_MEAN_PER_SECTION_JITTER = 0.20


@dataclass(frozen=True)
class Restaurant:
    name: str
    city: str
    doordash_url: str
    store_id: str

    @property
    def key(self) -> str:
        return f"{self.store_id}:{slugify(self.name)}"


def slugify(value: str) -> str:
    value = value.casefold().replace("&", " and ")
    value = re.sub(r"[^a-z0-9]+", "-", value)
    return value.strip("-") or "restaurant"


def store_id_from_url(url: str) -> str:
    match = re.search(r"/store/(?:[^/?#]*-)?(\d+)(?:/|[?#]|$)", url)
    if not match:
        raise ValueError(f"could not extract DoorDash store id from {url!r}")
    return match.group(1)


def parse_cohort(path: Path) -> list[Restaurant]:
    """Read the deliberately human-editable comparison-cohort Markdown table."""
    restaurants: list[Restaurant] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.startswith("|") or raw.startswith("| ---"):
            continue
        cells = [cell.strip() for cell in raw.strip().strip("|").split("|")]
        if len(cells) < 4 or not cells[0].isdigit():
            continue
        url = cells[3]
        restaurants.append(Restaurant(cells[1], cells[2], url, store_id_from_url(url)))
    if not restaurants:
        raise ValueError(f"no DoorDash rows found in cohort {path}")
    return restaurants


def order_url(url: str, mode: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    original_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    pairs = [(key, value) for key, value in original_pairs if key.casefold() != "pickup"]
    if mode == "pickup":
        # Preserve a supplied parameter's original position when possible;
        # that keeps URLs stable in logs and artifact identity checks.
        replaced = False
        pairs = []
        for key, value in original_pairs:
            if key.casefold() == "pickup":
                if not replaced:
                    pairs.append((key, "true"))
                    replaced = True
            else:
                pairs.append((key, value))
        if not replaced:
            pairs.append(("pickup", "true"))
    return urllib.parse.urlunsplit(parsed._replace(query=urllib.parse.urlencode(pairs)))


def available_modes(mode: str) -> tuple[str, ...]:
    return ("delivery", "pickup") if mode == "both" else (mode,)


def profile_ids(profile_map_path: Path, explicit: list[str] | None) -> list[str]:
    # The named warmed DoorDash profiles are the intended default pool.  Do not
    # accidentally include the Detroit residential Google-discovery profile.
    return core_profile_ids(profile_map_path, explicit, prefix="doordash-warmup-")


def batch_path(output_dir: Path, restaurant: Restaurant, mode: str) -> Path:
    """Reuse an older matching checkpoint before creating a mode-explicit name.

    We already have hand-started harvests whose filenames predate explicit
    pickup/delivery suffixes.  Matching by DoorDash store id, not filename,
    lets the scheduler continue those batches instead of duplicating them.
    """
    prefix = f"{slugify(restaurant.name)}-"
    candidates: list[Path] = []
    for path in output_dir.glob(f"{prefix}*harvest*.json"):
        try:
            document = read_harvest_checkpoint(path)
            if document is None:
                continue
        except (OSError, ValueError):
            continue
        if str(document.get("store_id")) != restaurant.store_id:
            continue
        parsed = urllib.parse.urlsplit(str(document.get("source_url") or ""))
        recorded_pickup = any(key.casefold() == "pickup" and value.casefold() == "true"
                              for key, value in urllib.parse.parse_qsl(parsed.query))
        if recorded_pickup == (mode == "pickup"):
            candidates.append(path)
    if candidates:
        return max(candidates, key=lambda candidate: candidate.stat().st_mtime)
    return output_dir / f"{slugify(restaurant.name)}-{slugify(restaurant.city)}-{mode}-poisson-incremental-harvest.json"


def recently_touched_artifact_keys(
    restaurants: list[Restaurant], output_dir: Path, cooldown: dt.timedelta,
) -> set[str]:
    """Honor the cooldown for manual harvests begun before this scheduler."""
    cutoff = time.time() - cooldown.total_seconds()
    recent: set[str] = set()
    for restaurant in restaurants:
        prefix = f"{slugify(restaurant.name)}-"
        for path in output_dir.glob(f"{prefix}*harvest*.json"):
            try:
                if path.stat().st_mtime >= cutoff:
                    document = read_harvest_checkpoint(path)
                    if document is not None and str(document.get("store_id")) == restaurant.store_id:
                        recent.add(restaurant.key)
                        break
            except (OSError, ValueError):
                continue
    return recent


def completed_work_keys(restaurants: list[Restaurant], output_dir: Path) -> set[tuple[str, str]]:
    """Return restaurant/mode pairs whose compatible harvest is truly complete."""
    completed: set[tuple[str, str]] = set()
    for restaurant in restaurants:
        for mode in ("delivery", "pickup"):
            path = batch_path(output_dir, restaurant, mode)
            if not path.exists():
                continue
            try:
                document = read_harvest_checkpoint(path)
            except (OSError, ValueError):
                continue
            if document is not None and str(document.get("store_id")) == restaurant.store_id and document.get("complete") is True:
                completed.add((restaurant.key, mode))
    return completed


def harvest_metrics(path: Path) -> dict[str, Any]:
    """Read only the small checkpoint summary needed for scheduler health."""
    empty = {"successful": 0, "active_batch_items": 0, "active_batch_pending": 0, "complete": False}
    try:
        document = read_harvest_checkpoint(path)
        if document is None:
            return empty
        items = document.get('items', [])
        validate_object({'items':items}, fields={'items':list})
        harvest = validate_object(document.get('harvest') or {})
        selection = validate_object(harvest.get('selection') or {})
        active_ids = selection.get('active_batch_item_ids', [])
        if not isinstance(active_ids, list):
            return empty
    except (OSError, ValueError):
        return empty
    successful = {str(item.get("item_id")) for item in items if isinstance(item, dict)
                  and isinstance(item.get("item_page"), dict) and item.get("item_id") is not None}
    active = capture_progress((str(item_id) for item_id in active_ids), successful)
    return {
        "successful": len(successful),
        "active_batch_items": active['selected_items'],
        "active_batch_pending": active['pending'],
        "complete": document.get("complete") is True,
    }


def worker(args: argparse.Namespace) -> int:
    restaurant = Restaurant(**json.loads(args.restaurant_json))
    mode = args.mode
    profile_id = worker_profile_id(args.profile_id)
    done_path = Path(args.done_file)
    exit_code = 1
    before = harvest_metrics(Path(args.output))
    after = before
    route_validated = False
    try:
        pool = json.loads(Path(args.pool).read_text(encoding="utf-8"))
        profile_map = json.loads(Path(args.profile_map).read_text(encoding="utf-8"))
        env = os.environ.copy()
        resolved = resolve_profile(pool, profile_map, profile_id, load_export_file(Path(args.secrets)))
        require_resolved_route(resolved, 'Doordash worker')
        route_validated = True
        env.update(resolved)
        # The resolver retains legacy names for other scrapers; never inherit a
        # different route through a parent CAMOUFOX_* environment variable.
        for key, value in resolved.items():
            if key.startswith("CAMOFOX_"):
                env[key.replace("CAMOFOX_", "CAMOUFOX_", 1)] = value
        url = order_url(restaurant.doordash_url, mode)
        common = [sys.executable, str(SCRAPER), "--user", profile_id]
        location = location_flags(env, "doordash", restaurant)
        opened = subprocess.run(common + ["open", url, *location], env=env, check=False)
        exit_code = opened.returncode
        if exit_code:
            return exit_code
        harvest_cmd = common + [
            "harvest", restaurant.store_id, args.output, *location,
            "--url", url,
            "--pacing", args.pacing,
            "--order-mode", mode,
        ]
        if getattr(args, "target_fraction", None) is not None:
            harvest_cmd += ["--incremental-target-fraction", str(args.target_fraction)]
        else:
            harvest_cmd += ["--incremental-mean-per-section", str(args.mean_per_section)]
        if getattr(args, "max_per_section", None) is not None:
            harvest_cmd += ["--incremental-max-per-section", str(args.max_per_section)]
        if (getattr(args, "overlap_rate", 0.0) or 0.0) > 0:
            harvest_cmd += ["--incremental-overlap-rate", str(args.overlap_rate)]
        harvest = subprocess.run(harvest_cmd, env=env, check=False)
        exit_code = harvest.returncode
        return exit_code
    finally:
        after = harvest_metrics(Path(args.output))
        metrics = {
            "successful_before": before["successful"],
            "successful_after": after["successful"],
            "new_successful": max(0, after["successful"] - before["successful"]),
            "active_batch_items": after["active_batch_items"],
            "active_batch_pending": after["active_batch_pending"],
            "artifact_complete": after["complete"],
        }
        # A Poisson incremental draw can legitimately select zero remaining
        # items.  That is a no-op batch, not evidence that the profile is
        # unhealthy.  A nonempty unfinished batch that made no progress still
        # trips the profile circuit breaker, as does any worker error.
        unproductive = worker_is_unproductive(exit_code, metrics)
        try:
            if route_validated:close_current_tab_only(profile_id)
        except requests.RequestException:
            pass
        done_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_json(done_path, {
            "finished_at": iso(), "exit_code": exit_code,
            "metrics": metrics, "unproductive": unproductive,
        })


def launch_worker(
    *,
    profile_id: str,
    restaurant: Restaurant,
    mode: str,
    mean_per_section: float,
    args: argparse.Namespace,
    state: dict[str, Any],
) -> dict[str, Any]:
    job_id = uuid.uuid4().hex[:12]
    args.log_dir.mkdir(parents=True, exist_ok=True)
    output = batch_path(args.output_dir, restaurant, mode)
    log_path = args.log_dir / f"{iso().replace(':', '')}-{job_id}.log"
    done_path = args.log_dir / f"{job_id}.done.json"
    worker_args = [
        sys.executable, str(Path(__file__).resolve()), "--_worker",
        "--profile-id", profile_id,
        "--restaurant-json", json.dumps(restaurant.__dict__),
        "--mode", mode,
        *sampling_cli_flags(state, args, mean_per_section),
        "--pacing", args.pacing,
        "--output", str(output),
        "--done-file", str(done_path),
        "--pool", str(args.pool),
        "--profile-map", str(args.profile_map),
        "--secrets", str(args.secrets),
    ]
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(worker_args, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    job = {
        "job_id": job_id,
        "pid": process.pid,
        "profile_id": profile_id,
        "restaurant_key": restaurant.key,
        "restaurant_name": restaurant.name,
        "city": restaurant.city,
        "store_id": restaurant.store_id,
        "mode": mode,
        "mean_per_section": mean_per_section,
        "configured_mean_per_section": args.mean_per_section,
        "mean_per_section_jitter": args.mean_per_section_jitter,
        "started_at": iso(),
        "output": str(output),
        "log": str(log_path),
        "done_file": str(done_path),
        "status": "running",
    }
    state["jobs"][job_id] = job
    return job


def provider_adapter(args: argparse.Namespace) -> HarvestProvider:
    return HarvestProvider(
        name="doordash", modes=available_modes(args.order_mode),
        load_targets=lambda:parse_cohort(args.restaurants),
        completed=lambda targets:completed_work_keys(targets,args.output_dir),
        recent=lambda targets,cooldown:recently_touched_artifact_keys(targets,args.output_dir,cooldown),
        output_path=lambda target,mode:batch_path(args.output_dir,target,mode),
        launch=lambda profile,target,mode,mean,state:launch_worker(
            profile_id=profile,restaurant=target,mode=mode,mean_per_section=mean,args=args,state=state),
    )


def scheduler(args: argparse.Namespace) -> int:
    return run_dispatch(args,[provider_adapter(args)])


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--restaurants", type=Path, default=DEFAULT_COHORT)
    p.add_argument("--profile-id", action="append", help="profile to use; repeat to override the warmed DoorDash pool")
    p.add_argument("--rotate-proxies", action="store_true",
                   help="require a different mapped proxy route from the last batch and this restaurant's previous batch")
    p.add_argument("--continuous", action="store_true",
                   help="dispatch as soon as capacity is free, without Poisson start gaps; average-concurrency sets the hard cap")
    p.add_argument("--pool", type=Path, default=DEFAULT_POOL)
    p.add_argument("--profile-map", type=Path, default=DEFAULT_PROFILE_MAP)
    p.add_argument("--secrets", type=Path, default=DEFAULT_SECRETS)
    p.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    p.add_argument("--state", type=Path, default=DEFAULT_STATE)
    p.add_argument("--log-dir", type=Path, default=DEFAULT_LOG_DIR)
    p.add_argument("--mean-per-section", type=float,
                   help="Population mean for a worker's Poisson per-section selector; each job is jittered by --mean-per-section-jitter")
    p.add_argument("--target-fraction", type=float, default=None,
                   help="Proportional menu fraction per run in (0, 1] (e.g. 0.25 for ~4 spaced visits); jittered by --mean-per-section-jitter")
    p.add_argument("--max-per-section", type=int, default=None,
                   help="Optional per-section item cap per browser run (useful with --target-fraction on large sections)")
    p.add_argument("--overlap-rate", type=float, default=0.0,
                   help="Fraction in [0, 1] of batch size to revisit from already-captured items on run 2+ for realistic session overlap")
    p.add_argument("--mean-per-section-jitter", type=float, default=DEFAULT_MEAN_PER_SECTION_JITTER,
                   help="Bounded relative job-level mean/fraction jitter (default: 0.20 gives +/-20%%; 0 disables)")
    p.add_argument("--average-concurrency", type=float,
                   help="target long-run number of simultaneous harvest workers; fractional values are valid")
    p.add_argument("--min-concurrency", type=int, default=None,
                   help="immediately refill worker slots while active workers are below this floor")
    p.add_argument("--max-concurrency", type=int, default=None,
                   help="hard cap on simultaneous harvest workers (default: ceil(average-concurrency))")
    p.add_argument("--max-per-provider-concurrency", type=int, default=None,
                   help="hard cap on simultaneous workers hitting the same provider (e.g. 1 or 2)")
    p.add_argument("--provider-cooldown-seconds", type=float, default=0.0,
                   help="minimum seconds between consecutive launches to the same provider (default: 0)")
    p.add_argument("--balance-providers", action="store_true",
                   help="balance launches across eligible providers with the fewest active workers instead of weighting by target count")
    p.add_argument("--order-mode", choices=("delivery", "pickup", "both"), default="delivery")
    p.add_argument("--same-restaurant-cooldown-hours", type=float, default=24.0,
                   help="minimum time before any other mode/batch for the same restaurant across all profiles (default: 24; e.g. 0.25 = 15 min)")
    p.add_argument("--same-restaurant-profile-cooldown-hours", type=float, default=None,
                   help="optional minimum time before the same browser profile or proxy route revisits the same restaurant")
    p.add_argument("--poll-seconds", type=float, default=30.0)
    p.add_argument("--duration-ema-alpha", type=float, default=0.25)
    p.add_argument("--max-unproductive-attempts", type=int, default=2,
                   help="block a restaurant/mode after this many zero-new-success attempts (default: 2)")
    p.add_argument("--pacing", choices=("human", "human-breaks", "fast"), default="human")
    p.add_argument("--random-seed", type=int, help="optional reproducible scheduler randomness for a test run")
    p.add_argument("--run", action="store_true", help="launch jobs; without this the scheduler only reports a plan")
    p.add_argument("--once", action="store_true", help="perform one scheduling poll then exit")
    p.add_argument("--status", action="store_true", help="report registered workers and exit")
    p.add_argument("--unpause-profile", action="append", help="clear a recorded profile pause; repeat as needed")
    p.add_argument("--clear-blocked-work", action="store_true", help="clear all restaurant/mode circuit breakers")

    # Internal process mode.  It intentionally has no --run switch, so a child
    # cannot accidentally become a second scheduler.
    p.add_argument("--_worker", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--restaurant-json", help=argparse.SUPPRESS)
    p.add_argument("--mode", choices=("delivery", "pickup"), help=argparse.SUPPRESS)
    p.add_argument("--output", help=argparse.SUPPRESS)
    p.add_argument("--done-file", help=argparse.SUPPRESS)
    return p


def main() -> int:
    args = parser().parse_args()
    if args._worker:
        required = ("profile_id", "restaurant_json", "mode", "output", "done_file")
        missing = [name for name in required if not getattr(args, name)]
        if getattr(args, "mean_per_section", None) is None and getattr(args, "target_fraction", None) is None:
            missing.append("mean_per_section|target_fraction")
        if missing:
            raise SystemExit(f"internal worker missing: {', '.join(missing)}")
        return worker(args)
    validate_dispatch_args(args)
    return scheduler(args)


if __name__ == "__main__":
    raise SystemExit(main())
