"""Local-only dashboard checks against the supervisor's stand-in workers."""
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPConnection
import json
from pathlib import Path
import threading

import pytest

import shallow_dashboard as view
import supervise_shallow_campaign as runner
from test_shallow_campaign import EMPTY, listing, workers, write_plan


def snapshot(w, **kwargs):
    return view.snapshot(view.Campaign(w.plan, EMPTY), w.db, w.root, **kwargs)


@pytest.mark.parametrize("provider,url,expected", [
    ("doordash", "https://www.doordash.com/store/a-1/?rwg_token=private&pickup=true&utm_campaign=ad#private",
     "https://www.doordash.com/store/a-1/?pickup=true"),
    ("clover", "https://www.clover.com/online-ordering/a?slug=false&utm_source=ad",
     "https://www.clover.com/online-ordering/a?slug=false"),
    ("toast", "https://order.toasttab.com/online/a?diningOption=takeout",
     "https://order.toasttab.com/online/a?diningOption=takeout"),
    ("grubhub", "https://www.grubhub.com/restaurant/cafe/1?private=secret",
     "https://www.grubhub.com/restaurant/cafe/1"),
    ("doordash", "https://www.grubhub.com/restaurant/cafe/1", None),
    ("ubereats", "https://private@www.ubereats.com/store/a", None),
    ("toast", "javascript:alert(1)", None),
    ("clover", "https://bad.example\\.cloveronline.com/menu", None),
])
def test_only_public_storefront_links(provider, url, expected):
    assert view.listing_url(provider, url) == expected


def test_never_creates_run_or_writes_catalog(workers, capsys):
    w = workers
    write_plan(w.plan, [listing(1)], [listing(2)], [listing(1, "toast")])
    root = w.root / "missing"
    args = ["--plan", str(w.plan), "--db", str(w.db), "--root", str(root)]
    original = w.db.read_bytes()
    view.main(args + ["--json"])
    data = json.loads(capsys.readouterr().out)
    assert (data["goal"], data["planned"], data["remaining"]) == (2, 3, 2)
    assert data["status"] == "Not started" and not data["eta"]
    view.main(args)
    assert "0 new visits" in capsys.readouterr().out
    path = w.root / "progress.html"
    view.main(args + ["--html", str(path)])
    assert '"refresh": 0' in path.read_text()
    with pytest.raises(FileExistsError):
        view.main(args + ["--html", str(path)])
    assert not w.calls and not root.exists() and original == w.db.read_bytes()


def test_pilot_failures_and_new_alternatives(workers):
    w = workers
    write_plan(w.plan, [listing(1), listing(2, "clover")])
    w.outcomes.update({("doordash", "dr-1"): "unavailable", ("clover", "dr-2"): "catalog_only"})
    assert w.run() == 0
    # Reuse the database in a new campaign with another provider for the same location.
    w.root = w.root / "second"
    w.plan = w.root / "plan"
    w.root.mkdir()
    write_plan(w.plan, [listing(1, "toast")], [], [listing(1, "grubhub")])
    first = snapshot(w)
    assert first["pilot"] == first["reused"] == 1 and not first["failed"]
    assert first["goal"] == 2 and first["menus"] == {"catalog_only": 1}
    assert first["issues"][0]["follow"] == "Remaining · Toast, Grubhub"
    assert first["issues"][0]["batch_number"] is None
    assert first["issues"][0]["menu_url"] == listing(1)["url"]
    w.outcomes["toast", "dr-1"] = "inventory_incomplete"
    assert w.run("--max-batches", "1") == 0
    second = snapshot(w)
    assert second["completed"] == second["failed"] == second["remaining"] == 1
    assert second["issues"][0]["follow"] == "Remaining · Grubhub"
    assert [i["batch_number"] for i in second["issues"]] == [1, None]
    assert w.run("--through", "depth") == 0
    final = snapshot(w)
    assert final["through"] == "depth" and final["remaining"] == 0
    assert final["status"] == "Scope complete"
    assert final["covered"] == final["completed"] == final["dishes"] == 2
    assert all(i["follow"] == "Menu saved" for i in final["issues"])
    with pytest.raises(ValueError, match="Visits do not match"):
        view.snapshot(view.Campaign(w.plan, EMPTY), w.db, w.root / "wrong-root")


