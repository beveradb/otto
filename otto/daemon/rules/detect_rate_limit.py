"""Rule: detect Claude rate-limit signals in worker panes/transcripts (workspace#615).

Fires per worker slot when:

* The pane content classifies as ``BlockKind.CLAUDE_RATE_LIMIT`` (subscription
  banner or upstream API 429 error visible in the bottom of the pane), OR
* The transcript JSONL has a recent rate-limit error entry (per
  ``transcript.has_recent_rate_limit_error``).

For each newly-detected (i.e. not already paused per the prior tick's
``previously_paused_slots``) slot we emit a ``RateLimitPauseAction``. The
apply layer:

  1. Adds ``wfm:rate-limit-pause`` label to the tracking issue.
  2. Comments on the issue with the in-flight summary.
  3. Persists ``state.panes[slot].rate_limit_paused_at`` (ISO timestamp).
  4. Logs a structured ``rate_limit_pause`` journal entry.

The rule is **dedup'd by ``state.panes[slot].rate_limit_paused_at``** —
once a slot is paused, this rule no longer emits actions for it. The
auto_resume_rate_limit rule (separate file) is the single resume path.

Pure-function ``decide()`` — no side effects beyond ``backend.read_contents``
and (best-effort) reading the transcript JSONL via
``has_recent_rate_limit_error``. Side effects belong in apply.py.
"""
from __future__ import annotations

import time
from pathlib import Path

from otto import pane_content, safe_prompts, transcript
from otto.backends.base import PaneBackend
from otto.daemon.actions import RateLimitPauseAction

WORKER_SLOTS = ("A", "B", "C")

# How far back in the JSONL we look for rate-limit error entries. 10 min
# matches the typical ~5-min daemon tick + worker churn — anything older
# is more likely to be a stale error from a previous burst.
_TRANSCRIPT_LOOKBACK_S = 600


def decide(
    *,
    state: dict,
    backend: PaneBackend | None,
    catalog: safe_prompts.Catalog,
    claude_dir: Path | None,
    live_uuids: set[str],
    reset_minutes: int,
    awaiting_review_slots: set[str] | None = None,
    now: float | None = None,
) -> tuple[list[RateLimitPauseAction], set[str]]:
    """Returns ``(new_actions, currently_paused_slots)``.

    ``currently_paused_slots`` reflects who is paused right now (per
    state.json). The daemon tick uses this set both as the dedup key for
    the next tick AND as the ``rate_limited_slots`` skip set passed into
    ``detect_stuck.decide()`` so the generic stuck-Pushbullet stays silent
    while a rate-limit pause is active (AC#5).
    """
    awaiting_review_slots = awaiting_review_slots or set()
    actions: list[RateLimitPauseAction] = []
    currently_paused: set[str] = set()

    panes = state.get("panes", {}) or {}
    active = state.get("active_workers", {}) or {}

    # Snapshot already-paused slots from state — these contribute to the
    # current_paused set even when we don't re-emit (dedup) and gate
    # detect_stuck regardless of pane-readability this tick.
    for slot in WORKER_SLOTS:
        pane = panes.get(slot) or {}
        if pane.get("rate_limit_paused_at"):
            currently_paused.add(slot)

    if backend is None:
        return actions, currently_paused

    for slot in WORKER_SLOTS:
        if slot not in panes:
            continue
        pane = panes[slot] or {}
        iterm_uuid = pane.get("iterm_session_uuid")
        if iterm_uuid not in live_uuids:
            continue  # ghost — skip; ghost rule handles it
        worker = active.get(slot)
        if worker is None:
            continue  # idle slot — nothing to pause
        if worker.get("manual"):
            continue
        if slot in awaiting_review_slots:
            continue  # workspace#207 — paused at autonomy checkpoint

        # Dedup: if already paused, leave the resume rule to handle it.
        if pane.get("rate_limit_paused_at"):
            continue

        try:
            pane_text = backend.read_contents(iterm_uuid)
        except Exception:
            continue
        if not isinstance(pane_text, str):
            continue

        c = pane_content.classify(pane_text, catalog=catalog)
        pane_hit = c.kind == pane_content.BlockKind.CLAUDE_RATE_LIMIT

        # Transcript-side check is a permissive supplementary signal —
        # only consult it when we have a session uuid AND a claude_dir.
        transcript_hit = False
        uuid = worker.get("claude_session_uuid")
        if claude_dir is not None and uuid:
            try:
                transcript_hit = transcript.has_recent_rate_limit_error(
                    claude_dir / f"{uuid}.jsonl",
                    window_s=_TRANSCRIPT_LOOKBACK_S,
                    now_ts=now,
                )
            except Exception:
                transcript_hit = False

        if not pane_hit and not transcript_hit:
            continue

        ts_now = now if now is not None else time.time()
        signal_source = (
            "both" if (pane_hit and transcript_hit)
            else "pane" if pane_hit
            else "transcript"
        )
        summary = _summarize_in_flight(
            pane_tail=c.pane_tail if pane_hit else "",
            jsonl_path=(claude_dir / f"{uuid}.jsonl") if (claude_dir and uuid) else None,
        )
        actions.append(RateLimitPauseAction(
            slot=slot,
            issue_num=int(worker["issue_num"]),
            detected_at_ts=ts_now,
            reset_at_ts=ts_now + reset_minutes * 60,
            reset_minutes=reset_minutes,
            signal_source=signal_source,
            summary=summary,
        ))
        currently_paused.add(slot)

    return actions, currently_paused


def _summarize_in_flight(*, pane_tail: str, jsonl_path: Path | None) -> str:
    """Best-effort one-line summary for the issue comment.

    Pulls from the last assistant turn's tool_uses and text where
    available; falls back to a simple "rate limit detected" stub. The
    apply layer renders the full markdown comment from this string +
    structural fields (timestamps, slot, issue number).
    """
    if jsonl_path is not None:
        try:
            turns = transcript.last_assistant_turns(jsonl_path, n=1)
            if turns:
                t = turns[0]
                if t.tool_uses:
                    return f"Last action: {t.tool_uses[-1]}"
                if t.text:
                    snippet = t.text.strip().splitlines()[0][:120]
                    if snippet:
                        return f"Last text: {snippet}"
        except Exception:
            pass
    if pane_tail:
        line = pane_tail.strip().splitlines()
        for ln in reversed(line):
            ln = ln.strip()
            if ln and not ln.startswith(("─", "│", "╭", "╰", "╯", "╮")):
                return ln[:120]
    return "rate limit detected (no further detail)"
