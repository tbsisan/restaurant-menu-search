"""End-to-end shallow dispatch checks with a local fake inventory provider."""
import json
from types import SimpleNamespace

import pytest

import menu_harvest_orchestrator_core as core
from orchestrate_menu_harvests import parser, scheduler
import plan_shallow_pilot as plan
import shallow_harvest as sh


def target():
    return {"canonical_id": "dr-123", "provider": "doordash", "name": "Cafe", "street": "123 Main",
            "city": "Taylor", "timezone": "America/Detroit", "latitude": 42.3, "longitude": -83.2,
            "store_id": "123", "url": "https://www.doordash.com/store/cafe-123/?pickup=true"}


def test_grubhub_branch_mismatch_survives_subprocess_error(tmp_path):
    (tmp_path / "worker.log").write_text(
        "ValueError: Grubhub restaurant identity mismatch (requested=12, observed=99)\n"
        "subprocess.CalledProcessError: exit status 1")
    assert sh.failure_kind(tmp_path, "CalledProcessError") == "grubhub_branch_mismatch"


def test_roster_excludes_flagged_aliases_and_holdout():
    def branch(n):
        return {"canonical_id": str(n), "canonical_name": "Cafe " + str(n), "sources_present": ["google"],
                "operating_status": "active", "street_address": f"{n} Main St", "city": "Taylor",
                "latitude": 42.3, "longitude": -83.2,
                "provider_review_candidates": [],
                "ordering_channels": {"doordash": {"store_id": str(n), "discovered_via": "marketplace_discovery",
                                                    "store_url": f"https://www.doordash.com/store/{n}/"}}}
    a, b, c = map(branch, [100, 200, 300])
    a["provider_review_candidates"].append({"channel": "doordash", "url": "https://www.doordash.com/store/taco-100/"})
    b["ordering_channels"]["toast"] = {"store_url": "https://toast.app/r/cafe-800-main",
                                      "discovered_via": "marketplace_discovery"}
    assert plan.target_for(b, "toast") is None
    assert plan.build([a,b,c], excluded=["300"], quotas={"doordash": 1})[0]["canonical_id"] == "200"
    b["ordering_channels"]["doordash"]["store_id"] = "900"
    assert plan.target_for(b, "doordash") is None


def test_manifest_refuses_duplicates_or_bad_paths(tmp_path):
    path = tmp_path/"list"
    for rows in ([target(), target()], [{**target(), "canonical_id": "../bad"}],
                 [{**target(), "url": "https://www.doordash.com.evil.test/store/123/"}]):
        path.write_text("".join(json.dumps(t)+"\n" for t in rows))
        with pytest.raises(ValueError):
            sh.load_targets(path)


def test_provider_listing_never_reports_grubhub_inputs_as_observed():
    data = {"restaurant": {"name": "Registry cafe", "address": "1 Expected St"}}
    assert not any(sh.provider_listing(data, "grubhub").values())
    data["restaurant"].update(listed_name="Coffee Bar",
                              listed_address={"streetAddress": "15 Main", "addressLocality": "Taylor"})
    assert sh.provider_listing(data, "grubhub") == {
        "provider_name": "Coffee Bar", "provider_address": "15 Main, Taylor", "provider_street": "15 Main"}


def test_shallow_uses_own_dispatch_state_and_no_sampling(tmp_path, monkeypatch):
    path = tmp_path / "list"
    path.write_text(json.dumps(target()))
    profile_map = tmp_path / "profiles"
    profile_map.write_text(json.dumps({"profiles": [{"profile_id": "fake", "route_id": "dc"}]}))
    opts = ["--shallow", "--shallow-manifest", str(path), "--output-dir", str(tmp_path),
            "--profile-map", str(profile_map), "--average-concurrency", "1", "--once"]
    monkeypatch.setattr(core, "profile_tabs", lambda *a: [])
    args = parser().parse_args(opts)
    assert scheduler(args) == 0
    assert args.state == tmp_path/"shallow"/"state.json"
    assert not args.state.exists()
    for extra in (["--mean-per-section", "1"], ["--target-fraction", "0.1"], ["--max-per-section", "1"]):
        with pytest.raises(SystemExit, match="detail sampling"):
            scheduler(parser().parse_args(opts+extra))
    with pytest.raises(ValueError, match="Unsupported"):
        scheduler(parser().parse_args(opts+["--providers", "slice"]))
    with pytest.raises(ValueError, match="requires --shallow"):
        scheduler(parser().parse_args(opts[1:]))


