"""Regression test for workspace#308.

Simulates the workspace#299 timeline (2026-04-28):

1. Worker C runs ``otto task needs-input 299`` → posts "Triage requires input"
   comment + flips state to ``awaiting-input``.
2. Daemon's next tick scans awaiting-input issues; the issue's only comment
   is now the bot's self-comment.

Before workspace#308: ``re_triage.decide`` returned a ``ReTriageAction``
because ``last_triage_seen_comment`` was empty and the bot's comment was
"newer than" the empty marker. This caused ``apply_re_triage`` to flip the
issue back through ``needs-triage`` → triage LLM → ``backlog`` → fresh
worker dispatch with no human input to act on.

After workspace#308: ``task.needs_input`` writes the comment's ``createdAt``
into the body's ``last_triage_seen_comment`` marker in the same edit as the
state-label flip, so ``re_triage.decide`` sees ``latest <= last_seen`` and
returns ``[]`` — no flap.
"""
from __future__ import annotations

from otto import gh, issue as issue_mod
from otto.commands import push, task
from otto.daemon.rules import re_triage


def test_needs_input_does_not_trigger_re_triage_on_next_tick(monkeypatch):
    """End-to-end: needs_input then a daemon-tick simulation must not flap."""
    # The "before" state: a freshly committed issue body with no marker.
    initial_body = (
        "## Repos affected\n"
        "- [ ] workspace — _PR will go here once opened_\n\n"
        "## Brief\n"
        "Something\n\n"
        "## Acceptance criteria\n\n"
        "## Notes / context\n\n"
        "<!-- wfm-tracking\n"
        "priority: p2\n"
        "source: worker-escalation\n"
        "-->\n"
    )
    bot_comment_created_at = "2026-04-28T14:07:43Z"

    captured = {"new_body": None}

    def fake_view(num, **_kw):
        return {
            "title": "X",
            "body": initial_body,
            "labels": [{"name": "otto:state:needs-triage"}],
            "state": "OPEN",
        }

    def fake_comment(num, **_kw):
        return {
            "html_url": f"https://github.com/x/y/issues/{num}#issuecomment-1",
            "created_at": bot_comment_created_at,
        }

    def fake_edit(num, **kw):
        if "body" in kw and kw["body"] is not None:
            captured["new_body"] = kw["body"]

    monkeypatch.setattr(gh, "issue_view", fake_view)
    monkeypatch.setattr(gh, "issue_comment", fake_comment)
    monkeypatch.setattr(gh, "issue_edit", fake_edit)
    monkeypatch.setattr(push, "push", lambda *a, **kw: None)

    # Step 1: worker calls needs-input.
    task.needs_input(num=299, questions="Have all three secrets rotated?")

    # Sanity: the body that was written back has the marker bumped.
    assert captured["new_body"] is not None
    parsed = issue_mod.parse_body(captured["new_body"])
    assert issue_mod.get_last_triage_seen_comment(parsed) == bot_comment_created_at

    # Step 2: simulate a daemon tick. Build the awaiting-input row that the
    # daemon's _fetch_full_awaiting_input would produce: body is the just-
    # written body, comments contain the bot's self-comment.
    awaiting_input_row = {
        "number": 299,
        "body": captured["new_body"],
        "comments": [{"createdAt": bot_comment_created_at}],
    }

    actions = re_triage.decide(awaiting_input=[awaiting_input_row])

    # The fix: no ReTriageAction emitted. Without the fix this returns
    # ``[ReTriageAction(issue_num=299, new_comment_marker=...)]`` and the
    # daemon flips the issue back through needs-triage.
    assert actions == [], (
        "re_triage flapped on the bot's own self-comment — workspace#308 "
        "regression. last_triage_seen_comment was not bumped by "
        "task.needs_input."
    )


def test_re_triage_still_fires_when_a_real_human_comments_after(monkeypatch):
    """Sanity: the marker bump must not mask later human comments."""
    # Body with the marker already bumped to the bot's self-comment time.
    body = (
        "## Repos affected\n"
        "- [ ] workspace — _PR will go here once opened_\n\n"
        "## Brief\n"
        "thing\n\n"
        "## Acceptance criteria\n\n"
        "## Notes / context\n\n"
        "<!-- wfm-tracking\n"
        "priority: p2\n"
        "last_triage_seen_comment: 2026-04-28T14:07:43Z\n"
        "-->\n"
    )

    awaiting_input_row = {
        "number": 299,
        "body": body,
        "comments": [
            {"createdAt": "2026-04-28T14:07:43Z"},  # bot's self-comment
            {"createdAt": "2026-04-28T15:00:00Z"},  # Alice's reply, later
        ],
    }

    actions = re_triage.decide(awaiting_input=[awaiting_input_row])

    assert len(actions) == 1
    assert actions[0].issue_num == 299
    assert actions[0].new_comment_marker == "2026-04-28T15:00:00Z"
