"""Apply-handler tests for ``SuppressedRateLimitDispatchAction`` (workspace#849).

The handler's only side effect is one entry to ``runtime/log.jsonl`` via
``otto.log.append`` — no GH labels, no state mutation, no push fan-out.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from otto.daemon import actions, apply as apply_mod


@pytest.fixture(autouse=True)
def _isolate_runtime(tmp_path, monkeypatch):
    """Point LOG_PATH at a temp file so the test doesn't touch the real audit log."""
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    log_path = runtime / "log.jsonl"
    # The audit-log module reads ``otto.config.LOG_PATH`` at write time, but
    # the variable is bound into the module namespace at import — patch BOTH
    # the source and any consumers that captured a reference.
    from otto import log as audit_log_mod
    monkeypatch.setattr("otto.config.LOG_PATH", log_path)
    monkeypatch.setattr(audit_log_mod, "LOG_PATH", log_path)
    yield log_path


def _read_log(path):
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def test_apply_writes_audit_log_entry(_isolate_runtime):
    log_path = _isolate_runtime
    reset = datetime(2026, 5, 5, 22, 0, tzinfo=timezone.utc)
    action = actions.SuppressedRateLimitDispatchAction(
        all_models_pct=92.0,
        threshold_pct=85.0,
        reset_at=reset,
        would_have_dispatched_issue_num=841,
        would_have_used_slot="A",
    )
    result = apply_mod.apply(action)
    assert result["status"] == "ok"

    entries = _read_log(log_path)
    assert len(entries) == 1
    e = entries[0]
    assert e["cmd"] == "daemon.dispatch.suppressed-rate-limit"
    assert e["by_pane"] == "daemon"
    assert e["args"]["all_models_pct"] == 92.0
    assert e["args"]["threshold_pct"] == 85.0
    assert e["args"]["reset_at"] == "2026-05-05T22:00:00+00:00"
    assert e["args"]["would_have_dispatched_issue_num"] == 841
    assert e["args"]["would_have_used_slot"] == "A"


def test_apply_handles_missing_reset_at(_isolate_runtime):
    """``reset_at`` is None when claude.ai response had no resets_at — the
    handler must still log cleanly."""
    log_path = _isolate_runtime
    action = actions.SuppressedRateLimitDispatchAction(
        all_models_pct=88.0,
        threshold_pct=85.0,
        reset_at=None,
        would_have_dispatched_issue_num=100,
        would_have_used_slot="B",
    )
    apply_mod.apply(action)
    entries = _read_log(log_path)
    assert len(entries) == 1
    assert entries[0]["args"]["reset_at"] is None


def test_apply_no_gh_or_push_side_effects(_isolate_runtime, monkeypatch):
    """Handler must NOT call GitHub or Pushbullet — pure forensic log entry.

    We monkeypatch both gh.issue_edit and push_cmd.push to raise; if the
    handler accidentally invokes them this test will fail loudly."""
    from otto import gh
    from otto.commands import push as push_cmd

    def _boom(*a, **kw):
        raise AssertionError("apply handler must not call gh / push side effects")

    monkeypatch.setattr(gh, "issue_edit", _boom)
    monkeypatch.setattr(gh, "issue_comment", _boom)
    monkeypatch.setattr(push_cmd, "push", _boom)

    action = actions.SuppressedRateLimitDispatchAction(
        all_models_pct=92.0,
        threshold_pct=85.0,
        reset_at=None,
        would_have_dispatched_issue_num=1,
        would_have_used_slot="A",
    )
    # Should not raise — handler doesn't touch gh or push.
    apply_mod.apply(action)