def test_shallow_retry_releases_only_selected_work(tmp_path):
    manifest = tmp_path / "corrected.jsonl"
    manifest.write_text(json.dumps(target()))
    path = tmp_path / "shallow" / "state.json"
    path.parent.mkdir()
    state = core.read_state(path)
    selected, unrelated = "doordash:dr-123|pickup", "toast:dr-456|pickup"
    state.update(key_namespace="shallow", blocked_work={selected: {}, unrelated: {}},
                 unproductive_attempts={selected: 1, unrelated: 1})
    core.write_state(path, state)
    args = parser().parse_args(["--shallow", "--shallow-manifest", str(manifest), "--output-dir",
                                str(tmp_path), "--status", "--clear-blocked-work"])
    assert scheduler(args) == 0
    state = core.read_state(path)
    assert state["blocked_work"] == {unrelated: {}}
    assert state["unproductive_attempts"] == {unrelated: 1}


DD_NOTICES = {"inactive_listing": "Cafe is not active", "menu_unavailable": "Menu unavailable",
              "ordering_unavailable": "Pickup and delivery marked closed"}


@pytest.mark.parametrize("outcome", ["complete", "partial", "empty", "route_failure", "busy", "unavailable",
                                     "stalled", "empty_stall", *DD_NOTICES, "price_conflict"])
