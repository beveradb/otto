"""Rule: above-threshold worker pane at a stable boundary → CheckpointAction.

Issue #70. Cap: at most one CheckpointAction per tick — multiple over-threshold
panes rotate across consecutive ticks, mirroring dispatch_to_idle's policy.
We pick the most-overloaded pane first.

Why we wait for ``idle`` / ``awaiting-input``: injecting a checkpoint prompt
mid-tool-use interleaves with the pending tool round-trip and can garble the
conversation. Stable boundaries are roughly one tick apart on heavy tasks, so
the bounded delay is acceptable. If a pane stays ``running`` indefinitely
above threshold, the existing stuck-detection rule eventually Pushbullets
Alice — that's the right escalation for a stuck pane, not a context one.
"""
from __future__ import annotations

from otto.context import ContextReading
from otto.daemon.actions import CheckpointAction
from otto.pane_state import PaneState

WORKER_SLOTS = ("A", "B", "C")
_STABLE_STATES = ("idle", "awaiting-input")


def decide(
    *,
    state: dict,
    ctx_readings: dict[str, ContextReading | None],
    pane_states: dict[str, PaneState],
    live_uuids: set[str],
    threshold_pct: int,
) -> list[CheckpointAction]:
    panes = state.get("panes", {})
    active = state.get("active_workers", {})
    candidates: list[tuple[float, str, int]] = []

    for slot in WORKER_SLOTS:
        if slot not in panes:
            continue
        # Skip ghosts — let the ghost rule handle them.
        if panes[slot].get("iterm_session_uuid") not in live_uuids:
            continue

        worker = active.get(slot)
        if worker is None:
            continue
        if worker.get("manual"):
            continue

        reading = ctx_readings.get(slot)
        if reading is None:
            continue
        if reading.pct <= threshold_pct:
            # Strict greater-than: matches ``context.is_above_threshold``.
            continue

        ps = pane_states.get(slot)
        if ps is None or ps.name not in _STABLE_STATES:
            continue

        candidates.append((reading.pct, slot, worker.get("issue_num", 0)))

    if not candidates:
        return []

    # Most-overloaded first; deterministic tiebreak on slot name.
    candidates.sort(key=lambda c: (-c[0], c[1]))
    _pct, slot, issue_num = candidates[0]
    return [CheckpointAction(slot=slot, issue_num=issue_num)]
