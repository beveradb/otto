"""Extract the last N assistant turns from a Claude Code session JSONL (#99).

The verify module feeds the result of ``last_assistant_turns`` into a Haiku
prompt to classify whether a worker session ended cleanly. We deliberately
keep the surface tiny: read the JSONL tail, find the last N assistant
entries, return a formatted excerpt string capped at a configurable byte
budget. No state, no I/O beyond the read, no Anthropic dependency.

Each "turn" = one ``type=assistant`` JSONL entry. Per-turn we extract:
  - all ``text`` content blocks, joined with newlines.
  - a one-line summary of any ``tool_use`` blocks (e.g. "[ran Bash: git status]").
  - the entry's ``stop_reason`` for context (the final entry's stop_reason
    is what the Stop hook saw).

We intentionally exclude ``thinking`` blocks: they're often kilobytes of
internal reasoning that don't affect the completion classification.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from otto.pane_state import _read_tail_lines

# How many bytes from the JSONL tail we scan for assistant entries.
# 512 KB comfortably exceeds 3 turns of typical worker output (a few KB each)
# while staying bounded for long-running sessions whose JSONLs grow into MB.
_TAIL_SCAN_BYTES = 512 * 1024

# Per-turn caps. The final transcript_excerpt is bounded again by the caller's
# OTTO_VERIFY_MAX_CHARS budget; these are local hygiene caps.
_PER_TURN_MAX_CHARS = 1500
_TOOL_USE_SUMMARY_MAX_CHARS = 80


@dataclass(frozen=True)
class AssistantTurn:
    """One ``type=assistant`` entry's distilled view."""
    text: str  # concatenated text blocks (no thinking)
    tool_uses: tuple[str, ...]  # one-line summaries
    stop_reason: str
    timestamp: str  # ISO from the JSONL entry, "" if absent


def _summarize_tool_use(block: dict[str, Any]) -> str:
    """Compress a tool_use content block into one human-readable line."""
    name = block.get("name", "?")
    inp = block.get("input", {}) or {}
    # Pick the most informative single argument by name. Falls back to a JSON
    # one-liner truncated to the budget.
    if name == "Bash":
        cmd = (inp.get("command") or "")[: _TOOL_USE_SUMMARY_MAX_CHARS - 12]
        return f"[ran Bash: {cmd}]"
    if name in ("Read", "Edit", "Write"):
        path = inp.get("file_path") or inp.get("path") or "?"
        return f"[{name} {path}][:{_TOOL_USE_SUMMARY_MAX_CHARS}]"[
            : _TOOL_USE_SUMMARY_MAX_CHARS
        ]
    if name in ("Grep", "Glob"):
        pat = inp.get("pattern") or inp.get("query") or "?"
        return f"[{name} {pat}]"[: _TOOL_USE_SUMMARY_MAX_CHARS]
    # Generic fallback.
    one_liner = json.dumps(inp, separators=(",", ":"))[
        : _TOOL_USE_SUMMARY_MAX_CHARS - len(name) - 5
    ]
    return f"[{name} {one_liner}]"


def _parse_assistant_entry(entry: dict[str, Any]) -> AssistantTurn:
    msg = entry.get("message") or {}
    content = msg.get("content") or []
    if not isinstance(content, list):
        content = []
    text_chunks: list[str] = []
    tool_uses: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            text_chunks.append(block.get("text", ""))
        elif btype == "tool_use":
            tool_uses.append(_summarize_tool_use(block))
        # Skip "thinking" — internal reasoning isn't completion signal.
    text = "\n".join(t for t in text_chunks if t).strip()
    if len(text) > _PER_TURN_MAX_CHARS:
        text = text[: _PER_TURN_MAX_CHARS] + "…"
    return AssistantTurn(
        text=text,
        tool_uses=tuple(tool_uses),
        stop_reason=msg.get("stop_reason") or "",
        timestamp=entry.get("timestamp", ""),
    )


def last_assistant_turns(
    jsonl_path: Path,
    *,
    n: int,
) -> list[AssistantTurn]:
    """Return the last ``n`` assistant entries from the JSONL, oldest-first.

    Returns fewer than ``n`` if the transcript is short. Returns an empty
    list if the file is missing, unreadable, or has no assistant entries.
    """
    if n <= 0 or not jsonl_path.exists():
        return []
    turns: list[AssistantTurn] = []
    for line in _read_tail_lines(jsonl_path, max_bytes=_TAIL_SCAN_BYTES):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("type") != "assistant":
            continue
        turns.append(_parse_assistant_entry(entry))
    return turns[-n:] if turns else []


def format_excerpt(turns: list[AssistantTurn], *, max_chars: int) -> str:
    """Render assistant turns as a single string for the judge prompt.

    Format (oldest-first):

        --- turn 1 (stop_reason=tool_use) ---
        [tool_use summary]
        [tool_use summary]

        --- turn 2 (stop_reason=end_turn) ---
        actual assistant text...

    If the rendered string would exceed ``max_chars``, the OLDEST turns are
    truncated first (we keep the most recent turn whole if possible). The
    final assistant turn is the highest-signal slice for completion judging.
    """
    if not turns:
        return "(transcript empty or unreadable)"

    rendered_per_turn: list[str] = []
    for i, t in enumerate(turns, start=1):
        parts = [f"--- turn {i} (stop_reason={t.stop_reason or 'unknown'}) ---"]
        for tu in t.tool_uses:
            parts.append(tu)
        if t.text:
            parts.append(t.text)
        rendered_per_turn.append("\n".join(parts))

    full = "\n\n".join(rendered_per_turn)
    if len(full) <= max_chars:
        return full

    # Over budget: drop oldest turns until it fits, then truncate the
    # remaining oldest if still over.
    while rendered_per_turn and len("\n\n".join(rendered_per_turn)) > max_chars:
        # Try dropping the oldest entirely first.
        if len(rendered_per_turn) > 1:
            rendered_per_turn = rendered_per_turn[1:]
            continue
        # Only one turn left — head-truncate it.
        only = rendered_per_turn[0]
        rendered_per_turn[0] = "…" + only[-(max_chars - 1):]
        break
    return "\n\n".join(rendered_per_turn)


