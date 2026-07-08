"""Rule: idle worker pane → recycle the claude process (workspace#518).

Background. Each worker pane runs a long-lived ``claude --permission-mode
auto`` process. Over days/weeks, accumulated state on those processes
causes problems we'd rather not own:

* Orphan Chromium tabs from the Playwright MCP child server (workspace#434)
  pile up on display ``:99`` — visible in the ``/vnc`` viewer.
* The ``claude`` CLI's auto-update banner accumulates and never gets
  cleared (the binary upgrade requires a process restart).
* MCP children drift, file descriptors leak, memory grows.

A periodic recycle clears all of these in one shot. ``/clear`` between
tasks isn't enough — it tears down conversation context but the OS-level
process tree (claude → MCP node servers → Chromium subprocesses) stays
put.

What this rule does. For each registered, non-ghost, currently-idle
worker slot, compute how long it's been idle. If the idle window exceeds
``OTTO_WORKER_IDLE_RECYCLE_SECONDS`` (default 600s = 10 min), emit a
``RecycleIdleWorkerAction``. The apply layer does the actual kill +
respawn.

Idle signal. The slot has ``active_workers[slot] is None``. "Last
activity" is derived from:

1. ``panes[slot].last_claude_session_uuid`` → the JSONL file's mtime
   (set on ``clear_active_worker``, preserved across cooling and
   pending-verify transitions). This is exactly "when the last session
   in this pane stopped writing."
2. Fallback to ``panes[slot].registered_at`` for fresh panes that
   haven't been dispatched to yet — important because that's exactly
   the case where the *Auto-update failed* banner accumulates with
   nothing else clearing it.

If the JSONL file is named in state but missing from disk (log rotation,
manual cleanup), we fall back to ``registered_at`` rather than crash.

Dedup. ``panes[slot].last_recycled_at`` is set by the apply handler
after each successful recycle. The rule skips slots whose
``last_recycled_at`` is within the threshold ago — a time-based cooldown
that naturally rolls over on dispatch (the new active worker's
trajectory is governed by detect_stuck etc. instead).

Backend. Tmux only for v1. iTerm2 (laptop fallback) is no-op'd by gating
on ``backend_kind`` — workers there are short-lived sessions for outage
recovery, idle accumulation isn't a meaningful problem. Apply handler
also gates defensively in case a future call site bypasses this rule.

Throughput. Unlike ``dispatch_to_idle`` which caps at one action per
tick, this rule emits one action per qualifying slot. Recycle is
independent per-slot and cheap; spreading across ticks would only delay
cleanup.
"""
from __future__ import annotations

import datetime
from pathlib import Path

from otto.daemon.actions import RecycleIdleWorkerAction

WORKER_SLOTS = ("A", "B", "C")


def _parse_iso_to_epoch(ts: str) -> float | None:
    """Parse the ISO-8601 timestamps state.py writes (e.g. ``2026-04-30T12:34:56Z``).

    Returns POSIX epoch seconds, or ``None`` if the string can't be parsed.
    Tolerant of both ``+00:00`` and ``Z`` suffixes — state.py uses ``Z`` but
    we accept either to keep the rule robust to future format changes.
    """
    if not ts:
        return None
    try:
        # ``fromisoformat`` accepts ``+00:00`` natively; rewrite the ``Z`` shorthand
        # state.py emits before parsing.
        normalised = ts.replace("Z", "+00:00") if ts.endswith("Z") else ts
        return datetime.datetime.fromisoformat(normalised).timestamp()
    except (ValueError, TypeError):
        return None


def _last_activity_epoch(
    *, pane: dict, claude_dir: Path,
) -> float | None:
    """Compute the slot's last-activity time as a POSIX epoch.

    Order of preference:
    1. mtime of ``last_claude_session_uuid``'s JSONL (post-/clear or
       pending-verify boundary).
    2. ``registered_at`` parsed as ISO-8601 (fresh panes never dispatched).

    Returns ``None`` only if the pane record is too malformed to derive
    any signal — caller treats that as "skip this slot".
    """
    uuid = pane.get("last_claude_session_uuid")
    if uuid:
        jsonl = claude_dir / f"{uuid}.jsonl"
        try:
            return jsonl.stat().st_mtime
        except OSError:
            # File rotated/deleted — fall through to registered_at.
            pass
    return _parse_iso_to_epoch(pane.get("registered_at", ""))


def decide(
    *,
    state: dict,
    claude_dir: Path,
    idle_threshold_seconds: int,
    live_uuids: set[str],
    backend_kind: str | None,
    now: float | None = None,
) -> list[RecycleIdleWorkerAction]:
    """Return one ``RecycleIdleWorkerAction`` per slot that meets all of:

    * pane is registered AND visible to the backend (not ghost),
    * ``active_workers[slot] is None`` (truly idle, including not cooling
      / pending_verify since those keep the entry populated),
    * computed idle window > ``idle_threshold_seconds``,
    * not within the dedup cooldown window via ``last_recycled_at``,
    * backend is tmux (laptop iTerm2 backend is no-op'd here).

    Pure function — no side effects. The apply layer is responsible for
    the actual kill+respawn and for persisting ``last_recycled_at``.
    """
    if backend_kind != "tmux":
        # iTerm2 (laptop fallback) and missing-backend paths are a no-op
        # for v1. The recycle's value proposition (long-running daemon-
        # driven panes accumulating Chromium tabs and stale claude
        # binaries) doesn't apply to short-lived laptop sessions.
        return []

    if now is None:
        import time
        now = time.time()

    panes = state.get("panes", {}) or {}
    active = state.get("active_workers", {}) or {}

    actions: list[RecycleIdleWorkerAction] = []

    for slot in WORKER_SLOTS:
        pane = panes.get(slot)
        if pane is None:
            continue
        if pane.get("iterm_session_uuid") not in live_uuids:
            # Ghost — let detect_ghost handle it. Recycling a pane that
            # doesn't exist in tmux would just fail at apply time.
            continue
        if active.get(slot) is not None:
            # Busy (in-progress, cooling, or pending-verify). Recycling
            # an active worker would interrupt real work — never do
            # this, regardless of how stale the JSONL looks.
            continue

        last_recycled_epoch = _parse_iso_to_epoch(pane.get("last_recycled_at", ""))
        if last_recycled_epoch is not None:
            since_recycle = now - last_recycled_epoch
            if since_recycle < idle_threshold_seconds:
                # Cooldown active — we just recycled this slot, give it
                # at least one threshold window before considering again.
                continue

        last_activity = _last_activity_epoch(pane=pane, claude_dir=claude_dir)
        if last_activity is None:
            # Pane record too malformed to derive a signal — skip rather
            # than recycle blindly.
            continue

        idle_seconds = now - last_activity
        if idle_seconds < idle_threshold_seconds:
            continue

        actions.append(RecycleIdleWorkerAction(
            slot=slot,
            idle_seconds=int(idle_seconds),
        ))

    return actions
