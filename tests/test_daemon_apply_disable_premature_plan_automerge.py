"""Tests for apply_disable_premature_plan_automerge (workspace#1494).

The apply layer runs ``gh pr merge --disable-auto`` for the plan PR and records
an audit-log entry. It must tolerate an already-merged/closed PR (or one whose
auto-merge was already off) — those make the gh call raise, which the handler
records as ``skipped`` rather than crashing the tick.
"""
from __future__ import annotations

import pytest

from otto.daemon import apply as apply_mod
from otto.daemon.actions import DisablePlanAutoMergeAction


def _action():
    return DisablePlanAutoMergeAction(
        slot="A",
        issue_num=1494,
        repo="acme/backend",
        pr_num=777,
    )


@pytest.fixture
def captured(monkeypatch):
    calls = {"disable": [], "audit": []}
    monkeypatch.setattr(
        apply_mod.gh, "pr_disable_auto_merge",
        lambda num, *, repo: calls["disable"].append((repo, num)),
    )
    monkeypatch.setattr(
        apply_mod.audit_log, "append",
        lambda *, cmd, args, result, by_pane: calls["audit"].append(
            (cmd, args, result, by_pane)
        ),
    )
    return calls


def test_disables_auto_merge_and_audits(captured):
    res = apply_mod.apply_disable_premature_plan_automerge(_action())
    assert res["status"] == "ok"
    assert captured["disable"] == [("acme/backend", 777)]
    assert len(captured["audit"]) == 1
    cmd, args, result, by_pane = captured["audit"][0]
    assert cmd == "daemon.disable-premature-plan-automerge"
    assert args["pr_num"] == 777
    assert args["repo"] == "acme/backend"
    assert result["status"] == "ok"
    assert by_pane == "daemon"


def test_already_merged_pr_is_skipped_not_raised(monkeypatch, captured):
    def boom(num, *, repo):
        raise apply_mod.gh.GhError("Pull request is already merged")

    monkeypatch.setattr(apply_mod.gh, "pr_disable_auto_merge", boom)
    res = apply_mod.apply_disable_premature_plan_automerge(_action())
    assert res["status"] == "skipped"
    assert "already merged" in (res["detail"] or "")
    # Still audits the skip.
    assert captured["audit"][0][2]["status"] == "skipped"


def test_dispatch_table_routes_action():
    assert (
        apply_mod._DISPATCH_TABLE[DisablePlanAutoMergeAction]
        is apply_mod.apply_disable_premature_plan_automerge
    )
