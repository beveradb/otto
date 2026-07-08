"""Tests for ``otto task icebox`` (workspace#955-credit-system follow-up).

The icebox state is for issues filed for tracking that should not
dispatch until a fuzzy human-judgment thaw condition is met. The CLI is
the canonical write path: it posts a structured comment with the thaw
condition, flips the issue's state label to ``otto:state:icebox``, and
logs the transition.

The dispatch queue is built by positive label match on
``backlog``/``needs-triage`` in ``daemon/tick.py``, so the label flip is
the entire mechanism — no daemon rule changes.
"""
from __future__ import annotations

import pytest

from otto.commands import task


@pytest.fixture
def stub_gh(monkeypatch):
    """In-memory issue store mirroring ``test_task_gate.py``.

    ``edit`` mutates ``state[num]`` in place so a second ``view``
    reflects the new label shape — important for idempotency tests
    where ``icebox`` is run twice on the same issue.
    """
    from otto import gh

    state: dict[int, dict] = {}
    edits: list[dict] = []
    comments_posted: list[dict] = []

    def fake_view(num, *, repo, fields=("body", "title", "labels", "state", "comments")):
        if num not in state:
            from otto.gh import GhError
            raise GhError(f"test stub: no issue #{num} configured")
        s = state[num]
        return {
            "number": num,
            "body": s.get("body", ""),
            "title": s.get("title", "T"),
            "labels": list(s.get("labels", [])),
            "state": s.get("state", "OPEN"),
        }

    def fake_edit(num, *, repo, body=None, title=None, add_labels=None, remove_labels=None):
        edits.append({
            "num": num,
            "body": body,
            "add_labels": list(add_labels or []),
            "remove_labels": list(remove_labels or []),
        })
        s = state.setdefault(num, {})
        if body is not None:
            s["body"] = body
        existing = {l["name"] for l in s.get("labels", [])}
        for lbl in remove_labels or []:
            existing.discard(lbl)
        for lbl in add_labels or []:
            existing.add(lbl)
        s["labels"] = [{"name": n} for n in sorted(existing)]

    def fake_comment(num, *, repo, body):
        comments_posted.append({"num": num, "body": body})
        return {
            "html_url": f"https://github.com/x/y/issues/{num}#issuecomment-stub",
            "created_at": "2026-05-11T13:00:00Z",
        }

    monkeypatch.setattr(gh, "issue_view", fake_view)
    monkeypatch.setattr(gh, "issue_edit", fake_edit)
    monkeypatch.setattr(gh, "issue_comment", fake_comment)

    return state, edits, comments_posted


def _seed(state, num, *, labels, body="", gh_state="OPEN"):
    if not body:
        body = (
            "## Brief\nplaceholder\n\n"
            "<!-- wfm-tracking\npriority: p3\nsource: user\n-->\n"
        )
    state[num] = {
        "labels": [{"name": l} for l in labels],
        "body": body,
        "state": gh_state,
    }


class TestIcebox:
    def test_flips_from_triage_blocked(self, stub_gh):
        """The canonical path — triage worker parked the issue with
        triage-blocked because no icebox primitive existed; manager
        applies icebox to release."""
        state, edits, _ = stub_gh
        _seed(state, 964, labels=["otto:state:triage-blocked"])
        task.icebox(num=964, thaw_condition="paid abuse signal materializes")

        label_edits = [e for e in edits if e["add_labels"] or e["remove_labels"]]
        assert len(label_edits) == 1
        assert "otto:state:icebox" in label_edits[0]["add_labels"]
        assert "otto:state:triage-blocked" in label_edits[0]["remove_labels"]

    def test_flips_from_needs_triage(self, stub_gh):
        state, edits, _ = stub_gh
        _seed(state, 965, labels=["otto:state:needs-triage"])
        task.icebox(num=965, thaw_condition="when ready")

        label_edits = [e for e in edits if e["add_labels"] or e["remove_labels"]]
        assert "otto:state:needs-triage" in label_edits[0]["remove_labels"]
        assert "otto:state:icebox" in label_edits[0]["add_labels"]

    def test_flips_from_backlog(self, stub_gh):
        """Edge case: a backlog issue gets deferred mid-flight."""
        state, edits, _ = stub_gh
        _seed(state, 966, labels=["otto:state:backlog"])
        task.icebox(num=966, thaw_condition="downstream signal")

        label_edits = [e for e in edits if e["add_labels"] or e["remove_labels"]]
        assert "otto:state:backlog" in label_edits[0]["remove_labels"]

    def test_posts_structured_comment_with_thaw_condition(self, stub_gh):
        state, _, comments = stub_gh
        _seed(state, 964, labels=["otto:state:triage-blocked"])
        task.icebox(num=964, thaw_condition="paid abuse signal materializes")

        assert len(comments) == 1
        body = comments[0]["body"]
        assert "paid abuse signal materializes" in body
        assert "Thaw condition" in body
        assert "icebox" in body.lower()
        # The comment must teach the next reader how to unfreeze without
        # them needing to read the codebase. Re-engagement is a manual
        # `gh issue edit` swap; the comment hands them the exact command.
        assert "otto:state:backlog" in body
        assert "--remove-label otto:state:icebox" in body

    def test_idempotent_rewrites_thaw_condition(self, stub_gh):
        """Re-iceboxing an already-iceboxed issue posts a fresh comment
        with the new thaw condition but does NOT churn the label."""
        state, edits, comments = stub_gh
        _seed(state, 964, labels=["otto:state:icebox"])
        task.icebox(num=964, thaw_condition="updated thaw condition")

        # Comment posted with the new condition.
        assert len(comments) == 1
        assert "updated thaw condition" in comments[0]["body"]
        # No label edit — already in target state.
        label_edits = [e for e in edits if e["add_labels"] or e["remove_labels"]]
        assert label_edits == []

    def test_refuses_in_progress(self, stub_gh):
        """An in-progress issue has a worker actively on it. Iceboxing
        would orphan the worker; manager should release/abort first."""
        state, _, _ = stub_gh
        _seed(state, 100, labels=["otto:state:in-progress"])
        with pytest.raises(task.TaskError) as exc:
            task.icebox(num=100, thaw_condition="x")
        assert "in-progress" in str(exc.value)

    def test_refuses_done(self, stub_gh):
        state, _, _ = stub_gh
        _seed(state, 100, labels=["otto:state:done"])
        with pytest.raises(task.TaskError):
            task.icebox(num=100, thaw_condition="x")

    def test_refuses_closed_issue(self, stub_gh):
        """A closed GH issue is structurally outside the lifecycle."""
        state, _, _ = stub_gh
        _seed(state, 100, labels=["otto:state:needs-triage"], gh_state="CLOSED")
        with pytest.raises(task.TaskError) as exc:
            task.icebox(num=100, thaw_condition="x")
        assert "closed" in str(exc.value).lower()

    def test_refuses_empty_thaw_condition(self, stub_gh):
        """The thaw condition is the WHOLE point — defending the user from
        a future reader who has no clue why this is iceboxed."""
        state, _, _ = stub_gh
        _seed(state, 964, labels=["otto:state:needs-triage"])
        with pytest.raises(task.TaskError):
            task.icebox(num=964, thaw_condition="")
        with pytest.raises(task.TaskError):
            task.icebox(num=964, thaw_condition="   ")
