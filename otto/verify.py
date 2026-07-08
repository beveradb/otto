"""LLM-judge for `otto verify-completion` (#99).

Classifies whether a worker session ended cleanly by sending the last N
assistant turns to a small Claude model (Haiku 4.5 by default) with a
structured-output tool. Pure-function module: takes paths and config,
returns a ``Verdict``. Side-effects (state mutation, Pushbullet, JSONL
append) live in the CLI command — this module is unit-testable with a
monkeypatched ``_call_anthropic`` and never hits the network in tests.

We use raw ``urllib`` (mirroring ``commands/push.py``) to avoid pinning a
new top-level dependency on the ``anthropic`` SDK; the request shape is a
stable Messages-API call.
"""
from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from otto import transcript


# ---------------------------------------------------------------------------
# Config (env-var driven; read at call time)
# ---------------------------------------------------------------------------


_DEFAULT_MODEL = "claude-haiku-4-5-20251001"
_DEFAULT_TURNS = 3
_DEFAULT_FAILMODE = "closed"  # "open" | "closed"
_DEFAULT_TIMEOUT_S = 30
_DEFAULT_MAX_CHARS = 4000
ANTHROPIC_API = "https://api.anthropic.com/v1/messages"
ANTHROPIC_API_VERSION = "2023-06-01"


def verify_model() -> str:
    return os.environ.get("OTTO_VERIFY_MODEL") or _DEFAULT_MODEL


def verify_turns() -> int:
    raw = os.environ.get("OTTO_VERIFY_TURNS")
    if not raw:
        return _DEFAULT_TURNS
    try:
        n = int(raw)
        return n if n > 0 else _DEFAULT_TURNS
    except ValueError:
        return _DEFAULT_TURNS


def verify_failmode() -> str:
    raw = (os.environ.get("OTTO_VERIFY_FAILMODE") or "").lower()
    return raw if raw in ("open", "closed") else _DEFAULT_FAILMODE


def verify_timeout_s() -> float:
    raw = os.environ.get("OTTO_VERIFY_TIMEOUT_S")
    if not raw:
        return float(_DEFAULT_TIMEOUT_S)
    try:
        n = float(raw)
        return n if n > 0 else float(_DEFAULT_TIMEOUT_S)
    except ValueError:
        return float(_DEFAULT_TIMEOUT_S)


def verify_max_chars() -> int:
    raw = os.environ.get("OTTO_VERIFY_MAX_CHARS")
    if not raw:
        return _DEFAULT_MAX_CHARS
    try:
        n = int(raw)
        return n if n > 0 else _DEFAULT_MAX_CHARS
    except ValueError:
        return _DEFAULT_MAX_CHARS


def verify_disabled() -> bool:
    return os.environ.get("OTTO_VERIFY_DISABLE", "").strip() == "1"


# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------


VALID_DECISIONS = ("clean-done", "needs-attention", "ambiguous")


@dataclass
class Verdict:
    """Outcome of one judge invocation.

    `decision` ∈ VALID_DECISIONS ∪ {"error"}. "error" is set when the API
    call failed or the response was unparseable; the CLI translates that
    into the configured failmode (open ⇒ clean-done, closed ⇒ needs-attention).
    """
    decision: str
    reasoning: str
    evidence_quote: str
    duration_ms: int
    raw_response: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    transcript_excerpt: str = ""
    model: str = ""

    @property
    def is_error(self) -> bool:
        return self.decision == "error"


# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------


_SYSTEM_PROMPT = (
    "You are a strict auditor. You classify whether a Claude Code worker "
    "session ended cleanly enough to release its slot for a new task.\n\n"
    "You ALWAYS respond by calling the `completion_verdict` tool. Your "
    "reasoning and evidence_quote MUST be drawn directly from the input "
    "transcript — do not speculate beyond what the worker actually said."
)

_VERDICT_TOOL = {
    "name": "completion_verdict",
    "description": (
        "Return the verdict for whether the worker session ended cleanly."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "decision": {
                "type": "string",
                "enum": list(VALID_DECISIONS),
                "description": (
                    "clean-done: worker finished its task cleanly (PR shipped, "
                    "/cleanup ran, summary written, all-done). Safe to release "
                    "the slot. needs-attention: worker stopped because it asked "
                    "a question, hit an error, left a TODO, or reached an "
                    "intentional checkpoint. NOT safe to release. ambiguous: "
                    "signal mixed — a human should look."
                ),
            },
            "reasoning": {
                "type": "string",
                "description": "ONE sentence (≤200 chars) explaining the call.",
            },
            "evidence_quote": {
                "type": "string",
                "description": (
                    "Most signal-bearing snippet from the worker's transcript "
                    "(≤200 chars, verbatim from the input)."
                ),
            },
        },
        "required": ["decision", "reasoning", "evidence_quote"],
    },
}


