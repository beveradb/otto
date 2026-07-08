"""Tests for the lifecycle-idle short-circuit in `otto escalate-prompt` (issue #185).

Mirrors the daemon-side filter added in PR#176 / refined in PR#184. When
the resolved slot is in cooling or pending-verify (including the
``verify_decision="needs-attention"`` sub-state), the synchronous
Notification hook MUST short-circuit before pushing Pushbullet —
otherwise the worker's success message gets wrapped in a "otto pause"
push during the cooling window, which is exactly the false positive
PR#176 prevented on the daemon side but did not prevent on the
synchronous side.

The result code is ``lifecycle-idle-skipped`` — distinct from the
existing values and intentionally NOT in
``stale_prompts._TERMINAL_RESULTS`` so a real prompt with the same
fingerprint after the slot returns to active work is still escalatable.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from otto import state
from otto.commands import escalate_prompt as ep_mod


# ---------------------------------------------------------------------------
# Fixtures (replicate the populated state shape from test_escalate_prompt.py
# so this test file can be read standalone)
# ---------------------------------------------------------------------------


@pytest.fixture
def populated_state(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    s = state.empty_state()
    state.register_pane(s, "manager", iterm_session_uuid="iterm-mgr", name="wfm-manager")
    state.register_pane(s, "A", iterm_session_uuid="iterm-A", name="wfm-worker-A")
    state.register_pane(s, "B", iterm_session_uuid="iterm-B", name="wfm-worker-B")
    state.set_active_worker(
        s, "A", issue_num=185, issue_title="lifecycle-idle filter",
        claude_session_uuid="claude-A-uuid",
    )
    state.save(s)
    return s


@pytest.fixture
def empty_catalog(tmp_path):
    p = tmp_path / "safe-prompts.yaml"
    p.write_text("version: 1\npatterns: []\n")
    return p


@pytest.fixture
def prompts_jsonl(tmp_path, monkeypatch):
    p = tmp_path / "prompts.jsonl"
    monkeypatch.setattr(ep_mod, "PROMPTS_LOG_PATH", p)
    return p


@pytest.fixture
def mock_backend():
    b = MagicMock()
    b.read_contents = MagicMock(return_value="")
    b.send_text = MagicMock()
    b.submit_return = MagicMock()
    b.focus_pane = MagicMock()
    return b


def _read_jsonl(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# Cooling slot
# ---------------------------------------------------------------------------


def test_cooling_slot_skips_pushbullet(
    populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch,
):
    """A Notification firing while slot is in cooling MUST NOT push."""
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)

    state.locked_update(lambda s: state.set_cooling(s, "A"))

    pane_text = "Cleanup complete. Branch deleted, slot released.\n"
    mock_backend.read_contents.return_value = pane_text
    ep_mod.process(
        slot="A",
        stdin_payload=None,
        text=None,
        catalog_path=empty_catalog,
        backend=mock_backend,
        notification_type=None,
    )

    push.assert_not_called()
    mock_backend.send_text.assert_not_called()
    mock_backend.submit_return.assert_not_called()

    entries = _read_jsonl(prompts_jsonl)
    assert len(entries) == 1
    assert entries[0]["slot"] == "A"
    assert entries[0]["result"] == "lifecycle-idle-skipped"
    assert entries[0]["lifecycle_state"] == "cooling"


# ---------------------------------------------------------------------------
# Pending-verify slot
# ---------------------------------------------------------------------------


def test_pending_verify_slot_skips_pushbullet(
    populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch,
):
    """A Notification firing while slot is in pending-verify MUST NOT push.

    This is the concrete regression evidence cited in #185:
      03:18:39Z  worker-idle      slot=A  result=pending-verify  by_pane=hook
      03:19:39Z  push             title="otto pause: pane A on #178"  by_pane=hook
    """
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)

    state.locked_update(lambda s: state.set_cooling(s, "A"))
    state.locked_update(lambda s: state.set_pending_verify(s, "A"))

    pane_text = "Worker just finished its task.\n"
    mock_backend.read_contents.return_value = pane_text
    ep_mod.process(
        slot="A",
        stdin_payload=None,
        text=None,
        catalog_path=empty_catalog,
        backend=mock_backend,
        notification_type=None,
    )

    push.assert_not_called()
    mock_backend.send_text.assert_not_called()

    entries = _read_jsonl(prompts_jsonl)
    assert len(entries) == 1
    assert entries[0]["result"] == "lifecycle-idle-skipped"
    assert entries[0]["lifecycle_state"] == "pending_verify"


def test_verify_needs_attention_skips_pushbullet(
    populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch,
):
    """verify_decision=needs-attention is a pending_verify sub-state.

    Mirrors workspace#182's invariant on the daemon side: needs-attention
    is reached after the judge has run but before human review releases
    the slot, and ``pending_verify=True`` is preserved across the
    decision recording. The lifecycle filter must catch it.
    """
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)

    state.locked_update(lambda s: state.set_cooling(s, "A"))
    state.locked_update(lambda s: state.set_pending_verify(s, "A"))
    state.locked_update(lambda s: state.record_verify_decision(
        s, "A",
        decision="needs-attention",
        reasoning="judge flagged worker turn for human review",
        evidence_quote="...",
    ))

    s = state.load()
    assert state.is_pending_verify(s, "A")
    assert s["active_workers"]["A"]["verify_decision"] == "needs-attention"

    mock_backend.read_contents.return_value = "Some prompt text"
    ep_mod.process(
        slot="A",
        stdin_payload=None,
        text=None,
        catalog_path=empty_catalog,
        backend=mock_backend,
        notification_type=None,
    )
    push.assert_not_called()

    entries = _read_jsonl(prompts_jsonl)
    assert entries[0]["result"] == "lifecycle-idle-skipped"
    assert entries[0]["lifecycle_state"] == "pending_verify"


# ---------------------------------------------------------------------------
# Active slot — regression guard
# ---------------------------------------------------------------------------


def test_active_slot_still_escalates(
    populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch,
):
    """Slot is active (not cooling, not pending-verify): escalation must
    happen as before. Ensures the new filter is gated on lifecycle state,
    not a blanket suppression.
    """
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)

    s = state.load()
    assert not state.is_cooling(s, "A")
    assert not state.is_pending_verify(s, "A")

    pane_text = "Do you want to delete the production database?\n  1. Yes\n  2. No\n"
    mock_backend.read_contents.return_value = pane_text
    ep_mod.process(
        slot="A",
        stdin_payload=None,
        text=None,
        catalog_path=empty_catalog,
        backend=mock_backend,
        notification_type=None,
    )

    push.assert_called_once()
    entries = _read_jsonl(prompts_jsonl)
    assert entries[0]["result"] == "escalated"


# ---------------------------------------------------------------------------
# Result code is NOT terminal — does not block legitimate future escalations
# ---------------------------------------------------------------------------


def test_lifecycle_idle_skipped_is_not_terminal_in_stale_prompts_rule():
    """The new result code MUST NOT join ``_TERMINAL_RESULTS`` in the daemon
    rule, otherwise a fingerprint that gets a lifecycle-idle skip would
    suppress later legitimate escalations of the same fingerprint after
    the slot returns to active work.
    """
    from otto.daemon.rules import stale_prompts

    assert "lifecycle-idle-skipped" not in stale_prompts._TERMINAL_RESULTS


def test_lifecycle_idle_skipped_does_not_pollute_cooldown(
    populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch,
):
    """A lifecycle-idle-skipped entry must not appear in the cooldown
    fingerprint set, so a real escalation right after the slot returns
    to active work is not suppressed.
    """
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)

    state.locked_update(lambda s: state.set_cooling(s, "A"))
    pane_text = "Some prompt that would have escalated"
    mock_backend.read_contents.return_value = pane_text
    ep_mod.process(
        slot="A", stdin_payload=None, text=None,
        catalog_path=empty_catalog, backend=mock_backend, notification_type=None,
    )

    state.locked_update(lambda s: state.clear_cooling(s, "A"))
    state.locked_update(lambda s_: state.set_active_worker(
        s_, "A", issue_num=185, issue_title="post-cooling", claude_session_uuid="claude-A2-uuid",
    ))

    ep_mod.process(
        slot="A", stdin_payload=None, text=None,
        catalog_path=empty_catalog, backend=mock_backend, notification_type=None,
    )

    push.assert_called_once()
    entries = _read_jsonl(prompts_jsonl)
    assert entries[0]["result"] == "lifecycle-idle-skipped"
    assert entries[1]["result"] == "escalated"


# ---------------------------------------------------------------------------
# Workspace#446 — journal-side dedup for lifecycle-idle-skipped
# ---------------------------------------------------------------------------


def test_lifecycle_idle_dedups_journal_entry_per_slot_state(
    populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch, tmp_path,
):
    """The Stop hook can fire dozens of times during a single
    pending-verify or cooling state. We must collapse those to one journal
    entry per (slot, lifecycle_state, window) so the manager check-in tail
    sees the state once, not on every Stop tick.

    Workspace#446: prompts.jsonl gets every entry as a forensic record;
    log.jsonl gets only the first within the dedup window.
    """
    from otto import log
    journal = tmp_path / "log.jsonl"
    monkeypatch.setattr(log, "LOG_PATH", journal)
    monkeypatch.setattr(ep_mod, "_pushbullet", MagicMock())

    state.locked_update(lambda s: state.set_cooling(s, "A"))
    mock_backend.read_contents.return_value = "still cooling..."
    for _ in range(3):
        ep_mod.process(
            slot="A", stdin_payload=None, text=None,
            catalog_path=empty_catalog, backend=mock_backend, notification_type=None,
        )

    # prompts.jsonl: three forensic entries.
    prompts_entries = _read_jsonl(prompts_jsonl)
    assert len(prompts_entries) == 3
    assert all(e["result"] == "lifecycle-idle-skipped" for e in prompts_entries)

    # log.jsonl: only one journal entry — second + third deduped.
    journal_entries = [
        json.loads(line) for line in journal.read_text().splitlines() if line.strip()
    ]
    assert len(journal_entries) == 1
    assert journal_entries[0]["result"] == "lifecycle-idle-skipped"
    assert journal_entries[0]["args"]["slot"] == "A"
    assert journal_entries[0]["args"]["lifecycle_state"] == "cooling"


def test_lifecycle_idle_different_state_re_logs(
    populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch, tmp_path,
):
    """When the same slot transitions cooling → pending_verify, the new
    state is a different fingerprint and must surface in the journal —
    otherwise the manager tail would miss state transitions."""
    from otto import log
    journal = tmp_path / "log.jsonl"
    monkeypatch.setattr(log, "LOG_PATH", journal)
    monkeypatch.setattr(ep_mod, "_pushbullet", MagicMock())
    mock_backend.read_contents.return_value = "..."

    state.locked_update(lambda s: state.set_cooling(s, "A"))
    ep_mod.process(
        slot="A", stdin_payload=None, text=None,
        catalog_path=empty_catalog, backend=mock_backend, notification_type=None,
    )
    # cooling → pending_verify (workspace#99 transition; clears cooling).
    state.locked_update(lambda s: state.set_pending_verify(s, "A"))
    ep_mod.process(
        slot="A", stdin_payload=None, text=None,
        catalog_path=empty_catalog, backend=mock_backend, notification_type=None,
    )

    journal_entries = [
        json.loads(line) for line in journal.read_text().splitlines() if line.strip()
    ]
    assert len(journal_entries) == 2
    assert journal_entries[0]["args"]["lifecycle_state"] == "cooling"
    assert journal_entries[1]["args"]["lifecycle_state"] == "pending_verify"
