#!/usr/bin/env python3
"""Opt-in Priority Commerce e|tab adapter for the shared scheduler."""
import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import uuid

from menu_capture_storage import atomic_json, capture_lock, load_checkpoint, read_artifact
from menu_harvest_orchestrator_core import HarvestProvider, iso
from menu_observation_history import digest
from priority_commerce_contract import PriorityCommerceError, storefront
from priority_commerce_lifecycle import fresh, instant, reusable, timed_catalog, validate_publication
from resolve_proxy_env import load_export_file, resolve_profile
from scrape_network_policy import require_resolved_route
from scrape_priority_commerce_menu import PROVIDER, now, parser as capture_parser, paths, scraper


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DISCOVERY = ROOT / "external-data/menu-scraping/provider-discovery-state.jsonl"
DEFAULT_OUTPUT_DIR = ROOT / "external-data/menu-scraping/priority_commerce_spike"


@dataclass(frozen=True)
class Target:
    name: str
    city: str
    ordering_url: str

    @property
    def key(self):
        return self.ordering_url


def discover(paths_):
    targets = {}
    for file in dict.fromkeys(file for file in paths_ if file and Path(file).is_file()):
        file = Path(file)
        if file.suffix == ".jsonl":
            rows = [json.loads(line) for line in file.read_text().splitlines() if line.strip()]
        elif file.suffix == ".json":
            value = json.loads(file.read_text())
            rows = value.get("targets", []) if isinstance(value, dict) else []
        else:
            continue
        for row in rows:
            if row.get("result") in ("permanently_closed", "temporarily_closed", "resolution_failed"):
                continue
            for link in (row.get("ordering_url"), row.get("pos_url")):
                if not isinstance(link, str):
                    continue
                try:
                    source = storefront(link)
                except PriorityCommerceError:
                    continue
                if row.get("name") and row.get("city"):
                    targets[source.url] = Target(row["name"], row["city"], source.url)
    return list(targets.values())


def batch_path(output_dir, target):
    return Path(output_dir) / "pickup" / (digest(target.key) + ".json")


def effect(kind):
    if kind in {"browser_transport_error", "proxy_verification_error", "route_configuration_error"}:
        return "profile"
    if kind in {"source_auth_error", "source_data_rejected", "unsupported_source", "evidence_invalid"}:
        return "target"
    return "neutral"


def metrics(output, target, age=24, run_id=None):
    result = {"successful": 0, "new_successful": 0, "accepted": False, "runtime_verified": False,
              "menu_complete": False, "batch_complete": False, "latest_attempt": None, "state": "missing",
              "failure_kind": None, "failure_effect": "neutral", "unproductive": False, "target_failure": None}
    try:
        checkpoint, attempt_path = paths(output)
        attempt = load_checkpoint(attempt_path)
        if not attempt:
            return result
        if attempt["source_url"] != target.ordering_url:
            raise PriorityCommerceError("target_identity_mismatch")
        result.update(latest_attempt=attempt, state=attempt["status"])
        if attempt["status"] in {"failed", "interrupted"}:
            result["failure_kind"] = attempt["diagnostic"]["kind"]
        work = load_checkpoint(checkpoint)
        if work and work.get("catalog"):
            source = storefront(target.ordering_url)
            catalog = timed_catalog(work["catalog"], source, work["context"])
            successes, rejected = reusable(work, source, catalog, work["context"], age)
            result.update(successful=len(successes), reuse_rejections=rejected)
        if attempt["status"] in {"partial", "complete"} and (not run_id or run_id == attempt["run_id"]):
            value = json.loads(read_artifact(attempt["publication"]))
            if value.get("run_id") != attempt["run_id"] or value.get("source_url") != target.ordering_url:
                raise PriorityCommerceError("publication_mismatch")
            details = validate_publication(value, storefront(target.ordering_url), age)
            result.update(successful=len(details), new_successful=value["new_successful"],
                          accepted=True, runtime_verified=True, menu_complete=value["menu_complete"],
                          batch_complete=value["batch"]["complete"])
    except (OSError, KeyError, TypeError, ValueError) as error:
        if getattr(error, "code", "").startswith("expired"):
            result.update(state="stale")
        else:
            result.update(state="damaged", failure_kind="evidence_invalid")
    kind = result["failure_kind"]
    result["failure_effect"] = effect(kind)
    result["unproductive"] = result["failure_effect"] == "profile"
    if result["failure_effect"] == "target":
        result["target_failure"] = {"reason": kind}
    return result


def add_options(parser, *, mixed=False):
    parser.add_argument("--priority-commerce-discovery-state", type=Path, default=DEFAULT_DISCOVERY)
    parser.add_argument("--priority-commerce-item-keys", nargs="+")
    parser.add_argument("--priority-commerce-max-option-items", type=int, default=1)
    parser.add_argument("--priority-commerce-max-age-hours", type=float, default=24)
    parser.add_argument("--priority-commerce-max-source-requests", type=int, default=8)
    parser.add_argument("--priority-commerce-server", default="http://localhost:9377")
    parser.add_argument("--priority-commerce-validation-retry-detail", action="store_true", help=argparse.SUPPRESS)


def write_worker_failure(output, target, run_id, kind):
    with capture_lock(str(output) + ".lock"):
        _, attempt_path = paths(output)
        latest = load_checkpoint(attempt_path)
        if latest and latest.get("run_id") == run_id:
            return
        atomic_json(attempt_path, {"provider": PROVIDER, "source_url": target.ordering_url, "run_id": run_id,
                                   "status": "failed", "started_at": now(), "finished_at": now(),
                                   "diagnostic": {"kind": kind}})


