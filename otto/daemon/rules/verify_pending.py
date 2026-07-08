"""Rule: pending_verify slots stuck for >threshold seconds → VerifyAction.

The Stop hook (otto worker-idle) fork-and-forgets a `otto verify-completion`
subprocess when it transitions cooling → pending-verify. If that subprocess
crashed, never started, or got killed, the slot would sit in pending-verify
forever. This rule is the backstop.

Retry budget (workspace#148):
  attempt 0  → fire when pending_verify_started_at is older than
               ``OTTO_VERIFY_BACKSTOP_S`` (default 60s).
  attempt N  → fire when verify_last_at is older than
               ``threshold * 2 ** (N - 1)`` (60 → 120 → 240 → 480 → 960s).
  attempt ≥ ``OTTO_VERIFY_MAX_ATTEMPTS`` (default 5) → don't fire UNLESS the
               transcript file has been modified since ``verify_last_at`` by
               at least ``OTTO_VERIFY_RECHECK_MIN_AGE_S`` (default 60s); in
               that case, fire one more verify so the LLM judge can
               re-evaluate the post-resume content.

Cumulative ~30 minutes from first failed verify to quiet. Past that, the
slot stays in pending_verify and the daemon only re-judges when fresh
transcript content arrives (workspace#921). The post-cap re-fire path is
the bug fix for the workspace#921 incident: pane C received 5 needs-attention
verdicts in an 18-minute window, all looking at the same async-poll snapshot;
the worker resumed afterwards but no further verifies fired, so the slot
stayed gated for 25 hours.

Existing dedup on the verify-completion Pushbullet (issue#122 fingerprint)
ensures only one push per (issue, decision) tuple regardless of how many
attempts fire.

Pure-function module: takes the state snapshot, returns Actions. The apply
layer translates each VerifyAction into a detached subprocess. Optional
``claude_dir`` kwarg enables the post-cap transcript-advance check; tick.py
passes ``config.CLAUDE_PROJECT_DIR``, but tests / older callers may omit
it (degrades gracefully to the pre-fix behaviour: cap is absolute).
"""
from __future__ import annotations

import datetime
import os
import time
from pathlib import Path

from otto import state as state_mod
from otto.daemon.actions import VerifyAction


_DEFAULT_BACKSTOP_S = 60.0
_DEFAULT_MAX_ATTEMPTS = 5
_DEFAULT_RECHECK_MIN_AGE_S = 60.0


def backstop_threshold_s() -> float:
    raw = os.environ.get("OTTO_VERIFY_BACKSTOP_S")
    if not raw:
        return _DEFAULT_BACKSTOP_S
    try:
        n = float(raw)
        return n if n > 0 else _DEFAULT_BACKSTOP_S
    except ValueError:
        return _DEFAULT_BACKSTOP_S


def max_attempts() -> int:
    raw = os.environ.get("OTTO_VERIFY_MAX_ATTEMPTS")
    if not raw:
        return _DEFAULT_MAX_ATTEMPTS
    try:
        n = int(raw)
        return n if n > 0 else _DEFAULT_MAX_ATTEMPTS
    except ValueError:
        return _DEFAULT_MAX_ATTEMPTS


def recheck_min_age_s() -> float:
    """Minimum gap (seconds) between ``verify_last_at`` and the transcript
    file's mtime before the post-cap re-fire path is allowed. Throttle that
    keeps the rule from thrashing the LLM judge on every new tool turn while
    a worker is still actively streaming.

    Default 60s. Override via ``OTTO_VERIFY_RECHECK_MIN_AGE_S``. Invalid /
    non-positive values fall back to the default.
    """
    raw = os.environ.get("OTTO_VERIFY_RECHECK_MIN_AGE_S")
    if not raw:
        return _DEFAULT_RECHECK_MIN_AGE_S
    try:
        n = float(raw)
        return n if n > 0 else _DEFAULT_RECHECK_MIN_AGE_S
    except ValueError:
        return _DEFAULT_RECHECK_MIN_AGE_S


def _transcript_advanced_past_verdict(
    *,
    active: dict,
    claude_dir: Path | None,
    min_gap_s: float,
) -> bool:
    """Did the worker's transcript pick up new content past the last verdict?

    Used only on the post-cap re-fire path. Returns True iff:
      * ``claude_dir`` is set (caller wants the check),
      * the slot has a ``claude_session_uuid`` and that JSONL file exists,
      * and the file's mtime is at least ``min_gap_s`` past
        ``verify_last_at``.

    Any "we can't tell" condition (missing dir, missing uuid, missing file,
    unparseable timestamp) returns False — defensive default of "stay quiet"
    matches the pre-fix behaviour for slots the rule can't reason about.
    """
    if claude_dir is None:
        return False
    uuid = active.get("claude_session_uuid")
    if not uuid:
        return False
    transcript = Path(claude_dir) / f"{uuid}.jsonl"
    try:
        mtime = transcript.stat().st_mtime
    except (OSError, FileNotFoundError):
        return False
    last_at = active.get("verify_last_at")
    if not last_at:
        # No prior verdict timestamp recorded — defensively don't re-fire.
        # The pre-cap path uses pending_verify_started_at when verify_last_at
        # is missing; the post-cap path is conservative and waits for at
        # least one verdict to land before allowing a re-fire.
        return False
    try:
        last_at_ts = datetime.datetime.fromisoformat(
            last_at.replace("Z", "+00:00")
        ).timestamp()
    except (TypeError, ValueError, AttributeError):
        return False
    return mtime >= last_at_ts + min_gap_s


