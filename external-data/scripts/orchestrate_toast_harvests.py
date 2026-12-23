#!/usr/bin/env python3
"""Schedule small, resumable Toast takeout harvest batches across warmed profiles.

This is deliberately a thin Toast-specific supervisor over
``scrape_toast_menu.py``. The worker owns live menu discovery, option-modal
capture, safe checkpointing, proxy validation, and tab recovery. This script
only chooses when to start a small saved batch and which idle warmed profile
should perform it.

The comparison cohort is the source of Toast targets. Only takeout is supported
here: delivery semantics have not yet been validated for Toast.

Dry-run is the default. Use ``--run`` to start worker processes.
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
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests

from camoufox_rest_health import is_official_backend
from menu_capture_storage import atomic_json, CheckpointError
from toast_capture_storage import read_toast_checkpoint, same_toast_source, STORAGE_ERROR_EXIT_CODE
from toast_harvest_state import checkpoint_progress

from menu_harvest_orchestrator_core import (
    browser_worker_receipt,
    HarvestProvider,
    run_dispatch,
    sampling_cli_flags,
    validate_dispatch_args,
    jittered_mean_per_section,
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
SCRAPER = ROOT / "external-data/scripts/scrape_toast_menu.py"
DEFAULT_COHORT = ROOT / "external-data/menu-scraping/recent-doordash-pos-comparison-cohort.md"
DEFAULT_OUTPUT_DIR = ROOT / "external-data/menu-scraping/toast_spike"
DEFAULT_STATE = ROOT / "external-data/raw-untracked/toast-orchestrator-state.local.json"
DEFAULT_LOG_DIR = ROOT / "external-data/raw-untracked/toast-orchestrator-logs"
DEFAULT_MEAN_PER_SECTION_JITTER = 0.20
TAKEOUT_MODE = "takeout"


@dataclass(frozen=True)
class ToastTarget:
    name: str
    city: str
    ordering_url: str

    @property
    def key(self) -> str:
        return f"{slugify(self.name)}:{slugify(self.city)}"


def slugify(value: str) -> str:
    value = value.casefold().replace("&", " and ")
    value = re.sub(r"[^a-z0-9]+", "-", value)
    return value.strip("-") or "restaurant"


def parse_cohort(path: Path) -> list[ToastTarget]:
    """Read only complete Toast rows from the human-editable cohort table."""
    targets: list[ToastTarget] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.startswith("|") or raw.startswith("| ---"):
            continue
        cells = [cell.strip() for cell in raw.strip().strip("|").split("|")]
        if len(cells) < 6 or not cells[0].isdigit() or cells[4].casefold() != "toast":
            continue
        url = cells[5]
        if not url.startswith(("https://", "http://")):
            continue
        targets.append(ToastTarget(cells[1], cells[2], url))
    if not targets:
        raise ValueError(f"no Toast rows found in cohort {path}")
    return targets


def profile_ids(profile_map_path: Path, explicit: list[str] | None) -> list[str]:
    """Default to the static-proxy warmed profiles, excluding residential discovery."""
    return core_profile_ids(profile_map_path, explicit, prefix="doordash-warmup-")


_ARTIFACT_SOURCE_CACHE: dict[Path, tuple[tuple[int, int, int], str | None, bool]] = {}


_NON_CHECKPOINT_SUFFIXES = (
    ".dayparts.json",
    ".daypart-assessment.json",
    ".discovery.json",
    ".discovery-history.json",
    ".attempts.json",
)


def compatible_artifacts(output_dir: Path, target: ToastTarget) -> list[Path]:
    """Find raw checkpoints for exactly this Toast order URL, regardless of filename."""
    matches: list[Path] = []
    for path in output_dir.glob("*.json"):
        if path.name.endswith(_NON_CHECKPOINT_SUFFIXES):
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        cached = _ARTIFACT_SOURCE_CACHE.get(path)
        if cached is not None and cached[0] == sig:
            saved_url, is_valid = cached[1], cached[2]
        else:
            try:
                document = read_toast_checkpoint(path)
            except CheckpointError:
                _ARTIFACT_SOURCE_CACHE[path] = (sig, None, False)
                continue
            saved_url = document.get("source_url") if document is not None else None
            is_valid = document is not None
            _ARTIFACT_SOURCE_CACHE[path] = (sig, saved_url, is_valid)
        if is_valid and same_toast_source(saved_url, target.ordering_url):
            matches.append(path)
    return matches


def batch_path(output_dir: Path, target: ToastTarget) -> Path:
    """Continue the newest compatible artifact instead of duplicating a harvest."""
    matches = compatible_artifacts(output_dir, target)
    if matches:
        return max(matches, key=lambda candidate: candidate.stat().st_mtime)
    return output_dir / f"{slugify(target.name)}-{slugify(target.city)}-takeout-incremental-harvest.json"


def harvest_metrics(path: Path, *, source_url: str | None = None) -> dict[str, Any]:
    """Read the small Toast checkpoint summary needed for scheduling decisions."""
    empty = {
        "successful": 0,
        "successful_item_ids": [],
        "active_batch_items": 0,
        "active_batch_pending": 0,
        "artifact_complete": False,
        "live_unique_items": 0,
        "terminal_modal_failure_ids": [],
        "checkpoint_error": None,
        "deferred_items": 0,
        "inventory_complete": False,
        "inventory_rechecked": False,
    }
    try:
        document = read_toast_checkpoint(path, source_url=source_url)
    except CheckpointError as exc:
        return {**empty, "checkpoint_error": exc.reason}
    if document is None:
        return empty
    return {**empty, **checkpoint_progress(document,output=path)}


def terminal_failure_blocks(metrics: dict[str, Any]) -> bool:
    """Only block once no remaining live item can be usefully scheduled.

    A terminal modal failure in one small batch must not prevent later batches
    from collecting other unsampled items. It becomes a manual-review blocker
    once every currently known live item is either captured or terminally
    failed.
    """
    terminal = metrics["terminal_modal_failure_ids"]
    live = metrics["live_unique_items"]
    return metrics.get('inventory_complete') is True and bool(terminal) and live > 0 and metrics["successful"] + len(terminal) >= live


def completed_work_keys(targets: list[ToastTarget], output_dir: Path) -> set[tuple[str, str]]:
    return {
        (target.key, TAKEOUT_MODE)
        for target in targets
        if harvest_metrics(batch_path(output_dir, target), source_url=target.ordering_url)["artifact_complete"]
    }


def recent_artifact_keys(
    targets: list[ToastTarget], output_dir: Path, cooldown: dt.timedelta,
) -> set[str]:
    cutoff = time.time() - cooldown.total_seconds()
    return {
        target.key
        for target in targets
        if (path := batch_path(output_dir, target)).exists() and path.stat().st_mtime >= cutoff
    }


def worker(args: argparse.Namespace) -> int:
    target = ToastTarget(**json.loads(args.target_json))
    profile_id = worker_profile_id(args.profile_id)
    done_path = Path(args.done_file)
    output = Path(args.output)
    before = harvest_metrics(output, source_url=target.ordering_url)
    after = before
    exit_code = 1
    route_validated = False
    try:
        if before['checkpoint_error']:
            exit_code = STORAGE_ERROR_EXIT_CODE
            print(f"Toast checkpoint blocked: {before['checkpoint_error']}: {output}", file=sys.stderr)
            return exit_code
        pool = json.loads(Path(args.pool).read_text(encoding="utf-8"))
        profile_map = json.loads(Path(args.profile_map).read_text(encoding="utf-8"))
        env = os.environ.copy()
        resolved = resolve_profile(pool, profile_map, profile_id, load_export_file(Path(args.secrets)))
        require_resolved_route(resolved, 'Toast worker')
        route_validated = True
        env.update(resolved)
        # The resolver retains legacy names for other scrapers; never inherit a
        # different route through a parent CAMOUFOX_* environment variable.
        for key, value in resolved.items():
            if key.startswith("CAMOFOX_"):
                env[key.replace("CAMOFOX_", "CAMOUFOX_", 1)] = value
        cmd = [
            sys.executable, str(SCRAPER), target.ordering_url, str(output),
            "--user", profile_id, *location_flags(env, "toast", target),
            "--pacing", args.pacing,
            "--restaurant-slug", slugify(f"{target.name}-{target.city}"),
            "--menu-scraping-root", str(ROOT / "external-data/menu-scraping"),
            "--sweep-dayparts",  # Once a store is complete, add the menus it is not offering right now.
        ]
        if getattr(args, "target_fraction", None) is not None:
            cmd += ["--incremental-target-fraction", str(args.target_fraction)]
        else:
            cmd += ["--incremental-mean-per-section", str(args.mean_per_section)]
        if getattr(args, "max_per_section", None) is not None:
            cmd += ["--incremental-max-per-section", str(args.max_per_section)]
        if (getattr(args, "overlap_rate", 0.0) or 0.0) > 0:
            cmd += ["--incremental-overlap-rate", str(args.overlap_rate)]
        process = subprocess.run(cmd, env=env, check=False)
        exit_code = process.returncode
        return exit_code
    finally:
        after = harvest_metrics(output, source_url=target.ordering_url)
        metrics = {
            "successful_before": before["successful"],
            "successful_after": after["successful"],
            # A disappeared success must not cancel out a newly captured item.
            "new_successful": len(set(after['successful_item_ids']) - set(before['successful_item_ids'])),
            "active_batch_items": after["active_batch_items"],
            "active_batch_pending": after["active_batch_pending"],
            "deferred_items": after["deferred_items"],
            "artifact_complete": after["artifact_complete"],
            "terminal_modal_failure_ids": after["terminal_modal_failure_ids"],
            "checkpoint_error": after["checkpoint_error"],
            "local_storage_error": exit_code == STORAGE_ERROR_EXIT_CODE,
        }
        # A terminal item-modal failure is a restaurant artifact problem, not
        # proof that a proxy/profile is unhealthy. It is surfaced and blocked
        # by the supervisor once the rest of the current menu is exhausted.
        unproductive = (
            worker_is_unproductive(exit_code, metrics)
            and not after["terminal_modal_failure_ids"]
            and exit_code != STORAGE_ERROR_EXIT_CODE
            and not after["checkpoint_error"]
        )
        try:
            if route_validated and exit_code != STORAGE_ERROR_EXIT_CODE:
                close_current_tab_only(profile_id)
        except (requests.RequestException, RuntimeError):
            pass
        atomic_json(done_path, browser_worker_receipt(exit_code, metrics, unproductive))


def launch_worker(
    *, profile_id: str, target: ToastTarget, mean_per_section: float,
    args: argparse.Namespace, state: dict[str, Any],
) -> dict[str, Any]:
    job_id = uuid.uuid4().hex[:12]
    args.log_dir.mkdir(parents=True, exist_ok=True)
    output = batch_path(args.output_dir, target)
    log_path = args.log_dir / f"{iso().replace(':', '')}-{job_id}.log"
    done_path = args.log_dir / f"{job_id}.done.json"
    worker_args = [
        sys.executable, str(Path(__file__).resolve()), "--_worker",
        "--profile-id", profile_id,
        "--target-json", json.dumps(target.__dict__),
        *sampling_cli_flags(state, args, mean_per_section),
        "--pacing", args.pacing,
        "--output", str(output), "--done-file", str(done_path),
        "--pool", str(args.pool), "--profile-map", str(args.profile_map),
        "--secrets", str(args.secrets),
    ]
    with log_path.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(worker_args, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    job = {
        "job_id": job_id, "pid": process.pid, "profile_id": profile_id,
        "target_key": target.key, "target_name": target.name, "city": target.city,
        "mode": TAKEOUT_MODE, "mean_per_section": mean_per_section,
        "configured_mean_per_section": args.mean_per_section,
        "mean_per_section_jitter": args.mean_per_section_jitter,
        "started_at": iso(), "output": str(output), "log": str(log_path),
        "done_file": str(done_path), "status": "running",
    }
    state["jobs"][job_id] = job
    return job


def provider_adapter(args: argparse.Namespace) -> HarvestProvider:
    def blocked(targets):
        result = {}
        for target in targets:
            metrics = harvest_metrics(batch_path(args.output_dir,target), source_url=target.ordering_url)
            if metrics['checkpoint_error']:
                result[(target.key,TAKEOUT_MODE)] = {"reason": metrics['checkpoint_error']}
            elif terminal_failure_blocks(metrics):
                result[(target.key,TAKEOUT_MODE)] = {
                    "reason":"terminal_toast_modal_failures",
                    "item_ids":metrics["terminal_modal_failure_ids"],
                }
        return result

    return HarvestProvider(
        name="toast", modes=(TAKEOUT_MODE,),
        load_targets=lambda:parse_cohort(args.restaurants),
        completed=lambda targets:completed_work_keys(targets,args.output_dir),
        recent=lambda targets,cooldown:recent_artifact_keys(targets,args.output_dir,cooldown),
        output_path=lambda target,mode:batch_path(args.output_dir,target),
        launch=lambda profile,target,mode,mean,state:launch_worker(
            profile_id=profile,target=target,mean_per_section=mean,args=args,state=state),
        blocked=blocked,
    )


def scheduler(args: argparse.Namespace) -> int:
    return run_dispatch(args,[provider_adapter(args)])


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--restaurants", type=Path, default=DEFAULT_COHORT)
    p.add_argument("--profile-id", action="append", help="profile to use; repeat to override the warmed static pool")
    p.add_argument("--rotate-proxies",action="store_true",help="require a different route from the preceding batch and this target's previous batch")
    p.add_argument("--continuous",action="store_true",help="dispatch as soon as capacity is free, without Poisson start gaps")
    p.add_argument("--pool", type=Path, default=DEFAULT_POOL)
    p.add_argument("--profile-map", type=Path, default=DEFAULT_PROFILE_MAP)
    p.add_argument("--secrets", type=Path, default=DEFAULT_SECRETS)
    p.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    p.add_argument("--state", type=Path, default=DEFAULT_STATE)
    p.add_argument("--log-dir", type=Path, default=DEFAULT_LOG_DIR)
    p.add_argument("--mean-per-section", type=float,
                   help="population mean for a worker's Poisson per-section selector")
    p.add_argument("--target-fraction", type=float, default=None,
                   help="proportional menu fraction per run in (0, 1]; jittered by --mean-per-section-jitter")
    p.add_argument("--max-per-section", type=int, default=None,
                   help="optional per-section item cap per browser run")
    p.add_argument("--overlap-rate", type=float, default=0.0,
                   help="fraction in [0, 1] of batch size to revisit from already-captured items on run 2+")
    p.add_argument("--mean-per-section-jitter", type=float, default=DEFAULT_MEAN_PER_SECTION_JITTER,
                   help="bounded relative job-level mean/fraction jitter (default: 0.20 gives +/-20%%; 0 disables)")
    p.add_argument("--average-concurrency", type=float,
                   help="target long-run simultaneous workers; fractional values are valid")
    p.add_argument("--min-concurrency", type=int, default=None,
                   help="immediately refill worker slots while active workers are below this floor")
    p.add_argument("--max-concurrency", type=int, default=None,
                   help="hard cap on simultaneous workers (default: ceil(average-concurrency))")
    p.add_argument("--max-per-provider-concurrency", type=int, default=None,
                   help="hard cap on simultaneous workers hitting the same provider")
    p.add_argument("--provider-cooldown-seconds", type=float, default=0.0,
                   help="minimum seconds between consecutive launches to the same provider")
    p.add_argument("--balance-providers", action="store_true",
                   help="balance launches across eligible providers with the fewest active workers")
    p.add_argument("--same-restaurant-cooldown-hours", type=float, default=24.0)
    p.add_argument("--same-restaurant-profile-cooldown-hours", type=float, default=None,
                   help="optional minimum time before the same browser profile or proxy route revisits the same restaurant")
    p.add_argument("--poll-seconds", type=float, default=30.0)
    p.add_argument("--duration-ema-alpha", type=float, default=0.25)
    p.add_argument("--max-unproductive-attempts", type=int, default=2)
    p.add_argument("--pacing", choices=("human", "fast"), default="human")
    p.add_argument("--random-seed", type=int, help="optional reproducible scheduler randomness for a test run")
    p.add_argument("--run", action="store_true", help="launch jobs; otherwise report a plan")
    p.add_argument("--once", action="store_true", help="perform one scheduling poll then exit")
    p.add_argument("--status", action="store_true", help="report registered workers and exit")
    p.add_argument("--unpause-profile", action="append", help="clear a recorded profile pause; repeat as needed")
    p.add_argument("--clear-blocked-work", action="store_true", help="clear all Toast work circuit breakers")
    p.add_argument("--_worker", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--target-json", help=argparse.SUPPRESS)
    p.add_argument("--output", help=argparse.SUPPRESS)
    p.add_argument("--done-file", help=argparse.SUPPRESS)
    return p


def main() -> int:
    args = parser().parse_args()
    if args._worker:
        required = ("profile_id", "target_json", "output", "done_file")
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
