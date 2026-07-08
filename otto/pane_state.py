"""Per-pane state inference for `otto status` (issue #32).

Given a worker's Claude transcript JSONL + the otto audit log, classify
the pane's current state as one of:

    running         — mid-turn (recent activity OR last assistant did tool_use)
    awaiting-input  — last turn ended cleanly AND text contains a question
    idle            — last turn ended cleanly AND no question detected
    errored         — last assistant ended with a bad stop_reason (max_tokens, refusal)
    completed       — otto complete was logged for this issue within the last 30 min
    unknown         — transcript missing or unparseable

`completed` overrides everything else when found, because shipping a PR is
the strongest positive signal. Otherwise the order is errored → running →
awaiting-input → idle → unknown.

Design rationale lives in
``docs/archive/2026-04-26-wfm-status-state-discrimination.plan.md``. Five
candidate signals were evaluated; this module implements the chosen one
(JSONL stop_reason + mtime + question heuristic + audit-log lookback).

Pure-function module: only reads the paths it's handed; no global state,
no side effects, no logging. Trivially unit-testable with synthetic JSONL.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Bytes from each JSONL's tail to scan. The most recent assistant message
# almost always lives in the last few KB even on long-running sessions, but
# 256 KB gives us comfortable headroom for tool_result bursts in between.
_TAIL_SCAN_BYTES = 256 * 1024

# A JSONL whose mtime is fresher than this counts as `running` regardless of
# stop_reason — Claude is actively writing to it.
RUNNING_AGE_S = 60.0

# Lookback window for `otto complete` events when classifying `completed`.
COMPLETED_LOOKBACK_S = 30 * 60  # 30 minutes

# Question-heuristic: only the last paragraph (chars after the final blank
# line) is inspected, capped at this many chars. Long blocks ending with `?`
# are usually rhetorical or quoted.
_QUESTION_TAIL_MAX_CHARS = 800

# Imperative phrases that signal a worker is waiting on the user even
# without a literal `?`. Lowercase, substring match in the inspected tail.
_IMPERATIVE_WAIT_PHRASES = (
    "please confirm",
    "please respond",
    "please reply",
    "please advise",
    "let me know",
    "awaiting your",
    "waiting on you",
    "waiting for you",
    "waiting for your",
    "ready when you",
    "ok to proceed",
    "ok to continue",
    "should i ",
    "should we ",
    "shall i ",
    "want me to",
    "would you like",
    "do you want",
    "do you prefer",
)


@dataclass(frozen=True)
class PaneState:
    """Inferred state of a single worker pane.

    ``name`` is the canonical state token (running/awaiting-input/idle/
    errored/completed/unknown). ``reason`` is a short human-readable
    explanation of the inference — surfaced in `otto status --json` so the
    manager can sanity-check classifications without having to re-derive
    them.
    """
    name: str
    reason: str
    last_assistant_age_s: float | None = None


# ---------------------------------------------------------------------------
# JSONL inspection helpers
# ---------------------------------------------------------------------------


def _read_tail_lines(path: Path, max_bytes: int = _TAIL_SCAN_BYTES) -> list[str]:
    """Read up to the last ``max_bytes`` of ``path`` and return as lines.

    Tail-read because long-running session JSONLs grow into many MB and we
    only need the most recent entries. The first line is dropped if the
    seek landed mid-line — a partial entry would just fail to parse anyway.
    """
    try:
        with path.open("rb") as f:
            try:
                f.seek(-max_bytes, 2)
                seeked = True
            except OSError:
                f.seek(0)
                seeked = False
            data = f.read()
    except OSError:
        return []
    text = data.decode("utf-8", errors="replace")
    lines = text.splitlines()
    if seeked and lines:
        # Drop the first (likely-partial) line.
        return lines[1:]
    return lines


def _last_assistant_entry(jsonl_path: Path) -> dict[str, Any] | None:
    """Return the most recent ``type=assistant`` JSONL entry, or None."""
    if not jsonl_path.exists():
        return None
    last: dict[str, Any] | None = None
    for line in _read_tail_lines(jsonl_path):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("type") == "assistant":
            last = entry
    return last


def _extract_assistant_text(entry: dict[str, Any]) -> str:
    """Concatenate all ``text``-type content blocks from an assistant entry."""
    msg = entry.get("message", {}) or {}
    content = msg.get("content", []) or []
    if not isinstance(content, list):
        return ""
    chunks: list[str] = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            chunks.append(block.get("text", ""))
    return "\n".join(chunks)


# ---------------------------------------------------------------------------
# Heuristics
# ---------------------------------------------------------------------------


def _looks_like_question(text: str) -> bool:
    """Heuristic for awaiting-input vs idle.

    Inspects the last paragraph (after the final blank line) of the assistant
    text. Returns True if it contains a ``?`` OR any imperative-wait phrase.
    Capped at ``_QUESTION_TAIL_MAX_CHARS`` to avoid false positives from
    long blocks where a `?` appears rhetorically or in quoted content.
    """
    if not text:
        return False
    # Last paragraph = chars after the final double-newline (or whole text
    # if no blank-line separator).
    if "\n\n" in text:
        last_para = text.rsplit("\n\n", 1)[1]
    else:
        last_para = text
    last_para = last_para.strip()[-_QUESTION_TAIL_MAX_CHARS:]
    if "?" in last_para:
        return True
    lower = last_para.lower()
    return any(phrase in lower for phrase in _IMPERATIVE_WAIT_PHRASES)


# ---------------------------------------------------------------------------
# Audit-log scan for `completed`
# ---------------------------------------------------------------------------


def _recent_complete_for_issue(log_path: Path, issue_num: int, *, since_ts: float) -> bool:
    """Return True if log.jsonl has a successful `complete` event for ``issue_num``
    since ``since_ts`` (epoch seconds).

    Tail-read for cheapness — even with extreme activity the audit log is
    bounded by manager actions per day (small).
    """
    if not log_path.exists():
        return False
    for raw in _read_tail_lines(log_path, max_bytes=64 * 1024):
        raw = raw.strip()
        if not raw:
            continue
        try:
            entry = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if entry.get("cmd") != "complete":
            continue
        args = entry.get("args", {}) or {}
        if int(args.get("num", -1) or args.get("issue_num", -1)) != issue_num:
            continue
        # Timestamp is ISO-8601 like 2026-04-26T03:42:50Z.
        ts_str = entry.get("ts", "")
        try:
            from datetime import datetime
            ts_dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            ts = ts_dt.timestamp()
        except (TypeError, ValueError):
            continue
        if ts < since_ts:
            continue
        # Result may be the legacy plain string "closed" OR the structured
        # dict introduced in #30 ({"status": "closed", "released_slot": "A"}).
        result = entry.get("result")
        if result == "closed":
            return True
        if isinstance(result, dict) and result.get("status") == "closed":
            return True
    return False


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def infer_pane_state(
    *,
    jsonl_path: Path,
    log_path: Path,
    issue_num: int,
    now: float | None = None,
) -> PaneState:
    """Classify a worker pane's current state.

    See module docstring for state definitions and design rationale.

    Args:
        jsonl_path: Path to the Claude session transcript (e.g.
            ``~/.claude/projects/.../<uuid>.jsonl``).
        log_path: Path to wfm's audit log (``runtime/log.jsonl``).
        issue_num: GitHub issue number assigned to this slot.
        now: Override "current time" for deterministic tests (epoch seconds).
    """
    now = now if now is not None else time.time()

    # 1. completed — overrides everything else.
    if _recent_complete_for_issue(log_path, issue_num, since_ts=now - COMPLETED_LOOKBACK_S):
        return PaneState(name="completed", reason="otto complete logged within 30 min")

    if not jsonl_path.exists():
        return PaneState(name="unknown", reason="no transcript file")

    last = _last_assistant_entry(jsonl_path)
    if last is None:
        return PaneState(name="unknown", reason="no assistant entries in transcript tail")

    msg = last.get("message", {}) or {}
    stop_reason = msg.get("stop_reason") or ""

    try:
        age_s = now - jsonl_path.stat().st_mtime
    except OSError:
        age_s = float("inf")

    # 2. errored — explicit harness signals.
    if stop_reason in ("max_tokens", "refusal"):
        return PaneState(
            name="errored",
            reason=f"stop_reason={stop_reason}",
            last_assistant_age_s=age_s,
        )

    # 3. running — fresh activity OR mid-tool-use (waiting for tool_result).
    if age_s < RUNNING_AGE_S:
        return PaneState(
            name="running",
            reason=f"recent activity {age_s:.0f}s ago",
            last_assistant_age_s=age_s,
        )
    if stop_reason == "tool_use":
        return PaneState(
            name="running",
            reason="awaiting tool_result (slow tool)",
            last_assistant_age_s=age_s,
        )

    # 4. awaiting-input vs idle — both require end_turn.
    if stop_reason == "end_turn":
        text = _extract_assistant_text(last)
        if _looks_like_question(text):
            return PaneState(
                name="awaiting-input",
                reason="question detected in last turn",
                last_assistant_age_s=age_s,
            )
        return PaneState(
            name="idle",
            reason="end_turn with no question",
            last_assistant_age_s=age_s,
        )

    return PaneState(
        name="unknown",
        reason=f"unhandled stop_reason={stop_reason!r}",
        last_assistant_age_s=age_s,
    )
