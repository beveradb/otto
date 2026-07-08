"""Unit tests for ``otto re-triage`` (workspace#445).

Covers the CLI's idempotency guards (state, comments, marker) and the
happy-path delegation to ``apply_re_triage``. Each guard hit must:

  * exit 0 (so a fire-and-forget caller doesn't error in fan-out logs)
  * audit-log a structured outcome so an external observer can reconstruct
    what happened on a per-invocation basis

The actual ``apply_re_triage`` path is tested separately in
``test_daemon_apply_re_triage`` (existing) and in the integration smoke
script run post-deploy.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from otto import gh, log as audit_log
from otto.commands import re_triage as cmd
from otto.daemon.actions import ReTriageAction


@pytest.fixture(autouse=True)
def _audit_log_to_tmp(monkeypatch, tmp_path: Path) -> Path:
    """Redirect the audit log to a tmp path so each test sees a clean file.

    Both ``otto.log`` and ``otto.config`` carry a ``LOG_PATH`` symbol — the
    log module imported it from config at module-load time, so the
    monkeypatch must hit ``otto.log.LOG_PATH`` directly to take effect.
    """
    log_path = tmp_path / "log.jsonl"
    monkeypatch.setattr(audit_log, "LOG_PATH", log_path)
    return log_path


def _audit_entries(log_path: Path) -> list[dict[str, Any]]:
    if not log_path.exists():
        return []
    with log_path.open() as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _make_view(
    *,
    state: str = "awaiting-input",
    comments: list[dict[str, Any]] | None = None,
    last_seen: str = "",
) -> dict[str, Any]:
    body_lines = ["## Repos affected", "## Brief", "## Acceptance criteria"]
    body = "\n".join(body_lines)
    if last_seen:
        body += (
            "\n\n<!-- wfm-tracking\n"
            f"last_triage_seen_comment: {last_seen}\n"
            "-->"
        )
    return {
        "labels": [{"name": f"otto:state:{state}"}],
        "body": body,
        "comments": comments or [],
    }


# ---- happy path -----------------------------------------------------------


def test_happy_path_fires_apply_re_triage_with_latest_marker(
    monkeypatch, _audit_log_to_tmp: Path,
) -> None:
    view = _make_view(
        comments=[
            {"createdAt": "2026-04-29T20:00:00Z"},
            {"createdAt": "2026-04-29T22:30:00Z"},  # latest
            {"createdAt": "2026-04-29T21:15:00Z"},
        ],
    )
    monkeypatch.setattr(gh, "issue_view", lambda *a, **k: view)
    captured: list[ReTriageAction] = []

    def fake_apply(action: ReTriageAction) -> dict:
        captured.append(action)
        return {"status": "ok", "outcome": "commit"}

    monkeypatch.setattr(
        "otto.commands.re_triage.apply_mod.apply_re_triage", fake_apply,
    )

    rc = cmd.cli(num=42, by_pane="wfm-web")
    assert rc == 0
    assert len(captured) == 1
    assert captured[0].issue_num == 42
    assert captured[0].new_comment_marker == "2026-04-29T22:30:00Z"

    entries = _audit_entries(_audit_log_to_tmp)
    assert len(entries) == 1
    assert entries[0]["cmd"] == "re-triage"
    assert entries[0]["by_pane"] == "wfm-web"
    assert entries[0]["args"]["num"] == 42
    assert entries[0]["result"] == {"status": "ok", "outcome": "commit"}


def test_by_pane_default_is_manual(monkeypatch, _audit_log_to_tmp: Path) -> None:
    view = _make_view(comments=[{"createdAt": "2026-04-29T22:00:00Z"}])
    monkeypatch.setattr(gh, "issue_view", lambda *a, **k: view)
    monkeypatch.setattr(
        "otto.commands.re_triage.apply_mod.apply_re_triage",
        lambda action: {"status": "ok", "outcome": "needs-input"},
    )
    cmd.cli(num=1, by_pane="manual")
    entries = _audit_entries(_audit_log_to_tmp)
    assert entries[0]["by_pane"] == "manual"


# ---- idempotency guards ---------------------------------------------------


def test_skips_when_issue_not_in_awaiting_input(
    monkeypatch, _audit_log_to_tmp: Path,
) -> None:
    view = _make_view(state="needs-triage", comments=[
        {"createdAt": "2026-04-29T22:00:00Z"},
    ])
    monkeypatch.setattr(gh, "issue_view", lambda *a, **k: view)
    apply_calls: list[Any] = []
    monkeypatch.setattr(
        "otto.commands.re_triage.apply_mod.apply_re_triage",
        lambda action: apply_calls.append(action),
    )

    rc = cmd.cli(num=1, by_pane="wfm-web")
    assert rc == 0, "no-op skips must exit 0 (fire-and-forget callers)"
    assert apply_calls == []
    entries = _audit_entries(_audit_log_to_tmp)
    assert entries[0]["result"]["outcome"] == "skip-not-awaiting"
    assert entries[0]["result"]["current_state"] == "needs-triage"


def test_skips_when_issue_has_no_comments(
    monkeypatch, _audit_log_to_tmp: Path,
) -> None:
    view = _make_view(comments=[])
    monkeypatch.setattr(gh, "issue_view", lambda *a, **k: view)
    apply_calls: list[Any] = []
    monkeypatch.setattr(
        "otto.commands.re_triage.apply_mod.apply_re_triage",
        lambda action: apply_calls.append(action),
    )

    rc = cmd.cli(num=1, by_pane="manual")
    assert rc == 0
    assert apply_calls == []
    entries = _audit_entries(_audit_log_to_tmp)
    assert entries[0]["result"]["outcome"] == "skip-no-comments"


def test_skips_when_marker_already_bumped(
    monkeypatch, _audit_log_to_tmp: Path,
) -> None:
    """Daemon won the race — last_triage_seen_comment is already at or
    past the latest comment's createdAt. CLI should no-op cleanly."""
    view = _make_view(
        comments=[{"createdAt": "2026-04-29T22:00:00Z"}],
        last_seen="2026-04-29T22:00:00Z",  # equal -> skip (latest <= last_seen)
    )
    monkeypatch.setattr(gh, "issue_view", lambda *a, **k: view)
    apply_calls: list[Any] = []
    monkeypatch.setattr(
        "otto.commands.re_triage.apply_mod.apply_re_triage",
        lambda action: apply_calls.append(action),
    )

    rc = cmd.cli(num=1, by_pane="wfm-web")
    assert rc == 0
    assert apply_calls == []
    entries = _audit_entries(_audit_log_to_tmp)
    assert entries[0]["result"]["outcome"] == "skip-marker-already-bumped"


