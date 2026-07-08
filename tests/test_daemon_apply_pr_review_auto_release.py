"""Tests for apply_pr_review_auto_release (workspace#1381).

Mirrors test_daemon_apply_release_idle_in_terminal_state for the archive +
clear concurrency properties, plus the comment + label-flip behaviour unique
to the pr-review auto-release.
"""
from __future__ import annotations

import json

import pytest

from otto import gh, log, state
from otto.daemon import apply as apply_mod
from otto.daemon.actions import PrReviewAutoReleaseAction


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")
    monkeypatch.setattr(apply_mod, "detect_backend", lambda: None)
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="U-A", name="A")
    state.set_active_worker(
        s, "A", issue_num=1381, issue_title="t", claude_session_uuid="uA",
    )
    state.save_atomic(s)
    return tmp_path


def _wire(monkeypatch, events):
    """Stub gh + archive, recording call order into ``events``."""
    monkeypatch.setattr(
        apply_mod.gh, "issue_comment",
        lambda num, *, repo, body: events.append(("comment", num, body)) or {"html_url": "x"},
    )
    monkeypatch.setattr(
        apply_mod.gh, "issue_edit",
        lambda num, *, repo, add_labels=None, remove_labels=None: events.append(
            ("edit", num, tuple(add_labels or ()), tuple(remove_labels or ()))
        ),
    )

    def _fake_archive(**kw):
        events.append(("archive", kw["slot"], kw["release_path"]))
        return {"archive_status": "ok", "clear_status": "ok", "gcs_jsonl_uri": "gs://t/j"}

    monkeypatch.setattr(apply_mod.archive_cmd, "archive_and_clear", _fake_archive)


def _action():
    return PrReviewAutoReleaseAction(
        slot="A", issue_num=1381, autonomy="pr-review-required",
        pr_ref="workspace#55", timeout_seconds=3600, elapsed_seconds=7200,
    )


def test_comment_label_flip_then_archive_in_order(isolated, monkeypatch):
    events: list = []
    _wire(monkeypatch, events)

    result = apply_mod.apply_pr_review_auto_release(_action())

    assert result["status"] == "ok"
    # Order: comment, label flip, then archive (so detect_stale_in_progress
    # sees awaiting-input, not in-progress with no live slot).
    kinds = [e[0] for e in events]
    assert kinds == ["comment", "edit", "archive"]


def test_comment_backtick_quotes_approve(isolated, monkeypatch):
    """The /approve token must be backtick-quoted so redispatch_on_approve's
    code-span stripping ignores it (no self-trigger loop)."""
    events: list = []
    _wire(monkeypatch, events)
    apply_mod.apply_pr_review_auto_release(_action())
    body = next(e[2] for e in events if e[0] == "comment")
    assert "`/approve`" in body
    # Bare (unquoted) /approve at start-of-line would self-trigger; ensure the
    # only occurrences are backtick-wrapped.
    from otto.daemon.rules.redispatch_on_approve import _strip_quoted_markdown, _APPROVE_RE
    assert not _APPROVE_RE.search(_strip_quoted_markdown(body))


def test_label_flip_in_progress_to_awaiting_input(isolated, monkeypatch):
    events: list = []
    _wire(monkeypatch, events)
    apply_mod.apply_pr_review_auto_release(_action())
    edit = next(e for e in events if e[0] == "edit")
    _, _, add, remove = edit
    assert add == ("otto:state:awaiting-input",)
    assert remove == ("otto:state:in-progress",)


def test_archive_release_path_and_slot_cleared(isolated, monkeypatch):
    events: list = []
    _wire(monkeypatch, events)
    apply_mod.apply_pr_review_auto_release(_action())
    archive = next(e for e in events if e[0] == "archive")
    assert archive[2] == "daemon-pr-review-auto-release"
    s = state.load()
    assert s["active_workers"]["A"] is None


def test_audit_log_entry(isolated, monkeypatch):
    events: list = []
    _wire(monkeypatch, events)
    apply_mod.apply_pr_review_auto_release(_action())
    entries = [
        json.loads(l) for l in (isolated / "log.jsonl").read_text().strip().splitlines()
    ]
    rel = [e for e in entries if e["cmd"] == "daemon.pr-review-auto-release"]
    assert len(rel) == 1
    assert rel[0]["args"]["slot"] == "A"
    assert rel[0]["args"]["issue_num"] == 1381
    assert rel[0]["args"]["pr_ref"] == "workspace#55"
    assert rel[0]["result"]["status"] == "ok"


def test_no_clobber_under_concurrent_race(isolated, monkeypatch):
    """If a racing dispatch claims slot A for a different issue between
    archive and the final locked_update, we must not clobber it."""
    monkeypatch.setattr(apply_mod.gh, "issue_comment", lambda *a, **k: {"html_url": "x"})
    monkeypatch.setattr(apply_mod.gh, "issue_edit", lambda *a, **k: None)

    def _race(**kw):
        s = state.load()
        s["active_workers"]["A"] = {"issue_num": 9999, "started_at": "2026-05-27T00:00:00Z"}
        state.save_atomic(s)
        return {"archive_status": "ok", "clear_status": "ok", "gcs_jsonl_uri": None}

    monkeypatch.setattr(apply_mod.archive_cmd, "archive_and_clear", _race)
    apply_mod.apply_pr_review_auto_release(_action())
    s = state.load()
    assert s["active_workers"]["A"]["issue_num"] == 9999  # untouched
