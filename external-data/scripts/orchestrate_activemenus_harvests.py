#!/usr/bin/env python3
"""Opt-in ActiveMenus worker for the shared menu scheduler."""
import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import uuid

from activemenus_browser import instant
from activemenus_contract import SourceError, match_merchant, require_supported, storefront
from activemenus_lifecycle import (
    context_is_current,
    fresh,
    load_activemenus_checkpoint,
    prove_bookend,
    reusable_across_scopes,
    validate_publication,
)
from menu_capture_storage import atomic_json, capture_lock, load_checkpoint, read_artifact
from menu_harvest_orchestrator_core import HarvestProvider, iso, sampling_cli_flags
from menu_observation_history import digest
from resolve_proxy_env import load_export_file, resolve_profile
from scrape_activemenus_menu import PROVIDER, capture, now, parser as capture_parser, paths
from scrape_network_policy import require_resolved_route

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT_DIR = ROOT / "external-data/menu-scraping/activemenus"
DEFAULT_EVIDENCE_ROOT = ROOT / "artifacts"


@dataclass(frozen=True)
class Target:
    name: str
    city: str
    street: str
    ordering_url: str

    @property
    def key(self):
        return self.ordering_url

    @property
    def merchant(self):
        return {"name":self.name, "city":self.city, "street":self.street}


def discover(saved_targets, evidence_root):
    """Discovery results keep secondary provider links in per-restaurant evidence."""
    targets = {}

    def add(entry, url):
        try:
            source = storefront(url)
        except SourceError:
            return
        if entry.get("name") and entry.get("city"):
            targets[source.url] = Target(entry["name"], entry["city"], entry.get("street") or "", source.url)

    if saved_targets:
        file = Path(saved_targets)
        if file.suffix == ".jsonl":
            rows = [json.loads(line) for line in file.read_text().splitlines() if line.strip()]
        else:
            document = json.loads(file.read_text())
            rows = document["targets"]
        for row in rows:
            if row.get("result") not in ("permanently_closed", "temporarily_closed", "resolution_failed"):
                add(row, row.get("ordering_url") or row.get("pos_url") or row.get("url"))
    else:
        for file in sorted(Path(evidence_root).glob("provider-discovery-*/**/evidence.json")):
            try:
                text = file.read_text()
                if "fivestar.express/glue/express/" not in text:
                    continue
                evidence = json.loads(text)
            except (OSError, ValueError):
                continue
            entry = evidence.get("entry") or {}
            for link in evidence.get("links") or []:
                if link.get("platform", "").casefold() == "activemenus":
                    add(entry, link.get("url"))
    return list(targets.values())


def batch_path(folder, target, requested=None):
    return Path(folder) / "pickup" / (digest([target.key, requested]) + ".json")


def metrics(output, target, *, age=24, requested=None, run_id=None):
    result = {"successful":0, "new_successful":0, "accepted":False, "runtime_verified":False,
              "menu_complete":False, "batch_complete":False, "latest_attempt":None, "state":"missing",
              "failure_kind":None, "unproductive":False, "target_failure":None}
    try:
        checkpoint, attempt_path = paths(output)
        attempt = load_checkpoint(attempt_path)
        if not attempt:
            return result
        if attempt["source_url"] != target.ordering_url:
            raise SourceError("attempt_identity_mismatch")
        result.update(latest_attempt=attempt, state=attempt["status"])
        source = storefront(target.ordering_url)
        if attempt.get("requested_pickup_at") == requested:
            work = load_activemenus_checkpoint(checkpoint)
            if work and work.get("active_scope"):
                if work.get("source_url") != target.ordering_url:
                    raise SourceError("checkpoint_identity_mismatch")
                scope = work["scopes"][work["active_scope"]]
                if context_is_current(scope["context"]):
                    try:
                        merchant, catalog = prove_bookend(scope["last_bookend"], source, scope["context"], requested, age)
                    except SourceError as error:
                        if error.code != "expired_catalog":
                            raise
                    else:
                        match_merchant(merchant, **target.merchant)
                        successes, rejected = reusable_across_scopes(work, source, scope["context"], catalog, requested, age)
                        new_keys = set(attempt.get("new_successful_keys", ())) & successes.keys()
                        result.update(successful=len(successes), new_successful=len(new_keys), reuse_rejections=rejected)
        if attempt["status"] == "failed":
            result["failure_kind"] = attempt["failure"]["kind"]
        elif attempt["status"] in {"partial", "complete"} and (run_id is None or attempt["run_id"] == run_id):
            value = json.loads(read_artifact(attempt["publication"]))
            if value["run_id"] != attempt["run_id"]:
                raise SourceError("attempt_publication_mismatch")
            details = validate_publication(value, source, requested=requested,
                                           age=age, merchant=target.merchant)
            new = len(value.get("new_successful_keys", details))
            result.update(successful=len(details), new_successful=new, accepted=True, runtime_verified=True,
                          menu_complete=value["menu_complete"], batch_complete=value["batch_complete"])
    except (ValueError, TypeError, KeyError, OSError) as error:
        if getattr(error, "code", "").startswith("expired"):
            result["state"] = "stale"
        else:
            result.update(state="damaged", failure_kind="evidence_invalid")
    kind = result["failure_kind"]
    profile_kinds = {
        "proxy_verification_error",
        "route_configuration_error",
        "official_backend_required",
        "official_headed_backend_required",
    }
    result["unproductive"] = kind in (profile_kinds | {"browser_transport_error"})
    if kind in profile_kinds:
        result["failure_effect"] = "profile"
    if kind in {"source_auth_error", "source_data_rejected", "unsupported_source", "evidence_invalid"}:
        result["target_failure"] = {"reason":kind}
    return result


