"""Rule: wfm-auto-update has been bailing repeatedly without a successful deploy.

Workspace#766 — analogue of detect_silent_starvation (workspace#704) for
the deploy side. ``wfm-auto-update.timer`` fires every 60s; on a healthy
VM each firing either redeploys (origin moved) or no-ops silently
(HEAD == origin/main). A ``result="bailed"`` event in ``runtime/log.jsonl``
means the script declined to even fetch — historically because of a
dirty tree.

Reference incident: 2026-05-02 — auto-update was wedged for ~4h on
untracked sibling worktree dirs. ~10 PRs merged un-deployed before the
wedge was noticed manually. Pre-fix the bail wasn't logged at all, and
even after we started logging it the daemon needed an explicit rule to
turn the bail-event stream into a single user-actionable Pushbullet.

Trigger predicate (all must hold):

1. The most recent ``threshold_consecutive_bails`` (default 3) events
   with ``cmd == "vm.auto_update"`` in ``log.jsonl`` all have
   ``result == "bailed"``.
2. None of those bails was intervened by a ``result == "deployed"``.

Dedup fingerprint: ``reason`` of the most recent bail (e.g. ``"tracked_diff"``).
Same reason re-bailing doesn't re-push; a new reason re-pushes immediately
(in case e.g. a fresh tracked-file edit appears while the previous wedge
is still being investigated).

Reset: the moment a ``result="deployed"`` event lands in the recent
window, the fingerprint resets to ``None`` so a future re-bail sequence
fires fresh.
"""
from __future__ import annotations

import json
from collections import deque
from pathlib import Path

from otto.daemon.actions import AutoUpdateWedgePushAction


def _read_recent_auto_update_events(log_path: Path, limit: int) -> list[dict]:
    """Return the most-recent ``limit`` ``vm.auto_update`` events from log.jsonl.

    Reverse-chronological order (most recent first). Tolerates a missing
    file, malformed JSON lines, and missing fields. Uses ``deque(maxlen=)``
    so the memory footprint is bounded regardless of file size.
    """
    if not log_path.exists():
        return []
    matched: deque[dict] = deque(maxlen=limit)
    with log_path.open() as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if entry.get("cmd") == "vm.auto_update":
                matched.append(entry)
    return list(reversed(matched))


def decide(
    *,
    log_path: Path,
    threshold_consecutive_bails: int = 3,
    previously_pushed_fingerprint: str | None = None,
) -> tuple[list[AutoUpdateWedgePushAction], str | None]:
    """Returns ``(actions, current_pushed_fingerprint)``.

    The returned fingerprint replaces the journal's stored value next tick
    so re-pushes are gated by reason changes only.
    """
    recent = _read_recent_auto_update_events(log_path, threshold_consecutive_bails)
    if len(recent) < threshold_consecutive_bails:
        # Not enough vm.auto_update history to judge — could be a fresh
        # deployment or the timer hasn't fired enough times yet. Hold
        # whatever fingerprint we had so a previously-pushed wedge that
        # spans a daemon restart doesn't re-push on the first tick.
        return [], previously_pushed_fingerprint

    # ANY deploy in the recent window means we're not wedged. Reset.
    if any(e.get("result") == "deployed" for e in recent):
        return [], None

    # Confirm all recent events are bailed. (Other result values, e.g. a
    # future "errored" state, shouldn't auto-fire this rule.)
    if not all(e.get("result") == "bailed" for e in recent):
        return [], previously_pushed_fingerprint

    last = recent[0]
    reason = (last.get("args") or {}).get("reason") or "unknown"
    fingerprint = reason
    if fingerprint == previously_pushed_fingerprint:
        # Same reason as our last push — silent (dedup gate).
        return [], previously_pushed_fingerprint

    consecutive_bails = sum(1 for e in recent if e.get("result") == "bailed")
    action = AutoUpdateWedgePushAction(
        consecutive_bails=consecutive_bails,
        reason=reason,
        last_bail_ts=last.get("ts", ""),
    )
    return [action], fingerprint
