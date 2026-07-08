"""Tests for the disable_premature_plan_automerge daemon rule (workspace#1494).

Pure-function rule: the mechanical backstop of the plan-review gate. For an
in-progress, plan-review-required, *unapproved* worker, it strips a pending
auto-merge from the plan PR discovered in the worker's transcript so green CI
can't land the plan before Alice reviews it.
"""
from __future__ import annotations

from pathlib import Path

from otto.daemon.rules import disable_premature_plan_automerge as rule
from otto.daemon.actions import DisablePlanAutoMergeAction

APPROVE_AUTHORS = ("alice", "bob")
CLAUDE_DIR = Path("/tmp/wfm-test-claude")
PR_REF = ("acme/backend", 777)


def _state(slot="A", issue_num=1494, manual=False, uuid="uA"):
    worker = {
        "issue_num": issue_num,
        "issue_title": "t",
        "claude_session_uuid": uuid,
    }
    if manual:
        worker["manual"] = True
    return {"active_workers": {slot: worker, "B": None, "C": None}}


def _labels(state="in-progress", autonomy="plan-review-required", plan_approved=False):
    out = [{"name": f"otto:state:{state}"}]
    if autonomy:
        out.append({"name": f"otto:autonomy:{autonomy}"})
    if plan_approved:
        out.append({"name": "otto:plan-approved"})
    return out


def _issue(
    *, state="in-progress", autonomy="plan-review-required",
    plan_approved=False, comments=None, gh_state="OPEN",
):
    return {
        "state": gh_state,
        "labels": _labels(state, autonomy, plan_approved),
        "comments": comments or [],
    }


def _pr_info(*, gh_state="OPEN", auto_merge=True, comments=None):
    return {
        "state": gh_state,
        "autoMergeEnabled": auto_merge,
        "comments": comments or [],
    }


def _decide(*, issue, pr_info, pr_refs=(PR_REF,), state=None):
    return rule.decide(
        state=state or _state(),
        claude_dir=CLAUDE_DIR,
        approve_authors=APPROVE_AUTHORS,
        issue_fetcher=lambda n: issue,
        pr_info_fetcher=lambda repo, num: pr_info,
        pr_refs_extractor=lambda jsonl_path: list(pr_refs),
    )


# --- the happy path: fires ------------------------------------------------

def test_fires_for_unapproved_plan_review_with_automerge_on():
    actions = _decide(issue=_issue(), pr_info=_pr_info(auto_merge=True))
    assert len(actions) == 1
    a = actions[0]
    assert isinstance(a, DisablePlanAutoMergeAction)
    assert a.slot == "A"
    assert a.issue_num == 1494
    assert a.repo == PR_REF[0]
    assert a.pr_num == PR_REF[1]


# --- negative cases: must NOT fire ----------------------------------------

def test_skips_when_automerge_already_off():
    actions = _decide(issue=_issue(), pr_info=_pr_info(auto_merge=False))
    assert actions == []


def test_skips_non_plan_review_autonomy():
    for level in ("full", "pr-review-required", None):
        actions = _decide(
            issue=_issue(autonomy=level), pr_info=_pr_info(auto_merge=True)
        )
        assert actions == [], level


def test_skips_when_not_in_progress():
    actions = _decide(
        issue=_issue(state="awaiting-input"), pr_info=_pr_info(auto_merge=True)
    )
    assert actions == []


def test_skips_when_issue_closed():
    actions = _decide(
        issue=_issue(gh_state="CLOSED"), pr_info=_pr_info(auto_merge=True)
    )
    assert actions == []


def test_skips_when_plan_approved_label_present():
    actions = _decide(
        issue=_issue(plan_approved=True), pr_info=_pr_info(auto_merge=True)
    )
    assert actions == []


def test_skips_when_approve_comment_on_issue():
    comments = [{"author": {"login": "alice"}, "body": "/approve looks good"}]
    actions = _decide(
        issue=_issue(comments=comments), pr_info=_pr_info(auto_merge=True)
    )
    assert actions == []


def test_skips_when_approve_comment_on_pr():
    pr = _pr_info(
        auto_merge=True,
        comments=[{"author": {"login": "alice"}, "body": "/approve"}],
    )
    actions = _decide(issue=_issue(), pr_info=pr)
    assert actions == []


def test_bot_approve_comment_does_not_count():
    """A bot-authored /approve must NOT count as approval (self-approve guard,
    workspace#1424) — so the rule still fires."""
    comments = [
        {"author": {"login": "otto-bot[bot]"}, "body": "/approve"}
    ]
    actions = _decide(
        issue=_issue(comments=comments), pr_info=_pr_info(auto_merge=True)
    )
    assert len(actions) == 1


def test_non_author_approve_comment_does_not_count():
    comments = [{"author": {"login": "randomdev"}, "body": "/approve"}]
    actions = _decide(
        issue=_issue(comments=comments), pr_info=_pr_info(auto_merge=True)
    )
    assert len(actions) == 1


def test_skips_pr_not_open():
    actions = _decide(
        issue=_issue(), pr_info=_pr_info(gh_state="MERGED", auto_merge=True)
    )
    assert actions == []


def test_skips_manual_worker():
    actions = _decide(
        issue=_issue(), pr_info=_pr_info(auto_merge=True),
        state=_state(manual=True),
    )
    assert actions == []


def test_skips_when_no_pr_discoverable():
    actions = _decide(issue=_issue(), pr_info=_pr_info(), pr_refs=())
    assert actions == []


def test_skips_when_no_session_uuid():
    s = _state()
    s["active_workers"]["A"].pop("claude_session_uuid")
    actions = _decide(issue=_issue(), pr_info=_pr_info(), state=s)
    assert actions == []


# --- fail-safe behaviour ---------------------------------------------------

def test_issue_fetcher_exception_is_swallowed():
    def boom(n):
        raise RuntimeError("gh down")

    actions = rule.decide(
        state=_state(),
        claude_dir=CLAUDE_DIR,
        approve_authors=APPROVE_AUTHORS,
        issue_fetcher=boom,
        pr_info_fetcher=lambda repo, num: _pr_info(),
        pr_refs_extractor=lambda p: [PR_REF],
    )
    assert actions == []


def test_pr_info_exception_is_swallowed_per_pr():
    def boom(repo, num):
        raise RuntimeError("gh down")

    actions = rule.decide(
        state=_state(),
        claude_dir=CLAUDE_DIR,
        approve_authors=APPROVE_AUTHORS,
        issue_fetcher=lambda n: _issue(),
        pr_info_fetcher=boom,
        pr_refs_extractor=lambda p: [PR_REF],
    )
    assert actions == []


def test_pr_info_none_is_skipped():
    actions = rule.decide(
        state=_state(),
        claude_dir=CLAUDE_DIR,
        approve_authors=APPROVE_AUTHORS,
        issue_fetcher=lambda n: _issue(),
        pr_info_fetcher=lambda repo, num: None,
        pr_refs_extractor=lambda p: [PR_REF],
    )
    assert actions == []


def test_multiple_open_automerge_prs_each_get_an_action():
    refs = [("acme/backend", 1), ("acme/frontend", 2)]
    actions = _decide(issue=_issue(), pr_info=_pr_info(auto_merge=True), pr_refs=refs)
    assert len(actions) == 2
    assert {(a.repo, a.pr_num) for a in actions} == set(refs)
