"""Tests for transcript.has_recent_rate_limit_error (workspace#615 / workspace#779).

Workspace#779 tightened the matcher to only fire on Claude Code synthetic
API-error events (``isApiErrorMessage: true``). The fixtures here all use
the canonical synthetic-message shape. The "_not_detected" tests cover
the false-positive surface that #779 closed: assistant tool_use bash
commands, ``Read`` tool_result blocks, ScheduleWakeup reasons, and plain
user messages can all contain rate-limit phrases without representing a
real rate-limit event.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone

from otto.transcript import has_recent_rate_limit_error


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _write_jsonl(path, entries: list[dict]) -> None:
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")


def _synthetic_error(
    *,
    text: str,
    timestamp: str | None = None,
    api_error_status: int | None = None,
    error: str | None = None,
) -> dict:
    """Canonical Claude Code synthetic API-error JSONL entry.

    Mirrors the real shape Claude Code writes when an upstream API error
    surfaces — ``isApiErrorMessage: true`` is the load-bearing flag the
    matcher gates on (workspace#779).
    """
    entry: dict = {
        "type": "assistant",
        "isApiErrorMessage": True,
        "message": {
            "model": "<synthetic>",
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
            "stop_reason": "stop_sequence",
        },
    }
    if timestamp is not None:
        entry["timestamp"] = timestamp
    if api_error_status is not None:
        entry["apiErrorStatus"] = api_error_status
    if error is not None:
        entry["error"] = error
    return entry


# ---------------------------------------------------------------------------
# Baseline / file-handling
# ---------------------------------------------------------------------------


def test_returns_false_on_missing_file(tmp_path):
    assert has_recent_rate_limit_error(tmp_path / "nope.jsonl") is False


def test_returns_false_when_no_rate_limit_in_transcript(tmp_path):
    p = tmp_path / "session.jsonl"
    _write_jsonl(p, [
        {"type": "assistant", "timestamp": _iso(time.time()),
         "message": {"content": [{"type": "text", "text": "hello"}]}},
    ])
    assert has_recent_rate_limit_error(p) is False


# ---------------------------------------------------------------------------
# Real rate-limit events — should fire
# ---------------------------------------------------------------------------


def test_detects_synthetic_apierror_429_with_rate_limit_text(tmp_path):
    """Canonical case: Claude Code synthetic message with 429 status and
    the SDK error code in the body."""
    p = tmp_path / "session.jsonl"
    now = time.time()
    _write_jsonl(p, [
        _synthetic_error(
            text="API Error: 429 {\"type\":\"error\",\"error\":{\"type\":\"rate_limit_error\",\"message\":\"Too Many Requests\"}}",
            timestamp=_iso(now),
            api_error_status=429,
            error="rate_limit_error",
        ),
    ])
    assert has_recent_rate_limit_error(p, now_ts=now) is True


def test_detects_synthetic_apierror_429_status_alone(tmp_path):
    """Structural signal: ``apiErrorStatus == 429`` is sufficient even
    without rate-limit substrings in the body."""
    p = tmp_path / "session.jsonl"
    now = time.time()
    _write_jsonl(p, [
        _synthetic_error(
            text="API Error: 429 something different",
            timestamp=_iso(now),
            api_error_status=429,
        ),
    ])
    assert has_recent_rate_limit_error(p, now_ts=now) is True


def test_detects_quota_exceeded_in_synthetic_error(tmp_path):
    p = tmp_path / "session.jsonl"
    now = time.time()
    _write_jsonl(p, [
        _synthetic_error(text="quota exceeded for tier", timestamp=_iso(now)),
    ])
    assert has_recent_rate_limit_error(p, now_ts=now) is True


def test_detects_429_in_error_context_within_synthetic(tmp_path):
    """``status 429`` near a context keyword inside a synthetic message
    body counts via the regex fallback."""
    p = tmp_path / "session.jsonl"
    now = time.time()
    _write_jsonl(p, [
        _synthetic_error(text="received status 429 from upstream", timestamp=_iso(now)),
    ])
    assert has_recent_rate_limit_error(p, now_ts=now) is True


def test_detects_rate_limit_via_error_slug(tmp_path):
    """``error`` slug containing ``rate_limit_*`` counts even if neither
    apiErrorStatus nor body text matches."""
    p = tmp_path / "session.jsonl"
    now = time.time()
    _write_jsonl(p, [
        _synthetic_error(
            text="API Error: throttled",
            timestamp=_iso(now),
            error="rate_limited",
        ),
    ])
    assert has_recent_rate_limit_error(p, now_ts=now) is True


# ---------------------------------------------------------------------------
# False positives that workspace#779 closed
# ---------------------------------------------------------------------------


def test_user_message_with_rate_limit_phrase_not_detected(tmp_path):
    """A plain user message containing rate-limit phrases must not fire —
    the user/issue body legitimately discusses the rate-limit feature."""
    p = tmp_path / "session.jsonl"
    now = time.time()
    _write_jsonl(p, [
        {"type": "user", "timestamp": _iso(now),
         "message": {"role": "user",
                     "content": "Please fix the rate_limit_exceeded false positive in the rate-limit detector."}},
    ])
    assert has_recent_rate_limit_error(p, now_ts=now) is False


def test_assistant_tool_use_bash_with_429_keyword_not_detected(tmp_path):
    """An assistant turn that grep-s for ``429|rate|limit`` in its bash
    command (workspace#779 reproduction) must not fire — the regex used
    to match on tool_use input bytes."""
    p = tmp_path / "session.jsonl"
    now = time.time()
    _write_jsonl(p, [
        {"type": "assistant", "timestamp": _iso(now),
         "message": {"role": "assistant",
                     "content": [{"type": "tool_use", "name": "Bash",
                                  "input": {"command": "grep -n 'rate\\|429\\|RATE_LIMIT' pane_content.py"}}]}},
    ])
    assert has_recent_rate_limit_error(p, now_ts=now) is False


def test_tool_result_with_source_code_phrases_not_detected(tmp_path):
    """A user turn whose tool_result content is the rate-limit detector's
    own source code (``Read`` tool dumping ``transcript.py``) — every
    forbidden phrase appears verbatim, but it's source not an error."""
    p = tmp_path / "session.jsonl"
    now = time.time()
    source_dump = (
        '"rate_limit_exceeded",\n'
        '"rate limit exceeded",\n'
        '"rate limit reached",\n'
        '"claude usage limit",\n'
        '"usage limit reached",\n'
        '"quota exceeded",\n'
        '_TRANSCRIPT_429_RE = re.compile(r"...429...")\n'
    )
    _write_jsonl(p, [
        {"type": "user", "timestamp": _iso(now),
         "message": {"role": "user",
                     "content": [{"type": "tool_result", "tool_use_id": "t1",
                                  "content": source_dump}]}},
    ])
    assert has_recent_rate_limit_error(p, now_ts=now) is False


def test_schedulewakeup_reason_with_rate_limit_phrase_not_detected(tmp_path):
    """ScheduleWakeup reasons (workspace#722 incident) — assistant prose
    explaining a wake-up. Mentioning rate-limit context must not fire."""
    p = tmp_path / "session.jsonl"
    now = time.time()
    _write_jsonl(p, [
        {"type": "assistant", "timestamp": _iso(now),
         "message": {"role": "assistant",
                     "content": [{"type": "tool_use", "name": "ScheduleWakeup",
                                  "input": {"delaySeconds": 90,
                                            "reason": "Wait for the wfm-auto-update.timer to deploy the rate-limit classifier fix, then re-test"}}]}},
    ])
    assert has_recent_rate_limit_error(p, now_ts=now) is False


def test_legacy_system_error_subtype_not_detected(tmp_path):
    """Legacy ``{"type":"system","subtype":"error",...}`` shape (used by
    older fixtures) does NOT carry ``isApiErrorMessage`` — workspace#779
    no longer accepts it. Real Claude Code never wrote this shape."""
    p = tmp_path / "session.jsonl"
    now = time.time()
    _write_jsonl(p, [
        {"type": "system", "subtype": "error", "timestamp": _iso(now),
         "message": "API error 429: rate_limit_exceeded"},
    ])
    assert has_recent_rate_limit_error(p, now_ts=now) is False


def test_synthetic_apierror_401_without_rate_limit_text_not_detected(tmp_path):
    """Authentication errors are also ``isApiErrorMessage: true`` but
    aren't rate limits. Make sure we don't fire on unrelated synthetic
    errors."""
    p = tmp_path / "session.jsonl"
    now = time.time()
    _write_jsonl(p, [
        _synthetic_error(
            text="Please run /login · API Error: 401 Invalid authentication credentials",
            timestamp=_iso(now),
            api_error_status=401,
            error="authentication_failed",
        ),
    ])
    assert has_recent_rate_limit_error(p, now_ts=now) is False


def test_bare_429_in_path_in_assistant_text_not_detected(tmp_path):
    """An assistant text block mentioning ``/tmp/build-429.log`` must not
    fire — old test invariant kept under the new gate (no
    isApiErrorMessage flag)."""
    p = tmp_path / "session.jsonl"
    now = time.time()
    _write_jsonl(p, [
        {"type": "assistant", "timestamp": _iso(now),
         "message": {"content": [{"type": "text", "text": "Wrote /tmp/build-429.log"}]}},
    ])
    assert has_recent_rate_limit_error(p, now_ts=now) is False


# ---------------------------------------------------------------------------
# Window / timestamp gating (preserved behaviour)
# ---------------------------------------------------------------------------


def test_old_synthetic_error_outside_window_ignored(tmp_path):
    """A synthetic rate-limit message timestamped 30 min ago is NOT
    recent when the window is 10 min."""
    p = tmp_path / "session.jsonl"
    now = time.time()
    old = now - 30 * 60
    _write_jsonl(p, [
        _synthetic_error(text="rate_limit_exceeded", timestamp=_iso(old),
                         api_error_status=429),
    ])
    assert has_recent_rate_limit_error(p, window_s=10 * 60, now_ts=now) is False


def test_old_synthetic_error_inside_window_detected(tmp_path):
    """Same fixture, wider window — now it counts."""
    p = tmp_path / "session.jsonl"
    now = time.time()
    old = now - 30 * 60
    _write_jsonl(p, [
        _synthetic_error(text="rate_limit_exceeded", timestamp=_iso(old),
                         api_error_status=429),
    ])
    assert has_recent_rate_limit_error(p, window_s=60 * 60, now_ts=now) is True


def test_untimestamped_synthetic_error_in_tail_counted(tmp_path):
    """If a synthetic-error line has no parsable timestamp, it lived in
    the tail window by construction so we treat it as recent."""
    p = tmp_path / "session.jsonl"
    now = time.time()
    _write_jsonl(p, [
        _synthetic_error(text="rate_limit_exceeded", api_error_status=429),
    ])
    assert has_recent_rate_limit_error(p, window_s=10 * 60, now_ts=now) is True


def test_window_zero_disables_filter(tmp_path):
    """``window_s=0`` means no time-based filter — any synthetic-error
    rate-limit line counts."""
    p = tmp_path / "session.jsonl"
    very_old = time.time() - 365 * 24 * 3600
    _write_jsonl(p, [
        _synthetic_error(text="rate_limit_exceeded", timestamp=_iso(very_old),
                         api_error_status=429),
    ])
    assert has_recent_rate_limit_error(p, window_s=0) is True


def test_malformed_json_skipped(tmp_path):
    """Workspace#779 dropped the malformed-line-as-hit fallback — we
    can't prove the synthetic-error gate from un-parseable bytes, and the
    pane classifier covers the real rate-limit case."""
    p = tmp_path / "session.jsonl"
    p.write_text("{not json but contains rate_limit_exceeded}\n")
    assert has_recent_rate_limit_error(p, window_s=0) is False
