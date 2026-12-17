"""Fixable repairs need their dialog's strings, or Home Assistant shows an empty window."""

from __future__ import annotations

import json
import string
from pathlib import Path

import pytest

from custom_components.roomwise.const import DOMAIN, REPAIR_AUTOTUNE_PROPOSAL, REPAIR_RECEIVER_MOVED

EN = Path(__file__).resolve().parent.parent / "custom_components" / DOMAIN / "translations" / "en.json"


@pytest.mark.parametrize(
    ("issue_id", "placeholders"),
    [(REPAIR_AUTOTUNE_PROPOSAL, {"summary", "table"}), (REPAIR_RECEIVER_MOVED, {"receivers"})],
)
def test_fixable_repair_strings(issue_id, placeholders):
    issue = json.loads(EN.read_text(encoding="utf-8"))["issues"][issue_id]
    assert issue.keys() == {"title", "fix_flow"}  # hassfest: a description or a fix_flow, never both
    step = issue["fix_flow"]["step"]["confirm"]
    assert {f for _, f, _, _ in string.Formatter().parse(step["description"]) if f} == placeholders
    assert issue["fix_flow"]["abort"].keys() == {"outdated", "not_running"}
