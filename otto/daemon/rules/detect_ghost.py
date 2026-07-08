"""Rule: registered pane no longer in live UUID set.

Pushbullet ONCE per slot when transitioning to ghost AND the slot has a
non-null `active_workers` entry. Returns the current ghost set so the caller
persists it across ticks for transition tracking.
"""
from __future__ import annotations

from otto.daemon.actions import GhostPushbulletAction

WORKER_SLOTS = ("A", "B", "C")


def decide(
    *,
    state: dict,
    live_uuids: set[str],
    previously_ghost: set[str],
) -> tuple[list[GhostPushbulletAction], set[str]]:
    """Returns (new actions, current ghost set)."""
    panes = state.get("panes", {})
    active = state.get("active_workers", {})
    current_ghosts: set[str] = set()
    new_actions: list[GhostPushbulletAction] = []
    for slot in WORKER_SLOTS:
        if slot not in panes:
            continue
        if panes[slot].get("iterm_session_uuid") in live_uuids:
            continue  # live
        current_ghosts.add(slot)
        if slot in previously_ghost:
            continue  # already alerted on this transition
        worker = active.get(slot)
        if worker is None:
            continue  # idle ghost — track but don't ping
        new_actions.append(GhostPushbulletAction(slot=slot, issue_num=worker["issue_num"]))
    return new_actions, current_ghosts
