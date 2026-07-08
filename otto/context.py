"""Per-pane context-window measurement from Claude session JSONLs.

The Claude API records the exact input/output token counts in every assistant
turn's ``message.usage``. Reading the most recent assistant entry's usage gives
us the precise count the API itself counted — strictly more accurate than any
local re-tokenization could be (it IS the API's own count).

Issue #70 design context: ``docs/archive/2026-04-26-wfm-context-checkpoint-resume.plan.md``.

Pure-function module with one tiny dataclass — easy to unit-test against
synthetic JSONL fixtures, no global state, no network or env mutation beyond
reading.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Reuse the tail-read helper from pane_state to avoid duplicating the
# bounded-IO pattern (long-running session JSONLs grow into many MB; we only
# need the last few KB to find the most recent assistant entry).
from otto.pane_state import _read_tail_lines  # noqa: F401  (private but stable)


# ---------------------------------------------------------------------------
# Env-var helpers — read at call time so changes don't require a restart.
# ---------------------------------------------------------------------------

_DEFAULT_CTX_MAX = 1_000_000      # Opus 4.7 [1m]
_DEFAULT_THRESHOLD_PCT = 70       # See plan §"Threshold default — 70%"
_DEFAULT_CHECKPOINT_DIR = "/tmp"
_DEFAULT_CHECKPOINT_TIMEOUT_S = 300
_DEFAULT_MAX_RECURSIONS = 3


def context_max_tokens() -> int:
    raw = os.environ.get("OTTO_CONTEXT_MAX_TOKENS")
    if not raw:
        return _DEFAULT_CTX_MAX
    try:
        n = int(raw)
        return n if n > 0 else _DEFAULT_CTX_MAX
    except ValueError:
        return _DEFAULT_CTX_MAX


def context_threshold_pct() -> int:
    """Integer 1-99. Garbage / out-of-range values fall back to the default
    rather than silently 0% (thrash) or 100% (effectively disabled)."""
    raw = os.environ.get("OTTO_CONTEXT_THRESHOLD_PCT")
    if not raw:
        return _DEFAULT_THRESHOLD_PCT
    try:
        n = int(raw)
    except ValueError:
        return _DEFAULT_THRESHOLD_PCT
    if not (1 <= n <= 99):
        return _DEFAULT_THRESHOLD_PCT
    return n


def checkpoint_dir() -> Path:
    return Path(os.environ.get("OTTO_CHECKPOINT_DIR", _DEFAULT_CHECKPOINT_DIR))


def checkpoint_timeout_s() -> int:
    raw = os.environ.get("OTTO_CHECKPOINT_TIMEOUT_S")
    if not raw:
        return _DEFAULT_CHECKPOINT_TIMEOUT_S
    try:
        n = int(raw)
        return n if n > 0 else _DEFAULT_CHECKPOINT_TIMEOUT_S
    except ValueError:
        return _DEFAULT_CHECKPOINT_TIMEOUT_S


def checkpoint_max_recursions() -> int:
    raw = os.environ.get("OTTO_CHECKPOINT_MAX_RECURSIONS")
    if not raw:
        return _DEFAULT_MAX_RECURSIONS
    try:
        n = int(raw)
        return n if n >= 1 else _DEFAULT_MAX_RECURSIONS
    except ValueError:
        return _DEFAULT_MAX_RECURSIONS


# ---------------------------------------------------------------------------
# ContextReading
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContextReading:
    """One measurement of how full a worker pane's context window is.

    ``used`` is forward-looking: it includes ``output_tokens`` from the latest
    assistant turn because those will appear in the *next* request's prompt.
    See plan §"Why include output_tokens — or not?" for the rationale.
    """
    used: int
    max: int
    pct: float
    model: str | None
    fresh_as_of: float  # epoch seconds — the JSONL's mtime at read time


def _last_assistant_with_usage(jsonl_path: Path) -> dict[str, Any] | None:
    """Return the most recent assistant entry that has a ``message.usage`` block.

    Skips assistant entries without ``usage`` (e.g. interrupted turns) so we
    fall back to the most recent valid measurement rather than returning None
    on a transient gap.
    """
    if not jsonl_path.exists():
        return None
    last_with_usage: dict[str, Any] | None = None
    for line in _read_tail_lines(jsonl_path):
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("type") != "assistant":
            continue
        msg = entry.get("message") or {}
        usage = msg.get("usage")
        if isinstance(usage, dict):
            last_with_usage = entry
    return last_with_usage


def read_context(jsonl_path: Path, *, ctx_max: int | None = None) -> ContextReading | None:
    """Return the latest context reading from the JSONL, or None if none found.

    None is returned when the JSONL is missing, empty, has no assistant entries
    with ``usage``, or is otherwise unreadable. Callers treat None as "no
    measurement available" — never as an error.
    """
    entry = _last_assistant_with_usage(jsonl_path)
    if entry is None:
        return None

    msg = entry.get("message") or {}
    usage = msg.get("usage") or {}

    input_tokens = int(usage.get("input_tokens") or 0)
    cache_creation = int(usage.get("cache_creation_input_tokens") or 0)
    cache_read = int(usage.get("cache_read_input_tokens") or 0)
    output_tokens = int(usage.get("output_tokens") or 0)
    used = input_tokens + cache_creation + cache_read + output_tokens

    ctx_max_resolved = ctx_max if ctx_max is not None else context_max_tokens()
    # Keep full precision in the dataclass; renderers round for display.
    # Rationale: the daemon's threshold check compares ``pct > 70``, where
    # pre-rounding 70.04 to 70.0 would suppress a real over-threshold reading.
    pct = (used / ctx_max_resolved * 100) if ctx_max_resolved > 0 else 0.0

    try:
        fresh_as_of = jsonl_path.stat().st_mtime
    except OSError:
        fresh_as_of = time.time()

    return ContextReading(
        used=used,
        max=ctx_max_resolved,
        pct=pct,
        model=msg.get("model"),
        fresh_as_of=fresh_as_of,
    )


def is_above_threshold(reading: ContextReading | None) -> bool:
    """Strictly greater-than the configured threshold.

    Exactly-at-threshold returns False so a worker sitting at e.g. 70.0%
    doesn't oscillate into rotation when nothing else changes.
    """
    if reading is None:
        return False
    return reading.pct > context_threshold_pct()