def test_post_commit_interruption_does_not_double_count(workers, monkeypatch):
    w = workers
    write_plan(w.plan, [listing(1), listing(2)])
    w.outcomes["doordash", "dr-2"] = "missing"
    save = runner.atomic_json

    def fail(path, cp):
        if path.name == "campaign.json" and cp["batches"]:
            raise InterruptedError()
        save(path, cp)

    monkeypatch.setattr(runner, "atomic_json", fail)
    with pytest.raises(InterruptedError):
        w.run()
    data = snapshot(w)
    assert data["completed"] == 2 and data["provisional"] == 0
    assert data["covered"] == data["failed"] == data["exhausted"] == 1
    assert data["batch"]["active"] and not data["pilot"]
    assert data["issues"][0]["batch_number"] == 1
    assert data["status"] == "Checking batch"
    monkeypatch.setattr(runner, "atomic_json", save)
    assert w.run() == 0
    assert snapshot(w)["completed"] == len(w.calls) == 2


def test_unattended_dashboard_distinguishes_partial_from_full_holds(workers, capsys):
    w = workers
    write_plan(w.plan, [listing(1), listing(2, "grubhub")])
    w.outcomes["doordash", "dr-1"] = "unresolved"
    snapshots = []
    w.after = lambda *_: snapshots.append(snapshot(w))
    assert w.run("--last-batch", "1", "--unattended-minutes", "85") == 0
    data = snapshots[-1]
    assert data["batch"]["launch_limit"] and not data["batch"]["holds"]
    assert data["batch"]["restricted"] == {"doordash": 1}
    assert data["status"] != "Provider review"
    view.report(data)
    text = capsys.readouterr().out
    assert "Launch cutoff" in text and "1 profile paused" in text


def test_manual_hold_no_raw_state_or_script_in_export(workers, capsys):
    w = workers
    name = "</script><script>alert('x')</script>"
    write_plan(w.plan, [dict(listing(1), name=name), listing(2)])
    w.outcomes["doordash", "dr-1"] = "access_denied"
    assert w.run() == 2
    data = snapshot(w)
    assert data["alert"] and data["status"] == "Provider review" and data["remaining"] == 1
    assert data["batch"]["holds"]["doordash"]["phase"] == "manual"
    assert data["issues"][0]["restaurant"] == name
    assert data["issues"][0]["menu_url"] == listing(1)["url"]
    payload = json.dumps(data)
    assert payload.count("https://") == 1
    for secret in (str(w.root), "route", "profile", "done_file"):
        assert secret not in payload
    assert name not in view.page(data)
    view.report(data)
    assert "DoorDash · Review required · Access denied" in capsys.readouterr().out
    assert len(w.calls) == 1


def test_active_audit_pace_stale_resources_and_stop(workers):
    w = workers
    write_plan(w.plan, [listing(i) for i in range(12)])
    w.outcomes["doordash", "dr-0"] = "missing"

    def inspect(root, state):
        if len(w.calls) < 11:
            return
        now = int(datetime.now(timezone.utc).timestamp())
        ctrl = runner.read(root / "control.json")
        runner.atomic_json(root / "control.json", dict(ctrl, started=now-120))
        sample = dict(at=runner.core.iso(), min_available_mb=6000, disk_free_mb=8000, cpu_peak_pct=95,
                      cpu_mean_pct=70, normal=dict(secret="private"))
        runner.atomic_json(root / "health.json", sample)
        active = snapshot(w, now=now)
        assert active["status"] == "Running" and active["eta"] and active["rate"] == 300
        assert active["completed"] == active["provisional"] == 10
        assert active["remaining"] == 2 and active["covered"] == 0 and active["failed"] == 1
        assert active["issues"][0]["batch_number"] == 1
        assert active["batch"]["jobs"]["doordash"]["name"] == "Cafe"
        assert "private" not in json.dumps(active)
        late = snapshot(w, now=now+40)
        assert late["status"] == "Health report overdue" and not late["eta"]
        runner.atomic_json(root / "health.json", dict(sample, disk_free_mb=400))
        assert snapshot(w)["status"] == "Resource limit"
        (w.root / "STOP").touch()
        assert snapshot(w)["status"] == "Stopping"

    w.after = inspect
    assert w.run() == 2
    final = snapshot(w)
    assert final["status"] == "Stopped" and final["remaining"] == 1
    assert final["covered"] == 10 and final["exhausted"] == 1


