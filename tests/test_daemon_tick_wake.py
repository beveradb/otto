"""End-to-end tick → wake-pipe wiring tests (workspace#208).

Ensures the daemon tick:
  - emits ``new-queue-item`` envelopes only on first appearance,
  - emits ``pane-idle`` envelopes only on busy → idle transitions,
  - silently no-ops in attended mode (gated outcomes appear in the
    journal so we can audit but no FIFO write happens),
  - records ``seen_queue`` + ``idle_slots`` in the journal so the
    next tick has the prior-tick state for edge-detection.
"""
from __future__ import annotations

import json
import os

import pytest

from otto import config, gh, log, state
from otto.daemon import tick as tick_mod


@pytest.fixture
def fake_tick_env(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")
    monkeypatch.setattr(config, "DAEMON_LOG_PATH", tmp_path / "daemon.jsonl")
    monkeypatch.setattr(config, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(config, "AGENT_WAKE_FIFO", tmp_path / "agent-wake.fifo")

    # Stub the backend (no live panes — irrelevant to wake-pipe gating).
    from otto.backends import base as backends_base

    class _StubBackend:
        kind = "iterm2"

        def live_session_uuids(self):
            return set()

    monkeypatch.setattr(backends_base, "detect_backend", lambda: _StubBackend())
    monkeypatch.setattr(tick_mod, "detect_backend", lambda: _StubBackend())

    # No GH calls.
    monkeypatch.setattr(gh, "issue_list", lambda repo, labels: [])
    monkeypatch.setattr(gh, "issue_view", lambda num, **kw: {"labels": []})

    # Initial state: 3 panes registered, all idle, no active workers.
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="U-A", name="A")
    state.register_pane(s, "B", iterm_session_uuid="U-B", name="B")
    state.register_pane(s, "C", iterm_session_uuid="U-C", name="C")
    state.save_atomic(s)
    return tmp_path


def _set_backlog(monkeypatch, items: list[dict]):
    def fake_list(repo, labels=None, **_kw):
        # ``**_kw`` swallows ``state``, ``limit``, etc. so future
        # ``gh.issue_list`` callers (e.g. workspace#1152's orphan rule
        # which passes ``limit=200``) don't TypeError this fake.
        if labels and "otto:state:backlog" in labels:
            return items
        return []
    monkeypatch.setattr(gh, "issue_list", fake_list)


def test_attended_mode_gates_all_wake_writes(fake_tick_env, monkeypatch):
    """Default `attended` mode → wake_writes are 'gated', no FIFO write."""
    state.set_agent_mode("attended")
    _set_backlog(monkeypatch, [{"number": 100, "labels": [
        {"name": "otto:state:backlog"},
        {"name": "otto:assignee:alice"},
    ]}])

    entry = tick_mod.tick_once()
    # Idle slots A,B,C all transitioned to idle on tick #1 (previously empty).
    # Plus issue 100 is new. So we expect 4 wake_writes, all 'gated'.
    assert len(entry["wake_writes"]) >= 4
    for w in entry["wake_writes"]:
        assert w["outcome"] == "gated", w


def test_unattended_mode_writes_to_fifo_for_new_queue_item(fake_tick_env, monkeypatch):
    """`unattended` mode + reader attached → outcome=written for new items."""
    state.set_agent_mode("unattended")
    _set_backlog(monkeypatch, [{"number": 217, "labels": [
        {"name": "otto:state:backlog"},
        {"name": "otto:assignee:alice"},
    ]}])

    # Create FIFO + attach reader so writes don't fail with no-reader.
    fifo = config.AGENT_WAKE_FIFO
    fifo.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(str(fifo), mode=0o600)
    rd = os.open(str(fifo), os.O_RDONLY | os.O_NONBLOCK)
    try:
        entry = tick_mod.tick_once()
        # All wake_writes should report `written` outcome.
        outcomes = {w["outcome"] for w in entry["wake_writes"]}
        assert "written" in outcomes
        assert "gated" not in outcomes
        # Read what landed.
        data = os.read(rd, 65536).decode("utf-8")
        envelopes = [json.loads(l) for l in data.strip().splitlines() if l.strip()]
        # At least one new-queue-item envelope for #217.
        nqi = [e for e in envelopes if e["reason"] == "new-queue-item"]
        assert any(e["issue_num"] == 217 for e in nqi)
    finally:
        os.close(rd)


def test_seen_queue_persists_for_edge_detection(fake_tick_env, monkeypatch):
    """Tick 1 emits new-queue-item for #100; tick 2 (still on queue) does not."""
    state.set_agent_mode("attended")  # gated is fine — we only check the journal
    items = [{"number": 100, "labels": [
        {"name": "otto:state:backlog"},
        {"name": "otto:assignee:alice"},
    ]}]
    _set_backlog(monkeypatch, items)

    e1 = tick_mod.tick_once()
    # Tick 1: 100 is new.
    nqi1 = [w for w in e1["wake_writes"] if w["reason"] == "new-queue-item"]
    assert len(nqi1) == 1
    assert e1["seen_queue"] == [100]

    # Tick 2: same queue. No new-queue-item event.
    e2 = tick_mod.tick_once()
    nqi2 = [w for w in e2["wake_writes"] if w["reason"] == "new-queue-item"]
    assert len(nqi2) == 0
    assert e2["seen_queue"] == [100]


def test_pane_idle_transition_emits_once(fake_tick_env, monkeypatch):
    """Pane busy at tick 1 → idle at tick 2 emits one pane-idle event."""
    state.set_agent_mode("attended")
    _set_backlog(monkeypatch, [])

    # Tick 1: pre-set A as busy, B/C idle.
    s = state.load()
    state.set_active_worker(s, "A", issue_num=1, issue_title="t",
                             claude_session_uuid="u", kickoff_prompt_path=None)
    state.save_atomic(s)
    e1 = tick_mod.tick_once()
    # Tick 1: B and C are now-idle (previously empty), so their pane-idle
    # transition fires once. A is busy.
    pi1 = [w for w in e1["wake_writes"] if w["reason"] == "pane-idle"]
    pi1_slots = {w.get("source") for w in pi1}  # all 'daemon'
    # Just check we have B and C as transitions.
    assert e1["idle_slots"] == ["B", "C"]

    # Tick 2: B/C still idle (no transition). Release A → it transitions.
    s = state.load()
    state.clear_active_worker(s, "A")
    state.save_atomic(s)
    e2 = tick_mod.tick_once()
    pi2 = [w for w in e2["wake_writes"] if w["reason"] == "pane-idle"]
    # Exactly one new transition: A.
    assert len(pi2) == 1
    assert e2["idle_slots"] == ["A", "B", "C"]
