"""Tests for ``apply_recover_stale_in_progress`` (workspace#1473).

The rule emits ``RecoverStaleInProgressAction``; the apply layer relabels the
orphaned issue ``in-progress`` → ``backlog`` after re-checking every guard.
Verify it:

  - relabels in-progress → backlog and posts a marked recovery comment;
  - writes one ``daemon.recover-stale-in-progress`` audit-log entry;
  - **never calls ``push_cmd.push``** (the human-input-only guarantee);
  - bails as a no-op when a TOCTOU race moved the issue out of scope: now
    CLOSED, no longer in-progress, a live worker slot appeared, an OPEN PR
    appeared, or the recovery marker is already present;
  - is routed by the dispatch table.

Mirrors the ``stubbed_apply`` capture pattern from
``test_daemon_apply_close_on_dev_merge.py`` — no real GH I/O.
"""
from __future__ import annotations

import pytest

from otto.daemon.actions import RecoverStaleInProgressAction
from otto.daemon.apply import RECOVER_STALE_IN_PROGRESS_MARKER


@pytest.fixture
def stubbed_apply(monkeypatch):
    """Stub gh.* + state_mod.load + audit_log + push_cmd and capture calls.

    ``state`` (the GH issue view) and ``worker_state`` (state.json) are mutable
    so tests can simulate TOCTOU races. ``pr_states`` maps (repo, num) → state.
    """
    from otto import gh
    from otto import log as audit_log
    from otto import state as state_mod
    from otto.commands import push as push_cmd
    from otto.daemon import apply as apply_mod

    issue = {
        "state": "OPEN",
        "labels": [{"name": "otto:state:in-progress"}],
        "body": "",
        "comments": [],
    }
    worker_state = {"active_workers": {"A": None, "B": None, "C": None}}
    pr_states: dict = {}
    captured = {"edits": [], "comments": [], "audit": [], "pushes": []}

    def fake_view(num, *, repo, fields=None):
        return {
            "number": num,
            "title": "Orphaned task",
            "state": issue["state"],
            "labels": list(issue["labels"]),
            "body": issue["body"],
            "comments": list(issue["comments"]),
        }

    def fake_edit(num, **kw):
        captured["edits"].append({"num": num, **kw})
        existing = {lab["name"] for lab in issue["labels"]}
        for label in kw.get("remove_labels") or []:
            existing.discard(label)
        for label in kw.get("add_labels") or []:
            existing.add(label)
        issue["labels"] = [{"name": n} for n in existing]

    def fake_comment(num, *, repo, body):
        captured["comments"].append({"num": num, "repo": repo, "body": body})
        issue["comments"].append({"body": body})
        return {"html_url": f"https://github.com/x/y/issues/{num}#c", "created_at": "t"}

    def fake_pr_view(pr_num, *, repo, fields=None):
        repo_short = repo.split("/", 1)[-1]
        return {"state": pr_states.get((repo_short, pr_num), "MERGED")}

    def fake_load():
        return worker_state

    def fake_audit(*, cmd, args, result, by_pane):
        captured["audit"].append({"cmd": cmd, "args": args, "result": result, "by_pane": by_pane})

    def fake_push(*args, **kw):
        captured["pushes"].append({"args": args, "kw": kw})

    monkeypatch.setattr(gh, "issue_view", fake_view)
    monkeypatch.setattr(gh, "issue_edit", fake_edit)
    monkeypatch.setattr(gh, "issue_comment", fake_comment)
    monkeypatch.setattr(gh, "pr_view", fake_pr_view)
    monkeypatch.setattr(state_mod, "load", fake_load)
    monkeypatch.setattr(audit_log, "append", fake_audit)
    # push_cmd is imported into apply as ``push_cmd`` — patch the symbol there.
    monkeypatch.setattr(push_cmd, "push", fake_push)

    return {
        "apply": apply_mod,
        "issue": issue,
        "worker_state": worker_state,
        "pr_states": pr_states,
        **captured,
    }


def _action(issue_num=1471, title="Orphaned task", stale=700, refs=()):
    return RecoverStaleInProgressAction(
        issue_num=issue_num, issue_title=title, stale_seconds=stale,
        dropped_pr_refs=refs,
    )


