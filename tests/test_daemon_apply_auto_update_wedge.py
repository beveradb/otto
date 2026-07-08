"""Apply-handler test for the AutoUpdateWedgePushAction (workspace#766)."""
from __future__ import annotations

from otto.commands import push as push_cmd
from otto.daemon import apply as apply_mod
from otto.daemon.actions import AutoUpdateWedgePushAction


def test_apply_auto_update_wedge_push_sends_pushbullet(monkeypatch):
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

    action = AutoUpdateWedgePushAction(
        consecutive_bails=3,
        reason="tracked_diff",
        last_bail_ts="2026-05-02T20:08:30Z",
    )
    result = apply_mod.apply_auto_update_wedge_push(action)

    assert result["status"] == "ok"

    # Pushbullet shape — body must include the actual reason and a
    # diagnosis pointer (journalctl + activity feed).
    assert len(push_calls) == 1
    push = push_calls[0]
    assert push["reason"] is push_cmd.PushReason.HUMAN_INPUT_REQUIRED
    assert "tracked_diff" in push["message"]
    assert "3" in push["message"]  # consecutive_bails
    assert "journalctl" in push["message"]
    assert push["by_pane"] == "daemon"

    # Audit-log shape — forensic record per workspace#166.
    assert len(audit_calls) == 1
    log = audit_calls[0]
    assert log["cmd"] == "daemon.auto_update_wedge_detected"
    assert log["args"]["consecutive_bails"] == 3
    assert log["args"]["reason"] == "tracked_diff"
    assert log["args"]["last_bail_ts"] == "2026-05-02T20:08:30Z"


def test_apply_auto_update_wedge_push_dispatch_table_wired(monkeypatch):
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

    action = AutoUpdateWedgePushAction(
        consecutive_bails=5,
        reason="tracked_diff",
        last_bail_ts="2026-05-02T20:08:30Z",
    )
    result = apply_mod.apply(action)
    assert result["status"] == "ok"
    assert len(push_calls) == 1
    assert len(audit_calls) == 1
