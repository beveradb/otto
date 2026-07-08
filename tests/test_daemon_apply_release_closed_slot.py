"""Tests for apply_release_closed_slot (workspace#1119)."""
from __future__ import annotations

import json

import pytest

from otto import log, state
from otto.daemon import apply as apply_mod
from otto.daemon.actions import ReleaseClosedSlotAction


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Isolate state.json + log.jsonl to tmp_path and stub the backend."""
    monkeypatch.setattr(state, "STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(log, "LOG_PATH", tmp_path / "log.jsonl")
    monkeypatch.setattr(apply_mod, "detect_backend", lambda: None)
    # Seed an empty state with slot A holding closed issue 1060, B/C idle.
    s = state.empty_state()
    state.register_pane(s, "A", iterm_session_uuid="U-A", name="A")
    state.register_pane(s, "B", iterm_session_uuid="U-B", name="B")
    state.register_pane(s, "C", iterm_session_uuid="U-C", name="C")
    state.set_active_worker(s, "A", issue_num=1060, issue_title="t",
                            claude_session_uuid="uA")
    state.save_atomic(s)
    return tmp_path


def _stub_archive(monkeypatch, capture):
    def _fake(**kwargs):
        capture.append(kwargs)
        return {
            "archive_status": "ok",
            "clear_status": "ok",
            "gcs_jsonl_uri": "gs://test/jsonl",
            "gcs_metadata_uri": "gs://test/meta",
            "release_path": kwargs["release_path"],
            "slot": kwargs["slot"],
            "issue_num": 1060,
        }
    monkeypatch.setattr(apply_mod.archive_cmd, "archive_and_clear", _fake)


def test_apply_clears_active_worker(isolated, monkeypatch):
    archive_calls: list[dict] = []
    _stub_archive(monkeypatch, archive_calls)

    result = apply_mod.apply_release_closed_slot(ReleaseClosedSlotAction(
        slot="A",
        closed_issue_num=1060,
        closed_at="2026-05-13T22:16:52Z",
        elapsed_since_close_s=518_400,
    ))

    assert result["status"] == "ok"
    assert result["archive_status"] == "ok"

    # archive_and_clear called with the expected release_path discriminator.
    assert len(archive_calls) == 1
    assert archive_calls[0]["slot"] == "A"
    assert archive_calls[0]["release_path"] == "daemon-closed-slot-auto-release"
    assert archive_calls[0]["by_pane"] == "daemon"

    # active_workers[A] now None on disk.
    s = state.load()
    assert s["active_workers"]["A"] is None


def test_apply_writes_runtime_log_jsonl_entry(isolated, monkeypatch):
    """AC: runtime/log.jsonl records each release with
    {slot, closed_issue_num, closed_at, elapsed_since_close_s}."""
    _stub_archive(monkeypatch, [])

    apply_mod.apply_release_closed_slot(ReleaseClosedSlotAction(
        slot="A",
        closed_issue_num=1060,
        closed_at="2026-05-13T22:16:52Z",
        elapsed_since_close_s=518_400,
    ))

    lines = (isolated / "log.jsonl").read_text().strip().splitlines()
    entries = [json.loads(line) for line in lines]
    release_entries = [
        e for e in entries if e["cmd"] == "daemon.release-closed-slot"
    ]
    assert len(release_entries) == 1
    rel = release_entries[0]
    assert rel["args"] == {
        "slot": "A",
        "closed_issue_num": 1060,
        "closed_at": "2026-05-13T22:16:52Z",
        "elapsed_since_close_s": 518_400,
    }
    assert rel["by_pane"] == "daemon"
    assert rel["result"]["status"] == "ok"
    assert rel["result"]["archive_status"] == "ok"
    assert rel["result"]["gcs_jsonl_uri"] == "gs://test/jsonl"


def test_apply_no_clobber_under_concurrent_dispatch_race(isolated, monkeypatch):
    """Re-check guard: if archive_and_clear is slow and a fresh dispatch
    claims slot A for a DIFFERENT issue between archive_and_clear and the
    final locked_update, we MUST NOT clobber the new worker.

    Simulated via an archive_and_clear stub that mutates state.json mid-call.
    """
    def _stub_with_race(**kw):
        # Simulate a racing dispatch claiming slot A for a different issue.
        s = state.load()
        s["active_workers"]["A"] = {
            "issue_num": 2000,
            "claude_session_uuid": "race-victim",
            "started_at": "2026-05-19T16:00:00Z",
        }
        state.save_atomic(s)
        return {
            "archive_status": "ok",
            "clear_status": "ok",
            "gcs_jsonl_uri": None,
            "release_path": kw["release_path"],
            "slot": kw["slot"],
            "issue_num": 1060,
        }
    monkeypatch.setattr(apply_mod.archive_cmd, "archive_and_clear",
                        _stub_with_race)

    apply_mod.apply_release_closed_slot(ReleaseClosedSlotAction(
        slot="A",
        closed_issue_num=1060,
        closed_at="2026-05-13T22:16:52Z",
        elapsed_since_close_s=10,
    ))

    s = state.load()
    # The new dispatch on #2000 survives — we did NOT clear slot A.
    assert s["active_workers"]["A"] is not None
    assert s["active_workers"]["A"]["issue_num"] == 2000
    assert s["active_workers"]["A"]["claude_session_uuid"] == "race-victim"


def test_apply_dispatch_table_wired(isolated, monkeypatch):
    """Guard against forgetting to register the handler in _DISPATCH_TABLE."""
    _stub_archive(monkeypatch, [])

    action = ReleaseClosedSlotAction(
        slot="A",
        closed_issue_num=1060,
        closed_at="2026-05-13T22:16:52Z",
        elapsed_since_close_s=10,
    )
    result = apply_mod.apply(action)
    assert result["status"] == "ok"