def test_worker_proof_and_resume(tmp_path, monkeypatch, outcome):
    t = target()
    if outcome == "price_conflict":
        t.update(provider="grubhub", url="https://www.grubhub.com/restaurant/example/123")
    root = tmp_path/t["provider"]/t["canonical_id"]
    attempt = root/"attempts"/"one"
    attempt.mkdir(parents=True)
    (attempt/"target.json").write_text(json.dumps(t))
    prior = tmp_path/"full.json"
    prior.write_text("unrelated")
    monkeypatch.setattr(sh, "route_environment", lambda _: {})
    monkeypatch.setattr(sh, "profile_tabs", lambda _: ["busy"] if outcome == "busy" else [])
    closed = []
    monkeypatch.setattr(sh, "close_current_tab_only", closed.append)

    def capture(row, dest, profile):
        if outcome == "route_failure":
            raise sh.BrowserProfileError("wrong egress")
        if outcome == "unavailable":
            (dest/"menu.json.attempts.json").write_text(json.dumps({
                "status":"failed", "diagnostic":{"kind":"ordering_unavailable"}}))
            raise RuntimeError("provider reported ordering unavailable")
        (dest/"source.json").write_text('{"data":1}')
        if outcome in DD_NOTICES:
            return dict(items=[], inventory_complete=False, raw_path="source.json",
                        ordering_status=outcome, ordering_notice=DD_NOTICES[outcome])
        if outcome == "price_conflict":
            return dict(items=[{"name": "Taco"}], inventory_complete=False, raw_path="source.json",
                        inventory_issue="conflicting_pickup_prices", conflicting_prices=2, restaurant={})
        if outcome == "empty_stall":
            return dict(items=[], inventory_complete=False, raw_path="source.json", restaurant={},
                        stop_reason="scroll_stalled", scroll_reload=dict(outcome="scroll_stalled",
                            same_menu=True, observed_item_count=0))
        return {"items": [] if outcome == "empty" else [{"name":"Falafel","price_text":"$6+"}],
                "inventory_complete": outcome not in ("partial", "stalled"), "raw_path":"source.json", "restaurant":{},
                "stop_reason": "scroll_stalled" if outcome == "stalled" else None}

    monkeypatch.setattr(sh.importlib, "import_module", lambda _: SimpleNamespace(capture=capture))
    code = sh.run_worker(SimpleNamespace(attempt=attempt, profile_id="fake"))
    assert closed == ([] if outcome == "busy" else ["fake"])
    result = json.loads((attempt/"result.json").read_text())
    assert result["exit_code"] == code
    assert prior.read_text() == "unrelated"
    menu = root/"menu.json"
    if outcome == "complete":
        assert "failure_stage" not in result["metrics"]
        assert code == 0 and sh.completed(menu,t)
        assert not sh.completed(menu,{**t, "store_id": "456"})
        (attempt/"source.json").write_text("{}")
        assert not sh.completed(menu,t)
    else:
        assert code and not menu.exists()
        if outcome == "busy":
            assert result["metrics"]["failure_stage"] == "browser"
        if outcome == "route_failure":
            assert result["metrics"]["failure_effect"] == "profile"
        if outcome == "unavailable":
            assert result["metrics"]["failure_stage"] == "capture"
            assert result["metrics"]["ordering_availability"]["status"] == "ordering_unavailable"
            assert result["status"] == result["failure_kind"] == "ordering_unavailable"
            assert not result["unproductive"] and not result.get("target_failure")
        if outcome in ("stalled", "empty_stall"):
            assert result["status"] == "incomplete" and result["failure_kind"] == "menu_scroll_stalled"
            assert sh.retryable_stall(result) == (outcome == "empty_stall")
        if outcome == "price_conflict":
            assert result["status"] == "incomplete" and result["failure_kind"] == "conflicting_pickup_prices"
            assert result["metrics"]["conflicting_prices"] == 2
        if outcome in DD_NOTICES:
            from report_shallow_pilot import report_row
            assert not result["unproductive"] and not result.get("target_failure")
            assert result["status"] == "ordering_unavailable"
            row = report_row(tmp_path, t)
            assert row["ordering_status"] == row["failure_kind"] == outcome
            assert row["ordering_notice"] == DD_NOTICES[outcome]
            assert result["metrics"]["ordering_availability"]["raw_sha256"]
        if outcome in ("partial","empty","stalled"):
            assert (attempt/"partial.json").is_file()


def test_catalog_only_keeps_item_flag_but_never_claims_pickup(tmp_path):
    t = dict(target(), provider="clover")
    attempt = tmp_path/"attempts"/"one"
    attempt.mkdir(parents=True)
    (attempt/"source").write_text("menu")
    doc = {"scope":"catalog_only", "inventory_complete":True, "raw_path":"source",
           "items":[{"name":"Soup", "available":True}]}
    with pytest.raises(ValueError, match="catalog evidence"):
        sh.publish(attempt, t, doc, 2, core.iso())
    doc["ordering_notice"] = "Not accepting online orders"
    assert sh.publish(attempt, t, doc, 2, core.iso())
    path = tmp_path/"menu.json"
    assert sh.completed(path, t)
    saved = json.loads(path.read_text())
    assert saved["order_mode"] == "catalog_only" and saved["order_mode_verified"] is False
    item, = saved["items"]
    assert item["catalog_available"] is True and item["available"] is False
    assert item["ordering_status"] == "ordering_unavailable"
    for patch in ({"order_mode":"pickup"}, {"ordering_notice":""}, {"order_mode_verified":True}):
        sh.atomic_json(path, {**saved, **patch})
        assert not sh.completed(path, t)


