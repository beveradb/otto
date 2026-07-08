"""Apply-handler test for the StaleInProgressPushAction (workspace#860)."""
from __future__ import annotations

from otto.commands import push as push_cmd
from otto.daemon import apply as apply_mod
from otto.daemon.actions import StaleInProgressPushAction


def test_apply_stale_in_progress_push_sends_pushbullet(monkeypatch):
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

    action = StaleInProgressPushAction(
        issue_num=722,
        issue_title="PLN PR-7 saturation handoff",
    )
    result = apply_mod.apply_stale_in_progress_push(action)

    assert result["status"] == "ok"

    # Push shape — title names the issue, body contains the exact gh
    # invocation Alice copy-pastes to recover.
    assert len(push_calls) == 1
    push = push_calls[0]
    assert push["reason"] is push_cmd.PushReason.HUMAN_INPUT_REQUIRED
    assert "#722" in push["title"]
    assert "722" in push["message"]
    assert "PLN PR-7 saturation handoff" in push["message"]
    assert "otto:state:in-progress" in push["message"]
    # Recovery commands must be in the body.
    assert "gh issue edit 722" in push["message"]
    assert "otto:state:backlog" in push["message"]
    assert push["by_pane"] == "daemon"

    # Audit-log forensic record per workspace#166.
    assert len(audit_calls) == 1
    log = audit_calls[0]
    assert log["cmd"] == "daemon.stale_in_progress_detected"
    assert log["args"]["issue_num"] == 722
    assert log["args"]["issue_title"] == "PLN PR-7 saturation handoff"


def test_apply_stale_in_progress_push_dispatch_table_wired(monkeypatch):
    """``apply.apply()`` dispatches the action — guards against forgetting
    to wire the handler into the registry."""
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

    action = StaleInProgressPushAction(
        issue_num=999,
        issue_title="some title",
    )
    result = apply_mod.apply(action)
    assert result["status"] == "ok"
    assert len(push_calls) == 1
    assert len(audit_calls) == 1