# ---------------------------------------------------------------------------
# Workspace#615 / workspace#779 — JSONL-side rate-limit error detection
# ---------------------------------------------------------------------------

# Substrings that mark a rate-limit error inside a Claude Code synthetic
# error message. Matched against the JSON line text only after the line
# has been gated on ``isApiErrorMessage == true`` (see workspace#779) —
# without that gate, these substrings appear in everyday assistant prose,
# bash commands, and tool_result blocks and trip false positives.
_TRANSCRIPT_RATE_LIMIT_SUBSTRINGS = (
    "rate_limit_exceeded",
    "rate_limit_error",
    "rate limit exceeded",
    "rate limit reached",
    "claude usage limit",
    "usage limit reached",
    "quota exceeded",
)
# 429 only counts when accompanied by error-context terms (matches
# pane_content's _RATE_LIMIT_429_NEAR_RE in spirit). Same gating note as
# above — only consulted on lines already proven synthetic via
# ``isApiErrorMessage``.
_TRANSCRIPT_429_RE = re.compile(
    r"(?:error|rate|limit|quota|status|too\s+many).{0,40}429"
    r"|429.{0,40}(?:error|rate|limit|quota|status|too\s+many)",
    re.IGNORECASE | re.DOTALL,
)


def has_recent_rate_limit_error(
    jsonl_path: Path,
    *,
    window_s: float = 600,
    now_ts: float | None = None,
) -> bool:
    """Return True if the transcript JSONL has a recent rate-limit error.

    Workspace#615 / workspace#779. The matcher only counts lines that
    Claude Code itself has flagged as synthetic API-error messages
    (``isApiErrorMessage: true``). A line clears the gate if any of:

      * ``apiErrorStatus == 429`` — strongest, deterministic structural
        signal. A real Anthropic/Bedrock 429 is the only thing Claude
        Code surfaces under that code.
      * The ``error`` slug or text body contains a rate-limit substring
        (``rate_limit_exceeded``, ``rate_limit_error``,
        ``rate limit exceeded``, ``rate limit reached``,
        ``claude usage limit``, ``usage limit reached``,
        ``quota exceeded``).
      * The text body matches the ``429``-near-keyword regex.

    Lines that fail to parse as JSON, or that parse but lack the
    ``isApiErrorMessage`` flag, are skipped. This is deliberate
    (workspace#779): assistant tool_use bash commands, ``Read`` tool
    results dumping the rate-limit detector's own source code, user
    messages, and ScheduleWakeup ``reason`` text routinely contain
    rate-limit phrases without representing actual rate-limit events.
    The pane-side classifier is the parallel signal that catches genuine
    rate-limits during JSONL flush gaps, so dropping the legacy
    permissive fallback here doesn't strand workers.

    Returns False on missing/unreadable files (best-effort, never raises).
    """
    if not jsonl_path.exists():
        return False
    cutoff_ts: float | None = None
    if window_s and window_s > 0:
        cutoff_ts = (now_ts if now_ts is not None else time.time()) - window_s

    for line in _read_tail_lines(jsonl_path, max_bytes=_TAIL_SCAN_BYTES):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict) or not entry.get("isApiErrorMessage"):
            continue
        if not _entry_matches_rate_limit(entry, line):
            continue
        if cutoff_ts is None:
            return True
        ts_raw = entry.get("timestamp") or entry.get("ts")
        if not ts_raw or not isinstance(ts_raw, str):
            # Untimestamped synthetic error in the tail window: defensive
            # accept (it lived in the tail by construction so it's recent).
            return True
        try:
            iso = ts_raw.replace("Z", "+00:00")
            ts_epoch = datetime.fromisoformat(iso).timestamp()
        except (TypeError, ValueError):
            return True
        if ts_epoch >= cutoff_ts:
            return True
    return False


def _entry_matches_rate_limit(entry: dict[str, Any], raw_line: str) -> bool:
    """True if a Claude Code synthetic error entry encodes a rate-limit.

    Caller has already verified ``entry["isApiErrorMessage"] is True`` —
    this picks out the rate-limit subset of those error events.
    """
    status = entry.get("apiErrorStatus")
    if status == 429 or status == "429":
        return True

    error_slug = entry.get("error")
    if isinstance(error_slug, str):
        slug = error_slug.lower()
        if "rate_limit" in slug or "rate-limit" in slug or slug == "rate_limited":
            return True

    lower = raw_line.lower()
    if any(s in lower for s in _TRANSCRIPT_RATE_LIMIT_SUBSTRINGS):
        return True
    if _TRANSCRIPT_429_RE.search(raw_line):
        return True
    return False
