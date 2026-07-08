"""otto retro — weekly LLM pattern-mining of the otto session archive (#209).

Walks ``gs://otto-archive/`` for the last 7 days of metadata sidecars,
runs one Haiku call per session to extract per-session failure modes, then a
single synthesis call to cluster them into themes. Posts the synthesised retro
as a single workspace GitHub issue tagged ``wfm:source:auditor`` +
``wfm:state:done``, with citations a human can paste into ``otto history view``
to read the source transcripts.

This module is pure-function in the same shape as ``otto.verify``: takes inputs,
returns dataclasses, never mutates global state. The ``run_retro`` orchestrator
is the only place where I/O (GCS reads, Anthropic calls, ``gh`` calls) happens,
and tests monkey-patch each one independently.

Design notes live in ``docs/archive/2026-04-28-wfm-weekly-retro.plan.md``.
"""
from __future__ import annotations

import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from otto import gh
from otto._engineer import engineer_name
from otto.commands import history
from otto.config import (
    WORKSPACE_REPO,
    assignee_label,
    priority_label,
    repo_label,
    source_label,
    state_label,
)


# ---------------------------------------------------------------------------
# Config (env-var driven; read at call time so tests can monkey-patch)
# ---------------------------------------------------------------------------


_DEFAULT_MODEL = "claude-haiku-4-5-20251001"
_DEFAULT_TIMEOUT_S = 60
_DEFAULT_MAX_TRANSCRIPT_LINES = 240
# 48K chars per session leaves plenty of Haiku window (200K tokens) for the
# system + user prompt overhead while comfortably covering even long sessions.
# A tighter budget caused Haiku to mis-read the truncation as the worker's
# session ending mid-task — observed in the first dry-run, see
# 2026-04-28-wfm-weekly-retro session-summary doc.
_DEFAULT_MAX_EXCERPT_CHARS = 48000
_DEFAULT_MAX_REPRESENTATIVE_PER_THEME = 3
_DEFAULT_WINDOW_DAYS = 7

ANTHROPIC_API = "https://api.anthropic.com/v1/messages"
ANTHROPIC_API_VERSION = "2023-06-01"


def _env_str(name: str, default: str) -> str:
    return os.environ.get(name) or default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        n = int(raw)
        return n if n > 0 else default
    except ValueError:
        return default


def retro_model() -> str:
    return _env_str("OTTO_RETRO_MODEL", _DEFAULT_MODEL)


def retro_timeout_s() -> float:
    return float(_env_int("OTTO_RETRO_TIMEOUT_S", _DEFAULT_TIMEOUT_S))


def retro_max_transcript_lines() -> int:
    return _env_int("OTTO_RETRO_MAX_LINES", _DEFAULT_MAX_TRANSCRIPT_LINES)


def retro_max_excerpt_chars() -> int:
    return _env_int("OTTO_RETRO_MAX_EXCERPT_CHARS", _DEFAULT_MAX_EXCERPT_CHARS)


def retro_window_days() -> int:
    return _env_int("OTTO_RETRO_WINDOW_DAYS", _DEFAULT_WINDOW_DAYS)


# ---------------------------------------------------------------------------
# Data classes
# ---------------------------------------------------------------------------


# Starting taxonomy for failure modes. The synthesis call collapses ``other``
# clusters into named themes in the writeup; this enum exists to nudge the
# per-session classifier toward the buckets we care about most. Grow it as
# patterns are observed.
FAILURE_CATEGORIES: tuple[str, ...] = (
    "loop-detection-miss",
    "wfm-complete-parse-error",
    "unnecessary-clarifying-question",
    "tool-misuse",
    "silent-drop-pre-existing-issue",
    "auth-credential-issue",
    "verify-completion-mis-classified",
    "context-rotation-loss",
    "other",
)

THEME_SEVERITIES: tuple[str, ...] = ("high", "medium", "low")


@dataclass(frozen=True)
class FailureMode:
    category: str
    description: str
    evidence_quote: str


@dataclass
class SessionAnalysis:
    """One session's distilled view, produced by the per-session Haiku call."""
    issue_num: int
    slot: str
    dispatch_at: str
    issue_title: str
    duration_s: int
    release_path: str
    jsonl_uri: str
    session_summary: str
    failure_modes: list[FailureMode] = field(default_factory=list)
    error: str | None = None  # set if the per-session Haiku call failed
    model: str = ""