def _age_s(ts_iso: str | None, *, now: float) -> float:
    """Seconds between an ISO-8601 timestamp and ``now``. Returns +inf if the
    timestamp is missing/unparseable so callers treat that as infinitely stale.
    """
    if not ts_iso:
        return float("inf")
    try:
        ts = datetime.datetime.fromisoformat(
            ts_iso.replace("Z", "+00:00")
        ).timestamp()
    except (TypeError, ValueError):
        return float("inf")
    return now - ts


def _backoff_due_s(attempts: int, *, threshold: float) -> float:
    """Wait time before the next retry. Exponential — doubling each attempt.

    attempt 1 → threshold (60s)        — first retry after the initial fire.
    attempt 2 → threshold * 2 (120s)
    attempt 3 → threshold * 4 (240s)
    ...

    Caller must guarantee attempts >= 1; attempt 0 uses the started_at age
    against ``threshold`` directly.
    """
    return threshold * (2 ** (attempts - 1))


def decide(
    *,
    state: dict,
    now: float | None = None,
    claude_dir: Path | None = None,
) -> list[VerifyAction]:
    """Emit a VerifyAction for each pending_verify slot ripe for a re-fire.

    ``claude_dir`` enables the post-cap transcript-advance escape hatch
    (workspace#921). Tick.py passes ``config.CLAUDE_PROJECT_DIR``; tests
    that don't care about the post-cap path can omit the kwarg and get the
    pre-fix behaviour (cap is absolute).
    """
    now = now if now is not None else time.time()
    threshold = backstop_threshold_s()
    cap = max_attempts()
    recheck_gap = recheck_min_age_s()
    actions: list[VerifyAction] = []
    for slot in state_mod.pending_verify_slots(state):
        active = state.get("active_workers", {}).get(slot) or {}
        attempts = int(active.get("verify_attempts") or 0)
        if attempts >= cap:
            # Budget exhausted at this snapshot. Pre-fix this was a hard stop;
            # the workspace#921 incident showed that rule strands a slot when
            # the worker resumes after the cap-window verdicts. The post-cap
            # re-fire path: only fire when the transcript file shows fresh
            # content past ``verify_last_at`` (with a throttle window so we
            # don't thrash on every streamed turn). Each fresh fire records
            # a new verdict (advancing verify_last_at), so the next re-fire
            # requires another mtime advance — bounded by definition.
            if not _transcript_advanced_past_verdict(
                active=active,
                claude_dir=claude_dir,
                min_gap_s=recheck_gap,
            ):
                continue
            # Fall through to fire. Reported age comes from verify_last_at
            # (since cap was reached, verify_last_at is the meaningful
            # "what's been waiting" signal — not pending_verify_started_at).
            reported_age = _age_s(active.get("verify_last_at"), now=now)
            safe_age = 86400 if reported_age == float("inf") else int(reported_age)
            actions.append(VerifyAction(
                slot=slot,
                issue_num=int(active.get("issue_num") or 0),
                age_s=safe_age,
            ))
            continue

        if attempts == 0:
            # No verify has run yet for this pending_verify cycle; gate on the
            # initial backstop threshold from when the slot entered
            # pending_verify (Stop-hook subprocess may have crashed before
            # incrementing verify_attempts).
            age = _age_s(active.get("pending_verify_started_at"), now=now)
            if age < threshold:
                continue
        else:
            # Backoff against the last attempt's wall-clock end. Earlier code
            # used `pending_verify_started_at` here, so once a slot was stale
            # the rule fired every tick — driving the 1540-attempts pattern.
            last_age = _age_s(active.get("verify_last_at"), now=now)
            if last_age < _backoff_due_s(attempts, threshold=threshold):
                continue

        # Bound infinity (missing/unparseable timestamp) at a sentinel so the
        # action's age_s remains JSON-serialisable in the daemon log.
        if attempts == 0:
            reported_age = _age_s(active.get("pending_verify_started_at"), now=now)
        else:
            reported_age = _age_s(active.get("verify_last_at"), now=now)
        safe_age = 86400 if reported_age == float("inf") else int(reported_age)
        actions.append(VerifyAction(
            slot=slot,
            issue_num=int(active.get("issue_num") or 0),
            age_s=safe_age,
        ))
    return actions
