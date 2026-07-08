"""Tests for state.get_agent_mode / set_agent_mode + the daemon CLI (workspace#208)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from otto import state
from otto.commands import daemon as daemon_cmd


@pytest.fixture
def fake_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    state.save_atomic(state.empty_state())
    return tmp_path


def test_default_agent_mode_is_attended(fake_state):
    assert state.get_agent_mode() == "attended"


def test_set_and_get_agent_mode_round_trip(fake_state):
    state.set_agent_mode("unattended")
    assert state.get_agent_mode() == "unattended"
    state.set_agent_mode("both")
    assert state.get_agent_mode() == "both"
    state.set_agent_mode("attended")
    assert state.get_agent_mode() == "attended"


def test_set_agent_mode_rejects_unknown_value(fake_state):
    with pytest.raises(state.StateError, match="unknown agent_mode"):
        state.set_agent_mode("autonomous")


def test_get_agent_mode_falls_back_when_state_corrupted(fake_state):
    # Manually write a state.json with an unknown agent_mode value.
    s = state.load()
    s["agent_mode"] = "bogus"
    state.save_atomic(s)
    # Should NOT raise — defensive fallback returns the default.
    assert state.get_agent_mode() == "attended"


def test_get_agent_mode_accepts_in_memory_dict(fake_state):
    """Pass an in-memory state dict to avoid taking a fresh flock."""
    s = state.empty_state()
    s["agent_mode"] = "both"
    assert state.get_agent_mode(s) == "both"


def test_cmd_agent_mode_show(fake_state, capsys):
    state.set_agent_mode("unattended")
    rc = daemon_cmd.cmd_agent_mode(mode=None)
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "unattended"


def test_cmd_agent_mode_set(fake_state, capsys):
    rc = daemon_cmd.cmd_agent_mode(mode="both")
    assert rc == 0
    assert state.get_agent_mode() == "both"


def test_cmd_agent_mode_set_invalid(fake_state):
    with pytest.raises(state.StateError):
        daemon_cmd.cmd_agent_mode(mode="autonomous")
