"""Regression tests for provider-neutral harvest-supervisor primitives."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path


import menu_harvest_orchestrator_core as core


class Target:
    def __init__(self, key: str) -> None:
        self.key = key


def test_choose_work_accepts_a_non_restaurant_target_and_respects_cooldown() -> None:
    target = Target("toast-location-123")
    state = core.default_state()
    state["history"] = [{"target_key": target.key, "started_at": core.iso()}]
    assert core.choose_work([target], ("pickup",), state, timedelta(hours=1), __import__("random").Random(4)) is None


def test_reap_jobs_accepts_provider_neutral_job_labels(tmp_path: Path) -> None:
    done = tmp_path / "done.json"
    done.write_text(json.dumps({
        "finished_at": core.iso(), "exit_code": 0, "unproductive": True, "metrics": {},
    }), encoding="utf-8")
    state = core.default_state()
    state["jobs"] = {
        "job": {
            "pid": 999999, "done_file": str(done), "started_at": core.iso(),
            "profile_id": "profile-a", "target_key": "toast-location-123",
            "target_name": "Toast Place", "mode": "pickup",
        }
    }
    messages = core.reap_jobs(state, ema_alpha=0.25, max_unproductive_attempts=1)
    assert messages == ["reaped Toast Place (pickup): interrupted_or_failed"]
    assert "toast-location-123|pickup" in state["blocked_work"]
