"""Apply-layer tests for Plan D PR-7 saturation handoff (workspace#722).

Mirrors the patterns in ``test_daemon_apply_rate_limit.py``:
monkeypatch the ``gh`` shims and capture call args to verify the apply
layer issues exactly the GH API calls the rule expects.
"""
from __future__ import annotations

import json

import pytest

from otto.daemon import apply as apply_mod
from otto.daemon.actions import (
    ParkSaturationAction,
    RelabelAnyToPeerAction,
)


@pytest.fixture
def patch_log(tmp_path, monkeypatch):
    log_path = tmp_path / "log.jsonl"
    monkeypatch.setattr("otto.config.LOG_PATH", log_path)
    monkeypatch.setattr("otto.log.LOG_PATH", log_path)
    return log_path


@pytest.fixture
def gh_capture(monkeypatch):
    """Capture every gh.issue_edit + gh.issue_comment call."""
    edits = []
    comments = []
    monkeypatch.setattr(
        "otto.daemon.apply.gh.issue_edit",
        lambda num, *, repo, **kwargs: edits.append({"num": num, "repo": repo, **kwargs}) or None,
    )
    monkeypatch.setattr(
        "otto.daemon.apply.gh.issue_comment",
        lambda num, *, repo, body: comments.append({"num": num, "repo": repo, "body": body}) or {"html_url": "", "created_at": ""},
    )
    return {"edits": edits, "comments": comments}


# ---------------------------------------------------------------------------
# RelabelAnyToPeerAction
# ---------------------------------------------------------------------------


def test_apply_relabel_any_to_peer_atomic_gh_call(gh_capture, patch_log):
    result = apply_mod.apply_relabel_any_to_peer(
        RelabelAnyToPeerAction(issue_num=722, next_peer="bob"),
    )
    assert result == {"status": "ok", "next_peer": "bob"}
    assert len(gh_capture["edits"]) == 1
    edit = gh_capture["edits"][0]
    assert edit["num"] == 722
    assert edit["add_labels"] == [
        "otto:assignee:bob",
        "otto:any-rebalance:tried-bob",
    ]
    assert edit["remove_labels"] == ["otto:assignee:any"]
    # No comment posted on handoff — clean queue switch only.
    assert gh_capture["comments"] == []


def test_apply_relabel_any_to_peer_logs_audit_entry(gh_capture, patch_log):
    apply_mod.apply_relabel_any_to_peer(
        RelabelAnyToPeerAction(issue_num=722, next_peer="bob"),
    )
    log_lines = patch_log.read_text().strip().splitlines()
    matches = [
        json.loads(line) for line in log_lines
        if json.loads(line).get("cmd") == "daemon.relabel-any-to-peer"
    ]
    assert len(matches) == 1
    entry = matches[0]
    assert entry["args"] == {"issue": 722, "next_peer": "bob"}
    assert entry["result"] == {"status": "ok"}


# ---------------------------------------------------------------------------
# ParkSaturationAction
# ---------------------------------------------------------------------------


def test_apply_park_saturation_label_edit(gh_capture, patch_log):
    result = apply_mod.apply_park_saturation(
        ParkSaturationAction(issue_num=722, peers_tried=("bob",)),
    )
    assert result["status"] == "ok"
    assert result["comment_err"] is None
    assert len(gh_capture["edits"]) == 1
    edit = gh_capture["edits"][0]
    assert edit["num"] == 722
    assert edit["add_labels"] == ["otto:state:stuck-on-saturation"]
    # Both possible dispatch states removed defensively.
    assert "otto:state:backlog" in edit["remove_labels"]
    assert "otto:state:needs-triage" in edit["remove_labels"]


def test_apply_park_saturation_comment_names_peers(gh_capture, patch_log):
    apply_mod.apply_park_saturation(
        ParkSaturationAction(issue_num=722, peers_tried=("bob", "eve")),
    )
    assert len(gh_capture["comments"]) == 1
    body = gh_capture["comments"][0]["body"]
    assert "Saturation: all peers tried" in body
    assert "`bob`" in body
    assert "`eve`" in body
    assert "otto:state:stuck-on-saturation" in body
    # Operator-recovery hints surface so the comment is actionable.
    assert "otto release" in body
    assert "wfm-alice" not in body  # don't leak engineer-specific URLs in copy
    assert "wfm.example.com" in body


def test_apply_park_saturation_audit_log_entry(gh_capture, patch_log):
    apply_mod.apply_park_saturation(
        ParkSaturationAction(issue_num=722, peers_tried=("bob", "eve")),
    )
    log_lines = patch_log.read_text().strip().splitlines()
    matches = [
        json.loads(line) for line in log_lines
        if json.loads(line).get("cmd") == "daemon.park-saturation"
    ]
    assert len(matches) == 1
    entry = matches[0]
    assert entry["args"] == {
        "issue": 722,
        "peers_tried": ["bob", "eve"],
    }
    assert entry["result"]["status"] == "ok"
    assert entry["result"]["comment_err"] is None


def test_apply_park_saturation_comment_failure_logged_not_raised(
    gh_capture, patch_log, monkeypatch,
):
    """If gh.issue_comment fails, the apply still succeeds (label edit
    landed) and the audit log captures the comment_err. Daemon tick
    continues."""
    def boom(num, *, repo, body):
        raise RuntimeError("boom: gh API down")
    monkeypatch.setattr("otto.daemon.apply.gh.issue_comment", boom)

    result = apply_mod.apply_park_saturation(
        ParkSaturationAction(issue_num=722, peers_tried=("bob",)),
    )
    assert result["status"] == "ok"
    assert "boom" in (result["comment_err"] or "")
    log_lines = patch_log.read_text().strip().splitlines()
    matches = [
        json.loads(line) for line in log_lines
        if json.loads(line).get("cmd") == "daemon.park-saturation"
    ]
    assert len(matches) == 1
    assert "boom" in (matches[0]["result"]["comment_err"] or "")


def test_apply_park_saturation_empty_peers_tried_renders_safe_comment(
    gh_capture, patch_log,
):
    """Defensive: ParkSaturationAction with empty peers_tried still posts
    a sensible comment (won't be reached via the rule under normal
    conditions, but the apply layer must handle the shape)."""
    apply_mod.apply_park_saturation(
        ParkSaturationAction(issue_num=722, peers_tried=()),
    )
    body = gh_capture["comments"][0]["body"]
    assert "Saturation" in body
    # Don't render a stray empty bold-asterisk pair.
    assert "****" not in body


# ---------------------------------------------------------------------------
# Apply dispatch table — registration smoke test
# ---------------------------------------------------------------------------


def test_dispatch_table_routes_new_actions():
    assert (
        apply_mod._DISPATCH_TABLE[RelabelAnyToPeerAction]
        is apply_mod.apply_relabel_any_to_peer
    )
    assert (
        apply_mod._DISPATCH_TABLE[ParkSaturationAction]
        is apply_mod.apply_park_saturation
    )


def test_apply_routes_relabel_any_to_peer(gh_capture, patch_log):
    """``apply.apply()`` dispatches on Action type — confirm both new
    actions are routed correctly through the public entry point."""
    result = apply_mod.apply(
        RelabelAnyToPeerAction(issue_num=722, next_peer="bob"),
    )
    assert result == {"status": "ok", "next_peer": "bob"}


def test_apply_routes_park_saturation(gh_capture, patch_log):
    result = apply_mod.apply(
        ParkSaturationAction(issue_num=722, peers_tried=("bob",)),
    )
    assert result["status"] == "ok"
