"""Tests for `otto escalate-prompt` (issue #82).

The command is invoked by Claude Code's Notification hook on every worker
pause. It captures pane text, matches a safe-prompt catalog, and either
auto-handles the prompt (sending the safe response in the worker pane) or
escalates it (Pushbullet to Alice). Genuine human-decision prompts MUST
escalate.
"""
from __future__ import annotations

import json
import textwrap
from unittest.mock import MagicMock

import pytest

from otto import safe_prompts as sp_mod
from otto import state
from otto.commands import escalate_prompt as ep_mod


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def populated_state(tmp_path, monkeypatch):
    """A state.json with worker A active, claude_session_uuid='claude-A-uuid'."""
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    s = state.empty_state()
    state.register_pane(s, "manager", iterm_session_uuid="iterm-mgr", name="wfm-manager")
    state.register_pane(s, "A", iterm_session_uuid="iterm-A", name="wfm-worker-A")
    state.register_pane(s, "B", iterm_session_uuid="iterm-B", name="wfm-worker-B")
    state.set_active_worker(
        s, "A", issue_num=82, issue_title="Notification hook",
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
def known_safe_catalog(tmp_path):
    p = tmp_path / "safe-prompts.yaml"
    p.write_text(textwrap.dedent("""
        version: 1
        patterns:
          - id: edit-skill
            description: Edit ~/.claude/skills/**
            match_any:
              - "Do you want to make this edit"
            require_all:
              - ".claude/skills/"
            safe_response: "1"
            rationale: Skill files are local config
    """).lstrip())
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
# Slot resolution
# ---------------------------------------------------------------------------


def test_explicit_slot_overrides_stdin(populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch):
    """When SLOT is passed positionally, it wins regardless of stdin."""
    monkeypatch.setattr(ep_mod, "_pushbullet", MagicMock())
    mock_backend.read_contents.return_value = "Need permission to do scary thing"
    ep_mod.process(
        slot="A",
        stdin_payload=None,
        text=None,
        catalog_path=empty_catalog,
        backend=mock_backend,
        notification_type=None,
    )
    entries = _read_jsonl(prompts_jsonl)
    assert len(entries) == 1
    assert entries[0]["slot"] == "A"


def test_stdin_payload_resolves_slot_from_claude_session_uuid(populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch):
    monkeypatch.setattr(ep_mod, "_pushbullet", MagicMock())
    mock_backend.read_contents.return_value = "Some prompt body"
    payload = {"session_id": "claude-A-uuid", "hook_event_name": "Notification"}
    ep_mod.process(
        slot=None,
        stdin_payload=payload,
        text=None,
        catalog_path=empty_catalog,
        backend=mock_backend,
        notification_type=None,
    )
    entries = _read_jsonl(prompts_jsonl)
    assert len(entries) == 1
    assert entries[0]["slot"] == "A"


def test_unresolvable_slot_logs_null_and_no_action(populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch):
    """Notification from manager / unknown session → slot=null, no actions taken."""
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)
    payload = {"session_id": "unknown-uuid", "hook_event_name": "Notification"}
    ep_mod.process(
        slot=None,
        stdin_payload=payload,
        text=None,
        catalog_path=empty_catalog,
        backend=mock_backend,
        notification_type=None,
    )
    entries = _read_jsonl(prompts_jsonl)
    assert len(entries) == 1
    assert entries[0]["slot"] is None
    assert entries[0]["result"] == "unresolved"
    push.assert_not_called()
    mock_backend.send_text.assert_not_called()


# ---------------------------------------------------------------------------
# Workspace#446 — journal-side dedup for unresolved + lifecycle-idle-skipped
# ---------------------------------------------------------------------------


def test_unresolved_dedups_journal_entry_per_uuid(
    populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch, tmp_path,
):
    """Two Notifications for the same orphan UUID within an hour produce
    only one ``unresolved`` entry in the journal — the
    ``runtime/prompts.jsonl`` forensic record still has both.

    Workspace#446 fix for the bug where one orphan claude_session_uuid
    fired 44 ``unresolved`` log lines over 10 hours.
    """
    from otto import log
    journal = tmp_path / "log.jsonl"
    monkeypatch.setattr(log, "LOG_PATH", journal)

    payload = {"session_id": "orphan-uuid-A", "hook_event_name": "Notification"}
    for _ in range(2):
        ep_mod.process(
            slot=None, stdin_payload=payload, text=None,
            catalog_path=empty_catalog, backend=mock_backend, notification_type=None,
        )

    # prompts.jsonl: two forensic entries (one per call).
    prompts_entries = _read_jsonl(prompts_jsonl)
    assert len(prompts_entries) == 2

    # log.jsonl: only one journal entry — the second was deduped.
    journal_entries = [
        json.loads(line) for line in journal.read_text().splitlines() if line.strip()
    ]
    assert len(journal_entries) == 1
    assert journal_entries[0]["cmd"] == "escalate-prompt"
    assert journal_entries[0]["result"] == "unresolved"
    assert journal_entries[0]["args"]["claude_session_uuid"] == "orphan-uuid-A"


