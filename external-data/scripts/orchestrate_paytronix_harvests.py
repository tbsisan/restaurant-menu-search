#!/usr/bin/env python3
"""Opt-in Paytronix adapter for the shared capture scheduler."""
import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import os
import signal
import subprocess
import sys
import uuid

from menu_capture_storage import artifact_matches, atomic_json, capture_lock, load_checkpoint
from menu_harvest_orchestrator_core import HarvestProvider, iso, run_dispatch, worker_profile_id
from paytronix_contract import PaytronixError, identifier, storefront, timestamp
from paytronix_lifecycle import coverage, is_fresh, now, reconcile_details, replay, sidecar, validate_publication
from resolve_proxy_env import load_export_file, resolve_profile
from scrape_network_policy import require_resolved_route

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_TARGETS = ROOT / "external-data/menu-scraping/provider-discovery-state.jsonl"
DEFAULT_SUPPLEMENTS = ROOT / "external-data/menu-scraping/paytronix-target-supplements.json"
DEFAULT_OUTPUT_DIR = ROOT / "external-data/menu-scraping/paytronix_spike"


@dataclass(frozen=True)
class PaytronixTarget:
    name: str
    city: str
    ordering_url: str
    app_id: str | None = None
    timezone: str = "America/Detroit"

    def __post_init__(self):
        if not self.name or not self.city:
            raise PaytronixError("invalid_target")
        object.__setattr__(self, "ordering_url", storefront(self.ordering_url)[0])
        if self.app_id is not None:
            identifier(self.app_id)

    @property
    def key(self):
        return self.ordering_url


def discover_targets(paths):
    targets = {}
    for path in dict.fromkeys(p for p in paths if p and Path(p).is_file()):
        file = Path(path)
        content = file.read_text()
        if file.suffix == ".jsonl":
            entries = [json.loads(line) for line in content.splitlines() if line.strip()]
        elif file.suffix == ".json":
            document = json.loads(content)
            if document.get("schema_version") != 1 or not isinstance(document.get("targets"), list):
                raise PaytronixError("invalid_saved_targets")
            entries = document["targets"]
        else:
            continue
        for row in entries:
            if row.get("result") in ("permanently_closed", "temporarily_closed", "resolution_failed"):
                continue
            links = [row.get(key) for key in ("ordering_url", "paytronix_url", "pos_url")]
            links.extend(v.get("url") if isinstance(v, dict) else v for v in row.get("ordering_urls", []) or [])
            for link in filter(None, links):
                try:
                    url, _, location = storefront(link)
                except PaytronixError:
                    continue
                if row.get("expected_location_id") not in (None, location):
                    raise PaytronixError("target_location_mismatch")
                previous = targets.get(url)
                app = row.get("app_id")
                if previous and app and previous.app_id and app != previous.app_id:
                    raise PaytronixError("target_app_conflict")
                targets[url] = PaytronixTarget(row["name"], row["city"], url,
                    app or (previous.app_id if previous else None), row.get("timezone", "America/Detroit"))
    return list(targets.values())


def output_path(root, target, mode="pickup"):
    if mode != "pickup":
        raise PaytronixError("unsupported_fulfillment")
    return Path(root) / mode / (hashlib.sha256(target.key.encode()).hexdigest() + ".json")


def failure_effect(kind):
    if kind in {"browser_transport_error", "proxy_verification_error", "route_configuration_error"}:
        return "profile"
    if kind in {"source_data_rejected", "source_authorization", "evidence_invalid"}:
        return "target"
    return "neutral"


def check_target(context, target):
    return (context["source_url"] == target.ordering_url and context["timezone"] == target.timezone
            and (target.app_id is None or context["app_id"] == target.app_id))


