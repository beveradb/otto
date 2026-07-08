"""Unit tests for ``otto pause-mark`` (workspace#1417).

A ``{pr,plan}-review-required`` worker calls this at its review-pause block to
stamp an authoritative ``review_paused_at`` on its slot. The daemon's
``pr_review_auto_release`` rule reads that stamp so its hard cap fires even when
transcript PR-discovery fails — the 22h-wedge fix.
"""
from __future__ import annotations

import pytest

from otto import state
from otto.cli import build_parser


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="U-A", name="A")
    state.set_active_worker(
        s, "A", issue_num=1417, issue_title="t", claude_session_uuid="u",
    )
    state.save_atomic(s)
    return tmp_path


def _run(args):
    parser = build_parser()
    ns = parser.parse_args(args)
    return ns.func(ns)


def test_pause_mark_stamps_slot_resolved_from_issue(isolated):
    rc = _run(["pause-mark", "1417"])
    assert rc == 0
    assert state.load()["active_workers"]["A"]["review_paused_at"]


def test_pause_mark_explicit_slot(isolated):
    rc = _run(["pause-mark", "1417", "--slot", "A"])
    assert rc == 0
    assert state.load()["active_workers"]["A"]["review_paused_at"]


def test_pause_mark_idempotent_does_not_reset_clock(isolated):
    assert _run(["pause-mark", "1417"]) == 0
    first = state.load()["active_workers"]["A"]["review_paused_at"]
    assert _run(["pause-mark", "1417"]) == 0
    assert state.load()["active_workers"]["A"]["review_paused_at"] == first


def test_pause_mark_no_matching_slot_is_lenient(isolated):
    # No worker bound to this issue → exit 0 (never break the worker's pause
    # loop), nothing stamped on the unrelated slot.
    rc = _run(["pause-mark", "9999"])
    assert rc == 0
    assert state.load()["active_workers"]["A"].get("review_paused_at") is None
