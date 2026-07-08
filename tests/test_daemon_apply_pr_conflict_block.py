"""Apply-handler tests for the pr_conflict_block actions (workspace#751)."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from otto.daemon import apply as apply_mod
from otto.daemon.actions import (
    PrConflictNudgeAction,
    PrConflictPushAction,
)


def _state_with_pane_a(monkeypatch):
    fake_state = {
        "panes": {"A": {"iterm_session_uuid": "U-A"}},
        "active_workers": {"A": {"issue_num": 751}},
    }
    monkeypatch.setattr(
        "otto.daemon.apply.state_mod.load", lambda: fake_state,
    )
    return fake_state


def test_nudge_sends_text_to_pane_with_pr_url(monkeypatch):
    """The nudge body is a single block typed into the pane via
    ``send_text`` + ``submit_return`` (the safe-prompts path)."""
    _state_with_pane_a(monkeypatch)
    backend = MagicMock()
    monkeypatch.setattr("otto.daemon.apply.detect_backend", lambda: backend)

    audit_calls = []
    monkeypatch.setattr(
        "otto.daemon.apply.audit_log.append",
        lambda **kw: audit_calls.append(kw),
    )

    action = PrConflictNudgeAction(
        slot="A",
        issue_num=751,
        repo="acme/backend",
        pr_num=835,
        merge_state_status="DIRTY",
        fingerprint="A:751:pr-conflict:acme/backend#835",
    )
    result = apply_mod.apply_pr_conflict_nudge(action)

    assert result["status"] == "ok"
    backend.send_text.assert_called_once()
    body_arg = backend.send_text.call_args[0][1]
    # The nudge text MUST include: PR URL, conflict status, suggested action.
    assert "github.com/acme/backend/pull/835" in body_arg
    assert "DIRTY" in body_arg
    assert "rebase" in body_arg.lower()
    backend.submit_return.assert_called_once_with("U-A")

    # Audit log shape (workspace#751 AC):
    assert len(audit_calls) == 1
    log_kw = audit_calls[0]
    assert log_kw["cmd"] == "daemon.pr_conflict_block.nudge_sent"
    args = log_kw["args"]
    assert args["slot"] == "A"
    assert args["issue_num"] == 751
    assert args["pr_num"] == 835
    assert args["repo"] == "acme/backend"
    assert args["merge_state_status"] == "DIRTY"
    assert args["fingerprint"] == "A:751:pr-conflict:acme/backend#835"


def test_nudge_raises_when_pane_unregistered(monkeypatch):
    """No iterm_session_uuid for the slot → ApplyError, no backend call."""
    monkeypatch.setattr(
        "otto.daemon.apply.state_mod.load",
        lambda: {"panes": {}, "active_workers": {}},
    )
    backend = MagicMock()
    monkeypatch.setattr("otto.daemon.apply.detect_backend", lambda: backend)

    action = PrConflictNudgeAction(
        slot="A", issue_num=751,
        repo="acme/backend", pr_num=835,
        merge_state_status="DIRTY",
        fingerprint="A:751:pr-conflict:acme/backend#835",
    )
    with pytest.raises(apply_mod.ApplyError, match="no iterm_session_uuid"):
        apply_mod.apply_pr_conflict_nudge(action)
    backend.send_text.assert_not_called()


def test_push_calls_push_cmd_with_human_input_required(monkeypatch):
    """``PrConflictPushAction`` → push_cmd.push with HUMAN_INPUT_REQUIRED."""
    push_calls = []

    def fake_push(*, message, title, by_pane, reason):
        push_calls.append({
            "message": message, "title": title,
            "by_pane": by_pane, "reason": reason,
        })

    audit_calls = []
    monkeypatch.setattr("otto.daemon.apply.push_cmd.push", fake_push)
    monkeypatch.setattr(
        "otto.daemon.apply.audit_log.append",
        lambda **kw: audit_calls.append(kw),
    )

    from otto.commands import push as push_cmd

    action = PrConflictPushAction(
        slot="A",
        issue_num=751,
        repo="acme/backend",
        pr_num=835,
        merge_state_status="DIRTY",
        fingerprint="A:751:pr-conflict:acme/backend#835",
        age_s=35 * 60,
    )
    result = apply_mod.apply_pr_conflict_push(action)
    assert result["status"] == "ok"

    assert len(push_calls) == 1
    p = push_calls[0]
    # Title must mention pane + issue + PR
    assert "pane A" in p["title"]
    assert "#751" in p["title"]
    # Body must include PR URL, status, age, action.
    body_lc = p["message"].lower()
    assert "github.com/acme/backend/pull/835" in body_lc
    assert "dirty" in body_lc
    assert "rebase" in body_lc
    assert p["reason"] == push_cmd.PushReason.HUMAN_INPUT_REQUIRED
    assert p["by_pane"] == "daemon"

    # Audit trail (workspace#751 AC):
    assert len(audit_calls) == 1
    assert audit_calls[0]["cmd"] == "daemon.pr_conflict_block.push_sent"


def test_dispatch_table_routes_new_actions():
    """Dispatch table covers both new action types."""
    assert PrConflictNudgeAction in apply_mod._DISPATCH_TABLE
    assert PrConflictPushAction in apply_mod._DISPATCH_TABLE
