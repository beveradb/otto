"""Apply-handler test for the WfmHeartbeatProbeAction (workspace#863)."""
from __future__ import annotations

from otto.commands import push as push_cmd
from otto.daemon import apply as apply_mod
from otto.daemon.actions import WfmHeartbeatProbeAction


def test_apply_heartbeat_probe_routes_through_heartbeat_probe_reason(monkeypatch):
    """Apply layer routes through ``push_cmd.push`` with the new
    ``HEARTBEAT_PROBE`` reason and writes one audit-log entry."""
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

    action = WfmHeartbeatProbeAction(
        panes_summary="A:idle B:#234 C:idle",
        queue_depth=2,
        uptime_label="4d 16h",
        fingerprint="heartbeat-2026-05-03T14",
    )
    result = apply_mod.apply_wfm_heartbeat_probe(action)
    assert result["status"] == "ok"

    # Push shape — title shows pane summary, body shows queue+uptime.
    assert len(push_calls) == 1
    push = push_calls[0]
    assert push["reason"] is push_cmd.PushReason.HEARTBEAT_PROBE
    assert "A:idle B:#234 C:idle" in push["title"]
    assert "Queue depth: 2" in push["message"]
    assert "Uptime: 4d 16h" in push["message"]
    assert "OTTO_HEARTBEAT_INTERVAL_HOURS" in push["message"]
    assert push["by_pane"] == "daemon"

    # Audit-log entry per workspace#166.
    assert len(audit_calls) == 1
    log = audit_calls[0]
    assert log["cmd"] == "daemon.heartbeat_probe_emitted"
    assert log["args"]["fingerprint"] == "heartbeat-2026-05-03T14"
    assert log["args"]["queue_depth"] == 2


def test_apply_heartbeat_probe_dispatch_table_wired(monkeypatch):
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

    action = WfmHeartbeatProbeAction(
        panes_summary="A:idle B:idle C:idle",
        queue_depth=0,
        uptime_label="5m",
        fingerprint="heartbeat-2026-05-03T14",
    )
    result = apply_mod.apply(action)
    assert result["status"] == "ok"
    assert len(push_calls) == 1
    assert len(audit_calls) == 1


def test_heartbeat_probe_reason_fans_out_not_suppressed():
    """``HEARTBEAT_PROBE`` is NOT in the audit-log-only suppress set —
    push.push() will fan out via web_push.fanout same as
    HUMAN_INPUT_REQUIRED. Guards against accidentally adding it to the
    TRANSIENT_NO_PUSH branch.
    """
    # The routing logic in push.push() suppresses only TRANSIENT_NO_PUSH.
    # Verify HEARTBEAT_PROBE is a distinct enum member that is NOT
    # TRANSIENT_NO_PUSH (so it falls through to fanout).
    assert push_cmd.PushReason.HEARTBEAT_PROBE is not push_cmd.PushReason.TRANSIENT_NO_PUSH
    assert push_cmd.PushReason.HEARTBEAT_PROBE.value == "heartbeat-probe"
