"""Unit tests for wfm/pane_state.py — issue #32 state-discrimination."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from otto import pane_state


# ---------------------------------------------------------------------------
# Synthetic JSONL fixtures
# ---------------------------------------------------------------------------


def _write_assistant(
    path: Path,
    *,
    text: str = "",
    stop_reason: str = "end_turn",
    extra_blocks: list[dict] | None = None,
) -> None:
    """Append a single assistant entry to the JSONL at ``path``."""
    content: list[dict] = []
    if text:
        content.append({"type": "text", "text": text})
    if extra_blocks:
        content.extend(extra_blocks)
    entry = {
        "type": "assistant",
        "message": {
            "stop_reason": stop_reason,
            "content": content,
        },
    }
    with path.open("a") as f:
        f.write(json.dumps(entry) + "\n")


def _write_log_complete(
    log_path: Path,
    *,
    issue_num: int,
    ts_iso: str,
    result: dict | str = "closed",
) -> None:
    """Append a `complete` entry to the otto audit log."""
    entry = {
        "ts": ts_iso,
        "cmd": "complete",
        "args": {"num": issue_num, "prs": {"workspace": "fake#1"}},
        "result": result,
        "by_pane": "A",
    }
    with log_path.open("a") as f:
        f.write(json.dumps(entry) + "\n")


def _backdate(path: Path, age_s: float) -> None:
    """Set mtime/atime to ``age_s`` seconds ago."""
    target = time.time() - age_s
    os.utime(path, (target, target))


# ---------------------------------------------------------------------------
# State: completed (overrides everything)
# ---------------------------------------------------------------------------


class TestCompletedOverride:
    def test_recent_complete_in_log_overrides_jsonl_signals(self, tmp_path):
        jsonl = tmp_path / "session.jsonl"
        _write_assistant(jsonl, text="hello", stop_reason="tool_use")  # would say `running`
        log = tmp_path / "log.jsonl"
        from datetime import datetime, timezone
        ts_iso = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        _write_log_complete(log, issue_num=712, ts_iso=ts_iso, result={"status": "closed", "released_slot": "A"})

        ps = pane_state.infer_pane_state(jsonl_path=jsonl, log_path=log, issue_num=712)
        assert ps.name == "completed"

    def test_old_complete_does_not_override(self, tmp_path):
        jsonl = tmp_path / "session.jsonl"
        _write_assistant(jsonl, text="finished work without question.", stop_reason="end_turn")
        _backdate(jsonl, 600)
        log = tmp_path / "log.jsonl"
        # 2 hours ago — outside the 30-min lookback.
        from datetime import datetime, timezone, timedelta
        ts_iso = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(timespec="seconds").replace("+00:00", "Z")
        _write_log_complete(log, issue_num=712, ts_iso=ts_iso, result="closed")

        ps = pane_state.infer_pane_state(jsonl_path=jsonl, log_path=log, issue_num=712)
        assert ps.name == "idle"

    def test_complete_for_different_issue_does_not_override(self, tmp_path):
        jsonl = tmp_path / "session.jsonl"
        _write_assistant(jsonl, text="working", stop_reason="tool_use")
        log = tmp_path / "log.jsonl"
        from datetime import datetime, timezone
        ts_iso = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        _write_log_complete(log, issue_num=999, ts_iso=ts_iso)  # different issue

        ps = pane_state.infer_pane_state(jsonl_path=jsonl, log_path=log, issue_num=712)
        assert ps.name == "running"

    def test_legacy_string_result_recognised(self, tmp_path):
        """log.jsonl entries pre-#30 stored result as the bare string 'closed'."""
        jsonl = tmp_path / "session.jsonl"
        _write_assistant(jsonl, text="x", stop_reason="end_turn")
        log = tmp_path / "log.jsonl"
        from datetime import datetime, timezone
        ts_iso = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        _write_log_complete(log, issue_num=712, ts_iso=ts_iso, result="closed")

        ps = pane_state.infer_pane_state(jsonl_path=jsonl, log_path=log, issue_num=712)
        assert ps.name == "completed"


# ---------------------------------------------------------------------------
# State: errored
# ---------------------------------------------------------------------------


class TestErrored:
    @pytest.mark.parametrize("stop_reason", ["max_tokens", "refusal"])
    def test_bad_stop_reason_marks_errored(self, tmp_path, stop_reason):
        jsonl = tmp_path / "session.jsonl"
        _write_assistant(jsonl, text="bad", stop_reason=stop_reason)
        _backdate(jsonl, 300)
        ps = pane_state.infer_pane_state(
            jsonl_path=jsonl, log_path=tmp_path / "missing.log", issue_num=1
        )
        assert ps.name == "errored"
        assert stop_reason in ps.reason


# ---------------------------------------------------------------------------
# State: running
# ---------------------------------------------------------------------------


class TestRunning:
    def test_recent_mtime_marks_running_even_with_end_turn(self, tmp_path):
        """Activity in last 60 s wins over stop_reason inspection."""
        jsonl = tmp_path / "session.jsonl"
        _write_assistant(jsonl, text="just landed", stop_reason="end_turn")
        # mtime is now-ish (just written) → < RUNNING_AGE_S
        ps = pane_state.infer_pane_state(
            jsonl_path=jsonl, log_path=tmp_path / "missing.log", issue_num=1
        )
        assert ps.name == "running"
        assert "recent activity" in ps.reason

    def test_stop_reason_tool_use_with_stale_mtime_still_running(self, tmp_path):
        """Tool may genuinely be slow; still treat as running, not errored/idle."""
        jsonl = tmp_path / "session.jsonl"
        _write_assistant(jsonl, text="calling a slow tool", stop_reason="tool_use")
        _backdate(jsonl, 600)
        ps = pane_state.infer_pane_state(
            jsonl_path=jsonl, log_path=tmp_path / "missing.log", issue_num=1
        )
        assert ps.name == "running"
        assert "tool_result" in ps.reason


