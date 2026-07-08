"""Tests for ``otto task gate`` and ``otto task ungate`` (workspace#290 + workspace#317).

The CLI is the canonical write path for the gating marker — it sets
``gating: #N`` in the wfm-tracking namespace, posts a structured comment
the human reader can scan visually, and (for ``gate``) flips the issue
to ``otto:state:gated`` from any acceptable starting state.

Workspace#317 split ``gated`` out of ``awaiting-input``: the latter is now
reserved for issues genuinely blocked on Alice's decision; the former is
for issues blocked on a dependency closing.
"""
from __future__ import annotations

import pytest

from otto import issue as issue_mod
from otto.commands import task


@pytest.fixture
def stub_gh(monkeypatch):
    """In-memory issue store with view/edit/comment recorders.

    Each test seeds ``state[num]`` with a body + labels and exercises
    the task command. ``edit`` mutates the in-place state so a second
    ``view`` reflects the new label/body shape — important because
    ``gate`` does view → edit → comment in one call sequence.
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
        # Workspace#317: ``gate()`` now reads ``created_at`` to bump
        # last_triage_seen_comment, so the stub MUST return the same shape
        # gh.issue_comment does (mirrors the production wrapper).
        return {
            "html_url": f"https://github.com/x/y/issues/{num}#issuecomment-stub",
            "created_at": "2026-04-28T20:00:00Z",
        }

    monkeypatch.setattr(gh, "issue_view", fake_view)
    monkeypatch.setattr(gh, "issue_edit", fake_edit)
    monkeypatch.setattr(gh, "issue_comment", fake_comment)

    return state, edits, comments_posted


def _seed(state, num, *, labels, body=""):
    if not body:
        body = (
            "## Repos affected\n- [ ] workspace — _PR will go here once opened_\n\n"
            "## Brief\nbrief\n\n## Acceptance criteria\n- A1\n\n"
            "## Notes / context\nnote\n\n"
            "<!-- wfm-tracking\npriority: p2\nsource: user\n-->\n"
        )
    state[num] = {"labels": [{"name": l} for l in labels], "body": body, "state": "OPEN"}


class TestGate:
    def test_sets_marker_in_body(self, stub_gh):
        state, edits, _ = stub_gh
        _seed(state, 201, labels=["otto:state:gated"])
        task.gate(num=201, on=196)
        # The first edit should contain the new body with `gating: #196`.
        body_edits = [e for e in edits if e["body"] is not None]
        assert body_edits, "gate must rewrite the body to insert the marker"
        assert "gating: #196" in body_edits[0]["body"]

    def test_posts_structured_comment(self, stub_gh):
        state, _, comments = stub_gh
        _seed(state, 201, labels=["otto:state:gated"])
        task.gate(num=201, on=196)
        assert len(comments) == 1
        assert comments[0]["num"] == 201
        # The comment should reference both the gated issue and the
        # gating dependency, and should be recognisable as a manager
        # gating decision (so a human reader scanning the GitHub thread
        # sees it without needing to know the body marker exists).
        body = comments[0]["body"]
        assert "#196" in body
        assert "gating" in body.lower()

    def test_transitions_to_gated_from_backlog(self, stub_gh):
        """The cascade scenario: an issue was wrongly committed to backlog.
        Manager runs ``otto task gate`` to undo + protect from re-firing.
        Workspace#317: target state is now ``gated`` (was ``awaiting-input``)."""
        state, edits, _ = stub_gh
        _seed(state, 201, labels=["otto:state:backlog", "otto:autonomy:full"])
        task.gate(num=201, on=196)
        added = sum((e["add_labels"] for e in edits), [])
        removed = sum((e["remove_labels"] for e in edits), [])
        assert "otto:state:gated" in added
        assert "otto:state:backlog" in removed

    def test_transitions_to_gated_from_awaiting_input(self, stub_gh):
        """Workspace#317 migration path: re-gating an issue that was previously
        labeled ``awaiting-input`` (under the old single-label scheme) should
        flip it to ``gated`` and remove the stale ``awaiting-input`` label.
        This is how the 10 issues gated on #196 (#197-#205, #213) get migrated
        post-merge, either via a one-shot loop or by the manager re-running
        ``otto task gate`` on each."""
        state, edits, _ = stub_gh
        _seed(state, 201, labels=["otto:state:awaiting-input"])
        task.gate(num=201, on=196)
        added = sum((e["add_labels"] for e in edits), [])
        removed = sum((e["remove_labels"] for e in edits), [])
        assert "otto:state:gated" in added
        assert "otto:state:awaiting-input" in removed

    def test_no_state_change_when_already_gated(self, stub_gh):
        """Idempotency: gating an already-gated issue should be body+comment
        only — no spurious label churn."""
        state, edits, _ = stub_gh
        _seed(state, 201, labels=["otto:state:gated"])
        task.gate(num=201, on=196)
        added = sum((e["add_labels"] for e in edits), [])
        removed = sum((e["remove_labels"] for e in edits), [])
        assert not any(l.startswith("otto:state:") for l in added)
        assert not any(l.startswith("otto:state:") for l in removed)

    def test_idempotent_on_already_gated(self, stub_gh):
        """Re-gating an issue with the same gating_num must not crash and
        must leave the marker in canonical ``#N`` form."""
        state, _, _ = stub_gh
        body_with_gating = (
            "## Repos affected\n- [ ] workspace — _PR will go here once opened_\n\n"
            "## Brief\nb\n\n## Acceptance criteria\n- A1\n\n## Notes / context\nn\n\n"
            "<!-- wfm-tracking\npriority: p2\nsource: user\ngating: #196\n-->\n"
        )
        _seed(state, 201, labels=["otto:state:gated"], body=body_with_gating)
        task.gate(num=201, on=196)
        parsed = issue_mod.parse_body(state[201]["body"])
        assert issue_mod.get_gating(parsed) == 196

    def test_bumps_last_triage_seen_comment(self, stub_gh):
        """Workspace#317 (defense-in-depth from review feedback): gate() posts
        a manager comment, then writes the body. The marker bump prevents the
        daemon's re_triage rule from flapping on the bot's own gating comment
        if any future code path moves a gated issue back into awaiting-input.

        Mirrors the same invariant ``needs_input`` and ``triage_blocked`` enforce."""
        state, _, _ = stub_gh
        _seed(state, 201, labels=["otto:state:backlog"])
        task.gate(num=201, on=196)
        parsed = issue_mod.parse_body(state[201]["body"])
        # The stub's fake_comment returns created_at=2026-04-28T20:00:00Z;
        # the body should have that exact string in its tracking marker.
        assert issue_mod.get_last_triage_seen_comment(parsed) == "2026-04-28T20:00:00Z"


