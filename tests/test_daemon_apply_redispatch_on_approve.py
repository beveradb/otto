"""Tests for ``apply_redispatch_on_approve`` (workspace#1229)."""
from __future__ import annotations

import pytest


@pytest.fixture
def stubbed_gh(monkeypatch):
    """Stub gh + provide an in-memory issue state mutation surface.

    Mirrors the ``test_daemon_apply_re_triage.py`` fixture pattern so
    issue_edit calls accumulate in a captured list and the in-memory
    body / labels reflect the edits, in case the handler does a
    follow-up view.
    """
    from otto import gh

    state = {
        "labels": [
            {"name": "otto:state:awaiting-input"},
            {"name": "otto:autonomy:plan-review-required"},
        ],
        "body": (
            "## Repos affected\n"
            "- [ ] workspace — _PR will go here once opened_\n"
            "\n## Brief\nWaiting on Alice\n"
            "\n<!-- wfm-tracking\n"
            "last_approve_seen_comment: \n"
            "last_triage_seen_comment: \n"
            "-->\n"
        ),
    }
    captured: list[dict] = []

    def fake_view(num, **kw):
        return {
            "number": num,
            "title": "test",
            "body": state["body"],
            "labels": list(state["labels"]),
            "comments": [],
        }

    def fake_edit(num, **kw):
        captured.append({"num": num, **kw})
        if kw.get("body") is not None:
            state["body"] = kw["body"]
        existing = {l["name"] for l in state["labels"]}
        for label in kw.get("remove_labels") or []:
            existing.discard(label)
        for label in kw.get("add_labels") or []:
            existing.add(label)
        state["labels"] = [{"name": n} for n in existing]

    monkeypatch.setattr(gh, "issue_view", fake_view)
    monkeypatch.setattr(gh, "issue_edit", fake_edit)
    return state, captured


def test_label_flip_and_marker_advance(stubbed_gh):
    from otto.daemon import apply as apply_mod
    from otto.daemon.actions import RedispatchOnApproveAction

    state, captured = stubbed_gh
    action = RedispatchOnApproveAction(
        issue_num=1229,
        new_comment_marker="2026-05-21T10:00:00Z",
        source="issue",
        approver="alice",
    )
    result = apply_mod.apply_redispatch_on_approve(action)
    assert result["status"] == "ok"

    # exactly one issue edit
    assert len(captured) == 1
    edit = captured[0]
    assert "otto:state:awaiting-input" in edit["remove_labels"]
    assert "otto:state:backlog" in edit["add_labels"]

    # both markers advanced — so re_triage skips the same comment too
    assert "last_approve_seen_comment: 2026-05-21T10:00:00Z" in state["body"]
    assert "last_triage_seen_comment: 2026-05-21T10:00:00Z" in state["body"]

    # label flip persisted
    label_names = {l["name"] for l in state["labels"]}
    assert "otto:state:backlog" in label_names
    assert "otto:state:awaiting-input" not in label_names
    # autonomy label PRESERVED — the redispatched worker re-runs the
    # same review-required kickoff because the issue is still under
    # review-required gating.
    assert "otto:autonomy:plan-review-required" in label_names


def test_idempotent_when_marker_already_past_action(stubbed_gh):
    """Stale action surviving across daemon restart must not double-flip."""
    from otto.daemon import apply as apply_mod
    from otto.daemon.actions import RedispatchOnApproveAction

    state, captured = stubbed_gh
    state["body"] = (
        "## Brief\nb\n\n"
        "<!-- wfm-tracking\n"
        "last_approve_seen_comment: 2026-05-21T11:00:00Z\n"
        "-->\n"
    )
    action = RedispatchOnApproveAction(
        issue_num=1229,
        new_comment_marker="2026-05-21T10:00:00Z",  # OLDER than stored marker
        source="issue",
        approver="alice",
    )
    result = apply_mod.apply_redispatch_on_approve(action)
    assert result == {"status": "skipped", "reason": "already-advanced"}
    assert captured == []  # no GH edit


# ---------------------------------------------------------------------------
# otto:plan-approved label consumption (workspace#1500). A label has no
# timestamp, so idempotency comes from the apply layer removing the label on
# redispatch rather than advancing the comment marker.
# ---------------------------------------------------------------------------


