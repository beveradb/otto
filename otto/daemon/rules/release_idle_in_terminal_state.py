"""Rule: free a worker slot whose tracking issue is OPEN but in a
*terminal* worker state (workspace#1222).

Companion to ``release_closed_slot`` (workspace#1119). That rule fires
when the bound issue is CLOSED — settled forever — so the slot can be
released without any time gate. This rule covers the complementary
stagnation pattern: the issue is still OPEN but its label set says
the worker has finished its turn, and the worker's JSONL has been
idle past a threshold.

Terminal states (the trio the issue brief calls out):

* ``wfm:state:awaiting-input`` — worker paused waiting on Alice (review
  checkpoint per workspace#1120, or ``otto task needs_input``).
* ``wfm:state:triage-blocked`` — worker filed clarifying questions and
  exited; the issue is parked until Alice replies.
* ``wfm:state:done`` — ``otto complete`` ran but the issue is still
  OPEN (race between label flip and ``gh issue close``, or the close
  step failed). Normally short-lived; we backstop it anyway.

In all three states the worker has structurally finished its turn but
``state.active_workers[slot]`` may still be populated:

* The worker process died / was killed between writing the GH label
  and clearing ``active_workers``.
* The workspace#1120 self-release recipe ran ``gh issue edit`` but the
  ``otto release --force`` step never ran (panic, classifier block).
* ``otto complete`` set the label but ``set_cooling`` → ``pending_verify``
  → ``clear_active_worker`` stalled mid-chain.

Without intervention the slot dangles until the next manual ``otto
release --force``. The 2026-05-20 overnight monitor session burned
~8 manual force-releases for exactly this pattern.

Idle signal. We use the same JSONL mtime measurement as
``recycle_idle``: ``panes[slot].last_claude_session_uuid`` resolves to
a JSONL file under ``claude_dir`` whose mtime is "when the slot last
wrote a chat turn." Fresh panes without that field fall back to
``panes[slot].registered_at``. A slot that is currently *polling*
(e.g. a plan-review-required worker checking for ``/approve``) writes
to JSONL on each Claude turn, so an actively polling worker will NOT
cross the threshold. False positives that catch a still-polling
worker are harmless: ``apply`` calls ``archive_and_clear`` which ends
the worker session cleanly; ``re_triage`` re-routes the issue back
to backlog when ``/approve`` arrives later.

Caller-prefetched ``terminal_state_info``. Pure-function contract: the
caller (``tick.py``) extends the existing ``release_closed_slot``
issue-view loop to also fetch ``labels``, then builds the map
``{issue_num: terminal_label}`` only for issues whose state is OPEN
AND whose labels include one of the three wfm:state:* terminal
labels. Issues that fail lookup are simply absent from the map — the
rule reads "issue_num not present" as "do nothing", giving us the
fail-safe retry-on-next-tick behaviour with no special-casing in the
rule.

Threshold. ``OTTO_TERMINAL_STATE_IDLE_RELEASE_SECONDS`` (default 300s
= 5min). Issue brief calls out ">5min" explicitly; env override lets
operators raise the bar if false positives prove problematic.
"""
from __future__ import annotations

import datetime
from pathlib import Path

from otto.daemon.actions import ReleaseIdleInTerminalStateAction

WORKER_SLOTS = ("A", "B", "C")


def _parse_iso_to_epoch(ts: str) -> float | None:
    """Parse an ISO-8601 timestamp to POSIX epoch.

    Accepts both ``+00:00`` and ``Z`` suffixes. Returns ``None`` on
    parse failure so callers can treat malformed input as "no signal."
    """
    if not ts:
        return None
    try:
        normalised = ts.replace("Z", "+00:00") if ts.endswith("Z") else ts
        return datetime.datetime.fromisoformat(normalised).timestamp()
    except (ValueError, TypeError):
        return None


def _last_activity_epoch(*, pane: dict, claude_dir: Path) -> float | None:
    """Same shape as ``recycle_idle._last_activity_epoch``.

    Order of preference:
      1. mtime of ``last_claude_session_uuid``'s JSONL file.
      2. ``registered_at`` parsed as ISO-8601 (fresh panes that have
         never been dispatched to yet).

    Returns ``None`` only when neither signal is available — caller
    treats that as "skip this slot rather than release blindly."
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
    terminal_state_info: dict[int, str],
    idle_threshold_seconds: int,
    now: float | None = None,
) -> list[ReleaseIdleInTerminalStateAction]:
    """Pure-function rule. Returns one action per slot whose
    ``active_workers[slot]["issue_num"]`` appears in
    ``terminal_state_info`` AND whose JSONL has been idle for
    at least ``idle_threshold_seconds``.

    Args:
        state: ``otto.state.load()`` snapshot. Reads ``active_workers``
            and ``panes``.
        claude_dir: location of ``<uuid>.jsonl`` chat transcripts —
            ``config.CLAUDE_PROJECT_DIR`` in production.
        terminal_state_info: ``{issue_num: terminal_label}``, populated
            by the caller from a ``gh.issue_view`` lookup. Only
            contains issues confirmed OPEN with one of the three
            terminal labels. Closed issues, lookup failures, and
            non-terminal labels are absent.
        idle_threshold_seconds: minimum JSONL idle window before a
            slot is released. Sourced from
            ``config.terminal_state_idle_release_seconds()`` in
            production.
        now: POSIX epoch seconds, defaults to ``time.time()``. Tests
            pin this for deterministic ``idle_seconds`` values.

    Returns: ``list[ReleaseIdleInTerminalStateAction]`` sorted by
    slot (apply runs in stable order).
    """
    if now is None:
        import time as _time
        now = _time.time()

    panes = state.get("panes") or {}
    active = state.get("active_workers") or {}
    actions: list[ReleaseIdleInTerminalStateAction] = []

    for slot in WORKER_SLOTS:
        worker = active.get(slot)
        if worker is None:
            continue
        try:
            issue_num = int(worker.get("issue_num"))
        except (TypeError, ValueError):
            continue  # malformed entry — skip defensively

        terminal_label = terminal_state_info.get(issue_num)
        if terminal_label is None:
            continue  # issue is closed, open-non-terminal, or lookup failed

        pane = panes.get(slot)
        if pane is None:
            continue  # no pane record → no idle signal to compute

        last_activity = _last_activity_epoch(pane=pane, claude_dir=claude_dir)
        if last_activity is None:
            continue  # malformed pane — skip rather than release blindly

        idle_seconds = int(now - last_activity)
        if idle_seconds < idle_threshold_seconds:
            continue

        actions.append(ReleaseIdleInTerminalStateAction(
            slot=slot,
            issue_num=issue_num,
            terminal_label=terminal_label,
            idle_seconds=max(0, idle_seconds),
        ))

    return actions
