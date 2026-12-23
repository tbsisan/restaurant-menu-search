import json
from pathlib import Path

from orchestrate_menu_harvests import parser as dispatcher_parser
from orchestrate_paytronix_harvests import DEFAULT_SUPPLEMENTS, discover_targets, harvest_metrics, output_path
from test_paytronix_worker import Browser, Client, Health, ITEM
from scrape_paytronix_menu import parser, run


def test_dispatcher_registration_is_opt_in_and_canonical_location_aliases_deduplicate(tmp_path):
    parser = dispatcher_parser()
    assert "paytronix" not in parser.parse_args([]).providers
    assert parser.parse_args(["--providers", "paytronix"]).providers == ["paytronix"]
    document = json.loads(DEFAULT_SUPPLEMENTS.read_bytes())
    target, = document["targets"]
    alias = {**target, "ordering_url": target["ordering_url"] + "/69d95892b9792bd0b801c521/?utm_source=fixture"}
    duplicate = tmp_path / "alias.json"
    duplicate.write_text(json.dumps({"schema_version": 1, "targets": [alias]}))
    resource, = discover_targets([DEFAULT_SUPPLEMENTS, duplicate])
    assert resource.ordering_url == target["ordering_url"] and resource.app_id == target["app_id"]
    assert output_path(tmp_path, resource).parent.name == "pickup"


def test_failure_attempt_cannot_be_completed_by_older_publication(tmp_path, monkeypatch):
    target, = discover_targets([DEFAULT_SUPPLEMENTS])
    path = output_path(tmp_path, target)
    monkeypatch.setattr("scrape_paytronix_menu.requests.get", lambda *a, **k: Health())
    args = parser().parse_args([target.ordering_url, str(path), "--app-id", target.app_id, "--item-id", ITEM])
    assert run(args, client=Client(), browser_class=Browser) == 0
    prior = harvest_metrics(path, target)
    assert prior["accepted"] and prior["captured"] == 1
    current = Path(str(path) + ".attempts.json")
    current.write_text(json.dumps({**prior["latest_attempt"], "run_id": "later",
                                  "status": "failed", "failure_kind": "native_context_unverified"}))
    metrics = harvest_metrics(path, target)
    assert not metrics["accepted"] and not metrics["menu_complete"]
    assert metrics["captured"] == 1 and metrics["failure_effect"] == "neutral"


def test_retry_and_failure_domains_leave_native_context_failures_neutral():
    from camoufox_rest_client import ProxyVerificationError
    from orchestrate_paytronix_harvests import failure_effect
    from paytronix_contract import PaytronixError
    from scrape_paytronix_menu import classify

    assert classify(PaytronixError("source_http_503")) == "source_transient"
    assert failure_effect(classify(PaytronixError("native_location_unavailable"))) == "neutral"
    assert failure_effect(classify(PaytronixError("source_http_403"))) == "target"
    assert failure_effect(classify(ProxyVerificationError())) == "profile"
