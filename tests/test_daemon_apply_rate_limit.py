"""Tests for apply_rate_limit_pause and apply_rate_limit_resume (workspace#615)."""
from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from otto import state as state_mod
from otto.daemon import apply as apply_mod
from otto.daemon.actions import RateLimitPauseAction, RateLimitResumeAction


@pytest.fixture
def registered_state(tmp_path, monkeypatch):
    """state.json with slot B registered (no active worker)."""
    state_path = tmp_path / "state.json"
    monkeypatch.setattr("otto.config.STATE_PATH", state_path)
    monkeypatch.setattr("otto.state.STATE_PATH", state_path)
    s = state_mod.empty_state()
    state_mod.register_pane(
        s, "manager", iterm_session_uuid="U-M", name="wfm-manager",
    )
    for slot, uuid in (("A", "U-A"), ("B", "U-B"), ("C", "U-C")):
        state_mod.register_pane(
            s, slot, iterm_session_uuid=uuid, name=f"wfm-worker-{slot}",
        )
    state_mod.save_atomic(s)
    return s


@pytest.fixture
def patch_log(tmp_path, monkeypatch):
    log_path = tmp_path / "log.jsonl"
    monkeypatch.setattr("otto.config.LOG_PATH", log_path)
    monkeypatch.setattr("otto.log.LOG_PATH", log_path)
    return log_path


def _action(slot="B", issue_num=615, *, detected_at_ts=1714447934.0):
    return RateLimitPauseAction(
        slot=slot,
        issue_num=issue_num,
        detected_at_ts=detected_at_ts,
        reset_at_ts=detected_at_ts + 60 * 60,
        reset_minutes=60,
        signal_source="pane",
        summary="Last action: [Edit detect_rate_limit.py]",
    )


def test_apply_pause_adds_label_writes_comment_persists_state(
    registered_state, patch_log, monkeypatch,
):
    label_calls = []
    comment_calls = []
    monkeypatch.setattr(
        "otto.daemon.apply.gh.issue_edit",
        lambda num, *, repo, **kwargs: label_calls.append({"num": num, **kwargs}) or {},
    )
    monkeypatch.setattr(
        "otto.daemon.apply.gh.issue_comment",
        lambda num, *, repo, body: comment_calls.append({"num": num, "body": body}),
    )

    result = apply_mod.apply_rate_limit_pause(_action())

    assert result["status"] == "ok"
    assert result.get("label_err") is None
    assert result.get("comment_err") is None

    assert len(label_calls) == 1
    assert label_calls[0]["num"] == 615
    assert label_calls[0]["add_labels"] == ["otto:rate-limit-pause"]

    assert len(comment_calls) == 1
    assert comment_calls[0]["num"] == 615
    body = comment_calls[0]["body"]
    assert "Rate-limit pause" in body
    assert "Slot **B**" in body
    assert "OTTO_RATE_LIMIT_RESET_MINUTES" in body
    assert "Last action: [Edit detect_rate_limit.py]" in body

    s = state_mod.load()
    pane_b = s["panes"]["B"]
    assert pane_b["rate_limit_paused_at"].endswith("Z")
    assert pane_b["rate_limit_paused_issue"] == 615

    log_lines = [json.loads(line) for line in patch_log.read_text().splitlines() if line.strip()]
    assert any(e["cmd"] == "daemon.rate-limit-pause" for e in log_lines)


def test_apply_pause_label_failure_still_persists_state_and_comment(
    registered_state, patch_log, monkeypatch,
):
    """A flaky gh CLI run shouldn't wedge the rule — we still persist
    state + write the comment + record the failure in audit log."""
    monkeypatch.setattr(
        "otto.daemon.apply.gh.issue_edit",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("gh down")),
    )
    monkeypatch.setattr(
        "otto.daemon.apply.gh.issue_comment",
        lambda num, *, repo, body: None,
    )

    result = apply_mod.apply_rate_limit_pause(_action())

    assert result["status"] == "ok"
    assert "gh down" in (result["label_err"] or "")
    assert state_mod.load()["panes"]["B"]["rate_limit_paused_at"]


def test_apply_resume_removes_label_clears_state(
    registered_state, patch_log, monkeypatch,
):
    # Seed: slot B already paused.
    state_mod.locked_update(lambda s: s["panes"]["B"].update({
        "rate_limit_paused_at": "2026-04-30T14:00:00Z",
        "rate_limit_paused_issue": 615,
    }))
    label_calls = []
    monkeypatch.setattr(
        "otto.daemon.apply.gh.issue_edit",
        lambda num, *, repo, **kwargs: label_calls.append({"num": num, **kwargs}) or {},
    )

    action = RateLimitResumeAction(slot="B", issue_num=615, paused_for_s=3600)
    result = apply_mod.apply_rate_limit_resume(action)

    assert result["status"] == "ok"
    assert label_calls == [
        {"num": 615, "remove_labels": ["otto:rate-limit-pause"]},
    ]
    pane_b = state_mod.load()["panes"]["B"]
    assert "rate_limit_paused_at" not in pane_b
    assert "rate_limit_paused_issue" not in pane_b


def test_apply_resume_with_zero_issue_num_skips_label_call(
    registered_state, patch_log, monkeypatch,
):
    """If we somehow lost the issue number (corrupt state recovery), we
    still clear the local state without a gh call (no-op label removal
    against issue 0 would 404)."""
    label_calls = []
    monkeypatch.setattr(
        "otto.daemon.apply.gh.issue_edit",
        lambda num, *, repo, **kwargs: label_calls.append(num),
    )
    state_mod.locked_update(lambda s: s["panes"]["B"].update({
        "rate_limit_paused_at": "garbage",
    }))
    action = RateLimitResumeAction(slot="B", issue_num=0, paused_for_s=0)
    result = apply_mod.apply_rate_limit_resume(action)
    assert result["status"] == "ok"
    assert label_calls == []
    assert "rate_limit_paused_at" not in state_mod.load()["panes"]["B"]


def test_apply_dispatch_table_routes_rate_limit_actions():
    """Defensive: the central apply() dispatcher resolves both new types."""
    assert RateLimitPauseAction in apply_mod._DISPATCH_TABLE
    assert RateLimitResumeAction in apply_mod._DISPATCH_TABLE
    assert apply_mod._DISPATCH_TABLE[RateLimitPauseAction] is apply_mod.apply_rate_limit_pause
    assert apply_mod._DISPATCH_TABLE[RateLimitResumeAction] is apply_mod.apply_rate_limit_resume
