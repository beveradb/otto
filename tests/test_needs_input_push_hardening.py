"""Regression test for workspace#318.

When the push backend is broken (e.g. Pushbullet Pro lapsed, web push not
yet deployed, network outage), ``otto task needs-input`` MUST still:

- post the "Triage requires input" comment on the issue
- flip the state label to ``awaiting-input``
- bump ``last_triage_seen_comment`` (workspace#308 fix)
- write an "ok" audit-log entry (with ``push_status: failed: ...``)
- return without raising, so the CLI exits 0

Before workspace#318 the function let ``push.PushError`` propagate, which
caused the CLI to exit non-zero. Workers and the manager would interpret
this as "parking failed" and either retry the parking (label-flip churn)
or escalate further — even though the issue WAS correctly parked.

The audit-log entry on push failure is critical: without it, future
debugging has no trail showing that the push attempt happened.
"""
from __future__ import annotations

from otto import gh, issue as issue_mod, log as audit_log
from otto.commands import push, task


def test_needs_input_succeeds_when_push_backend_is_down(monkeypatch):
    """The label flip + comment + audit log all succeed even when push raises."""
    initial_body = (
        "## Repos affected\n"
        "- [ ] workspace — _PR will go here once opened_\n\n"
        "## Brief\n"
        "thing\n\n"
        "## Acceptance criteria\n\n"
        "## Notes / context\n\n"
        "<!-- wfm-tracking\n"
        "priority: p2\n"
        "source: worker-escalation\n"
        "-->\n"
    )
    bot_comment_created_at = "2026-04-28T19:00:00Z"

    captured = {
        "edit_calls": [],
        "comment_calls": [],
        "audit_entries": [],
    }

    def fake_view(num, **_kw):
        return {
            "title": "X",
            "body": initial_body,
            "labels": [{"name": "otto:state:needs-triage"}],
            "state": "OPEN",
        }

    def fake_comment(num, **kw):
        captured["comment_calls"].append({"num": num, **kw})
        return {
            "html_url": f"https://github.com/x/y/issues/{num}#issuecomment-1",
            "created_at": bot_comment_created_at,
        }

    def fake_edit(num, **kw):
        captured["edit_calls"].append({"num": num, **kw})

    def fake_audit_append(*, cmd, args, result, by_pane, **_kw):
        captured["audit_entries"].append({
            "cmd": cmd, "args": args, "result": result, "by_pane": by_pane,
        })

    def fake_push_raises(*_a, **_kw):
        raise push.PushError(
            "pushbullet HTTP 400: pushbullet_pro_required"
        )

    monkeypatch.setattr(gh, "issue_view", fake_view)
    monkeypatch.setattr(gh, "issue_comment", fake_comment)
    monkeypatch.setattr(gh, "issue_edit", fake_edit)
    monkeypatch.setattr(audit_log, "append", fake_audit_append)
    monkeypatch.setattr(push, "push", fake_push_raises)

    # The fix: this call must NOT raise.
    task.needs_input(num=298, questions="how do you want to handle Pushbullet?")

    # Comment was posted.
    assert len(captured["comment_calls"]) == 1
    assert captured["comment_calls"][0]["num"] == 298

    # Label flip happened: gh.issue_edit was called with the awaiting-input
    # label and the prior state removed.
    assert len(captured["edit_calls"]) == 1
    edit = captured["edit_calls"][0]
    assert "otto:state:awaiting-input" in (edit.get("add_labels") or [])
    assert "otto:state:needs-triage" in (edit.get("remove_labels") or [])

    # last_triage_seen_comment was bumped (workspace#308 invariant must hold).
    parsed = issue_mod.parse_body(edit["body"])
    assert issue_mod.get_last_triage_seen_comment(parsed) == bot_comment_created_at

    # Audit log records the result as "ok" with a push_status note. Without
    # this, future debugging has no trail of the push failure.
    assert len(captured["audit_entries"]) == 1
    entry = captured["audit_entries"][0]
    assert entry["cmd"] == "task needs-input"
    assert entry["result"] == "ok"
    assert entry["args"]["num"] == 298
    assert "push_status" in entry["args"]
    assert "failed" in entry["args"]["push_status"]
    assert "pushbullet_pro_required" in entry["args"]["push_status"]


def test_needs_input_audit_log_records_ok_when_push_succeeds(monkeypatch):
    """Sanity: when push works, audit log says push_status=ok."""
    initial_body = (
        "## Repos affected\n\n## Brief\nx\n\n## Acceptance criteria\n\n"
        "## Notes / context\n\n<!-- wfm-tracking\nsource: user\n-->\n"
    )

    captured = {"audit_entries": []}

    monkeypatch.setattr(gh, "issue_view", lambda num, **_kw: {
        "title": "X", "body": initial_body,
        "labels": [{"name": "otto:state:needs-triage"}],
        "state": "OPEN",
    })
    monkeypatch.setattr(gh, "issue_comment", lambda num, **_kw: {
        "html_url": "x", "created_at": "2026-04-28T19:00:00Z",
    })
    monkeypatch.setattr(gh, "issue_edit", lambda *_a, **_kw: None)
    monkeypatch.setattr(push, "push", lambda *_a, **_kw: None)

    def fake_audit_append(*, cmd, args, result, by_pane, **_kw):
        captured["audit_entries"].append({"cmd": cmd, "args": args})

    monkeypatch.setattr(audit_log, "append", fake_audit_append)

    task.needs_input(num=42, questions="?")

    assert len(captured["audit_entries"]) == 1
    assert captured["audit_entries"][0]["args"]["push_status"] == "ok"
