"""Tests for the daemon's auto-checkpoint rule (issue #70).

When ctx_pct exceeds the threshold AND the pane is at a stable boundary
(idle / awaiting-input), emit a CheckpointAction. Skip mid-tool-use,
errored, completed, manual, ghost, and below-threshold panes.
"""
from __future__ import annotations

import time

import pytest

from otto import context as ctx_mod
from otto import pane_state
from otto.daemon.actions import CheckpointAction
from otto.daemon.rules import auto_checkpoint


def _reading(pct: float) -> ctx_mod.ContextReading:
    return ctx_mod.ContextReading(
        used=int(pct * 10_000), max=1_000_000, pct=pct,
        model="claude-opus-4-7", fresh_as_of=time.time(),
    )


def _ps(name: str) -> pane_state.PaneState:
    return pane_state.PaneState(name=name, reason="test")


def _state_with_active(slot: str, *, manual: bool = False) -> dict:
    return {
        "panes": {slot: {"iterm_session_uuid": f"UUID-{slot}"}},
        "active_workers": {
            slot: {"issue_num": 100, "issue_title": "x", "manual": manual,
                   "claude_session_uuid": f"jsonl-{slot}"},
        },
    }


def test_no_action_when_below_threshold(monkeypatch):
    monkeypatch.setenv("OTTO_CONTEXT_THRESHOLD_PCT", "70")
    actions = auto_checkpoint.decide(
        state=_state_with_active("A"),
        ctx_readings={"A": _reading(50.0)},
        pane_states={"A": _ps("idle")},
        live_uuids={"UUID-A"},
        threshold_pct=70,
    )
    assert actions == []


def test_action_when_idle_and_above_threshold():
    actions = auto_checkpoint.decide(
        state=_state_with_active("A"),
        ctx_readings={"A": _reading(85.0)},
        pane_states={"A": _ps("idle")},
        live_uuids={"UUID-A"},
        threshold_pct=70,
    )
    assert actions == [CheckpointAction(slot="A", issue_num=100)]


def test_action_when_awaiting_input_and_above_threshold():
    actions = auto_checkpoint.decide(
        state=_state_with_active("A"),
        ctx_readings={"A": _reading(72.5)},
        pane_states={"A": _ps("awaiting-input")},
        live_uuids={"UUID-A"},
        threshold_pct=70,
    )
    assert actions == [CheckpointAction(slot="A", issue_num=100)]


def test_no_action_when_running():
    """Mid-tool-use must NOT be interrupted; wait for stable boundary next tick."""
    actions = auto_checkpoint.decide(
        state=_state_with_active("A"),
        ctx_readings={"A": _reading(85.0)},
        pane_states={"A": _ps("running")},
        live_uuids={"UUID-A"},
        threshold_pct=70,
    )
    assert actions == []


def test_no_action_when_errored():
    """Errored panes are stuck-detect's territory — checkpoint won't help."""
    actions = auto_checkpoint.decide(
        state=_state_with_active("A"),
        ctx_readings={"A": _reading(85.0)},
        pane_states={"A": _ps("errored")},
        live_uuids={"UUID-A"},
        threshold_pct=70,
    )
    assert actions == []


def test_no_action_when_completed():
    """Slot is about to release on its own."""
    actions = auto_checkpoint.decide(
        state=_state_with_active("A"),
        ctx_readings={"A": _reading(85.0)},
        pane_states={"A": _ps("completed")},
        live_uuids={"UUID-A"},
        threshold_pct=70,
    )
    assert actions == []


def test_no_action_when_unknown():
    """Unknown state ⇒ don't act blindly."""
    actions = auto_checkpoint.decide(
        state=_state_with_active("A"),
        ctx_readings={"A": _reading(85.0)},
        pane_states={"A": _ps("unknown")},
        live_uuids={"UUID-A"},
        threshold_pct=70,
    )
    assert actions == []


def test_no_action_when_pane_is_ghost():
    """Ghost panes: skip — ghost rule will Pushbullet."""
    actions = auto_checkpoint.decide(
        state=_state_with_active("A"),
        ctx_readings={"A": _reading(85.0)},
        pane_states={"A": _ps("idle")},
        live_uuids=set(),  # A is ghost
        threshold_pct=70,
    )
    assert actions == []


def test_no_action_when_manual():
    """Slot marked manual: human is driving; daemon stays out."""
    actions = auto_checkpoint.decide(
        state=_state_with_active("A", manual=True),
        ctx_readings={"A": _reading(85.0)},
        pane_states={"A": _ps("idle")},
        live_uuids={"UUID-A"},
        threshold_pct=70,
    )
    assert actions == []


def test_no_action_when_no_reading():
    """Pane has no JSONL/usage yet — skip rather than crash."""
    actions = auto_checkpoint.decide(
        state=_state_with_active("A"),
        ctx_readings={"A": None},
        pane_states={"A": _ps("idle")},
        live_uuids={"UUID-A"},
        threshold_pct=70,
    )
    assert actions == []


def test_picks_most_overloaded_when_multiple():
    """Cap one CheckpointAction per tick. Pick the most-overloaded pane."""
    state = {
        "panes": {
            "A": {"iterm_session_uuid": "UUID-A"},
            "B": {"iterm_session_uuid": "UUID-B"},
            "C": {"iterm_session_uuid": "UUID-C"},
        },
        "active_workers": {
            "A": {"issue_num": 100, "issue_title": "a", "claude_session_uuid": "j-a"},
            "B": {"issue_num": 200, "issue_title": "b", "claude_session_uuid": "j-b"},
            "C": {"issue_num": 300, "issue_title": "c", "claude_session_uuid": "j-c"},
        },
    }
    actions = auto_checkpoint.decide(
        state=state,
        ctx_readings={
            "A": _reading(72.0),
            "B": _reading(95.0),  # most overloaded
            "C": _reading(80.0),
        },
        pane_states={
            "A": _ps("idle"), "B": _ps("idle"), "C": _ps("idle"),
        },
        live_uuids={"UUID-A", "UUID-B", "UUID-C"},
        threshold_pct=70,
    )
    assert actions == [CheckpointAction(slot="B", issue_num=200)]


def test_no_action_when_idle_pane_has_no_active_worker():
    """A pane that's idle by daemon-state-discrimination but happens to have
    no active_worker (race) is skipped — nothing to checkpoint."""
    state = {
        "panes": {"A": {"iterm_session_uuid": "UUID-A"}},
        "active_workers": {"A": None},
    }
    actions = auto_checkpoint.decide(
        state=state,
        ctx_readings={"A": _reading(85.0)},
        pane_states={"A": _ps("idle")},
        live_uuids={"UUID-A"},
        threshold_pct=70,
    )
    assert actions == []
