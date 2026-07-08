"""Apply-handler test for the PaneContentWedgePushAction (workspace#797)."""
from __future__ import annotations

from otto.commands import push as push_cmd
from otto.daemon import apply as apply_mod
from otto.daemon.actions import PaneContentWedgePushAction


def test_apply_pane_content_wedge_push_sends_pushbullet(monkeypatch):
    """First push: title says 'otto pane wedge', body includes the
    pane tail + recovery hint, ``re_escalation_age_s == 0``.
    """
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

    action = PaneContentWedgePushAction(
        slot="A",
        issue_num=797,
        pane_fingerprint="abc123def456",
        age_s=60 * 60,
        pane_tail="some pane content showing\n  Enable auto mode?\n  ❯ 1. Yes\n  2. No\n",
        re_escalation_age_s=0,
    )
    result = apply_mod.apply_pane_content_wedge_push(action)
    assert result["status"] == "ok"

    assert len(push_calls) == 1
    push = push_calls[0]
    assert push["reason"] is push_cmd.PushReason.HUMAN_INPUT_REQUIRED
    assert push["by_pane"] == "daemon"
    assert "pane wedge" in push["title"].lower()
    assert "A" in push["title"] and "797" in push["title"]
    assert "Enable auto mode" in push["message"]
    assert "otto pane recover A" in push["message"]
    assert "otto release A --force" in push["message"]

    assert len(audit_calls) == 1
    log = audit_calls[0]
    assert log["cmd"] == "daemon.pane_content_wedge_detected"
    assert log["args"]["slot"] == "A"
    assert log["args"]["issue_num"] == 797
    assert log["args"]["pane_fingerprint"] == "abc123def456"
    assert log["args"]["age_s"] == 60 * 60
    assert log["args"]["re_escalation_age_s"] == 0


def test_apply_pane_content_wedge_re_escalation_title_distinguished(monkeypatch):
    """Re-escalation: title says 'still wedged' and includes age."""
    push_calls = []
    monkeypatch.setattr(
        "otto.daemon.apply.push_cmd.push",
        lambda **kw: push_calls.append(kw),
    )
    monkeypatch.setattr(
        "otto.daemon.apply.audit_log.append",
        lambda **kw: None,
    )

    action = PaneContentWedgePushAction(
        slot="B",
        issue_num=100,
        pane_fingerprint="xyz",
        age_s=130 * 60,
        pane_tail="…",
        re_escalation_age_s=130 * 60,
    )
    apply_mod.apply_pane_content_wedge_push(action)

    push = push_calls[0]
    assert "still wedged" in push["title"].lower()
    assert "2h" in push["title"] or "130m" in push["title"] or "h+" in push["title"]


def test_apply_pane_content_wedge_dispatch_table_wired(monkeypatch):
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

    action = PaneContentWedgePushAction(
        slot="A",
        issue_num=797,
        pane_fingerprint="fp",
        age_s=3600,
        pane_tail="x",
        re_escalation_age_s=0,
    )
    result = apply_mod.apply(action)
    assert result["status"] == "ok"
    assert len(push_calls) == 1
    assert len(audit_calls) == 1
