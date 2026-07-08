"""Rule: emit a Web Push heartbeat probe at most once per ``interval``.

Workspace#863 (decomposed from workspace#744 root cause #6). The
control-plane heartbeat (workspace#213) publishes JSON to the otto web
UI every tick, but does NOT touch Alice's Web Push subscription. If
the subscription has silently lapsed, expired, or his device
unsubscribed, the daemon's silence on real alerts is no longer a
meaningful signal of health — both "everything is fine" and "the push
channel is dead" look identical from Alice's side.

The fix is a periodic probe push (default every 8h) that carries
zero-action content — its existence is the signal. If 9+ hours pass
with no heartbeat arriving on Alice's device, the subscription is
dead. The cadence is sparse enough that Alice can mentally check
("did I get my morning/evening otto heartbeat?") without it becoming
notification noise.

Pure-function decide() — no side effects. Caller persists the
returned ``current_last_emitted_ts`` in the journal for the next
tick's interval check.
"""
from __future__ import annotations

import datetime
import time

from otto.daemon.actions import WfmHeartbeatProbeAction


WORKER_SLOTS = ("A", "B", "C")


def _format_uptime(seconds: float) -> str:
    """Convert seconds to a compact human label like ``"4d 16h"`` or ``"3h 12m"``."""
    seconds = max(0, int(seconds))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def _panes_summary(state: dict) -> str:
    """Compact ``A:idle B:#234 C:idle`` rendering of pane status."""
    active = state.get("active_workers", {}) or {}
    parts: list[str] = []
    for slot in WORKER_SLOTS:
        worker = active.get(slot)
        if worker is None:
            parts.append(f"{slot}:idle")
        elif worker.get("issue_num"):
            parts.append(f"{slot}:#{worker['issue_num']}")
        else:
            parts.append(f"{slot}:active")
    return " ".join(parts)


def _hour_bucket(ts: float) -> str:
    """Timestamp bucket used as the dedup fingerprint."""
    dt = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
    return dt.strftime("heartbeat-%Y-%m-%dT%H")


def decide(
    *,
    state: dict,
    queue_depth: int,
    daemon_started_ts: float,
    previously_last_emitted_ts: float | None,
    interval_seconds: int,
    now: float | None = None,
) -> tuple[list[WfmHeartbeatProbeAction], float | None]:
    """Returns ``(actions, current_last_emitted_ts)``.

    Emits at most one ``WfmHeartbeatProbeAction`` per call. The trigger
    is ``elapsed_since_last_emission >= interval_seconds``, where
    ``elapsed_since_last_emission`` is measured from ``previously_last_emitted_ts``
    if non-None, else from ``daemon_started_ts``. This means a cold
    daemon does NOT emit on its first tick — the first heartbeat
    arrives one ``interval_seconds`` after process start. (Pre-fix,
    cold-start emitted immediately, which surprised every fixture-based
    test in the suite that didn't expect a probe action.)

    ``current_last_emitted_ts`` is the timestamp the caller persists for
    next tick's interval check — equal to ``now`` if we emitted, or the
    incoming ``previously_last_emitted_ts`` otherwise.
    """
    now = now if now is not None else time.time()

    baseline = (
        previously_last_emitted_ts
        if previously_last_emitted_ts is not None
        else daemon_started_ts
    )
    elapsed = now - baseline
    if elapsed < interval_seconds:
        return [], previously_last_emitted_ts

    action = WfmHeartbeatProbeAction(
        panes_summary=_panes_summary(state),
        queue_depth=queue_depth,
        uptime_label=_format_uptime(now - daemon_started_ts),
        fingerprint=_hour_bucket(now),
    )
    return [action], now
