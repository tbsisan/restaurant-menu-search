"""Tests for the deliberately thin Toast harvest supervisor."""

from __future__ import annotations

import importlib.util
import json
import random
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "external-data/scripts/orchestrate_toast_harvests.py"
spec = importlib.util.spec_from_file_location("toast_orchestrator", SCRIPT)
assert spec and spec.loader
orchestrator = importlib.util.module_from_spec(spec)
sys.modules["toast_orchestrator"] = orchestrator
spec.loader.exec_module(orchestrator)


def test_parse_cohort_selects_only_complete_toast_rows() -> None:
    targets = orchestrator.parse_cohort(
        ROOT / "external-data/menu-scraping/recent-doordash-pos-comparison-cohort.md"
    )

    assert [(target.name, target.city) for target in targets] == [
        ("Las Cazuelas", "Detroit"),
        ("Habib's Cuisine", "Dearborn"),
        ("Malek Al-Kabob", "Taylor"),
        ("Paradise Biryani Pone", "Dearborn"),
    ]
    assert all("diningOption=takeout" in target.ordering_url for target in targets)


def test_batch_path_reuses_any_compatible_raw_artifact_by_source_url(tmp_path: Path) -> None:
    target = orchestrator.ToastTarget("Example Place", "Detroit", "https://toast.test/order?diningOption=takeout")
    existing = tmp_path / "old-hand-capture.json"
    existing.write_text(json.dumps({"source_url": target.ordering_url, "result": []}), encoding="utf-8")

    assert orchestrator.batch_path(tmp_path, target) == existing
    # Second call hits stat cache and still returns the same file.
    assert orchestrator.batch_path(tmp_path, target) == existing
    # Modifying the file invalidates the stat cache immediately.
    existing.write_text(json.dumps({"source_url": "https://toast.test/other-place?diningOption=takeout", "result": []}), encoding="utf-8")
    assert orchestrator.batch_path(tmp_path, target) != existing


def test_metrics_distinguish_success_terminal_failure_and_incomplete_work(tmp_path: Path) -> None:
    artifact = tmp_path / "toast.json"
    artifact.write_text(json.dumps({
        "complete": False,
        "result": [
            {"item_id": "one", "modal_capture_status": "captured"},
            {"item_id": "two", "modal_capture_status": "failed", "modal_attempts": 2},
            {"item_id": "three"},
        ],
        "harvest": {
            "selection": {"live_unique_item_count": 3, "active_batch_item_ids": ["two", "three"]},
            "modal_failures": {"terminal_item_ids": ["two"]},
        },
    }), encoding="utf-8")

    metrics = orchestrator.harvest_metrics(artifact)

    assert metrics["successful"] == 1
    assert metrics["active_batch_items"] == 2
    assert metrics["active_batch_pending"] == 1
    assert metrics["terminal_modal_failure_ids"] == ["two"]
    assert not orchestrator.terminal_failure_blocks(metrics)

    artifact.write_text(json.dumps({
        **json.loads(artifact.read_text(encoding="utf-8")),
        "result": json.loads(artifact.read_text(encoding="utf-8"))['result'][:2],
        "harvest": {
            "selection": {"live_unique_item_count": 2, "active_batch_item_ids": ["two"]},
            "modal_failures": {"terminal_item_ids": ["two"]},
        },
    }), encoding="utf-8")
    # Legacy counts can be inspected, but cannot block fresh discovery without
    # a verified inventory receipt.
    assert not orchestrator.terminal_failure_blocks(orchestrator.harvest_metrics(artifact))


def test_jittered_job_mean_is_bounded_and_reproducible() -> None:
    rng = random.Random(17)
    values = [orchestrator.jittered_mean_per_section(1.9, 0.20, rng) for _ in range(500)]

    assert all(1.52 <= value <= 2.28 for value in values)
    assert abs(sum(values) / len(values) - 1.9) < 0.05
    assert orchestrator.jittered_mean_per_section(1.9, 0, random.Random(99)) == 1.9