def test_street_conflict_is_flagged_without_rejecting_inventory(tmp_path):
    attempt = tmp_path / "attempts" / "id"
    attempt.mkdir(parents=True)
    (attempt / "source").write_text("data")
    doc = {"raw_path": "source", "items": [{"name":"Cookie"}], "inventory_complete": True,
           "restaurant": {"listed_address": {"streetAddress": "999 Main"}}}
    assert sh.publish(attempt, target(), doc, 1, core.iso())
    assert sh.completed(tmp_path/"menu.json", target())
    assert doc["review_flags"] == ["provider_street_differs"]


def test_profile_configuration_refuses_residential_and_requires_credentials(tmp_path,monkeypatch):
    cfg = tmp_path / "cfg"
    cfg.write_text("{}")
    args = SimpleNamespace(pool=cfg, profile_map=cfg, secrets=cfg, profile_id="route")
    monkeypatch.setattr(sh, "load_export_file", lambda _: {})
    route = {"CAMOFOX_PROXY_KIND": "rotating_residential", "CAMOFOX_PROXY_HOST": "proxy.test",
             "CAMOFOX_PROXY_PORT": "80", "CAMOFOX_PROXY_USERNAME": "example", "CAMOFOX_PROXY_PASSWORD": "test"}
    monkeypatch.setattr(sh, "resolve_profile", lambda *a: route.copy())
    with pytest.raises(ValueError, match="datacenter"):
        sh.route_environment(args)
    route["CAMOFOX_PROXY_KIND"] = "static"
    assert sh.route_environment(args)["CAMOUFOX_PROXY_GEO_MODE"] == "session-location"
    del route["CAMOFOX_PROXY_PASSWORD"]
    with pytest.raises(RuntimeError, match="configured proxy"):
        sh.route_environment(args)


@pytest.fixture
def offline_dispatch(tmp_path, monkeypatch):
    profile_map = tmp_path / "profiles.json"
    profile_map.write_text(json.dumps({"profiles": [{"profile_id": "pilot", "route_id": "dc"}]}))
    pool, secrets = tmp_path / "pool.json", tmp_path / "secrets"
    pool.write_text(json.dumps({"providers": {"fixture": {"kind": "static",
        "auth": {"username_env": "FIXTURE_USER", "password_env": "FIXTURE_PASS"},
        "endpoints": [{"id": "dc", "host": "proxy.test", "port": 8080}]}}}))
    secrets.write_text("FIXTURE_USER=fixture\nFIXTURE_PASS=fixture\n")
    monkeypatch.setattr(core, "is_official_backend", lambda _: True)
    monkeypatch.setattr(core, "profile_tabs", lambda _: [])
    jobs = []
    def fake_process(command, **kwargs):
        jobs.append(command)
        return SimpleNamespace(pid=999)
    monkeypatch.setattr(sh.subprocess, "Popen", fake_process)
    return jobs, profile_map, pool, secrets


def test_one_shot_dispatch_requeues_only_the_authorized_target(tmp_path, offline_dispatch, monkeypatch):
    import supervise_shallow as pilot
    jobs, profiles, pool, secrets = offline_dispatch
    command = pilot.command
    def configured(*args, **kwargs):
        parsed = command(*args, **kwargs)
        parsed.profile_map, parsed.pool, parsed.secrets = profiles, pool, secrets
        return parsed
    monkeypatch.setattr(pilot, "command", configured)
    state = dict(core.default_state(), key_namespace="shallow", shallow_retry_offsets={})
    key = "doordash:dr-123"
    state["history"].append(dict(target_key=key, started_at=core.iso(), provider="doordash"))
    core.write_state(tmp_path / "shallow/state.json", state)
    assert pilot.dispatch_one(tmp_path, [target()], 1) == 0
    assert not jobs
    state["blocked_work"][core.work_key(key, "pickup")] = dict(reason="repeated_unproductive_harvests", attempts=1)
    core.write_state(tmp_path / "shallow/state.json", state)
    assert pilot.dispatch_one(tmp_path, [target()], 1) == 2
    assert not jobs
    assert pilot.dispatch_one(tmp_path, [target()], 1, retry_keys=frozenset([key])) == 0
    assert len(jobs) == 1


