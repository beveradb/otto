"""Tests for `otto agent run` / `otto agent wake` (workspace#208)."""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from otto import config, state
from otto.commands import agent as agent_cmd
from otto.daemon import wake as wake_mod


@pytest.fixture
def fake_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(config, "AGENT_WAKE_FIFO", tmp_path / "agent-wake.fifo")
    monkeypatch.setattr(config, "AGENT_TICKS_LOG", tmp_path / "agent-ticks.jsonl")
    monkeypatch.setattr(config, "AGENT_USAGE_LOG", tmp_path / "agent-usage.jsonl")
    s = state.empty_state()
    state.save_atomic(s)
    state.set_agent_mode("unattended")
    return tmp_path


def test_ensure_fifo_creates_with_mode_0600(fake_runtime):
    fifo = agent_cmd.ensure_fifo()
    assert fifo.is_fifo()
    mode = fifo.stat().st_mode & 0o777
    assert mode == 0o600


def test_ensure_fifo_idempotent(fake_runtime):
    f1 = agent_cmd.ensure_fifo()
    f2 = agent_cmd.ensure_fifo()
    assert f1 == f2 and f1.is_fifo()


def test_ensure_fifo_refuses_non_fifo_path(fake_runtime, tmp_path):
    fifo = config.AGENT_WAKE_FIFO
    fifo.parent.mkdir(parents=True, exist_ok=True)
    fifo.write_text("not a fifo")
    with pytest.raises(RuntimeError, match="not a FIFO"):
        agent_cmd.ensure_fifo()


def test_run_once_fake_event_writes_tick_log(fake_runtime):
    rc = agent_cmd.cmd_run(once=False, once_fake_event=True, dry=True)
    assert rc == 0
    log = config.AGENT_TICKS_LOG
    assert log.exists()
    lines = log.read_text().strip().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["outcome"] == "dry-skeleton"
    assert entry["wake_events"][0]["reason"] == "heartbeat"
    assert entry["wake_events"][0]["source"] == "manual"


def test_drain_on_wake_coalesces_multiple_envelopes(fake_runtime):
    """Three envelopes written before agent reads → one tick with three events."""
    fifo = agent_cmd.ensure_fifo()

    def writer():
        # Brief pause so the agent's reader is established before we poke.
        time.sleep(0.05)
        for i, reason in enumerate(("new-queue-item", "pane-idle", "heartbeat")):
            state_dict = state.load()
            wake_mod.poke(
                reason=reason, source="daemon",
                issue_num=900 + i if reason == "new-queue-item" else None,
                slot="A" if reason == "pane-idle" else None,
                state_dict=state_dict,
            )

    t = threading.Thread(target=writer)
    t.start()
    rc = agent_cmd.cmd_run(once=True, dry=True)
    t.join()
    assert rc == 0

    lines = config.AGENT_TICKS_LOG.read_text().strip().splitlines()
    assert len(lines) == 1, f"expected 1 coalesced tick, got {len(lines)}"
    entry = json.loads(lines[0])
    reasons = [e["reason"] for e in entry["wake_events"]]
    # Order is preserved (FIFO semantics) but the test only cares that all 3 landed.
    assert set(reasons) == {"new-queue-item", "pane-idle", "heartbeat"}


def test_cmd_wake_writes_envelope_when_reader_present(fake_runtime):
    fifo = agent_cmd.ensure_fifo()
    rd = os.open(str(fifo), os.O_RDONLY | os.O_NONBLOCK)
    try:
        rc = agent_cmd.cmd_wake(reason="poke-me", source="manual")
        assert rc == 0
        data = os.read(rd, 4096).decode("utf-8")
        env = json.loads(data.strip())
        assert env["reason"] == "poke-me"
        assert env["source"] == "manual"
    finally:
        os.close(rd)


def test_cmd_wake_returns_nonzero_when_no_reader(fake_runtime):
    """`source='manual'` bypasses the mode gate, so a missing reader is the
    only failure mode here. The CLI returns 1 so an operator script knows
    the poke didn't land."""
    agent_cmd.ensure_fifo()
    rc = agent_cmd.cmd_wake(reason="poke-me", source="manual")
    assert rc == 1


