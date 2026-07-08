"""Rule: auto-resume previously rate-limit-paused slots once the window has elapsed.

Workspace#615. Counterpart to ``detect_rate_limit``. Each tick, for any
slot whose ``state.panes[slot].rate_limit_paused_at`` is set:

  1. If now - paused_at < ``reset_minutes`` * 60 → keep paused (no action).
  2. If the rate-limit signal is STILL visible in the pane → keep paused
     (do not emit a resume; the next tick re-checks). This is the critical
     safety gate — without it we'd remove the label and re-dispatch into
     a still-rate-limited claude session, which would immediately re-trip
     detect_rate_limit and Pushbullet-spam.
  3. Otherwise emit a ``RateLimitResumeAction``. The apply layer:
       - removes ``wfm:rate-limit-pause`` label;
       - clears ``state.panes[slot].rate_limit_paused_at``;
       - logs a ``rate_limit_resume`` journal entry.

Runs LATE in the tick (after dispatch_to_idle) so a freshly-resumed slot
is picked up on the NEXT tick rather than the same one — keeps the per-
tick action graph easy to reason about.

Pure ``decide()`` — only side effect is ``backend.read_contents`` for the
signal re-check, which is read-only.
"""
from __future__ import annotations

import time
from datetime import datetime

from otto import pane_content, safe_prompts
from otto.backends.base import PaneBackend
from otto.daemon.actions import RateLimitResumeAction

WORKER_SLOTS = ("A", "B", "C")


def _parse_paused_at(raw: str | None) -> float | None:
    """Parse the ISO-8601 ``rate_limit_paused_at`` into an epoch seconds.

    Tolerant of ``Z`` suffix and missing timezone (assumes UTC). Returns
    ``None`` on unparseable input — caller treats that as "no pause" so
    a corrupt record self-heals on the next tick rather than wedging.
    """
    if not raw or not isinstance(raw, str):
        return None
    try:
        iso = raw.replace("Z", "+00:00")
        return datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return None


def decide(
    *,
    state: dict,
    backend: PaneBackend | None,
    catalog: safe_prompts.Catalog,
    live_uuids: set[str],
    reset_minutes: int,
    now: float | None = None,
) -> list[RateLimitResumeAction]:
    """Returns the list of resume actions to emit this tick.

    A slot can be resumed even if it has gone idle since the pause —
    we still clear the label so the issue is dispatchable again. We
    inspect the pane only when an active worker is present and a backend
    is available; if we can't read the pane, we err on the side of NOT
    resuming (false-positive resume = re-Pushbullet spam; false-positive
    hold = one extra ~60s wait).
    """
    actions: list[RateLimitResumeAction] = []
    panes = state.get("panes", {}) or {}
    active = state.get("active_workers", {}) or {}
    ts_now = now if now is not None else time.time()
    reset_seconds = reset_minutes * 60

    for slot in WORKER_SLOTS:
        pane = panes.get(slot) or {}
        paused_at_raw = pane.get("rate_limit_paused_at")
        if not paused_at_raw:
            continue
        paused_at_ts = _parse_paused_at(paused_at_raw)
        if paused_at_ts is None:
            # Corrupt record — emit resume so apply clears it cleanly.
            paused_at_ts = ts_now - reset_seconds
        elapsed = ts_now - paused_at_ts
        if elapsed < reset_seconds:
            continue  # still inside the cooldown window

        # Cooldown elapsed. Re-check the pane signal — only resume if gone.
        worker = active.get(slot)
        issue_num = int(
            pane.get("rate_limit_paused_issue")
            or (worker or {}).get("issue_num")
            or 0
        )
        if backend is not None and worker is not None:
            iterm_uuid = pane.get("iterm_session_uuid")
            if iterm_uuid in live_uuids:
                try:
                    pane_text = backend.read_contents(iterm_uuid)
                except Exception:
                    pane_text = None
                if isinstance(pane_text, str):
                    c = pane_content.classify(pane_text, catalog=catalog)
                    if c.kind == pane_content.BlockKind.CLAUDE_RATE_LIMIT:
                        # Signal still present — extend the pause silently.
                        continue

        actions.append(RateLimitResumeAction(
            slot=slot,
            issue_num=issue_num,
            paused_for_s=int(max(0, elapsed)),
            signal_clear_method="auto-resume",
        ))

    return actions