@dataclass(frozen=True)
class SessionRef:
    issue_num: int
    slot: str
    dispatch_at: str


@dataclass(frozen=True)
class Theme:
    title: str
    severity: str  # one of THEME_SEVERITIES
    description: str
    representative_sessions: tuple[SessionRef, ...]
    suggested_action: str


@dataclass
class RetroSynthesis:
    headline: str
    themes: list[Theme] = field(default_factory=list)
    no_themes_reason: str | None = None
    model: str = ""
    error: str | None = None


@dataclass
class RetroResult:
    """Full output of one ``run_retro`` invocation, for testing + JSON dump."""
    since: str
    until: str
    sessions_analysed: int
    sessions_with_errors: int
    sessions_with_failure_modes: int
    synthesis: RetroSynthesis
    issue_url: str | None
    dry_run: bool


# ---------------------------------------------------------------------------
# Anthropic API call (separated for monkey-patching in tests; mirrors verify.py)
# ---------------------------------------------------------------------------


def _call_anthropic(
    *,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
    tool: dict[str, Any],
    max_tokens: int,
    timeout_s: float,
) -> dict[str, Any]:
    """Direct Messages-API call returning the parsed JSON response.

    Raises on transport / non-2xx errors; the caller wraps these into either
    a ``SessionAnalysis(error=...)`` or a ``RetroSynthesis(error=...)``.
    """
    body = json.dumps({
        "model": model,
        "max_tokens": max_tokens,
        "system": system_prompt,
        "tools": [tool],
        "tool_choice": {"type": "tool", "name": tool["name"]},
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


def _extract_tool_input(response: dict[str, Any], tool_name: str) -> dict[str, Any]:
    """Pull the named tool_use input from a Messages response."""
    content = response.get("content") or []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            if block.get("name") == tool_name:
                return block.get("input") or {}
    raise ValueError(
        f"response did not contain a {tool_name!r} tool_use block"
    )


# ---------------------------------------------------------------------------
# Per-session prompt + tool schema
# ---------------------------------------------------------------------------


_SESSION_SYSTEM_PROMPT = (
    "You are a strict auditor reviewing one Claude Code worker session that "
    "ran inside Otto. Your job is to:\n"
    "1. Summarise what the worker actually did and how the session ended.\n"
    "2. Identify any *recurring failure patterns* visible in this session — "
    "the kinds of mistakes that, if seen across many sessions, would justify "
    "a kickoff-template, SKILL.md, or daemon-rule change.\n\n"
    "IMPORTANT: the transcript you receive is a RENDERED EXCERPT prepared by "
    "the retro tool — tool calls are summarised, system reminders are elided, "
    "and the excerpt is truncated by the retro's char budget if needed. A "
    "truncation marker like `[... truncated at N chars ...]` or an excerpt "
    "that ends mid-sentence is a TOOL artifact, NOT the worker's behaviour. "
    "Do NOT classify truncation as a worker failure mode (no "
    "'context-rotation-loss' or 'session ended mid-task' purely because the "
    "excerpt is short). Judge the worker on what they actually did, not on "
    "what's missing from your view.\n\n"
    "You ALWAYS respond by calling the `session_analysis` tool. Quote evidence "
    "verbatim from the transcript. Empty `failure_modes` is the right answer "
    "for an uneventful clean-done session — do not invent failure modes."
)

_SESSION_TOOL = {
    "name": "session_analysis",
    "description": "Per-session retro: summary + zero or more failure modes.",
    "input_schema": {
        "type": "object",
        "properties": {
            "session_summary": {
                "type": "string",
                "description": (
                    "ONE sentence (≤200 chars). What the worker did and how "
                    "the session ended."
                ),
            },
            "failure_modes": {
                "type": "array",
                "description": (
                    "Zero or more failure patterns visible in this session. "
                    "Empty list is fine for a clean session."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "category": {
                            "type": "string",
                            "enum": list(FAILURE_CATEGORIES),
                            "description": (
                                "loop-detection-miss: worker repeated the same "
                                "prompt/tool call without progress. "
                                "wfm-complete-parse-error: otto complete "
                                "rejected the PR list or slot didn't release "
                                "cleanly. unnecessary-clarifying-question: "
                                "worker asked a question whose answer was "
                                "already in the kickoff. tool-misuse: a tool "
                                "(gh, gcloud, git, pulumi, etc.) was called "
                                "wrong, requiring retry. "
                                "silent-drop-pre-existing-issue: worker "
                                "noticed an unrelated bug but neither fixed "
                                "nor escalated it. auth-credential-issue: "
                                "worker hit auth/creds and stalled instead of "
                                "running direnv allow / re-auth. "
                                "verify-completion-mis-classified: the LLM "
                                "judge made a wrong call (clean-done when not, "
                                "or vice versa). context-rotation-loss: "
                                "worker forgot earlier context after auto-"
                                "compaction. other: novel pattern; describe "
                                "in detail."
                            ),
                        },
                        "description": {
                            "type": "string",
                            "description": (
                                "≤200 chars, specific to THIS session. What "
                                "exactly went wrong and why it matters."
                            ),
                        },
                        "evidence_quote": {
                            "type": "string",
                            "description": (
                                "≤200 chars, verbatim from the transcript "
                                "excerpt."
                            ),
                        },
                    },
                    "required": ["category", "description", "evidence_quote"],
                },
            },
        },
        "required": ["session_summary", "failure_modes"],
    },
}


def _build_session_user_prompt(
    *,
    issue_num: int,
    issue_title: str,
    slot: str,
    dispatch_at: str,
    duration_s: int,
    release_path: str,
    transcript_excerpt: str,
) -> str:
    return (
        f"Session metadata:\n"
        f"- Issue: #{issue_num} — {issue_title}\n"
        f"- Slot: {slot}\n"
        f"- Dispatched: {dispatch_at}\n"
        f"- Duration: {duration_s}s\n"
        f"- Release path: {release_path}\n\n"
        f"Rendered transcript (last ≤{retro_max_transcript_lines()} turns, "
        f"tool calls collapsed, system reminders elided):\n\n"
        f"{transcript_excerpt}\n\n"
        f"Respond by calling the `session_analysis` tool."
    )


# ---------------------------------------------------------------------------
# Synthesis prompt + tool schema
# ---------------------------------------------------------------------------


_SYNTHESIS_SYSTEM_PROMPT = (
    "You are a strict auditor producing a weekly retro across many Claude "
    "Code worker sessions in Otto. Your job is to "
    "*cluster* the per-session failure modes into recurring themes, weight "
    "them by severity, and propose concrete fixes (kickoff-template line, "
    "SKILL.md update, daemon rule, etc. — NOT raw code).\n\n"
    "IMPORTANT: the per-session bullets you receive were produced by a "
    "previous Haiku call against TRUNCATED transcript excerpts. If multiple "
    "bullets mention 'transcript truncation', 'session ended mid-task', or "
    "similar — that is a TOOL artifact (the retro's excerpt-budget) NOT a "
    "real worker failure pattern. Do NOT cluster those into a theme. The "
    "retro's bug fix is to widen the excerpt budget, not to file a worker "
    "behaviour issue.\n\n"
    "Repeat-issue noise: the otto judge issue (#99) is dispatched repeatedly "
    "by an internal test harness producing many identical 0-second sessions. "
    "Treat those as a single data point, not as a recurring failure pattern, "
    "unless the bullets describe substantively different failures.\n\n"
    "You ALWAYS respond by calling the `retro_synthesis` tool. Rules:\n"
    "- Cluster by failure mode, NOT by issue number.\n"
    "- Skip themes that are 1 session deep — those are noise, we want PATTERNS.\n"
    "- Cite at most 3 representative sessions per theme.\n"
    "- Suggested actions describe the KIND of fix, not its implementation.\n"
    "- If no patterns of 2+ sessions emerge, return empty `themes` and set "
    "`no_themes_reason` to a short explanation."
)


_SYNTHESIS_TOOL = {
    "name": "retro_synthesis",
    "description": "Synthesised retro: headline + clustered themes.",
    "input_schema": {
        "type": "object",
        "properties": {
            "headline": {
                "type": "string",
                "description": (
                    "≤200 chars. The single most actionable theme this week, "
                    "or a one-liner saying nothing recurring was found."
                ),
            },
            "themes": {
                "type": "array",
                "description": (
                    "Clusters of ≥2 sessions sharing a failure mode. May be "
                    "empty if no patterns emerged."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {
                            "type": "string",
                            "description": "≤80 chars.",
                        },
                        "severity": {
                            "type": "string",
                            "enum": list(THEME_SEVERITIES),
                        },
                        "description": {
                            "type": "string",
                            "description": (
                                "≤500 chars. What the pattern is and why it "
                                "matters operationally."
                            ),
                        },
                        "representative_sessions": {
                            "type": "array",
                            "description": (
                                "≤3 entries. Cite by issue_num + slot + "
                                "dispatch_at so a human can otto history view "
                                "the source."
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "issue_num": {"type": "integer"},
                                    "slot": {"type": "string"},
                                    "dispatch_at": {"type": "string"},
                                },
                                "required": [
                                    "issue_num", "slot", "dispatch_at",
                                ],
                            },
                        },
                        "suggested_action": {
                            "type": "string",
                            "description": (
                                "≤300 chars. KIND of fix (kickoff line, "
                                "SKILL.md update, daemon rule, doc note). "
                                "Not raw code."
                            ),
                        },
                    },
                    "required": [
                        "title", "severity", "description",
                        "representative_sessions", "suggested_action",
                    ],
                },
            },
            "no_themes_reason": {
                "type": ["string", "null"],
                "description": (
                    "If `themes` is empty, a short explanation of why; null "
                    "otherwise."
                ),
            },
        },
        "required": ["headline", "themes"],
    },
}


