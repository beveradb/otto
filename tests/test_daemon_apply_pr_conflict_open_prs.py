"""Apply-handler tests for the pr_conflict_open_prs actions (workspace#944).

Covers the three new actions emitted by the open-PR rule:

* ``PrConflictCommentAction`` — posts on the PR, with marker dedup.
* ``PrConflictRedispatchAction`` — files a kickoff comment on the
  parent workspace issue.
* ``PrConflictLogAction`` — pure forensic log entry.
"""
from __future__ import annotations

import pytest

from otto.daemon import apply as apply_mod
from otto.daemon.actions import (
    PrConflictCommentAction,
    PrConflictLogAction,
    PrConflictRedispatchAction,
)


def test_comment_posts_with_marker_when_no_prior_marker(monkeypatch):
    """Fresh PR (no marker) → gh.pr_comment fires; audit log records URL."""
    pr_comment_calls: list[dict] = []

    def fake_pr_comment(num, *, repo, body):
        pr_comment_calls.append({"num": num, "repo": repo, "body": body})
        return {
            "html_url": f"https://github.com/{repo}/pull/{num}#issuecomment-1",
            "created_at": "2026-05-11T07:35:00Z",
        }

    audit_calls: list[dict] = []
    monkeypatch.setattr("otto.daemon.apply.gh.pr_comment", fake_pr_comment)
    monkeypatch.setattr(
        "otto.daemon.apply.gh.pr_comments_list", lambda num, *, repo: [],
    )
    monkeypatch.setattr(
        "otto.daemon.apply.audit_log.append",
        lambda **kw: audit_calls.append(kw),
    )

    action = PrConflictCommentAction(
        repo="acme/bot",
        pr_num=150,
        conflict_state="DIRTY",
        conflicting_files=("src/agent/agent.ts", "src/data/kat-registry.ts"),
        fingerprint="pr-conflict-open:acme/bot#150:DIRTY",
    )
    result = apply_mod.apply_pr_conflict_comment(action)
    assert result["status"] == "ok"
    assert len(pr_comment_calls) == 1
    body = pr_comment_calls[0]["body"]
    # Body content must surface the PR URL, conflict state, file list,
    # rebase recipe, and the marker.
    assert "github.com/acme/bot/pull/150" in body
    assert "DIRTY" in body
    assert "src/agent/agent.ts" in body
    assert "git rebase origin/main" in body
    assert "pr-conflict-open:acme/bot#150:DIRTY" in body
    assert "<!-- wfm-pr-conflict-fingerprint:" in body
    # Audit log carries AC#3 fields.
    assert len(audit_calls) == 1
    entry = audit_calls[0]
    assert entry["cmd"] == "daemon.pr_conflict.comment_posted"
    args = entry["args"]
    assert args["pr_url"] == "https://github.com/acme/bot/pull/150"
    assert args["conflict_state"] == "DIRTY"
    assert args["conflicting_files"] == [
        "src/agent/agent.ts", "src/data/kat-registry.ts",
    ]
    assert args["action_taken"] == "comment"
    assert args["fingerprint"] == action.fingerprint


def test_comment_skips_when_marker_already_present(monkeypatch):
    """Existing fingerprint marker → no second comment posted."""
    pr_comment_calls: list[dict] = []
    audit_calls: list[dict] = []

    def fake_comments_list(num, *, repo):
        return [{
            "body": (
                "⚠️ wfm-daemon: previously posted DIRTY notice.\n"
                "<!-- wfm-pr-conflict-fingerprint:"
                "pr-conflict-open:acme/bot#150:DIRTY -->"
            ),
        }]

    monkeypatch.setattr(
        "otto.daemon.apply.gh.pr_comments_list", fake_comments_list,
    )
    monkeypatch.setattr(
        "otto.daemon.apply.gh.pr_comment",
        lambda *a, **kw: pr_comment_calls.append(kw)
        or pytest.fail("must not post when marker present"),
    )
    monkeypatch.setattr(
        "otto.daemon.apply.audit_log.append",
        lambda **kw: audit_calls.append(kw),
    )

    action = PrConflictCommentAction(
        repo="acme/bot",
        pr_num=150,
        conflict_state="DIRTY",
        conflicting_files=(),
        fingerprint="pr-conflict-open:acme/bot#150:DIRTY",
    )
    result = apply_mod.apply_pr_conflict_comment(action)
    assert result["status"] == "skipped"
    assert pr_comment_calls == []
    assert len(audit_calls) == 1
    assert audit_calls[0]["result"] == "skipped-dedup"


