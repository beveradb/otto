"""Tests for the daemon's archive_deferred backstop rule (issue #211)."""
from __future__ import annotations

import datetime
import json
from pathlib import Path

from otto.daemon.actions import ArchiveAndClearAction
from otto.daemon.rules import archive_deferred


def _ts(seconds_offset: float, *, now: float) -> str:
    return datetime.datetime.fromtimestamp(
        now + seconds_offset, tz=datetime.timezone.utc,
    ).isoformat(timespec="seconds").replace("+00:00", "Z")


def _write_sidecar(
    path: Path, *, issue_num: int = 712, slot: str = "A",
    status: str | None = None,
    next_at: str | None = None,
    attempts: int | None = None,
    extra: dict | None = None,
) -> Path:
    body: dict = {
        "schema_version": "1",
        "issue_num": issue_num,
        "slot": slot,
        "claude_session_uuid": "uuid",
        "dispatch_at": "2026-04-28T10:00:00Z",
    }
    if status is not None:
        body["archive_status"] = status
    if next_at is not None:
        body["archive_next_attempt_at"] = next_at
    if attempts is not None:
        body["archive_attempts_backstop"] = attempts
    if extra:
        body.update(extra)
    path.write_text(json.dumps(body) + "\n")
    return path


def test_no_runtime_dir_no_actions(tmp_path):
    assert archive_deferred.decide(
        runtime_dir=tmp_path / "missing", now=1_000.0,
    ) == []


def test_empty_runtime_dir_no_actions(tmp_path):
    assert archive_deferred.decide(runtime_dir=tmp_path, now=1_000.0) == []


def test_legacy_ok_file_skipped(tmp_path):
    """Sidecar with no archive_status field at all (the inline-OK case)."""
    _write_sidecar(tmp_path / "archive-712-A-2026-04-28T10-00-00Z.metadata.json")
    assert archive_deferred.decide(runtime_dir=tmp_path, now=1_000.0) == []


def test_terminal_ok_skipped(tmp_path):
    _write_sidecar(
        tmp_path / "archive-712-A-2026-04-28T10-00-00Z.metadata.json",
        status="ok",
    )
    assert archive_deferred.decide(runtime_dir=tmp_path, now=1_000.0) == []


def test_terminal_abandoned_skipped(tmp_path):
    _write_sidecar(
        tmp_path / "archive-712-A-2026-04-28T10-00-00Z.metadata.json",
        status="abandoned",
    )
    assert archive_deferred.decide(runtime_dir=tmp_path, now=1_000.0) == []


def test_deferred_with_future_next_attempt_skipped(tmp_path):
    now = 1_000.0
    _write_sidecar(
        tmp_path / "archive-712-A-2026-04-28T10-00-00Z.metadata.json",
        status="deferred",
        next_at=_ts(seconds_offset=+60, now=now),  # 1 minute from now
        attempts=0,
    )
    assert archive_deferred.decide(runtime_dir=tmp_path, now=now) == []


def test_deferred_with_elapsed_next_attempt_proposed(tmp_path):
    now = 1_000.0
    _write_sidecar(
        tmp_path / "archive-712-A-2026-04-28T10-00-00Z.metadata.json",
        issue_num=712, slot="A",
        status="deferred",
        next_at=_ts(seconds_offset=-30, now=now),  # 30s ago
        attempts=0,
    )
    actions = archive_deferred.decide(runtime_dir=tmp_path, now=now)
    assert len(actions) == 1
    assert isinstance(actions[0], ArchiveAndClearAction)
    assert actions[0].issue_num == 712
    assert actions[0].slot == "A"
    assert actions[0].attempt == 1  # 0 done + this one = 1


def test_attempt_index_reflects_history(tmp_path):
    """archive_attempts_backstop=1 → action.attempt=2."""
    now = 1_000.0
    _write_sidecar(
        tmp_path / "archive-712-A-2026-04-28T10-00-00Z.metadata.json",
        status="deferred",
        next_at=_ts(seconds_offset=-1, now=now),
        attempts=1,
    )
    actions = archive_deferred.decide(runtime_dir=tmp_path, now=now)
    assert len(actions) == 1
    assert actions[0].attempt == 2


def test_unparseable_file_skipped(tmp_path):
    bad = tmp_path / "archive-712-A-2026-04-28T10-00-00Z.metadata.json"
    bad.write_text("{not json")
    assert archive_deferred.decide(runtime_dir=tmp_path, now=1_000.0) == []


def test_unparseable_next_attempt_skipped(tmp_path):
    """A bad timestamp shouldn't fire-immediately — defensive parse."""
    _write_sidecar(
        tmp_path / "archive-712-A-2026-04-28T10-00-00Z.metadata.json",
        status="deferred",
        next_at="not-a-timestamp",
        attempts=0,
    )
    assert archive_deferred.decide(runtime_dir=tmp_path, now=1_000.0) == []


def test_multiple_deferred_files_all_proposed(tmp_path):
    now = 1_000.0
    _write_sidecar(
        tmp_path / "archive-1-A-2026-04-28T10-00-00Z.metadata.json",
        issue_num=1, slot="A",
        status="deferred", next_at=_ts(seconds_offset=-10, now=now), attempts=0,
    )
    _write_sidecar(
        tmp_path / "archive-2-B-2026-04-28T10-00-00Z.metadata.json",
        issue_num=2, slot="B",
        status="deferred", next_at=_ts(seconds_offset=-10, now=now), attempts=0,
    )
    actions = archive_deferred.decide(runtime_dir=tmp_path, now=now)
    assert len(actions) == 2
    issues = sorted(a.issue_num for a in actions)
    assert issues == [1, 2]


def test_non_dict_json_skipped(tmp_path):
    """A sidecar containing a JSON list (not dict) shouldn't crash."""
    p = tmp_path / "archive-712-A-2026-04-28T10-00-00Z.metadata.json"
    p.write_text("[1, 2, 3]")
    assert archive_deferred.decide(runtime_dir=tmp_path, now=1_000.0) == []


def test_glob_filters_by_filename_prefix(tmp_path):
    """Only archive-*.metadata.json files are considered."""
    now = 1_000.0
    # An archive sidecar that's deferred — should fire.
    _write_sidecar(
        tmp_path / "archive-1-A-2026-04-28T10-00-00Z.metadata.json",
        status="deferred", next_at=_ts(seconds_offset=-1, now=now), attempts=0,
    )
    # An unrelated file with a similar JSON shape — must be ignored.
    other = tmp_path / "verify-decision-thing.json"
    other.write_text(json.dumps({
        "archive_status": "deferred",
        "archive_next_attempt_at": _ts(seconds_offset=-1, now=now),
        "archive_attempts_backstop": 0,
    }))
    actions = archive_deferred.decide(runtime_dir=tmp_path, now=now)
    assert len(actions) == 1
    assert actions[0].metadata_path.endswith("archive-1-A-2026-04-28T10-00-00Z.metadata.json")