def test_screenshots_follow_the_audited_attempt_and_only_serve_its_png_files(workers):
    w = workers
    write_plan(w.plan, [listing(1, "grubhub"), listing(2)])
    w.outcomes["grubhub", "dr-1"] = "pickup_mode_mismatch"
    png = b"\x89PNG\r\n\x1a\n"
    images, live = {}, []

    def inspect(root, state):
        if len(w.calls) == 1:
            job, = state["jobs"].values()
            raw = Path(job["done_file"]).parent / "pickup/menus/raw"
            raw.mkdir(parents=True)
            (raw / "grubhub-order-failure.png").write_bytes(png + b"order")
            (raw / "grubhub-1-evidence.png").write_bytes(png + b"menu")
            (raw / "private.png").write_bytes(png + b"private")
            (raw / "grubhub-2-evidence.png").symlink_to(raw / "private.png")
        else:
            live.append(snapshot(w, images=images)["issues"][0])

    w.after = inspect
    assert w.run() == 0
    data = snapshot(w, images=images)
    issue, = data["issues"]
    assert issue["menu_url"] == live[0]["menu_url"] == listing(1, "grubhub")["url"]
    shots = issue["screenshots"]
    assert shots == live[0]["screenshots"]
    assert [s["label"] for s in shots] == ["Order controls", "Menu"]
    assert len(images) == 2 and str(w.root) not in json.dumps(data)
    assert snapshot(w)["issues"][0]["screenshots"] == []  # Standalone export has no local server.
    with view.server(0, lambda: data, images=images) as http:
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            with closing(HTTPConnection(*http.server_address, timeout=3)) as conn:
                for shot, content in zip(shots, [b"order", b"menu"]):
                    conn.request("GET", shot["href"])
                    response = conn.getresponse()
                    assert response.status == 200 and response.getheader("Content-Type") == "image/png"
                    assert response.read() == png + content
                href = shots[0]["href"]
                images[href].write_bytes(b"unexpected text")
                for path in (href, "/screenshots/../private.png", "/screenshots/private.png"):
                    conn.request("GET", path)
                    assert conn.getresponse().status == 404
        finally:
            http.shutdown()
            thread.join()


def test_web_server_has_no_write_or_arbitrary_file_endpoints(workers):
    w = workers
    write_plan(w.plan, [listing(1)])
    with view.server(0, lambda: snapshot(w)) as http:
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            assert http.server_address[0] == "127.0.0.1"
            with closing(HTTPConnection(*http.server_address, timeout=3)) as conn:
                for path, code in [("/", 200), ("/status.json", 200), ("/catalog.sqlite", 404), ("/STOP", 404)]:
                    conn.request("GET", path)
                    response = conn.getresponse()
                    assert response.status == code
                    content = response.read()
                    if path == "/status.json":
                        assert json.loads(content)["completed"] == 0
                        assert response.getheader("Cache-Control") == "no-store"
                    if path == "/":
                        assert b'"refresh": 10' in content
                conn.request("GET", "/status.json", headers={"Host": "example.org"})
                assert conn.getresponse().status == 403
                conn.request("POST", "/STOP")
                assert conn.getresponse().status == 501
        finally:
            http.shutdown()
            thread.join()
    assert not w.calls and not (w.root / "STOP").exists()


def test_challenges_count_observed_visits_and_ignore_incomplete_lines(tmp_path):
    records = [("a", "page_seen"), ("a", "detected"), ("a", "changed"), ("a", "cleared"),
               ("b", "egress_verified"), ("c", "unresolved"), ("d", "page_seen"),
               ("e", "reviewed_challenge"), ("f", "access_denied")]
    path = tmp_path / "challenges.jsonl"
    path.write_text("".join(json.dumps(dict(visit=v, event=e, provider="toast")) + "\n"
                            for v, e in records) + '{"partial"')
    totals = view.challenge_totals(path)
    assert totals["all"] == totals["toast"] == dict(observed=5, challenged=3, cleared=1, timed_out=1)


def test_live_jobs_include_both_visits_on_the_same_provider(workers):
    w = workers
    write_plan(w.plan, [listing(1, "grubhub"), listing(2, "grubhub")])
    plan = view.Campaign(w.plan, EMPTY)
    cp = dict(active=dict(number=1, phase="breadth", keys=list(plan.listings)))
    folder = runner.directory(w.root, 1)
    (folder / "shallow").mkdir(parents=True)
    state = runner.core.default_state()
    state["jobs"] = {n: dict(target_key=f"grubhub:dr-{n}", started_at=runner.core.iso()) for n in (1, 2)}
    state["shallow_pacing"] = dict(job_cycle=[7])
    runner.core.write_state(runner.state_path(folder), state)
    runner.atomic_json(folder / "health.json", dict(at=runner.core.iso(), min_available_mb=4600,
        disk_free_mb=6600, cpu_mean_pct=42, cpu_peak_pct=61))
    batch, _ = view.read_batch(w.root, cp, plan, datetime.now(timezone.utc).timestamp())
    assert len(batch["jobs"]) == 2 and batch["health"]["cap"] == 7


def test_attended_cutoff_label(workers, capsys):
    write_plan(workers.plan, [listing(1)])
    previews = []
    workers.after = lambda *_: previews.append(snapshot(workers))
    assert workers.run("--last-batch", "1", "--attended-minutes", "130") == 0
    assert previews[0]["batch"]["attendance"] == "Attended"
    view.report(previews[0])
    assert "Attended · Launch cutoff" in capsys.readouterr().out
