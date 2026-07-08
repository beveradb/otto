"""otto push — audit-log + Web Push fan-out site (workspace#298, workspace#332).

Pushbullet was ripped out 2026-04-28 (workspace#298). Every call site
still emits an audit-log entry; the workspace#332 web-push fan-out then
delivers the notification to Alice's phone via the otto web UI's Service
Worker. The audit-log entry is the source of truth for forensics;
fan-out is a best-effort second step (failures are logged as a separate
``fanout-failed`` audit entry but never raise to the call site).

Why a shim and not a deletion: ~6 call sites pass ``PushReason`` as a
keyword-only arg to gate human-input-required vs. transient self-heals.
Keeping the function signature unchanged means the daemon, escalate-prompt,
verify-completion, checkpoint, archive, and ``otto push`` CLI continue to
work without per-site edits — and the web-push fan-out only runs for the
non-transient cases.

Workspace#166: every call site declares a ``PushReason``. The principle —
human-input-required vs. transient — is preserved end-to-end:
``TRANSIENT_NO_PUSH`` writes ``result="suppressed-transient"`` and the
fan-out is skipped; everything else writes ``result="audit-log-only"``
and triggers fan-out.

See ``docs/archive/2026-04-27-wfm-pushbullet-audit.plan.md`` for the
audit table and per-site classifications.
"""
from __future__ import annotations

import datetime
import json
import sys
from enum import Enum

from otto import log, web_push


# Workspace#446: dedup window for push.fanout entries. When every fanout
# attempt fails (delivered=0, failed>0), the system is degraded — we want
# one ``push-system-degraded`` entry per fingerprint+window, not one per
# attempt. 30 min is short enough to re-surface ongoing breakage on the
# next manager check-in tick but long enough to silence the per-tick spam
# that motivated this fix (51 identical lines in 18h pre-fix).
PUSH_DEGRADED_DEDUP_WINDOW_SECONDS = 1800.0


class PushReason(Enum):
    """Why a push site is firing — required at every call site (workspace#166)."""

    # Needs a human decision/action; no daemon-tick retry can move it forward.
    HUMAN_INPUT_REQUIRED = "human-input-required"

    # Site has its own retry+backoff loop and pushes only after the budget
    # is exhausted (e.g. verify-completion at max_attempts, archive after
    # all gcloud retries failed).
    RESILIENT_FAILURE_AFTER_RETRIES = "resilient-failure-after-retries"

    # Self-heals on the next daemon tick or dispatch. Routes to the audit
    # log and returns without firing — the call site is recorded for
    # forensics but Alice's phone stays quiet.
    TRANSIENT_NO_PUSH = "transient-no-push"

    # Workspace#863. Periodic heartbeat probe (default every 8h) that
    # fans out exactly so Alice can confirm his Web Push subscription
    # is alive end-to-end. If a heartbeat fails to arrive within
    # ~9h, the subscription is dead (or his device unsubscribed
    # silently) and the daemon's silence on real alerts is no longer
    # a meaningful signal of health. No action required — the message
    # is the signal.
    HEARTBEAT_PROBE = "heartbeat-probe"


class PushError(RuntimeError):
    """Kept for call-site compatibility; the audit-log shim never raises it.

    Pre-#298 the Pushbullet API path could fail with PushError on auth /
    HTTP errors. The shim has no network call, so call sites that catch
    PushError continue to compile/run but never trigger.
    """


