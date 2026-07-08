"""Tests for ``apply_auto_ungate`` (workspace#848).

The rule emits ``AutoUngateAction(issue_num, gating_num, target_state)``;
the apply layer is the only place that mutates GH state. Verify it:

  - Strips the ``gating: #N`` marker from the body
  - Flips the state label gated → backlog | needs-triage
  - Posts a structured audit comment naming the now-closed gating issue
  - Writes one ``daemon.auto-ungate`` audit-log entry

Mirrors the ``stubbed_apply`` pattern from
``test_daemon_apply_re_triage.py`` — capture the gh.* edits and assert on
their shape, no real GH I/O.
"""
from __future__ import annotations

import pytest


@pytest.fixture
def stubbed_apply(monkeypatch):
    """Stub ``gh.issue_view`` / ``issue_edit`` / ``issue_comment`` and
    capture every call. Body and labels mutate in-memory across calls so
    apply layers that read-modify-write (which apply_auto_ungate does for
    the body) see consistent state.
    """
    from otto import gh
    from otto import log as audit_log

    state = {
        "labels": [
            {"name": "otto:state:gated"},
            {"name": "otto:priority:p2"},
            {"name": "otto:repo:workspace"},
            {"name": "otto:assignee:alice"},
        ],
        "body": (
            "## Repos affected\n"
            "- [ ] workspace — _PR will go here once opened_\n\n"
            "## Brief\nbrief text\n\n"
            "## Acceptance criteria\n- ac\n\n"
            "## Notes / context\nnotes\n\n"
            "<!-- wfm-tracking\n"
            "priority: p2\n"
            "source: user\n"
            "autonomy: full\n"
            "gating: #99\n"
            "-->\n"
        ),
    }
    captured_edits: list[dict] = []
    captured_comments: list[dict] = []
    captured_audit: list[dict] = []

    def fake_view(num, **kw):
        return {
            "number": num,
            "title": "Test issue",
            "body": state["body"],
            "labels": list(state["labels"]),
        }

    def fake_edit(num, **kw):
        captured_edits.append({"num": num, **kw})
        if "body" in kw and kw["body"] is not None:
            state["body"] = kw["body"]
        existing = {l["name"] for l in state["labels"]}
        for label in kw.get("remove_labels") or []:
            existing.discard(label)
        for label in kw.get("add_labels") or []:
            existing.add(label)
        state["labels"] = [{"name": n} for n in existing]

    def fake_comment(num, *, repo, body):
        captured_comments.append({"num": num, "repo": repo, "body": body})
        return {
            "html_url": f"https://github.com/x/y/issues/{num}#issuecomment-1",
            "created_at": "2026-05-03T12:00:00Z",
        }

    def fake_audit(*, cmd, args, result, by_pane):
        captured_audit.append({
            "cmd": cmd, "args": args, "result": result, "by_pane": by_pane,
        })

    monkeypatch.setattr(gh, "issue_view", fake_view)
    monkeypatch.setattr(gh, "issue_edit", fake_edit)
    monkeypatch.setattr(gh, "issue_comment", fake_comment)
    monkeypatch.setattr(audit_log, "append", fake_audit)

    return {
        "state": state,
        "edits": captured_edits,
        "comments": captured_comments,
        "audit": captured_audit,
    }


def test_strips_marker_flips_label_posts_comment(stubbed_apply):
    from otto.daemon import apply as apply_mod
    from otto.daemon.actions import AutoUngateAction

    result = apply_mod.apply_auto_ungate(AutoUngateAction(
        issue_num=201, gating_num=99, target_state="backlog",
    ))

    assert result == {"status": "ok", "target_state": "backlog"}

    # Single edit: body strip + label flip.
    assert len(stubbed_apply["edits"]) == 1
    edit = stubbed_apply["edits"][0]
    assert edit["num"] == 201
    assert edit["add_labels"] == ["otto:state:backlog"]
    assert edit["remove_labels"] == ["otto:state:gated"]
    # Body no longer has the gating: marker.
    assert "gating:" not in edit["body"]
    # Other metadata still present (we only stripped gating).
    assert "priority: p2" in edit["body"]
    assert "autonomy: full" in edit["body"]
    # Brief / AC / notes preserved.
    assert "## Brief" in edit["body"]
    assert "brief text" in edit["body"]

    # One audit comment posted, naming the gating issue.
    assert len(stubbed_apply["comments"]) == 1
    comment = stubbed_apply["comments"][0]
    assert comment["num"] == 201
    assert "#99" in comment["body"]
    assert "auto-ungate" in comment["body"].lower()
    assert "backlog" in comment["body"]


def test_target_state_needs_triage_routes_label_correctly(stubbed_apply):
    """When the rule chose ``needs-triage`` (untriaged issue), the apply
    layer must add the ``needs-triage`` label, not ``backlog``."""
    from otto.daemon import apply as apply_mod
    from otto.daemon.actions import AutoUngateAction

    apply_mod.apply_auto_ungate(AutoUngateAction(
        issue_num=201, gating_num=99, target_state="needs-triage",
    ))

    edit = stubbed_apply["edits"][0]
    assert edit["add_labels"] == ["otto:state:needs-triage"]
    assert edit["remove_labels"] == ["otto:state:gated"]


def test_audit_log_entry_emitted(stubbed_apply):
    """Forensic record: every auto-ungate writes one structured entry to
    runtime/log.jsonl so retro analysis can spot pattern frequency."""
    from otto.daemon import apply as apply_mod
    from otto.daemon.actions import AutoUngateAction

    apply_mod.apply_auto_ungate(AutoUngateAction(
        issue_num=201, gating_num=99, target_state="backlog",
    ))

    assert len(stubbed_apply["audit"]) == 1
    entry = stubbed_apply["audit"][0]
    assert entry["cmd"] == "daemon.auto-ungate"
    assert entry["args"] == {
        "issue": 201, "gating_num": 99, "target_state": "backlog",
    }
    assert entry["result"] == "ok"
    assert entry["by_pane"] == "daemon"


def test_action_dispatch_table_routes_to_apply(stubbed_apply):
    """Sanity: the dispatch table in apply.py routes AutoUngateAction
    to apply_auto_ungate. Without this wiring, the tick would log
    'no apply handler for AutoUngateAction' on every emission."""
    from otto.daemon import apply as apply_mod
    from otto.daemon.actions import AutoUngateAction

    result = apply_mod.apply(AutoUngateAction(
        issue_num=201, gating_num=99, target_state="backlog",
    ))
    assert result["status"] == "ok"
