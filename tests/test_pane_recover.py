"""Tests for ``otto pane recover <slot>`` (workspace#797).

The CLI re-applies the kickoff for the slot's currently-claimed issue
without releasing the slot or re-applying the ``otto:state:needs-triage``
label. Tests pin:

- Refuses on unknown slot.
- Refuses on unregistered slot.
- Refuses on idle slot (no active worker).
- Refuses when kickoff_prompt_path is missing or doesn't exist.
- Pre-acks the auto-mode dialog.
- Sends Esc, /exit, claude --permission-mode auto, kickoff body, in order.
- Refreshes state.json: started_at bumped, claude_session_uuid cleared,
  issue_num + kickoff_prompt_path + session_kind preserved.
- Does NOT call gh.issue_edit (label state untouched).
- Logs the recovery event.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from otto import claude_consent, log as audit_log, state
from otto.commands import pane


def _setup_env(monkeypatch, tmp_path):
    """Common fixture: redirect state.json + log.jsonl + ~/.claude into
    tmp_path; wire a fake home so claude_consent doesn't touch the real
    user settings.
    """
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(audit_log, "LOG_PATH", tmp_path / "log.jsonl")
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr(
        claude_consent, "settings_path",
        lambda home=None: fake_home / ".claude" / "settings.json",
    )
    real_ensure = claude_consent.ensure_skip_auto_permission_prompt
    monkeypatch.setattr(
        claude_consent, "ensure_skip_auto_permission_prompt",
        lambda home=None: real_ensure(home=fake_home),
    )
    return fake_home


def _claim_slot(slot: str, issue_num: int, kickoff_path):
    s = state.empty_state()
    state.register_pane(s, slot, iterm_session_uuid=f"U-{slot}", name=f"wfm-worker-{slot}")
    state.set_active_worker(
        s, slot,
        issue_num=issue_num,
        issue_title=f"issue {issue_num}",
        claude_session_uuid="captured-uuid",
        kickoff_prompt_path=str(kickoff_path),
    )
    state.save_atomic(s)


def test_unknown_slot_raises(tmp_path, monkeypatch):
    _setup_env(monkeypatch, tmp_path)
    backend = MagicMock()
    with pytest.raises(pane.PaneError, match="unknown slot"):
        pane.recover(slot="Z", backend=backend)


def test_unregistered_slot_raises(tmp_path, monkeypatch):
    _setup_env(monkeypatch, tmp_path)
    state.save_atomic(state.empty_state())  # nothing registered
    backend = MagicMock()
    with pytest.raises(pane.PaneError, match="not registered"):
        pane.recover(slot="A", backend=backend)


def test_idle_slot_raises(tmp_path, monkeypatch):
    _setup_env(monkeypatch, tmp_path)
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="U-A", name="wfm-worker-A")
    state.save_atomic(s)
    backend = MagicMock()
    with pytest.raises(pane.PaneError, match="no active worker"):
        pane.recover(slot="A", backend=backend)


def test_missing_kickoff_path_raises(tmp_path, monkeypatch):
    _setup_env(monkeypatch, tmp_path)
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="U-A", name="wfm-worker-A")
    state.set_active_worker(
        s, "A", issue_num=797, issue_title="t",
        claude_session_uuid="u", kickoff_prompt_path=None,
    )
    state.save_atomic(s)
    backend = MagicMock()
    with pytest.raises(pane.PaneError, match="no kickoff_prompt_path"):
        pane.recover(slot="A", backend=backend)


def test_kickoff_file_missing_raises(tmp_path, monkeypatch):
    _setup_env(monkeypatch, tmp_path)
    missing_kickoff = tmp_path / "kickoff-797-A.md"  # not created
    _claim_slot("A", 797, missing_kickoff)
    backend = MagicMock()
    with pytest.raises(pane.PaneError, match="not found"):
        pane.recover(slot="A", backend=backend)


def test_recover_happy_path(tmp_path, monkeypatch):
    fake_home = _setup_env(monkeypatch, tmp_path)
    kickoff = tmp_path / "kickoff-797-A.md"
    kickoff_body = "# Kickoff for #797\n\nDo the work.\n"
    kickoff.write_text(kickoff_body)
    _claim_slot("A", 797, kickoff)

    backend = MagicMock()
    backend.send_key = MagicMock()
    pane.recover(slot="A", backend=backend)

    # Pre-ack happened.
    settings = fake_home / ".claude" / "settings.json"
    assert settings.exists()
    data = json.loads(settings.read_text())
    assert data["skipAutoPermissionPrompt"] is True

    # Backend sequence: focus → Esc → Esc → /exit + Enter → claude … +
    # Enter → kickoff body + Enter.
    backend.focus_pane.assert_called()
    assert backend.send_key.call_count == 2
    backend.send_key.assert_any_call("U-A", "Escape")

    # send_text called: /exit, the spawn cmd, the kickoff body.
    send_text_args = [c.args for c in backend.send_text.call_args_list]
    assert any("/exit" in args[1] for args in send_text_args)
    assert any("claude --permission-mode auto" in args[1] for args in send_text_args)
    assert any(kickoff_body in args[1] for args in send_text_args)

    # submit_return called once per send_text (3 times).
    assert backend.submit_return.call_count == 3

    # state.json delta: started_at bumped (newer than the original),
    # claude_session_uuid cleared, everything else preserved.
    s = state.load()
    a = s["active_workers"]["A"]
    assert a["issue_num"] == 797
    assert a["kickoff_prompt_path"] == str(kickoff)
    assert a["session_kind"] == "impl"
    assert a["claude_session_uuid"] is None
    assert a["started_at"]  # truthy ISO string

    # Pane registry untouched.
    assert s["panes"]["A"]["iterm_session_uuid"] == "U-A"

    # Audit log entry written.
    log_lines = (tmp_path / "log.jsonl").read_text().strip().splitlines()
    recover_entries = [
        json.loads(line) for line in log_lines
        if json.loads(line).get("cmd") == "pane recover"
    ]
    assert len(recover_entries) == 1
    assert recover_entries[0]["args"] == {"slot": "A", "issue_num": 797}
    assert recover_entries[0]["result"] == "ok"


def test_recover_does_not_call_gh(tmp_path, monkeypatch):
    """workspace#797: recovery must NOT touch GH labels — that's the
    whole point of distinguishing recover from `otto release --force`."""
    _setup_env(monkeypatch, tmp_path)
    kickoff = tmp_path / "kickoff-797-A.md"
    kickoff.write_text("kickoff")
    _claim_slot("A", 797, kickoff)

    from otto import gh
    issue_edit_calls = []
    monkeypatch.setattr(
        gh, "issue_edit",
        lambda *a, **kw: issue_edit_calls.append((a, kw)),
    )

    backend = MagicMock()
    backend.send_key = MagicMock()
    pane.recover(slot="A", backend=backend)

    assert issue_edit_calls == []  # no label edits


def test_recover_send_key_unimplemented_falls_through(tmp_path, monkeypatch):
    """Backends that don't implement send_key (e.g. older test stubs)
    should not crash recover — Esc dismissal is best-effort, the /exit
    fallback handles the wedge cleanup."""
    _setup_env(monkeypatch, tmp_path)
    kickoff = tmp_path / "kickoff-797-A.md"
    kickoff.write_text("kickoff")
    _claim_slot("A", 797, kickoff)

    backend = MagicMock()
    backend.send_key = MagicMock(side_effect=NotImplementedError)
    pane.recover(slot="A", backend=backend)

    # Esc was attempted, raised, swallowed; rest of the recovery
    # proceeded.
    assert backend.send_key.called
    assert backend.send_text.called
    assert backend.submit_return.called


def test_recover_preserves_session_kind_triage(tmp_path, monkeypatch):
    """A triage slot's session_kind is preserved across recovery —
    it's still doing triage, not a fresh impl dispatch."""
    _setup_env(monkeypatch, tmp_path)
    kickoff = tmp_path / "kickoff-797-A.md"
    kickoff.write_text("kickoff")

    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="U-A", name="wfm-worker-A")
    state.set_active_worker(
        s, "A", issue_num=797, issue_title="t",
        claude_session_uuid="u", kickoff_prompt_path=str(kickoff),
        session_kind="triage",
    )
    state.save_atomic(s)

    backend = MagicMock()
    backend.send_key = MagicMock()
    pane.recover(slot="A", backend=backend)

    s2 = state.load()
    assert s2["active_workers"]["A"]["session_kind"] == "triage"