def harvest_metrics(output, target, max_age=24, run_id=None):
    metrics = {"state": "missing", "accepted": False, "runtime_verified": False,
               "menu_complete": False, "batch_complete": False, "successful": 0,
               "captured": 0, "latest_attempt": None, "failure_kind": None}
    try:
        attempt = load_checkpoint(sidecar(output, "attempts"), schema_version=1)
        work = load_checkpoint(sidecar(output, "checkpoint"), schema_version=1)
        if attempt:
            if attempt["source_url"] != target.ordering_url:
                raise PaytronixError("attempt_target_mismatch")
            metrics.update(state=attempt["status"], latest_attempt=attempt,
                           failure_kind=attempt.get("failure_kind"))
        if work and work.get("catalog_receipt"):
            context = work["context"]
            if not check_target(context, target):
                raise PaytronixError("checkpoint_target_mismatch")
            try:
                catalog = replay(work["catalog_receipt"], context, max_age)
            except PaytronixError as error:
                if str(error) != "expired_receipt":
                    raise
            else:
                details = reconcile_details(work["receipts"], context, catalog, max_age)
                metrics.update({key: value for key, value in coverage(catalog, work["batch"], details).items()
                                if key in ("successful", "captured")})
        if attempt and attempt["status"] in ("complete", "partial") and (not run_id or run_id == attempt["run_id"]):
            if attempt.get("egress", {}).get("verified") is not True:
                raise PaytronixError("missing_egress_evidence")
            cap = load_checkpoint(output, schema_version=1)
            if not cap or not check_target(cap["context"], target) or cap["run_id"] != attempt["run_id"]:
                raise PaytronixError("publication_attempt_mismatch")
            try:
                progress = validate_publication(cap, max_age)
            except PaytronixError as error:
                if str(error) not in {"expired_receipt", "published_detail_mismatch"}:
                    raise
                metrics["state"] = "stale"
            else:
                if attempt.get("publication") and (Path(attempt["publication"]["path"]) != Path(output).resolve()
                        or not artifact_matches(attempt["publication"])):
                    raise PaytronixError("publication_hash_mismatch")
                metrics.update(progress, accepted=True, runtime_verified=True,
                               new_captured=cap["new_captured"], new_successful=cap.get("new_successful", 0))
    except (ValueError, TypeError, KeyError, OSError):
        metrics.update(state="damaged", failure_kind="evidence_invalid")
    effect = failure_effect(metrics["failure_kind"])
    metrics.update(failure_effect=effect, unproductive=effect == "profile",
                   target_failure={"reason": metrics["failure_kind"]} if effect == "target" else None)
    return metrics


def add_options(parser, *, mixed=False):
    parser.add_argument("--paytronix-discovery-state", type=Path, default=DEFAULT_TARGETS if mixed else None)
    parser.add_argument("--paytronix-supplements", type=Path, default=DEFAULT_SUPPLEMENTS)
    parser.add_argument("--paytronix-cohort-only", action="store_true")
    parser.add_argument("--paytronix-server", default="http://localhost:9377")
    parser.add_argument("--paytronix-item-id", type=identifier)
    parser.add_argument("--paytronix-detail-limit", type=int, default=1)
    parser.add_argument("--paytronix-max-age-hours", type=float, default=24)


def worker(args):
    target = PaytronixTarget(**json.loads(args.target_json))
    profile = worker_profile_id(args.profile_id)
    started = now()
    output = Path(args.output)
    code = 2
    failure = None
    child = None
    try:
        values = resolve_profile(json.loads(args.pool.read_text()), json.loads(args.profile_map.read_text()),
                                 profile, load_export_file(args.secrets))
        require_resolved_route(values, "Paytronix harvest")
        if values.get("CAMOFOX_PROXY_KIND") not in ("static", "datacenter"):
            raise PaytronixError("datacenter_required")
    except (OSError, ValueError, RuntimeError, KeyError):
        failure = "route_configuration_error"
    else:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("CAMOFOX_PROXY_", "CAMOUFOX_PROXY_"))}
        env.update({key.replace("CAMOFOX_", "CAMOUFOX_", 1): value for key, value in values.items()})
        cmd = [sys.executable, str(Path(__file__).with_name("scrape_paytronix_menu.py")), target.ordering_url,
               str(output), "--user", profile, "--run-id", args.run_id, "--timezone", target.timezone,
               "--detail-limit", str(args.paytronix_detail_limit), "--max-age-hours", str(args.paytronix_max_age_hours),
               "--server", args.paytronix_server, "--sample-mean", str(args.mean_per_section)]
        if target.app_id:
            cmd.extend(("--app-id", target.app_id))
        if args.paytronix_item_id:
            cmd.extend(("--item-id", args.paytronix_item_id))
        try:
            child = subprocess.Popen(cmd, env=env)
            code = child.wait()
        except KeyboardInterrupt:
            code = 130
            failure = "interrupted"
            if child:
                child.terminate()
                try:
                    child.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)
        except OSError:
            failure = "worker_execution_error"
    metrics = harvest_metrics(output, target, args.paytronix_max_age_hours, args.run_id)
    latest = metrics["latest_attempt"]
    if (not latest or latest["run_id"] != args.run_id
            or failure and latest["status"] not in ("interrupted", "failed")):
        report = {"schema_version": 1, "source_url": target.ordering_url, "run_id": args.run_id,
                  "started_at": started, "finished_at": now(), "status": "interrupted" if code == 130 else "failed",
                  "failure_kind": failure or "worker_execution_error"}
        try:
            with capture_lock(sidecar(output, "lock")):
                current = load_checkpoint(sidecar(output, "attempts"), schema_version=1)
                if not current or current.get("run_id") == args.run_id or timestamp(current["started_at"]) < timestamp(started):
                    atomic_json(sidecar(output, "attempts"), report)
        except (OSError, ValueError, RuntimeError):
            metrics["attempt_report_write_failed"] = True
        metrics = harvest_metrics(output, target, args.paytronix_max_age_hours, args.run_id)
    if code or not metrics["accepted"]:
        metrics.update(accepted=False, runtime_verified=False, menu_complete=False, batch_complete=False)
        code = code or 2
    atomic_json(args.done_file, {"finished_at": now(), "exit_code": code, "metrics": metrics,
                               "unproductive": metrics["unproductive"], "target_failure": metrics["target_failure"]})
    return code


