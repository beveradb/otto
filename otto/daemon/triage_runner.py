"""Shell out to `claude --print` for triage decisions; parse and validate the response.

The LLM contract is documented in `templates/triage-llm.md`. We extract the first
balanced JSON object from the response (LLM often emits prose around it) and apply
the low-confidence gate: any decision with confidence == "low" is forced to
needs-input regardless of the proposed outcome.
"""
from __future__ import annotations

import json
import subprocess
from typing import Any


_TRIAGE_MODEL = "claude-sonnet-4-6"


def _invoke_claude(prompt: str) -> str:
    """Run `claude --print --dangerously-skip-permissions --model sonnet` and return stdout.

    Originally pinned to Haiku 4.5 (workspace#148) to bound Anthropic API
    spend. Bumped to Sonnet 4.6 because Haiku consistently produced low-effort
    `needs-input` escalations on bug reports — asking Alice implementation-detail
    questions like "is the bug in backend or frontend?" rather than running the
    investigation the prompt asks for. Sonnet handles autonomous tool use
    (Read/Grep/Glob/Bash) much more reliably and daily volume keeps cost
    negligible. Timeout raised from 300s → 600s to give Sonnet room to do
    multi-step investigation with tools.

    Separate function so tests can monkeypatch it without touching subprocess.
    """
    proc = subprocess.run(
        ["claude", "--print", "--dangerously-skip-permissions",
         "--model", _TRIAGE_MODEL],
        input=prompt,
        text=True,
        capture_output=True,
        timeout=600,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"claude exited {proc.returncode}: {proc.stderr.strip()}")
    return proc.stdout


def _force_needs_input(reason: str, raw_response: str = "") -> dict[str, Any]:
    return {
        "outcome": "needs-input",
        "confidence": "low",
        "confidence_reason": reason,
        "rationale": raw_response[:500],
        "questions": (
            "The auto-triage agent could not produce a confident decision. "
            "Please review the raw issue and decide whether to commit, dedup, or refine."
        ),
    }


def _extract_first_json_object(text: str) -> dict[str, Any] | None:
    """Return the first balanced {...} block parsed as JSON, or None."""
    try:
        start = text.index("{")
    except ValueError:
        return None
    depth = 0
    end = -1
    in_string = False
    escape = False
    for i in range(start, len(text)):
        ch = text[i]
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                break
    if end < 0:
        return None
    try:
        return json.loads(text[start:end])
    except json.JSONDecodeError:
        return None


def run(*, context: dict[str, Any], prompt_template: str) -> dict[str, Any]:
    """Compose the full LLM prompt, invoke claude, parse JSON, apply confidence gate."""
    context_json = json.dumps(context, indent=2, default=str)
    prompt = prompt_template.replace("{{context_json}}", context_json)
    try:
        raw = _invoke_claude(prompt)
    except Exception as e:
        return _force_needs_input(f"claude invocation failed: {e}")

    decision = _extract_first_json_object(raw)
    if decision is None:
        return _force_needs_input("malformed JSON: no balanced object found", raw)

    if decision.get("confidence") == "low":
        # Preserve the LLM's questions if present; otherwise synthesize.
        if "questions" in decision:
            decision["outcome"] = "needs-input"
            return decision
        return _force_needs_input(
            decision.get("confidence_reason", "low confidence"), raw,
        )
    return decision