def _build_user_prompt(
    *,
    slot: str,
    issue_num: int,
    issue_title: str,
    seconds_since_complete: int,
    transcript_excerpt: str,
) -> str:
    return (
        f"Worker context:\n"
        f"- Slot: {slot}\n"
        f"- Issue: #{issue_num} — {issue_title}\n"
        f"- Time since otto complete fired: {seconds_since_complete}s\n\n"
        f"Recent transcript (oldest turn first):\n\n"
        f"{transcript_excerpt}\n\n"
        f"Decide which category fits the FINAL state of this worker. Respond "
        f"by calling the `completion_verdict` tool."
    )


# ---------------------------------------------------------------------------
# Anthropic API call (separated for monkeypatching in tests)
# ---------------------------------------------------------------------------


def _call_anthropic(
    *,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    timeout_s: float,
) -> dict[str, Any]:
    """Direct Messages-API call. Returns the parsed JSON response.

    Raises on transport / non-2xx errors; the caller wraps these into
    Verdict(decision='error').
    """
    body = json.dumps({
        "model": model,
        "max_tokens": 400,
        "system": system_prompt,
        "tools": [_VERDICT_TOOL],
        "tool_choice": {"type": "tool", "name": "completion_verdict"},
        "messages": [{"role": "user", "content": user_prompt}],
    }).encode("utf-8")

    req = urllib.request.Request(
        ANTHROPIC_API,
        data=body,
        headers={
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_API_VERSION,
            "content-type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        if resp.status >= 300:
            raise RuntimeError(
                f"anthropic returned {resp.status}: {resp.read().decode()[:200]}"
            )
        return json.loads(resp.read().decode("utf-8"))


def _extract_tool_input(response: dict[str, Any]) -> dict[str, Any]:
    """Pull the `completion_verdict` tool_use input from a Messages response."""
    content = response.get("content") or []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            if block.get("name") == "completion_verdict":
                return block.get("input") or {}
    raise ValueError("response did not contain a completion_verdict tool_use block")


# ---------------------------------------------------------------------------
# Public entry: judge()
# ---------------------------------------------------------------------------


def judge(
    *,
    transcript_path: Path,
    slot: str,
    issue_num: int,
    issue_title: str,
    seconds_since_complete: int,
    api_key: str | None = None,
) -> Verdict:
    """Run the LLM judge against a worker's transcript.

    All config is read from env at call time so tests can monkeypatch
    individual knobs. Returns a Verdict; never raises (all errors map to
    Verdict.decision='error' so the CLI can apply the configured failmode).
    """
    started = time.monotonic()
    model = verify_model()
    n_turns = verify_turns()
    max_chars = verify_max_chars()
    timeout = verify_timeout_s()

    turns = transcript.last_assistant_turns(transcript_path, n=n_turns)
    excerpt = transcript.format_excerpt(turns, max_chars=max_chars)

    user_prompt = _build_user_prompt(
        slot=slot,
        issue_num=issue_num,
        issue_title=issue_title,
        seconds_since_complete=seconds_since_complete,
        transcript_excerpt=excerpt,
    )

    if api_key is None:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        return Verdict(
            decision="error",
            reasoning="ANTHROPIC_API_KEY not set",
            evidence_quote="",
            duration_ms=int((time.monotonic() - started) * 1000),
            error="missing-api-key",
            transcript_excerpt=excerpt,
            model=model,
        )

    try:
        response = _call_anthropic(
            api_key=api_key,
            model=model,
            system_prompt=_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            timeout_s=timeout,
        )
    except (urllib.error.URLError, RuntimeError, TimeoutError) as e:
        return Verdict(
            decision="error",
            reasoning=f"anthropic call failed: {type(e).__name__}: {e}",
            evidence_quote="",
            duration_ms=int((time.monotonic() - started) * 1000),
            error=f"{type(e).__name__}: {e}",
            transcript_excerpt=excerpt,
            model=model,
        )
    except Exception as e:  # noqa: BLE001
        return Verdict(
            decision="error",
            reasoning=f"unexpected error: {type(e).__name__}: {e}",
            evidence_quote="",
            duration_ms=int((time.monotonic() - started) * 1000),
            error=f"{type(e).__name__}: {e}",
            transcript_excerpt=excerpt,
            model=model,
        )

    try:
        verdict_input = _extract_tool_input(response)
    except (ValueError, KeyError) as e:
        return Verdict(
            decision="error",
            reasoning=f"unparseable response: {e}",
            evidence_quote="",
            duration_ms=int((time.monotonic() - started) * 1000),
            raw_response=response,
            error=f"unparseable: {e}",
            transcript_excerpt=excerpt,
            model=model,
        )

    decision = (verdict_input.get("decision") or "").strip()
    if decision not in VALID_DECISIONS:
        return Verdict(
            decision="error",
            reasoning=f"invalid decision {decision!r}",
            evidence_quote="",
            duration_ms=int((time.monotonic() - started) * 1000),
            raw_response=response,
            error=f"invalid-decision:{decision}",
            transcript_excerpt=excerpt,
            model=model,
        )

    return Verdict(
        decision=decision,
        reasoning=(verdict_input.get("reasoning") or "")[:300],
        evidence_quote=(verdict_input.get("evidence_quote") or "")[:300],
        duration_ms=int((time.monotonic() - started) * 1000),
        raw_response=response,
        error=None,
        transcript_excerpt=excerpt,
        model=model,
    )