def test_unresolved_different_uuid_re_logs(
    populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch, tmp_path,
):
    """A different orphan UUID is a different signal — the journal must
    record it separately, not be silenced by the previous UUID's entry."""
    from otto import log
    journal = tmp_path / "log.jsonl"
    monkeypatch.setattr(log, "LOG_PATH", journal)

    for uuid in ("orphan-A", "orphan-B"):
        ep_mod.process(
            slot=None,
            stdin_payload={"session_id": uuid, "hook_event_name": "Notification"},
            text=None, catalog_path=empty_catalog, backend=mock_backend,
            notification_type=None,
        )

    journal_entries = [
        json.loads(line) for line in journal.read_text().splitlines() if line.strip()
    ]
    assert len(journal_entries) == 2
    assert journal_entries[0]["args"]["claude_session_uuid"] == "orphan-A"
    assert journal_entries[1]["args"]["claude_session_uuid"] == "orphan-B"


# ---------------------------------------------------------------------------
# Routing: known-safe → auto-handle
# ---------------------------------------------------------------------------


def test_known_safe_pattern_auto_handles(populated_state, prompts_jsonl, known_safe_catalog, mock_backend, monkeypatch):
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)
    pane_text = (
        "...some output...\n\n"
        "Do you want to make this edit to ~/.claude/skills/foo/SKILL.md?\n"
        "  1. Yes\n  2. No\n"
    )
    mock_backend.read_contents.return_value = pane_text
    ep_mod.process(
        slot="A",
        stdin_payload=None,
        text=None,
        catalog_path=known_safe_catalog,
        backend=mock_backend,
        notification_type=None,
    )
    # Auto-handled: send the safe response + Enter.
    mock_backend.send_text.assert_called_once_with("iterm-A", "1")
    mock_backend.submit_return.assert_called_once_with("iterm-A")
    # No Pushbullet on auto-handle.
    push.assert_not_called()
    entries = _read_jsonl(prompts_jsonl)
    assert entries[0]["result"] == "auto-handled"
    assert entries[0]["matched_id"] == "edit-skill"
    assert entries[0]["slot"] == "A"


def test_unknown_pattern_escalates_via_pushbullet(populated_state, prompts_jsonl, known_safe_catalog, mock_backend, monkeypatch):
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)
    pane_text = "Do you want to delete the production database?\n  1. Yes\n  2. No\n"
    mock_backend.read_contents.return_value = pane_text
    ep_mod.process(
        slot="A",
        stdin_payload=None,
        text=None,
        catalog_path=known_safe_catalog,
        backend=mock_backend,
        notification_type=None,
    )
    push.assert_called_once()
    push_kwargs = push.call_args.kwargs
    assert "A" in push_kwargs["message"] or "slot A" in push_kwargs["message"].lower()
    assert "82" in push_kwargs["message"]  # active issue context
    mock_backend.send_text.assert_not_called()
    entries = _read_jsonl(prompts_jsonl)
    assert entries[0]["result"] == "escalated"
    assert entries[0]["matched_id"] is None


def test_genuine_human_decision_must_escalate(populated_state, prompts_jsonl, known_safe_catalog, mock_backend, monkeypatch):
    """Acceptance criterion: 'Genuine human-decision prompts MUST escalate, never auto-handle.'

    Verify that a prompt that LOOKS similar to a known-safe pattern but whose
    require_all guard fails (different file path) does NOT auto-handle.
    """
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)
    # match_any matches ("Do you want to make this edit") but require_all
    # ('.claude/skills/') is absent → this is NOT in the safe list.
    pane_text = "Do you want to make this edit to /etc/passwd?\n  1. Yes\n  2. No\n"
    mock_backend.read_contents.return_value = pane_text
    ep_mod.process(
        slot="A",
        stdin_payload=None,
        text=None,
        catalog_path=known_safe_catalog,
        backend=mock_backend,
        notification_type=None,
    )
    mock_backend.send_text.assert_not_called()
    push.assert_called_once()
    entries = _read_jsonl(prompts_jsonl)
    assert entries[0]["result"] == "escalated"


# ---------------------------------------------------------------------------
# Cooldown / dedup
# ---------------------------------------------------------------------------


def test_cooldown_suppresses_duplicate_within_window(populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch):
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)
    mock_backend.read_contents.return_value = "Permission required for some thing"
    # First fire: escalates.
    ep_mod.process(slot="A", stdin_payload=None, text=None,
                   catalog_path=empty_catalog, backend=mock_backend, notification_type=None)
    assert push.call_count == 1
    # Second fire identical text within cooldown: no second push, but logged.
    ep_mod.process(slot="A", stdin_payload=None, text=None,
                   catalog_path=empty_catalog, backend=mock_backend, notification_type=None)
    assert push.call_count == 1
    entries = _read_jsonl(prompts_jsonl)
    assert len(entries) == 2
    assert entries[1]["result"] == "duplicate"