def _build_synthesis_user_prompt(
    analyses: list[SessionAnalysis],
) -> str:
    """Format the per-session analyses as a flat bullet list for synthesis."""
    lines = [
        f"Window: {len(analyses)} sessions analysed.",
        "",
        "Per-session findings (one bullet per session):",
        "",
    ]
    for a in analyses:
        if a.error:
            lines.append(
                f"- #{a.issue_num} slot {a.slot} @ {a.dispatch_at} — "
                f"[ANALYSIS ERROR: {a.error[:200]}]"
            )
            continue
        modes_str = ""
        if a.failure_modes:
            mode_bullets = []
            for m in a.failure_modes:
                mode_bullets.append(
                    f"  * [{m.category}] {m.description} | evidence: "
                    f"{m.evidence_quote!r}"
                )
            modes_str = "\n" + "\n".join(mode_bullets)
        lines.append(
            f"- #{a.issue_num} slot {a.slot} @ {a.dispatch_at} "
            f"({a.release_path}, {a.duration_s}s) — {a.session_summary}"
            f"{modes_str}"
        )
    lines += [
        "",
        "Cluster these into themes per the rules. Skip 1-session-deep "
        "patterns. Cite at most 3 representative sessions per theme. "
        "Respond by calling the `retro_synthesis` tool.",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Public API: per-session + synthesis
# ---------------------------------------------------------------------------


def analyse_session(
    *,
    row: history.ArchiveRow,
    jsonl_text: str,
    api_key: str | None = None,
) -> SessionAnalysis:
    """Run one per-session Haiku call. Never raises — errors are recorded."""
    model = retro_model()
    excerpt = history.render_transcript(
        jsonl_text=jsonl_text,
        full=False,
        show_reminders=False,
        max_lines=retro_max_transcript_lines(),
    )
    # history.render_transcript appends "[truncated at N rendered messages —
    # pass --max-lines N to expand]" when max_lines is hit. Replace it with a
    # more explicit marker so Haiku doesn't conflate the rendering tool's
    # truncation with worker behaviour. (Even with the system-prompt warning,
    # the original marker's phrasing ("pass --max-lines N") still confused
    # the model in the first end-to-end run.)
    excerpt = excerpt.replace(
        f"[truncated at {retro_max_transcript_lines()} rendered messages — "
        f"pass --max-lines N to expand]",
        "[RETRO TOOL NOTE: this excerpt was truncated by the retro tool — "
        "it is NOT a worker failure mode]",
    )
    if len(excerpt) > retro_max_excerpt_chars():
        excerpt = (
            excerpt[: retro_max_excerpt_chars()]
            + "\n[RETRO TOOL NOTE: rendered view above was further truncated "
            f"at {retro_max_excerpt_chars()} chars by the retro tool — NOT a "
            "worker failure mode]"
        )
    base = SessionAnalysis(
        issue_num=row.issue_num,
        slot=row.slot,
        dispatch_at=row.dispatch_at,
        issue_title=row.issue_title,
        duration_s=row.duration_s,
        release_path=row.release_path,
        jsonl_uri=row.jsonl_uri,
        session_summary="",
        model=model,
    )
    if api_key is None:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        base.error = "missing-api-key"
        return base
    user_prompt = _build_session_user_prompt(
        issue_num=row.issue_num,
        issue_title=row.issue_title,
        slot=row.slot,
        dispatch_at=row.dispatch_at,
        duration_s=row.duration_s,
        release_path=row.release_path,
        transcript_excerpt=excerpt,
    )
    try:
        response = _call_anthropic(
            api_key=api_key,
            model=model,
            system_prompt=_SESSION_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            tool=_SESSION_TOOL,
            max_tokens=600,
            timeout_s=retro_timeout_s(),
        )
    except (urllib.error.URLError, RuntimeError, TimeoutError) as e:
        base.error = f"{type(e).__name__}: {e}"
        return base
    except Exception as e:  # noqa: BLE001
        base.error = f"unexpected: {type(e).__name__}: {e}"
        return base
    try:
        tool_input = _extract_tool_input(response, "session_analysis")
    except (ValueError, KeyError) as e:
        base.error = f"unparseable: {e}"
        return base
    base.session_summary = (tool_input.get("session_summary") or "")[:300]
    raw_modes = tool_input.get("failure_modes") or []
    modes: list[FailureMode] = []
    for m in raw_modes:
        if not isinstance(m, dict):
            continue
        cat = (m.get("category") or "other").strip()
        if cat not in FAILURE_CATEGORIES:
            cat = "other"
        modes.append(
            FailureMode(
                category=cat,
                description=(m.get("description") or "")[:300],
                evidence_quote=(m.get("evidence_quote") or "")[:300],
            )
        )
    base.failure_modes = modes
    return base


def synthesise(
    *,
    analyses: list[SessionAnalysis],
    api_key: str | None = None,
) -> RetroSynthesis:
    """Run the synthesis Haiku call. Never raises — errors are recorded."""
    model = retro_model()
    out = RetroSynthesis(headline="", model=model)
    if api_key is None:
        api_key = os.environ.get("ANTHROPIC_API_KEY")
    if not api_key:
        out.error = "missing-api-key"
        out.headline = "[error: ANTHROPIC_API_KEY not set]"
        return out
    if not analyses:
        out.headline = "No sessions in window — nothing to synthesise."
        out.no_themes_reason = "empty corpus"
        return out
    user_prompt = _build_synthesis_user_prompt(analyses)
    try:
        response = _call_anthropic(
            api_key=api_key,
            model=model,
            system_prompt=_SYNTHESIS_SYSTEM_PROMPT,
            user_prompt=user_prompt,
            tool=_SYNTHESIS_TOOL,
            max_tokens=2000,
            timeout_s=retro_timeout_s(),
        )
    except (urllib.error.URLError, RuntimeError, TimeoutError) as e:
        out.error = f"{type(e).__name__}: {e}"
        return out
    except Exception as e:  # noqa: BLE001
        out.error = f"unexpected: {type(e).__name__}: {e}"
        return out
    try:
        tool_input = _extract_tool_input(response, "retro_synthesis")
    except (ValueError, KeyError) as e:
        out.error = f"unparseable: {e}"
        return out
    out.headline = (tool_input.get("headline") or "")[:300]
    out.no_themes_reason = tool_input.get("no_themes_reason")
    raw_themes = tool_input.get("themes") or []
    themes: list[Theme] = []
    for t in raw_themes:
        if not isinstance(t, dict):
            continue
        sev = (t.get("severity") or "low").strip()
        if sev not in THEME_SEVERITIES:
            sev = "low"
        raw_refs = t.get("representative_sessions") or []
        refs: list[SessionRef] = []
        for r in raw_refs[:_DEFAULT_MAX_REPRESENTATIVE_PER_THEME]:
            if not isinstance(r, dict):
                continue
            try:
                refs.append(
                    SessionRef(
                        issue_num=int(r.get("issue_num") or 0),
                        slot=str(r.get("slot") or "?"),
                        dispatch_at=str(r.get("dispatch_at") or ""),
                    )
                )
            except (TypeError, ValueError):
                continue
        themes.append(
            Theme(
                title=(t.get("title") or "")[:200],
                severity=sev,
                description=(t.get("description") or "")[:1000],
                representative_sessions=tuple(refs),
                suggested_action=(t.get("suggested_action") or "")[:600],
            )
        )
    out.themes = themes
    return out


# ---------------------------------------------------------------------------
# Issue body rendering
# ---------------------------------------------------------------------------


_BUCKET = "otto-archive"


def _format_jsonl_uri(s: SessionRef) -> str:
    """Build the canonical gs:// URI from a SessionRef.

    Mirrors the GCS path layout used by ``archive_and_clear`` (#127):
    ``gs://otto-archive/<YYYY>/<MM>/<DD>/<issue>-<slot>-<ts>.jsonl``.

    ``dispatch_at`` is ISO-8601 with colons; the filename uses dashes.
    """
    if not s.dispatch_at or "T" not in s.dispatch_at:
        return ""
    date_part = s.dispatch_at.split("T", 1)[0]  # YYYY-MM-DD
    yyyy, mm, dd = date_part.split("-")
    fs_ts = s.dispatch_at.replace(":", "-")
    if not fs_ts.endswith("Z"):
        # Defensive: trim sub-seconds if present, ensure trailing Z.
        fs_ts = fs_ts.split(".")[0]
        if not fs_ts.endswith("Z"):
            fs_ts = fs_ts + "Z"
    return (
        f"gs://{_BUCKET}/{yyyy}/{mm}/{dd}/"
        f"{s.issue_num}-{s.slot}-{fs_ts}.jsonl"
    )


def format_issue_body(
    *,
    since: str,
    until: str,
    analyses: list[SessionAnalysis],
    synthesis: RetroSynthesis,
) -> str:
    """Pure renderer — returns the full markdown body for the retro issue."""
    sessions_with_errors = sum(1 for a in analyses if a.error)
    sessions_with_modes = sum(
        1 for a in analyses if not a.error and a.failure_modes
    )
    lines: list[str] = []
    lines.append("## Headline")
    lines.append(synthesis.headline or "_(no headline)_")
    lines.append("")
    lines.append("## Window")
    lines.append(f"- Since: {since} (UTC)")
    lines.append(f"- Until: {until} (UTC)")
    lines.append(f"- Sessions analysed: {len(analyses)}")
    lines.append(f"- Sessions with at least one failure mode: {sessions_with_modes}")
    if sessions_with_errors:
        lines.append(
            f"- Sessions where per-session analysis errored: "
            f"{sessions_with_errors}"
        )
    lines.append("")
    lines.append("## Themes")
    if synthesis.themes:
        for i, t in enumerate(synthesis.themes, start=1):
            lines.append(f"### {i}. {t.title} (severity: {t.severity})")
            lines.append(t.description)
            lines.append("")
            if t.representative_sessions:
                lines.append("**Representative sessions:**")
                for s in t.representative_sessions:
                    uri = _format_jsonl_uri(s)
                    if uri:
                        lines.append(
                            f"- `#{s.issue_num}` slot {s.slot} — "
                            f"{s.dispatch_at} — `otto history view --uri {uri}`"
                        )
                    else:
                        lines.append(
                            f"- `#{s.issue_num}` slot {s.slot} — "
                            f"{s.dispatch_at}"
                        )
                lines.append("")
            lines.append(f"**Suggested action:** {t.suggested_action}")
            lines.append("")
    else:
        reason = synthesis.no_themes_reason or (
            "No recurring patterns of ≥2 sessions emerged in this window."
        )
        lines.append(f"_No themes — {reason}_")
        lines.append("")
    lines.append("## Methodology")
    lines.append(f"- Per-session model: `{retro_model()}` "
                 f"(one call per archived session)")
    lines.append(f"- Synthesis model: `{retro_model()}` (one synthesis call)")
    lines.append(f"- Source bucket: `gs://{_BUCKET}`")
    lines.append(f"- Reproduce: `otto retro run --since {since} --until {until}`")
    if synthesis.error:
        lines.append("")
        lines.append(
            f"**Note:** synthesis call errored: `{synthesis.error}`. The "
            "per-session analyses above are still valid; only the clustering "
            "is missing."
        )
    lines.append("")
    lines.append("## Notes")
    lines.append("Generated by `otto retro run` (workspace#209).")
    return "\n".join(lines)


def format_issue_title(
    *,
    since: str,
    until: str,
    analyses: list[SessionAnalysis],
    synthesis: RetroSynthesis,
) -> str:
    return (
        f"otto weekly retro — {since}..{until} "
        f"({len(analyses)} sessions, {len(synthesis.themes)} themes)"
    )


# ---------------------------------------------------------------------------
# Orchestrator: run_retro
# ---------------------------------------------------------------------------


def _resolve_window(
    *,
    since: str | None,
    until: str | None,
) -> tuple[datetime.date, datetime.date]:
    today = datetime.datetime.now(datetime.timezone.utc).date()
    if until:
        until_d = datetime.date.fromisoformat(until)
    else:
        until_d = today
    if since:
        since_d = datetime.date.fromisoformat(since)
    else:
        since_d = until_d - datetime.timedelta(days=retro_window_days() - 1)
    if since_d > until_d:
        raise ValueError(
            f"--since ({since_d.isoformat()}) is after --until "
            f"({until_d.isoformat()})"
        )
    return since_d, until_d


def _create_retro_issue(
    *, title: str, body: str,
) -> str:
    """Create + close a workspace issue with auditor labels.

    Closing on creation matches how meeting-summary captures land — the issue
    is itself the deliverable, not a backlog item.
    """
    labels = [
        source_label("auditor"),
        state_label("done"),
        assignee_label(engineer_name()),
        repo_label("workspace"),
        priority_label("p3"),
    ]
    url = gh.issue_create(
        repo=WORKSPACE_REPO, title=title, body=body, labels=labels,
    )
    # Extract issue number from URL like https://.../issues/261 to close it.
    try:
        num = int(url.rstrip("/").rsplit("/", 1)[-1])
        gh.issue_close(num, repo=WORKSPACE_REPO)
    except (ValueError, gh.GhError) as e:
        # Issue is created but couldn't be closed — log and move on. The label
        # state:done is the canonical signal; the GH state will lag until a
        # human or follow-up cleanup closes it.
        print(
            f"warning: created retro issue but could not auto-close: {e}",
            file=sys.stderr,
        )
    return url


def run_retro(
    *,
    since: str | None = None,
    until: str | None = None,
    dry_run: bool = False,
    json_output: bool = False,
) -> int:
    """End-to-end weekly retro. Returns CLI exit code."""
    try:
        since_d, until_d = _resolve_window(since=since, until=until)
    except ValueError as e:
        print(f"otto retro run: {e}", file=sys.stderr)
        return 2
    since_s = since_d.isoformat()
    until_s = until_d.isoformat()
    print(
        f"otto retro run: window {since_s}..{until_s} (UTC)",
        file=sys.stderr,
    )
    try:
        rows = history._collect_rows(
            since=since_d, until=until_d, slot=None, issue=None,
        )
    except history.GcsAccessError as e:
        print(f"otto retro run: {e}", file=sys.stderr)
        return 1
    print(
        f"otto retro run: {len(rows)} archived session(s) in window",
        file=sys.stderr,
    )
    if not rows:
        # Empty window → silent no-op (no issue posted). Per plan: noise, not
        # signal.
        print(
            "otto retro run: no archives in window, skipping retro post.",
            file=sys.stderr,
        )
        result = RetroResult(
            since=since_s,
            until=until_s,
            sessions_analysed=0,
            sessions_with_errors=0,
            sessions_with_failure_modes=0,
            synthesis=RetroSynthesis(
                headline="(empty window)",
                no_themes_reason="empty corpus",
                model=retro_model(),
            ),
            issue_url=None,
            dry_run=dry_run,
        )
        if json_output:
            json.dump(_result_to_dict(result), sys.stdout, indent=2)
            sys.stdout.write("\n")
        return 0
    analyses: list[SessionAnalysis] = []
    for i, row in enumerate(rows, start=1):
        print(
            f"  [{i}/{len(rows)}] #{row.issue_num} slot {row.slot} "
            f"@ {row.dispatch_at}",
            file=sys.stderr,
        )
        try:
            jsonl_text = history._gcs_cat_text(row.jsonl_uri)
        except history.GcsAccessError as e:
            print(
                f"    skip: cannot read jsonl: {e}",
                file=sys.stderr,
            )
            analyses.append(
                SessionAnalysis(
                    issue_num=row.issue_num,
                    slot=row.slot,
                    dispatch_at=row.dispatch_at,
                    issue_title=row.issue_title,
                    duration_s=row.duration_s,
                    release_path=row.release_path,
                    jsonl_uri=row.jsonl_uri,
                    session_summary="",
                    error=f"jsonl-read: {e}",
                    model=retro_model(),
                )
            )
            continue
        analyses.append(
            analyse_session(row=row, jsonl_text=jsonl_text)
        )
        # Be polite to the API on long runs.
        time.sleep(0.1)
    synthesis = synthesise(analyses=analyses)
    if synthesis.error:
        print(
            f"otto retro run: synthesis errored: {synthesis.error}",
            file=sys.stderr,
        )
        # Posting a half-retro is worse than not posting; bail. The systemd
        # timer will retry on the next weekly tick.
        return 1
    title = format_issue_title(
        since=since_s, until=until_s,
        analyses=analyses, synthesis=synthesis,
    )
    body = format_issue_body(
        since=since_s, until=until_s,
        analyses=analyses, synthesis=synthesis,
    )
    issue_url: str | None = None
    if dry_run:
        print(
            "otto retro run: --dry-run; would create issue with the following "
            "title + body:\n",
            file=sys.stderr,
        )
        print(f"# {title}\n", file=sys.stderr)
        print(body, file=sys.stderr)
    else:
        issue_url = _create_retro_issue(title=title, body=body)
        print(f"otto retro run: created retro issue {issue_url}", file=sys.stderr)
    sessions_with_errors = sum(1 for a in analyses if a.error)
    sessions_with_modes = sum(
        1 for a in analyses if not a.error and a.failure_modes
    )
    result = RetroResult(
        since=since_s,
        until=until_s,
        sessions_analysed=len(analyses),
        sessions_with_errors=sessions_with_errors,
        sessions_with_failure_modes=sessions_with_modes,
        synthesis=synthesis,
        issue_url=issue_url,
        dry_run=dry_run,
    )
    if json_output:
        json.dump(_result_to_dict(result), sys.stdout, indent=2)
        sys.stdout.write("\n")
    return 0


def _result_to_dict(r: RetroResult) -> dict[str, Any]:
    return {
        "since": r.since,
        "until": r.until,
        "sessions_analysed": r.sessions_analysed,
        "sessions_with_errors": r.sessions_with_errors,
        "sessions_with_failure_modes": r.sessions_with_failure_modes,
        "issue_url": r.issue_url,
        "dry_run": r.dry_run,
        "synthesis": {
            "headline": r.synthesis.headline,
            "model": r.synthesis.model,
            "error": r.synthesis.error,
            "no_themes_reason": r.synthesis.no_themes_reason,
            "themes": [
                {
                    "title": t.title,
                    "severity": t.severity,
                    "description": t.description,
                    "suggested_action": t.suggested_action,
                    "representative_sessions": [
                        {
                            "issue_num": s.issue_num,
                            "slot": s.slot,
                            "dispatch_at": s.dispatch_at,
                        }
                        for s in t.representative_sessions
                    ],
                }
                for t in r.synthesis.themes
            ],
        },
    }


# ---------------------------------------------------------------------------
# CLI shim (called from otto/cli.py)
# ---------------------------------------------------------------------------


def cli_run(args) -> int:
    return run_retro(
        since=args.since,
        until=args.until,
        dry_run=args.dry_run,
        json_output=args.json_output,
    )
