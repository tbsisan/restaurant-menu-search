"""Offline end-of-visit dialog evidence, scope and safe dashboard text."""
import json
import os
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from camoufox_rest_client import CamoufoxRestClient
import shallow_dashboard
import shallow_dialogs as dialogs
from shallow_failure_reasons import describe
import shallow_harvest as worker
from test_shallow_harvest import target


@pytest.fixture
def visit(tmp_path):
    row = target()
    attempt = tmp_path / "doordash/dr-123/attempts/one"
    attempt.mkdir(parents=True)
    (attempt / "target.json").write_text(json.dumps(row))
    ctx = {"visit": "f"*32, "target": "doordash:dr-123"}
    client = Mock(route_verified=True, proxy=True, _watched_tab="tab")
    client.watch.context = ctx
    client.watch.stopped = False
    client.evaluate.return_value = dict(host="www.doordash.com", buttons=2, labels=["close", "private text"])
    client.screenshot.return_value = b"\x89PNG\r\n\x1a\nfixture"
    return client, attempt, ctx


@pytest.mark.parametrize("failure", [True, False])
def test_review_from_adapter_to_dashboard(visit, monkeypatch, failure):
    client, attempt, ctx = visit
    monkeypatch.setattr(worker, "route_environment", lambda _: {})
    monkeypatch.setattr(worker, "profile_tabs", lambda _: [])
    monkeypatch.setattr(worker, "close_current_tab_only", lambda _: None)
    monkeypatch.setattr(worker.access, "current", lambda _: ctx)
    monkeypatch.setattr(worker.access, "latest", lambda _: {"event": "page_seen"})

    def capture(*args):
        if failure:
            client.screenshot.side_effect = OSError("screenshot timeout")
        CamoufoxRestClient.end_observation(client)
        raise RuntimeError("unfinished capture")

    monkeypatch.setattr(worker.importlib, "import_module", lambda _: SimpleNamespace(capture=capture))
    assert worker.run_worker(SimpleNamespace(attempt=attempt, profile_id="test"))
    assert dialogs.ENV not in os.environ
    receipt = json.loads((attempt / "result.json").read_text())
    metrics = receipt["metrics"]
    assert metrics["dialog_review"]["labels"] == ["close"]
    assert "private text" not in json.dumps(receipt)
    assert not dialogs.read(attempt, {"visit": "other"})
    finding = describe(receipt["failure_kind"], receipt["status"], metrics)
    assert finding["reason"] == "Dialog needs review"
    assert "2 buttons · Close" in finding["detail"]
    shots = shallow_dashboard.screenshot_links({}, attempt)
    assert [s["label"] for s in shots] == ([] if failure else ["Dialog"])
    assert ("Screenshot failed" in finding["detail"]) == failure


@pytest.mark.parametrize("case", ["no_dialog", "wrong_host", "stopped", "unverified", "other_target", "offline"])
def test_no_unsupported_dialog_claim(visit, case):
    client, attempt, ctx = visit
    if case == "stopped":
        client.watch.stopped = True
    if case == "wrong_host":
        client.evaluate.return_value["host"] = "unrelated.example"
    if case == "unverified":
        client.route_verified = False
    if case == "no_dialog":
        client.evaluate.return_value = None
    if case == "other_target":
        ctx["target"] = "doordash:other"
    if case == "offline":
        client.evaluate.side_effect = OSError("browser lost")
    with dialogs.reviewing(attempt):
        CamoufoxRestClient.end_observation(client)
    assert dialogs.read(attempt, ctx) is None
    client.screenshot.assert_not_called()


def test_prior_dialog_does_not_follow_a_new_tab(visit):
    client, attempt, ctx = visit
    with dialogs.reviewing(attempt):
        dialogs.capture(client, "first")
        assert (attempt / dialogs.IMAGE).exists()
        client.evaluate.return_value = None
        dialogs.capture(client, "second")
    assert not (attempt / dialogs.IMAGE).exists()
    assert not dialogs.read(attempt, ctx)


def test_known_status_wins_and_page_image_is_reused(visit):
    client, attempt, ctx = visit
    page = attempt / "evidence/pickup/page.png"
    page.parent.mkdir(parents=True)
    page.write_bytes(client.screenshot.return_value)
    with dialogs.reviewing(attempt):
        CamoufoxRestClient.end_observation(client)
    client.screenshot.assert_not_called()
    metrics = dict(dialog_review=dialogs.read(attempt, ctx))
    assert describe("challenge_timeout", "failed", metrics)["reason"] == "Security check timed out"
    assert describe("menu_unavailable", "ordering_unavailable", metrics)["reason"] != "Dialog needs review"
    dialogs.read(attempt, ctx, discard=True)
    assert page.is_file() and not (attempt / dialogs.RECORD).exists()


def test_older_grubhub_control_evidence_identifies_dialog():
    result = describe("grubhub_branch_mismatch", "failed", controls={"state": {"dialog_visible": True}})
    assert result["reason"] == "Dialog needs review"
    assert result["code"] == "grubhub_branch_mismatch" and "different branch" in result["detail"]


@pytest.mark.skipif(not shutil.which("node"), reason="Node required for DOM fixture")
def test_only_visible_controls_and_no_raw_page_text():
    script = """
const element = (label, visible=true) => ({
  getBoundingClientRect:()=>({width:100, height:80, x:0, y:0, right:100, bottom:80}),
  getAttribute:()=>null, checkVisibility:()=>visible, innerText:label, contains:()=>true
});
const innerWidth=1200, innerHeight=900, location={hostname:"test"};
const modal=element("private address");
modal.querySelectorAll=()=>[element("Close"), element("Order from private address"), element("OK",false)];
const document={querySelectorAll:()=>[modal],elementFromPoint:()=>modal};
const probe=()=>PROBE;
const result=[probe()];
modal.checkVisibility=()=>false;
result.push(probe());
console.log(JSON.stringify(result));
""".replace("PROBE", dialogs.PROBE)
    assert json.loads(subprocess.check_output(["node", "-e", script])) == [
        {"host": "test", "buttons": 2, "labels": ["close"]}, None]