def test_cooldown_also_dedups_dryrun_repeats(populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch):
    """Both dry-run flavors count for cooldown — useful when an operator
    runs `otto escalate-prompt ... --dry-run` twice while testing patterns.
    """
    monkeypatch.setattr(ep_mod, "_pushbullet", MagicMock())
    mock_backend.read_contents.return_value = "Permission required for some thing"
    ep_mod.process(slot="A", stdin_payload=None, text=None,
                   catalog_path=empty_catalog, backend=mock_backend,
                   notification_type=None, dry_run=True)
    ep_mod.process(slot="A", stdin_payload=None, text=None,
                   catalog_path=empty_catalog, backend=mock_backend,
                   notification_type=None, dry_run=True)
    entries = _read_jsonl(prompts_jsonl)
    assert entries[0]["result"] == "escalated-dryrun"
    assert entries[1]["result"] == "duplicate"


def test_cooldown_does_not_suppress_different_prompt(populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch):
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)
    mock_backend.read_contents.return_value = "First prompt"
    ep_mod.process(slot="A", stdin_payload=None, text=None,
                   catalog_path=empty_catalog, backend=mock_backend, notification_type=None)
    mock_backend.read_contents.return_value = "Completely different second prompt"
    ep_mod.process(slot="A", stdin_payload=None, text=None,
                   catalog_path=empty_catalog, backend=mock_backend, notification_type=None)
    assert push.call_count == 2


# ---------------------------------------------------------------------------
# --dry-run
# ---------------------------------------------------------------------------


def test_dry_run_logs_but_takes_no_action(populated_state, prompts_jsonl, known_safe_catalog, mock_backend, monkeypatch):
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)
    pane_text = "Do you want to make this edit to ~/.claude/skills/foo.md?\n  1. Yes\n  2. No"
    mock_backend.read_contents.return_value = pane_text
    ep_mod.process(
        slot="A", stdin_payload=None, text=None,
        catalog_path=known_safe_catalog, backend=mock_backend,
        notification_type=None, dry_run=True,
    )
    mock_backend.send_text.assert_not_called()
    push.assert_not_called()
    entries = _read_jsonl(prompts_jsonl)
    assert entries[0]["result"] == "auto-handled-dryrun"
    assert entries[0]["matched_id"] == "edit-skill"


# ---------------------------------------------------------------------------
# --text override (used in tests + manual replays)
# ---------------------------------------------------------------------------


def test_text_override_skips_pane_read(populated_state, prompts_jsonl, known_safe_catalog, mock_backend, monkeypatch):
    monkeypatch.setattr(ep_mod, "_pushbullet", MagicMock())
    ep_mod.process(
        slot="A",
        stdin_payload=None,
        text="Do you want to make this edit to ~/.claude/skills/foo.md?",
        catalog_path=known_safe_catalog,
        backend=mock_backend,
        notification_type=None,
    )
    mock_backend.read_contents.assert_not_called()
    mock_backend.send_text.assert_called_once_with("iterm-A", "1")


# ---------------------------------------------------------------------------
# Failure isolation
# ---------------------------------------------------------------------------


def test_pane_read_failure_falls_back_to_escalate(populated_state, prompts_jsonl, empty_catalog, monkeypatch):
    """If osascript fails (iTerm closed, etc.) we must NOT crash; we escalate
    with whatever context we have so Alice is still alerted.
    """
    push = MagicMock()
    monkeypatch.setattr(ep_mod, "_pushbullet", push)
    backend = MagicMock()
    backend.read_contents = MagicMock(side_effect=RuntimeError("iTerm not responding"))
    ep_mod.process(
        slot="A", stdin_payload=None, text=None,
        catalog_path=empty_catalog, backend=backend, notification_type=None,
    )
    # We should still have an entry + still push so Alice sees the worker is paused.
    push.assert_called_once()
    entries = _read_jsonl(prompts_jsonl)
    assert entries[0]["result"] == "escalated"
    assert entries[0]["pane_read_error"] is not None


def test_pushbullet_failure_does_not_crash(populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch):
    push = MagicMock(side_effect=RuntimeError("network down"))
    monkeypatch.setattr(ep_mod, "_pushbullet", push)
    mock_backend.read_contents.return_value = "Unknown prompt"
    # Should not raise — hooks are best-effort.
    ep_mod.process(
        slot="A", stdin_payload=None, text=None,
        catalog_path=empty_catalog, backend=mock_backend, notification_type=None,
    )
    entries = _read_jsonl(prompts_jsonl)
    assert entries[0]["push_error"] is not None


# ---------------------------------------------------------------------------
# Notification type passthrough
# ---------------------------------------------------------------------------


def test_notification_type_recorded_in_jsonl(populated_state, prompts_jsonl, empty_catalog, mock_backend, monkeypatch):
    monkeypatch.setattr(ep_mod, "_pushbullet", MagicMock())
    mock_backend.read_contents.return_value = "Permission required"
    ep_mod.process(
        slot="A",
        stdin_payload={"session_id": "claude-A-uuid", "hook_event_name": "Notification"},
        text=None,
        catalog_path=empty_catalog,
        backend=mock_backend,
        notification_type="permission_prompt",
    )
    entries = _read_jsonl(prompts_jsonl)
    assert entries[0]["notification_type"] == "permission_prompt"