def _recent_journal_match(
    *, cmd: str, result: str, args_match: dict, window_s: float,
) -> bool:
    """Workspace#446. Return True iff the journal already has an entry with
    the same ``cmd``, ``result``, and matching ``args`` within ``window_s``
    seconds. Used to dedup ``push-system-degraded`` so 50 identical
    failures collapse to one signal in the manager check-in tail.

    Tail-reads the last 64 KB / 200 lines, same envelope as the analogous
    helpers in ``escalate_prompt`` — bounded I/O regardless of journal size.
    """
    if not log.LOG_PATH.exists():
        return False
    cutoff = datetime.datetime.now(datetime.timezone.utc).timestamp() - window_s
    try:
        with log.LOG_PATH.open("rb") as f:
            try:
                f.seek(-64 * 1024, 2)
            except OSError:
                f.seek(0)
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return False
    for line in data.splitlines()[-200:]:
        line = line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("cmd") != cmd or entry.get("result") != result:
            continue
        ts_str = entry.get("ts", "")
        try:
            ts = datetime.datetime.fromisoformat(
                ts_str.replace("Z", "+00:00"),
            ).timestamp()
        except (TypeError, ValueError):
            continue
        if ts < cutoff:
            continue
        entry_args = entry.get("args") or {}
        if all(entry_args.get(k) == v for k, v in args_match.items()):
            return True
    return False


def push(
    *,
    message: str,
    title: str = "Otto Input Needed",
    by_pane: str = "manager",
    reason: PushReason,
) -> None:
    """Record a would-be notification to the audit log.

    Until web push lands (follow-up to workspace#298), every call site
    here is a no-op delivery — the entry lands in ``runtime/log.jsonl``
    for forensics and that's it. ``TRANSIENT_NO_PUSH`` is distinguished
    by ``result="suppressed-transient"`` so the workspace#166 classification
    is preserved for the eventual web-push fan-out; everything else writes
    ``result="audit-log-only"``.

    ``reason`` is keyword-only and required (no default) so adding a new
    push site without one is a TypeError at import time.
    """
    if reason is PushReason.TRANSIENT_NO_PUSH:
        log.append(
            cmd="push",
            args={
                "title": title,
                "msg_len": len(message),
                "reason": reason.value,
            },
            result="suppressed-transient",
            by_pane=by_pane,
        )
        return

    log.append(
        cmd="push",
        args={
            "title": title,
            "message": message,
            "reason": reason.value,
        },
        result="audit-log-only",
        by_pane=by_pane,
    )
    print(f"[push→audit-log-only] {title}: {message[:200]}", file=sys.stderr)

    # Web Push fan-out (workspace#332). Best-effort: failures land in the
    # audit log as a separate ``fanout-failed`` entry but never raise to
    # the call site — every push site has the audit-log entry above as its
    # forensic record, and the daemon's stuck/ghost detection rules retry
    # naturally on the next tick if delivery fails.
    try:
        result = web_push.fanout(
            title=title,
            body=message,
            reason=reason.value,
            by_pane=by_pane,
        )
        if result.attempted and (result.failed or result.pruned_410 or result.skipped_disabled):
            # Workspace#446: when every attempt fails (delivered=0,
            # failed>0), the system is degraded — typically a misconfig
            # (bad VAPID key, auth misrouted, etc.). Surface this as a
            # distinct ``push-system-degraded`` entry instead of one
            # ``fanout-summary`` per attempt, so the manager check-in tail
            # sees a single signal instead of dozens of identical lines.
            # Only the first occurrence per (args fingerprint, window) is
            # logged; repeats suppress until the fingerprint flips (some
            # pushes start succeeding, or the failure mix changes).
            fanout_dict = result.to_dict()
            is_total_failure = (
                result.attempted > 0
                and result.delivered == 0
                and result.failed > 0
            )
            entry_result = (
                "push-system-degraded" if is_total_failure else "fanout-summary"
            )
            if not _recent_journal_match(
                cmd="push.fanout", result=entry_result,
                args_match=fanout_dict,
                window_s=PUSH_DEGRADED_DEDUP_WINDOW_SECONDS,
            ):
                log.append(
                    cmd="push.fanout",
                    args=fanout_dict,
                    result=entry_result,
                    by_pane=by_pane,
                )
    except Exception as exc:  # pragma: no cover — defensive guard
        log.append(
            cmd="push.fanout",
            args={"err": type(exc).__name__, "msg": str(exc)[:500]},
            result="fanout-failed",
            by_pane=by_pane,
        )