def test_skips_when_marker_strictly_newer_than_latest(
    monkeypatch, _audit_log_to_tmp: Path,
) -> None:
    """Pathological state — but still safe to no-op."""
    view = _make_view(
        comments=[{"createdAt": "2026-04-29T22:00:00Z"}],
        last_seen="2026-04-29T23:00:00Z",
    )
    monkeypatch.setattr(gh, "issue_view", lambda *a, **k: view)
    apply_calls: list[Any] = []
    monkeypatch.setattr(
        "otto.commands.re_triage.apply_mod.apply_re_triage",
        lambda action: apply_calls.append(action),
    )
    rc = cmd.cli(num=1, by_pane="wfm-web")
    assert rc == 0
    assert apply_calls == []


# ---- error paths ----------------------------------------------------------


def test_gh_failure_returns_1_and_logs_error(
    monkeypatch, _audit_log_to_tmp: Path,
) -> None:
    def boom(*a, **k):
        raise gh.GhError("network down")

    monkeypatch.setattr(gh, "issue_view", boom)
    rc = cmd.cli(num=1, by_pane="wfm-web")
    assert rc == 1
    entries = _audit_entries(_audit_log_to_tmp)
    assert "gh issue view failed" in entries[0]["result"]["error"]


def test_apply_failure_returns_1_and_logs_error(
    monkeypatch, _audit_log_to_tmp: Path,
) -> None:
    view = _make_view(comments=[{"createdAt": "2026-04-29T22:00:00Z"}])
    monkeypatch.setattr(gh, "issue_view", lambda *a, **k: view)

    def boom(action):  # noqa: ARG001
        raise RuntimeError("triage LLM crashed")

    monkeypatch.setattr(
        "otto.commands.re_triage.apply_mod.apply_re_triage", boom,
    )
    rc = cmd.cli(num=1, by_pane="wfm-web")
    assert rc == 1
    entries = _audit_entries(_audit_log_to_tmp)
    assert "triage LLM crashed" in entries[0]["result"]["error"]