def test_redispatch_posts_kickoff_prefix_on_parent_issue(monkeypatch):
    """Redispatch comment fires on acme/workspace#<parent>."""
    issue_comment_calls: list[dict] = []
    audit_calls: list[dict] = []

    def fake_issue_comment(num, *, repo, body):
        issue_comment_calls.append({"num": num, "repo": repo, "body": body})
        return {
            "html_url": f"https://github.com/{repo}/issues/{num}#issuecomment-2",
            "created_at": "2026-05-11T07:36:00Z",
        }

    monkeypatch.setattr("otto.daemon.apply.gh.issue_comment", fake_issue_comment)
    monkeypatch.setattr(
        "otto.daemon.apply.audit_log.append",
        lambda **kw: audit_calls.append(kw),
    )

    action = PrConflictRedispatchAction(
        parent_issue_num=944,
        repo="acme/bot",
        pr_num=150,
        conflict_state="DIRTY",
        conflicting_files=("src/foo.ts",),
        fingerprint="pr-conflict-open:acme/bot#150:DIRTY",
    )
    result = apply_mod.apply_pr_conflict_redispatch(action)
    assert result["status"] == "ok"
    assert len(issue_comment_calls) == 1
    call = issue_comment_calls[0]
    assert call["num"] == 944
    # The redispatch always goes to the workspace tracking issue.
    assert "workspace" in call["repo"]
    body = call["body"]
    assert body.startswith("## wfm-daemon: PR conflict")
    assert "github.com/acme/bot/pull/150" in body
    assert "src/foo.ts" in body
    assert len(audit_calls) == 1
    entry = audit_calls[0]
    assert entry["cmd"] == "daemon.pr_conflict.redispatch_filed"
    assert entry["args"]["parent_issue_num"] == 944
    assert entry["args"]["action_taken"] == "redispatch"


def test_log_action_writes_only_audit_entry(monkeypatch):
    """``apply_pr_conflict_log`` writes one audit entry, no GH side effects."""
    pr_comment_calls: list = []
    issue_comment_calls: list = []
    audit_calls: list[dict] = []
    monkeypatch.setattr(
        "otto.daemon.apply.gh.pr_comment",
        lambda *a, **kw: pr_comment_calls.append(kw),
    )
    monkeypatch.setattr(
        "otto.daemon.apply.gh.issue_comment",
        lambda *a, **kw: issue_comment_calls.append(kw),
    )
    monkeypatch.setattr(
        "otto.daemon.apply.audit_log.append",
        lambda **kw: audit_calls.append(kw),
    )

    action = PrConflictLogAction(
        repo="acme/bot",
        pr_num=150,
        conflict_state="DIRTY",
        fingerprint="pr-conflict-open:acme/bot#150:DIRTY",
        reason="warmup-tick",
    )
    apply_mod.apply_pr_conflict_log(action)
    assert pr_comment_calls == []
    assert issue_comment_calls == []
    assert len(audit_calls) == 1
    args = audit_calls[0]["args"]
    assert args["reason"] == "warmup-tick"
    assert args["action_taken"] == "observed"


def test_dispatch_table_routes_new_actions():
    assert PrConflictCommentAction in apply_mod._DISPATCH_TABLE
    assert PrConflictRedispatchAction in apply_mod._DISPATCH_TABLE
    assert PrConflictLogAction in apply_mod._DISPATCH_TABLE


def test_marker_check_failure_falls_through(monkeypatch):
    """gh.pr_comments_list raising → marker check returns False → comment fires."""
    def bad_comments_list(num, *, repo):
        raise RuntimeError("rate limit")

    pr_comment_calls: list[dict] = []
    monkeypatch.setattr(
        "otto.daemon.apply.gh.pr_comments_list", bad_comments_list,
    )
    monkeypatch.setattr(
        "otto.daemon.apply.gh.pr_comment",
        lambda num, *, repo, body: pr_comment_calls.append({"num": num}) or {
            "html_url": f"https://github.com/{repo}/pull/{num}#issuecomment-9",
            "created_at": "2026-05-11T07:37:00Z",
        },
    )
    monkeypatch.setattr(
        "otto.daemon.apply.audit_log.append", lambda **kw: None,
    )

    action = PrConflictCommentAction(
        repo="acme/bot",
        pr_num=150,
        conflict_state="DIRTY",
        conflicting_files=(),
        fingerprint="pr-conflict-open:acme/bot#150:DIRTY",
    )
    result = apply_mod.apply_pr_conflict_comment(action)
    # When marker check fails, we proceed and post — accept the small
    # risk of duplicate over the larger risk of silent drop.
    assert result["status"] == "ok"
    assert len(pr_comment_calls) == 1