@pytest.mark.parametrize("lookahead", [False, True])
def test_mixed_runner_schedules_once_then_stops_on_inventory(tmp_path, offline_dispatch, lookahead):
    manifest = tmp_path / "roster.jsonl"
    manifest.write_text(json.dumps(target()))
    jobs, profile_map, pool, secrets = offline_dispatch
    args = ["--shallow", "--shallow-manifest", str(manifest), "--output-dir", str(tmp_path),
            "--profile-map", str(profile_map), "--pool", str(pool), "--secrets", str(secrets),
            "--average-concurrency", "1", "--continuous", "--once", "--run"]
    if lookahead:
        args.append("--lookahead")
    assert scheduler(parser().parse_args(args)) == 0
    command, = jobs
    assert ("--lookahead" in command) is lookahead
    assert not any("fraction" in x or "per-section" in x for x in command)
    root = tmp_path / "shallow"
    attempt = root / "doordash" / "dr-123" / "attempts"
    folder, = attempt.iterdir()
    (folder/"source").write_text("data")
    assert sh.publish(folder, target(), {"raw_path": "source", "inventory_complete": True,
                                      "items": [{"name":"Tacos"}]}, 2, core.iso())
    sh.atomic_json(folder/"result.json", core.browser_worker_receipt(0, {"inventory_complete":True}, False))
    assert scheduler(parser().parse_args(args)) == 0
    state = json.loads((root/"state.json").read_text())
    assert not state["jobs"] and state["key_namespace"] == "shallow"
    assert len(jobs) == len(state["history"]) == 1 and state["history"][0]["mode"] == "pickup"
    assert "artifact_complete" not in state["history"][0]["worker_metrics"]


@pytest.mark.parametrize("line,expected", [
    ("close_known_modals\nHTTPError: 504 Server Error: Gateway Timeout for url: http://localhost:9377/tabs/x/click",
     "modal_dismissal_timeout"),
    ("HTTPError: 504 Server Error: Gateway Timeout for url: http://localhost:9377/tabs", "browser_service_timeout"),
    ("Native wheel did not move the document", "menu_scroll_stalled"),
    ("Uber Eats order mode did not settle to pickup (selected=none, offered=none)", "pickup_control_missing"),
    ("Uber Eats order mode did not settle to pickup (selected=DELIVERY)", "pickup_selection_unverified"),
    ("ValueError: Grubhub pickup mode mismatch", "pickup_mode_mismatch"),
    ("ValueError: DoorDash feed identity mismatch", "store_feed_mismatch"),
    ("ValueError: DoorDash store path or ID mismatch", "store_path_or_id_mismatch"),
    ("Grubhub pickup unavailable: this location is delivery-only", "delivery_only"),
    ("Grubhub menu unavailable: this menu isn't available right now", "menu_unavailable"),
    ("unknown browser error", "CalledProcessError"),
])
def test_supervisor_classifies_wrapped_errors(tmp_path, line, expected):
    (tmp_path / "worker.log").write_text(line)
    assert sh.failure_kind(tmp_path, "CalledProcessError") == expected


@pytest.mark.parametrize("total,reason", [(2, "toast_partial_catalog"), (1, "toast_pickup_unverified")])
def test_toast_failure_describes_catalog_or_pickup(tmp_path, total, reason):
    (tmp_path / "toast.json.attempts.json").write_text(json.dumps({
        "stages": {"inventory": {"attempts": [{"kind": "toast_interaction_error"}]}}}))
    (tmp_path / "toast.json.discovery.json").write_text(json.dumps({
        "snapshot": {"toast_app": {"pages": [{"count": 1, "total": total}]}},
        "coverage": {"reasons": ["toast_app_pickup_unverified"]}}))
    assert sh.failure_kind(tmp_path, "CalledProcessError") == reason