# ---------------------------------------------------------------------------
# State: awaiting-input vs idle
# ---------------------------------------------------------------------------


class TestAwaitingInputVsIdle:
    def test_end_turn_with_question_mark_is_awaiting_input(self, tmp_path):
        jsonl = tmp_path / "session.jsonl"
        _write_assistant(
            jsonl,
            text="I've drafted the migration.\n\nWant me to apply it now?",
            stop_reason="end_turn",
        )
        _backdate(jsonl, 300)
        ps = pane_state.infer_pane_state(
            jsonl_path=jsonl, log_path=tmp_path / "missing.log", issue_num=1
        )
        assert ps.name == "awaiting-input"

    def test_end_turn_imperative_phrase_without_question_mark(self, tmp_path):
        """`please confirm` etc. are imperative wait phrases — also awaiting-input."""
        jsonl = tmp_path / "session.jsonl"
        _write_assistant(
            jsonl,
            text="Plan ready.\n\nPlease confirm before I proceed.",
            stop_reason="end_turn",
        )
        _backdate(jsonl, 300)
        ps = pane_state.infer_pane_state(
            jsonl_path=jsonl, log_path=tmp_path / "missing.log", issue_num=1
        )
        assert ps.name == "awaiting-input"

    def test_end_turn_no_question_is_idle(self, tmp_path):
        jsonl = tmp_path / "session.jsonl"
        _write_assistant(
            jsonl,
            text="All done. Tests pass and PR is open.",
            stop_reason="end_turn",
        )
        _backdate(jsonl, 300)
        ps = pane_state.infer_pane_state(
            jsonl_path=jsonl, log_path=tmp_path / "missing.log", issue_num=1
        )
        assert ps.name == "idle"

    def test_question_mark_in_far_back_paragraph_does_not_count(self, tmp_path):
        """Question heuristic only inspects the LAST paragraph."""
        jsonl = tmp_path / "session.jsonl"
        _write_assistant(
            jsonl,
            text="Earlier I asked what to do?\n\nI then proceeded and finished. Done.",
            stop_reason="end_turn",
        )
        _backdate(jsonl, 300)
        ps = pane_state.infer_pane_state(
            jsonl_path=jsonl, log_path=tmp_path / "missing.log", issue_num=1
        )
        assert ps.name == "idle"


# ---------------------------------------------------------------------------
# State: unknown
# ---------------------------------------------------------------------------


class TestUnknown:
    def test_no_jsonl_returns_unknown(self, tmp_path):
        ps = pane_state.infer_pane_state(
            jsonl_path=tmp_path / "missing.jsonl",
            log_path=tmp_path / "missing.log",
            issue_num=1,
        )
        assert ps.name == "unknown"

    def test_no_assistant_entries_returns_unknown(self, tmp_path):
        jsonl = tmp_path / "session.jsonl"
        jsonl.write_text(json.dumps({"type": "user", "message": "hi"}) + "\n")
        ps = pane_state.infer_pane_state(
            jsonl_path=jsonl, log_path=tmp_path / "missing.log", issue_num=1
        )
        assert ps.name == "unknown"

    def test_unhandled_stop_reason_returns_unknown(self, tmp_path):
        jsonl = tmp_path / "session.jsonl"
        _write_assistant(jsonl, text="weird", stop_reason="some_future_reason")
        _backdate(jsonl, 600)
        ps = pane_state.infer_pane_state(
            jsonl_path=jsonl, log_path=tmp_path / "missing.log", issue_num=1
        )
        assert ps.name == "unknown"
        assert "some_future_reason" in ps.reason


# ---------------------------------------------------------------------------
# Question-detection heuristic — focused unit tests
# ---------------------------------------------------------------------------


class TestQuestionHeuristic:
    @pytest.mark.parametrize("text,expected", [
        ("Just a statement.", False),
        ("Want me to do it?", True),
        ("Should I cancel?", True),
        ("Should we cancel?", True),
        ("Done.\n\nLet me know.", True),
        ("Done.\n\nWaiting on you.", True),
        ("Done.\n\nThe quick brown fox jumps over the lazy dog. " * 50, False),  # too long
        ("", False),
        ("?", True),
    ])
    def test_looks_like_question(self, text, expected):
        assert pane_state._looks_like_question(text) is expected


# ---------------------------------------------------------------------------
# Tail-read robustness
# ---------------------------------------------------------------------------


class TestTailRead:
    def test_reads_only_last_assistant_in_long_file(self, tmp_path):
        jsonl = tmp_path / "session.jsonl"
        for i in range(50):
            _write_assistant(jsonl, text=f"old turn {i}", stop_reason="end_turn")
        _write_assistant(jsonl, text="newest content", stop_reason="tool_use")

        last = pane_state._last_assistant_entry(jsonl)
        assert last is not None
        msg = last["message"]
        assert msg["stop_reason"] == "tool_use"
        text = pane_state._extract_assistant_text(last)
        assert text == "newest content"

    def test_handles_partial_last_line_gracefully(self, tmp_path):
        jsonl = tmp_path / "session.jsonl"
        _write_assistant(jsonl, text="ok", stop_reason="end_turn")
        # Append a partial JSON line — should be ignored, last assistant still found.
        with jsonl.open("a") as f:
            f.write('{"type": "user", "messa')
        last = pane_state._last_assistant_entry(jsonl)
        assert last is not None
        assert last["message"]["stop_reason"] == "end_turn"
