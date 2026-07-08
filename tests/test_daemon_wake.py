"""Tests for otto.daemon.wake — the wake-pipe writer (workspace#208)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from otto import config, state
from otto.daemon import wake as wake_mod


@pytest.fixture
def fake_runtime(tmp_path, monkeypatch):
    """Redirect state.json + wake FIFO + agent logs to a tmp_path."""
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(config, "AGENT_WAKE_FIFO", tmp_path / "agent-wake.fifo")
    monkeypatch.setattr(config, "AGENT_TICKS_LOG", tmp_path / "agent-ticks.jsonl")
    monkeypatch.setattr(config, "AGENT_USAGE_LOG", tmp_path / "agent-usage.jsonl")
    s = state.empty_state()
    state.save_atomic(s)
    return tmp_path


def test_envelope_shape_minimal():
    e = wake_mod.envelope(reason="r", source="daemon")
    assert set(e.keys()) == {"ts", "reason", "source"}
    assert e["reason"] == "r"
    assert e["source"] == "daemon"


def test_envelope_includes_optional_fields():
    e = wake_mod.envelope(
        reason="new-queue-item", source="daemon", issue_num=217, slot=None,
        extra={"ack_id": "abc"},
    )
    assert e["issue_num"] == 217
    assert e["ack_id"] == "abc"
    assert "slot" not in e


def test_poke_gated_in_attended_mode(fake_runtime):
    # Default = attended. No FIFO needed since the gate fires before the write.
    state.set_agent_mode("attended")
    result = wake_mod.poke(reason="r", source="daemon")
    assert result["outcome"] == "gated"
    assert result["mode"] == "attended"


def test_poke_unattended_writes_to_fifo(fake_runtime):
    state.set_agent_mode("unattended")
    fifo = config.AGENT_WAKE_FIFO
    os.mkfifo(str(fifo), mode=0o600)

    # Open reader in non-blocking mode so the writer side can complete
    # and we can read whatever it wrote.
    rd = os.open(str(fifo), os.O_RDONLY | os.O_NONBLOCK)
    try:
        result = wake_mod.poke(
            reason="new-queue-item", source="daemon", issue_num=999,
        )
        assert result["outcome"] == "written", result
        data = os.read(rd, 4096).decode("utf-8")
        env = json.loads(data.strip())
        assert env["reason"] == "new-queue-item"
        assert env["source"] == "daemon"
        assert env["issue_num"] == 999
    finally:
        os.close(rd)


def test_poke_no_reader_when_fifo_exists_but_unread(fake_runtime):
    state.set_agent_mode("unattended")
    fifo = config.AGENT_WAKE_FIFO
    os.mkfifo(str(fifo), mode=0o600)
    result = wake_mod.poke(reason="r", source="daemon")
    assert result["outcome"] == "no-reader"


def test_poke_missing_fifo(fake_runtime):
    state.set_agent_mode("unattended")
    # No mkfifo — the fifo path doesn't exist.
    result = wake_mod.poke(reason="r", source="daemon")
    assert result["outcome"] == "missing-fifo"


def test_poke_bypasses_mode_gate_for_explicit_sources(fake_runtime):
    """source='wfm-web' / 'webhook' / 'manual' override the attended gate."""
    state.set_agent_mode("attended")  # default; would gate `daemon`
    fifo = config.AGENT_WAKE_FIFO
    os.mkfifo(str(fifo), mode=0o600)

    rd = os.open(str(fifo), os.O_RDONLY | os.O_NONBLOCK)
    try:
        for src in ("wfm-web", "webhook", "manual"):
            result = wake_mod.poke(reason="r", source=src)
            assert result["outcome"] == "written", (src, result)
            # Drain the reader so the next write doesn't fail PIPE_BUF.
            _ = os.read(rd, 4096)
    finally:
        os.close(rd)


def test_detect_new_queue_items_emits_only_first_appearance():
    queue = [{"number": 100}, {"number": 101}]
    new, current = wake_mod.detect_new_queue_items(
        queue=queue, previously_seen=set(),
    )
    assert sorted(new) == [100, 101]
    assert current == {100, 101}

    # Next tick: 100 is now claimed (gone from queue), 102 is new.
    queue2 = [{"number": 101}, {"number": 102}]
    new2, current2 = wake_mod.detect_new_queue_items(
        queue=queue2, previously_seen=current,
    )
    assert new2 == [102], "101 should not re-fire (still on queue from prior tick)"
    assert current2 == {101, 102}


def test_detect_pane_idle_transitions_emits_only_on_become_idle(fake_runtime):
    s = state.empty_state()
    # Three slots in WORKER_SLOTS — all initially have active_workers=None,
    # so state.idle_panes() reports all three as idle by default.
    state.register_pane(s, "A", iterm_session_uuid="U-A", name="A")
    state.register_pane(s, "B", iterm_session_uuid="U-B", name="B")
    state.register_pane(s, "C", iterm_session_uuid="U-C", name="C")
    state.set_active_worker(s, "A", issue_num=1, issue_title="t",
                             claude_session_uuid="u", kickoff_prompt_path=None)
    # B and C are idle (no active worker); A is busy.
    new, current = wake_mod.detect_pane_idle_transitions(
        state_now=s, previously_idle=set(),
    )
    assert set(new) == {"B", "C"}
    assert "A" not in new
    assert current == {"B", "C"}

    # A finishes; mark idle. previously_idle = {B, C}.
    s["active_workers"]["A"] = None
    new2, current2 = wake_mod.detect_pane_idle_transitions(
        state_now=s, previously_idle=current,
    )
    assert new2 == ["A"], "A just transitioned; B/C did not re-fire"
    assert current2 == {"A", "B", "C"}


def test_oversize_envelope_dropped(fake_runtime, monkeypatch):
    state.set_agent_mode("unattended")
    fifo = config.AGENT_WAKE_FIFO
    os.mkfifo(str(fifo), mode=0o600)

    rd = os.open(str(fifo), os.O_RDONLY | os.O_NONBLOCK)
    try:
        big_extra = {"junk": "x" * 4096}
        result = wake_mod.poke(reason="r", source="daemon", extra=big_extra)
        assert result["outcome"] == "oversize"
    finally:
        os.close(rd)
