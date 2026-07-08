"""Apply-handler test for the SilentStarvationPushAction (workspace#704)."""
from __future__ import annotations

from otto.commands import push as push_cmd
from otto.daemon import apply as apply_mod
from otto.daemon.actions import SilentStarvationPushAction


def test_apply_silent_starvation_push_sends_pushbullet(monkeypatch):
    """Apply layer routes through ``push_cmd.push`` with
    HUMAN_INPUT_REQUIRED and writes one audit-log entry."""
    push_calls = []
    audit_calls = []

    def fake_push(*, message, title, by_pane=None, reason):
        push_calls.append({
            "message": message,
            "title": title,
            "by_pane": by_pane,
            "reason": reason,
        })

    monkeypatch.setattr("otto.daemon.apply.push_cmd.push", fake_push)
    monkeypatch.setattr(
        "otto.daemon.apply.audit_log.append",
        lambda **kw: audit_calls.append(kw),
    )

    action = SilentStarvationPushAction(
        in_scope_count=0,
        total_open_backlog_count=4,
        consecutive_ticks=5,
    )
    result = apply_mod.apply_silent_starvation_push(action)

    assert result["status"] == "ok"

    # Pushbullet shape — body must include the actual numbers and a
    # pointer to where Alice can investigate.
    assert len(push_calls) == 1
    push = push_calls[0]
    assert push["reason"] is push_cmd.PushReason.HUMAN_INPUT_REQUIRED
    assert "0" in push["message"]  # in_scope_count
    assert "4" in push["message"]  # total_open_backlog_count
    assert "otto queue" in push["message"]  # diagnosis pointer
    assert push["by_pane"] == "daemon"

    # Audit-log shape — forensic record per workspace#166.
    assert len(audit_calls) == 1
    log = audit_calls[0]
    assert log["cmd"] == "daemon.silent_starvation_detected"
    assert log["args"]["in_scope_count"] == 0
    assert log["args"]["total_open_backlog_count"] == 4
    assert log["args"]["consecutive_ticks"] == 5


def test_apply_silent_starvation_push_dispatch_table_wired(monkeypatch):
    """``apply.apply()`` dispatches the action to the handler — guards
    against forgetting to wire it into the registry."""
    push_calls = []
    audit_calls = []

    monkeypatch.setattr(
        "otto.daemon.apply.push_cmd.push",
        lambda **kw: push_calls.append(kw),
    )
    monkeypatch.setattr(
        "otto.daemon.apply.audit_log.append",
        lambda **kw: audit_calls.append(kw),
    )

    action = SilentStarvationPushAction(
        in_scope_count=0,
        total_open_backlog_count=7,
        consecutive_ticks=5,
    )
    result = apply_mod.apply(action)
    assert result["status"] == "ok"
    assert len(push_calls) == 1
    assert len(audit_calls) == 1