def launch_worker(args, profile, target, mode, mean, state):
    run_id = uuid.uuid4().hex
    job_id = run_id[:12]
    out = output_path(args.output_dir, target, mode)
    args.log_dir.mkdir(parents=True, exist_ok=True)
    log = args.log_dir / f"{job_id}.log"
    done = args.log_dir / f"{job_id}.done.json"
    command = [sys.executable, str(Path(__file__).resolve()), "--_worker", "--profile-id", profile,
               "--target-json", json.dumps(asdict(target)), "--run-id", run_id, "--output", str(out),
               "--done-file", str(done), "--pool", str(args.pool), "--profile-map", str(args.profile_map),
               "--secrets", str(args.secrets), "--paytronix-server", args.paytronix_server,
               "--paytronix-detail-limit", str(args.paytronix_detail_limit),
               "--paytronix-max-age-hours", str(args.paytronix_max_age_hours), "--mean-per-section", str(mean)]
    if args.paytronix_item_id:
        command.extend(("--paytronix-item-id", args.paytronix_item_id))
    with log.open("w") as stream:
        child = subprocess.Popen(command, stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
    job = {"job_id": job_id, "run_id": run_id, "pid": child.pid, "profile_id": profile,
           "target_key": target.key, "target_name": target.name, "city": target.city, "mode": mode,
           "started_at": iso(), "output": str(out), "log": str(log), "done_file": str(done), "status": "running"}
    state["jobs"][job_id] = job
    return job


def provider_adapter(args):
    is_fresh(now(), args.paytronix_max_age_hours)
    if args.paytronix_detail_limit < 1:
        raise PaytronixError("invalid_detail_limit")

    def metrics(target):
        return harvest_metrics(output_path(args.output_dir, target), target, args.paytronix_max_age_hours)

    def targets():
        paths = [args.restaurants]
        if not args.paytronix_cohort_only:
            paths.extend([args.paytronix_discovery_state, args.paytronix_supplements])
        result = discover_targets(paths)
        if not result:
            raise PaytronixError("no_verified_paytronix_targets")
        return result

    def completed(rows):
        return {(target.key, "pickup") for target in rows if metrics(target)["menu_complete"]}

    def recent(rows, cooldown):
        instant = datetime.now(timezone.utc)
        return {t.key for t in rows if (attempt := metrics(t)["latest_attempt"])
                and instant - cooldown <= timestamp(attempt["started_at"]) <= instant}

    def blocked(rows):
        if args.clear_blocked_work:
            return {}
        return {(t.key, "pickup"): m["target_failure"] for t in rows
                if (m := metrics(t))["target_failure"]}

    return HarvestProvider("paytronix", ("pickup",), targets, completed, recent,
                           lambda t, mode: output_path(args.output_dir, t, mode),
                           lambda p, t, m, mean, s: launch_worker(args, p, t, m, mean, s), blocked)


def main():
    from orchestrate_doordash_harvests import parser
    args_parser = parser()
    args_parser.description = __doc__
    args_parser.set_defaults(restaurants=DEFAULT_TARGETS, output_dir=DEFAULT_OUTPUT_DIR, order_mode="pickup",
                             state=ROOT / "external-data/raw-untracked/paytronix-state.local.json",
                             log_dir=ROOT / "external-data/raw-untracked/paytronix-logs")
    add_options(args_parser)
    args_parser.add_argument("--target-json", help=argparse.SUPPRESS)
    args_parser.add_argument("--run-id", help=argparse.SUPPRESS)
    args = args_parser.parse_args()

    def interrupt(*_):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, interrupt)
    return worker(args) if args._worker else run_dispatch(args, [provider_adapter(args)])


if __name__ == "__main__":
    sys.exit(main())