@pytest.fixture
def stubbed_gh_with_label(monkeypatch):
    """Like ``stubbed_gh`` but the issue also carries otto:plan-approved."""
    from otto import gh

    state = {
        "labels": [
            {"name": "otto:state:awaiting-input"},
            {"name": "otto:autonomy:plan-review-required"},
            {"name": "otto:plan-approved"},
        ],
        "body": (
            "## Repos affected\n"
            "- [ ] workspace — _PR will go here once opened_\n"
            "\n## Brief\nWaiting on Alice\n"
            "\n<!-- wfm-tracking\n"
            "last_approve_seen_comment: \n"
            "last_triage_seen_comment: \n"
            "-->\n"
        ),
    }
    captured: list[dict] = []

    def fake_view(num, **kw):
        return {
            "number": num,
            "title": "test",
            "body": state["body"],
            "labels": list(state["labels"]),
            "comments": [],
        }

    def fake_edit(num, **kw):
        captured.append({"num": num, **kw})
        if kw.get("body") is not None:
            state["body"] = kw["body"]
        existing = {l["name"] for l in state["labels"]}
        for label in kw.get("remove_labels") or []:
            existing.discard(label)
        for label in kw.get("add_labels") or []:
            existing.add(label)
        state["labels"] = [{"name": n} for n in existing]

    monkeypatch.setattr(gh, "issue_view", fake_view)
    monkeypatch.setattr(gh, "issue_edit", fake_edit)
    return state, captured


def test_label_source_flips_and_consumes_label(stubbed_gh_with_label):
    from otto.daemon import apply as apply_mod
    from otto.daemon.actions import RedispatchOnApproveAction

    state, captured = stubbed_gh_with_label
    action = RedispatchOnApproveAction(
        issue_num=1500,
        new_comment_marker="",  # label-driven: no comment timestamp
        source="label",
        approver="(label:otto:plan-approved)",
    )
    result = apply_mod.apply_redispatch_on_approve(action)
    assert result["status"] == "ok"

    assert len(captured) == 1
    edit = captured[0]
    assert "otto:state:awaiting-input" in edit["remove_labels"]
    assert "otto:plan-approved" in edit["remove_labels"]  # consumed
    assert "otto:state:backlog" in edit["add_labels"]

    label_names = {l["name"] for l in state["labels"]}
    assert "otto:state:backlog" in label_names
    assert "otto:state:awaiting-input" not in label_names
    assert "otto:plan-approved" not in label_names  # consumed → no re-fire
    # autonomy label preserved
    assert "otto:autonomy:plan-review-required" in label_names
    # No fabricated timestamp marker for the label path.
    assert "last_approve_seen_comment: \n" in state["body"]


def test_label_source_skips_when_label_already_consumed(stubbed_gh):
    """Idempotency for the label path: once the label is gone (a prior tick
    consumed it), re-applying the stale action is a no-op. Uses the
    label-less fixture to simulate the post-consumption state."""
    from otto.daemon import apply as apply_mod
    from otto.daemon.actions import RedispatchOnApproveAction

    state, captured = stubbed_gh  # no otto:plan-approved label present
    action = RedispatchOnApproveAction(
        issue_num=1500,
        new_comment_marker="",
        source="label",
        approver="(label:otto:plan-approved)",
    )
    result = apply_mod.apply_redispatch_on_approve(action)
    assert result == {"status": "skipped", "reason": "label-already-consumed"}
    assert captured == []  # no GH edit → does not re-fire after consumption


def test_comment_source_with_label_present_consumes_both(stubbed_gh_with_label):
    """comment + label both present: the comment marker advances AND the
    lingering label is stripped in the same edit, so it can't re-fire as a
    label-sourced redispatch on a later tick."""
    from otto.daemon import apply as apply_mod
    from otto.daemon.actions import RedispatchOnApproveAction

    state, captured = stubbed_gh_with_label
    action = RedispatchOnApproveAction(
        issue_num=1500,
        new_comment_marker="2026-06-14T10:00:00Z",
        source="issue",
        approver="alice",
    )
    result = apply_mod.apply_redispatch_on_approve(action)
    assert result["status"] == "ok"

    assert len(captured) == 1
    edit = captured[0]
    assert "otto:state:awaiting-input" in edit["remove_labels"]
    assert "otto:plan-approved" in edit["remove_labels"]  # consumed alongside
    assert "otto:state:backlog" in edit["add_labels"]

    # comment markers DID advance (comment path)
    assert "last_approve_seen_comment: 2026-06-14T10:00:00Z" in state["body"]
    assert "last_triage_seen_comment: 2026-06-14T10:00:00Z" in state["body"]

    label_names = {l["name"] for l in state["labels"]}
    assert "otto:plan-approved" not in label_names