def add_options(parser, *, mixed=False):
    parser.add_argument("--activemenus-targets", type=Path)
    parser.add_argument("--activemenus-evidence-root", type=Path, default=DEFAULT_EVIDENCE_ROOT)
    parser.add_argument("--activemenus-item-key", action="append")
    parser.add_argument("--activemenus-max-option-items", type=int, default=0,
                        help="maximum new detail items per run (0 means full sampled batch)")
    parser.add_argument("--activemenus-pickup-at")
    parser.add_argument("--activemenus-max-age-hours", type=float, default=24)
    parser.add_argument("--activemenus-max-source-requests", type=int, default=0,
                        help="maximum source API requests per run (0 auto-sizes for the scheduled batch)")
    parser.add_argument("--activemenus-require-headed", action="store_true",
                        help="require a headed official Camoufox REST backend instead of accepting headless")
    parser.add_argument("--activemenus-daypart-mode", choices=("auto", "all-shifts", "single"), default="auto",
                        help="ActiveMenus shift/daypart strategy: auto (default), all-shifts, or single")


def worker_failure(output, target, run_id, kind):
    with capture_lock(f"{output}.lock"):
        _, attempt_path = paths(output)
        attempt = load_checkpoint(attempt_path)
        if not attempt or attempt["run_id"] != run_id:
            atomic_json(attempt_path, {"provider":PROVIDER, "source_url":target.ordering_url, "run_id":run_id,
                                       "status":"failed", "started_at":now(), "finished_at":now(),
                                       "failure":{"kind":kind}})


def worker(args):
    target = Target(**json.loads(args.target_json))
    output = Path(args.output)
    code = 2
    try:
        route = resolve_profile(json.loads(Path(args.pool).read_text()), json.loads(Path(args.profile_map).read_text()),
                                args.profile, load_export_file(Path(args.secrets)))
        require_resolved_route(route, "ActiveMenus worker")
        if route.get("CAMOFOX_PROXY_KIND", route.get("CAMOUFOX_PROXY_KIND")) not in {"static", "datacenter"}:
            raise SourceError("datacenter_proxy_required")
        for key in tuple(os.environ):
            if key.startswith(("CAMOFOX_PROXY_", "CAMOUFOX_PROXY_")) or key in ("CAMOFOX_USER_ID", "CAMOUFOX_USER_ID"):
                del os.environ[key]
        os.environ.update({key.replace("CAMOFOX_", "CAMOUFOX_", 1):value for key, value in route.items()})
    except (OSError, ValueError, KeyError, RuntimeError):
        worker_failure(output, target, args.run_id, "route_configuration_error")
    else:
        mean = getattr(args, "mean_per_section", None)
        if mean is None:
            mean = getattr(args, "mean", None)
        target_fraction = getattr(args, "target_fraction", None)
        max_per_section = getattr(args, "max_per_section", None)
        overlap_rate = getattr(args, "overlap_rate", 0.0) or 0.0
        cli = [target.ordering_url, "--output", str(output), "--user", args.profile, "--run-id", args.run_id,
               "--max-source-requests", str(args.request_limit), "--max-age-hours", str(args.age),
               "--detail-limit", str(args.detail_limit),
               "--expected-name", target.name, "--expected-city", target.city, "--expected-street", target.street]
        if target_fraction is not None:
            cli.extend(["--target-fraction", str(target_fraction)])
        elif mean is not None:
            cli.extend(["--mean", str(mean)])
        if max_per_section is not None:
            cli.extend(["--max-per-section", str(max_per_section)])
        if overlap_rate > 0:
            cli.extend(["--overlap-rate", str(overlap_rate)])
        if getattr(args, "require_headed", False):
            cli.append("--require-headed")
        daypart_mode = getattr(args, "daypart_mode", None)
        if daypart_mode:
            cli.extend(["--daypart-mode", daypart_mode])
        if args.pickup_at:
            cli.extend(["--pickup-at", args.pickup_at])
        for key in args.item_key or ():
            cli.extend(["--item-key", key])
        try:
            code = capture(capture_parser().parse_args(cli))
        except KeyboardInterrupt:
            code = 130
            worker_failure(output, target, args.run_id, "interrupted")
        except Exception as error:
            worker_failure(output, target, args.run_id, "worker_process_failed")
            print(type(error).__name__)
    result = metrics(output, target, age=args.age, requested=args.pickup_at, run_id=args.run_id)
    if code == 0 and not result["accepted"]:
        code = 2
    atomic_json(args.done_file, {"finished_at":now(), "exit_code":code, "metrics":result,
                                 "unproductive":result["unproductive"], "target_failure":result["target_failure"]})
    return code


