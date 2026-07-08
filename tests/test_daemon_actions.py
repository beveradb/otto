"""Tests for daemon Action dataclasses."""
from otto.daemon import actions


def test_dispatch_action_serializes():
    a = actions.DispatchAction(slot="A", issue_num=712)
    assert a.to_log_dict() == {"type": "dispatch", "slot": "A", "issue": 712}


def test_stuck_pushbullet_action_serializes():
    a = actions.StuckPushbulletAction(
        slot="B", issue_num=100, silent_minutes=47, fingerprint="B:100",
    )
    assert a.to_log_dict() == {
        "type": "stuck-pushbullet", "slot": "B", "issue": 100,
        "silent_minutes": 47, "fingerprint": "B:100",
    }


def test_ghost_pushbullet_action_serializes():
    a = actions.GhostPushbulletAction(slot="C", issue_num=200)
    assert a.to_log_dict() == {"type": "ghost-pushbullet", "slot": "C", "issue": 200}


def test_triage_action_serializes():
    a = actions.TriageAction(issue_num=725)
    assert a.to_log_dict() == {"type": "triage", "issue": 725}


def test_re_triage_action_serializes():
    a = actions.ReTriageAction(issue_num=730, new_comment_marker="2026-04-28T05:30:00Z")
    assert a.to_log_dict() == {
        "type": "re-triage",
        "issue": 730,
        "new_comment_marker": "2026-04-28T05:30:00Z",
    }


def test_checkpoint_action_serializes():
    """Issue #70 — auto-rotation action."""
    a = actions.CheckpointAction(slot="B", issue_num=70)
    assert a.to_log_dict() == {"type": "checkpoint", "slot": "B", "issue": 70}


def test_redispatch_on_approve_action_serializes():
    """Workspace#1229 — deterministic /approve detector emits this when an
    authorized reviewer's comment lands on an awaiting-input issue."""
    a = actions.RedispatchOnApproveAction(
        issue_num=1226,
        new_comment_marker="2026-05-21T09:15:23Z",
        source="pr:backend#1089",
        approver="alice",
    )
    assert a.to_log_dict() == {
        "type": "redispatch-on-approve",
        "issue": 1226,
        "new_comment_marker": "2026-05-21T09:15:23Z",
        "source": "pr:backend#1089",
        "approver": "alice",
    }