def worker(args):
    target = Target(**json.loads(args.target_json))
    output = Path(args.output)
    before = metrics(output, target, args.max_age_hours)
    code = 2
    try:
        route = resolve_profile(json.loads(Path(args.pool).read_text()), json.loads(Path(args.profile_map).read_text()),
                                args.profile_id, load_export_file(Path(args.secrets)))
        require_resolved_route(route, "Priority Commerce worker")
        if route.get("CAMOFOX_PROXY_KIND", route.get("CAMOUFOX_PROXY_KIND")) not in {"static", "datacenter"}:
            raise PriorityCommerceError("datacenter_proxy_required")
        for key in tuple(os.environ):
            if key.startswith(("CAMOFOX_PROXY_", "CAMOUFOX_PROXY_")):
                del os.environ[key]
        os.environ.update({key.replace("CAMOFOX_", "CAMOUFOX_", 1): value for key, value in route.items()})
    except (OSError, ValueError, KeyError):
        write_worker_failure(output, target, args.run_id, "route_configuration_error")
    else:
        cli = [target.ordering_url, str(output), "--user", args.profile_id, "--run-id", args.run_id,
               "--server", args.server, "--detail-limit", str(args.detail_limit), "--mean", str(args.mean),
               "--max-source-requests", str(args.max_source_requests), "--max-age-hours", str(args.max_age_hours)]
        if args.item_keys:
            cli.extend(["--item-keys", *args.item_keys])
        if args.validation_retry_detail:
            cli.append("--validation-retry-detail")
        try:
            scraper(capture_parser().parse_args(cli))
            code = 0
        except KeyboardInterrupt:
            code = 130
            write_worker_failure(output, target, args.run_id, "interrupted")
        except Exception:
            write_worker_failure(output, target, args.run_id, "worker_process_failed")
    after = metrics(output, target, args.max_age_hours, args.run_id)
    if code == 0 and not after["accepted"]:
        code = 2
    after.update(successful_before=before["successful"], successful_after=after["successful"])
    atomic_json(args.done_file, {"finished_at": now(), "exit_code": code, "metrics": after,
                                 "unproductive": after["unproductive"], "target_failure": after["target_failure"]})
    return code


def launch(profile, target, mode, mean, state, args):
    run_id = uuid.uuid4().hex
    job_id = run_id[:12]
    output = batch_path(args.output_dir, target)
    args.log_dir.mkdir(parents=True, exist_ok=True)
    log, done = (args.log_dir / f"{job_id}.{suffix}" for suffix in ("log", "done.json"))
    values = {"profile-id": profile, "target-json": json.dumps(vars(target)), "output": output,
              "done-file": done, "run-id": run_id, "pool": args.pool, "profile-map": args.profile_map,
              "secrets": args.secrets, "detail-limit": args.priority_commerce_max_option_items,
              "max-source-requests": args.priority_commerce_max_source_requests,
              "max-age-hours": args.priority_commerce_max_age_hours, "server": args.priority_commerce_server,
              "mean": mean}
    cmd = [sys.executable, str(Path(__file__).resolve())]
    for key, value in values.items():
        cmd.extend(["--" + key, str(value)])
    if args.priority_commerce_item_keys:
        cmd.extend(["--item-keys", *args.priority_commerce_item_keys])
    if args.priority_commerce_validation_retry_detail:
        cmd.append("--validation-retry-detail")
    with log.open("w") as handle:
        child = subprocess.Popen(cmd, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
    job = {"job_id": job_id, "run_id": run_id, "pid": child.pid, "profile_id": profile, "target_key": target.key,
           "target_name": target.name, "city": target.city, "mode": mode, "started_at": iso(),
           "output": str(output), "log": str(log), "done_file": str(done), "status": "running"}
    state["jobs"][job_id] = job
    return job


def provider_adapter(args):
    if args.run and not args.status and not args.once:
        raise PriorityCommerceError("development_requires_once")
    fresh(now(), args.priority_commerce_max_age_hours)
    if args.priority_commerce_max_option_items < 1 or args.priority_commerce_max_source_requests < 4:
        raise PriorityCommerceError("invalid_capture_limits")

    def get_metrics(target):
        return metrics(batch_path(args.output_dir, target), target, args.priority_commerce_max_age_hours)

    def recent(targets, cooldown):
        clock = datetime.now(timezone.utc)
        return {target.key for target in targets if (item := get_metrics(target)["latest_attempt"])
                and clock - cooldown <= instant(item["started_at"]) <= clock}

    def blocked(targets):
        if args.clear_blocked_work:
            return {}
        return {(target.key, "pickup"): item["target_failure"] for target in targets
                if (item := get_metrics(target))["target_failure"]}

    return HarvestProvider(
        PROVIDER, ("pickup",), lambda: discover([args.restaurants, args.priority_commerce_discovery_state]),
        lambda targets: {(target.key, "pickup") for target in targets if get_metrics(target)["menu_complete"]},
        recent, lambda target, mode: batch_path(args.output_dir, target),
        lambda profile, target, mode, mean, state: launch(profile, target, mode, mean, state, args), blocked,
    )


def main():
    def stop(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    p = argparse.ArgumentParser(description=__doc__)
    for option in ("profile-id", "target-json", "output", "done-file", "run-id", "pool", "profile-map", "secrets",
                   "server"):
        p.add_argument("--" + option, required=True)
    for option in ("detail-limit", "max-source-requests"):
        p.add_argument("--" + option, required=True, type=int)
    for option in ("mean", "max-age-hours"):
        p.add_argument("--" + option, required=True, type=float)
    p.add_argument("--item-keys", nargs="+")
    p.add_argument("--validation-retry-detail", action="store_true")
    return worker(p.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