def launch_worker(profile, target, mode, mean, state, args):
    run_id = uuid.uuid4().hex
    job_id = run_id[:12]
    output = batch_path(args.output_dir, target, args.activemenus_pickup_at)
    args.log_dir.mkdir(parents=True, exist_ok=True)
    log, done = (args.log_dir / f"{job_id}.{suffix}" for suffix in ("log", "done.json"))
    flags = {"profile":profile, "target-json":json.dumps(asdict(target)), "output":output, "done-file":done,
             "run-id":run_id, "pool":args.pool, "profile-map":args.profile_map, "secrets":args.secrets,
             "request-limit":args.activemenus_max_source_requests, "age":args.activemenus_max_age_hours,
             "pickup-at":args.activemenus_pickup_at, "detail-limit":args.activemenus_max_option_items}
    command = [sys.executable, str(Path(__file__).resolve())]
    for key, value in flags.items():
        if value is not None:
            command.extend(["--" + key, str(value)])
    command.extend(sampling_cli_flags(state, args, mean))
    if getattr(args, "activemenus_require_headed", False):
        command.append("--require-headed")
    daypart_mode = getattr(args, "activemenus_daypart_mode", "auto")
    if daypart_mode and daypart_mode != "auto":
        command.extend(["--daypart-mode", daypart_mode])
    for key in args.activemenus_item_key or ():
        command.extend(["--item-key", key])
    with log.open("w") as handle:
        child = subprocess.Popen(command, stdout=handle, stderr=subprocess.STDOUT, start_new_session=True)
    job = {"job_id":job_id, "run_id":run_id, "pid":child.pid, "profile_id":profile, "target_key":target.key,
           "target_name":target.name, "city":target.city, "mode":mode, "started_at":iso(),
           "output":str(output), "log":str(log), "done_file":str(done), "status":"running"}
    state["jobs"][job_id] = job
    return job


launch = launch_worker


def provider_adapter(args):
    require_supported(pickup_at=args.activemenus_pickup_at)
    fresh(now(), args.activemenus_max_age_hours)
    if (args.activemenus_max_option_items < 0
            or args.activemenus_max_source_requests < 0
            or (args.activemenus_max_source_requests > 0
                and args.activemenus_max_source_requests < 6 + args.activemenus_max_option_items)):
        raise SourceError("invalid_capture_limits")

    def get_metrics(target):
        return metrics(batch_path(args.output_dir, target, args.activemenus_pickup_at), target,
                       age=args.activemenus_max_age_hours, requested=args.activemenus_pickup_at)

    def latest_attempt(target):
        output = batch_path(args.output_dir, target, args.activemenus_pickup_at)
        _, attempt_path = paths(output)
        try:
            attempt = load_checkpoint(attempt_path)
            if not attempt or attempt.get("source_url") != target.ordering_url:
                return None
            return attempt
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def recent(targets, cooldown):
        clock = datetime.now(timezone.utc)
        return {target.key for target in targets if (attempt := latest_attempt(target))
                and attempt.get("started_at")
                and clock - cooldown <= instant(attempt["started_at"]) <= clock}

    def blocked(targets):
        if args.clear_blocked_work:
            return {}
        return {(target.key, "pickup"): failure for target in targets
                if (failure := get_metrics(target)["target_failure"])}

    return HarvestProvider(PROVIDER, ("pickup",),
        lambda: discover(args.activemenus_targets, args.activemenus_evidence_root),
        lambda targets: {(target.key, "pickup") for target in targets if get_metrics(target)["menu_complete"]},
        recent, lambda target, mode: batch_path(args.output_dir, target, args.activemenus_pickup_at),
        lambda profile, target, mode, mean, state: launch_worker(profile, target, mode, mean, state, args),
        blocked)


def main():
    def stop(*_):
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, stop)
    cli = argparse.ArgumentParser(description=__doc__)
    for key in ("profile", "target-json", "output", "done-file", "run-id", "pool", "profile-map", "secrets"):
        cli.add_argument("--" + key, required=True)
    cli.add_argument("--request-limit", type=int, required=True)
    cli.add_argument("--age", type=float, required=True)
    cli.add_argument("--pickup-at")
    cli.add_argument("--item-key", action="append")
    cli.add_argument("--detail-limit", type=int, required=True)
    cli.add_argument("--mean", "--mean-per-section", dest="mean_per_section", type=float, default=None)
    cli.add_argument("--target-fraction", type=float, default=None)
    cli.add_argument("--max-per-section", type=int, default=None)
    cli.add_argument("--overlap-rate", type=float, default=0.0)
    cli.add_argument("--require-headed", action="store_true")
    cli.add_argument("--daypart-mode", choices=("auto", "all-shifts", "single"), default="auto")
    return worker(cli.parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
