"""Rule: non-idle, non-manual, non-ghost slot whose transcript is silent past threshold.

Fingerprint dedup (issue #122): emits a Pushbullet action ONCE per
``(slot, issue_num)`` stuck event. Subsequent identical-fingerprint ticks log
nothing and the rule short-circuits at the dedup gate. The fingerprint is
naturally reset by:

- ``active_workers[slot]`` clearing (slot release / PR merge),
- a different issue landing on the slot,
- the worker emitting any text (transcript mtime moves, ``silent_for`` drops
  back below threshold, fingerprint drops out of the persisted ``stuck_panes``
  set on the *next* tick — so a re-stuck event after recovery pushes again).
"""
from __future__ import annotations

import time
from pathlib import Path

from otto.daemon.actions import StuckPushbulletAction

WORKER_SLOTS = ("A", "B", "C")


def stuck_fingerprint(slot: str, issue_num: int) -> str:
    return f"{slot}:{issue_num}"


def decide(
    *,
    state: dict,
    claude_dir: Path,
    threshold_minutes: int,
    live_uuids: set[str],
    previously_stuck: set[str] | None = None,
    awaiting_review_slots: set[str] | None = None,
    rate_limited_slots: set[str] | None = None,
) -> tuple[list[StuckPushbulletAction], set[str]]:
    """Returns ``(new_actions, current_stuck_fingerprints)``.

    Mirrors ``detect_ghost.decide`` semantics: ``current_stuck_fingerprints``
    is what's stuck right now; tick.py persists it as ``stuck_panes`` in the
    next journal entry, which becomes ``previously_stuck`` on the following
    tick. Slots that stop being stuck drop out automatically.

    workspace#207 — ``awaiting_review_slots`` is the set of slots whose
    workers are intentionally idle at an autonomy checkpoint (paused for
    PR review or plan review). Those slots are exempt: they neither emit a
    Pushbullet nor enter the ``current_stuck`` set, so the moment a worker
    resumes (e.g. after Alice's `/approve`) it goes through the normal
    silent-transcript path with a fresh fingerprint. tick.py is responsible
    for computing the set from active_workers × issue labels.

    workspace#615 — ``rate_limited_slots`` is the set of slots paused at a
    Claude rate-limit cooldown (per ``detect_rate_limit``). Same exemption
    mechanism as ``awaiting_review_slots``: a rate-limited worker IS silent
    (the JSONL transcript stops mid-tool-use when Claude returns 429), so
    without this filter we'd push the generic "stuck worker" alert seconds
    before the rate-limit-pause action lands. The skip is symmetric — the
    slot neither emits a Pushbullet nor enters ``current_stuck``, so once
    the pause clears the slot re-engages normally.
    """
    previously_stuck = previously_stuck or set()
    awaiting_review_slots = awaiting_review_slots or set()
    rate_limited_slots = rate_limited_slots or set()
    actions_out: list[StuckPushbulletAction] = []
    current_stuck: set[str] = set()
    panes = state.get("panes", {})
    active = state.get("active_workers", {})
    threshold_seconds = threshold_minutes * 60
    now = time.time()
    for slot in WORKER_SLOTS:
        if slot not in panes:
            continue
        if panes[slot].get("iterm_session_uuid") not in live_uuids:
            continue  # ghost — skip; ghost rule handles it
        worker = active.get(slot)
        if worker is None:
            continue  # idle
        if worker.get("manual"):
            continue  # operator-driven; daemon stays out
        if slot in awaiting_review_slots:
            continue  # workspace#207 — paused at an autonomy checkpoint
        if slot in rate_limited_slots:
            continue  # workspace#615 — paused at a Claude rate-limit boundary
        uuid = worker.get("claude_session_uuid")
        if not uuid:
            continue  # session not yet captured (just dispatched)
        transcript = claude_dir / f"{uuid}.jsonl"
        if not transcript.exists():
            continue
        silent_for = now - transcript.stat().st_mtime
        if silent_for < threshold_seconds:
            continue
        fp = stuck_fingerprint(slot, worker["issue_num"])
        current_stuck.add(fp)
        if fp in previously_stuck:
            continue  # already alerted on this stuck event
        actions_out.append(StuckPushbulletAction(
            slot=slot,
            issue_num=worker["issue_num"],
            silent_minutes=int(silent_for / 60),
            fingerprint=fp,
        ))
    return actions_out, current_stuck