def test_cmd_wake_returns_zero_when_gated(fake_runtime):
    """source='daemon' + attended-mode → outcome='gated', exit 0 (the gate
    is the operator's chosen behaviour, not a failure).
    """
    state.set_agent_mode("attended")
    rc = agent_cmd.cmd_wake(reason="poke-me", source="daemon")
    assert rc == 0


def test_safe_parse_skips_malformed_lines():
    # Non-JSON, non-dict, empty — all return None.
    assert agent_cmd._safe_parse("not json") is None
    assert agent_cmd._safe_parse("123") is None
    assert agent_cmd._safe_parse("[]") is None
    assert agent_cmd._safe_parse("") is None
    assert agent_cmd._safe_parse('{"a": 1}') == {"a": 1}


def test_run_one_tick_calls_claude_and_logs_cost(fake_runtime, monkeypatch):
    """Non-dry tick with a successful mocked `claude --print` writes both
    AGENT_TICKS_LOG and AGENT_USAGE_LOG with extracted cost fields."""
    fake_stdout = (
        '{"type": "system", "subtype": "init"}\n'
        '{"type": "assistant", "text": "summary fetched, all idle"}\n'
        '{"type": "result", "total_cost_usd": 0.0421, '
        '"duration_ms": 14200, "usage": {"input_tokens": 5821, "output_tokens": 312}}\n'
    )
    monkeypatch.setattr(agent_cmd, "_invoke_claude_print", lambda prompt, **kw: {
        "exit_code": 0, "stdout": fake_stdout, "stderr": "",
    })
    events = [{"reason": "heartbeat", "source": "manual", "ts": "2026-04-28T07:00:00Z"}]
    entry = agent_cmd._run_one_tick(events, dry=False)
    assert entry["outcome"] == "ok"
    assert entry["cost_usd"] == 0.0421
    assert entry["input_tokens"] == 5821
    assert entry["output_tokens"] == 312
    # Usage log got one line.
    usage_lines = config.AGENT_USAGE_LOG.read_text().strip().splitlines()
    assert len(usage_lines) == 1
    usage = json.loads(usage_lines[0])
    assert usage["cost_usd"] == 0.0421


def test_run_one_tick_records_error_on_nonzero_exit(fake_runtime, monkeypatch):
    monkeypatch.setattr(agent_cmd, "_invoke_claude_print", lambda prompt, **kw: {
        "exit_code": 1, "stdout": "", "stderr": "auth failed",
    })
    events = [{"reason": "heartbeat", "source": "manual"}]
    entry = agent_cmd._run_one_tick(events, dry=False)
    assert entry["outcome"] == "error"
    assert "claude exited 1" in entry["error"]
    assert "auth failed" in entry["error"]
    # No usage logged on error.
    assert not config.AGENT_USAGE_LOG.exists() or \
        not config.AGENT_USAGE_LOG.read_text().strip()


def test_run_one_tick_records_error_on_invoke_exception(fake_runtime, monkeypatch):
    def boom(prompt, **kw):
        raise RuntimeError("subprocess unavailable")
    monkeypatch.setattr(agent_cmd, "_invoke_claude_print", boom)
    events = [{"reason": "heartbeat", "source": "manual"}]
    entry = agent_cmd._run_one_tick(events, dry=False)
    assert entry["outcome"] == "error"
    assert "subprocess unavailable" in entry["error"]


def test_parse_cost_handles_missing_result_line():
    """If the stream-json output never emitted a `type:result` envelope
    (e.g. claude crashed mid-stream), parse returns {} so the agent
    journals the tick without cost fields rather than raising.
    """
    stdout = '{"type":"assistant","text":"midway"}\n'
    assert agent_cmd._parse_cost_from_stream_json(stdout) == {}


def test_parse_cost_picks_last_result_line():
    """Multiple result envelopes (replay or hook): take the last one."""
    stdout = (
        '{"type":"result","total_cost_usd":0.01,"usage":{"input_tokens":100,"output_tokens":10}}\n'
        '{"type":"result","total_cost_usd":0.05,"usage":{"input_tokens":500,"output_tokens":50}}\n'
    )
    parsed = agent_cmd._parse_cost_from_stream_json(stdout)
    assert parsed["cost_usd"] == 0.05
