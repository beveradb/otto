"""Unit tests for the canonical approval predicate (workspace#1502).

These pin the behavior the ``guard-plan-pr-merge`` hook and
``redispatch_on_approve`` both depend on. The regex / stripping / bot-author
semantics are also covered by the redispatch suite; here we focus on the new
``is_plan_approved`` disjunction (label OR issue comment OR PR comment) and the
shared primitives directly.
"""
from __future__ import annotations

import pytest

from otto import approval

AUTHORS = frozenset({"alice", "bob"})


def _comment(login: str, body: str) -> dict:
    return {"author": {"login": login}, "body": body}


# --- is_approve_comment -----------------------------------------------------

@pytest.mark.parametrize(
    "login,body,expected",
    [
        ("alice", "/approve", True),
        ("alice", "  /approve looks good", True),
        ("alice", "/APPROVE", True),
        ("bob", "/approve", True),
        # First-token anchor (workspace#1278): prose mention must not count.
        ("alice", "blocked after /approve earlier", False),
        ("alice", "## Worker re-dispatched after /approve", False),
        # Code-span / fence stripping (workspace#1251): a quoted token is a ref.
        ("alice", "run `/approve` to release", False),
        ("alice", "```\n/approve\n```", False),
        ("alice", "<!-- /approve -->", False),
        # Author allowlist.
        ("randouser", "/approve", False),
        # Bot guard (workspace#1424).
        ("otto-bot[bot]", "/approve", False),
        ("some-app[bot]", "/approve", False),
        # /approver must not match (\b guard).
        ("alice", "/approver", False),
        # Empty / missing body.
        ("alice", "", False),
    ],
)
def test_is_approve_comment(login, body, expected):
    assert approval.is_approve_comment(_comment(login, body), AUTHORS) is expected


def test_is_approve_comment_missing_author_key():
    # Defensive: comment with no author dict must not raise.
    assert approval.is_approve_comment({"body": "/approve"}, AUTHORS) is False


# --- is_plan_approved -------------------------------------------------------

def test_plan_approved_by_label():
    labels = [{"name": "otto:state:in-progress"}, {"name": approval.PLAN_APPROVED_LABEL}]
    assert approval.is_plan_approved(
        labels=labels, issue_comments=[], pr_comments=[], authors=AUTHORS
    ) is True


def test_plan_approved_by_issue_comment():
    assert approval.is_plan_approved(
        labels=[{"name": "otto:state:in-progress"}],
        issue_comments=[_comment("randouser", "hi"), _comment("alice", "/approve")],
        pr_comments=[],
        authors=AUTHORS,
    ) is True


def test_plan_approved_by_pr_comment():
    assert approval.is_plan_approved(
        labels=[],
        issue_comments=[],
        pr_comments=[_comment("bob", "/approve ship it")],
        authors=AUTHORS,
    ) is True


def test_plan_approved_pr_comments_none_is_safe():
    assert approval.is_plan_approved(
        labels=[], issue_comments=[], pr_comments=None, authors=AUTHORS
    ) is False


def test_not_approved_when_no_signal():
    assert approval.is_plan_approved(
        labels=[{"name": "otto:state:in-progress"}],
        issue_comments=[_comment("alice", "looking now, not yet")],
        pr_comments=[_comment("randouser", "/approve")],  # unauthorized author
        authors=AUTHORS,
    ) is False


def test_not_approved_bot_label_lookalike():
    # A different label that merely contains the word must not count.
    assert approval.is_plan_approved(
        labels=[{"name": "otto:plan-approved-pending"}],
        issue_comments=[],
        pr_comments=[],
        authors=AUTHORS,
    ) is False