class TestUngate:
    def test_clears_marker_in_body(self, stub_gh):
        state, edits, _ = stub_gh
        body = (
            "## Repos affected\n- [ ] workspace — _PR will go here once opened_\n\n"
            "## Brief\nb\n\n## Acceptance criteria\n- A1\n\n## Notes / context\nn\n\n"
            "<!-- wfm-tracking\npriority: p2\nsource: user\ngating: #196\n-->\n"
        )
        _seed(state, 201, labels=["otto:state:awaiting-input"], body=body)
        task.ungate(num=201)
        body_edits = [e for e in edits if e["body"] is not None]
        assert body_edits
        assert "gating:" not in body_edits[0]["body"]

    def test_posts_confirmation_comment(self, stub_gh):
        state, _, comments = stub_gh
        body = (
            "## Repos affected\n- [ ] workspace — _PR will go here once opened_\n\n"
            "## Brief\nb\n\n## Acceptance criteria\n- A1\n\n## Notes / context\nn\n\n"
            "<!-- wfm-tracking\npriority: p2\nsource: user\ngating: #196\n-->\n"
        )
        _seed(state, 201, labels=["otto:state:awaiting-input"], body=body)
        task.ungate(num=201)
        assert len(comments) == 1
        assert "ungat" in comments[0]["body"].lower() or "no longer gat" in comments[0]["body"].lower()

    def test_no_op_when_not_gated(self, stub_gh, capsys):
        """Ungating an unmarked issue prints a message and exits clean —
        no edit, no comment, no exception."""
        state, edits, comments = stub_gh
        _seed(state, 201, labels=["otto:state:awaiting-input"])
        task.ungate(num=201)
        assert edits == []
        assert comments == []

    def test_does_not_change_state_label(self, stub_gh):
        """``ungate`` deliberately leaves the state label alone — the
        manager controls when (or whether) to flip back to needs-triage.
        Workspace#317: starting state is ``gated`` (was ``awaiting-input``);
        post-ungate the label stays ``gated`` until the manager flips it."""
        state, edits, _ = stub_gh
        body = (
            "## Repos affected\n- [ ] workspace — _PR will go here once opened_\n\n"
            "## Brief\nb\n\n## Acceptance criteria\n- A1\n\n## Notes / context\nn\n\n"
            "<!-- wfm-tracking\npriority: p2\nsource: user\ngating: #196\n-->\n"
        )
        _seed(state, 201, labels=["otto:state:gated"], body=body)
        task.ungate(num=201)
        added = sum((e["add_labels"] for e in edits), [])
        removed = sum((e["remove_labels"] for e in edits), [])
        # No state-label edits should have been queued at all.
        assert not any(l.startswith("otto:state:") for l in added)
        assert not any(l.startswith("otto:state:") for l in removed)
