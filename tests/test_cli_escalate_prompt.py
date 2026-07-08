"""End-to-end CLI tests for `otto escalate-prompt` (issue #82).

These exercise the actual ``bin/otto`` shim via subprocess so we catch any
argparse or import-time regression that unit tests would miss.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


_OTTO_ROOT = Path(__file__).resolve().parent.parent
_OTTO_BIN = _OTTO_ROOT / "bin" / "otto"


@pytest.fixture
def isolated_runtime(tmp_path, monkeypatch):
    """Point the otto subprocess at a fresh ``runtime/`` under ``tmp_path``.

    Sets ``OTTO_RUNTIME_DIR`` (honoured by ``otto.config``) so every path the
    subprocess derives from ``RUNTIME_DIR`` — ``prompts.jsonl``, ``state.json``,
    ``log.jsonl`` — lands in the per-test directory. Without this isolation,
    ``test_dry_run_with_text_writes_jsonl`` flakes when run twice within the
    60-second dedup window: the prior fingerprint already lives in the shared
    log and ``escalate-prompt`` short-circuits to ``result: "duplicate"``
    (workspace#302).

    Yields the ``runtime/`` path so tests assert on entries written there
    instead of the project's real runtime/.
    """
    runtime_dir = tmp_path / "runtime"
    runtime_dir.mkdir()
    monkeypatch.setenv("OTTO_RUNTIME_DIR", str(runtime_dir))
    yield runtime_dir


def test_dry_run_with_text_writes_jsonl(isolated_runtime):
    """A real subprocess call should append a JSONL entry."""
    prompts_path = isolated_runtime / "prompts.jsonl"
    before_size = prompts_path.stat().st_size if prompts_path.exists() else 0

    proc = subprocess.run(
        [str(_OTTO_BIN), "escalate-prompt", "A",
         "--text", "smoke test prompt content",
         "--dry-run"],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=10,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}"
    assert prompts_path.exists()
    after_size = prompts_path.stat().st_size
    assert after_size > before_size

    last_line = prompts_path.read_text().splitlines()[-1]
    entry = json.loads(last_line)
    assert entry["slot"] == "A"
    assert entry["result"] in ("escalated-dryrun", "auto-handled-dryrun")
    assert "smoke test prompt content" in entry["pane_tail"]


def test_invalid_slot_logged_unresolved(isolated_runtime):
    """Unknown slot string → logs unresolved (no crash, exit 0)."""
    prompts_path = isolated_runtime / "prompts.jsonl"
    proc = subprocess.run(
        [str(_OTTO_BIN), "escalate-prompt", "Z",
         "--text", "garbage", "--dry-run"],
        capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=10,
    )
    assert proc.returncode == 0
    last_line = prompts_path.read_text().splitlines()[-1]
    entry = json.loads(last_line)
    assert entry["result"] == "unresolved"


def test_stdin_payload_no_slot_logs_unresolved(isolated_runtime):
    """Stdin payload with unknown session_id → unresolved."""
    prompts_path = isolated_runtime / "prompts.jsonl"
    payload = json.dumps({
        "session_id": "no-such-claude-session",
        "transcript_path": "/dev/null",
        "cwd": "/tmp",
        "hook_event_name": "Notification",
    })
    proc = subprocess.run(
        [str(_OTTO_BIN), "escalate-prompt"],
        input=payload, capture_output=True, text=True, timeout=10,
    )
    assert proc.returncode == 0
    last_line = prompts_path.read_text().splitlines()[-1]
    entry = json.loads(last_line)
    assert entry["result"] == "unresolved"
    assert entry["claude_session_uuid"] == "no-such-claude-session"


def test_help_text_documents_arguments(isolated_runtime):
    proc = subprocess.run(
        [str(_OTTO_BIN), "escalate-prompt", "--help"],
        capture_output=True, text=True, timeout=10,
    )
    assert proc.returncode == 0
    # Subparser help shows the args we added.
    assert "--dry-run" in proc.stdout
    assert "--text" in proc.stdout
    assert "--notification-type" in proc.stdout
    assert "session_id" in proc.stdout  # slot arg description references it
