"""Tests for `otto worker-idle` (issue #91 + #99)."""
from __future__ import annotations

import json

import pytest

from otto import state
from otto.commands import worker_idle as wi_mod


@pytest.fixture
def populated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    s = state.empty_state()
    state.register_pane(s, "manager", iterm_session_uuid="iterm-mgr", name="manager")
    state.register_pane(s, "A", iterm_session_uuid="iterm-A", name="A")
    state.set_active_worker(
        s, "A", issue_num=91, issue_title="strict /clear",
        claude_session_uuid="claude-A-uuid",
    )
    state.save(s)
    return s


@pytest.fixture
def idle_log(tmp_path, monkeypatch):
    p = tmp_path / "idle-events.jsonl"
    monkeypatch.setattr(wi_mod, "IDLE_EVENTS_PATH", p)
    return p


@pytest.fixture(autouse=True)
def disable_verify_subprocess(monkeypatch):
    """Capture _spawn_verify_subprocess calls so no real CLI fires in tests."""
    spawned = []
    def fake_spawn(slot):
        spawned.append(slot)
        return True, None
    monkeypatch.setattr(wi_mod, "_spawn_verify_subprocess", fake_spawn)
    return spawned


def _read_jsonl(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# Cooling → pending-verify (default behaviour, #99)
# ---------------------------------------------------------------------------


def test_stop_on_cooling_slot_transitions_to_pending_verify(
    populated_state, idle_log, disable_verify_subprocess,
):
    s = state.load()
    state.set_cooling(s, "A")
    state.save(s)

    payload = {"session_id": "claude-A-uuid", "hook_event_name": "Stop"}
    wi_mod.process(slot=None, stdin_payload=payload)

    s = state.load()
    # Slot is NOT idle — it's pending-verify (#99 change).
    assert s["active_workers"]["A"] is not None
    assert s["active_workers"]["A"]["pending_verify"] is True
    assert s["active_workers"]["A"]["cooling"] is False
    entries = _read_jsonl(idle_log)
    assert entries[0]["slot"] == "A"
    assert entries[0]["was_cooling"] is True
    assert entries[0]["result"] == "pending-verify"
    assert disable_verify_subprocess == ["A"]


def test_disable_env_falls_back_to_direct_idle(
    populated_state, idle_log, disable_verify_subprocess, monkeypatch,
):
    """OTTO_VERIFY_DISABLE=1 restores #91's direct cooling → idle behaviour."""
    monkeypatch.setenv("OTTO_VERIFY_DISABLE", "1")
    s = state.load()
    state.set_cooling(s, "A")
    state.save(s)

    payload = {"session_id": "claude-A-uuid"}
    wi_mod.process(slot=None, stdin_payload=payload)

    s = state.load()
    # WITH disable: slot becomes fully idle.
    assert s["active_workers"]["A"] is None
    entries = _read_jsonl(idle_log)
    assert entries[0]["result"] == "cooling-cleared-disabled"
    assert disable_verify_subprocess == []


def test_stop_on_in_progress_slot_is_noop(populated_state, idle_log):
    payload = {"session_id": "claude-A-uuid"}
    wi_mod.process(slot=None, stdin_payload=payload)
    s = state.load()
    assert s["active_workers"]["A"]["issue_num"] == 91
    entries = _read_jsonl(idle_log)
    assert entries[0]["was_cooling"] is False
    assert entries[0]["result"] == "no-op"


def test_unresolvable_session_id_is_noop(populated_state, idle_log):
    payload = {"session_id": "no-such-uuid"}
    wi_mod.process(slot=None, stdin_payload=payload)
    s = state.load()
    assert s["active_workers"]["A"]["issue_num"] == 91
    entries = _read_jsonl(idle_log)
    assert entries[0]["slot"] is None
    assert entries[0]["result"] == "unresolved"


def test_explicit_slot_overrides_stdin(
    populated_state, idle_log, disable_verify_subprocess,
):
    s = state.load()
    state.set_cooling(s, "A")
    state.save(s)

    wi_mod.process(slot="A", stdin_payload=None)
    s = state.load()
    assert state.is_pending_verify(s, "A")


def test_invalid_slot_arg_logged_unresolved(populated_state, idle_log):
    wi_mod.process(slot="Z", stdin_payload=None)
    entries = _read_jsonl(idle_log)
    assert entries[0]["result"] == "unresolved"


def test_manager_session_id_is_unresolved(populated_state, idle_log):
    s = state.load()
    s["manager_pane"]["claude_session_uuid"] = "claude-mgr-uuid"
    state.save(s)

    payload = {"session_id": "claude-mgr-uuid"}
    wi_mod.process(slot=None, stdin_payload=payload)

    entries = _read_jsonl(idle_log)
    assert entries[0]["slot"] is None
    assert entries[0]["result"] == "unresolved"
    s = state.load()
    assert s["active_workers"]["A"]["issue_num"] == 91


def test_repeated_stops_after_pending_verify_are_noop(
    populated_state, idle_log, disable_verify_subprocess,
):
    """First Stop: cooling → pending-verify. Subsequent Stops: no-op."""
    s = state.load()
    state.set_cooling(s, "A")
    state.save(s)

    payload = {"session_id": "claude-A-uuid"}
    wi_mod.process(slot=None, stdin_payload=payload)
    wi_mod.process(slot=None, stdin_payload=payload)

    entries = _read_jsonl(idle_log)
    assert entries[0]["result"] == "pending-verify"
    assert entries[1]["result"] == "no-op"
    s = state.load()
    assert state.is_pending_verify(s, "A")
    assert disable_verify_subprocess == ["A"]


def test_subprocess_failure_logged_but_state_intact(
    populated_state, idle_log, monkeypatch,
):
    """If the verify subprocess can't be spawned, the slot is still in
    pending_verify (the daemon backstop will retry the judge)."""
    def failing_spawn(slot):
        return False, "OSError: spawn failed"
    monkeypatch.setattr(wi_mod, "_spawn_verify_subprocess", failing_spawn)

    s = state.load()
    state.set_cooling(s, "A")
    state.save(s)

    payload = {"session_id": "claude-A-uuid"}
    wi_mod.process(slot=None, stdin_payload=payload)

    s = state.load()
    assert state.is_pending_verify(s, "A")
    entries = _read_jsonl(idle_log)
    assert entries[0]["result"] == "pending-verify"
    assert entries[0]["verify_subprocess_spawned"] is False
    assert "OSError" in entries[0]["verify_subprocess_error"]
