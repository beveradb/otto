"""Rule: open backlog issues exist but the daemon's in-scope view is empty.

Workspace#704 — self-correction counterpart to workspace#703. The daemon
treats ``queue_depth: 0`` as 'all caught up.' That's only true when the
daemon's filtered view of the queue matches the actual GitHub backlog.
When a label-migration miss (or any other filter mismatch) makes open
backlog issues invisible to the in-scope filter, the daemon stays
silent — workers idle, escalations pile up, no Pushbullet, no log
warning. Reference incident: 4 worker-escalations sat unpicked for
~16h while ``queue_depth: 0`` was reported on every tick.

Trigger predicate (all four must hold):

1. ``total_open_backlog_count > 0`` — the un-filtered backlog has at
   least one open ``wfm:state:backlog`` issue across all assignees.
2. ``in_scope_count == 0`` — the daemon's filtered view is empty.
3. At least one idle, non-ghost, non-manual worker slot exists.
4. The above three have held for >= ``threshold_ticks`` (default 5)
   consecutive ticks.

Dedup: once we push for ``(in_scope_count, total_open_backlog_count)``,
we won't push again until the fingerprint changes. The 5-tick debounce
is the *initial* gate (prevents jumpy alerts during the brief window
when an issue has just been transitioned to backlog and the daemon
hasn't re-fetched yet); past the threshold the dedup is purely on
fingerprint, so e.g. a fifth escalation landing while we're already
starved (numbers go 4 → 5) re-fires immediately with the new info.

When the predicate breaks (e.g. someone re-labels the escalations and
the in-scope view goes 0 → 4), we reset both ``consecutive_ticks``
and ``pushed_fingerprint`` to None — so a future re-starvation can
push for the same numbers again.
"""
from __future__ import annotations

from otto.daemon.actions import SilentStarvationPushAction

WORKER_SLOTS = ("A", "B", "C")


def _idle_slot_count(state: dict, live_uuids: set[str]) -> int:
    """Count slots that are registered, non-ghost, and not currently
    running a worker (manual or otherwise). Same definition of 'idle'
    used by ``dispatch_to_idle.decide`` so the two rules agree on
    whether a slot is dispatchable.
    """
    panes = state.get("panes", {})
    active = state.get("active_workers", {})
    count = 0
    for slot in WORKER_SLOTS:
        if slot not in panes:
            continue
        if panes[slot].get("iterm_session_uuid") not in live_uuids:
            continue  # ghost
        if active.get(slot) is not None:
            continue  # busy (manual or normal)
        count += 1
    return count


def decide(
    *,
    state: dict,
    live_uuids: set[str],
    in_scope_count: int,
    total_open_backlog_count: int,
    previous_consecutive_ticks: int,
    previously_pushed_fingerprint: tuple[int, int] | None,
    threshold_ticks: int = 5,
) -> tuple[
    list[SilentStarvationPushAction],
    int,
    tuple[int, int] | None,
]:
    """Returns ``(actions, current_consecutive_ticks, current_pushed_fingerprint)``.

    ``current_consecutive_ticks`` is the new run length to persist for the
    next tick; ``current_pushed_fingerprint`` is the most-recent fingerprint
    we've already pushed for, used to dedup subsequent ticks.
    """
    idle_count = _idle_slot_count(state, live_uuids)
    predicate_met = (
        total_open_backlog_count > 0
        and in_scope_count == 0
        and idle_count > 0
    )
    if not predicate_met:
        # Reset both counter and pushed-fingerprint. The fingerprint reset
        # is what allows a recovered-then-starved system to fire again
        # later (test_starvation_resumes_after_break_starts_fresh_window).
        return [], 0, None

    new_ticks = previous_consecutive_ticks + 1
    if new_ticks < threshold_ticks:
        # Debouncing — predicate true but not yet long enough.
        return [], new_ticks, previously_pushed_fingerprint

    fingerprint = (in_scope_count, total_open_backlog_count)
    if fingerprint == previously_pushed_fingerprint:
        # Same numbers as last push — silent (dedup gate).
        return [], new_ticks, previously_pushed_fingerprint

    action = SilentStarvationPushAction(
        in_scope_count=in_scope_count,
        total_open_backlog_count=total_open_backlog_count,
        consecutive_ticks=new_ticks,
    )
    return [action], new_ticks, fingerprint
