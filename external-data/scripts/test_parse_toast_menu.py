"""Regression coverage for parsing full and incremental Toast artifacts."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "external-data/scripts/parse_toast_menu.py"
spec = importlib.util.spec_from_file_location("toast_menu_parser", SCRIPT)
assert spec and spec.loader
parser = importlib.util.module_from_spec(spec)
sys.modules["toast_menu_parser"] = parser
spec.loader.exec_module(parser)


def test_incremental_unvisited_item_does_not_claim_to_have_no_options() -> None:
    assert parser.captured_options({"item_id": "unvisited"}, True) is None
    assert parser.captured_options(
        {"item_id": "empty", "modal_capture_status": "confirmed_optionless", "option_groups": []}, True,
    ) == []
    assert parser.captured_options(
        {"item_id": "configured", "modal_capture_status": "captured", "option_groups": [{"group": "Size"}]}, True,
    ) == [{"group": "Size"}]


def test_legacy_option_groups_remain_available_without_a_status_field() -> None:
    assert parser.captured_options({"item_id": "legacy", "option_groups": []}, True) == []
    assert parser.captured_options({"item_id": "disabled", "option_groups": [{"group": "Size"}]}, False) is None