def test_happy_path_relabels_and_comments(stubbed_apply):
    result = stubbed_apply["apply"].apply_recover_stale_in_progress(_action())

    assert result["status"] == "recovered"
    assert result["issue"] == 1471

    # Relabel in-progress → backlog.
    label_edits = [e for e in stubbed_apply["edits"] if e.get("add_labels")]
    assert len(label_edits) == 1
    flip = label_edits[0]
    assert "otto:state:backlog" in flip["add_labels"]
    assert "otto:state:in-progress" in (flip["remove_labels"] or [])

    # Recovery comment carries the dedup marker.
    assert len(stubbed_apply["comments"]) == 1
    assert RECOVER_STALE_IN_PROGRESS_MARKER in stubbed_apply["comments"][0]["body"]

    # One audit-log entry, by daemon.
    entry = [a for a in stubbed_apply["audit"] if a["cmd"] == "daemon.recover-stale-in-progress"]
    assert len(entry) == 1
    assert entry[0]["args"]["issue"] == 1471
    assert entry[0]["by_pane"] == "daemon"

    # The human-input-only guarantee: NO push.
    assert stubbed_apply["pushes"] == []


def test_dropped_pr_refs_named_in_comment(stubbed_apply):
    stubbed_apply["apply"].apply_recover_stale_in_progress(
        _action(refs=("backend#50",))
    )
    body = stubbed_apply["comments"][0]["body"]
    assert "backend#50" in body


def test_skip_when_closed(stubbed_apply):
    stubbed_apply["issue"]["state"] = "CLOSED"
    result = stubbed_apply["apply"].apply_recover_stale_in_progress(_action())
    assert result["status"] == "skipped"
    assert result["reason"] == "already-closed"
    assert stubbed_apply["edits"] == []
    assert stubbed_apply["pushes"] == []


def test_skip_when_no_longer_in_progress(stubbed_apply):
    stubbed_apply["issue"]["labels"] = [{"name": "otto:state:backlog"}]
    result = stubbed_apply["apply"].apply_recover_stale_in_progress(_action())
    assert result["status"] == "skipped"
    assert "state=" in result["reason"]
    assert stubbed_apply["edits"] == []


def test_skip_when_live_worker_appeared(stubbed_apply):
    """TOCTOU: a slot picked the issue up between rule and apply → no reset."""
    stubbed_apply["worker_state"]["active_workers"]["A"] = {"issue_num": 1471}
    result = stubbed_apply["apply"].apply_recover_stale_in_progress(_action())
    assert result["status"] == "skipped"
    assert result["reason"] == "live-worker"
    assert stubbed_apply["edits"] == []
    assert stubbed_apply["pushes"] == []


def test_skip_when_open_pr_appeared(stubbed_apply):
    """TOCTOU: an OPEN PR surfaced (in a comment) since the rule ran → no reset."""
    url = "https://github.com/acme/backend/pull/77"
    stubbed_apply["issue"]["comments"] = [{"body": url}]
    stubbed_apply["pr_states"][("backend", 77)] = "OPEN"
    result = stubbed_apply["apply"].apply_recover_stale_in_progress(_action())
    assert result["status"] == "skipped"
    assert result["reason"] == "open-pr"
    assert stubbed_apply["edits"] == []


def test_skip_when_already_recovered(stubbed_apply):
    """The dedup marker from a prior recovery (another VM) → skip."""
    stubbed_apply["issue"]["comments"] = [
        {"body": f"earlier recovery {RECOVER_STALE_IN_PROGRESS_MARKER}"}
    ]
    result = stubbed_apply["apply"].apply_recover_stale_in_progress(_action())
    assert result["status"] == "skipped"
    assert result["reason"] == "already-recovered"
    assert stubbed_apply["edits"] == []


def test_routed_by_dispatch_table(stubbed_apply):
    """The generic apply() dispatch routes the action to our handler."""
    result = stubbed_apply["apply"].apply(_action())
    assert result["status"] == "recovered"
